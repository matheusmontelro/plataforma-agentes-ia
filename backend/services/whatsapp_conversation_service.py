"""Provider-scoped identity for WhatsApp conversations.

This module deliberately stores no provider credentials. It maps an inbound or
outbound provider account to the CRM contact while keeping all writes inside the
transaction owned by the caller.
"""

from dataclasses import dataclass
import re
from typing import Optional

from sqlalchemy import and_, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.services.whatsapp_phone_identity import lock_mobile_identity, mobile_phone_candidates

from backend.models import (
    Contact,
    Message,
    WhatsAppChannelAccount,
    WhatsAppConversation,
)


SUPPORTED_WHATSAPP_PROVIDERS = frozenset({"waha", "meta_cloud", "legacy"})
# Automacoes genericas anteriores ao modelo de conversa sempre herdavam a
# prioridade Meta-first de ``WhatsAppConfig.from_company``. O nome deixa essa
# compatibilidade deliberada e auditavel; fluxos originados por uma conversa
# nunca usam este default.
AUTOMATION_COMPATIBILITY_DEFAULT_PROVIDER = "meta_cloud"
_PROVIDER_ALIASES = {
    "api_official": "meta_cloud",
    "cloud": "meta_cloud",
    "meta": "meta_cloud",
    "meta_cloud": "meta_cloud",
    "official": "meta_cloud",
    "whatsapp_cloud": "meta_cloud",
    "legacy": "legacy",
    "qr": "waha",
    "waha": "waha",
    "whatsapp_qr": "waha",
}


class WhatsAppConversationError(ValueError):
    """Base error for invalid or unavailable conversation identities."""


class WhatsAppConversationValidationError(WhatsAppConversationError):
    """The requested contact/account combination violates tenant identity."""


class WhatsAppConversationNotFoundError(WhatsAppConversationError):
    """The requested conversation does not exist inside the tenant."""


@dataclass(frozen=True)
class AutomationConversationResolution:
    """Conversation identity captured for one background automation."""

    context: "WhatsAppConversationContext"
    source: str


@dataclass(frozen=True)
class WhatsAppConversationContext:
    conversation_id: int
    company_id: int
    client_id: int
    contact_id: int
    contact_phone: str
    channel_account_id: int
    provider: str
    external_account_id: str


def normalize_provider(value: str) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    provider = _PROVIDER_ALIASES.get(normalized)
    if provider not in SUPPORTED_WHATSAPP_PROVIDERS:
        raise WhatsAppConversationValidationError(
            f"Provider WhatsApp não suportado: {value!r}"
        )
    return provider


def _required_external_account_id(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise WhatsAppConversationValidationError(
            "external_account_id do WhatsApp é obrigatório"
        )
    if len(normalized) > 255:
        raise WhatsAppConversationValidationError(
            "external_account_id do WhatsApp excede 255 caracteres"
        )
    return normalized


def _optional_text(value: Optional[str], *, maximum: int) -> Optional[str]:
    normalized = str(value or "").strip()
    if not normalized:
        return None
    return normalized[:maximum]


def _update_account_display(
    account: WhatsAppChannelAccount,
    *,
    display_phone_number: Optional[str],
    display_name: Optional[str],
) -> bool:
    changed = False
    if display_phone_number and account.display_phone_number != display_phone_number:
        account.display_phone_number = display_phone_number
        changed = True
    if display_name and account.display_name != display_name:
        account.display_name = display_name
        changed = True
    return changed


def upsert_channel_account(
    db: Session,
    *,
    company_id: int,
    provider: str,
    external_account_id: str,
    display_phone_number: Optional[str] = None,
    display_name: Optional[str] = None,
) -> WhatsAppChannelAccount:
    """Return the stable account identity without committing the transaction."""

    normalized_company_id = int(company_id)
    if normalized_company_id <= 0:
        raise WhatsAppConversationValidationError("company_id inválido")

    normalized_provider = normalize_provider(provider)
    normalized_external_id = _required_external_account_id(external_account_id)
    normalized_phone = _optional_text(display_phone_number, maximum=64)
    normalized_name = _optional_text(display_name, maximum=255)

    identity_filters = (
        WhatsAppChannelAccount.company_id == normalized_company_id,
        WhatsAppChannelAccount.provider == normalized_provider,
        WhatsAppChannelAccount.external_account_id == normalized_external_id,
    )
    account = db.query(WhatsAppChannelAccount).filter(*identity_filters).one_or_none()
    if account is not None:
        if _update_account_display(
            account,
            display_phone_number=normalized_phone,
            display_name=normalized_name,
        ):
            db.flush()
        return account

    account = WhatsAppChannelAccount(
        company_id=normalized_company_id,
        provider=normalized_provider,
        external_account_id=normalized_external_id,
        display_phone_number=normalized_phone,
        display_name=normalized_name,
    )
    try:
        with db.begin_nested():
            db.add(account)
            db.flush()
    except IntegrityError:
        # Another ingress worker may have materialized the same account between
        # the lookup and insert. The savepoint keeps the caller transaction usable.
        account = (
            db.query(WhatsAppChannelAccount)
            .filter(*identity_filters)
            .one_or_none()
        )
        if account is None:
            raise
        if _update_account_display(
            account,
            display_phone_number=normalized_phone,
            display_name=normalized_name,
        ):
            db.flush()
    return account


def _require_contact_and_account(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    contact_id: int,
    channel_account_id: int,
) -> tuple[Contact, WhatsAppChannelAccount]:
    contact = (
        db.query(Contact)
        .filter(
            Contact.id == int(contact_id),
            Contact.company_id == int(company_id),
            Contact.client_id == int(client_id),
        )
        .one_or_none()
    )
    if contact is None:
        raise WhatsAppConversationValidationError(
            "Contato não pertence ao cliente e à empresa informados"
        )

    account = (
        db.query(WhatsAppChannelAccount)
        .filter(
            WhatsAppChannelAccount.id == int(channel_account_id),
            WhatsAppChannelAccount.company_id == int(company_id),
        )
        .one_or_none()
    )
    if account is None:
        raise WhatsAppConversationValidationError(
            "Conta de canal não pertence à empresa informada"
        )
    return contact, account


def get_or_create_conversation(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    contact_id: int,
    channel_account_id: int,
    initial_inbox_status: str = "open",
) -> WhatsAppConversation:
    """Resolve one contact/account pair, safely handling concurrent ingress."""

    if initial_inbox_status not in {"open", "closed"}:
        raise WhatsAppConversationValidationError("Estado de atendimento inválido")
    normalized_company_id = int(company_id)
    normalized_client_id = int(client_id)
    normalized_contact_id = int(contact_id)
    normalized_account_id = int(channel_account_id)
    if min(
        normalized_company_id,
        normalized_client_id,
        normalized_contact_id,
        normalized_account_id,
    ) <= 0:
        raise WhatsAppConversationValidationError(
            "Identidade da conversa contém IDs inválidos"
        )

    contact, _account = _require_contact_and_account(
        db,
        company_id=normalized_company_id,
        client_id=normalized_client_id,
        contact_id=normalized_contact_id,
        channel_account_id=normalized_account_id,
    )
    # A CRM may already contain both spellings. Reuse the same channel's
    # conversation without crossing provider accounts or tenant boundaries.
    phone_candidates = mobile_phone_candidates(str(contact.phone))
    if len(phone_candidates) > 1:
        lock_mobile_identity(db, normalized_client_id, normalized_company_id, str(contact.phone))
        equivalent = (
            db.query(WhatsAppConversation)
            .join(Contact, Contact.id == WhatsAppConversation.contact_id)
            .filter(
                WhatsAppConversation.company_id == normalized_company_id,
                WhatsAppConversation.client_id == normalized_client_id,
                WhatsAppConversation.channel_account_id == normalized_account_id,
                Contact.company_id == normalized_company_id,
                Contact.client_id == normalized_client_id,
                Contact.phone.in_(phone_candidates),
            )
            .order_by(WhatsAppConversation.archived.asc(),
                      WhatsAppConversation.last_message_at.desc().nullslast(),
                      WhatsAppConversation.id.asc())
            .first()
        )
        if equivalent is not None:
            return equivalent
    identity_filters = (
        WhatsAppConversation.company_id == normalized_company_id,
        WhatsAppConversation.client_id == normalized_client_id,
        WhatsAppConversation.contact_id == normalized_contact_id,
        WhatsAppConversation.channel_account_id == normalized_account_id,
    )
    conversation = (
        db.query(WhatsAppConversation).filter(*identity_filters).one_or_none()
    )
    if conversation is not None:
        return conversation

    conversation = WhatsAppConversation(
        company_id=normalized_company_id,
        client_id=normalized_client_id,
        contact_id=normalized_contact_id,
        channel_account_id=normalized_account_id,
        human_mode=bool(contact.human_mode),
        inbox_status=initial_inbox_status,
    )
    try:
        with db.begin_nested():
            db.add(conversation)
            db.flush()
    except IntegrityError:
        conversation = (
            db.query(WhatsAppConversation)
            .filter(*identity_filters)
            .one_or_none()
        )
        if conversation is None:
            raise
    return conversation


def _context_from_rows(
    conversation: WhatsAppConversation,
    contact: Contact,
    account: WhatsAppChannelAccount,
) -> WhatsAppConversationContext:
    return WhatsAppConversationContext(
        conversation_id=int(conversation.id),
        company_id=int(conversation.company_id),
        client_id=int(conversation.client_id),
        contact_id=int(conversation.contact_id),
        contact_phone=str(contact.phone),
        channel_account_id=int(conversation.channel_account_id),
        provider=str(account.provider),
        external_account_id=str(account.external_account_id),
    )


def require_conversation(
    db: Session,
    *,
    conversation_id: int,
    company_id: int,
    client_id: int,
    for_update: bool = False,
) -> WhatsAppConversationContext:
    """Resolve a conversation only when all tenant boundaries match."""

    query = (
        db.query(WhatsAppConversation, Contact, WhatsAppChannelAccount)
        .join(
            Contact,
            and_(
                Contact.id == WhatsAppConversation.contact_id,
                Contact.client_id == WhatsAppConversation.client_id,
                Contact.company_id == WhatsAppConversation.company_id,
            ),
        )
        .join(
            WhatsAppChannelAccount,
            and_(
                WhatsAppChannelAccount.id
                == WhatsAppConversation.channel_account_id,
                WhatsAppChannelAccount.company_id
                == WhatsAppConversation.company_id,
            ),
        )
        .filter(
            WhatsAppConversation.id == int(conversation_id),
            WhatsAppConversation.company_id == int(company_id),
            WhatsAppConversation.client_id == int(client_id),
            Contact.company_id == int(company_id),
            Contact.client_id == int(client_id),
            WhatsAppChannelAccount.company_id == int(company_id),
        )
    )
    if for_update:
        # PostgreSQL não permite que um FOR UPDATE indiscriminado atravesse
        # joins que podem evoluir para nullable. A mutação pertence somente à
        # conversa; contato e conta de canal são apenas validação de identidade.
        query = query.with_for_update(of=WhatsAppConversation)
    row = query.one_or_none()
    if row is None:
        raise WhatsAppConversationNotFoundError(
            "Conversa WhatsApp não encontrada para este cliente e empresa"
        )
    conversation, contact, account = row
    return _context_from_rows(conversation, contact, account)


def resolve_inbound_conversation(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    contact_id: int,
    provider: str,
    external_account_id: str,
    display_phone_number: Optional[str] = None,
    display_name: Optional[str] = None,
) -> WhatsAppConversationContext:
    """Materialize and return the exact provider conversation for an inbound."""

    account = upsert_channel_account(
        db,
        company_id=company_id,
        provider=provider,
        external_account_id=external_account_id,
        display_phone_number=display_phone_number,
        display_name=display_name,
    )
    conversation = get_or_create_conversation(
        db,
        company_id=company_id,
        client_id=client_id,
        contact_id=contact_id,
        channel_account_id=int(account.id),
    )
    contact = (
        db.query(Contact)
        .filter(
            Contact.id == int(conversation.contact_id),
            Contact.company_id == int(company_id),
            Contact.client_id == int(client_id),
        )
        .one()
    )
    return _context_from_rows(conversation, contact, account)


def conversation_topic(conversation_id: int) -> str:
    normalized_id = int(conversation_id)
    if normalized_id <= 0:
        raise WhatsAppConversationValidationError("conversation_id inválido")
    return f"conversation:{normalized_id}"


def _automation_phone_candidates(value: Optional[str]) -> list[str]:
    raw = str(value or "").strip()
    digits = re.sub(r"\D+", "", raw)
    candidates: list[str] = []
    for candidate in (raw, digits):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    if digits.startswith("55") and len(digits) in {12, 13}:
        local = digits[2:]
        if local not in candidates:
            candidates.append(local)
    elif len(digits) in {10, 11}:
        brazil = f"55{digits}"
        if brazil not in candidates:
            candidates.append(brazil)
    return candidates


def _automation_phone_identity(value: Optional[str]) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    if len(digits) in {10, 11}:
        return f"55{digits}"
    return digits


def _automation_contact(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    contact_id: Optional[int],
    phone: Optional[str],
    contact_name: Optional[str],
    create_if_missing: bool,
) -> Contact:
    base_query = db.query(Contact).filter(
        Contact.company_id == int(company_id),
        Contact.client_id == int(client_id),
    )
    if contact_id is not None:
        contact = base_query.filter(Contact.id == int(contact_id)).one_or_none()
    else:
        phones = _automation_phone_candidates(phone)
        if not phones:
            raise WhatsAppConversationNotFoundError(
                "Contato da automacao WhatsApp nao possui telefone valido"
            )
        target_identity = _automation_phone_identity(phone)
        if getattr(getattr(db, "bind", None), "dialect", None) is not None and (
            db.bind.dialect.name == "postgresql"
        ):
            digits_candidates = _automation_phone_candidates(phone)
            possible_contacts = (
                base_query.filter(
                    func.regexp_replace(Contact.phone, r"\D", "", "g").in_(
                        digits_candidates
                    )
                )
                .order_by(Contact.id.asc())
                .limit(3)
                .all()
            )
        else:
            possible_contacts = base_query.order_by(Contact.id.asc()).all()
        matching_contacts = [
            candidate
            for candidate in possible_contacts
            if _automation_phone_identity(candidate.phone) == target_identity
        ]
        if len(matching_contacts) > 1:
            raise WhatsAppConversationValidationError(
                "Mais de um contato corresponde ao telefone da automacao"
            )
        contact = matching_contacts[0] if matching_contacts else None
    digits = _automation_phone_identity(phone)
    if contact is None and contact_id is None and create_if_missing:
        if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
            raise WhatsAppConversationValidationError(
                "Telefone da automacao nao e elegivel para contato WhatsApp"
            )
        contact = Contact(
            company_id=int(company_id),
            client_id=int(client_id),
            phone=digits,
            name=_optional_text(contact_name, maximum=255) or digits,
            human_mode=False,
        )
        try:
            with db.begin_nested():
                db.add(contact)
                db.flush()
        except IntegrityError:
            contact = (
                db.query(Contact)
                .filter(
                    Contact.company_id == int(company_id),
                    Contact.client_id == int(client_id),
                    Contact.phone == digits,
                )
                .one_or_none()
            )
            if contact is None:
                raise
    if contact is None:
        raise WhatsAppConversationNotFoundError(
            "Contato da automacao WhatsApp nao encontrado no tenant"
        )
    if phone is not None:
        expected = _automation_phone_identity(contact.phone)
        supplied = _automation_phone_identity(phone)
        if not expected or not supplied or expected != supplied:
            raise WhatsAppConversationValidationError(
                "Contato e telefone da automacao WhatsApp nao correspondem"
            )
    return contact


def resolve_automation_conversation(
    db: Session,
    *,
    company_id: int,
    client_id: int,
    contact_id: Optional[int] = None,
    phone: Optional[str] = None,
    contact_name: Optional[str] = None,
    conversation_id: Optional[int] = None,
    compatibility_default_provider: str = AUTOMATION_COMPATIBILITY_DEFAULT_PROVIDER,
    create_contact_if_missing: bool = True,
) -> AutomationConversationResolution:
    """Capture one stable provider conversation for a background job.

    Resolution order is intentionally narrow:

    * an explicit conversation from the originating inbound/task;
    * the latest inbound provider-scoped conversation for the same contact;
    * the named Meta-first automation compatibility default;
    * WAHA only when Meta is unavailable and WAHA is active.

    Once captured, an unavailable conversation remains unavailable. Callers
    must pass its ID to the provider, which prevents fallback to another active
    channel. The compatibility default is used only when no provider-scoped
    inbound identity exists.
    """

    try:
        normalized_company_id = int(company_id)
        normalized_client_id = int(client_id)
        normalized_conversation_id = (
            int(conversation_id) if conversation_id is not None else None
        )
    except (TypeError, ValueError) as exc:
        raise WhatsAppConversationValidationError(
            "Identidade da automacao WhatsApp invalida"
        ) from exc
    if (
        normalized_company_id <= 0
        or normalized_client_id <= 0
        or (
            normalized_conversation_id is not None
            and normalized_conversation_id <= 0
        )
    ):
        raise WhatsAppConversationValidationError(
            "Identidade da automacao WhatsApp invalida"
        )
    contact = _automation_contact(
        db,
        company_id=normalized_company_id,
        client_id=normalized_client_id,
        contact_id=contact_id,
        phone=phone,
        contact_name=contact_name,
        create_if_missing=create_contact_if_missing,
    )

    if normalized_conversation_id is not None:
        context = require_conversation(
            db,
            conversation_id=normalized_conversation_id,
            company_id=normalized_company_id,
            client_id=normalized_client_id,
        )
        if context.contact_id != int(contact.id):
            raise WhatsAppConversationValidationError(
                "Conversa explicita nao pertence ao contato da automacao"
            )
        if context.provider == "legacy":
            raise WhatsAppConversationValidationError(
                "Historico legado nao e um canal de envio WhatsApp"
            )
        return AutomationConversationResolution(context=context, source="explicit")

    latest_inbound = (
        db.query(Message.conversation_id)
        .join(
            WhatsAppConversation,
            WhatsAppConversation.id == Message.conversation_id,
        )
        .join(
            WhatsAppChannelAccount,
            WhatsAppChannelAccount.id
            == WhatsAppConversation.channel_account_id,
        )
        .filter(
            Message.company_id == normalized_company_id,
            Message.client_id == normalized_client_id,
            Message.from_me.is_(False),
            Message.conversation_id.isnot(None),
            WhatsAppConversation.company_id == normalized_company_id,
            WhatsAppConversation.client_id == normalized_client_id,
            WhatsAppConversation.contact_id == int(contact.id),
            WhatsAppChannelAccount.company_id == normalized_company_id,
            WhatsAppChannelAccount.provider.in_(("waha", "meta_cloud")),
        )
        .order_by(Message.timestamp.desc(), Message.id.desc())
        .first()
    )
    if latest_inbound is not None:
        context = require_conversation(
            db,
            conversation_id=int(latest_inbound.conversation_id),
            company_id=normalized_company_id,
            client_id=normalized_client_id,
        )
        return AutomationConversationResolution(
            context=context,
            source="latest_inbound",
        )

    from backend.integrations.whatsapp_provider import WhatsAppConfig

    requested_default = normalize_provider(compatibility_default_provider)
    provider_order = [requested_default]
    if requested_default != "waha":
        provider_order.append("waha")
    for provider in provider_order:
        if provider == "legacy":
            continue
        config = WhatsAppConfig.from_company(
            normalized_company_id,
            db,
            provider=provider,
        )
        if config is None:
            continue
        external_account_id = str(
            config.config.get("external_account_id")
            or config.config.get("external_account")
            or ""
        ).strip()
        if not external_account_id:
            continue
        account = upsert_channel_account(
            db,
            company_id=normalized_company_id,
            provider=provider,
            external_account_id=external_account_id,
            display_phone_number=config.config.get("display_phone_number"),
            display_name=config.config.get("verified_name"),
        )
        conversation = get_or_create_conversation(
            db,
            company_id=normalized_company_id,
            client_id=normalized_client_id,
            contact_id=int(contact.id),
            channel_account_id=int(account.id),
            initial_inbox_status="closed",
        )
        context = require_conversation(
            db,
            conversation_id=int(conversation.id),
            company_id=normalized_company_id,
            client_id=normalized_client_id,
        )
        source = (
            "automation_compatibility_default_meta_cloud"
            if provider == AUTOMATION_COMPATIBILITY_DEFAULT_PROVIDER
            else "single_available_waha"
        )
        return AutomationConversationResolution(context=context, source=source)

    raise WhatsAppConversationNotFoundError(
        "Nenhum canal WhatsApp ativo para a automacao"
    )
