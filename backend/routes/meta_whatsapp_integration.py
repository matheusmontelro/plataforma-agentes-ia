"""Rotas autenticadas para cadastro geral da WhatsApp Cloud API."""

from __future__ import annotations

import mimetypes
from datetime import datetime
from typing import Any, Dict, Optional, Union

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.auth import get_current_user
from backend.db import get_db
from backend.models import Client, Contact, User, WhatsAppCloudIntegration
from backend.services import meta_whatsapp_connection_service as service
from backend.services.meta_whatsapp_media_storage import (
    resolve_meta_whatsapp_media_path,
)
from backend.services.company_access_control import (
    CompanyOperationalLockBusyError,
    CompanyOperationallyBlockedError,
)
from backend.services import meta_whatsapp_chat_service as chat_service
from backend.services import meta_whatsapp_template_service as template_service


router = APIRouter(
    prefix="/api/integrations/whatsapp-cloud",
    tags=["WhatsApp Cloud API"],
)
META_ASSET_ID_PATTERN = r"^[0-9]{5,32}$"
SAFE_INLINE_META_MEDIA_TYPES = {
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "video/mp4",
    "video/webm",
}


class MetaWhatsAppBootstrapResponse(BaseModel):
    available: bool
    app_id: Optional[str] = None
    configuration_id: Optional[str] = None
    graph_api_version: str
    callback_url: Optional[str] = None
    missing_configuration: list[str] = Field(default_factory=list)


class MetaWhatsAppIntegrationResponse(BaseModel):
    configured: bool
    status: str = "not_configured"
    webhook_subscription_status: str = "not_configured"
    business_id: Optional[str] = None
    waba_id: Optional[str] = None
    phone_number_id: Optional[str] = None
    display_phone_number: Optional[str] = None
    verified_name: Optional[str] = None
    profile_picture_url: Optional[str] = None
    token_expires_at: Optional[datetime] = None
    last_validated_at: Optional[datetime] = None
    last_error: Optional[str] = None
    coexistence: bool = False


class MetaWhatsAppCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: SecretStr
    business_id: str = Field(pattern=META_ASSET_ID_PATTERN)
    waba_id: str = Field(pattern=META_ASSET_ID_PATTERN)
    phone_number_id: str = Field(pattern=META_ASSET_ID_PATTERN)
    coexistence: bool = False

    def oauth_code(self) -> str:
        return self.code.get_secret_value().strip()


class MetaWhatsAppSessionWindowResponse(BaseModel):
    provider: str
    phone: str
    server_now: datetime
    is_open: bool
    last_customer_message_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    remaining_seconds: int
    requires_template: bool


class MetaWhatsAppTemplateResponse(BaseModel):
    id: Optional[str] = None
    name: str
    status: str
    category: str
    language: str
    parameter_format: str
    variables: list[str] = Field(default_factory=list)
    components: list[Dict[str, Any]] = Field(default_factory=list)
    supported: bool = True
    unsupported_reason: Optional[str] = None
    rejected_reason: Optional[str] = None


class MetaWhatsAppTemplatesResponse(BaseModel):
    templates: list[MetaWhatsAppTemplateResponse] = Field(default_factory=list)


class MetaWhatsAppTemplateTextComponentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1024)
    examples: Union[list[str], Dict[str, str]] = Field(default_factory=list)


class MetaWhatsAppTemplateHeaderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str = Field(min_length=3, max_length=16)
    text: Optional[str] = Field(default=None, max_length=60)
    examples: Optional[Union[list[str], Dict[str, str]]] = None
    media_handle: Optional[str] = Field(default=None, max_length=4096)


class MetaWhatsAppTemplateButtonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=2, max_length=32)
    text: str = Field(min_length=1, max_length=25)
    url: Optional[str] = Field(default=None, max_length=2000)
    phone_number: Optional[str] = Field(default=None, max_length=20)
    example: Optional[list[str]] = Field(default=None, max_length=1)


class MetaWhatsAppCreateTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=512)
    category: str = Field(min_length=1, max_length=32)
    language: str = Field(min_length=2, max_length=16)
    parameter_format: str = Field(min_length=1, max_length=16)
    body: MetaWhatsAppTemplateTextComponentRequest
    header: Optional[MetaWhatsAppTemplateHeaderRequest] = None
    footer: Optional[str] = Field(default=None, max_length=60)
    buttons: list[MetaWhatsAppTemplateButtonRequest] = Field(
        default_factory=list,
        max_length=10,
    )


class MetaWhatsAppTemplateMediaResponse(BaseModel):
    handle: str
    mime_type: str
    file_name: str
    file_size: int


class MetaWhatsAppTemplateSendMediaResponse(BaseModel):
    media_id: str
    mime_type: str
    file_name: str
    file_size: int


class MetaWhatsAppSendTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str
    template_name: str = Field(min_length=1, max_length=512)
    language_code: str = Field(min_length=2, max_length=32)
    parameters: Union[list[str], Dict[str, str]] = Field(default_factory=list)
    button_url_parameters: Dict[str, str] = Field(default_factory=dict)
    header_media_id: Optional[str] = Field(default=None, min_length=1, max_length=512)
    header_media_type: Optional[str] = Field(default=None, min_length=1, max_length=16)
    header_media_filename: Optional[str] = Field(default=None, max_length=180)
    localMessageId: Optional[str] = Field(default=None, max_length=255)
    conversationId: Optional[int] = Field(default=None, gt=0)


class MetaWhatsAppSendTemplateResponse(BaseModel):
    message: str
    content: Optional[str] = None
    dbMessageId: Optional[int] = None
    messageId: Optional[str] = None
    providerMessageId: Optional[str] = None
    conversationId: Optional[int] = None
    status: str
    template: MetaWhatsAppTemplateResponse


def require_meta_whatsapp_management_access(
    current_user: Union[Client, User] = Depends(get_current_user),
) -> Union[Client, User]:
    if isinstance(current_user, Client):
        return current_user
    if isinstance(current_user, User) and current_user.role in {
        "admin",
        "manager",
    }:
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Acesso permitido apenas para titulares, administradores e gerentes"
        ),
    )


def _active_company_id(current_user: Union[Client, User]) -> int:
    company_id = getattr(current_user, "company_id", None)
    if not company_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empresa ativa não selecionada",
        )
    return int(company_id)


def _root_client_id(current_user: Union[Client, User]) -> int:
    return int(
        current_user.id
        if isinstance(current_user, Client)
        else current_user.client_id
    )


def _require_visible_meta_conversation(
    db: Session,
    current_user: Union[Client, User],
    conversation_id: int,
):
    from backend.routes.whatsapp_conversations import _require_visible_conversation

    context = _require_visible_conversation(
        db,
        current_user,
        int(conversation_id),
    )
    if context.provider != "meta_cloud":
        raise service.MetaWhatsAppValidationError(
            "Templates oficiais só podem ser enviados na conversa da API Oficial"
        )
    integration = chat_service.require_active_meta_integration(
        db,
        int(context.company_id),
    )
    if str(context.external_account_id) != str(integration.phone_number_id):
        raise service.MetaWhatsAppConflictError(
            "Esta conversa pertence a uma conexão oficial que não está mais ativa"
        )
    return context


def _integration_response(
    integration: Optional[WhatsAppCloudIntegration],
    *,
    profile_picture_url: Optional[str] = None,
) -> MetaWhatsAppIntegrationResponse:
    if integration is None:
        return MetaWhatsAppIntegrationResponse(configured=False)
    metadata = dict(integration.integration_metadata or {})
    return MetaWhatsAppIntegrationResponse(
        configured=True,
        status=integration.status or "pending",
        webhook_subscription_status=(
            integration.webhook_subscription_status or "pending"
        ),
        business_id=integration.business_id,
        waba_id=integration.waba_id,
        phone_number_id=integration.phone_number_id,
        display_phone_number=integration.display_phone_number,
        verified_name=integration.verified_name,
        profile_picture_url=profile_picture_url,
        token_expires_at=integration.token_expires_at,
        last_validated_at=integration.last_validated_at,
        last_error=integration.last_error,
        coexistence=bool(metadata.get("coexistence", False)),
    )


def _raise_connection_error(exc: Exception) -> None:
    if isinstance(exc, CompanyOperationalLockBusyError):
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="A configuração da empresa está ocupada; tente novamente",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    if isinstance(exc, CompanyOperationallyBlockedError):
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="A empresa está operacionalmente bloqueada",
        ) from None
    if isinstance(exc, service.MetaWhatsAppConfigurationError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    if isinstance(exc, service.MetaWhatsAppNotConfiguredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    if isinstance(exc, service.MetaWhatsAppConflictError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None
    if isinstance(exc, service.MetaWhatsAppValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    if isinstance(exc, service.MetaWhatsAppProviderError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from None
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Não foi possível atualizar a conexão oficial",
    ) from None


@router.get("/bootstrap", response_model=MetaWhatsAppBootstrapResponse)
def get_meta_whatsapp_bootstrap(
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppBootstrapResponse:
    _active_company_id(current_user)
    config = service.get_global_configuration()
    return MetaWhatsAppBootstrapResponse(
        available=config.available,
        app_id=config.app_id or None,
        configuration_id=config.configuration_id or None,
        graph_api_version=config.graph_api_version,
        callback_url=config.callback_url or None,
        missing_configuration=list(config.missing_configuration),
    )


@router.get("", response_model=MetaWhatsAppIntegrationResponse)
def get_meta_whatsapp_integration(
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppIntegrationResponse:
    company_id = _active_company_id(current_user)
    integration = service.get_company_whatsapp_cloud_integration(
        db,
        company_id,
    )
    profile_picture_url = (
        service.get_company_whatsapp_cloud_profile_picture_url(
            db,
            company_id,
        )
        if integration is not None
        else None
    )
    return _integration_response(
        integration,
        profile_picture_url=profile_picture_url,
    )


@router.get(
    "/session-window",
    response_model=MetaWhatsAppSessionWindowResponse,
)
def get_meta_whatsapp_session_window(
    phone: str,
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppSessionWindowResponse:
    company_id = _active_company_id(current_user)
    try:
        integration = chat_service.require_active_meta_integration(db, company_id)
        window = chat_service.get_customer_service_window(
            db,
            client_id=_root_client_id(current_user),
            company_id=company_id,
            phone=phone,
            integration=integration,
        )
    except service.MetaWhatsAppConnectionError as exc:
        _raise_connection_error(exc)
    return MetaWhatsAppSessionWindowResponse(**window)


@router.get("/templates", response_model=MetaWhatsAppTemplatesResponse)
def get_meta_whatsapp_templates(
    status_filter: str = Query("APPROVED", alias="status", min_length=2, max_length=40),
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppTemplatesResponse:
    company_id = _active_company_id(current_user)
    try:
        if str(status_filter).strip().upper() != "APPROVED":
            require_meta_whatsapp_management_access(current_user)
        templates = template_service.list_templates(
            db,
            company_id=company_id,
            status=status_filter,
        )
    except service.MetaWhatsAppConnectionError as exc:
        _raise_connection_error(exc)
    return MetaWhatsAppTemplatesResponse(templates=templates)


@router.post("/templates", response_model=MetaWhatsAppTemplateResponse)
def create_meta_whatsapp_template(
    payload: MetaWhatsAppCreateTemplateRequest,
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(
        require_meta_whatsapp_management_access
    ),
) -> MetaWhatsAppTemplateResponse:
    company_id = _active_company_id(current_user)
    try:
        template = template_service.create_template(
            db,
            company_id=company_id,
            payload=payload.model_dump(exclude_none=True),
        )
    except service.MetaWhatsAppConnectionError as exc:
        _raise_connection_error(exc)
    return MetaWhatsAppTemplateResponse(**template)


async def _read_template_media(file: UploadFile) -> tuple[bytes, str, str]:
    mimetype = str(file.content_type or "").split(";", 1)[0].strip().lower()
    size_limit = template_service.media_size_limit(mimetype)
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(min(1024 * 1024, size_limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > size_limit:
            raise template_service.MetaWhatsAppTemplateMediaTooLargeError(
                f"O arquivo excede o limite de {size_limit // (1024 * 1024)} MB"
            )
    return b"".join(chunks), mimetype, str(file.filename or "media")


def _raise_template_media_error(exc: Exception) -> None:
    if isinstance(exc, template_service.MetaWhatsAppTemplateMediaTooLargeError):
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(exc),
        ) from None
    if isinstance(exc, service.MetaWhatsAppConnectionError):
        _raise_connection_error(exc)
    raise exc


@router.post(
    "/template-media",
    response_model=MetaWhatsAppTemplateMediaResponse,
)
async def upload_meta_whatsapp_template_sample(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(
        require_meta_whatsapp_management_access
    ),
) -> MetaWhatsAppTemplateMediaResponse:
    company_id = _active_company_id(current_user)
    try:
        content, mimetype, filename = await _read_template_media(file)
        handle, media = template_service.upload_template_sample(
            db,
            company_id=company_id,
            content=content,
            mimetype=mimetype,
            filename=filename,
        )
    except Exception as exc:
        _raise_template_media_error(exc)
    return MetaWhatsAppTemplateMediaResponse(
        handle=handle,
        mime_type=media.mimetype,
        file_name=media.filename,
        file_size=len(media.content),
    )


@router.post(
    "/template-send-media",
    response_model=MetaWhatsAppTemplateSendMediaResponse,
)
async def upload_meta_whatsapp_template_send_media(
    template_name: str = Form(..., min_length=1, max_length=512),
    language_code: str = Form(..., min_length=2, max_length=32),
    media_type: str = Form(..., min_length=3, max_length=16),
    conversation_id: int = Form(..., alias="conversationId", gt=0),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppTemplateSendMediaResponse:
    company_id = _active_company_id(current_user)
    try:
        _require_visible_meta_conversation(
            db,
            current_user,
            conversation_id,
        )
        content, mimetype, filename = await _read_template_media(file)
        media_id, media = template_service.upload_template_send_media(
            db,
            company_id=company_id,
            template_name=template_name,
            language_code=language_code,
            expected_type=media_type,
            content=content,
            mimetype=mimetype,
            filename=filename,
        )
    except Exception as exc:
        _raise_template_media_error(exc)
    return MetaWhatsAppTemplateSendMediaResponse(
        media_id=media_id,
        mime_type=media.mimetype,
        file_name=media.filename,
        file_size=len(media.content),
    )


@router.post(
    "/send-template",
    response_model=MetaWhatsAppSendTemplateResponse,
)
def send_meta_whatsapp_template(
    payload: MetaWhatsAppSendTemplateRequest,
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(get_current_user),
) -> MetaWhatsAppSendTemplateResponse:
    company_id = _active_company_id(current_user)
    client_id = _root_client_id(current_user)
    conversation_context = None
    try:
        phone = chat_service.normalize_whatsapp_phone(payload.phone)
        if payload.conversationId is not None:
            conversation_context = _require_visible_meta_conversation(
                db,
                current_user,
                payload.conversationId,
            )
            if conversation_context.provider != "meta_cloud":
                raise service.MetaWhatsAppValidationError(
                    "Templates oficiais só podem ser enviados na conversa da API Oficial"
                )
            if chat_service.normalize_whatsapp_phone(
                conversation_context.contact_phone
            ) != phone:
                raise service.MetaWhatsAppValidationError(
                    "A conversa WhatsApp não corresponde ao contato informado"
                )
        else:
            # Consumidores legados ainda podem omitir o ID. Materializar a
            # conversa oficial evita gravar uma mensagem órfã e mantém o
            # roteamento determinístico mesmo quando WAHA também está ativo.
            contact = db.query(Contact).filter(
                Contact.client_id == int(client_id),
                Contact.company_id == int(company_id),
                Contact.phone == phone,
            ).one_or_none()
            if contact is None:
                raise service.MetaWhatsAppValidationError(
                    "Contato não encontrado para o envio do template"
                )
            from backend.routes.whatsapp_conversations import _require_visible_contact

            contact = _require_visible_contact(
                db,
                current_user,
                contact_id=int(contact.id),
                client_id=int(client_id),
                company_id=int(company_id),
            )
            integration = service.get_active_company_whatsapp_cloud_integration(
                db,
                int(company_id),
            )
            if integration is None:
                raise service.MetaWhatsAppConflictError(
                    "A conexão oficial do WhatsApp não está ativa"
                )
            from backend.services.whatsapp_conversation_service import (
                resolve_inbound_conversation,
            )

            conversation_context = resolve_inbound_conversation(
                db,
                company_id=int(company_id),
                client_id=int(client_id),
                contact_id=int(contact.id),
                provider="meta_cloud",
                external_account_id=str(integration.phone_number_id),
                display_phone_number=integration.display_phone_number,
                display_name=integration.verified_name,
            )
        template = chat_service.find_approved_template(
            db,
            company_id=company_id,
            template_name=payload.template_name,
            language_code=payload.language_code,
        )
        components, rendered_body = chat_service.build_template_components(
            template,
            payload.parameters,
            button_url_parameters=payload.button_url_parameters,
            header_media_id=payload.header_media_id,
            header_media_type=payload.header_media_type,
            header_media_filename=payload.header_media_filename,
        )
    except service.MetaWhatsAppConnectionError as exc:
        _raise_connection_error(exc)

    from backend.services.meta_whatsapp_template_delivery import deliver_template

    result = deliver_template(
        db,
        company_id=company_id,
        client_id=client_id,
        phone=phone,
        conversation_context=conversation_context,
        template=template,
        components=components,
        rendered_body=rendered_body,
        template_name=payload.template_name,
        language_code=payload.language_code,
        parameters=payload.parameters,
        button_url_parameters=payload.button_url_parameters,
        header_media_id=payload.header_media_id,
        header_media_type=payload.header_media_type,
        header_media_filename=payload.header_media_filename,
        local_message_id=payload.localMessageId,
    )
    return MetaWhatsAppSendTemplateResponse(**result)

@router.get("/media/{company_id}/{filename:path}")
@router.head("/media/{company_id}/{filename:path}")
def get_meta_whatsapp_media(
    company_id: int,
    filename: str,
    current_user: Union[Client, User] = Depends(get_current_user),
) -> FileResponse:
    """Serve midia Meta somente para a empresa ativa autenticada."""
    if _active_company_id(current_user) != int(company_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso negado para esta empresa",
        )

    try:
        media_path = resolve_meta_whatsapp_media_path(company_id, filename)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Caminho de mídia inválido",
        ) from None

    if not media_path.exists() or not media_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Mídia não encontrada",
        )

    guessed_media_type = mimetypes.guess_type(media_path.name)[0]
    inline_safe = guessed_media_type in SAFE_INLINE_META_MEDIA_TYPES
    response_headers = {
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
    }
    if not inline_safe:
        return FileResponse(
            str(media_path),
            media_type="application/octet-stream",
            filename=media_path.name,
            content_disposition_type="attachment",
            headers=response_headers,
        )
    return FileResponse(
        str(media_path),
        media_type=guessed_media_type,
        headers=response_headers,
    )


@router.post("/complete", response_model=MetaWhatsAppIntegrationResponse)
def complete_meta_whatsapp_integration(
    payload: MetaWhatsAppCompleteRequest,
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(
        require_meta_whatsapp_management_access
    ),
) -> MetaWhatsAppIntegrationResponse:
    company_id = _active_company_id(current_user)
    remote_configuration_completed = False
    try:
        # The service intentionally commits an encrypted ``pending`` checkpoint
        # before subscribe/register.  This route commit is only the final
        # promotion to active plus the atomic WAHA switch.
        integration = service.complete_company_whatsapp_cloud_connection(
            db,
            company_id,
            code=payload.oauth_code(),
            business_id=payload.business_id,
            waba_id=payload.waba_id,
            phone_number_id=payload.phone_number_id,
            coexistence=payload.coexistence,
        )
        remote_configuration_completed = True
        db.commit()
    except (
        service.MetaWhatsAppConnectionError,
        CompanyOperationalLockBusyError,
        CompanyOperationallyBlockedError,
    ) as exc:
        db.rollback()
        _raise_connection_error(exc)
    except IntegrityError:
        db.rollback()
        _raise_connection_error(
            service.MetaWhatsAppConflictError(
                "Este número da Meta já está conectado a outra empresa"
            )
        )
    except Exception:
        db.rollback()
        if remote_configuration_completed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "A configuração remota foi concluída e ficou salva como "
                    "pendente; use Validar conexão para reconciliar"
                ),
            ) from None
        raise
    db.refresh(integration)
    return _integration_response(
        integration,
        profile_picture_url=(
            service.get_company_whatsapp_cloud_profile_picture_url(
                db,
                company_id,
            )
        ),
    )


@router.post("/validate", response_model=MetaWhatsAppIntegrationResponse)
def validate_meta_whatsapp_integration(
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(
        require_meta_whatsapp_management_access
    ),
) -> MetaWhatsAppIntegrationResponse:
    company_id = _active_company_id(current_user)
    try:
        integration = service.validate_company_whatsapp_cloud_connection(
            db,
            company_id,
        )
        db.commit()
    except (
        service.MetaWhatsAppConfigurationError,
        service.MetaWhatsAppValidationError,
        service.MetaWhatsAppProviderError,
    ) as exc:
        # Validation failures persist a safe provider status and atomically
        # restore the prior WAHA routing state. Recoverable onboarding
        # checkpoints remain pending so a later validation can retry.
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise
        _raise_connection_error(exc)
    except (
        service.MetaWhatsAppConnectionError,
        CompanyOperationalLockBusyError,
        CompanyOperationallyBlockedError,
    ) as exc:
        db.rollback()
        _raise_connection_error(exc)
    except Exception:
        db.rollback()
        raise
    db.refresh(integration)
    return _integration_response(
        integration,
        profile_picture_url=(
            service.get_company_whatsapp_cloud_profile_picture_url(
                db,
                company_id,
            )
        ),
    )


@router.delete("", response_model=MetaWhatsAppIntegrationResponse)
def delete_meta_whatsapp_integration(
    db: Session = Depends(get_db),
    current_user: Union[Client, User] = Depends(
        require_meta_whatsapp_management_access
    ),
) -> MetaWhatsAppIntegrationResponse:
    company_id = _active_company_id(current_user)
    try:
        deleted = service.delete_company_whatsapp_cloud_connection(
            db,
            company_id,
        )
        if deleted:
            db.commit()
        else:
            db.rollback()
    except (
        service.MetaWhatsAppConnectionError,
        CompanyOperationalLockBusyError,
        CompanyOperationallyBlockedError,
    ) as exc:
        db.rollback()
        _raise_connection_error(exc)
    except Exception:
        db.rollback()
        raise
    return _integration_response(None)
