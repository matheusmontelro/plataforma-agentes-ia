"""Cross-pipeline ordering guards for durable conversation memory."""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from typing import Any

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from backend.models import AgentDynamicFollowupExecution, Lead
from backend.services.agent_workforce_conversation_memory import (
    _normalize_channel,
    _normalize_phone,
)


_DYNAMIC_FOLLOWUP_TERMINAL_STATUSES = frozenset(
    {"SUCCESS", "FAILED", "CANCELED", "SKIPPED"}
)
_LOCAL_DELIVERY_LOCKS = tuple(threading.RLock() for _ in range(256))


def _conversation_delivery_identity(
    *,
    company_id: int,
    channel: str,
    contact_phone: str,
) -> str:
    return ":".join(
        (
            "agentive-conversation-delivery-v1",
            str(int(company_id)),
            _normalize_channel(channel),
            _normalize_phone(contact_phone),
        )
    )


@contextmanager
def conversation_delivery_transaction_lock(
    db: Session,
    *,
    company_id: int,
    channel: str,
    contact_phone: str,
):
    """Serialize inbound persistence and provider-boundary linearization.

    PostgreSQL uses a transaction-scoped advisory lock, released only by the
    caller's commit or rollback. SQLite and test doubles use a bounded local
    lock slot so concurrent tests preserve the same ordering contract.
    """

    identity = _conversation_delivery_identity(
        company_id=company_id,
        channel=channel,
        contact_phone=contact_phone,
    )
    bind = db.get_bind()
    dialect_name = str(
        getattr(getattr(bind, "dialect", None), "name", "") or ""
    ).lower()
    if dialect_name == "postgresql":
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended(:conversation_identity, 0))"
            ),
            {"conversation_identity": identity},
        )
        yield
        return

    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    lock_slot = _LOCAL_DELIVERY_LOCKS[
        int.from_bytes(digest[:2], "big") % len(_LOCAL_DELIVERY_LOCKS)
    ]
    with lock_slot:
        yield


def dynamic_followup_blocks_inbound_memory(
    db: Session,
    *,
    company_id: int,
    workforce_id: int,
    channel: str,
    contact_phone: str,
) -> bool:
    """Return whether an earlier provider boundary still precedes Session sync.

    The caller must hold the AgentWorkforce conversation lock. A PROCESSING row
    with an opened provider boundary is blocked until recovery classifies it.
    A provider-terminal row is blocked while its known assistant delivery is
    still waiting for memory sync, including while a sync lease is active.
    ``memory_synced_at`` is also the explicit degraded/abandoned checkpoint, so
    those rows no longer block.
    """

    normalized_phone = _normalize_phone(contact_phone)
    normalized_channel = _normalize_channel(channel)
    rows = (
        db.query(
            AgentDynamicFollowupExecution.status,
            AgentDynamicFollowupExecution.delivery_started_at,
            AgentDynamicFollowupExecution.memory_synced_at,
            AgentDynamicFollowupExecution.memory_sync_attempt_count,
            Lead.phone,
        )
        .join(Lead, Lead.id == AgentDynamicFollowupExecution.lead_id)
        .filter(
            AgentDynamicFollowupExecution.company_id == int(company_id),
            AgentDynamicFollowupExecution.workforce_id == int(workforce_id),
            func.lower(func.trim(AgentDynamicFollowupExecution.channel))
            == normalized_channel,
            or_(
                (
                    AgentDynamicFollowupExecution.status == "PROCESSING"
                )
                & AgentDynamicFollowupExecution.delivery_started_at.is_not(None),
                (
                    AgentDynamicFollowupExecution.status.in_(
                        _DYNAMIC_FOLLOWUP_TERMINAL_STATUSES
                    )
                )
                & AgentDynamicFollowupExecution.memory_synced_at.is_(None)
                & (AgentDynamicFollowupExecution.memory_sync_attempt_count > 0),
            ),
        )
        .all()
    )
    for row in rows:
        status = str(_row_value(row, "status", 0) or "")
        delivery_started_at = _row_value(row, "delivery_started_at", 1)
        memory_synced_at = _row_value(row, "memory_synced_at", 2)
        attempt_count = int(_row_value(row, "memory_sync_attempt_count", 3) or 0)
        phone = _row_value(row, "phone", 4)
        try:
            same_phone = _normalize_phone(str(phone or "")) == normalized_phone
        except ValueError:
            same_phone = False
        if not same_phone:
            continue
        if status == "PROCESSING" and delivery_started_at is not None:
            return True
        if (
            status in _DYNAMIC_FOLLOWUP_TERMINAL_STATUSES
            and memory_synced_at is None
            and attempt_count > 0
        ):
            return True
    return False


def _row_value(row: Any, name: str, index: int) -> Any:
    value = getattr(row, name, None)
    if value is not None:
        return value
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return None
