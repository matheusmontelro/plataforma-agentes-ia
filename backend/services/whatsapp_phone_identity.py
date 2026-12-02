"""Conservative Brazilian mobile aliases; never infer aliases for LIDs or landlines."""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session


def mobile_phone_candidates(phone: str) -> tuple[str, ...]:
    value = str(phone)
    if re.fullmatch(r"55[1-9][0-9]9[6-9][0-9]{7}", value):
        return (value, value[:4] + value[5:])
    if re.fullmatch(r"55[1-9][0-9][6-9][0-9]{7}", value):
        return (value, value[:4] + "9" + value[4:])
    return (value,)


def lock_mobile_identity(db: Session, client_id: int, company_id: int, phone: str) -> None:
    """Serialize alias resolution inside the caller transaction, including first ingress."""
    if db.get_bind().dialect.name == "postgresql":
        identity = min(mobile_phone_candidates(phone), key=len)
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:scope), hashtext(:phone))"),
            {"scope": f"wa-contact:{client_id}:{company_id}", "phone": identity},
        )


def _normalize_sender_lid(sender_lid: Optional[str]) -> Optional[str]:
    raw = str(sender_lid or "").strip()
    if not raw:
        return None
    if "@" in raw:
        local, _, host = raw.partition("@")
        if host.lower() != "lid":
            return None
        digits = "".join(ch for ch in local if ch.isdigit())
        return f"{digits}@lid" if digits else None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return f"{digits}@lid" if digits else None


def _phone_from_lid_history(
    db: Session,
    *,
    client_id: int,
    company_id: int,
    sender_lid: str,
) -> Optional[str]:
    """Reuse the phone already used for this WhatsApp LID in the same company."""
    lid_token = sender_lid.split("@", 1)[0]
    if not lid_token:
        return None

    contact_row = db.execute(
        text(
            """
            SELECT phone
            FROM contacts
            WHERE client_id = :client_id
              AND company_id = :company_id
              AND (
                    sender_lid = :sender_lid
                 OR sender_lid = :lid_token
                 OR sender_lid LIKE :lid_prefix
              )
            ORDER BY
              archived ASC,
              CASE WHEN last_message_at IS NULL THEN 1 ELSE 0 END,
              last_message_at DESC,
              length(phone) DESC,
              id ASC
            LIMIT 1
            """
        ),
        {
            "client_id": int(client_id),
            "company_id": int(company_id),
            "sender_lid": sender_lid,
            "lid_token": lid_token,
            "lid_prefix": f"%{lid_token}%",
        },
    ).first()
    if contact_row and contact_row.phone:
        return str(contact_row.phone)

    message_row = db.execute(
        text(
            """
            SELECT contact_phone
            FROM messages
            WHERE client_id = :client_id
              AND company_id = :company_id
              AND zapi_message_id LIKE :lid_pattern
              AND contact_phone IS NOT NULL
              AND TRIM(contact_phone) <> ''
            ORDER BY from_me DESC, timestamp DESC, id DESC
            LIMIT 1
            """
        ),
        {
            "client_id": int(client_id),
            "company_id": int(company_id),
            "lid_pattern": f"%{lid_token}%",
        },
    ).first()
    if message_row and message_row.contact_phone:
        return str(message_row.contact_phone)
    return None


def existing_mobile_contact_phone(
    db: Session,
    client_id: int,
    company_id: int,
    phone: str,
) -> str:
    candidates = mobile_phone_candidates(phone)
    if len(candidates) == 1:
        return phone
    lock_mobile_identity(db, client_id, company_id, phone)
    row = db.execute(
        text(
            """
            SELECT phone
            FROM contacts
            WHERE client_id = :client_id
              AND company_id = :company_id
              AND phone IN (:phone, :alias)
            ORDER BY
              archived ASC,
              CASE WHEN last_message_at IS NULL THEN 1 ELSE 0 END,
              last_message_at DESC,
              length(phone) DESC,
              id ASC
            LIMIT 1
            """
        ),
        {
            "client_id": client_id,
            "company_id": company_id,
            "phone": phone,
            "alias": candidates[1],
        },
    ).first()
    return str(row.phone) if row else phone


def resolve_inbound_phone_identity(
    db: Session,
    client_id: int,
    company_id: int,
    phone: str,
    *,
    sender_lid: Optional[str] = None,
) -> str:
    """
    Keep inbound messages on the phone identity already used in the conversation.

    WhatsApp/WAHA may resolve the same chat LID to the Brazilian mobile with or
    without the ninth digit. When a contact or prior message already exists for
    that LID/alias, reuse that canonical phone so tags, leads and the agent flow
    continue on the same conversation.
    """
    clean_phone = "".join(ch for ch in str(phone or "") if ch.isdigit()) or str(phone or "")
    normalized_lid = _normalize_sender_lid(sender_lid)
    if normalized_lid:
        lid_phone = _phone_from_lid_history(
            db,
            client_id=client_id,
            company_id=company_id,
            sender_lid=normalized_lid,
        )
        if lid_phone:
            return lid_phone

    return existing_mobile_contact_phone(db, client_id, company_id, clean_phone)
