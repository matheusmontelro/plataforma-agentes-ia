"""Chat WhatsApp isolado por conta de canal e conversa.

As rotas legadas por telefone continuam disponíveis durante a migração. Este
módulo é o contrato novo do chat: toda leitura ou mutação parte do ID estável da
conversa, evitando misturar WAHA e API Oficial para o mesmo contato do CRM.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from backend.auth import get_current_user
from backend.db import get_db
from backend.models import (
    Client,
    Company,
    Contact,
    Message,
    User,
    WhatsAppChannelAccount,
    WhatsAppCloudIntegration,
    WhatsAppConversation,
)
from backend.routes.webhook import (
    _build_dynamic_contact_visibility_filter,
    _require_whatsapp_scope,
)
from backend.services.message_metadata import message_metadata_for_response
from backend.services.whatsapp_conversation_service import (
    WhatsAppConversationContext,
    WhatsAppConversationNotFoundError,
    get_or_create_conversation,
    require_conversation,
    upsert_channel_account,
)


router = APIRouter(prefix="/api/whatsapp/conversations", tags=["whatsapp-chat"])


class ConversationArchiveBody(BaseModel):
    reason: Optional[str] = None


class ConversationHumanModeBody(BaseModel):
    human_mode: bool


class ConversationInboxBody(BaseModel):
    inbox_status: Literal["open", "closed"]
    expected_revision: int = Field(..., ge=0)


class ConversationCreateBody(BaseModel):
    contact_id: int = Field(..., gt=0)
    provider: Literal["waha", "meta_cloud"]


def _principal_scope(user: Union[Client, User]) -> tuple[int, int]:
    client_id = int(user.client_id) if isinstance(user, User) else int(user.id)
    company_id = int(user.company_id)
    return client_id, company_id


def _validated_scope(
    user: Union[Client, User],
    db: Session,
    *,
    client_id: Optional[int] = None,
    company_id: Optional[int] = None,
) -> tuple[int, int]:
    principal_client_id, principal_company_id = _principal_scope(user)
    target_client_id = int(client_id or principal_client_id)
    target_company_id = int(company_id or principal_company_id)
    _require_whatsapp_scope(
        user,
        target_client_id,
        target_company_id,
        db,
    )
    return target_client_id, target_company_id


def _require_visible_conversation(
    db: Session,
    user: Union[Client, User],
    conversation_id: int,
    *,
    for_update: bool = False,
) -> WhatsAppConversationContext:
    client_id, company_id = _validated_scope(user, db)
    try:
        context = require_conversation(
            db,
            conversation_id=int(conversation_id),
            company_id=company_id,
            client_id=client_id,
            for_update=for_update,
        )
    except (WhatsAppConversationNotFoundError, TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Conversa WhatsApp não encontrada") from None

    visibility_filter = _build_dynamic_contact_visibility_filter(db, user)
    visible = db.execute(
        text(
            f"""
            SELECT 1
              FROM contacts c
             WHERE c.id = :contact_id
               AND c.client_id = :client_id
               AND c.company_id = :company_id
               {visibility_filter}
            """
        ),
        {
            "contact_id": context.contact_id,
            "client_id": client_id,
            "company_id": company_id,
        },
    ).first()
    if visible is None:
        raise HTTPException(status_code=404, detail="Conversa WhatsApp não encontrada")
    return context


def _require_visible_contact(
    db: Session,
    user: Union[Client, User],
    *,
    contact_id: int,
    client_id: int,
    company_id: int,
) -> Contact:
    visibility_filter = _build_dynamic_contact_visibility_filter(db, user)
    visible = db.execute(
        text(
            f"""
            SELECT 1
              FROM contacts c
             WHERE c.id = :contact_id
               AND c.client_id = :client_id
               AND c.company_id = :company_id
               {visibility_filter}
            """
        ),
        {
            "contact_id": int(contact_id),
            "client_id": int(client_id),
            "company_id": int(company_id),
        },
    ).first()
    if visible is None:
        raise HTTPException(status_code=404, detail="Contato não encontrado")

    contact = db.query(Contact).filter(
        Contact.id == int(contact_id),
        Contact.client_id == int(client_id),
        Contact.company_id == int(company_id),
    ).one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Contato não encontrado")
    return contact


def _active_channel_account(
    db: Session,
    *,
    company_id: int,
    provider: Literal["waha", "meta_cloud"],
) -> WhatsAppChannelAccount:
    if provider == "waha":
        company = db.query(Company).filter(
            Company.id == int(company_id),
            Company.waha_enabled.is_(True),
        ).one_or_none()
        session_name = str(getattr(company, "waha_session_name", "") or "").strip()
        if not session_name:
            raise HTTPException(
                status_code=409,
                detail="A conexão WhatsApp QR desta empresa não está ativa",
            )
        return upsert_channel_account(
            db,
            company_id=company_id,
            provider="waha",
            external_account_id=session_name,
            display_name="WhatsApp QR",
        )

    integration = db.query(WhatsAppCloudIntegration).filter(
        WhatsAppCloudIntegration.company_id == int(company_id),
        WhatsAppCloudIntegration.status == "active",
        WhatsAppCloudIntegration.webhook_subscription_status == "subscribed",
    ).one_or_none()
    if integration is None:
        raise HTTPException(
            status_code=409,
            detail="A conexão oficial desta empresa não está ativa",
        )
    return upsert_channel_account(
        db,
        company_id=company_id,
        provider="meta_cloud",
        external_account_id=str(integration.phone_number_id),
        display_phone_number=integration.display_phone_number,
        display_name=integration.verified_name,
    )


def _split_csv(value: Optional[str]) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _funnel_filter(values: list[str]) -> tuple[str, dict[str, Any]]:
    if not values:
        return "", {}

    conditions: list[str] = []
    params: dict[str, Any] = {}
    stage_ids = sorted({int(item) for item in values if item.isdigit() and int(item) > 0})
    if stage_ids:
        params["pipeline_stage_ids"] = stage_ids
        conditions.append(
            """
            EXISTS (
                SELECT 1 FROM leads filter_lead
                 WHERE filter_lead.phone = c.phone
                   AND filter_lead.company_id = c.company_id
                   AND CAST(filter_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                   AND filter_lead.current_stage_id = ANY(:pipeline_stage_ids)
            )
            """
        )
    if "lead" in values:
        conditions.append(
            "EXISTS (SELECT 1 FROM leads filter_lead WHERE filter_lead.phone = c.phone AND filter_lead.company_id = c.company_id AND CAST(filter_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT))"
        )
    if "agendado" in values:
        conditions.append(
            "EXISTS (SELECT 1 FROM agendamentos filter_booking WHERE filter_booking.phone = c.phone AND filter_booking.company_id = c.company_id AND filter_booking.client_id = c.client_id)"
        )
    if "compareceu" in values:
        conditions.append(
            """
            EXISTS (
                SELECT 1 FROM comparecimentos filter_attendance
                JOIN agendamentos filter_booking ON filter_attendance.agendamento_id = filter_booking.id
                JOIN leads filter_lead ON filter_booking.lead_id = filter_lead.id
                WHERE filter_lead.phone = c.phone
                  AND filter_attendance.company_id = c.company_id
                  AND filter_attendance.client_id = c.client_id
                  AND filter_booking.company_id = c.company_id
                  AND filter_booking.client_id = c.client_id
                  AND filter_lead.company_id = c.company_id
                  AND CAST(filter_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
            )
            """
        )
    if "faltou" in values:
        conditions.append(
            """
            EXISTS (
                SELECT 1 FROM noshow_events filter_noshow
                JOIN agendamentos filter_booking ON filter_noshow.agendamento_id = filter_booking.id
                JOIN leads filter_lead ON filter_booking.lead_id = filter_lead.id
                WHERE filter_lead.phone = c.phone
                  AND filter_noshow.company_id = c.company_id
                  AND filter_noshow.client_id = c.client_id
                  AND filter_booking.company_id = c.company_id
                  AND filter_booking.client_id = c.client_id
                  AND filter_lead.company_id = c.company_id
                  AND CAST(filter_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
            )
            """
        )
    if "venda" in values:
        conditions.append(
            """
            EXISTS (
                SELECT 1 FROM vendas filter_sale
                JOIN comparecimentos filter_attendance ON filter_sale.comparecimento_id = filter_attendance.id
                JOIN agendamentos filter_booking ON filter_attendance.agendamento_id = filter_booking.id
                JOIN leads filter_lead ON filter_booking.lead_id = filter_lead.id
                WHERE filter_lead.phone = c.phone
                  AND filter_sale.company_id = c.company_id
                  AND filter_sale.client_id = c.client_id
                  AND filter_attendance.company_id = c.company_id
                  AND filter_attendance.client_id = c.client_id
                  AND filter_booking.company_id = c.company_id
                  AND filter_booking.client_id = c.client_id
                  AND filter_lead.company_id = c.company_id
                  AND CAST(filter_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
            )
            """
        )
    if not conditions:
        return " AND 1 = 0", params
    return f" AND ({' OR '.join(conditions)})", params


def _active_flow_filter(values: list[str]) -> str:
    if not values:
        return ""
    definitions = {
        "follow_up": """
            EXISTS (
                SELECT 1 FROM follow_up_executions flow_run
                JOIN leads flow_lead ON flow_run.lead_id = flow_lead.id
                WHERE flow_lead.phone = c.phone AND flow_run.company_id = c.company_id
                  AND CAST(flow_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                  AND flow_lead.company_id = c.company_id
                  AND flow_run.status IN ('SCHEDULED', 'PROCESSING')
            )
        """,
        "confirmation": """
            EXISTS (
                SELECT 1 FROM confirmation_executions flow_run
                JOIN agendamentos flow_booking ON flow_run.agendamento_id = flow_booking.id
                WHERE flow_booking.phone = c.phone AND flow_run.company_id = c.company_id
                  AND flow_booking.client_id = c.client_id
                  AND flow_booking.company_id = c.company_id
                  AND flow_run.status IN ('SCHEDULED', 'PROCESSING')
            )
        """,
        "noshow": """
            EXISTS (
                SELECT 1 FROM noshow_follow_up_executions flow_run
                JOIN leads flow_lead ON flow_run.lead_id = flow_lead.id
                WHERE flow_lead.phone = c.phone AND flow_run.company_id = c.company_id
                  AND CAST(flow_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                  AND flow_lead.company_id = c.company_id
                  AND flow_run.status IN ('SCHEDULED', 'PROCESSING')
            )
        """,
        "pos_consulta": """
            EXISTS (
                SELECT 1 FROM pos_consulta_executions flow_run
                JOIN comparecimentos flow_attendance ON flow_run.comparecimento_id = flow_attendance.id
                JOIN agendamentos flow_booking ON flow_attendance.agendamento_id = flow_booking.id
                JOIN leads flow_lead ON flow_booking.lead_id = flow_lead.id
                WHERE flow_lead.phone = c.phone AND flow_run.company_id = c.company_id
                  AND flow_attendance.client_id = c.client_id
                  AND flow_attendance.company_id = c.company_id
                  AND flow_booking.client_id = c.client_id
                  AND flow_booking.company_id = c.company_id
                  AND CAST(flow_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                  AND flow_lead.company_id = c.company_id
                  AND flow_run.status IN ('SCHEDULED', 'PROCESSING')
            )
        """,
        "pos_venda": """
            EXISTS (
                SELECT 1 FROM pos_venda_executions flow_run
                JOIN vendas flow_sale ON flow_run.venda_id = flow_sale.id
                JOIN comparecimentos flow_attendance ON flow_sale.comparecimento_id = flow_attendance.id
                JOIN agendamentos flow_booking ON flow_attendance.agendamento_id = flow_booking.id
                JOIN leads flow_lead ON flow_booking.lead_id = flow_lead.id
                WHERE flow_lead.phone = c.phone AND flow_run.company_id = c.company_id
                  AND flow_sale.client_id = c.client_id
                  AND flow_sale.company_id = c.company_id
                  AND flow_attendance.client_id = c.client_id
                  AND flow_attendance.company_id = c.company_id
                  AND flow_booking.client_id = c.client_id
                  AND flow_booking.company_id = c.company_id
                  AND CAST(flow_lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                  AND flow_lead.company_id = c.company_id
                  AND flow_run.status IN ('SCHEDULED', 'PROCESSING')
            )
        """,
    }
    conditions = [definitions[value] for value in values if value in definitions]
    return f" AND ({' OR '.join(conditions)})" if conditions else " AND 1 = 0"


def _funnel_payload(row: Any) -> tuple[str, dict[str, Any]]:
    values = row._mapping if hasattr(row, "_mapping") else row
    status: dict[str, Any] = {}
    if values.get("current_stage_id"):
        return str(values["current_stage_id"]), status
    if values.get("customer_id"):
        status["customer_id"] = values["customer_id"]
        return "cliente", status
    if values.get("venda_id"):
        status.update(
            venda_id=values["venda_id"],
            comparecimento_id=values.get("comparecimento_id"),
            agendamento_id=values.get("agendamento_id"),
        )
        return "venda", status
    if values.get("comparecimento_id"):
        status.update(
            comparecimento_id=values["comparecimento_id"],
            agendamento_id=values.get("agendamento_id"),
        )
        return "compareceu", status
    if values.get("no_show_id"):
        status.update(
            no_show_id=values["no_show_id"],
            agendamento_id=values.get("agendamento_id"),
        )
        return "faltou", status
    if values.get("agendamento_id"):
        status["agendamento_id"] = values["agendamento_id"]
        return "agendado", status
    if values.get("lead_id"):
        status["lead_id"] = values["lead_id"]
        return "lead", status
    return "contato", status


def _flow_progress_by_contact(
    db: Session,
    *,
    client_id: int,
    company_id: int,
    contact_ids: list[int],
) -> dict[int, dict[str, Any]]:
    """Carrega o mesmo resumo de fluxos da lista legada, em custo constante."""

    if not contact_ids:
        return {}
    params = {
        "client_id": int(client_id),
        "company_id": int(company_id),
        "contact_ids": contact_ids,
    }
    queries = {
        "follow_up": """
            SELECT c.id AS contact_id, progress.value AS progress
              FROM contacts c
              JOIN LATERAL (
                  SELECT json_build_object(
                      'current_step', COALESCE(MAX(run.step_number) FILTER (WHERE run.status = 'SUCCESS'), 0),
                      'total_steps', (SELECT COUNT(*) FROM follow_up_steps step WHERE step.follow_up_sequence_id = run.follow_up_sequence_id),
                      'status', 'ACTIVE',
                      'next_scheduled', MIN(run.scheduled_for) FILTER (WHERE run.status = 'SCHEDULED')
                  ) AS value
                    FROM follow_up_executions run
                    JOIN leads lead ON run.lead_id = lead.id
                   WHERE lead.phone = c.phone
                     AND run.company_id = :company_id
                     AND lead.company_id = c.company_id
                     AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     AND EXISTS (
                         SELECT 1 FROM follow_up_executions active
                          WHERE active.lead_id = run.lead_id
                            AND active.follow_up_sequence_id = run.follow_up_sequence_id
                            AND active.company_id = :company_id
                            AND active.status IN ('SCHEDULED', 'PROCESSING', 'SUCCESS')
                     )
                   GROUP BY run.follow_up_sequence_id
                   ORDER BY run.follow_up_sequence_id DESC
                   LIMIT 1
              ) progress ON TRUE
             WHERE c.client_id = :client_id
               AND c.company_id = :company_id
               AND c.id = ANY(:contact_ids)
        """,
        "confirmation": """
            SELECT c.id AS contact_id, progress.value AS progress
              FROM contacts c
              JOIN LATERAL (
                  SELECT json_build_object(
                      'current_step', COALESCE(MAX(run.step_number) FILTER (WHERE run.status = 'SUCCESS'), 0),
                      'total_steps', (SELECT COUNT(*) FROM confirmation_steps step WHERE step.confirmation_sequence_id = run.confirmation_sequence_id),
                      'status', 'ACTIVE',
                      'next_scheduled', MIN(run.scheduled_for) FILTER (WHERE run.status = 'SCHEDULED')
                  ) AS value
                    FROM confirmation_executions run
                    JOIN agendamentos booking ON run.agendamento_id = booking.id
                   WHERE booking.phone = c.phone
                     AND run.company_id = :company_id
                     AND booking.company_id = c.company_id
                     AND booking.client_id = c.client_id
                     AND EXISTS (
                         SELECT 1 FROM confirmation_executions active
                          WHERE active.agendamento_id = run.agendamento_id
                            AND active.confirmation_sequence_id = run.confirmation_sequence_id
                            AND active.company_id = :company_id
                            AND active.status IN ('SCHEDULED', 'PROCESSING', 'SUCCESS')
                     )
                   GROUP BY run.confirmation_sequence_id
                   ORDER BY run.confirmation_sequence_id DESC
                   LIMIT 1
              ) progress ON TRUE
             WHERE c.client_id = :client_id
               AND c.company_id = :company_id
               AND c.id = ANY(:contact_ids)
        """,
        "noshow": """
            SELECT c.id AS contact_id, progress.value AS progress
              FROM contacts c
              JOIN LATERAL (
                  SELECT json_build_object(
                      'current_step', COALESCE(MAX(run.step_number) FILTER (WHERE run.status = 'SUCCESS'), 0),
                      'total_steps', (SELECT COUNT(*) FROM noshow_follow_up_steps step WHERE step.noshow_follow_up_sequence_id = run.noshow_follow_up_sequence_id),
                      'status', 'ACTIVE',
                      'next_scheduled', MIN(run.scheduled_for) FILTER (WHERE run.status = 'SCHEDULED')
                  ) AS value
                    FROM noshow_follow_up_executions run
                    JOIN leads lead ON run.lead_id = lead.id
                   WHERE lead.phone = c.phone
                     AND run.company_id = :company_id
                     AND lead.company_id = c.company_id
                     AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     AND EXISTS (
                         SELECT 1 FROM noshow_follow_up_executions active
                          WHERE active.lead_id = run.lead_id
                            AND active.noshow_follow_up_sequence_id = run.noshow_follow_up_sequence_id
                            AND active.company_id = :company_id
                            AND active.status IN ('SCHEDULED', 'PROCESSING', 'SUCCESS')
                     )
                   GROUP BY run.noshow_follow_up_sequence_id
                   ORDER BY run.noshow_follow_up_sequence_id DESC
                   LIMIT 1
              ) progress ON TRUE
             WHERE c.client_id = :client_id
               AND c.company_id = :company_id
               AND c.id = ANY(:contact_ids)
        """,
        "pos_consulta": """
            SELECT c.id AS contact_id, progress.value AS progress
              FROM contacts c
              JOIN LATERAL (
                  SELECT json_build_object(
                      'current_step', COALESCE(MAX(run.step_number) FILTER (WHERE run.status = 'SUCCESS'), 0),
                      'total_steps', (SELECT COUNT(*) FROM pos_consulta_steps step WHERE step.pos_consulta_sequence_id = run.pos_consulta_sequence_id),
                      'status', 'ACTIVE',
                      'next_scheduled', MIN(run.scheduled_for) FILTER (WHERE run.status = 'SCHEDULED')
                  ) AS value
                    FROM pos_consulta_executions run
                    JOIN comparecimentos attendance ON run.comparecimento_id = attendance.id
                    JOIN agendamentos booking ON attendance.agendamento_id = booking.id
                    JOIN leads lead ON booking.lead_id = lead.id
                   WHERE lead.phone = c.phone
                     AND run.company_id = :company_id
                     AND attendance.company_id = c.company_id
                     AND attendance.client_id = c.client_id
                     AND booking.company_id = c.company_id
                     AND booking.client_id = c.client_id
                     AND lead.company_id = c.company_id
                     AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     AND EXISTS (
                         SELECT 1 FROM pos_consulta_executions active
                          WHERE active.comparecimento_id = run.comparecimento_id
                            AND active.pos_consulta_sequence_id = run.pos_consulta_sequence_id
                            AND active.company_id = :company_id
                            AND active.status IN ('SCHEDULED', 'PROCESSING', 'SUCCESS')
                     )
                   GROUP BY run.pos_consulta_sequence_id
                   ORDER BY run.pos_consulta_sequence_id DESC
                   LIMIT 1
              ) progress ON TRUE
             WHERE c.client_id = :client_id
               AND c.company_id = :company_id
               AND c.id = ANY(:contact_ids)
        """,
        "pos_venda": """
            SELECT c.id AS contact_id, progress.value AS progress
              FROM contacts c
              JOIN LATERAL (
                  SELECT json_build_object(
                      'current_step', COALESCE(MAX(run.step_number) FILTER (WHERE run.status = 'SUCCESS'), 0),
                      'total_steps', (SELECT COUNT(*) FROM pos_venda_steps step WHERE step.pos_venda_sequence_id = run.pos_venda_sequence_id),
                      'status', 'ACTIVE',
                      'next_scheduled', MIN(run.scheduled_for) FILTER (WHERE run.status = 'SCHEDULED')
                  ) AS value
                    FROM pos_venda_executions run
                    JOIN vendas sale ON run.venda_id = sale.id
                    JOIN comparecimentos attendance ON sale.comparecimento_id = attendance.id
                    JOIN agendamentos booking ON attendance.agendamento_id = booking.id
                    JOIN leads lead ON booking.lead_id = lead.id
                   WHERE lead.phone = c.phone
                     AND run.company_id = :company_id
                     AND sale.company_id = c.company_id
                     AND sale.client_id = c.client_id
                     AND attendance.company_id = c.company_id
                     AND attendance.client_id = c.client_id
                     AND booking.company_id = c.company_id
                     AND booking.client_id = c.client_id
                     AND lead.company_id = c.company_id
                     AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     AND EXISTS (
                         SELECT 1 FROM pos_venda_executions active
                          WHERE active.venda_id = run.venda_id
                            AND active.pos_venda_sequence_id = run.pos_venda_sequence_id
                            AND active.company_id = :company_id
                            AND active.status IN ('SCHEDULED', 'PROCESSING', 'SUCCESS')
                     )
                   GROUP BY run.pos_venda_sequence_id
                   ORDER BY run.pos_venda_sequence_id DESC
                   LIMIT 1
              ) progress ON TRUE
             WHERE c.client_id = :client_id
               AND c.company_id = :company_id
               AND c.id = ANY(:contact_ids)
        """,
    }
    progress_by_contact: dict[int, dict[str, Any]] = {}
    for flow_name, query in queries.items():
        for row in db.execute(text(query), params).fetchall():
            progress_by_contact.setdefault(int(row.contact_id), {})[flow_name] = row.progress
    return progress_by_contact


@router.post("", status_code=201)
def create_whatsapp_conversation(
    body: ConversationCreateBody,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Materializa explicitamente o segundo canal para um contato existente."""

    client_id, company_id = _validated_scope(user, db)
    contact = _require_visible_contact(
        db,
        user,
        contact_id=body.contact_id,
        client_id=client_id,
        company_id=company_id,
    )
    try:
        account = _active_channel_account(
            db,
            company_id=company_id,
            provider=body.provider,
        )
        conversation = get_or_create_conversation(
            db,
            company_id=company_id,
            client_id=client_id,
            contact_id=int(contact.id),
            channel_account_id=int(account.id),
        )
        if int(conversation.contact_id) != int(contact.id):
            contact = _require_visible_contact(
                db, user, contact_id=int(conversation.contact_id),
                client_id=client_id, company_id=company_id,
            )
        response = {
            "conversation_id": int(conversation.id),
            "inbox_status": getattr(conversation, "inbox_status", "open"),
            "inbox_revision": int(getattr(conversation, "inbox_revision", 0) or 0),
            "archived": bool(getattr(conversation, "archived", False)),
            "contact_id": int(contact.id),
            "channel_account_id": int(account.id),
            "provider": str(account.provider),
            "contact": {
                "id": int(contact.id),
                "phone": str(contact.phone),
                "name": contact.name,
                "photo": contact.photo,
            },
            "channel": {
                "id": int(account.id),
                "provider": str(account.provider),
                "external_account_id": str(account.external_account_id),
                "display_phone_number": account.display_phone_number,
                "display_name": account.display_name,
            },
        }
        db.commit()
        return response
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


@router.get("")
def list_whatsapp_conversations(
    client_id: int = Query(...),
    company_id: int = Query(...),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None),
    unread_only: bool = Query(False),
    show_archived: bool = Query(False),
    archived_only: bool = Query(False),
    inbox_status: Optional[Literal["open", "closed"]] = Query(None),
    funnel_stages: Optional[str] = Query(None),
    active_flows: Optional[str] = Query(None),
    history_only: bool = Query(False),
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    client_id, company_id = _validated_scope(
        user,
        db,
        client_id=client_id,
        company_id=company_id,
    )
    visibility_filter = _build_dynamic_contact_visibility_filter(db, user)
    filters = ""
    params: dict[str, Any] = {
        "client_id": client_id,
        "company_id": company_id,
        "limit": limit,
        "offset": offset,
    }
    if search:
        filters += " AND (LOWER(COALESCE(c.name, '')) LIKE :search OR c.phone LIKE :search)"
        params["search"] = f"%{search.strip().lower()}%"
    if unread_only:
        filters += " AND conversation.unread_count > 0"
    if archived_only:
        filters += " AND conversation.archived = TRUE"
    elif not show_archived:
        filters += " AND conversation.archived = FALSE"
    if history_only:
        filters += " AND conversation.last_message_at IS NOT NULL"
    if inbox_status is not None:
        filters += " AND conversation.inbox_status = :inbox_status"
        params["inbox_status"] = inbox_status

    funnel_sql, funnel_params = _funnel_filter(_split_csv(funnel_stages))
    flow_sql = _active_flow_filter(_split_csv(active_flows))
    params.update(funnel_params)
    filters += funnel_sql + flow_sql

    base_where = f"""
        conversation.client_id = :client_id
        AND conversation.company_id = :company_id
        {visibility_filter}
        {filters}
    """
    total = db.execute(
        text(
            f"""
            SELECT COUNT(*)
              FROM whatsapp_conversations conversation
              JOIN contacts c
                ON c.id = conversation.contact_id
               AND c.client_id = conversation.client_id
               AND c.company_id = conversation.company_id
             WHERE {base_where}
            """
        ),
        params,
    ).scalar() or 0

    rows = db.execute(
        text(
            f"""
            SELECT
                conversation.id AS conversation_id,
                conversation.channel_account_id,
                conversation.last_message_at,
                conversation.unread_count,
                conversation.human_mode,
                conversation.archived,
                conversation.inbox_status,
                conversation.inbox_revision,
                conversation.closed_at,
                account.provider,
                account.external_account_id,
                account.display_phone_number AS channel_display_phone,
                account.display_name AS channel_display_name,
                CASE account.provider
                    WHEN 'meta_cloud' THEN 'API Oficial'
                    WHEN 'waha' THEN 'WhatsApp QR'
                    ELSE 'Histórico'
                END AS provider_label,
                c.id,
                c.phone,
                COALESCE(c.name, c.phone) AS name,
                COALESCE(c.photo, '') AS photo,
                c.source_id,
                c.thumbnail_url,
                c.sender_lid,
                latest.content AS last_message,
                latest.from_me AS last_message_from_me,
                COALESCE(
                    latest.delivery_status,
                    CASE WHEN latest.from_me THEN 'sent' ELSE NULL END
                ) AS last_message_status,
                (
                    SELECT lead.id FROM leads lead
                     WHERE lead.phone = c.phone
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS lead_id,
                (
                    SELECT lead.current_stage_id FROM leads lead
                     WHERE lead.phone = c.phone
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS current_stage_id,
                (
                    SELECT customer.id FROM customers customer
                     WHERE customer.contact_id = c.id
                       AND customer.company_id = c.company_id
                     LIMIT 1
                ) AS customer_id,
                (
                    SELECT booking.id
                      FROM agendamentos booking
                      JOIN leads lead ON booking.lead_id = lead.id
                     WHERE lead.phone = c.phone
                       AND booking.company_id = c.company_id
                       AND booking.client_id = c.client_id
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS agendamento_id,
                (
                    SELECT attendance.id
                      FROM comparecimentos attendance
                      JOIN agendamentos booking ON attendance.agendamento_id = booking.id
                      JOIN leads lead ON booking.lead_id = lead.id
                     WHERE lead.phone = c.phone
                       AND attendance.company_id = c.company_id
                       AND attendance.client_id = c.client_id
                       AND booking.company_id = c.company_id
                       AND booking.client_id = c.client_id
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS comparecimento_id,
                (
                    SELECT noshow.id
                      FROM noshow_events noshow
                      JOIN agendamentos booking ON noshow.agendamento_id = booking.id
                      JOIN leads lead ON booking.lead_id = lead.id
                     WHERE lead.phone = c.phone
                       AND noshow.company_id = c.company_id
                       AND noshow.client_id = c.client_id
                       AND booking.company_id = c.company_id
                       AND booking.client_id = c.client_id
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS no_show_id,
                (
                    SELECT sale.id
                      FROM vendas sale
                      JOIN comparecimentos attendance ON sale.comparecimento_id = attendance.id
                      JOIN agendamentos booking ON attendance.agendamento_id = booking.id
                      JOIN leads lead ON booking.lead_id = lead.id
                     WHERE lead.phone = c.phone
                       AND sale.company_id = c.company_id
                       AND sale.client_id = c.client_id
                       AND attendance.company_id = c.company_id
                       AND attendance.client_id = c.client_id
                       AND booking.company_id = c.company_id
                       AND booking.client_id = c.client_id
                       AND lead.company_id = c.company_id
                       AND CAST(lead.client_id AS TEXT) = CAST(c.client_id AS TEXT)
                     LIMIT 1
                ) AS venda_id
              FROM whatsapp_conversations conversation
              JOIN contacts c
                ON c.id = conversation.contact_id
               AND c.client_id = conversation.client_id
               AND c.company_id = conversation.company_id
              JOIN whatsapp_channel_accounts account
                ON account.id = conversation.channel_account_id
               AND account.company_id = conversation.company_id
              LEFT JOIN LATERAL (
                  SELECT message.content, message.from_me, message.delivery_status,
                         message.timestamp, message.id
                    FROM messages message
                   WHERE message.conversation_id = conversation.id
                     AND message.client_id = conversation.client_id
                     AND message.company_id = conversation.company_id
                   ORDER BY message.timestamp DESC, message.id DESC
                   LIMIT 1
              ) latest ON TRUE
             WHERE {base_where}
             ORDER BY COALESCE(conversation.last_message_at, latest.timestamp) DESC NULLS LAST,
                      conversation.id DESC
             LIMIT :limit OFFSET :offset
            """
        ),
        params,
    ).fetchall()

    flow_progress_by_contact = _flow_progress_by_contact(
        db,
        client_id=client_id,
        company_id=company_id,
        contact_ids=sorted({int(row._mapping["id"]) for row in rows}),
    )
    conversations = []
    for row in rows:
        values = row._mapping
        funnel_stage, funnel_status = _funnel_payload(row)
        last_message_at = values["last_message_at"]
        conversations.append(
            {
                "id": values["id"],
                "contact_id": values["id"],
                "conversation_id": values["conversation_id"],
                "channel_account_id": values["channel_account_id"],
                "provider": values["provider"],
                "provider_label": values["provider_label"],
                "channel_display_phone": values["channel_display_phone"],
                "channel_display_name": values["channel_display_name"],
                "phone": values["phone"],
                "name": values["name"],
                "photo": values["photo"],
                "last_message_at": last_message_at.isoformat() if last_message_at else None,
                "last_message": values["last_message"] or "",
                "last_message_from_me": bool(values["last_message_from_me"]),
                "last_message_status": values["last_message_status"],
                "unread_count": int(values["unread_count"] or 0),
                "human_mode": bool(values["human_mode"]),
                "archived": bool(values["archived"]),
                "inbox_status": values["inbox_status"],
                "inbox_revision": int(values["inbox_revision"]),
                "closed_at": values["closed_at"].isoformat() if values["closed_at"] else None,
                "source_id": values["source_id"],
                "thumbnail_url": values["thumbnail_url"],
                "sender_lid": values["sender_lid"],
                "lead_id": values["lead_id"],
                "customer_id": values["customer_id"],
                "funnel_stage": funnel_stage,
                "funnel_status": funnel_status,
                "flow_progress": flow_progress_by_contact.get(int(values["id"])),
            }
        )
    return {
        "conversations": conversations,
        "contacts": conversations,
        "total": int(total),
        "has_more": offset + len(conversations) < int(total),
        "current_page": offset // limit + 1,
        "page_size": limit,
    }


@router.get("/{conversation_id}/messages")
def get_conversation_messages(
    conversation_id: int,
    limit: int = Query(30, ge=1, le=100),
    before_id: Optional[int] = Query(None, ge=1),
    before_timestamp: Optional[int] = Query(None, ge=0),
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    context = _require_visible_conversation(db, user, conversation_id)
    query = db.query(Message).filter(
        Message.client_id == context.client_id,
        Message.company_id == context.company_id,
        Message.conversation_id == context.conversation_id,
    )
    if before_id is not None:
        belongs = db.query(Message.id).filter(
            Message.id == int(before_id),
            Message.conversation_id == context.conversation_id,
        ).first()
        if belongs is not None:
            query = query.filter(Message.id < int(before_id))
    elif before_timestamp is not None:
        before_date = datetime.fromtimestamp(before_timestamp / 1000.0, tz=timezone.utc)
        query = query.filter(Message.timestamp < before_date)

    total_count = query.count()
    messages = query.order_by(Message.timestamp.desc(), Message.id.desc()).limit(limit).all()
    messages.reverse()
    contact_photo = db.query(Contact.photo).filter(Contact.id == context.contact_id).scalar() or ""
    result = [
        {
            "id": message.id,
            "type": message.message_type,
            "content": message.content,
            "sender": {
                "phone": message.sender_phone,
                "name": message.sender_name or "Unknown",
                "photo": message.photo or (contact_photo if not message.from_me else ""),
            },
            "timestamp": message.timestamp.isoformat(),
            "timestampNumber": int(message.timestamp.timestamp() * 1000),
            "fromMe": message.from_me,
            **message_metadata_for_response(message),
        }
        for message in messages
    ]
    has_more = total_count > limit
    oldest = messages[0] if messages else None
    return {
        "messages": result,
        "pagination": {
            "totalCount": total_count,
            "hasMore": has_more,
            "nextId": oldest.id if oldest and has_more else None,
            "nextTimestamp": (
                int(oldest.timestamp.timestamp() * 1000)
                if oldest and has_more
                else None
            ),
        },
    }


def _recalculate_contact_unread(
    db: Session,
    *,
    contact_id: int,
    client_id: int,
    company_id: int,
) -> None:
    total = db.query(func.coalesce(func.sum(WhatsAppConversation.unread_count), 0)).filter(
        WhatsAppConversation.contact_id == int(contact_id),
        WhatsAppConversation.client_id == int(client_id),
        WhatsAppConversation.company_id == int(company_id),
    ).scalar()
    # O campo legado permanece como agregado para consumidores que ainda leem
    # contatos por telefone durante a migração.
    db.execute(
        text(
            """
            UPDATE contacts
               SET unread_count = :total
             WHERE id = :contact_id
               AND client_id = :client_id
               AND company_id = :company_id
            """
        ),
        {
            "total": int(total or 0),
            "contact_id": int(contact_id),
            "client_id": int(client_id),
            "company_id": int(company_id),
        },
    )


@router.put("/{conversation_id}/read")
def mark_conversation_read(
    conversation_id: int,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Ordem global de locks para o agregado legado: contato -> conversa. Assim,
    # duas marcações simultâneas do mesmo contato não conseguem inverter locks.
    context = _require_visible_conversation(db, user, conversation_id)
    contact = db.query(Contact).filter(
        Contact.id == context.contact_id,
        Contact.client_id == context.client_id,
        Contact.company_id == context.company_id,
    ).with_for_update(of=Contact).one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Conversa WhatsApp não encontrada")
    try:
        context = require_conversation(
            db,
            conversation_id=context.conversation_id,
            company_id=context.company_id,
            client_id=context.client_id,
            for_update=True,
        )
    except WhatsAppConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversa WhatsApp não encontrada") from None
    conversation = db.get(WhatsAppConversation, context.conversation_id)
    conversation.unread_count = 0
    db.flush()
    _recalculate_contact_unread(
        db,
        contact_id=context.contact_id,
        client_id=context.client_id,
        company_id=context.company_id,
    )
    db.commit()
    return {"success": True, "conversation_id": context.conversation_id, "unread_count": 0}


@router.get("/{conversation_id}/inbox")
def get_conversation_inbox(
    conversation_id: int,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from backend.services.whatsapp_inbox_service import inbox_snapshot
    context = _require_visible_conversation(db, user, conversation_id)
    return inbox_snapshot(db, context.conversation_id)


@router.put("/{conversation_id}/inbox")
def set_conversation_inbox(
    conversation_id: int,
    body: ConversationInboxBody,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from backend.services.whatsapp_inbox_service import change_inbox_status, InboxConflict
    from backend.integrations.broadcast_redis import publish_to_redis
    context = _require_visible_conversation(db, user, conversation_id)
    try:
        result = change_inbox_status(db, conversation_id=context.conversation_id,
                                    status=body.inbox_status, expected_revision=body.expected_revision)
    except InboxConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    db.commit()
    publish_to_redis(context.company_id, {
        "type": "conversation_inbox_changed", **result,
        "conversationId": context.conversation_id, "phone": context.contact_phone,
        "company_id": context.company_id, "clientId": context.client_id,
    })
    return result


@router.put("/{conversation_id}/archive")
def archive_conversation(
    conversation_id: int,
    body: Optional[ConversationArchiveBody] = None,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    context = _require_visible_conversation(db, user, conversation_id, for_update=True)
    conversation = db.get(WhatsAppConversation, context.conversation_id)
    conversation.archived = True
    conversation.archived_at = datetime.now(timezone.utc)
    conversation.archived_by = int(user.id) if isinstance(user, User) else None
    conversation.archive_reason = (
        ((body.reason if body else None) or "").strip()[:1000] or None
    )
    db.commit()
    return {"success": True, "conversation_id": context.conversation_id, "archived": True}


@router.put("/{conversation_id}/unarchive")
def unarchive_conversation(
    conversation_id: int,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    context = _require_visible_conversation(db, user, conversation_id, for_update=True)
    conversation = db.get(WhatsAppConversation, context.conversation_id)
    conversation.archived = False
    conversation.archived_at = None
    conversation.archived_by = None
    conversation.archive_reason = None
    db.commit()
    return {"success": True, "conversation_id": context.conversation_id, "archived": False}


@router.put("/{conversation_id}/human-mode")
def set_conversation_human_mode(
    conversation_id: int,
    body: ConversationHumanModeBody,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    context = _require_visible_conversation(db, user, conversation_id, for_update=True)
    conversation = db.get(WhatsAppConversation, context.conversation_id)
    conversation.human_mode = bool(body.human_mode)
    db.commit()
    return {
        "success": True,
        "conversation_id": context.conversation_id,
        "human_mode": bool(conversation.human_mode),
    }


@router.get("/{conversation_id}/capabilities")
def get_conversation_capabilities(
    conversation_id: int,
    user: Union[Client, User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    context = _require_visible_conversation(db, user, conversation_id)
    if context.provider == "legacy":
        return {
            "conversation_id": context.conversation_id,
            "provider": context.provider,
            "phone": context.contact_phone,
            "is_open": False,
            "channel_available": False,
            "can_send": False,
            "read_only": True,
            "reason": "legacy_history_only",
            "requires_template": False,
            "remaining_seconds": None,
            "last_customer_message_at": None,
            "expires_at": None,
        }

    if context.provider == "waha":
        active_company = db.query(Company).filter(
            Company.id == context.company_id,
            Company.waha_enabled.is_(True),
            Company.waha_session_name == context.external_account_id,
        ).one_or_none()
        if active_company is None:
            return {
                "conversation_id": context.conversation_id,
                "provider": context.provider,
                "phone": context.contact_phone,
                "is_open": False,
                "channel_available": False,
                "can_send": False,
                "read_only": True,
                "reason": "waha_connection_inactive",
                "requires_template": False,
                "remaining_seconds": None,
                "last_customer_message_at": None,
                "expires_at": None,
            }
        return {
            "conversation_id": context.conversation_id,
            "provider": context.provider,
            "phone": context.contact_phone,
            "is_open": True,
            "channel_available": True,
            "can_send": True,
            "read_only": False,
            "reason": None,
            "requires_template": False,
            "remaining_seconds": None,
            "last_customer_message_at": None,
            "expires_at": None,
        }

    if context.provider != "meta_cloud":
        raise HTTPException(status_code=409, detail="Provider da conversa não suportado")

    from backend.services import meta_whatsapp_connection_service as connection_service
    from backend.services.meta_whatsapp_chat_service import get_customer_service_window

    integration = db.query(WhatsAppCloudIntegration).filter(
        WhatsAppCloudIntegration.company_id == context.company_id,
        WhatsAppCloudIntegration.phone_number_id == context.external_account_id,
        WhatsAppCloudIntegration.status == "active",
        WhatsAppCloudIntegration.webhook_subscription_status == "subscribed",
    ).one_or_none()
    if integration is None:
        return {
            "conversation_id": context.conversation_id,
            "provider": context.provider,
            "phone": context.contact_phone,
            "is_open": False,
            "channel_available": False,
            "can_send": False,
            "read_only": True,
            "reason": "meta_cloud_connection_inactive",
            "requires_template": False,
            "remaining_seconds": None,
            "last_customer_message_at": None,
            "expires_at": None,
        }
    try:
        window = get_customer_service_window(
            db,
            client_id=context.client_id,
            company_id=context.company_id,
            phone=context.contact_phone,
            integration=integration,
        )
    except connection_service.MetaWhatsAppValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {
        "conversation_id": context.conversation_id,
        **window,
        "channel_available": True,
        "can_send": True,
        "read_only": False,
        "reason": None if window.get("is_open") else "freeform_window_closed",
    }
