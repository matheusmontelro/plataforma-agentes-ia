"""Persistência e onboarding seguro da WhatsApp Cloud API por empresa."""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
import uuid
from _thread import LockType
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from backend.integrations.meta_whatsapp_cloud import MetaWhatsAppCloudClient
from backend.models import Company, WhatsAppCloudIntegration
from backend.services.company_access_control import (
    CompanyOperationallyBlockedError,
    ensure_company_operational,
    lock_entities_for_mutation,
)


logger = logging.getLogger(__name__)

META_WHATSAPP_CREDENTIALS_KEY_ENV = "META_WHATSAPP_CREDENTIALS_KEY"
META_WHATSAPP_CONFIGURATION_LOCK_PREFIX = (
    "whatsapp-cloud:configuration"
)
META_WHATSAPP_PHONE_LOCK_PREFIX = "whatsapp-cloud:phone"
META_WHATSAPP_EXPIRATION_RECONCILED_INFO_KEY = (
    "meta_whatsapp_expiration_reconciled"
)
META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE = "backend_csprng_v1"
META_WHATSAPP_DIRECT_CREDENTIAL_SOURCE = "direct_system_user_v1"
META_WHATSAPP_DIRECT_REQUIRED_SCOPES = frozenset(
    {
        "whatsapp_business_management",
        "whatsapp_business_messaging",
    }
)
META_WHATSAPP_PROFILE_PICTURE_CACHE_TTL_SECONDS = 300
META_WHATSAPP_PROFILE_PICTURE_NEGATIVE_CACHE_TTL_SECONDS = 30
PIN_PATTERN = re.compile(r"^[0-9]{6}$")
META_ASSET_ID_PATTERN = re.compile(r"^[0-9]{5,32}$")

_meta_whatsapp_profile_picture_cache: dict[
    tuple[int, str],
    tuple[float, Optional[str]],
] = {}
_meta_whatsapp_profile_picture_fetch_locks: dict[
    tuple[int, str],
    LockType,
] = {}
_meta_whatsapp_profile_picture_cache_lock = threading.Lock()

REQUIRED_CONFIGURATION_ENVS = (
    "META_WHATSAPP_APP_ID",
    "META_WHATSAPP_APP_SECRET",
    "META_WHATSAPP_CONFIGURATION_ID",
    "META_WHATSAPP_WEBHOOK_VERIFY_TOKEN",
    "META_WHATSAPP_CALLBACK_URL",
    META_WHATSAPP_CREDENTIALS_KEY_ENV,
)


class MetaWhatsAppConnectionError(RuntimeError):
    """Erro de domínio com mensagem segura para APIs autenticadas."""


class MetaWhatsAppConfigurationError(MetaWhatsAppConnectionError):
    """Configuração global ausente ou chave Fernet inválida."""


class MetaWhatsAppNotConfiguredError(MetaWhatsAppConnectionError):
    """A empresa não possui uma conexão oficial cadastrada."""


class MetaWhatsAppConflictError(MetaWhatsAppConnectionError):
    """O ativo já pertence a outra empresa ou a configuração mudou."""


class MetaWhatsAppValidationError(MetaWhatsAppConnectionError):
    """Payload local ou ativo retornado pela Meta é inconsistente."""


class MetaWhatsAppProviderError(MetaWhatsAppConnectionError):
    """Falha remota sanitizada; nunca carrega payload ou credencial da Meta."""


@dataclass(frozen=True)
class MetaWhatsAppGlobalConfiguration:
    app_id: str
    app_secret: str
    graph_api_version: str
    configuration_id: str
    webhook_verify_token: str
    callback_url: str
    credentials_key: str
    missing_configuration: tuple[str, ...]

    @property
    def available(self) -> bool:
        return not self.missing_configuration


@dataclass(frozen=True)
class MetaWhatsAppDirectConnectionInspection:
    business_id: str
    waba_id: str
    phone_number_id: str
    display_phone_number: Optional[str]
    verified_name: Optional[str]
    token_expires_at: Optional[datetime]


def _clean_env_value(value: Optional[str]) -> str:
    return (value or "").strip().strip("\"'")


def get_global_configuration() -> MetaWhatsAppGlobalConfiguration:
    values = {
        name: _clean_env_value(os.getenv(name))
        for name in REQUIRED_CONFIGURATION_ENVS
    }
    graph_api_version = (
        _clean_env_value(os.getenv("META_WHATSAPP_GRAPH_API_VERSION"))
        or "v25.0"
    )
    missing = [name for name, value in values.items() if not value]
    credentials_key = values[META_WHATSAPP_CREDENTIALS_KEY_ENV]
    if credentials_key:
        try:
            Fernet(credentials_key.encode("utf-8"))
        except (TypeError, ValueError):
            missing.append(META_WHATSAPP_CREDENTIALS_KEY_ENV)

    return MetaWhatsAppGlobalConfiguration(
        app_id=values["META_WHATSAPP_APP_ID"],
        app_secret=values["META_WHATSAPP_APP_SECRET"],
        graph_api_version=graph_api_version,
        configuration_id=values["META_WHATSAPP_CONFIGURATION_ID"],
        webhook_verify_token=values["META_WHATSAPP_WEBHOOK_VERIFY_TOKEN"],
        callback_url=values["META_WHATSAPP_CALLBACK_URL"],
        credentials_key=credentials_key,
        missing_configuration=tuple(dict.fromkeys(missing)),
    )


def require_global_configuration() -> MetaWhatsAppGlobalConfiguration:
    config = get_global_configuration()
    if config.missing_configuration:
        raise MetaWhatsAppConfigurationError(
            "A integração oficial da Meta ainda não está disponível no servidor"
        )
    return config


def build_meta_whatsapp_cloud_client(
    config: Optional[MetaWhatsAppGlobalConfiguration] = None,
) -> MetaWhatsAppCloudClient:
    resolved = config or require_global_configuration()
    return MetaWhatsAppCloudClient(
        app_id=resolved.app_id,
        app_secret=resolved.app_secret,
        graph_api_version=resolved.graph_api_version,
    )


def _fernet() -> Fernet:
    config = require_global_configuration()
    try:
        return Fernet(config.credentials_key.encode("utf-8"))
    except (TypeError, ValueError) as exc:  # pragma: no cover - prevalidated
        raise MetaWhatsAppConfigurationError(
            f"{META_WHATSAPP_CREDENTIALS_KEY_ENV} inválida; use uma chave Fernet"
        ) from exc


def _encrypt_secret(secret: str, *, label: str) -> str:
    plaintext = (secret or "").strip()
    if not plaintext:
        raise MetaWhatsAppValidationError(f"{label} ausente")
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def _decrypt_secret(ciphertext: str, *, label: str) -> str:
    encrypted = (ciphertext or "").strip()
    if not encrypted:
        raise MetaWhatsAppConfigurationError(f"{label} criptografado ausente")
    try:
        plaintext = _fernet().decrypt(encrypted.encode("utf-8"))
        value = plaintext.decode("utf-8").strip()
    except (InvalidToken, UnicodeDecodeError) as exc:
        raise MetaWhatsAppConfigurationError(
            f"{label} não pôde ser descriptografado"
        ) from exc
    if not value:
        raise MetaWhatsAppConfigurationError(
            f"{label} descriptografado está vazio"
        )
    return value


def encrypt_access_token(access_token: str) -> str:
    return _encrypt_secret(access_token, label="Token da Meta")


def decrypt_access_token(encrypted_access_token: str) -> str:
    return _decrypt_secret(encrypted_access_token, label="Token da Meta")


def encrypt_registration_pin(registration_pin: str) -> str:
    pin = (registration_pin or "").strip()
    if not PIN_PATTERN.fullmatch(pin):
        raise MetaWhatsAppValidationError(
            "O PIN de registro deve conter exatamente 6 dígitos"
        )
    return _encrypt_secret(pin, label="PIN de registro")


def decrypt_registration_pin(
    encrypted_registration_pin: Optional[str],
) -> Optional[str]:
    if not encrypted_registration_pin:
        return None
    return _decrypt_secret(
        encrypted_registration_pin,
        label="PIN de registro",
    )


def _generate_registration_pin() -> str:
    """Generate the one-time technical PIN required by Meta registration."""

    return f"{secrets.randbelow(1_000_000):06d}"


def validate_meta_asset_id(value: str, *, label: str) -> str:
    candidate = str(value or "")
    if not META_ASSET_ID_PATTERN.fullmatch(candidate):
        raise MetaWhatsAppValidationError(
            f"{label} deve conter apenas de 5 a 32 dígitos"
        )
    return candidate


def get_company_whatsapp_cloud_integration(
    db: Session,
    company_id: int,
) -> Optional[WhatsAppCloudIntegration]:
    if not company_id:
        return None
    return (
        db.query(WhatsAppCloudIntegration)
        .filter(WhatsAppCloudIntegration.company_id == int(company_id))
        .one_or_none()
    )


def get_active_company_whatsapp_cloud_integration(
    db: Session,
    company_id: int,
) -> Optional[WhatsAppCloudIntegration]:
    """Fail closed when either provider state or workspace state is inactive."""

    if not company_id:
        return None
    return (
        db.query(WhatsAppCloudIntegration)
        .join(Company, Company.id == WhatsAppCloudIntegration.company_id)
        .filter(
            WhatsAppCloudIntegration.company_id == int(company_id),
            WhatsAppCloudIntegration.status == "active",
            WhatsAppCloudIntegration.webhook_subscription_status
            == "subscribed",
            or_(
                WhatsAppCloudIntegration.token_expires_at.is_(None),
                WhatsAppCloudIntegration.token_expires_at > func.now(),
            ),
            Company.operational_status == "active",
        )
        .one_or_none()
    )


def get_company_whatsapp_cloud_profile_picture_url(
    db: Session,
    company_id: int,
    *,
    client: Optional[MetaWhatsAppCloudClient] = None,
) -> Optional[str]:
    """Resolve a URL temporária da foto sem alterar o estado da conexão."""

    cache_key: Optional[tuple[int, str]] = None
    try:
        integration = get_active_company_whatsapp_cloud_integration(
            db,
            company_id,
        )
        if integration is None:
            return None
        phone_number_id = validate_meta_asset_id(
            integration.phone_number_id,
            label="Phone Number ID",
        )
        cache_key = (int(company_id), phone_number_id)
        cache_hit, cached_url = _get_cached_profile_picture_url(cache_key)
        if cache_hit:
            return cached_url

        fetch_lock = _get_profile_picture_fetch_lock(cache_key)
        if not fetch_lock.acquire(blocking=False):
            return None
        try:
            cache_hit, cached_url = _get_cached_profile_picture_url(
                cache_key
            )
            if cache_hit:
                return cached_url
            access_token = decrypt_access_token(
                integration.access_token_encrypted,
            )
            resolved_client = client or build_meta_whatsapp_cloud_client()
            profile_picture_url = (
                resolved_client.get_business_profile_picture_url(
                    access_token=access_token,
                    phone_number_id=phone_number_id,
                )
            )
            _cache_profile_picture_url(cache_key, profile_picture_url)
            return profile_picture_url
        finally:
            fetch_lock.release()
    except Exception as exc:
        # A foto é apenas decorativa: falhas locais ou remotas nunca podem
        # indisponibilizar o status operacional da conexão.
        logger.debug(
            "Foto do perfil WhatsApp indisponível para company_id=%s (%s)",
            company_id,
            type(exc).__name__,
        )
        if cache_key is not None:
            _cache_profile_picture_url(cache_key, None)
        return None


def _get_cached_profile_picture_url(
    cache_key: tuple[int, str],
) -> tuple[bool, Optional[str]]:
    now = time.monotonic()
    with _meta_whatsapp_profile_picture_cache_lock:
        cached = _meta_whatsapp_profile_picture_cache.get(cache_key)
        if cached is None:
            return False, None
        expires_at, profile_picture_url = cached
        if expires_at <= now:
            _meta_whatsapp_profile_picture_cache.pop(cache_key, None)
            return False, None
        return True, profile_picture_url


def _get_profile_picture_fetch_lock(
    cache_key: tuple[int, str],
) -> LockType:
    with _meta_whatsapp_profile_picture_cache_lock:
        return _meta_whatsapp_profile_picture_fetch_locks.setdefault(
            cache_key,
            threading.Lock(),
        )


def _cache_profile_picture_url(
    cache_key: tuple[int, str],
    profile_picture_url: Optional[str],
) -> None:
    ttl_seconds = (
        META_WHATSAPP_PROFILE_PICTURE_CACHE_TTL_SECONDS
        if profile_picture_url
        else META_WHATSAPP_PROFILE_PICTURE_NEGATIVE_CACHE_TTL_SECONDS
    )
    with _meta_whatsapp_profile_picture_cache_lock:
        _meta_whatsapp_profile_picture_cache[cache_key] = (
            time.monotonic() + ttl_seconds,
            profile_picture_url,
        )


def _clear_meta_whatsapp_profile_picture_cache() -> None:
    """Limpa apenas o cache efêmero; usado por testes isolados."""

    with _meta_whatsapp_profile_picture_cache_lock:
        _meta_whatsapp_profile_picture_cache.clear()
        _meta_whatsapp_profile_picture_fetch_locks.clear()


def lock_company_whatsapp_cloud_configuration(
    db: Session,
    company_id: int,
    *,
    phone_number_id: Optional[str] = None,
) -> None:
    """Serialize Meta configuration changes and cross-company phone conflicts."""

    # Use the same company fence as other tenant mutations before any remote
    # side effect. Web sessions acquire it fail-fast under contention.
    lock_entities_for_mutation(db, company_ids=[int(company_id)])
    ensure_company_operational(db, int(company_id))

    get_bind = getattr(db, "get_bind", None)
    if not callable(get_bind):
        return
    bind = get_bind()
    if bind.dialect.name != "postgresql":
        return

    lock_keys = {
        f"{META_WHATSAPP_CONFIGURATION_LOCK_PREFIX}:{int(company_id)}"
    }
    if phone_number_id:
        lock_keys.add(
            f"{META_WHATSAPP_PHONE_LOCK_PREFIX}:{str(phone_number_id).strip()}"
        )
    for lock_key in sorted(lock_keys):
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended(:lock_key, 0))"
            ),
            {"lock_key": lock_key},
        )


def _locked_operational_company(db: Session, company_id: int) -> Company:
    query = db.query(Company).filter(Company.id == int(company_id))
    get_bind = getattr(db, "get_bind", None)
    if callable(get_bind) and get_bind().dialect.name == "postgresql":
        query = query.with_for_update()
    company = query.one_or_none()
    if company is None:
        raise MetaWhatsAppValidationError("Empresa ativa não encontrada")
    if company.operational_status != "active":
        raise CompanyOperationallyBlockedError(
            company_id=int(company_id),
            status=company.operational_status or "not_found",
        )
    return company


def _payload_value(payload: Any, *names: str) -> Any:
    for name in names:
        if isinstance(payload, dict) and payload.get(name) is not None:
            return payload[name]
        value = getattr(payload, name, None)
        if value is not None:
            return value
    return None


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    candidate = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _token_expiration(token_payload: Any, now: datetime) -> Optional[datetime]:
    explicit = _parse_datetime(
        _payload_value(
            token_payload,
            "token_expires_at",
            "expires_at",
            "data_access_expiration_time",
        )
    )
    if explicit is not None:
        return explicit
    expires_in = _payload_value(token_payload, "expires_in")
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        return None
    return now + timedelta(seconds=seconds) if seconds > 0 else None


def _assert_remote_success(payload: Any, *, operation: str) -> None:
    if payload is True:
        return
    if isinstance(payload, dict) and payload.get("success") is True:
        return
    raise MetaWhatsAppProviderError(operation)


def _validate_remote_assets(
    client: MetaWhatsAppCloudClient,
    *,
    access_token: str,
    business_id: str,
    waba_id: str,
    phone_number_id: str,
) -> Any:
    validate_assets = getattr(client, "validate_business_assets", None)
    if callable(validate_assets):
        result = validate_assets(
            access_token=access_token,
            business_id=business_id,
            waba_id=waba_id,
            phone_number_id=phone_number_id,
        )
    else:  # compatibility for an older client implementation
        result = client.validate_phone_number(
            access_token=access_token,
            phone_number_id=phone_number_id,
            waba_id=waba_id,
        )

    returned_phone_id = str(
        _payload_value(result, "phone_number_id", "id") or ""
    ).strip()
    if returned_phone_id != str(phone_number_id):
        raise MetaWhatsAppValidationError(
            "O número validado pela Meta não corresponde ao cadastro solicitado"
        )
    returned_waba_id = str(_payload_value(result, "waba_id") or "").strip()
    if returned_waba_id != str(waba_id):
        raise MetaWhatsAppValidationError(
            "O número informado não pertence à conta WhatsApp selecionada"
        )
    returned_business_id = str(
        _payload_value(result, "business_id") or ""
    ).strip()
    if returned_business_id != str(business_id):
        raise MetaWhatsAppValidationError(
            "A conta WhatsApp não pertence ao negócio selecionado"
        )
    return result


def _safe_metadata(
    existing: Optional[WhatsAppCloudIntegration],
    *,
    coexistence: bool,
    previous_waha_enabled: bool,
    preserve_previous_waha_enabled: bool = True,
) -> dict[str, Any]:
    # Keep the legacy field while old integrations and API responses may still
    # contain it. It is informational only: Meta lifecycle operations must not
    # enable or disable the independent WAHA connection.
    current = dict(existing.integration_metadata or {}) if existing else {}
    original_waha_state = (
        current.get(
            "previous_waha_enabled",
            bool(previous_waha_enabled),
        )
        if preserve_previous_waha_enabled
        else bool(previous_waha_enabled)
    )
    return {
        **current,
        "coexistence": bool(coexistence),
        "previous_waha_enabled": bool(original_waha_state),
    }


def _onboarding_metadata(
    existing: Optional[WhatsAppCloudIntegration],
    *,
    coexistence: bool,
    registration_required: bool,
    registration_credential_source: Optional[str],
    previous_waha_enabled: bool,
    attempt_id: str,
    subscription_confirmed: bool = False,
    registration_confirmed: bool = False,
    preserve_previous_waha_enabled: bool = True,
) -> dict[str, Any]:
    metadata = _safe_metadata(
        existing,
        coexistence=coexistence,
        previous_waha_enabled=previous_waha_enabled,
        preserve_previous_waha_enabled=preserve_previous_waha_enabled,
    )
    return {
        **metadata,
        "onboarding_attempt_id": attempt_id,
        "onboarding_phase": (
            "remote_configured"
            if subscription_confirmed and registration_confirmed
            else "credentials_persisted"
        ),
        "subscription_confirmed": bool(subscription_confirmed),
        "registration_required": bool(registration_required),
        "registration_credential_source": (
            registration_credential_source if registration_required else None
        ),
        "registration_confirmed": bool(registration_confirmed),
    }


def _phone_is_registered_for_cloud_api(assets: Any) -> bool:
    """Reconcile an uncertain POST /register result through a fresh GET.

    A disconnected number can still report ``platform_type=CLOUD_API``.
    Require the operational status as well; ownership verification and display
    name approval are separate states and do not establish connectivity.
    """

    platform_type = str(
        _payload_value(assets, "platform_type") or ""
    ).strip().upper()
    phone_status = str(_payload_value(assets, "status") or "").strip().upper()
    return platform_type == "CLOUD_API" and phone_status == "CONNECTED"


def _validate_direct_token_debug(
    payload: Any,
    *,
    expected_app_id: str,
    now: datetime,
) -> Optional[datetime]:
    data = _payload_value(payload, "data")
    if not isinstance(data, dict) or data.get("is_valid") is not True:
        raise MetaWhatsAppValidationError(
            "A credencial direta da Meta não está válida"
        )
    if str(data.get("app_id") or "").strip() != str(expected_app_id):
        raise MetaWhatsAppValidationError(
            "A credencial direta pertence a outro aplicativo Meta"
        )
    if str(data.get("type") or "").strip().upper() != "SYSTEM_USER":
        raise MetaWhatsAppValidationError(
            "A conexão direta exige uma credencial de usuário do sistema"
        )
    scopes = {
        str(scope).strip()
        for scope in (data.get("scopes") or [])
        if str(scope).strip()
    }
    missing_scopes = META_WHATSAPP_DIRECT_REQUIRED_SCOPES - scopes
    if missing_scopes:
        raise MetaWhatsAppValidationError(
            "A credencial direta não possui as permissões necessárias"
        )

    expirations: list[datetime] = []
    for field in ("expires_at", "data_access_expires_at"):
        raw_value = data.get(field)
        if raw_value in (None, "", 0, "0"):
            continue
        expiration = _parse_datetime(raw_value)
        if expiration is None or expiration <= now:
            raise MetaWhatsAppValidationError(
                "A credencial direta da Meta expirou"
            )
        expirations.append(expiration)
    return min(expirations) if expirations else None


def inspect_meta_whatsapp_direct_connection(
    *,
    access_token: str,
    business_id: str,
    waba_id: str,
    phone_number_id: str,
    client: Optional[MetaWhatsAppCloudClient] = None,
    now: Optional[datetime] = None,
) -> MetaWhatsAppDirectConnectionInspection:
    """Valida uma conexão direta sem persistir ou alterar ativos remotos."""

    token = str(access_token or "").strip()
    if not token:
        raise MetaWhatsAppValidationError(
            "Credencial direta da Meta ausente"
        )
    business_id = validate_meta_asset_id(business_id, label="Business ID")
    waba_id = validate_meta_asset_id(waba_id, label="WABA ID")
    phone_number_id = validate_meta_asset_id(
        phone_number_id,
        label="Phone Number ID",
    )
    config = require_global_configuration()
    resolved_client = client or build_meta_whatsapp_cloud_client(config)
    current_time = _parse_datetime(now) or datetime.now(timezone.utc)
    try:
        token_debug = resolved_client.debug_access_token(token)
        token_expires_at = _validate_direct_token_debug(
            token_debug,
            expected_app_id=config.app_id,
            now=current_time,
        )
        assets = _validate_remote_assets(
            resolved_client,
            access_token=token,
            business_id=business_id,
            waba_id=waba_id,
            phone_number_id=phone_number_id,
        )
        if not _phone_is_registered_for_cloud_api(assets):
            raise MetaWhatsAppValidationError(
                "A conexão direta exige um número já registrado na Cloud API"
            )
    except MetaWhatsAppConnectionError:
        raise
    except Exception as exc:
        logger.warning(
            "Falha ao inspecionar conexão direta WhatsApp Cloud: error_type=%s",
            exc.__class__.__name__,
        )
        raise MetaWhatsAppProviderError(
            "A Meta não conseguiu validar a conexão direta"
        ) from None

    return MetaWhatsAppDirectConnectionInspection(
        business_id=business_id,
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        display_phone_number=(
            str(_payload_value(assets, "display_phone_number") or "").strip()
            or None
        ),
        verified_name=(
            str(_payload_value(assets, "verified_name") or "").strip()
            or None
        ),
        token_expires_at=token_expires_at,
    )


def stage_company_whatsapp_cloud_direct_connection(
    db: Session,
    company_id: int,
    *,
    access_token: str,
    business_id: str,
    waba_id: str,
    phone_number_id: str,
    client: Optional[MetaWhatsAppCloudClient] = None,
    now: Optional[datetime] = None,
) -> WhatsAppCloudIntegration:
    """Grava um checkpoint direto antes de assinar o app na WABA."""

    token = str(access_token or "").strip()
    business_id = validate_meta_asset_id(business_id, label="Business ID")
    waba_id = validate_meta_asset_id(waba_id, label="WABA ID")
    phone_number_id = validate_meta_asset_id(
        phone_number_id,
        label="Phone Number ID",
    )
    lock_company_whatsapp_cloud_configuration(
        db,
        company_id,
        phone_number_id=phone_number_id,
    )
    duplicate = (
        db.query(WhatsAppCloudIntegration)
        .filter(
            WhatsAppCloudIntegration.phone_number_id == phone_number_id,
            WhatsAppCloudIntegration.company_id != int(company_id),
        )
        .first()
    )
    if duplicate is not None:
        raise MetaWhatsAppConflictError(
            "Este número da Meta já está conectado a outra empresa"
        )

    existing = get_company_whatsapp_cloud_integration(db, company_id)
    if existing is not None and existing.status in {"active", "pending"}:
        if existing.status == "pending":
            raise MetaWhatsAppConflictError(
                "Já existe um cadastro oficial pendente; use Validar conexão "
                "antes de iniciar outro cadastro"
            )
        raise MetaWhatsAppConflictError(
            "A conexão oficial já está ativa; use Validar conexão ou "
            "desconecte antes de cadastrar novamente"
        )

    resolved_client = client or build_meta_whatsapp_cloud_client()
    current_time = _parse_datetime(now) or datetime.now(timezone.utc)
    inspection = inspect_meta_whatsapp_direct_connection(
        access_token=token,
        business_id=business_id,
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        client=resolved_client,
        now=current_time,
    )
    company = _locked_operational_company(db, company_id)
    integration = existing or WhatsAppCloudIntegration(company_id=company_id)
    if existing is None:
        db.add(integration)
    attempt_id = uuid.uuid4().hex
    integration.business_id = inspection.business_id
    integration.waba_id = inspection.waba_id
    integration.phone_number_id = inspection.phone_number_id
    integration.display_phone_number = inspection.display_phone_number
    integration.verified_name = inspection.verified_name
    integration.access_token_encrypted = encrypt_access_token(token)
    integration.registration_pin_encrypted = None
    integration.status = "pending"
    integration.webhook_subscription_status = "pending"
    integration.token_expires_at = inspection.token_expires_at
    integration.last_validated_at = None
    integration.last_error = None
    metadata = _onboarding_metadata(
        existing,
        coexistence=False,
        registration_required=False,
        registration_credential_source=None,
        previous_waha_enabled=bool(company.waha_enabled),
        attempt_id=attempt_id,
        registration_confirmed=True,
        preserve_previous_waha_enabled=False,
    )
    metadata["credential_source"] = META_WHATSAPP_DIRECT_CREDENTIAL_SOURCE
    metadata["direct_connection"] = True
    integration.integration_metadata = metadata

    # A assinatura remota acontece somente depois deste checkpoint durável.
    db.commit()
    return integration


def complete_company_whatsapp_cloud_direct_connection(
    db: Session,
    company_id: int,
    *,
    access_token: str,
    business_id: str,
    waba_id: str,
    phone_number_id: str,
    client: Optional[MetaWhatsAppCloudClient] = None,
    now: Optional[datetime] = None,
) -> WhatsAppCloudIntegration:
    """Conecta uma WABA Cloud existente sem OAuth, PIN ou novo registro."""

    resolved_client = client or build_meta_whatsapp_cloud_client()
    stage_company_whatsapp_cloud_direct_connection(
        db,
        company_id,
        access_token=access_token,
        business_id=business_id,
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        client=resolved_client,
        now=now,
    )
    return validate_company_whatsapp_cloud_connection(
        db,
        company_id,
        client=resolved_client,
        now=now,
    )


def _require_same_pending_attempt(
    db: Session,
    company_id: int,
    *,
    phone_number_id: str,
    attempt_id: str,
) -> WhatsAppCloudIntegration:
    """Reacquire the transaction fence after the durable pending checkpoint."""

    lock_company_whatsapp_cloud_configuration(
        db,
        company_id,
        phone_number_id=phone_number_id,
    )
    integration = get_company_whatsapp_cloud_integration(db, company_id)
    if integration is None:
        raise MetaWhatsAppConflictError(
            "O cadastro oficial foi removido durante a configuração"
        )
    metadata = dict(integration.integration_metadata or {})
    if (
        str(integration.phone_number_id) != str(phone_number_id)
        or metadata.get("onboarding_attempt_id") != attempt_id
    ):
        raise MetaWhatsAppConflictError(
            "O cadastro oficial foi substituído por uma configuração mais recente"
        )
    return integration


def complete_company_whatsapp_cloud_connection(
    db: Session,
    company_id: int,
    *,
    code: str,
    business_id: str,
    waba_id: str,
    phone_number_id: str,
    coexistence: bool,
    client: Optional[MetaWhatsAppCloudClient] = None,
    now: Optional[datetime] = None,
) -> WhatsAppCloudIntegration:
    """Persist a recoverable pending record before mutating remote assets.

    The first commit is an intentional durability boundary.  It stores the
    encrypted token and, only while needed for recovery, a technical
    registration PIN alongside the selected assets while WAHA is untouched.
    Subscribe/register happen only after that checkpoint.  A crash or failed
    final commit therefore leaves a ``pending`` row that ``validate`` can
    reconcile instead of an untracked remote side effect.
    """

    oauth_code = (code or "").strip()
    if not oauth_code:
        raise MetaWhatsAppValidationError("Código de autorização da Meta ausente")
    business_id = validate_meta_asset_id(
        business_id,
        label="Business ID",
    )
    waba_id = validate_meta_asset_id(waba_id, label="WABA ID")
    phone_number_id = validate_meta_asset_id(
        phone_number_id,
        label="Phone Number ID",
    )
    lock_company_whatsapp_cloud_configuration(
        db,
        company_id,
        phone_number_id=phone_number_id,
    )
    config = require_global_configuration()
    resolved_client = client or build_meta_whatsapp_cloud_client(config)

    duplicate = (
        db.query(WhatsAppCloudIntegration)
        .filter(
            WhatsAppCloudIntegration.phone_number_id == str(phone_number_id),
            WhatsAppCloudIntegration.company_id != int(company_id),
        )
        .first()
    )
    if duplicate is not None:
        raise MetaWhatsAppConflictError(
            "Este número da Meta já está conectado a outra empresa"
        )

    existing = get_company_whatsapp_cloud_integration(db, company_id)
    if existing is not None and existing.status in {"active", "pending"}:
        if existing.status == "pending":
            raise MetaWhatsAppConflictError(
                "Já existe um cadastro oficial pendente; use Validar conexão "
                "antes de iniciar outro cadastro"
            )
        raise MetaWhatsAppConflictError(
            "A conexão oficial já está ativa; use Validar conexão ou "
            "desconecte antes de cadastrar novamente"
        )
    current_time = _parse_datetime(now) or datetime.now(timezone.utc)
    try:
        token_payload = resolved_client.exchange_code(
            code=oauth_code,
            # Embedded Signup v4 exchanges the JS SDK code without using the
            # webhook callback URL as an OAuth redirect URI.
            redirect_uri="",
        )
        access_token = str(
            _payload_value(token_payload, "access_token") or ""
        ).strip()
        if not access_token:
            raise MetaWhatsAppProviderError(
                "A Meta não devolveu uma credencial utilizável"
            )
        assets = _validate_remote_assets(
            resolved_client,
            access_token=access_token,
            business_id=str(business_id),
            waba_id=str(waba_id),
            phone_number_id=str(phone_number_id),
        )
        if coexistence and not _phone_is_registered_for_cloud_api(assets):
            raise MetaWhatsAppValidationError(
                "A Meta não confirmou a conclusão do fluxo de coexistência"
            )
        if (
            str(_payload_value(assets, "platform_type") or "").strip().upper()
            == "CLOUD_API"
            and not _phone_is_registered_for_cloud_api(assets)
        ):
            # An existing Cloud number can have a two-step verification PIN.
            # A new onboarding credential must not be used to recover it.
            raise MetaWhatsAppValidationError(
                "A Meta não confirmou o número existente como conectado; "
                "regularize o registro antes de iniciar uma nova conexão"
            )
    except (MetaWhatsAppConnectionError, CompanyOperationallyBlockedError):
        raise
    except Exception as exc:
        logger.warning(
            "Falha no onboarding WhatsApp Cloud: company_id=%s error_type=%s",
            int(company_id),
            exc.__class__.__name__,
        )
        raise MetaWhatsAppProviderError(
            "A Meta não conseguiu concluir a conexão oficial"
        ) from None

    registration_required = not _phone_is_registered_for_cloud_api(assets)
    registration_pin = (
        _generate_registration_pin() if registration_required else None
    )

    # The one-use OAuth code must be exchanged before its resulting token can
    # be encrypted.  Asset validation is read-only.  No subscribe/register
    # mutation is allowed above this durability checkpoint.
    company = _locked_operational_company(db, company_id)
    encrypted_access_token = encrypt_access_token(access_token)
    encrypted_pin = (
        encrypt_registration_pin(registration_pin)
        if registration_pin is not None
        else None
    )
    attempt_id = uuid.uuid4().hex

    integration = existing or WhatsAppCloudIntegration(company_id=company_id)
    if existing is None:
        db.add(integration)
    integration.business_id = str(business_id)
    integration.waba_id = str(waba_id)
    integration.phone_number_id = str(phone_number_id)
    integration.display_phone_number = (
        str(_payload_value(assets, "display_phone_number") or "").strip()
        or None
    )
    integration.verified_name = (
        str(_payload_value(assets, "verified_name") or "").strip() or None
    )
    integration.access_token_encrypted = encrypted_access_token
    integration.registration_pin_encrypted = encrypted_pin
    integration.status = "pending"
    integration.webhook_subscription_status = "pending"
    integration.token_expires_at = _token_expiration(
        token_payload,
        current_time,
    )
    integration.last_validated_at = None
    integration.last_error = None
    integration.integration_metadata = _onboarding_metadata(
        existing,
        coexistence=coexistence,
        registration_required=registration_required,
        registration_credential_source=(
            META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
            if registration_required
            else None
        ),
        previous_waha_enabled=bool(company.waha_enabled),
        attempt_id=attempt_id,
        registration_confirmed=not registration_required,
        # Reaproveitar uma linha invalid/error/disconnected inicia uma nova
        # tentativa. O fallback deve refletir o estado WAHA atual, não o
        # snapshot histórico da tentativa anterior.
        preserve_previous_waha_enabled=False,
    )

    # Intentionally commit inside the service.  The route owns the second,
    # activation commit.  If this commit fails, subscribe/register have not run.
    db.commit()

    try:
        subscription = resolved_client.subscribe_app(
            access_token=access_token,
            waba_id=str(waba_id),
            override_callback_uri=config.callback_url,
            verify_token=config.webhook_verify_token,
        )
        _assert_remote_success(
            subscription,
            operation="A Meta não confirmou a assinatura de webhooks",
        )
        registration_confirmed = not registration_required
        if registration_required:
            if registration_pin is None:
                raise MetaWhatsAppConfigurationError(
                    "Não foi possível gerar a credencial técnica de registro"
                )
            registration = resolved_client.register_phone_number(
                access_token=access_token,
                phone_number_id=str(phone_number_id),
                pin=registration_pin,
            )
            _assert_remote_success(
                registration,
                operation="A Meta não confirmou o registro do número",
            )
            assets = _validate_remote_assets(
                resolved_client,
                access_token=access_token,
                business_id=str(business_id),
                waba_id=str(waba_id),
                phone_number_id=str(phone_number_id),
            )
            registration_confirmed = _phone_is_registered_for_cloud_api(assets)
            if not registration_confirmed:
                raise MetaWhatsAppProviderError(
                    "A Meta ainda não confirmou o número como conectado; "
                    "use Validar conexão para consultar novamente"
                )
    except (MetaWhatsAppConnectionError, CompanyOperationallyBlockedError):
        raise
    except Exception as exc:
        logger.warning(
            "Falha no onboarding WhatsApp Cloud: company_id=%s error_type=%s",
            int(company_id),
            exc.__class__.__name__,
        )
        raise MetaWhatsAppProviderError(
            "A Meta não conseguiu concluir a conexão oficial"
        ) from None

    # The first transaction lock ended at the pending commit.  Reacquire it and
    # refuse to activate if another request replaced/deleted this attempt while
    # the network calls were in flight.
    integration = _require_same_pending_attempt(
        db,
        company_id,
        phone_number_id=phone_number_id,
        attempt_id=attempt_id,
    )
    company = _locked_operational_company(db, company_id)
    integration.status = "active"
    integration.webhook_subscription_status = "subscribed"
    integration.last_validated_at = current_time
    integration.last_error = None
    integration.integration_metadata = _onboarding_metadata(
        integration,
        coexistence=coexistence,
        registration_required=registration_required,
        registration_credential_source=(
            META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
            if registration_required
            else None
        ),
        previous_waha_enabled=bool(company.waha_enabled),
        attempt_id=attempt_id,
        subscription_confirmed=True,
        registration_confirmed=registration_confirmed,
    )
    integration.registration_pin_encrypted = None
    return integration


def expire_company_whatsapp_cloud_integration_if_needed(
    db: Session,
    company_id: int,
    *,
    now: Optional[datetime] = None,
    precheck_before_lock: bool = False,
) -> bool:
    """Invalidate an expired active Meta credential without changing WAHA.

    The caller owns the transaction. This helper acquires the same provider
    configuration fence used by onboarding, so webhook and outbound resolution cannot
    race a concurrent validation or reconnection. Callers that gate public
    webhook work must commit the returned transition before accepting events.
    """

    if precheck_before_lock:
        integration = get_company_whatsapp_cloud_integration(db, company_id)
        if (
            integration is None
            or integration.status != "active"
            or integration.webhook_subscription_status != "subscribed"
        ):
            return False

        expires_at = _parse_datetime(integration.token_expires_at)
        current_time = _parse_datetime(now) or datetime.now(timezone.utc)
        if expires_at is None or expires_at > current_time:
            return False

    # Webhooks e mutacoes continuam serializados antes da leitura. Resolucoes
    # de provider que ja estao sob o fence operacional podem pedir o precheck
    # para nao promover um shared lock saudavel a exclusivo em todo envio.
    lock_company_whatsapp_cloud_configuration(db, company_id)

    # Outro processo pode ter renovado ou invalidado a credencial enquanto
    # aguardavamos o fence. Recarregue e revalide sob o lock exclusivo antes de
    # alterar o estado da integracao Meta.
    expire_all = getattr(db, "expire_all", None)
    if callable(expire_all):
        expire_all()
    integration = get_company_whatsapp_cloud_integration(db, company_id)
    if (
        integration is None
        or integration.status != "active"
        or integration.webhook_subscription_status != "subscribed"
    ):
        return False

    expires_at = _parse_datetime(integration.token_expires_at)
    current_time = _parse_datetime(now) or datetime.now(timezone.utc)
    if expires_at is None or expires_at > current_time:
        return False

    _locked_operational_company(db, company_id)
    integration.status = "invalid"
    integration.webhook_subscription_status = "error"
    integration.last_error = "A credencial da Meta expirou"
    integration.registration_pin_encrypted = None
    db.flush()
    session_info = getattr(db, "info", None)
    if isinstance(session_info, dict):
        session_info[META_WHATSAPP_EXPIRATION_RECONCILED_INFO_KEY] = True
    return True


def validate_company_whatsapp_cloud_connection(
    db: Session,
    company_id: int,
    *,
    client: Optional[MetaWhatsAppCloudClient] = None,
    now: Optional[datetime] = None,
) -> WhatsAppCloudIntegration:
    lock_company_whatsapp_cloud_configuration(db, company_id)
    integration = get_company_whatsapp_cloud_integration(db, company_id)
    if integration is None:
        raise MetaWhatsAppNotConfiguredError(
            "API Oficial da Meta não configurada para esta empresa"
        )
    company = _locked_operational_company(db, company_id)
    recoverable_pending = integration.status == "pending"
    metadata = dict(integration.integration_metadata or {})
    registration_credential_source = str(
        metadata.get("registration_credential_source") or ""
    )
    if (
        integration.registration_pin_encrypted
        and registration_credential_source
        != META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
    ):
        # Versions before backend-generated credentials could persist a value
        # supplied by the browser. Scrub it before decrypting the access token
        # or calling Meta so even an early transient failure cannot retain it.
        integration.registration_pin_encrypted = None
    try:
        business_id = validate_meta_asset_id(
            integration.business_id,
            label="Business ID",
        )
        waba_id = validate_meta_asset_id(
            integration.waba_id,
            label="WABA ID",
        )
        phone_number_id = validate_meta_asset_id(
            integration.phone_number_id,
            label="Phone Number ID",
        )
    except MetaWhatsAppValidationError as exc:
        integration.status = "invalid"
        integration.webhook_subscription_status = "error"
        integration.last_error = str(exc)
        integration.registration_pin_encrypted = None
        raise
    current_time = _parse_datetime(now) or datetime.now(timezone.utc)
    token_expires_at = _parse_datetime(integration.token_expires_at)
    if (
        token_expires_at is not None
        and token_expires_at <= current_time
    ):
        integration.status = "invalid"
        integration.webhook_subscription_status = "error"
        integration.last_error = "A credencial da Meta expirou"
        integration.registration_pin_encrypted = None
        raise MetaWhatsAppValidationError(integration.last_error)

    try:
        config = require_global_configuration()
        access_token = decrypt_access_token(
            integration.access_token_encrypted
        )
        resolved_client = client or build_meta_whatsapp_cloud_client(config)
        assets = _validate_remote_assets(
            resolved_client,
            access_token=access_token,
            business_id=business_id,
            waba_id=waba_id,
            phone_number_id=phone_number_id,
        )
        coexistence = bool(metadata.get("coexistence", False))
        if coexistence and not _phone_is_registered_for_cloud_api(assets):
            raise MetaWhatsAppValidationError(
                "A Meta não confirmou a conclusão do fluxo de coexistência"
            )
        registration_required = bool(
            metadata.get("registration_required", False)
        )
        registration_confirmed = _phone_is_registered_for_cloud_api(assets)
        integration.integration_metadata = {
            **metadata,
            "registration_confirmed": registration_confirmed,
        }
        if not registration_required and not registration_confirmed:
            raise MetaWhatsAppValidationError(
                "A Meta não confirmou o número como conectado na Cloud API; "
                "regularize o registro do número e valide a conexão novamente"
            )
        if registration_confirmed:
            # Once Meta proves the number is registered, the technical
            # credential has no recovery purpose. Drop it before any later
            # remote call so even a transient subscribe failure cannot retain
            # a legacy client-supplied value.
            integration.registration_pin_encrypted = None
        if (
            registration_required
            and not registration_confirmed
            and registration_credential_source
            != META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
        ):
            integration.registration_pin_encrypted = None
            raise MetaWhatsAppValidationError(
                "O cadastro pendente foi criado por uma versão anterior; "
                "inicie uma nova autorização com a Meta"
            )
        registration_pin = None
        if registration_required and not registration_confirmed:
            registration_pin = decrypt_registration_pin(
                integration.registration_pin_encrypted
            )
            if not registration_pin:
                raise MetaWhatsAppValidationError(
                    "O cadastro não possui uma credencial técnica de registro "
                    "válida; regularize o registro do número na Meta"
                )
        subscription = resolved_client.subscribe_app(
            access_token=access_token,
            waba_id=waba_id,
            override_callback_uri=config.callback_url,
            verify_token=config.webhook_verify_token,
        )
        _assert_remote_success(
            subscription,
            operation="A Meta não confirmou a assinatura de webhooks",
        )
        if registration_required and not registration_confirmed:
            registration = resolved_client.register_phone_number(
                access_token=access_token,
                phone_number_id=phone_number_id,
                pin=registration_pin,
            )
            _assert_remote_success(
                registration,
                operation="A Meta não confirmou o registro do número",
            )
            assets = _validate_remote_assets(
                resolved_client,
                access_token=access_token,
                business_id=business_id,
                waba_id=waba_id,
                phone_number_id=phone_number_id,
            )
            registration_confirmed = _phone_is_registered_for_cloud_api(assets)
            if not registration_confirmed:
                raise MetaWhatsAppProviderError(
                    "A Meta ainda não confirmou o número como conectado; "
                    "use Validar conexão para consultar novamente"
                )
    except MetaWhatsAppConfigurationError:
        integration.status = "pending" if recoverable_pending else "error"
        integration.webhook_subscription_status = (
            "pending" if recoverable_pending else "error"
        )
        integration.last_error = (
            "A credencial salva não pode ser usada com a configuração atual"
        )
        if not recoverable_pending:
            integration.registration_pin_encrypted = None
        raise
    except MetaWhatsAppValidationError as exc:
        integration.status = "invalid"
        integration.webhook_subscription_status = "error"
        integration.last_error = str(exc)
        integration.registration_pin_encrypted = None
        raise
    except Exception as exc:
        logger.warning(
            "Falha ao revalidar WhatsApp Cloud: company_id=%s error_type=%s",
            int(company_id),
            exc.__class__.__name__,
        )
        integration.status = "pending" if recoverable_pending else "error"
        integration.webhook_subscription_status = (
            "pending" if recoverable_pending else "error"
        )
        integration.last_error = "A Meta não respondeu à validação da conexão"
        if not recoverable_pending:
            integration.registration_pin_encrypted = None
        raise MetaWhatsAppProviderError(integration.last_error) from None

    integration.display_phone_number = (
        str(_payload_value(assets, "display_phone_number") or "").strip()
        or integration.display_phone_number
    )
    integration.verified_name = (
        str(_payload_value(assets, "verified_name") or "").strip()
        or integration.verified_name
    )
    integration.status = "active"
    integration.webhook_subscription_status = "subscribed"
    integration.last_validated_at = current_time
    integration.last_error = None
    metadata = dict(integration.integration_metadata or {})
    if "onboarding_attempt_id" in metadata:
        integration.integration_metadata = _onboarding_metadata(
            integration,
            coexistence=bool(metadata.get("coexistence", False)),
            registration_required=registration_required,
            registration_credential_source=(
                str(metadata.get("registration_credential_source") or "")
                or None
            ),
            previous_waha_enabled=bool(company.waha_enabled),
            attempt_id=str(metadata["onboarding_attempt_id"]),
            subscription_confirmed=True,
            registration_confirmed=registration_confirmed,
        )
    integration.registration_pin_encrypted = None
    return integration


def delete_company_whatsapp_cloud_connection(
    db: Session,
    company_id: int,
) -> bool:
    """Remove only the local mapping; never unsubscribe a shared WABA app."""

    lock_company_whatsapp_cloud_configuration(db, company_id)
    integration = get_company_whatsapp_cloud_integration(db, company_id)
    if integration is None:
        return False
    if integration.status == "pending":
        raise MetaWhatsAppConflictError(
            "O cadastro oficial ainda está sendo configurado; use Validar conexão "
            "antes de desconectar"
        )
    db.delete(integration)
    return True
