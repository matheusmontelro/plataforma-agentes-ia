"""Armazenamento privado e tenant-scoped para midias inbound da Meta."""

from __future__ import annotations

import fcntl
import logging
import os

from backend.runtime_settings import MEDIA_BASE_PATH as RUNTIME_MEDIA_BASE_PATH
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse


META_WHATSAPP_MEDIA_ROUTE_PREFIX = "/api/integrations/whatsapp-cloud/media/"
# Retenção destrutiva fica desabilitada até existir um lifecycle que prove que
# o arquivo não é mais referenciado pelo histórico de mensagens.
DEFAULT_META_WHATSAPP_MEDIA_RETENTION_DAYS = 0
DEFAULT_META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY = 1024 * 1024 * 1024
META_WHATSAPP_MEDIA_POLICY_LOCK = ".media-policy.lock"

logger = logging.getLogger(__name__)


class MetaWhatsAppMediaQuotaError(RuntimeError):
    """A mídia não cabe na quota privada configurada para a empresa."""


@dataclass(frozen=True)
class MetaWhatsAppMediaPruneResult:
    deleted_files: int = 0
    deleted_bytes: int = 0
    remaining_bytes: int = 0


def get_meta_whatsapp_media_root() -> Path:
    """Retorna a raiz privada, separada da arvore publica/fallback do WAHA."""
    media_root = Path(os.getenv("MEDIA_BASE_PATH", str(RUNTIME_MEDIA_BASE_PATH)))
    configured = os.getenv("META_WHATSAPP_MEDIA_DIR")
    candidate = Path(configured or (media_root / "meta_whatsapp")).resolve()
    waha_root = Path(
        os.getenv("WAHA_MEDIA_DIR", str(media_root / "waha"))
    ).resolve()
    try:
        candidate.relative_to(waha_root)
    except ValueError:
        return candidate
    raise RuntimeError(
        "META_WHATSAPP_MEDIA_DIR deve ficar fora de WAHA_MEDIA_DIR"
    )


def _safe_filename(filename: str) -> str:
    normalized = str(filename or "").strip()
    if (
        not normalized
        or normalized in {".", ".."}
        or "\x00" in normalized
        or "/" in normalized
        or "\\" in normalized
        or Path(normalized).name != normalized
        or len(normalized.encode("utf-8")) > 255
    ):
        raise ValueError("Nome de arquivo de midia invalido")
    return normalized


def _bounded_non_negative_env(
    name: str,
    default: int,
    *,
    maximum: int,
) -> int:
    raw_value = str(os.getenv(name) or default).strip()
    try:
        configured = int(raw_value)
    except (TypeError, ValueError):
        configured = default
    return max(0, min(configured, maximum))


def get_meta_whatsapp_media_retention_days() -> int:
    """Dias de retenção; zero desabilita a expiração por idade."""
    return _bounded_non_negative_env(
        "META_WHATSAPP_MEDIA_RETENTION_DAYS",
        DEFAULT_META_WHATSAPP_MEDIA_RETENTION_DAYS,
        maximum=3650,
    )


def get_meta_whatsapp_media_max_bytes_per_company() -> int:
    """Quota privada por empresa; zero desabilita a quota por bytes."""
    return _bounded_non_negative_env(
        "META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY",
        DEFAULT_META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY,
        maximum=1024 * 1024 * 1024 * 1024,
    )


def _meta_whatsapp_company_media_dir(
    company_id: int,
    *,
    media_root: Optional[Path] = None,
) -> Path:
    resolved_company_id = int(company_id)
    if resolved_company_id <= 0:
        raise ValueError("Empresa de midia invalida")
    root = (media_root or get_meta_whatsapp_media_root()).resolve()
    company_dir = (root / f"company_{resolved_company_id}").resolve()
    try:
        company_dir.relative_to(root)
    except ValueError as exc:  # pragma: no cover - nome derivado de inteiro
        raise ValueError("Diretorio de midia fora da raiz privada") from exc
    return company_dir


def _private_regular_files(company_dir: Path) -> list[tuple[Path, int, float]]:
    """Lista apenas arquivos regulares confinados ao diretório do tenant."""
    files: list[tuple[Path, int, float]] = []
    if not company_dir.is_dir():
        return files
    with os.scandir(company_dir) as entries:
        for entry in entries:
            if entry.name == META_WHATSAPP_MEDIA_POLICY_LOCK or entry.is_symlink():
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                path = Path(entry.path)
                resolved = path.resolve()
                resolved.relative_to(company_dir)
                stat = entry.stat(follow_symlinks=False)
            except (FileNotFoundError, OSError, ValueError):
                continue
            files.append((path, int(stat.st_size), float(stat.st_mtime)))
    return files


def _unlink_private_media(company_dir: Path, path: Path) -> bool:
    """Remove somente um arquivo regular ainda contido no tenant."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        path.resolve().relative_to(company_dir)
        path.unlink()
        return True
    except (FileNotFoundError, OSError, ValueError):
        return False


def _prune_meta_whatsapp_media_locked(
    company_dir: Path,
    *,
    now_timestamp: float,
    reserve_bytes: int = 0,
    replacing_filename: Optional[str] = None,
) -> MetaWhatsAppMediaPruneResult:
    # Não remover arquivos automaticamente por idade ou pressão de quota. As
    # URLs privadas são parte do histórico do cliente e hoje não existe uma
    # tabela de referências capaz de provar com segurança que uma mídia virou
    # órfã. Quando não há espaço, o novo upload falha com 507 sem sacrificar
    # uma mensagem antiga.
    quota_bytes = get_meta_whatsapp_media_max_bytes_per_company()
    reserved = max(0, int(reserve_bytes))
    if quota_bytes and reserved > quota_bytes:
        raise MetaWhatsAppMediaQuotaError(
            "A mídia excede a quota privada configurada para a empresa"
        )

    if replacing_filename is not None:
        _safe_filename(replacing_filename)
    files = _private_regular_files(company_dir)
    remaining_bytes = sum(size for _path, size, _modified_at in files)
    if quota_bytes and remaining_bytes + reserved > quota_bytes:
        raise MetaWhatsAppMediaQuotaError(
            "A quota privada de mídia da empresa está cheia"
        )

    return MetaWhatsAppMediaPruneResult(
        deleted_files=0,
        deleted_bytes=0,
        remaining_bytes=remaining_bytes,
    )


def prune_meta_whatsapp_media(
    company_id: int,
    *,
    media_root: Optional[Path] = None,
    now_timestamp: Optional[float] = None,
) -> MetaWhatsAppMediaPruneResult:
    """Audita a quota sem remover mídias ainda potencialmente referenciadas."""
    company_dir = _meta_whatsapp_company_media_dir(
        company_id,
        media_root=media_root,
    )
    if not company_dir.exists():
        return MetaWhatsAppMediaPruneResult()
    company_dir.mkdir(parents=True, exist_ok=True)
    lock_path = company_dir / META_WHATSAPP_MEDIA_POLICY_LOCK
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return _prune_meta_whatsapp_media_locked(
                company_dir,
                now_timestamp=(
                    float(now_timestamp)
                    if now_timestamp is not None
                    else time.time()
                ),
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def store_meta_whatsapp_media(
    company_id: int,
    filename: str,
    content: bytes,
    *,
    media_root: Optional[Path] = None,
    now_timestamp: Optional[float] = None,
) -> Path:
    """Persiste mídia atomicamente após reservar quota no tenant correto."""
    payload = bytes(content or b"")
    if not payload:
        raise ValueError("Conteudo de midia vazio")
    safe_filename = _safe_filename(filename)
    company_dir = _meta_whatsapp_company_media_dir(
        company_id,
        media_root=media_root,
    )
    company_dir.mkdir(parents=True, exist_ok=True)
    final_path = resolve_meta_whatsapp_media_path(
        company_id,
        safe_filename,
        media_root=media_root,
    )
    lock_path = company_dir / META_WHATSAPP_MEDIA_POLICY_LOCK
    temporary_path: Optional[str] = None
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if final_path.exists():
                try:
                    if final_path.is_file() and final_path.read_bytes() == payload:
                        return final_path
                except OSError:
                    pass
                raise FileExistsError(
                    "Uma mídia diferente já usa este nome privado"
                )
            prune_result = _prune_meta_whatsapp_media_locked(
                company_dir,
                now_timestamp=(
                    float(now_timestamp)
                    if now_timestamp is not None
                    else time.time()
                ),
                reserve_bytes=len(payload),
                replacing_filename=safe_filename,
            )
            try:
                with tempfile.NamedTemporaryFile(
                    dir=company_dir,
                    prefix=".meta-media-",
                    delete=False,
                ) as temporary:
                    temporary.write(payload)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                    temporary_path = temporary.name
                os.replace(temporary_path, final_path)
                temporary_path = None
            finally:
                if temporary_path:
                    try:
                        Path(temporary_path).unlink()
                    except FileNotFoundError:
                        pass
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return final_path


def resolve_meta_whatsapp_media_path(
    company_id: int,
    filename: str,
    *,
    media_root: Optional[Path] = None,
) -> Path:
    """Resolve um arquivo somente dentro do diretorio privado da empresa."""
    resolved_company_id = int(company_id)
    if resolved_company_id <= 0:
        raise ValueError("Empresa de midia invalida")

    company_dir = _meta_whatsapp_company_media_dir(
        resolved_company_id,
        media_root=media_root,
    )
    candidate = (company_dir / _safe_filename(filename)).resolve()
    try:
        candidate.relative_to(company_dir)
    except ValueError as exc:
        raise ValueError("Caminho de midia fora da empresa") from exc
    return candidate


def build_meta_whatsapp_media_url(company_id: int, filename: str) -> str:
    safe_filename = _safe_filename(filename)
    resolved_company_id = int(company_id)
    if resolved_company_id <= 0:
        raise ValueError("Empresa de midia invalida")
    return (
        f"{META_WHATSAPP_MEDIA_ROUTE_PREFIX}"
        f"{resolved_company_id}/{safe_filename}"
    )


def resolve_meta_whatsapp_media_source(
    source: str,
    *,
    expected_company_id: Optional[int] = None,
) -> Optional[Path]:
    """Resolve URL interna Meta somente quando o chamador prova o tenant.

    A empresa contida na própria URL não é autoridade suficiente para leitura
    server-side.  Fluxos de análise e transcrição devem informar a empresa já
    autenticada/resolvida pelo processamento da mensagem.
    """
    if not source or source.startswith("data:"):
        return None

    parsed = urlparse(source)
    # O materializador persiste sempre a rota relativa canônica. Aceitar um
    # host arbitrário apenas porque o path se parece com a rota interna criaria
    # um confused-deputy para leitura local.
    if parsed.scheme or parsed.netloc:
        return None
    route_path = source
    route_path = unquote(route_path)
    if not route_path.startswith(META_WHATSAPP_MEDIA_ROUTE_PREFIX):
        return None

    relative_path = route_path[len(META_WHATSAPP_MEDIA_ROUTE_PREFIX):].lstrip("/")
    parts = relative_path.split("/")
    if len(parts) != 2 or not parts[0].isdigit():
        return None

    if expected_company_id is None:
        return None
    try:
        resolved_company_id = int(parts[0])
        resolved_expected_company_id = int(expected_company_id)
    except (TypeError, ValueError, OverflowError):
        return None
    if resolved_company_id != resolved_expected_company_id:
        return None

    try:
        candidate = resolve_meta_whatsapp_media_path(
            resolved_company_id,
            parts[1],
        )
    except (TypeError, ValueError, OverflowError):
        return None
    return candidate if candidate.is_file() else None
