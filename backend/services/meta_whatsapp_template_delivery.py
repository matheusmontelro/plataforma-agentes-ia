"""Entrega compartilhada de templates para chat e automações.

Recebe contexto validado pelo chamador e registra a tentativa antes do envio.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services import meta_whatsapp_chat_service as chat_service
from backend.services.message_metadata import (
    mark_local_message_delivery_failed,
    update_message_delivery_status,
)
from backend.services.whatsapp_conversation_service import WhatsAppConversationContext


def deliver_template(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    phone: str,
    conversation_context: WhatsAppConversationContext,
    template: Dict[str, Any],
    components: list[Dict[str, Any]],
    rendered_body: str,
    template_name: str,
    language_code: str,
    parameters: list[str] | Dict[str, str],
    button_url_parameters: Optional[Dict[str, str]] = None,
    header_media_id: Optional[str] = None,
    header_media_type: Optional[str] = None,
    header_media_filename: Optional[str] = None,
    local_message_id: Optional[str] = None,
    before_provider_request: Optional[Callable[[], None]] = None,
    order_details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persiste conteúdo e status sem duplicar a mensagem no provider."""
    persisted_template_audit: Dict[str, Any] = {
        "templateName": str(template.get("name") or template_name),
        "languageCode": str(template.get("language") or language_code),
        "category": str(template.get("category") or ""),
        "body": str(rendered_body or ""),
        "parameters": parameters,
    }
    if order_details is not None:
        persisted_template_audit["orderDetails"] = order_details
    template_buttons = chat_service.template_button_metadata(template)
    if template_buttons:
        persisted_template_audit["buttons"] = template_buttons
    normalized_button_url_parameters = chat_service.normalize_button_url_parameters(
        button_url_parameters
    )
    if normalized_button_url_parameters:
        persisted_template_audit["buttonUrlParameters"] = (
            normalized_button_url_parameters
        )
    if header_media_type:
        persisted_template_audit["headerMediaType"] = str(
            header_media_type
        ).upper()
    if header_media_filename:
        persisted_template_audit["headerMediaFilename"] = str(
            header_media_filename
        )
    from backend.services.meta_whatsapp_template_service import stored_template_header_media

    persisted_template_audit.update(stored_template_header_media(
        company_id=company_id, media_id=header_media_id, media_type=header_media_type,
    ))
    persisted_template_content = json.dumps(
        persisted_template_audit,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    inserted_message_id: Optional[int] = None
    try:
        inserted = db.execute(
            text(
                """
                INSERT INTO messages
                   (client_id, company_id, contact_phone, message_type, content,
                    sender_phone, sender_name, from_me, delivery_status,
                    conversation_id)
                VALUES
                   (:client_id, :company_id, :phone, 'template', :content,
                    'me', 'Você', true, 'sending', :conversation_id)
                RETURNING id
                """
            ),
            {
                "client_id": client_id,
                "company_id": company_id,
                "phone": phone,
                "content": persisted_template_content,
                "conversation_id": (
                    conversation_context.conversation_id
                    if conversation_context
                    else None
                ),
            },
        ).fetchone()
        inserted_message_id = int(inserted.id) if inserted else None
        if conversation_context is not None:
            db.execute(
                text(
                    """
                    UPDATE whatsapp_conversations
                       SET last_message_at = NOW(), updated_at = NOW()
                     WHERE id = :conversation_id
                       AND company_id = :company_id
                       AND client_id = :client_id
                    """
                ),
                {
                    "conversation_id": conversation_context.conversation_id,
                    "company_id": company_id,
                    "client_id": client_id,
                },
            )
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Não foi possível registrar o envio do template",
        ) from None

    try:
        from backend.integrations.whatsapp_provider import send_template

        result = send_template(
            company_id=company_id,
            phone=phone,
            template_name=template_name,
            language_code=language_code,
            components=components,
            db=db,
            persist_message=False,
            conversation_id=(
                conversation_context.conversation_id if conversation_context else None
            ),
            **({"before_provider_request": before_provider_request} if before_provider_request else {}),
        )
        provider_message_id = str(
            result.get("id") or result.get("messageId") or ""
        ).strip()
        if not provider_message_id:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="A Meta não retornou o ID da mensagem",
            )
        db.execute(
            text(
                """
                UPDATE messages
                   SET zapi_message_id = :provider_message_id,
                       delivery_status = 'sent',
                       delivery_ack = 1,
                       delivery_status_updated_at = NOW()
                 WHERE id = :message_id
                   AND client_id = :client_id
                   AND company_id = :company_id
                """
            ),
            {
                "provider_message_id": provider_message_id,
                "message_id": inserted_message_id,
                "client_id": client_id,
                "company_id": company_id,
            },
        )
        db.commit()
        update_message_delivery_status(
            db=db,
            company_id=company_id,
            provider_message_id=provider_message_id,
            status="sent",
            ack=1,
            ack_name="SERVER",
            local_message_id=local_message_id,
            publish=True,
            provider="meta_cloud",
            conversation_id=(
                conversation_context.conversation_id
                if conversation_context
                else None
            ),
        )
    except Exception:
        if inserted_message_id is not None:
            try:
                mark_local_message_delivery_failed(
                    db,
                    company_id=company_id,
                    message_db_id=inserted_message_id,
                )
            except Exception:
                db.rollback()
        raise

    return dict(
        message="Template enviado com sucesso",
        dbMessageId=inserted_message_id,
        messageId=provider_message_id,
        providerMessageId=provider_message_id,
        conversationId=(
            conversation_context.conversation_id if conversation_context else None
        ),
        status="sent",
        template=template,
        content=persisted_template_content,
    )
