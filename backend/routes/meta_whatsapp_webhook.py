"""Webhook publico da API oficial do WhatsApp Cloud.

O corpo bruto e autenticado antes de qualquer parse, auditoria ou roteamento.
Cada evento e vinculado exclusivamente pelo ``metadata.phone_number_id``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.integrations.meta_whatsapp_cloud import build_meta_inbound_envelope
from backend.services.company_access_control import get_company_operational_epoch
from backend.services.message_metadata import (
    update_message_delivery_status,
    update_message_reactions,
)
from backend.services.meta_whatsapp_connection_service import (
    expire_company_whatsapp_cloud_integration_if_needed,
)
from backend.webhook_audit import update_audit_status


logger = logging.getLogger(__name__)
router = APIRouter()

SUPPORTED_MESSAGE_TYPES = {
    "text",
    "image",
    "audio",
    "video",
    "document",
    "contacts",
    "button",
    "interactive",
}
EXPLICITLY_UNSUPPORTED_MESSAGE_TYPES = {"sticker"}
META_DELIVERY_STATUSES = {"sent", "delivered", "read", "failed"}


@dataclass(frozen=True)
class MetaTenant:
    company_id: int
    phone_number_id: str


def _app_secret() -> str:
    return str(os.getenv("META_WHATSAPP_APP_SECRET") or "").strip()


def _verify_token() -> str:
    return str(os.getenv("META_WHATSAPP_WEBHOOK_VERIFY_TOKEN") or "").strip()


def _max_webhook_body_bytes() -> int:
    raw_value = str(
        os.getenv("META_WHATSAPP_MAX_WEBHOOK_BYTES") or str(2 * 1024 * 1024)
    ).strip()
    try:
        configured = int(raw_value)
    except ValueError:
        configured = 2 * 1024 * 1024
    return max(64 * 1024, min(configured, 16 * 1024 * 1024))


async def _read_limited_webhook_body(request: Request) -> bytes:
    """Buffer only a bounded webhook body before the raw-body HMAC check."""
    max_bytes = _max_webhook_body_bytes()
    content_length = str(request.headers.get("content-length") or "").strip()
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Webhook Meta excede o limite permitido",
                )
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Content-Length invalido",
            ) from None

    chunks = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(chunks) + len(chunk) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail="Webhook Meta excede o limite permitido",
            )
        chunks.extend(chunk)
    return bytes(chunks)


def verify_meta_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    """Valida ``X-Hub-Signature-256`` em tempo constante."""
    signature = str(signature_header or "").strip()
    secret = str(app_secret or "").strip()
    if not raw_body or not secret or not signature.startswith("sha256="):
        return False
    supplied = signature.split("=", 1)[1].strip().lower()
    if len(supplied) != 64 or any(char not in "0123456789abcdef" for char in supplied):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def _active_meta_tenant_rows(
    db: Session,
    phone_number_id: str,
    *,
    require_valid_token: bool,
) -> list[Any]:
    token_filter = (
        """
               AND (
                    integration.token_expires_at IS NULL
                    OR integration.token_expires_at > NOW()
               )
        """
        if require_valid_token
        else ""
    )
    return db.execute(
        text(f"""
            SELECT integration.company_id, integration.phone_number_id
              FROM whatsapp_cloud_integrations AS integration
              JOIN companies AS company ON company.id = integration.company_id
             WHERE integration.phone_number_id = :phone_number_id
               AND integration.status = 'active'
               AND integration.webhook_subscription_status = 'subscribed'
               AND company.operational_status = 'active'
               {token_filter}
             ORDER BY integration.company_id
        """),
        {"phone_number_id": str(phone_number_id)},
    ).fetchall()


def _resolve_meta_tenant(db: Session, phone_number_id: str) -> Optional[MetaTenant]:
    rows = _active_meta_tenant_rows(
        db,
        phone_number_id,
        require_valid_token=False,
    )
    if not rows:
        return None
    if len(rows) != 1:
        company_ids = [getattr(row, "company_id", None) for row in rows]
        logger.error(
            "[Meta Webhook] Phone Number ID ambiguo; evento rejeitado companies=%s",
            company_ids,
        )
        raise HTTPException(status_code=409, detail="Mapeamento de WhatsApp ambiguo")

    candidate = rows[0]
    company_id = int(candidate.company_id)
    if expire_company_whatsapp_cloud_integration_if_needed(db, company_id):
        # O evento só recebe 200 depois que o fallback WAHA e a invalidação da
        # credencial expirada estiverem persistidos. Se o commit falhar, a
        # exceção mantém o processamento fail-closed e a Meta pode reenviar.
        db.commit()
        logger.warning(
            "[Meta Webhook] Credencial expirada invalidada antes do evento "
            "company_id=%s",
            company_id,
        )
        return None

    # O helper adquire a mesma fence usada pelo onboarding. Reconsultar sob a
    # fence impede que um candidato lido antes de uma desconexão concorrente
    # seja devolvido e também aplica o filtro temporal fail-closed.
    rows = _active_meta_tenant_rows(
        db,
        phone_number_id,
        require_valid_token=True,
    )
    if not rows:
        return None
    if len(rows) != 1:
        company_ids = [getattr(row, "company_id", None) for row in rows]
        logger.error(
            "[Meta Webhook] Phone Number ID ambiguo apos validacao; "
            "evento rejeitado companies=%s",
            company_ids,
        )
        raise HTTPException(status_code=409, detail="Mapeamento de WhatsApp ambiguo")
    row = rows[0]
    return MetaTenant(
        company_id=int(row.company_id),
        phone_number_id=str(row.phone_number_id),
    )


def _safe_phone(value: Any) -> str:
    return "".join(char for char in str(value or "") if char.isdigit())


def _audit_payload(
    *,
    phone_number_id: str,
    event: Mapping[str, Any],
    provider_event_type: str,
) -> Dict[str, Any]:
    return {
        "provider": "meta_cloud",
        "phone_number_id": str(phone_number_id),
        "event_type": provider_event_type,
        "event": dict(event),
    }


def _create_meta_audit_once(
    db: Session,
    *,
    tenant: MetaTenant,
    message_id: str,
    message_type: str,
    phone: str,
    payload: Mapping[str, Any],
) -> tuple[Optional[int], Optional[int]]:
    """Cria auditoria e dedupe duravel sob advisory lock transacional."""
    dedupe_key = f"meta:{tenant.company_id}:{message_type}:{message_id}"
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:dedupe_key, 0))"),
        {"dedupe_key": dedupe_key},
    )
    existing = db.execute(
        text("""
            SELECT id
              FROM webhook_audit
             WHERE company_id = :company_id
               AND message_id = :message_id
               AND message_type = :message_type
               AND status NOT IN ('queue_failed', 'failed')
             ORDER BY id DESC
             LIMIT 1
        """),
        {
            "company_id": tenant.company_id,
            "message_id": str(message_id),
            "message_type": str(message_type),
        },
    ).fetchone()
    if existing:
        duplicate_id = int(existing.id)
        db.rollback()
        return None, duplicate_id

    result = db.execute(
        text("""
            INSERT INTO webhook_audit
            (
                instance_id, company_id, message_id, phone, message_type,
                message_data, status
            )
            VALUES
            (
                :instance_id, :company_id, :message_id, :phone, :message_type,
                CAST(:message_data AS JSONB), 'received'
            )
            RETURNING id
        """),
        {
            "instance_id": f"company_{tenant.company_id}_meta_cloud",
            "company_id": tenant.company_id,
            "message_id": str(message_id),
            "phone": str(phone or ""),
            "message_type": str(message_type),
            "message_data": json.dumps(dict(payload), ensure_ascii=False),
        },
    )
    audit_id = int(result.fetchone()[0])
    db.commit()
    return audit_id, None


def _contact_name(contacts: Any, sender_phone: str) -> str:
    if not isinstance(contacts, list):
        return sender_phone
    for contact in contacts:
        if not isinstance(contact, Mapping):
            continue
        if _safe_phone(contact.get("wa_id")) != _safe_phone(sender_phone):
            continue
        profile = contact.get("profile")
        profile = profile if isinstance(profile, Mapping) else {}
        return str(profile.get("name") or sender_phone)
    return sender_phone


def _iter_changes(payload: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    entries = payload.get("entry")
    entries = entries if isinstance(entries, list) else []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        changes = entry.get("changes")
        changes = changes if isinstance(changes, list) else []
        for change in changes:
            if not isinstance(change, Mapping) or change.get("field") != "messages":
                continue
            value = change.get("value")
            if isinstance(value, Mapping):
                yield value


def _clamped_customer_message_timestamp(
    provider_timestamp: Any,
    *,
    server_received_at: datetime,
) -> datetime:
    """Fixa o timestamp da janela no recebimento, sem confiar no relógio remoto."""

    try:
        raw_timestamp = float(str(provider_timestamp or "").strip())
        if raw_timestamp > 10_000_000_000:
            raw_timestamp /= 1000
        parsed = datetime.fromtimestamp(raw_timestamp, tz=timezone.utc)
        if raw_timestamp <= 0:
            raise ValueError("timestamp inválido")
    except (OverflowError, TypeError, ValueError):
        parsed = server_received_at
    return min(parsed, server_received_at)


def _record_meta_customer_window(
    db: Session,
    *,
    tenant: MetaTenant,
    contact_phone: str,
    message_id: str,
    provider_timestamp: Any,
    server_received_at: datetime,
) -> datetime:
    """Admite a janela antes de qualquer filtro, fila ou processamento."""

    customer_message_at = _clamped_customer_message_timestamp(
        provider_timestamp,
        server_received_at=server_received_at,
    )
    try:
        db.execute(
            text(
                """
                INSERT INTO meta_whatsapp_customer_windows
                    (company_id, phone_number_id, contact_phone,
                     last_customer_message_id, last_customer_message_at,
                     updated_at)
                VALUES
                    (:company_id, :phone_number_id, :contact_phone,
                     :message_id, :customer_message_at, CURRENT_TIMESTAMP)
                ON CONFLICT (company_id, phone_number_id, contact_phone)
                DO UPDATE
                   SET last_customer_message_id =
                           EXCLUDED.last_customer_message_id,
                       last_customer_message_at =
                           EXCLUDED.last_customer_message_at,
                       updated_at = CURRENT_TIMESTAMP
                 WHERE meta_whatsapp_customer_windows.last_customer_message_id
                           IS DISTINCT FROM EXCLUDED.last_customer_message_id
                   AND EXCLUDED.last_customer_message_at >
                           meta_whatsapp_customer_windows.last_customer_message_at
                """
            ),
            {
                "company_id": int(tenant.company_id),
                "phone_number_id": str(tenant.phone_number_id),
                "contact_phone": contact_phone,
                "message_id": str(message_id),
                "customer_message_at": customer_message_at,
            },
        )
        # Durability boundary: unsupported messages and later queue/worker
        # failures must still open the customer-service window.
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "[Meta Webhook] Falha ao registrar janela company_id=%s",
            tenant.company_id,
        )
        raise HTTPException(
            status_code=503,
            detail="Falha ao registrar a janela de atendimento",
        ) from None
    return customer_message_at


def _handle_status(
    db: Session,
    *,
    tenant: MetaTenant,
    status_event: Mapping[str, Any],
) -> str:
    message_id = str(status_event.get("id") or "").strip()
    status = str(status_event.get("status") or "").strip().lower()
    if not message_id or status not in META_DELIVERY_STATUSES:
        return "ignored"
    phone = _safe_phone(status_event.get("recipient_id"))
    audit_id, duplicate_id = _create_meta_audit_once(
        db,
        tenant=tenant,
        message_id=message_id,
        message_type=f"meta:status:{status}",
        phone=phone,
        payload=_audit_payload(
            phone_number_id=tenant.phone_number_id,
            event=status_event,
            provider_event_type="status",
        ),
    )
    if duplicate_id:
        return "duplicate"
    updated = update_message_delivery_status(
        db=db,
        company_id=tenant.company_id,
        provider_message_id=message_id,
        status=status,
        ack=status,
        ack_name=status.upper(),
        publish=True,
        provider="meta_cloud",
    )
    if audit_id:
        update_audit_status(
            db,
            audit_id,
            "completed" if updated else "failed",
            error="Status Meta atualizado" if updated else "Status sem mensagem local",
        )
    if not updated:
        # O Graph pode entregar o status antes de o envio HTTP concluir o commit
        # da mensagem local. Marcar a auditoria como ``failed`` a deixa fora do
        # dedupe terminal e o 503 faz a Meta reenviar o mesmo evento. Quando a
        # linha existir, a nova tentativa termina como ``completed`` e passa a
        # bloquear duplicatas posteriores.
        raise HTTPException(
            status_code=503,
            detail="Status Meta aguardando persistência local",
            headers={"Retry-After": "2"},
        )
    return "completed"


def _handle_reaction(
    db: Session,
    *,
    tenant: MetaTenant,
    message: Mapping[str, Any],
) -> str:
    reaction = message.get("reaction")
    reaction = reaction if isinstance(reaction, Mapping) else {}
    event_id = str(message.get("id") or "").strip()
    target_id = str(reaction.get("message_id") or "").strip()
    if not event_id or not target_id:
        return "ignored"
    phone = _safe_phone(message.get("from"))
    audit_id, duplicate_id = _create_meta_audit_once(
        db,
        tenant=tenant,
        message_id=event_id,
        message_type="meta:reaction",
        phone=phone,
        payload=_audit_payload(
            phone_number_id=tenant.phone_number_id,
            event=message,
            provider_event_type="reaction",
        ),
    )
    if duplicate_id:
        return "duplicate"
    updated = update_message_reactions(
        db=db,
        company_id=tenant.company_id,
        provider_message_id=target_id,
        reaction=str(reaction.get("emoji") or ""),
        actor_id=phone,
        from_me=False,
        reaction_message_id=event_id,
        timestamp=message.get("timestamp"),
        publish=True,
        provider="meta_cloud",
    )
    if audit_id:
        update_audit_status(
            db,
            audit_id,
            "completed" if updated else "failed",
            error="Reacao Meta atualizada" if updated else "Reacao sem mensagem local",
        )
    return "completed" if updated else "ignored"


def _queue_message(
    db: Session,
    *,
    tenant: MetaTenant,
    message: Mapping[str, Any],
    contacts: Any,
) -> str:
    server_received_at = datetime.now(timezone.utc)
    message_id = str(message.get("id") or "").strip()
    sender_phone = _safe_phone(message.get("from"))
    raw_type = str(message.get("type") or "").strip().lower()
    if not message_id or not sender_phone:
        return "ignored"
    _record_meta_customer_window(
        db,
        tenant=tenant,
        contact_phone=sender_phone,
        message_id=message_id,
        provider_timestamp=message.get("timestamp"),
        server_received_at=server_received_at,
    )
    if raw_type == "reaction":
        return _handle_reaction(db, tenant=tenant, message=message)

    audit_id, duplicate_id = _create_meta_audit_once(
        db,
        tenant=tenant,
        message_id=message_id,
        message_type="meta:message",
        phone=sender_phone,
        payload=_audit_payload(
            phone_number_id=tenant.phone_number_id,
            event=message,
            provider_event_type="message",
        ),
    )
    if duplicate_id:
        return "duplicate"
    if raw_type not in SUPPORTED_MESSAGE_TYPES:
        explicitly_unsupported = raw_type in EXPLICITLY_UNSUPPORTED_MESSAGE_TYPES
        reason = (
            f"Tipo Meta explicitamente nao suportado no chat: {raw_type}"
            if explicitly_unsupported
            else f"Tipo Meta nao suportado: {raw_type or 'unknown'}"
        )
        if audit_id:
            update_audit_status(
                db,
                audit_id,
                "ignored",
                error=reason,
            )
        logger.info(
            "[Meta Webhook] Evento nao enfileirado company_id=%s "
            "message_id=%s type=%s reason=%s",
            tenant.company_id,
            message_id,
            raw_type or "unknown",
            reason,
        )
        return "ignored"

    envelope = build_meta_inbound_envelope(
        message,
        contact_name=_contact_name(contacts, sender_phone),
        phone_number_id=tenant.phone_number_id,
    )
    operational_epoch = get_company_operational_epoch(db, tenant.company_id)
    task_data = {
        "provider": "meta_cloud",
        "payload": envelope,
        "session_name": None,
        "audit_id": audit_id,
        "company_id": tenant.company_id,
        "phone_number_id": tenant.phone_number_id,
        "server_received_at": server_received_at.isoformat(),
        "operational_epoch": operational_epoch,
        "debug_mode": False,
    }
    try:
        from backend.worker.process_message_waha import process_incoming_waha_message

        task = process_incoming_waha_message.apply_async(
            args=[task_data],
            queue="waha_messages_queue",
        )
        if audit_id:
            update_audit_status(db, audit_id, "queued", task_id=str(task.id))
        return "queued"
    except Exception as exc:
        logger.exception(
            "[Meta Webhook] Falha ao enfileirar evento company_id=%s message_id=%s",
            tenant.company_id,
            message_id,
        )
        if audit_id:
            update_audit_status(db, audit_id, "queue_failed", error=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Falha ao enfileirar webhook Meta") from exc


@router.get("/meta/whatsapp")
async def verify_meta_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
) -> Response:
    configured_token = _verify_token()
    if not configured_token:
        raise HTTPException(status_code=503, detail="Webhook Meta nao configurado")
    if hub_mode != "subscribe" or not hmac.compare_digest(
        str(hub_verify_token or ""), configured_token
    ):
        raise HTTPException(status_code=403, detail="Verificacao de webhook invalida")
    return Response(content=str(hub_challenge or ""), media_type="text/plain")


@router.post("/meta/whatsapp")
async def receive_meta_webhook(request: Request, db: Session = Depends(get_db)) -> Dict[str, Any]:
    secret = _app_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Webhook Meta nao configurado")
    raw_body = await _read_limited_webhook_body(request)

    # Regra de seguranca: nada abaixo desta linha roda antes do HMAC valido.
    if not verify_meta_signature(
        raw_body,
        request.headers.get("X-Hub-Signature-256", ""),
        secret,
    ):
        raise HTTPException(status_code=401, detail="Assinatura de webhook invalida")

    try:
        payload = json.loads(raw_body)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Payload JSON invalido") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload JSON invalido")
    if payload.get("object") != "whatsapp_business_account":
        return {"status": "ignored", "reason": "unsupported_object"}

    counters = {"queued": 0, "completed": 0, "ignored": 0, "duplicate": 0}
    for value in _iter_changes(payload):
        metadata = value.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        phone_number_id = str(metadata.get("phone_number_id") or "").strip()
        if not phone_number_id:
            counters["ignored"] += 1
            continue
        tenant = _resolve_meta_tenant(db, phone_number_id)
        if tenant is None:
            logger.warning("[Meta Webhook] Evento sem integracao ativa para Phone Number ID informado")
            counters["ignored"] += 1
            continue

        statuses = value.get("statuses")
        statuses = statuses if isinstance(statuses, list) else []
        for status_event in statuses:
            if isinstance(status_event, Mapping):
                result = _handle_status(db, tenant=tenant, status_event=status_event)
                counters[result] = counters.get(result, 0) + 1

        messages = value.get("messages")
        messages = messages if isinstance(messages, list) else []
        contacts = value.get("contacts")
        for message in messages:
            if isinstance(message, Mapping):
                result = _queue_message(
                    db,
                    tenant=tenant,
                    message=message,
                    contacts=contacts,
                )
                counters[result] = counters.get(result, 0) + 1

    return {"status": "accepted", **counters}
