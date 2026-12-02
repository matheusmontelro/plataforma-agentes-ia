"""Lifecycle do atendimento. Finalizar desarquiva; canal, CRM e janela Meta não mudam."""
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session


class InboxConflict(ValueError):
    pass


def inbox_snapshot(db: Session, conversation_id: int) -> dict:
    row = db.execute(text("""
        SELECT id AS conversation_id, inbox_status, inbox_revision, archived, closed_at
        FROM whatsapp_conversations WHERE id = :id
    """), {"id": conversation_id}).mappings().one()
    return {**row, "closed_at": str(row["closed_at"]) if row["closed_at"] else None}


def change_inbox_status(db: Session, *, conversation_id: int, status: str,
                        expected_revision: int) -> dict:
    """Caller must authorize tenant/contact visibility. CAS fences concurrent replies."""
    if status not in {"open", "closed"}:
        raise ValueError("Estado de atendimento inválido")
    # Providers timestamp messages in whole seconds. Keep that precision here too.
    closed_at = datetime.now(timezone.utc).replace(microsecond=0) if status == "closed" else None
    result = db.execute(text("""
        UPDATE whatsapp_conversations
        SET inbox_status = :status, closed_at = :closed_at,
            archived = CASE WHEN :status = 'closed' THEN false ELSE archived END,
            archived_at = CASE WHEN :status = 'closed' THEN NULL ELSE archived_at END,
            archived_by = CASE WHEN :status = 'closed' THEN NULL ELSE archived_by END,
            archive_reason = CASE WHEN :status = 'closed' THEN NULL ELSE archive_reason END,
            inbox_revision = inbox_revision + 1, updated_at = CURRENT_TIMESTAMP
        WHERE id = :id AND inbox_revision = :revision
    """), {"id": conversation_id, "status": status, "closed_at": closed_at,
            "revision": expected_revision})
    if result.rowcount != 1:
        raise InboxConflict("A conversa recebeu uma atualização. Confira as mensagens e tente novamente.")
    return inbox_snapshot(db, conversation_id)


def touch_inbox_for_new_message(db: Session, *, conversation_id: int | None,
                               unread_increment: int, message_timestamp: datetime | None) -> None:
    """Only after a UNIQUE message insert, in the same transaction (never ACK/replay)."""
    if conversation_id is None:
        return
    if unread_increment not in (0, 1):
        raise ValueError("unread_increment da conversa deve ser 0 ou 1")
    # An undated event cannot prove it happened after an explicit finalization.
    # Automatic new conversations have no closed_at and open on their first reply.
    db.execute(text("""
        UPDATE whatsapp_conversations
        SET last_message_at = CASE
                WHEN last_message_at IS NULL
                  OR last_message_at < COALESCE(:message_timestamp, CURRENT_TIMESTAMP)
                THEN COALESCE(:message_timestamp, CURRENT_TIMESTAMP)
                ELSE last_message_at END,
            unread_count = unread_count + :unread_increment,
            inbox_revision = inbox_revision + :unread_increment,
            inbox_status = CASE WHEN :unread_increment = 1
                AND (closed_at IS NULL OR :message_timestamp >= closed_at)
                THEN 'open' ELSE inbox_status END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = :conversation_id
    """), {"conversation_id": int(conversation_id), "message_timestamp": message_timestamp,
            "unread_increment": unread_increment})
