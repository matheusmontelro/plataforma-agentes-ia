# backend/integrations/whatsapp_provider.py

"""
Abstração de WhatsApp para os providers ativos do produto.

WAHA e a API Oficial da Meta são os providers WhatsApp habilitados.
Integrações legadas podem existir no banco/código, mas não devem ser usadas
como fallback de envio ou status.
"""

import os
import logging
import json
import time
import base64
import inspect
import mimetypes
import uuid
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Dict, Any, Optional, Callable
from urllib.parse import unquote, urlparse
from sqlalchemy import text
from sqlalchemy.orm import Session
from fastapi import HTTPException
from backend.config import CLIENT_TOKEN
from datetime import datetime

from backend.models import Message, Lead, Contact
from backend.runtime_settings import MEDIA_BASE_PATH as RUNTIME_MEDIA_BASE_PATH

logger = logging.getLogger(__name__)

# Base path para arquivos de mídia
MEDIA_BASE_PATH = str(RUNTIME_MEDIA_BASE_PATH)
MAX_META_OUTBOUND_MEDIA_BYTES = int(
    os.getenv("META_WHATSAPP_MAX_MEDIA_BYTES", str(64 * 1024 * 1024))
)
MAX_META_VIDEO_BYTES = min(
    int(os.getenv("META_WHATSAPP_MAX_VIDEO_BYTES", str(16 * 1024 * 1024))),
    MAX_META_OUTBOUND_MEDIA_BYTES,
)
MAX_AGENT_RESPONSE_DELAY_SECONDS = 60
META_DOCUMENT_MIME_EXTENSIONS = {
    "text/plain": {".txt"},
    "application/pdf": {".pdf"},
    "application/msword": {".doc"},
    "application/vnd.ms-excel": {".xls"},
    "application/vnd.ms-powerpoint": {".ppt"},
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": {".docx"},
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {".xlsx"},
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": {".pptx"},
}
MAX_WAHA_DOCUMENT_BYTES = int(
    os.getenv("WAHA_MAX_DOCUMENT_BYTES", str(100 * 1024 * 1024))
)

# Import dos providers
from backend.integrations import zapi_utils
# from backend.integrations.wppconnect_sdk import get_client as get_wppconnect_client, WPPConnectSDKError  # Comentado - módulo não existe

# Funções stub para WPPConnect (módulo não existe mais)
class WPPConnectSDKError(Exception):
    """Exception stub para WPPConnectSDKError"""
    pass

def get_wppconnect_client(*args, **kwargs):
    """Função stub para get_wppconnect_client - levanta erro indicando que WPPConnect não está disponível"""
    raise WPPConnectSDKError("WPPConnect SDK não está disponível. Use WAHA provider.")
from backend.integrations.waha_sdk import get_client as get_waha_client, WAHAException, WAHAConnectionError


@contextmanager
def _locked_company_remote_operation(
    company_id: int,
    db: Optional[Session],
    *,
    shared: bool = False,
):
    """Hold the refund-compatible company lock through a remote side effect."""
    from backend.services.company_access_control import (
        CompanyOperationalLockBusyError,
        CompanyOperationallyBlockedError,
        ensure_company_operational,
        lock_refund_entities_for_operation,
        lock_refund_entities_for_mutation,
    )

    owns_session = db is None
    if owns_session:
        from backend.db import SessionLocal

        db = SessionLocal()

    try:
        try:
            lock_function = (
                lock_refund_entities_for_operation
                if shared
                else lock_refund_entities_for_mutation
            )
            lock_function(db, company_ids=[company_id])
            ensure_company_operational(db, company_id)
        except CompanyOperationalLockBusyError as exc:
            raise HTTPException(
                status_code=503,
                detail="Canal do WhatsApp temporariamente ocupado. Tente novamente em instantes.",
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from exc
        except CompanyOperationallyBlockedError as exc:
            raise HTTPException(
                status_code=423,
                detail="Acesso da empresa suspenso",
            ) from exc

        yield db
    finally:
        if owns_session:
            try:
                from backend.services.meta_whatsapp_connection_service import (
                    META_WHATSAPP_EXPIRATION_RECONCILED_INFO_KEY,
                )

                expiration_reconciled = bool(
                    getattr(db, "info", {}).pop(
                        META_WHATSAPP_EXPIRATION_RECONCILED_INFO_KEY,
                        False,
                    )
                )
                if expiration_reconciled:
                    # Commit only after the remote operation. Until this point
                    # the refund/provider-configuration fence remains held,
                    # while persist_message=False can no longer discard the
                    # durable Meta expiration reconciliation in cleanup.
                    db.commit()
                else:
                    db.rollback()
            finally:
                db.close()


def _serialize_company_operation(
    function: Callable,
    *,
    shared: bool,
) -> Callable:
    """Apply the selected company fence to one complete provider operation."""
    signature = inspect.signature(function)

    @wraps(function)
    def wrapped(*args, **kwargs):
        arguments = signature.bind(*args, **kwargs)
        arguments.apply_defaults()
        company_id = int(arguments.arguments["company_id"])
        current_db = arguments.arguments.get("db")

        with _locked_company_remote_operation(
            company_id,
            current_db,
            shared=shared,
        ) as locked_db:
            if "db" in signature.parameters:
                arguments.arguments["db"] = locked_db
            return function(**arguments.arguments)

    return wrapped


def _serialize_company_remote_operation(function: Callable) -> Callable:
    """Serialize provider/session administration with the exclusive fence."""
    return _serialize_company_operation(function, shared=False)


def _serialize_company_message_operation(function: Callable) -> Callable:
    """Allow concurrent messages while remaining exclusive with offboarding."""
    return _serialize_company_operation(function, shared=True)


def get_public_media_url(file_path: str, company_id: int = None) -> str:
    """
    Gera URL pública para acesso a arquivos de mídia salvos localmente.

    Esta função deve ser usada para converter caminhos de arquivo locais
    em URLs públicas que podem ser acessadas pelo WAHA e pelo frontend.

    Args:
        file_path: Caminho completo do arquivo (ex: /tmp/whatsapp-media/videos/company_3/video.mp4)
        company_id: ID da empresa para organização das URLs (obrigatório para novo sistema)

    Returns:
        URL pública para acesso ao arquivo
    """
    try:
        # Extrair informações do caminho
        path_obj = Path(file_path)

        # Verificar se o arquivo está no novo diretório de mídia
        if "/tmp/whatsapp-media/" in file_path:
            # Novo sistema de mídia
            if company_id is None:
                logger.error(f"[get_public_media_url] company_id é obrigatório para novo sistema de mídia")
                return ""

            # Identificar tipo de mídia e nome do arquivo
            if "/videos/" in file_path:
                media_type = "videos"
            elif "/images/" in file_path:
                media_type = "images"
            elif "/audio/" in file_path:
                media_type = "audio"
            else:
                logger.warning(f"[get_public_media_url] Tipo de mídia não identificado em: {file_path}")
                return ""

            # Extrair nome do arquivo
            filename = path_obj.name

            # Construir URL usando base pública acessível pelo WAHA.
            from backend.utils.media_storage import get_media_public_base_url

            backend_url = get_media_public_base_url()
            public_url = f"{backend_url}/media/{media_type}/company_{company_id}/{filename}"

            logger.debug("[get_public_media_url] URL gerada no novo sistema: present=%s", bool(public_url))
            return public_url

        else:
            # Sistema legado / Arquivos (MediaFile)
            # Esperamos algo como: .../arquivos/media/client_1/company_3/video/file.mp4
            from backend.config import PUBLIC_BASE_URL
            relative_path = ""
            if file_path.startswith(MEDIA_BASE_PATH):
                relative_path = file_path[len(MEDIA_BASE_PATH):].lstrip('/')
            elif 'arquivos/media/' in file_path:
                relative_path = file_path.split('arquivos/media/', 1)[1]
            else:
                relative_path = file_path

            # Tentativa de parse para usar endpoint oficial de arquivos
            try:
                parts = relative_path.split('/')
                # Esperado: ['client_1', 'company_3', 'video', 'filename.mp4']
                if len(parts) >= 4:
                    client_part = parts[0] # client_1
                    company_part = parts[1] # company_3
                    # type_part = parts[2] # video
                    filename = parts[-1]   # filename.mp4

                    c_id = client_part.split('_')[1]
                    cl_id = company_part.split('_')[1]

                    # Endpoint: /api/arquivos/files/view/{company_id}/{client_id}/{file_name}
                    public_url = f"{PUBLIC_BASE_URL}/api/arquivos/files/view/{cl_id}/{c_id}/{filename}"
                    logger.info("[get_public_media_url] URL gerada em arquivos: present=%s", bool(public_url))
                    return public_url
            except Exception as e:
                logger.warning(f"[get_public_media_url] Falha ao parsear path '{relative_path}': {e}")

            # Fallback (caso path seja diferente) -> tenta rota genérica antiga (vai dar 404 se n existir, mas mantemos o fallback)
            public_url = f"{PUBLIC_BASE_URL}/api/arquivos/media/{relative_path}"
            logger.info("[get_public_media_url] URL gerada em fallback: present=%s", bool(public_url))
            return public_url

    except Exception as e:
        logger.error("[get_public_media_url] Erro ao gerar URL: path_present=%s error=%s", bool(file_path), e)
        return ""


def _detect_audio_mime(audio_bytes: Optional[bytes]) -> str:
    """Detect audio MIME type, using python-magic when available."""
    if not audio_bytes:
        return "application/octet-stream"

    try:
        import magic

        mime = magic.Magic(mime=True)
        detected = str(mime.from_buffer(audio_bytes) or "").strip()
        if detected:
            return detected
    except ImportError:
        logger.info("[send_audio WAHA] python-magic indisponível; usando detecção por cabeçalho")
    except Exception as exc:
        logger.warning("[send_audio WAHA] Falha ao detectar áudio com python-magic: %s", exc)

    return _detect_audio_mime_from_header(audio_bytes)


def _detect_audio_mime_from_header(audio_bytes: bytes) -> str:
    """Best-effort MIME detection for common WhatsApp/TTS audio formats."""
    header = bytes(audio_bytes[:32])
    if header.startswith(b"ID3") or header[:2] in {b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"}:
        return "audio/mpeg"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if header.startswith(b"RIFF") and b"WAVE" in header[:16]:
        return "audio/wav"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "audio/mp4"
    return "application/octet-stream"


def _audio_filename_for_mime(mimetype: str) -> str:
    """Return a WAHA-friendly filename for a detected audio MIME type."""
    mime = (mimetype or "").lower()
    if "mpeg" in mime or "mp3" in mime:
        return "audio.mp3"
    if "ogg" in mime:
        return "audio.ogg"
    if "webm" in mime:
        return "audio.webm"
    if "wav" in mime:
        return "audio.wav"
    if "mp4" in mime or "m4a" in mime:
        return "audio.m4a"
    return "audio.mp3"


def sanitize_document_filename(value: str) -> str:
    """Return a basename safe for Graph, WAHA and response headers."""

    basename = Path(str(value or "document")).name
    sanitized = re.sub(r"[^A-Za-z0-9._ -]", "_", basename).strip(" ._")
    sanitized = sanitized or "document"
    suffix = Path(sanitized).suffix[:16]
    if suffix:
        stem_limit = max(1, 180 - len(suffix))
        return f"{sanitized[:-len(suffix)][:stem_limit]}{suffix}"
    return sanitized[:180]


def validate_document_mimetype(mimetype: str, filename: str) -> str:
    clean_mimetype = str(mimetype or "").split(";", 1)[0].strip().lower()
    allowed_extensions = META_DOCUMENT_MIME_EXTENSIONS.get(clean_mimetype)
    if not allowed_extensions:
        raise HTTPException(
            status_code=415,
            detail="Tipo de documento não suportado pelo WhatsApp",
        )
    extension = Path(str(filename or "")).suffix.lower()
    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=415,
            detail="A extensão do documento não corresponde ao tipo informado",
        )
    return clean_mimetype


def normalize_waha_document_mimetype(mimetype: str, filename: str) -> str:
    """Normalize a BinaryFile MIME without applying Meta's document allowlist."""

    clean_mimetype = str(mimetype or "").split(";", 1)[0].strip().lower()
    guessed_mimetype = str(mimetypes.guess_type(str(filename or ""))[0] or "")
    if not clean_mimetype or clean_mimetype == "application/octet-stream":
        clean_mimetype = guessed_mimetype or "application/octet-stream"
    if len(clean_mimetype) > 127 or not re.fullmatch(
        r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*",
        clean_mimetype,
    ):
        raise HTTPException(
            status_code=415,
            detail="Tipo de arquivo inválido para envio pelo WhatsApp QR",
        )
    return clean_mimetype


def _url_origin(value: str) -> Optional[tuple[str, str, int]]:
    try:
        parsed = urlparse(str(value or "").strip())
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.scheme.lower(), parsed.hostname.lower(), int(port)


def validate_waha_video_url(value: str, company_id: int) -> str:
    """Accept only configured media origins and tenant-scoped Agentive paths.

    WAHA fetches remote video URLs from its own network. Passing an arbitrary
    user URL through to WAHA would therefore create an SSRF primitive. Normal
    Agentive media URLs are allowed by default; administrators may explicitly
    trust an additional CDN origin through ``WAHA_MEDIA_ALLOWED_ORIGINS``.
    """

    candidate = str(value or "").strip()
    if (
        not candidate
        or len(candidate) > 4096
        or any(character == "\\" or character.isspace() for character in candidate)
    ):
        raise HTTPException(status_code=400, detail="URL de vídeo inválida")
    try:
        parsed = urlparse(candidate)
        candidate_origin = _url_origin(candidate)
    except ValueError:
        candidate_origin = None
        parsed = None
    if (
        parsed is None
        or candidate_origin is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise HTTPException(status_code=400, detail="URL de vídeo inválida")

    from backend.config import PUBLIC_BASE_URL
    from backend.utils.media_storage import get_media_public_base_url

    platform_media_origins = {
        origin
        for origin in (
            _url_origin(get_media_public_base_url()),
            _url_origin(PUBLIC_BASE_URL),
        )
        if origin is not None
    }
    explicitly_trusted_origins = {
        origin
        for origin in (
            _url_origin(item)
            for item in os.getenv("WAHA_MEDIA_ALLOWED_ORIGINS", "").split(",")
            if item.strip()
        )
        if origin is not None
    }
    if candidate_origin not in platform_media_origins | explicitly_trusted_origins:
        raise HTTPException(
            status_code=400,
            detail="A URL do vídeo não pertence a uma origem de mídia autorizada",
        )

    decoded_path = unquote(parsed.path or "")
    if "\x00" in decoded_path or ".." in Path(decoded_path).parts:
        raise HTTPException(status_code=400, detail="URL de vídeo inválida")

    if candidate_origin in platform_media_origins:
        company_id = int(company_id)
        tenant_paths = (
            f"/media/videos/company_{company_id}/",
            f"/media/videos/{company_id}/",
            f"/api/arquivos/files/view/{company_id}/",
        )
        legacy_media_path = (
            decoded_path.startswith("/api/arquivos/media/")
            and f"/company_{company_id}/" in decoded_path
        )
        if not decoded_path.startswith(tenant_paths) and not legacy_media_path:
            raise HTTPException(
                status_code=400,
                detail="A URL do vídeo não pertence a esta empresa",
            )
    return candidate


def _read_waha_document_bytes(
    content: Optional[bytes],
    path: Optional[str],
) -> bytes:
    """Read WAHA BinaryFile data without Meta storage or quota coupling."""

    if content is not None:
        media_bytes = bytes(content)
        if not media_bytes:
            raise HTTPException(status_code=400, detail="Documento vazio")
        if len(media_bytes) > MAX_WAHA_DOCUMENT_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Documento excede o limite do WhatsApp QR",
            )
        return media_bytes
    if not path:
        raise HTTPException(status_code=400, detail="Documento não informado")

    try:
        candidate = Path(str(path)).resolve(strict=True)
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        file_descriptor = os.open(str(candidate), open_flags)
        file_size = os.fstat(file_descriptor).st_size
        if file_size <= 0 or file_size > MAX_WAHA_DOCUMENT_BYTES:
            raise HTTPException(
                status_code=413 if file_size > MAX_WAHA_DOCUMENT_BYTES else 400,
                detail=(
                    "Documento excede o limite do WhatsApp QR"
                    if file_size > MAX_WAHA_DOCUMENT_BYTES
                    else "Documento vazio"
                ),
            )
        with os.fdopen(file_descriptor, "rb") as document_file:
            file_descriptor = -1
            media_bytes = document_file.read(MAX_WAHA_DOCUMENT_BYTES + 1)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail="Não foi possível ler o documento",
        ) from exc
    finally:
        if "file_descriptor" in locals() and file_descriptor >= 0:
            os.close(file_descriptor)
    if len(media_bytes) > MAX_WAHA_DOCUMENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Documento excede o limite do WhatsApp QR",
        )
    return media_bytes


def _save_message(
    db: Session,
    company_id: int,
    phone: str,
    message_type: str,
    content: str,
    direction: str = "outgoing",
    status: str = "sent",
    message_id: str = None
):
    """
    Função interna para persistir mensagem no banco.
    Tenta associar ao lead e contact corretos.
    """
    try:
        if not db:
            return

        # Buscar Client ID (assumindo 1:1 por enquanto ou via lead)
        # Mais seguro buscar lead pelo telefone + company_id
        lead = db.query(Lead).filter(
            Lead.company_id == company_id,
            Lead.phone == phone
        ).first()

        client_id = lead.client_id if lead else None

        # Se não achou lead, tenta contact
        contact_id = None
        if not client_id:
             # Tenta achar cliente via contact?
             # Por simplicidade, se não tem lead, logamos aviso
             # Mas persistimos mesmo assim se possível (precisa de client_id na tabela messages?)
             # Verificando model: client_id É obrigatório em Message? Geralmente sim.
             # Se não temos lead, tentamos pegar o client_id da company? (Tabela companies tem client_id?)
             # Assumindo query na tabela companies:
             pass

        # Se ainda não temos client_id, buscamos da empresa
        if not client_id:
             try:
                 # Query raw para evitar import circular de Company se não estiver importado
                 res = db.execute(text("SELECT client_id FROM companies WHERE id = :cid"), {"cid": company_id}).fetchone()
                 if res:
                     client_id = str(res.client_id)
             except Exception:
                 pass

        if not client_id:
            logger.warning(f"[_save_message] Não foi possível determinar client_id para company={company_id}, phone={phone}. Mensagem não salva.")
            return

        new_msg = Message(
            client_id=str(client_id),
            company_id=company_id,
            contact_phone=phone,
            message_type=message_type,
            from_me=(direction == "outgoing"),
            sender_phone='me' if direction == "outgoing" else phone,
            sender_name="System",
            content=content,
            timestamp=datetime.utcnow()
        )
        db.add(new_msg)
        db.commit()
        # logger.info(f"[_save_message] Mensagem salva id={new_msg.id}")

    except Exception as e:
        logger.error(f"[_save_message] Erro ao salvar mensagem: {e}")
        db.rollback()


def _waha_provider_message_id(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    return str(result.get("id") or result.get("messageId") or "").strip()


def _persistence_channel_context(config: "WhatsAppConfig") -> Dict[str, Optional[str]]:
    """Retain the provider account that actually completed the send."""

    values = config.config
    return {
        "provider": config.provider,
        "external_account_id": (
            values.get("external_account_id")
            or values.get("phone_number_id")
            or values.get("session_name")
        ),
        "display_phone_number": values.get("display_phone_number"),
        "display_name": values.get("verified_name"),
    }


def _log_waha_deferred_persistence(company_id: int, phone: str, msg_type: str, result: Dict[str, Any]) -> None:
    message_id = _waha_provider_message_id(result) or "unknown_id_waha"
    logger.info(
        "[WAHA] Persistência local adiada para callback fromMe: company=%s phone_present=%s type=%s message_id=%s",
        company_id,
        bool(_phone_identity(phone)),
        msg_type,
        message_id,
    )


def _persist_successful_waha_send(
    db: Optional[Session],
    company_id: int,
    phone: str,
    msg_type: str,
    result: Dict[str, Any],
    content: str = "",
    media_url: Optional[str] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    display_phone_number: Optional[str] = None,
    display_name: Optional[str] = None,
) -> None:
    message_id = _waha_provider_message_id(result)
    if not message_id or db is None or not hasattr(db, "execute"):
        _log_waha_deferred_persistence(company_id, phone, msg_type, result or {})
        return
    _persist_waha_message(
        db,
        company_id,
        phone,
        content,
        msg_type,
        message_id,
        media_url,
        conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        display_phone_number=display_phone_number,
        display_name=display_name,
    )


def _normalize_response_delay_seconds(value: Any) -> int:
    try:
        parsed = int(round(float(value or 0)))
    except (TypeError, ValueError):
        parsed = 0
    return max(0, min(MAX_AGENT_RESPONSE_DELAY_SECONDS, parsed))


def _apply_waha_response_delay(client: Any, session_name: str, phone: str, delay_seconds: int) -> None:
    delay_seconds = _normalize_response_delay_seconds(delay_seconds)
    if delay_seconds <= 0:
        return

    typing_started = False
    try:
        try:
            client.start_typing(session=session_name, phone=phone)
            typing_started = True
        except Exception as exc:
            logger.warning("[WAHA] Nao foi possivel iniciar digitacao antes do delay: %s", exc)

        logger.info("[WAHA] Aguardando %ss antes de enviar resposta automatica para %s", delay_seconds, phone)
        time.sleep(delay_seconds)
    finally:
        if typing_started:
            try:
                client.stop_typing(session=session_name, phone=phone)
            except Exception as exc:
                logger.warning("[WAHA] Nao foi possivel parar digitacao antes do envio: %s", exc)


def _run_before_provider_request(
    callback: Optional[Callable[[], Any]],
) -> None:
    if callback is None:
        return
    if callback() is False:
        raise RuntimeError("provider request authorization denied")


def _meta_client(config: "WhatsAppConfig"):
    from backend.integrations.meta_whatsapp_cloud import MetaWhatsAppCloudClient

    return MetaWhatsAppCloudClient(
        access_token=config.config["access_token"],
        phone_number_id=config.config["phone_number_id"],
        waba_id=config.config.get("waba_id"),
        graph_api_version=config.config.get("graph_api_version"),
    )


def _config_is_meta_cloud(config: Any) -> bool:
    """Remain compatible with legacy/test config doubles that only expose WAHA."""
    checker = getattr(config, "is_meta_cloud", None)
    if callable(checker):
        return bool(checker())
    return str(getattr(config, "provider", "") or "") == "meta_cloud"


def _meta_http_error(operation: str, exc: Exception) -> HTTPException:
    from backend.integrations.meta_whatsapp_cloud import MetaWhatsAppCloudError

    if isinstance(exc, MetaWhatsAppCloudError):
        logger.error(
            "[Meta Cloud] Falha em %s status=%s graph_code=%s retryable=%s",
            operation,
            exc.status_code,
            exc.graph_code,
            exc.retryable,
        )
        normalized_error = str(exc).lower()
        template_required = str(exc.graph_code or "") == "131047" or any(
            marker in normalized_error
            for marker in (
                "re-engagement message",
                "outside the 24-hour",
                "outside the 24 hour",
            )
        )
        if template_required:
            return HTTPException(
                status_code=409,
                detail=(
                    "A API Oficial da Meta exige um template aprovado para "
                    "enviar esta mensagem fora da janela de atendimento de 24 horas"
                ),
            )
        return HTTPException(status_code=502, detail=str(exc))
    logger.exception("[Meta Cloud] Falha local em %s", operation)
    return HTTPException(status_code=500, detail=f"Falha ao {operation} pela API oficial")


def _read_media_bytes(
    content: Optional[bytes],
    path: Optional[str],
    label: str,
    *,
    db: Session,
    company_id: int,
) -> bytes:
    """Read Cloud outbound media only from the authenticated tenant.

    Byte payloads are already owned by the current request/worker. Local paths,
    however, are accepted only when the canonical file is registered in
    ``media_files`` for the same company and remains below that company's
    canonical media directory. This is the final barrier shared by HTTP routes,
    flows and background workers.
    """
    if content:
        if len(content) > MAX_META_OUTBOUND_MEDIA_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"{label} excede o limite da conexao oficial",
            )
        return content
    if not path:
        raise HTTPException(status_code=400, detail=f"{label} nao informado")

    if db is None:
        raise HTTPException(
            status_code=400,
            detail=f"Nao foi possivel comprovar a origem de {label.lower()}",
        )

    supplied_path = str(path).strip()
    media_root = Path(MEDIA_BASE_PATH).resolve()
    supplied = Path(supplied_path)
    try:
        candidate = (
            supplied.resolve()
            if supplied.is_absolute()
            else (media_root / supplied).resolve()
        )
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Nao foi possivel validar {label.lower()}",
        ) from exc

    row = db.execute(
        text(
            """
            SELECT client_id, company_id, file_path, file_size
              FROM media_files
             WHERE company_id = :company_id
               AND (
                    file_path = :supplied_path
                 OR file_path = :canonical_path
                 OR relative_path = :supplied_path
               )
             LIMIT 1
            """
        ),
        {
            "company_id": int(company_id),
            "supplied_path": supplied_path,
            "canonical_path": str(candidate),
        },
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=400,
            detail=f"{label} nao pertence a esta empresa",
        )

    registered_path = Path(str(row.file_path)).resolve()
    tenant_root = (
        media_root
        / f"client_{int(row.client_id)}"
        / f"company_{int(company_id)}"
    ).resolve()
    try:
        candidate.relative_to(tenant_root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{label} nao pertence a esta empresa",
        ) from None
    if registered_path != candidate:
        raise HTTPException(
            status_code=400,
            detail=f"{label} nao pertence a esta empresa",
        )

    try:
        registered_size = int(row.file_size or 0)
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        file_descriptor = os.open(str(candidate), open_flags)
        file_size = os.fstat(file_descriptor).st_size
        if (
            file_size <= 0
            or file_size > MAX_META_OUTBOUND_MEDIA_BYTES
            or registered_size <= 0
            or registered_size > MAX_META_OUTBOUND_MEDIA_BYTES
        ):
            raise HTTPException(
                status_code=(
                    413
                    if max(file_size, registered_size) > MAX_META_OUTBOUND_MEDIA_BYTES
                    else 400
                ),
                detail=(
                    f"{label} excede o limite da conexao oficial"
                    if max(file_size, registered_size) > MAX_META_OUTBOUND_MEDIA_BYTES
                    else f"{label} vazio"
                ),
            )
        with os.fdopen(file_descriptor, "rb") as media_file:
            file_descriptor = -1
            loaded = media_file.read(MAX_META_OUTBOUND_MEDIA_BYTES + 1)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Nao foi possivel ler {label.lower()}") from exc
    finally:
        if "file_descriptor" in locals() and file_descriptor >= 0:
            os.close(file_descriptor)
    if not loaded:
        raise HTTPException(status_code=400, detail=f"{label} vazio")
    if len(loaded) > MAX_META_OUTBOUND_MEDIA_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"{label} excede o limite da conexao oficial",
        )
    return loaded


def _detect_media_mimetype(kind: str, content: bytes, path: Optional[str] = None) -> str:
    guessed = mimetypes.guess_type(str(path or ""))[0]
    if guessed and guessed.startswith(f"{kind}/"):
        return guessed
    if kind == "audio":
        detected = _detect_audio_mime(content)
        return detected if detected.startswith("audio/") else "audio/mpeg"
    header = bytes(content[:32])
    if kind == "image":
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if header.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if header.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if header.startswith(b"RIFF") and b"WEBP" in header[:16]:
            return "image/webp"
        return "image/jpeg"
    if kind == "video":
        if len(header) >= 12 and header[4:8] == b"ftyp":
            return "video/mp4"
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"
        return "video/mp4"
    return "application/octet-stream"


def _resolve_media_binary(binary: str, env_name: str) -> str:
    candidates = (
        os.getenv(env_name),
        shutil.which(binary),
        f"/usr/bin/{binary}",
        f"/usr/local/bin/{binary}",
    )
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


def _probe_meta_video(path: str, ffprobe_binary: str) -> Dict[str, Any]:
    try:
        result = subprocess.run(
            [
                ffprobe_binary,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name",
                "-of",
                "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=504,
            detail="A validação do vídeo excedeu o tempo limite",
        ) from exc
    if result.returncode != 0:
        logger.warning(
            "[Meta Cloud] ffprobe recusou o vídeo: %s",
            str(result.stderr or "")[-1000:],
        )
        raise HTTPException(
            status_code=422,
            detail="O vídeo informado não pôde ser validado",
        )
    try:
        payload = json.loads(result.stdout or "{}")
        streams = payload.get("streams") or []
        duration = float((payload.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=422,
            detail="O vídeo informado possui metadados inválidos",
        ) from exc
    video_codecs = [
        str(stream.get("codec_name") or "").lower()
        for stream in streams
        if stream.get("codec_type") == "video"
    ]
    audio_codecs = [
        str(stream.get("codec_name") or "").lower()
        for stream in streams
        if stream.get("codec_type") == "audio"
    ]
    if len(video_codecs) != 1 or len(audio_codecs) > 1 or duration <= 0:
        raise HTTPException(
            status_code=422,
            detail="O vídeo deve ter uma faixa de vídeo e no máximo uma faixa de áudio",
        )
    return {
        "video_codecs": video_codecs,
        "audio_codecs": audio_codecs,
        "duration": duration,
    }


def _normalize_meta_video(content: bytes) -> bytes:
    """Garante MP4 H.264/AAC dentro do contrato de mídia da Meta."""

    if not content:
        raise HTTPException(status_code=400, detail="Vídeo vazio")
    ffprobe_binary = _resolve_media_binary("ffprobe", "FFPROBE_BINARY")
    if not ffprobe_binary:
        raise HTTPException(
            status_code=503,
            detail="Validação de vídeo temporariamente indisponível",
        )

    input_path: Optional[str] = None
    output_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as temp_input:
            temp_input.write(content)
            input_path = temp_input.name

        original_probe = _probe_meta_video(input_path, ffprobe_binary)
        original_video_codecs = original_probe["video_codecs"]
        original_audio_codecs = original_probe["audio_codecs"]
        is_mp4_container = len(content) >= 12 and content[4:8] == b"ftyp"
        is_compatible = (
            is_mp4_container
            and original_video_codecs == ["h264"]
            and original_audio_codecs in ([], ["aac"])
            and len(content) <= MAX_META_VIDEO_BYTES
        )
        if is_compatible:
            return content

        ffmpeg_binary = _resolve_media_binary("ffmpeg", "FFMPEG_BINARY")
        if not ffmpeg_binary:
            raise HTTPException(
                status_code=503,
                detail="Conversão de vídeo temporariamente indisponível",
            )

        duration = float(original_probe["duration"])
        audio_bitrate_kbps = 96 if original_audio_codecs else 0
        total_bitrate_kbps = int(
            (MAX_META_VIDEO_BYTES * 8 * 0.88) / (duration * 1000)
        )
        video_bitrate_kbps = min(
            2500,
            total_bitrate_kbps - audio_bitrate_kbps,
        )
        if video_bitrate_kbps < 256:
            raise HTTPException(
                status_code=413,
                detail="O vídeo é longo demais para o limite de 16 MB da Meta",
            )

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as temp_output:
            output_path = temp_output.name

        command = [
            ffmpeg_binary,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            input_path,
            "-map",
            "0:v:0",
        ]
        if original_audio_codecs:
            command.extend(["-map", "0:a:0"])
        else:
            command.append("-an")
        command.extend(
            [
                "-vf",
                (
                    "scale=1280:1280:force_original_aspect_ratio=decrease:"
                    "force_divisible_by=2,fps=30"
                ),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-profile:v",
                "main",
                "-level:v",
                "4.0",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                f"{video_bitrate_kbps}k",
                "-maxrate",
                f"{video_bitrate_kbps}k",
                "-bufsize",
                f"{video_bitrate_kbps * 2}k",
            ]
        )
        if original_audio_codecs:
            command.extend(
                [
                    "-c:a",
                    "aac",
                    "-b:a",
                    f"{audio_bitrate_kbps}k",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                ]
            )
        command.extend(
            [
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                "-y",
                output_path,
            ]
        )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(
                status_code=504,
                detail="A conversão do vídeo excedeu o tempo limite",
            ) from exc
        if result.returncode != 0:
            logger.warning(
                "[Meta Cloud] ffmpeg recusou o vídeo: %s",
                str(result.stderr or "")[-1000:],
            )
            raise HTTPException(
                status_code=422,
                detail="O vídeo não pôde ser convertido para H.264/AAC",
            )

        with open(output_path, "rb") as converted_file:
            converted = converted_file.read()
        if not converted:
            raise HTTPException(status_code=422, detail="A conversão gerou um vídeo vazio")
        if len(converted) > MAX_META_VIDEO_BYTES:
            raise HTTPException(
                status_code=413,
                detail="O vídeo convertido excede o limite de 16 MB da Meta",
            )
        converted_probe = _probe_meta_video(output_path, ffprobe_binary)
        converted_audio_codecs = converted_probe["audio_codecs"]
        if (
            converted_probe["video_codecs"] != ["h264"]
            or converted_audio_codecs not in ([], ["aac"])
            or (original_audio_codecs and converted_audio_codecs != ["aac"])
        ):
            raise HTTPException(
                status_code=422,
                detail="O vídeo convertido não atende ao formato H.264/AAC",
            )
        logger.info(
            "[Meta Cloud] Vídeo normalizado para H.264/AAC: %s -> %s bytes",
            len(content),
            len(converted),
        )
        return converted
    finally:
        for path in (input_path, output_path):
            if not path:
                continue
            try:
                os.unlink(path)
            except OSError:
                logger.debug(
                    "[Meta Cloud] Falha ao limpar vídeo temporário",
                    exc_info=True,
                )


def _store_meta_outbound_media(
    company_id: int,
    filename: str,
    content: bytes,
    mimetype: str,
) -> str:
    """Store a durable tenant-private copy before sending media to Graph."""
    from backend.services.meta_whatsapp_media_storage import (
        build_meta_whatsapp_media_url,
        store_meta_whatsapp_media,
    )

    suffix = Path(str(filename or "")).suffix.lower()
    if (
        not suffix
        or len(suffix) > 16
        or any(not (char.isalnum() or char == ".") for char in suffix)
    ):
        suffix = str(mimetypes.guess_extension(mimetype or "") or "")
    private_filename = f"{uuid.uuid4().hex}{suffix}"
    stored_path = store_meta_whatsapp_media(
        int(company_id),
        private_filename,
        content,
    )
    return build_meta_whatsapp_media_url(int(company_id), stored_path.name)


def _persist_successful_meta_send(
    db: Optional[Session],
    company_id: int,
    phone: str,
    msg_type: str,
    result: Dict[str, Any],
    *,
    content: str = "",
    media_url: Optional[str] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    display_phone_number: Optional[str] = None,
    display_name: Optional[str] = None,
) -> None:
    message_id = _waha_provider_message_id(result)
    if not message_id or db is None or not hasattr(db, "execute"):
        logger.info(
            "[Meta Cloud] Persistencia local delegada ao chamador company=%s type=%s message_id_present=%s",
            company_id,
            msg_type,
            bool(message_id),
        )
        return

    # Rotas interativas que criam uma bolha ``sending`` chamam o provider com
    # ``db=None`` e atualizam a linha exata pelo ID retornado no INSERT. Outros
    # chamadores persistem uma nova linha pelo wamid. Nunca associamos por
    # "mensagem pendente mais recente", pois um envio concorrente poderia
    # capturar a bolha criada por outro fluxo.
    _persist_waha_message(
        db,
        company_id,
        phone,
        content,
        msg_type,
        message_id,
        media_url,
        conversation_id,
        provider=provider or "meta_cloud",
        external_account_id=external_account_id,
        display_phone_number=display_phone_number,
        display_name=display_name,
    )


class WhatsAppConfig:
    """Configuração do WhatsApp para uma empresa"""

    def __init__(self, provider: str, **kwargs):
        self.provider = provider
        self.config = kwargs

    @classmethod
    def from_company(
        cls,
        company_id: int,
        db: Session = None,
        *,
        conversation_id: Optional[int] = None,
        provider: Optional[str] = None,
        external_account_id: Optional[str] = None,
        external_account: Optional[str] = None,
        channel_account_id: Optional[int] = None,
    ) -> Optional['WhatsAppConfig']:
        """Resolve uma conexão WhatsApp ativa da empresa.

        A resolução legada sem seletor preserva a prioridade histórica da API
        Oficial para consumidores somente de leitura. Operações de envio
        bloqueiam essa seleção quando WAHA e Meta coexistem. Novos fluxos devem
        informar ``conversation_id``, ``channel_account_id`` ou ``provider`` +
        ``external_account_id``. ``external_account`` permanece como alias
        temporário. Uma seleção explícita nunca faz fallback para outro provider
        ou outra conta.

        Para Meta, a conta externa é o ``phone_number_id``. Para WAHA, é o
        ``session_name``. ``channel_account_id`` é o ID interno da conta de
        canal. Identidades incompatíveis falham fechado para evitar envio pelo
        canal incorreto.
        """
        provider_aliases = {
            "waha": "waha",
            "qr": "waha",
            "whatsapp_qr": "waha",
            "meta": "meta_cloud",
            "meta_cloud": "meta_cloud",
            "cloud_api": "meta_cloud",
            "whatsapp_cloud": "meta_cloud",
            "official": "meta_cloud",
            "api_official": "meta_cloud",
        }
        provider_selector = str(provider or "").strip().lower().replace("-", "_")
        if provider is not None and not provider_selector:
            logger.warning(
                "Provider WhatsApp explícito vazio company_id=%s",
                company_id,
            )
            return None
        requested_provider = (
            provider_aliases.get(provider_selector) if provider_selector else None
        )
        if provider_selector and requested_provider is None:
            logger.warning(
                "Provider WhatsApp explícito não suportado company_id=%s",
                company_id,
            )
            return None

        supplied_account_selectors = [
            value
            for value in (external_account_id, external_account)
            if value is not None
        ]
        if any(not str(value).strip() for value in supplied_account_selectors):
            logger.warning(
                "Seletor de conta WhatsApp explícito vazio company_id=%s",
                company_id,
            )
            return None
        account_selectors = {
            str(value).strip() for value in supplied_account_selectors
        }
        if len(account_selectors) > 1:
            logger.warning(
                "Seletores de conta WhatsApp conflitantes company_id=%s",
                company_id,
            )
            return None
        requested_account = next(iter(account_selectors), None)

        try:
            requested_conversation_id = (
                int(conversation_id) if conversation_id is not None else None
            )
            requested_channel_account_id = (
                int(channel_account_id)
                if channel_account_id is not None
                else None
            )
        except (TypeError, ValueError):
            logger.warning(
                "Identidade interna WhatsApp inválida company_id=%s",
                company_id,
            )
            return None
        if (
            requested_conversation_id is not None
            and requested_conversation_id <= 0
        ) or (
            requested_channel_account_id is not None
            and requested_channel_account_id <= 0
        ):
            logger.warning(
                "Identidade interna WhatsApp não positiva company_id=%s",
                company_id,
            )
            return None

        # Se db=None, criar uma sessão temporária
        should_close_db = False
        if db is None:
            from backend.db import SessionLocal
            db = SessionLocal()
            should_close_db = True

        try:
            company_data = db.execute(
                text("""
                    SELECT waha_session_name, waha_enabled, operational_status
                    FROM companies
                    WHERE id = :company_id
                """),
                {"company_id": company_id}
            ).fetchone()

            if not company_data:
                logger.warning(f"Empresa {company_id} não encontrada")
                return None

            if company_data.operational_status != "active":
                logger.warning("Empresa %s bloqueada para operação WhatsApp", company_id)
                return None

            resolved_conversation_id = requested_conversation_id
            resolved_channel_account_id = requested_channel_account_id
            conversation_contact_phone = None
            account_context = None
            if requested_conversation_id is not None:
                account_context = db.execute(
                    text("""
                        SELECT wc.id AS conversation_id,
                               wc.channel_account_id,
                               wca.provider,
                               wca.external_account_id,
                               c.phone AS contact_phone
                          FROM whatsapp_conversations wc
                          JOIN whatsapp_channel_accounts wca
                            ON wca.id = wc.channel_account_id
                           AND wca.company_id = wc.company_id
                          JOIN contacts c
                            ON c.id = wc.contact_id
                           AND c.company_id = wc.company_id
                           AND c.client_id = wc.client_id
                         WHERE wc.id = :conversation_id
                           AND wc.company_id = :company_id
                         LIMIT 1
                    """),
                    {
                        "conversation_id": requested_conversation_id,
                        "company_id": company_id,
                    },
                ).fetchone()
            elif requested_channel_account_id is not None:
                account_context = db.execute(
                    text("""
                        SELECT id AS channel_account_id,
                               provider,
                               external_account_id
                          FROM whatsapp_channel_accounts
                         WHERE id = :channel_account_id
                           AND company_id = :company_id
                         LIMIT 1
                    """),
                    {
                        "channel_account_id": requested_channel_account_id,
                        "company_id": company_id,
                    },
                ).fetchone()

            if (
                requested_conversation_id is not None
                or requested_channel_account_id is not None
            ) and account_context is None:
                logger.warning(
                    "Identidade WhatsApp não encontrada na empresa company_id=%s",
                    company_id,
                )
                return None

            if account_context is not None:
                context_provider_selector = (
                    str(account_context.provider or "")
                    .strip()
                    .lower()
                    .replace("-", "_")
                )
                context_provider = provider_aliases.get(
                    context_provider_selector
                )
                context_external_account = str(
                    account_context.external_account_id or ""
                ).strip()
                context_channel_account_id = int(
                    account_context.channel_account_id
                )
                if (
                    context_provider is None
                    or not context_external_account
                    or (
                        requested_provider is not None
                        and requested_provider != context_provider
                    )
                    or (
                        requested_account is not None
                        and requested_account != context_external_account
                    )
                    or (
                        requested_channel_account_id is not None
                        and requested_channel_account_id
                        != context_channel_account_id
                    )
                ):
                    logger.warning(
                        "Identidades WhatsApp explícitas incompatíveis company_id=%s",
                        company_id,
                    )
                    return None
                requested_provider = context_provider
                requested_account = context_external_account
                resolved_channel_account_id = context_channel_account_id
                conversation_contact_phone = str(
                    getattr(account_context, "contact_phone", "") or ""
                ).strip() or None

            waha_config = None
            waha_account = str(company_data.waha_session_name or "").strip()
            if (
                company_data.waha_enabled
                and waha_account
                and (requested_account is None or requested_account == waha_account)
            ):
                from backend.config import WAHA_BASE_URL, WAHA_API_KEY

                waha_config = cls(
                    provider="waha",
                    session_name=waha_account,
                    external_account_id=waha_account,
                    external_account=waha_account,
                    channel_account_id=resolved_channel_account_id,
                    conversation_id=resolved_conversation_id,
                    contact_phone=conversation_contact_phone,
                    base_url=WAHA_BASE_URL,
                    api_key=WAHA_API_KEY,
                )

            cloud_config = None
            # O service aplica status ativo, webhook inscrito e empresa
            # operacional. Uma integração oficial parcialmente cadastrada não
            # interrompe WAHA. Uma seleção WAHA explícita também não consulta ou
            # reconcilia a conexão Meta independente.
            if requested_provider != "waha" and hasattr(db, "query"):
                from backend.services.meta_whatsapp_connection_service import (
                    decrypt_access_token,
                    expire_company_whatsapp_cloud_integration_if_needed,
                    get_active_company_whatsapp_cloud_integration,
                    get_global_configuration,
                )

                expired = expire_company_whatsapp_cloud_integration_if_needed(
                    db,
                    int(company_id),
                    precheck_before_lock=True,
                )
                cloud_integration = get_active_company_whatsapp_cloud_integration(
                    db,
                    int(company_id),
                )
                cloud_account = str(
                    getattr(cloud_integration, "phone_number_id", "") or ""
                ).strip()
                if (
                    not expired
                    and cloud_integration is not None
                    and cloud_account
                    and (
                        requested_account is None
                        or requested_account == cloud_account
                    )
                ):
                    access_token = decrypt_access_token(
                        cloud_integration.access_token_encrypted
                    )
                    global_config = get_global_configuration()
                    logger.info(
                        "Empresa %s usando WhatsApp Cloud API phone_number_id_present=%s",
                        company_id,
                        bool(cloud_integration.phone_number_id),
                    )
                    cloud_config = cls(
                        provider="meta_cloud",
                        access_token=access_token,
                        phone_number_id=cloud_account,
                        external_account_id=cloud_account,
                        external_account=cloud_account,
                        channel_account_id=resolved_channel_account_id,
                        conversation_id=resolved_conversation_id,
                        contact_phone=conversation_contact_phone,
                        waba_id=str(cloud_integration.waba_id),
                        business_id=str(cloud_integration.business_id),
                        display_phone_number=cloud_integration.display_phone_number,
                        verified_name=cloud_integration.verified_name,
                        graph_api_version=global_config.graph_api_version,
                    )

            if requested_provider == "meta_cloud":
                return cloud_config
            if requested_provider == "waha":
                if waha_config is not None:
                    logger.info(
                        "Empresa %s usando WAHA por seleção explícita",
                        company_id,
                    )
                return waha_config

            if requested_account is not None:
                matching_configs = [
                    config
                    for config in (cloud_config, waha_config)
                    if config is not None
                ]
                if len(matching_configs) == 1:
                    return matching_configs[0]
                if len(matching_configs) > 1:
                    logger.warning(
                        "Conta WhatsApp ambígua entre providers company_id=%s",
                        company_id,
                    )
                return None

            # Compatibilidade temporária para consumidores somente de leitura
            # ainda não migrados: ``from_company`` preserva a prioridade
            # Meta-first. O resolvedor de operações remotas lê este marcador e
            # bloqueia o envio sem identidade quando os dois canais coexistem.
            if cloud_config is not None:
                if waha_config is not None:
                    cloud_config.config["implicit_selection_ambiguous"] = True
                return cloud_config
            if waha_config is not None:
                logger.info("Empresa %s usando WAHA", company_id)
                return waha_config

            logger.warning(
                "Empresa %s sem configuração WhatsApp compatível com a seleção",
                company_id,
            )
            return None
        finally:
            # Fechar a sessão temporária se foi criada aqui
            if should_close_db:
                db.close()

    def is_waha(self) -> bool:
        return self.provider == "waha"

    def is_meta_cloud(self) -> bool:
        return self.provider == "meta_cloud"

    def is_zapi(self) -> bool:
        return self.provider == "zapi"

    def is_wppconnect(self) -> bool:
        return self.provider == "wppconnect"


def _phone_identity(value: Any) -> str:
    """Return the stable digit-only identity used by CRM contacts."""

    return re.sub(r"\D", "", str(value or ""))


def _resolve_outbound_whatsapp_config(
    company_id: int,
    db: Optional[Session],
    *,
    phone: Optional[str] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> WhatsAppConfig:
    """Resolve one unambiguous outbound channel.

    Legacy callers may omit selectors while the company has only one active
    provider. Once WAHA and Meta Cloud coexist, an outbound side effect must
    carry the conversation or channel identity instead of inheriting the
    historical Meta-first read preference.
    """

    has_explicit_selector = any(
        value is not None
        for value in (
            conversation_id,
            provider,
            external_account_id,
            channel_account_id,
        )
    )
    if has_explicit_selector:
        config = WhatsAppConfig.from_company(
            company_id,
            db,
            conversation_id=conversation_id,
            provider=provider,
            external_account_id=external_account_id,
            channel_account_id=channel_account_id,
        )
    else:
        # Keep the exact two-argument call for old integrations and test doubles.
        config = WhatsAppConfig.from_company(company_id, db)

    if config is None:
        raise HTTPException(
            status_code=400,
            detail="Configuração WhatsApp não encontrada para o canal informado",
        )

    if (
        not has_explicit_selector
        and config.config.get("implicit_selection_ambiguous") is True
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "Mais de um canal WhatsApp está ativo. Informe a conversa "
                "ou o canal de envio."
            ),
        )

    conversation_phone = config.config.get("contact_phone")
    if conversation_id is not None and phone and conversation_phone:
        requested_phone = _phone_identity(phone)
        expected_phone = _phone_identity(conversation_phone)
        if not requested_phone or requested_phone != expected_phone:
            raise HTTPException(
                status_code=409,
                detail="A conversa WhatsApp não corresponde ao contato informado",
            )
    return config


# ==========================================
# FUNÇÕES UNIFICADAS (Auto-detect provider)
# ==========================================

def _persist_waha_message(
    db: Session,
    company_id: int,
    phone: str,
    content: str,
    msg_type: str,
    message_id: str,
    media_url: str = None,
    conversation_id: Optional[int] = None,
    *,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    display_phone_number: Optional[str] = None,
    display_name: Optional[str] = None,
):
    """
    Persiste uma mensagem enviada sem assumir a propriedade da transação chamadora.
    """
    try:
        conversation_contact_id = None
        resolved_conversation_id = conversation_id
        if not message_id:
            logger.warning("[Persistence] WAHA send sem message_id; persistencia adiada")
            return

        # Savepoint isolates a persistence failure without discarding the
        # caller's pending work; the commit afterwards preserves the historical
        # behavior of this helper (callers rely on it to make the row durable).
        begin = getattr(db, "begin_nested", None)
        if not callable(begin):
            raise RuntimeError("Sessão sem suporte a savepoint")

        with begin():
            if conversation_id is not None:
                conversation_data = db.execute(text("""
                    SELECT wc.client_id,
                           wc.contact_id,
                           c.phone AS contact_phone
                      FROM whatsapp_conversations wc
                      JOIN contacts c
                        ON c.id = wc.contact_id
                       AND c.company_id = wc.company_id
                       AND c.client_id = wc.client_id
                     WHERE wc.id = :conversation_id
                       AND wc.company_id = :company_id
                     LIMIT 1
                """), {
                    "conversation_id": int(conversation_id),
                    "company_id": company_id,
                }).fetchone()
                if conversation_data is None:
                    logger.warning(
                        "[Persistence] Conversa WhatsApp não pertence à empresa "
                        "company=%s conversation=%s",
                        company_id,
                        conversation_id,
                    )
                    return
                target_phone = _phone_identity(phone)
                conversation_phone = _phone_identity(conversation_data.contact_phone)
                if not target_phone or target_phone != conversation_phone:
                    logger.warning(
                        "[Persistence] Telefone incompatível com conversa WhatsApp "
                        "company=%s conversation=%s",
                        company_id,
                        conversation_id,
                    )
                    return
                client_id = int(conversation_data.client_id)
                conversation_contact_id = int(conversation_data.contact_id)
            else:
                normalized_phone = _phone_identity(phone)
                if not normalized_phone:
                    logger.warning(
                        "[Persistence] Telefone inválido para persistência WAHA company=%s",
                        company_id,
                    )
                    return

                if not provider or not external_account_id:
                    logger.warning(
                        "[Persistence] Canal ausente; mensagem WhatsApp não persistida "
                        "company=%s",
                        company_id,
                    )
                    return

                existing = db.execute(text("""
                    SELECT id
                    FROM messages
                    WHERE company_id = :company_id
                      AND zapi_message_id = :message_id
                    LIMIT 1
                """), {
                    "company_id": company_id,
                    "message_id": message_id,
                }).fetchone()
                if existing:
                    logger.info(
                        "[Persistence] Mensagem WhatsApp já registrada company=%s",
                        company_id,
                    )
                    return

                from backend.services.whatsapp_phone_identity import mobile_phone_candidates

                phone_candidates = tuple(dict.fromkeys(
                    mobile_phone_candidates(normalized_phone)
                ))

                def _contact_matches(candidate_phone: str):
                    return db.execute(text("""
                        SELECT id AS contact_id, client_id
                          FROM contacts
                         WHERE company_id = :company_id
                           AND regexp_replace(phone, '\\D', '', 'g') = :phone
                         ORDER BY id ASC
                         LIMIT 2
                    """), {
                        "company_id": int(company_id),
                        "phone": candidate_phone,
                    }).fetchall()

                exact_matches = _contact_matches(normalized_phone)
                selected_contact = None
                if len(exact_matches) == 1:
                    selected_contact = exact_matches[0]
                elif len(exact_matches) > 1:
                    logger.warning(
                        "[Persistence] Contato ambíguo para telefone exato; mensagem "
                        "não persistida company=%s candidates=%s",
                        company_id,
                        len(exact_matches),
                    )
                    return
                else:
                    alias_matches = []
                    for candidate_phone in phone_candidates:
                        if candidate_phone == normalized_phone:
                            continue
                        alias_matches.extend(_contact_matches(candidate_phone))
                    if len(alias_matches) == 1:
                        selected_contact = alias_matches[0]
                    elif len(alias_matches) > 1:
                        logger.warning(
                            "[Persistence] Contatos de telefone equivalente ambíguos; "
                            "mensagem não persistida company=%s candidates=%s",
                            company_id,
                            len(alias_matches),
                        )
                        return

                if selected_contact is not None:
                    client_id = int(selected_contact.client_id)
                    conversation_contact_id = int(selected_contact.contact_id)
                else:
                    owner = db.execute(text("""
                        SELECT client_id
                          FROM client_companies
                         WHERE company_id = :company_id
                         ORDER BY id
                         LIMIT 1
                    """), {"company_id": int(company_id)}).fetchone()
                    if owner is None:
                        logger.warning(
                            "[Persistence] Nenhum cliente associado à empresa; "
                            "mensagem não persistida company=%s",
                            company_id,
                        )
                        return

                    from backend.services.whatsapp_conversation_service import (
                        _automation_contact,
                        resolve_inbound_conversation,
                    )

                    contact = _automation_contact(
                        db,
                        company_id=int(company_id),
                        client_id=int(owner.client_id),
                        contact_id=None,
                        phone=normalized_phone,
                        contact_name=normalized_phone,
                        create_if_missing=True,
                    )
                    client_id = int(contact.client_id)
                    conversation_contact_id = int(contact.id)

                from backend.services.whatsapp_conversation_service import (
                    resolve_inbound_conversation,
                )

                conversation_context = resolve_inbound_conversation(
                    db,
                    company_id=int(company_id),
                    client_id=client_id,
                    contact_id=conversation_contact_id,
                    provider=str(provider),
                    external_account_id=str(external_account_id),
                    display_phone_number=display_phone_number,
                    display_name=display_name,
                )
                resolved_conversation_id = int(conversation_context.conversation_id)
                client_id = int(conversation_context.client_id)
                conversation_contact_id = int(conversation_context.contact_id)

            # Recheck after resolving the conversation, within the same savepoint.
            existing = db.execute(text("""
                SELECT id
                FROM messages
                WHERE company_id = :company_id
                  AND zapi_message_id = :message_id
                LIMIT 1
            """), {
                "company_id": company_id,
                "message_id": message_id,
            }).fetchone()
            if existing:
                logger.info(
                    "[Persistence] Mensagem WhatsApp já registrada company=%s",
                    company_id,
                )
                return

            final_content = content
            if not final_content and media_url:
                final_content = media_url

            db.execute(text("""
                INSERT INTO messages
                (client_id, company_id, contact_phone, message_type, content,
                 from_me, sender_phone, zapi_message_id, conversation_id, timestamp)
                VALUES
                (:client_id, :company_id, :phone, :msg_type, :content,
                 true, 'me', :message_id, :conversation_id, NOW())
            """), {
                "client_id": client_id,
                "company_id": company_id,
                "phone": phone,
                "msg_type": msg_type,
                "content": final_content,
                "message_id": message_id,
                "conversation_id": resolved_conversation_id,
            })

            if resolved_conversation_id is not None:
                db.execute(text("""
                    UPDATE whatsapp_conversations
                       SET last_message_at = NOW(), updated_at = NOW()
                     WHERE id = :conversation_id
                       AND company_id = :company_id
                       AND client_id = :client_id
                """), {
                    "conversation_id": int(resolved_conversation_id),
                    "company_id": int(company_id),
                    "client_id": int(client_id),
                })

            if conversation_contact_id is not None:
                db.execute(text("""
                    UPDATE contacts
                       SET last_message_at = NOW()
                     WHERE id = :contact_id
                       AND client_id = :client_id
                       AND company_id = :company_id
                """), {
                    "contact_id": int(conversation_contact_id),
                    "client_id": int(client_id),
                    "company_id": int(company_id),
                })

        commit = getattr(db, "commit", None)
        if callable(commit):
            commit()
        logger.info(
            "[Persistence] Mensagem WhatsApp registrada company=%s type=%s",
            company_id,
            msg_type,
        )

    except Exception as exc:
        safe_error = RuntimeError(
            f"Falha de persistência WhatsApp ({type(exc).__name__})"
        )
        logger.exception(
            "[Persistence] Falha ao salvar mensagem WhatsApp company=%s type=%s",
            company_id,
            msg_type,
            exc_info=(RuntimeError, safe_error, exc.__traceback__),
        )

@_serialize_company_message_operation
def send_text(
    company_id: int,
    phone: str,
    message: str,
    db: Session,
    human_mode: bool = False,
    response_delay_seconds: int = 0,
    reply_to: Optional[str] = None,
    before_provider_request: Optional[Callable[[], None]] = None,
    persist_message: bool = True,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia mensagem de texto usando o provider configurado para a empresa.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if _config_is_meta_cloud(config):
        try:
            delay_seconds = _normalize_response_delay_seconds(response_delay_seconds)
            if delay_seconds:
                time.sleep(delay_seconds)
            _run_before_provider_request(before_provider_request)
            result = _meta_client(config).send_text(
                phone,
                message,
                reply_to=reply_to,
            )
            if persist_message:
                _persist_successful_meta_send(
                    db,
                    company_id,
                    phone,
                    "text",
                    result,
                    content=message,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar texto", exc) from exc

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )
            _apply_waha_response_delay(
                client=client,
                session_name=config.config["session_name"],
                phone=phone,
                delay_seconds=response_delay_seconds,
            )
            _run_before_provider_request(before_provider_request)
            result = client.send_text(
                session=config.config["session_name"],
                phone=phone,
                text=message,
                reply_to=reply_to,
            )

            if persist_message:
                _persist_successful_waha_send(
                    db,
                    company_id,
                    phone,
                    "text",
                    result,
                    content=message,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )

            return result
        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar texto via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        _run_before_provider_request(before_provider_request)
        return zapi_utils.send_text_to_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            phone=phone,
            message=message,
            company_id=company_id,
            human_mode=human_mode
        )

        if db:
             # Z-API utils já salva? Verificar. Se não, salvar.
             # Por consistência, vamos salvar aqui também, mas precisa cuidar com duplicação.
             # O ideal é que o provider abstraia. Assumindo que zapi_utils NÃO salva (ou que queremos uniformizar).
             # Mas wait, ZAPI utils geralmente retorna direto.
             pass
        return result
    elif config.is_wppconnect():
        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            _run_before_provider_request(before_provider_request)
            return client.send_text(phone, message)
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao enviar texto via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_message_operation
def send_contact_card(
    company_id: int,
    phone: str,
    contacts: list[Dict[str, Any]],
    db: Session = None,
    reply_to: Optional[str] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia card de contato pelo provider configurado.

    WAHA é o provider operacional para cards de contato. A persistência local
    segue o padrão dos outros envios WAHA: o callback fromMe grava a mensagem.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    normalized_contacts = [contact for contact in (contacts or []) if isinstance(contact, dict)]
    if not normalized_contacts:
        raise HTTPException(status_code=400, detail="Contato não informado")

    if _config_is_meta_cloud(config):
        try:
            result = _meta_client(config).send_contacts(
                phone,
                normalized_contacts,
                reply_to=reply_to,
            )
            first_contact = normalized_contacts[0]
            contact_label = str(
                first_contact.get("fullName")
                or first_contact.get("displayName")
                or first_contact.get("name")
                or "Contato"
            )
            _persist_successful_meta_send(
                db,
                company_id,
                phone,
                "contact",
                result,
                content=contact_label,
                conversation_id=config.config.get("conversation_id"),
                **_persistence_channel_context(config),
            )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar contato", exc) from exc

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"],
            )
            result = client.send_contact_vcard(
                session=config.config["session_name"],
                phone=phone,
                contacts=normalized_contacts,
                reply_to=reply_to,
            )

            contact_label = ""
            first_contact = normalized_contacts[0]
            contact_label = str(
                first_contact.get("fullName")
                or first_contact.get("name")
                or first_contact.get("displayName")
                or "Contato"
            )
            _persist_successful_waha_send(
                db,
                company_id,
                phone,
                "contact",
                result,
                content=contact_label,
                conversation_id=config.config.get("conversation_id"),
                **_persistence_channel_context(config),
            )

            return result
        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar contato via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    raise HTTPException(
        status_code=501,
        detail="Envio de card de contato nao e suportado pelo provider ativo",
    )


@_serialize_company_message_operation
def send_template(
    company_id: int,
    phone: str,
    template_name: str,
    language_code: str,
    db: Session = None,
    components: Optional[list[Dict[str, Any]]] = None,
    persist_message: bool = True,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
    before_provider_request: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Envia um template aprovado; necessario fora da janela de atendimento."""
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )
    if not _config_is_meta_cloud(config):
        raise HTTPException(
            status_code=501,
            detail="Templates oficiais exigem uma conexao WhatsApp Cloud ativa",
        )
    try:
        _run_before_provider_request(before_provider_request)
        result = _meta_client(config).send_template(
            phone,
            template_name,
            language_code,
            components=components,
        )
        if persist_message:
            rendered_body = _render_sent_template_body(
                db,
                company_id=company_id,
                template_name=template_name,
                language_code=language_code,
                outbound_components=components,
            )
            _persist_successful_meta_send(
                db,
                company_id,
                phone,
                "template",
                result,
                content=rendered_body or template_name,
                conversation_id=config.config.get("conversation_id"),
                **_persistence_channel_context(config),
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _meta_http_error("enviar template", exc) from exc


def _render_sent_template_body(
    db: Optional[Session],
    *,
    company_id: int,
    template_name: str,
    language_code: str,
    outbound_components: Optional[list[Dict[str, Any]]],
) -> Optional[str]:
    """Renderiza o corpo aprovado com os valores que foram enviados à Meta."""

    if db is None:
        return None
    try:
        from backend.services import meta_whatsapp_chat_service as chat_service

        template = chat_service.find_approved_template(
            db,
            company_id=int(company_id),
            template_name=template_name,
            language_code=language_code,
        )
        outbound_by_type = {
            str(component.get("type") or "").strip().upper(): component
            for component in (outbound_components or [])
            if isinstance(component, dict)
        }
        raw_components = [
            component
            for component in (template.get("components") or [])
            if isinstance(component, dict)
        ]
        dynamic_components = [
            component
            for component in raw_components
            if str(component.get("type") or "").strip().upper() in {"HEADER", "BODY"}
            and chat_service.TEMPLATE_VARIABLE_PATTERN.search(
                str(component.get("text") or "")
            )
        ]

        parameter_format = str(
            template.get("parameter_format") or "POSITIONAL"
        ).strip().upper()
        if parameter_format == "NAMED":
            parameters: Dict[str, str] = {}
            for component in dynamic_components:
                component_type = str(component.get("type") or "").strip().upper()
                sent_component = outbound_by_type.get(component_type, {})
                for parameter in sent_component.get("parameters") or []:
                    if not isinstance(parameter, dict):
                        continue
                    name = str(parameter.get("parameter_name") or "").strip()
                    if name:
                        parameters[name] = str(parameter.get("text") or "")
        else:
            if len(dynamic_components) > 1:
                return None
            parameters = []
            if dynamic_components:
                component_type = str(
                    dynamic_components[0].get("type") or ""
                ).strip().upper()
                sent_component = outbound_by_type.get(component_type, {})
                parameters = [
                    str(parameter.get("text") or "")
                    for parameter in (sent_component.get("parameters") or [])
                    if isinstance(parameter, dict)
                ]

        button_url_parameters: Dict[str, str] = {}
        header_media_id = None
        header_media_type = None
        header_media_filename = None
        for component in outbound_components or []:
            if not isinstance(component, dict):
                continue
            component_type = str(component.get("type") or "").strip().upper()
            if component_type == "BUTTON" and str(
                component.get("sub_type") or ""
            ).strip().lower() == "url":
                sent_parameters = component.get("parameters") or []
                if sent_parameters and isinstance(sent_parameters[0], dict):
                    button_url_parameters[str(component.get("index") or "0")] = str(
                        sent_parameters[0].get("text") or ""
                    )
            elif component_type == "HEADER":
                sent_parameters = component.get("parameters") or []
                if sent_parameters and isinstance(sent_parameters[0], dict):
                    sent_parameter = sent_parameters[0]
                    for media_type in ("image", "video", "document"):
                        media = sent_parameter.get(media_type)
                        if isinstance(media, dict):
                            header_media_id = str(media.get("id") or "") or None
                            header_media_type = media_type.upper()
                            header_media_filename = str(media.get("filename") or "") or None
                            break

        _built_components, rendered_body = chat_service.build_template_components(
            template,
            parameters,
            button_url_parameters=button_url_parameters,
            header_media_id=header_media_id,
            header_media_type=header_media_type,
            header_media_filename=header_media_filename,
        )
        return rendered_body or None
    except Exception as exc:
        safe_error = RuntimeError(
            f"Falha ao renderizar template ({type(exc).__name__})"
        )
        logger.exception(
            "[Persistence] Renderização do template indisponível company=%s",
            company_id,
            exc_info=(RuntimeError, safe_error, exc.__traceback__),
        )
        return None


@_serialize_company_message_operation
def send_audio(
    company_id: int,
    phone: str,
    audio_bytes: Optional[bytes] = None,
    audio_path: Optional[str] = None,
    db: Session = None,
    before_provider_request: Optional[Callable[[], None]] = None,
    persist_message: bool = True,
    voice: bool = False,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia áudio usando o provider configurado para a empresa.

    Note:
        WAHA recebe bytes como base64 para evitar dependência de URL pública
        temporária entre worker e backend.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if _config_is_meta_cloud(config):
        try:
            media_bytes = _read_media_bytes(
                audio_bytes,
                audio_path,
                "Audio",
                db=db,
                company_id=company_id,
            )
            mimetype = _detect_media_mimetype("audio", media_bytes, audio_path)
            filename = Path(audio_path).name if audio_path else _audio_filename_for_mime(mimetype)
            private_media_url = (
                _store_meta_outbound_media(
                    company_id,
                    filename,
                    media_bytes,
                    mimetype,
                )
                if persist_message
                else None
            )
            result = _meta_client(config).send_audio(
                phone,
                media_bytes,
                mimetype,
                filename=filename,
                voice=voice,
                before_provider_request=before_provider_request,
            )
            if persist_message:
                _persist_successful_meta_send(
                    db,
                    company_id,
                    phone,
                    "audio",
                    result,
                    content=private_media_url or "",
                    media_url=private_media_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar audio", exc) from exc

    if config.is_waha():
        if not audio_bytes and audio_path:
            try:
                with open(audio_path, "rb") as f:
                    audio_bytes = f.read()
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Erro ao ler arquivo de áudio: {str(e)}")

        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Áudio não informado")

        try:
            audio_format = _detect_audio_mime(audio_bytes)
            if not audio_format.startswith("audio/"):
                logger.warning(
                    "[send_audio WAHA] Formato não reconhecido (%s); usando audio/mpeg como fallback",
                    audio_format,
                )
                audio_format = "audio/mpeg"
            filename = _audio_filename_for_mime(audio_format)
            audio_base64 = base64.b64encode(audio_bytes).decode("ascii")

            logger.info(
                "[send_audio WAHA] Enviando áudio base64 para empresa %s como %s (%s, %s bytes)",
                company_id,
                filename,
                audio_format,
                len(audio_bytes),
            )

            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )

            _run_before_provider_request(before_provider_request)
            result = client.send_voice_base64(
                session=config.config["session_name"],
                phone=phone,
                audio_data=audio_base64,
                filename=filename,
                mimetype=audio_format,
            )

            if persist_message:
                _persist_successful_waha_send(
                    db,
                    company_id,
                    phone,
                    "audio",
                    result,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )

            return result

        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar áudio via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))
        except Exception as e:
            logger.error(f"Erro ao processar áudio para WAHA: {e}")
            raise HTTPException(status_code=500, detail=f"Erro ao processar áudio: {str(e)}")

    elif config.is_zapi():
        _run_before_provider_request(before_provider_request)
        return zapi_utils.send_audio_to_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            phone=phone,
            audio_bytes=audio_bytes,
            company_id=company_id
        )
    elif config.is_wppconnect():
        # Se não tem bytes mas tem path, ler
        if not audio_bytes and audio_path:
             try:
                with open(audio_path, "rb") as f:
                    audio_bytes = f.read()
             except Exception as e:
                raise HTTPException(status_code=500, detail=f"Erro ao ler arquivo de áudio: {str(e)}")

        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            _run_before_provider_request(before_provider_request)
            return client.send_audio(phone, audio_bytes=audio_bytes)
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao enviar áudio via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_message_operation
def send_image(
    company_id: int,
    phone: str,
    image_bytes: Optional[bytes] = None,
    image_path: Optional[str] = None,
    db: Session = None,
    caption: Optional[str] = None,
    persist_message: bool = True,
    before_provider_request: Optional[Callable[[], None]] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia imagem usando o provider configurado para a empresa.

    Envia imagem usando o provider configurado para a empresa.

    Note:
        WAHA requer URL pública.
        - Se image_path fornecido: gera URL pública direta.
        - Se apenas image_bytes: salva arquivo e gera URL.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if _config_is_meta_cloud(config):
        try:
            media_bytes = _read_media_bytes(
                image_bytes,
                image_path,
                "Imagem",
                db=db,
                company_id=company_id,
            )
            mimetype = _detect_media_mimetype("image", media_bytes, image_path)
            filename = Path(image_path).name if image_path else "image"
            private_media_url = (
                _store_meta_outbound_media(
                    company_id,
                    filename,
                    media_bytes,
                    mimetype,
                )
                if persist_message
                else None
            )
            result = _meta_client(config).send_image(
                phone,
                media_bytes,
                mimetype,
                filename=filename,
                caption=caption,
                before_provider_request=before_provider_request,
            )
            if persist_message:
                _persist_successful_meta_send(
                    db,
                    company_id,
                    phone,
                    "image",
                    result,
                    content=private_media_url or "",
                    media_url=private_media_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar imagem", exc) from exc

    if config.is_waha():
        # Prepare a URL completely before the single remote request. A failure
        # after calling WAHA is ambiguous and must never trigger a second send.
        image_url = ""
        if image_path:
            try:
                if not Path(image_path).is_file():
                    raise OSError("arquivo de imagem não encontrado")
                image_url = get_public_media_url(image_path, company_id)
                if not image_url:
                    raise ValueError("URL pública da imagem não foi gerada")
                logger.info("[send_image WAHA] Usando arquivo existente")
            except Exception as exc:
                logger.warning(
                    "[send_image WAHA] Preparação por caminho falhou; usando bytes antes do envio: %s",
                    exc,
                )
                if image_bytes is None:
                    try:
                        with open(image_path, "rb") as image_file:
                            image_bytes = image_file.read()
                    except OSError as read_exc:
                        raise HTTPException(
                            status_code=400,
                            detail="Não foi possível ler o arquivo de imagem",
                        ) from read_exc

        try:
            if not image_url:
                if not image_bytes:
                    raise HTTPException(status_code=400, detail="Imagem não informada")
                from backend.utils.media_storage import save_image_and_get_url

                logger.info("[send_image WAHA] Salvando imagem para empresa %s", company_id)
                _file_path, image_url = save_image_and_get_url(
                    image_bytes=image_bytes,
                    company_id=company_id,
                )
                if not image_url:
                    raise HTTPException(
                        status_code=500,
                        detail="Não foi possível preparar a imagem para envio",
                    )
            logger.info("[send_image WAHA] URL pública gerada: present=%s", bool(image_url))

            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )
            _run_before_provider_request(before_provider_request)
            result = client.send_image(
                session=config.config["session_name"],
                phone=phone,
                image_url=image_url,
                caption=caption
            )

            if persist_message:
                _persist_successful_waha_send(
                    db,
                    company_id,
                    phone,
                    "image",
                    result,
                    content=caption or "",
                    media_url=image_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )

            return result

        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar imagem via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Erro ao processar imagem para WAHA: {e}")
            raise HTTPException(status_code=500, detail=f"Erro ao processar imagem: {str(e)}")

    elif config.is_zapi():
        # Se não tem bytes mas tem path, ler
        if not image_bytes and image_path:
             try:
                with open(image_path, "rb") as f:
                    image_bytes = f.read()
             except Exception as e:
                raise HTTPException(status_code=500, detail=f"Erro ao ler arquivo de imagem: {str(e)}")

        # Chama a função Z-API existente em webhook.py
        from backend.routes.webhook import send_image_to_zapi, WhatsAppSendImageBody
        import base64

        image_base64 = base64.b64encode(image_bytes).decode('utf-8')
        image_content = f"data:image/jpeg;base64,{image_base64}"

        return send_image_to_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            body=WhatsAppSendImageBody(phone=phone, image=image_content)
        )
    elif config.is_wppconnect():
        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            return client.send_image(phone, image_bytes=image_bytes, caption=caption)
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao enviar imagem via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_message_operation
def send_video(
    company_id: int,
    phone: str,
    video_bytes: Optional[bytes] = None,
    video_path: Optional[str] = None,
    db: Session = None,
    caption: Optional[str] = None,
    persist_message: bool = True,
    before_provider_request: Optional[Callable[[], None]] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
    video_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Envia vídeo usando o provider configurado para a empresa.

    Args:
        company_id: ID da empresa
        phone: Telefone do destinatário
        video_bytes: Bytes do vídeo (usado por Z-API)
        video_path: Caminho do arquivo de vídeo (usado por WAHA e WPPConnect via URL)
        db: Sessão do banco de dados
        caption: Legenda do vídeo

    Note:
        - WAHA: Usa video_path e envia via URL pública (SEM TIMEOUT!) ✅
        - Z-API: Usa video_bytes e envia via base64
        - WPPConnect: Prefere video_path mas tem limitação de 4 MB
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if _config_is_meta_cloud(config):
        if video_url:
            raise HTTPException(
                status_code=400,
                detail="A conexão oficial não aceita vídeo por URL externa",
            )
        try:
            media_bytes = _read_media_bytes(
                video_bytes,
                video_path,
                "Video",
                db=db,
                company_id=company_id,
            )
            media_bytes = _normalize_meta_video(media_bytes)
            mimetype = "video/mp4"
            filename = "video.mp4"
            private_media_url = (
                _store_meta_outbound_media(
                    company_id,
                    filename,
                    media_bytes,
                    mimetype,
                )
                if persist_message
                else None
            )
            result = _meta_client(config).send_video(
                phone,
                media_bytes,
                mimetype,
                filename=filename,
                caption=caption,
                before_provider_request=before_provider_request,
            )
            if persist_message:
                _persist_successful_meta_send(
                    db,
                    company_id,
                    phone,
                    "video",
                    result,
                    content=private_media_url or "",
                    media_url=private_media_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar video", exc) from exc

    if config.is_waha():
        # Backward-compatible normalization for old internal callers that used
        # ``video_path`` for both local paths and URLs.
        if (
            not video_url
            and video_path
            and str(video_path).strip().lower().startswith(("http://", "https://"))
        ):
            video_url = str(video_path).strip()
            video_path = None

        if video_url and video_path:
            raise HTTPException(
                status_code=400,
                detail="Informe o vídeo por caminho ou URL, não pelos dois formatos",
            )
        if video_url:
            resolved_video_url = validate_waha_video_url(video_url, company_id)
        elif video_path:
            if not Path(video_path).is_file():
                raise HTTPException(status_code=400, detail="Arquivo de vídeo não encontrado")
            resolved_video_url = validate_waha_video_url(
                get_public_media_url(video_path, company_id),
                company_id,
            )
        else:
            raise HTTPException(status_code=400, detail="Vídeo não informado")

        try:
            logger.info(
                "[send_video WAHA] Enviando vídeo via URL autorizada: present=%s",
                bool(resolved_video_url),
            )

            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )

            _run_before_provider_request(before_provider_request)
            result = client.send_video(
                session=config.config["session_name"],
                phone=phone,
                video_url=resolved_video_url,
                caption=caption,
                timeout=120  # 2 minutos para o WAHA baixar e processar
            )

            if persist_message:
                _persist_successful_waha_send(
                    db,
                    company_id,
                    phone,
                    "video",
                    result,
                    content=caption or "",
                    media_url=resolved_video_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )

            return result

        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar vídeo via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        # Z-API usa bytes e envia via base64
        if not video_bytes:
            raise ValueError("video_bytes é obrigatório para Z-API")

        from backend.routes.webhook import send_video_to_zapi, WhatsAppSendVideoBody
        import base64

        video_base64 = base64.b64encode(video_bytes).decode('utf-8')
        video_content = f"data:video/mp4;base64,{video_base64}"

        return send_video_to_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            body=WhatsAppSendVideoBody(phone=phone, video=video_content)
        )

    elif config.is_wppconnect():
        # WPPConnect tem limitação conhecida com vídeos grandes
        # Issue: https://github.com/wppconnect-team/wa-js/issues/2681
        # Recomendação: vídeos < 4 MB
        # Usando base64 (URL não funciona devido a problemas de rede)

        if not video_bytes:
            raise ValueError("video_bytes é obrigatório para WPPConnect")

        try:
            # Verificar tamanho do vídeo
            file_size_mb = len(video_bytes) / (1024 * 1024)
            logger.info(f"[send_video] Tamanho do vídeo: {file_size_mb:.2f} MB")

            # LIMITAÇÃO CONHECIDA DO WPPCONNECT
            if file_size_mb > 4.0:
                error_msg = (
                    f"Vídeo muito grande ({file_size_mb:.2f} MB) para WPPConnect. "
                    f"Limite recomendado: 4 MB. "
                    f"Issue conhecida: https://github.com/wppconnect-team/wa-js/issues/2681"
                )
                logger.error(f"[send_video] {error_msg}")
                raise HTTPException(
                    status_code=413,  # Payload Too Large
                    detail=error_msg
                )

            logger.info(f"[send_video] WPPConnect usando base64 (timeout 180s)")

            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )

            # Enviar via base64
            return client.send_video(phone, video_bytes=video_bytes, caption=caption)

        except WPPConnectSDKError as e:
            logger.error(f"Erro ao enviar vídeo via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_message_operation
def send_document(
    company_id: int,
    phone: str,
    document_bytes: Optional[bytes] = None,
    document_path: Optional[str] = None,
    filename: str = "document.pdf",
    mimetype: Optional[str] = None,
    caption: Optional[str] = None,
    db: Session = None,
    persist_message: bool = True,
    before_provider_request: Optional[Callable[[], None]] = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Envia documento pelo provider selecionado sem aceitar URLs arbitrárias."""

    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )
    safe_filename = sanitize_document_filename(filename)
    if _config_is_meta_cloud(config):
        clean_mimetype = validate_document_mimetype(
            mimetype or mimetypes.guess_type(safe_filename)[0] or "",
            safe_filename,
        )
        try:
            media_bytes = _read_media_bytes(
                document_bytes,
                document_path,
                "Documento",
                db=db,
                company_id=company_id,
            )
            private_media_url = (
                _store_meta_outbound_media(
                    company_id,
                    safe_filename,
                    media_bytes,
                    clean_mimetype,
                )
                if persist_message
                else None
            )
            result = _meta_client(config).send_document(
                phone,
                media_bytes,
                clean_mimetype,
                filename=safe_filename,
                caption=caption,
                before_provider_request=before_provider_request,
            )
            if persist_message:
                _persist_successful_meta_send(
                    db,
                    company_id,
                    phone,
                    "file",
                    result,
                    content=private_media_url or safe_filename,
                    media_url=private_media_url,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar documento", exc) from exc

    if config.is_waha():
        clean_mimetype = normalize_waha_document_mimetype(
            mimetype or mimetypes.guess_type(safe_filename)[0] or "",
            safe_filename,
        )
        media_bytes = _read_waha_document_bytes(document_bytes, document_path)
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"],
            )
            _run_before_provider_request(before_provider_request)
            result = client.send_file(
                session=config.config["session_name"],
                phone=phone,
                file_data=base64.b64encode(media_bytes).decode("ascii"),
                filename=safe_filename,
                mimetype=clean_mimetype,
                caption=caption,
            )
            if persist_message:
                _persist_successful_waha_send(
                    db,
                    company_id,
                    phone,
                    "file",
                    result,
                    content=safe_filename,
                    media_url=None,
                    conversation_id=config.config.get("conversation_id"),
                    **_persistence_channel_context(config),
                )
            return result
        except HTTPException:
            raise
        except (WAHAException, WAHAConnectionError) as exc:
            logger.error("Erro ao enviar documento via WAHA: %s", exc)
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    raise HTTPException(
        status_code=501,
        detail="Documentos não são suportados pelo provider selecionado",
    )


@_serialize_company_message_operation
def send_poll(
    company_id: int,
    data: Any,
    db: Session,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia enquete usando o provider configurado para a empresa.

    Args:
        company_id: ID da empresa
        data: Dicionário com dados da enquete (phone, message, poll, etc.)
        db: Sessão do banco de dados
    """
    target_phone = (
        data.get("phone")
        if isinstance(data, dict)
        else getattr(data, "phone", None)
    )
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=target_phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        raise HTTPException(
            status_code=501,
            detail="Enquetes ainda nao sao suportadas pela conexao oficial",
        )

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )

            # Extrair dados da enquete
            phone = data.get('phone', '')
            message = data.get('message', '')
            poll_options = data.get('poll', [])
            poll_max_options = data.get('pollMaxOptions', 1)  # escolha única por padrão

            # Se poll_options for lista de objetos com 'name', extrair apenas os nomes
            if poll_options and isinstance(poll_options[0], dict):
                poll_options = [opt.get('name', str(opt)) for opt in poll_options]

            return client.send_poll(
                session=config.config["session_name"],
                phone=phone,
                poll_name=message,
                poll_options=poll_options,
                multiple_answers=(poll_max_options > 1)
            )

        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar enquete via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        return zapi_utils.send_poll(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            data=data
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Enquetes não são suportadas pelo WPPConnect no momento"
        )


@_serialize_company_message_operation
def delete_message(
    company_id: int,
    data: Any,
    db: Session,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> bool:
    """
    Deleta mensagem usando o provider configurado para a empresa.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        raise HTTPException(
            status_code=501,
            detail="Excluir mensagens nao e suportado pela conexao oficial",
        )

    if config.is_zapi():
        return zapi_utils.delete_message(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            data=data
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Deletar mensagens não é suportado pelo WPPConnect no momento"
        )


@_serialize_company_message_operation
def send_reaction(
    company_id: int,
    data: Any,
    db: Session,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia reação usando o provider configurado para a empresa.
    """
    message_id = data.get("messageId") if isinstance(data, dict) else getattr(data, "messageId", None)
    reaction = data.get("reaction", "") if isinstance(data, dict) else getattr(data, "reaction", "")
    target_phone = (
        data.get("phone")
        if isinstance(data, dict)
        else getattr(data, "phone", None)
    )
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=target_phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    selected_message = None
    if conversation_id is not None:
        if db is None or not message_id:
            raise HTTPException(
                status_code=400,
                detail="Mensagem da conversa não informada",
            )
        selected_message = db.execute(text("""
            SELECT contact_phone
              FROM messages
             WHERE company_id = :company_id
               AND conversation_id = :conversation_id
               AND zapi_message_id = :message_id
             LIMIT 1
        """), {
            "company_id": company_id,
            "conversation_id": int(conversation_id),
            "message_id": message_id,
        }).fetchone()
        if selected_message is None:
            raise HTTPException(
                status_code=404,
                detail="Mensagem não pertence à conversa WhatsApp selecionada",
            )
        stored_phone = str(selected_message.contact_phone or "").strip()
        if target_phone and _phone_identity(target_phone) != _phone_identity(stored_phone):
            raise HTTPException(
                status_code=409,
                detail="Mensagem não corresponde ao contato informado",
            )
        target_phone = target_phone or stored_phone

    if config.is_meta_cloud():
        phone = target_phone
        if not phone and db is not None and message_id:
            row = db.execute(text("""
                SELECT contact_phone
                  FROM messages
                 WHERE company_id = :company_id
                   AND zapi_message_id = :message_id
                 LIMIT 1
            """), {
                "company_id": company_id,
                "message_id": message_id,
            }).fetchone()
            phone = row.contact_phone if row else None
        if not phone:
            raise HTTPException(status_code=400, detail="Contato da mensagem nao encontrado")
        try:
            return _meta_client(config).send_reaction(phone, message_id, reaction)
        except HTTPException:
            raise
        except Exception as exc:
            raise _meta_http_error("enviar reacao", exc) from exc

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )
            return client.send_reaction(
                session=config.config["session_name"],
                message_id=message_id,
                reaction=reaction,
            )
        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar reação via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))
    elif config.is_zapi():
        return zapi_utils.send_reaction(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            data=data
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Reações não são suportadas pelo WPPConnect no momento"
        )


@_serialize_company_message_operation
def remove_reaction(
    company_id: int,
    data: Any,
    db: Session,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Remove reação usando o provider configurado para a empresa.
    """
    target_phone = (
        data.get("phone")
        if isinstance(data, dict)
        else getattr(data, "phone", None)
    )
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=target_phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        payload = dict(data) if isinstance(data, dict) else {
            "messageId": getattr(data, "messageId", None),
            "phone": getattr(data, "phone", None),
        }
        payload["reaction"] = ""
        return send_reaction(
            company_id,
            payload,
            db,
            conversation_id=conversation_id,
            provider=provider,
            external_account_id=external_account_id,
            channel_account_id=channel_account_id,
        )
    if config.is_waha():
        payload = dict(data) if isinstance(data, dict) else {
            "messageId": getattr(data, "messageId", None),
        }
        payload["reaction"] = ""
        return send_reaction(
            company_id,
            payload,
            db,
            conversation_id=conversation_id,
            provider=provider,
            external_account_id=external_account_id,
            channel_account_id=channel_account_id,
        )
    elif config.is_zapi():
        return zapi_utils.remove_reaction(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            data=data
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Remover reações não é suportado pelo WPPConnect no momento"
        )


@_serialize_company_message_operation
def send_nps_poll(
    company_id: int,
    data: Any,
    db: Session,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia enquete NPS usando o provider configurado para a empresa.

    Args:
        company_id: ID da empresa
        data: Dicionário com dados NPS (phone, question, campaign_name, etc.)
        db: Sessão do banco de dados
    """
    target_phone = (
        data.get("phone")
        if isinstance(data, dict)
        else getattr(data, "phone", None)
    )
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=target_phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        raise HTTPException(
            status_code=501,
            detail="NPS por enquete ainda nao e suportado pela conexao oficial",
        )

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )

            # Extrair dados do NPS
            phone = data.get('phone', '')
            question = data.get('question', 'De 0 a 10, como você avalia nosso atendimento?')
            scale_type = data.get('scale_type', 'stars')  # compatibilidade com Z-API
            delay_message = data.get('delayMessage')

            result = client.send_nps_poll(
                session=config.config["session_name"],
                phone=phone,
                question=question,
                scale_type=scale_type,
                delay_message=delay_message
            )

            # 🔍 DEBUG: Analisar resposta do WAHA para entender o formato
            logger.info("[WhatsAppProvider] WAHA send_nps_poll resultado recebido: present=%s", bool(result))
            logger.info(f"[WhatsAppProvider] WAHA send_nps_poll chaves: {list(result.keys()) if result else 'None'}")

            # WAHA retorna objeto WAMessage com campo 'id' (confirmado pelo OpenAPI.json)
            if result and 'id' in result:
                logger.info(f"[WhatsAppProvider] WAHA NPS message ID encontrado: {result['id']}")
            else:
                logger.warning("[WhatsAppProvider] WAHA NPS sem ID na resposta")

            return result

        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao enviar NPS via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        return zapi_utils.send_nps_poll(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            data=data
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Enquetes NPS não são suportadas pelo WPPConnect no momento"
        )


def get_instance_status(
    company_id: int,
    db: Session,
    *,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Obtém status da instância usando o provider configurado.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        try:
            phone = _meta_client(config).get_phone_status()
            phone_status = str(phone.get("status") or "UNKNOWN").strip().upper()
            return {
                "connected": phone_status == "CONNECTED",
                "status": phone_status,
                "provider": "meta_cloud",
                "phone_number_id": config.config["phone_number_id"],
                "display_phone_number": phone.get("display_phone_number")
                or config.config.get("display_phone_number"),
                "verified_name": phone.get("verified_name")
                or config.config.get("verified_name"),
                "quality_rating": phone.get("quality_rating"),
                "code_verification_status": phone.get("code_verification_status"),
                "platform_type": phone.get("platform_type"),
            }
        except Exception as exc:
            raise _meta_http_error("consultar status", exc) from exc

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )
            session = client.get_session(config.config["session_name"])
            return {
                "connected": session.status.value == "WORKING",
                "status": session.status.value,
                "session": session.name,
                "engine": session.engine.value,
                "me": session.me
            }
        except WAHAException as e:
            if "404" in str(e) or "Not Found" in str(e):
                logger.info(f"[WAHA Status] Sessão '{config.config['session_name']}' não existe")
                return {
                    "connected": False,
                    "status": "NOT_FOUND",
                    "session": config.config["session_name"],
                    "engine": "GOWS",
                    "me": None,
                    "message": "Sessão não encontrada. Use 'Iniciar Sessão' para criar uma nova sessão."
                }
            else:
                logger.error(f"Erro ao obter status via WAHA: {e}")
                raise HTTPException(status_code=500, detail=str(e))
        except WAHAConnectionError as e:
            logger.error(f"Erro de conexão WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        from backend.routes.webhook import get_instance_status_from_zapi
        return get_instance_status_from_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            client_token=CLIENT_TOKEN
        )
    elif config.is_wppconnect():
        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            status = client.get_session_status()
            return {
                "connected": status.get("status") == "CONNECTED",
                "status": status.get("status"),
                "session": config.config["session_name"]
            }
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao obter status via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_remote_operation
def get_qrcode(
    company_id: int,
    db: Session,
    *,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> str:
    """
    Obtém QR Code usando o provider configurado.

    Returns:
        Base64 PNG do QR Code (data:image/png;base64,...)
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        raise HTTPException(
            status_code=501,
            detail="A conexao oficial nao utiliza QR Code",
        )

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )

            # Verificar status da sessão primeiro
            from backend.integrations.waha_sdk import SessionStatus
            session = client.get_session(config.config["session_name"])

            logger.info(f"[WAHA QR] Status atual da sessão: {session.status.value}")

            # Se a sessão está FAILED, fazer restart primeiro
            if session.status == SessionStatus.FAILED:
                logger.warning(f"[WAHA QR] Sessão em FAILED, fazendo restart...")
                client.restart_session(config.config["session_name"])

                # Aguardar alguns segundos para o restart
                import time
                time.sleep(3)

                # Verificar status novamente
                session = client.get_session(config.config["session_name"])
                logger.info(f"[WAHA QR] Status após restart: {session.status.value}")

            # Se já está WORKING (conectado), retornar erro apropriado
            if session.status == SessionStatus.WORKING:
                raise HTTPException(
                    status_code=400,
                    detail="WhatsApp já está conectado. Desconecte primeiro para gerar novo QR Code."
                )

            # Tentar obter QR Code
            qr_code = client.get_qr_code(config.config["session_name"])
            if not qr_code:
                raise HTTPException(
                    status_code=400,
                    detail="QR Code não disponível. Tente novamente em alguns segundos."
                )
            return qr_code

        except HTTPException:
            raise
        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao obter QR Code via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        from backend.routes.webhook import get_qrcode_from_zapi
        return get_qrcode_from_zapi(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            client_token=CLIENT_TOKEN
        )
    elif config.is_wppconnect():
        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            qr_code = client.get_qr_code()
            if not qr_code:
                raise HTTPException(
                    status_code=400,
                    detail="QR Code não disponível. Sessão já conectada ou erro ao gerar."
                )
            return qr_code
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao obter QR Code via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


def get_device_data(
    company_id: int,
    db: Session,
    *,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Obtém dados do device usando o provider configurado.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        try:
            phone = _meta_client(config).get_phone_status()
            display_phone = str(
                phone.get("display_phone_number")
                or config.config.get("display_phone_number")
                or ""
            )
            verified_name = str(
                phone.get("verified_name")
                or config.config.get("verified_name")
                or ""
            )
            phone_status = str(phone.get("status") or "UNKNOWN").strip().upper()
            return {
                "id": config.config["phone_number_id"],
                "name": verified_name,
                "pushname": verified_name,
                "phone": display_phone,
                "profilePicUrl": "",
                "isBusiness": True,
                "platform": "WhatsApp Cloud API",
                "provider": "meta_cloud",
                "status": phone_status,
                "connected": phone_status == "CONNECTED",
                "quality_rating": phone.get("quality_rating"),
                "code_verification_status": phone.get("code_verification_status"),
            }
        except Exception as exc:
            raise _meta_http_error("consultar dispositivo", exc) from exc

    if config.is_waha():
        try:
            client = get_waha_client(
                base_url=config.config["base_url"],
                api_key=config.config["api_key"]
            )
            session = client.get_session(config.config["session_name"])

            # Mapear dados do 'me' para o formato esperado pelo frontend
            me = session.me or {}
            phone_number = ""
            if me.get("id"):
                # Extrair número do formato "<codigo_pais><ddd><numero>@c.us"
                phone_number = me["id"].split("@")[0]

            # Buscar foto de perfil via endpoint /profile
            profile_pic_url = ""
            try:
                if session.status.value == "WORKING":
                    profile = client.get_profile(config.config["session_name"])
                    profile_pic_url = profile.get("picture", "")
                    logger.info("[WAHA] Foto de perfil obtida: present=%s", bool(profile_pic_url))
            except Exception as e:
                logger.warning(f"[WAHA] Não foi possível obter foto de perfil: {e}")

            return {
                "id": me.get("id", ""),
                "name": me.get("pushName", ""),
                "pushname": me.get("pushName", ""),  # Compatibilidade
                "phone": phone_number,
                "profilePicUrl": profile_pic_url,
                "isBusiness": False,
                "platform": "WhatsApp",
                "session_name": session.name,
                "status": session.status.value,
                "connected": session.status.value == "WORKING",
                "engine": session.engine.value,
                "me": me
            }
        except (WAHAException, WAHAConnectionError) as e:
            logger.error(f"Erro ao obter dados do device via WAHA: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    elif config.is_zapi():
        from backend.routes.webhook import get_device_data as zapi_get_device
        return zapi_get_device(
            instance_id=config.config["instance_id"],
            instance_token=config.config["token"],
            client_token=CLIENT_TOKEN
        )
    elif config.is_wppconnect():
        try:
            client = get_wppconnect_client(
                session_name=config.config["session_name"],
                base_url=config.config["base_url"],
                secret_key=config.config["secret_key"]
            )
            # WPPConnect não tem endpoint específico para device data
            # Retornar informações básicas da sessão
            status = client.get_session_status()
            return {
                "session_name": config.config["session_name"],
                "status": status.get("status"),
                "connected": status.get("status") == "CONNECTED"
            }
        except WPPConnectSDKError as e:
            logger.error(f"Erro ao obter dados do device via WPPConnect: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@_serialize_company_message_operation
def send_call(
    company_id: int,
    phone: str,
    call_duration: int = 10,
    db: Session = None,
    conversation_id: Optional[int] = None,
    provider: Optional[str] = None,
    external_account_id: Optional[str] = None,
    channel_account_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Envia chamada de voz via WhatsApp usando o provider configurado para a empresa.

    Args:
        company_id: ID da empresa
        phone: Telefone do destinatário
        call_duration: Duração da chamada em segundos (padrão: 10)
        db: Sessão do banco de dados

    Note:
        Apenas Z-API suporta chamadas de voz atualmente.
        WAHA e WPPConnect não suportam esta funcionalidade.
    """
    config = _resolve_outbound_whatsapp_config(
        company_id,
        db,
        phone=phone,
        conversation_id=conversation_id,
        provider=provider,
        external_account_id=external_account_id,
        channel_account_id=channel_account_id,
    )

    if config.is_meta_cloud():
        raise HTTPException(
            status_code=501,
            detail="Chamadas de voz nao sao suportadas pela conexao oficial",
        )

    if config.is_zapi():
        try:
            from backend.integrations.zapi_utils import send_call, SendCallRequest

            call_data = SendCallRequest(
                phone=phone,
                callDuration=call_duration
            )

            return send_call(
                instance_id=config.config["instance_id"],
                instance_token=config.config["token"],
                data=call_data
            )
        except Exception as e:
            logger.error(f"Erro ao enviar chamada via Z-API: {e}")
            raise HTTPException(status_code=500, detail=str(e))
    elif config.is_waha():
        raise HTTPException(
            status_code=501,
            detail="Chamadas de voz não são suportadas pelo WAHA no momento"
        )
    elif config.is_wppconnect():
        raise HTTPException(
            status_code=501,
            detail="Chamadas de voz não são suportadas pelo WPPConnect no momento"
        )
