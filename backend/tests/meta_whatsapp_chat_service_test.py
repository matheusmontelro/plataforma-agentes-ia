import os
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-chat-service.db")

from backend.services import meta_whatsapp_chat_service as service
from backend.services.meta_whatsapp_connection_service import (
    MetaWhatsAppValidationError,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE meta_whatsapp_customer_windows (
                company_id INTEGER NOT NULL,
                phone_number_id VARCHAR(32) NOT NULL,
                contact_phone VARCHAR(20) NOT NULL,
                last_customer_message_at TIMESTAMP NOT NULL,
                PRIMARY KEY (company_id, phone_number_id, contact_phone)
            )
        """))
    return sessionmaker(bind=engine)()


def _integration(*, company_id=7, phone_number_id="phone-1"):
    return SimpleNamespace(
        company_id=company_id,
        phone_number_id=phone_number_id,
    )


def _insert_window(
    db,
    *,
    company_id,
    phone_number_id,
    phone,
    timestamp,
):
    db.execute(
        text("""
            INSERT INTO meta_whatsapp_customer_windows
                (company_id, phone_number_id, contact_phone,
                 last_customer_message_at)
            VALUES
                (:company_id, :phone_number_id, :phone, :timestamp)
        """),
        {
            "company_id": company_id,
            "phone_number_id": phone_number_id,
            "phone": phone,
            "timestamp": timestamp,
        },
    )
    db.commit()


def test_window_uses_exact_company_phone_number_and_contact():
    db = _session()
    now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-1",
        phone="5521998332217",
        timestamp=now - timedelta(hours=25),
    )
    _insert_window(
        db,
        company_id=8,
        phone_number_id="phone-1",
        phone="5521998332217",
        timestamp=now - timedelta(minutes=1),
    )
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-2",
        phone="5521998332217",
        timestamp=now - timedelta(minutes=2),
    )

    window = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="+55 (21) 99833-2217",
        now=now,
        integration=_integration(),
    )

    assert window["is_open"] is False
    assert window["requires_template"] is True
    assert window["last_customer_message_at"] == now - timedelta(hours=25)
    assert window["remaining_seconds"] == 0
    assert window["server_now"] == now


def test_window_accepts_brazilian_mobile_alias_without_ninth_digit():
    db = _session()
    now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    received_at = now - timedelta(minutes=5)
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-1",
        phone="558396822822",
        timestamp=received_at,
    )

    window = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5583996822822",
        now=now,
        integration=_integration(),
    )

    assert window["is_open"] is True
    assert window["last_customer_message_at"] == received_at
    assert window["expires_at"] == received_at + timedelta(hours=24)


def test_window_is_closed_at_exact_24_hour_boundary():
    db = _session()
    now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-1",
        phone="5521998332217",
        timestamp=now - timedelta(hours=24),
    )

    window = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5521998332217",
        now=now,
        integration=_integration(),
    )

    assert window["expires_at"] == now
    assert window["is_open"] is False
    assert window["remaining_seconds"] == 0


def test_future_provider_timestamp_is_clamped_to_server_now():
    db = _session()
    now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-1",
        phone="5521998332217",
        timestamp=now + timedelta(days=5),
    )

    window = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5521998332217",
        now=now,
        integration=_integration(),
    )

    assert window["last_customer_message_at"] == now
    assert window["expires_at"] == now + timedelta(hours=24)
    assert window["remaining_seconds"] == 24 * 60 * 60


def test_ingress_clamp_keeps_expiry_fixed_across_later_window_reads():
    from backend.worker.process_message_waha import _meta_provider_timestamp

    db = _session()
    received_at = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    provider_future = received_at + timedelta(days=5)
    persisted_timestamp = _meta_provider_timestamp(
        str(int(provider_future.timestamp())),
        "meta_cloud",
        server_received_at=received_at,
    )
    _insert_window(
        db,
        company_id=7,
        phone_number_id="phone-1",
        phone="5521998332217",
        timestamp=persisted_timestamp,
    )

    first = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5521998332217",
        now=received_at,
        integration=_integration(),
    )
    second = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5521998332217",
        now=received_at + timedelta(hours=1),
        integration=_integration(),
    )

    expected_expiry = received_at + timedelta(hours=24)
    assert first["last_customer_message_at"] == received_at
    assert second["last_customer_message_at"] == received_at
    assert first["expires_at"] == expected_expiry
    assert second["expires_at"] == expected_expiry


def test_active_phone_number_id_does_not_reuse_another_number_window():
    db = _session()
    now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    _insert_window(
        db,
        company_id=7,
        phone_number_id="old-phone-id",
        phone="5521998332217",
        timestamp=now - timedelta(minutes=3),
    )

    window = service.get_customer_service_window(
        db,
        client_id=1,
        company_id=7,
        phone="5521998332217",
        now=now,
        integration=_integration(phone_number_id="new-phone-id"),
    )

    assert window["last_customer_message_at"] is None
    assert window["is_open"] is False




def test_named_template_requires_exact_declared_parameters():
    template = {
        "parameter_format": "NAMED",
        "components": [{"type": "BODY", "text": "Olá {{ nome }}"}],
    }

    components, rendered = service.build_template_components(
        template,
        {"nome": "Maria"},
    )

    assert rendered == "Olá Maria"
    assert components == [{
        "type": "body",
        "parameters": [{
            "type": "text",
            "parameter_name": "nome",
            "text": "Maria",
        }],
    }]
    with pytest.raises(MetaWhatsAppValidationError):
        service.build_template_components(template, {"nome": "Maria", "extra": "x"})


def test_positional_template_validates_count_and_renders_body():
    template = {
        "parameter_format": "POSITIONAL",
        "components": [{
            "type": "BODY",
            "text": "Olá {{1}}, seu código é {{2}}",
        }],
    }

    components, rendered = service.build_template_components(
        template,
        ["Maria", "1234"],
    )

    assert rendered == "Olá Maria, seu código é 1234"
    assert components[0]["parameters"] == [
        {"type": "text", "text": "Maria"},
        {"type": "text", "text": "1234"},
    ]
    with pytest.raises(MetaWhatsAppValidationError):
        service.build_template_components(template, ["Maria"])


def test_build_template_components_emits_exact_button_payloads_with_global_indexes():
    template = {
        "name": "oferta_botoes",
        "language": "pt_BR",
        "parameter_format": "POSITIONAL",
        "components": [
            {"type": "BODY", "text": "Olá {{1}}"},
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Sim"},
                    {
                        "type": "URL",
                        "text": "Ver pedido",
                        "url": "https://example.com/pedido/{{1}}",
                    },
                    {
                        "type": "PHONE_NUMBER",
                        "text": "Ligar",
                        "phone_number": "+5511999999999",
                    },
                ],
            },
        ],
    }

    components, rendered = service.build_template_components(
        template,
        ["Maria"],
        button_url_parameters={"1": "Pedido São Paulo"},
    )

    assert rendered == "Olá Maria"
    assert components == [
        {
            "type": "body",
            "parameters": [{"type": "text", "text": "Maria"}],
        },
        {
            "type": "button",
            "sub_type": "quick_reply",
            "index": "0",
            "parameters": [
                {
                    "type": "payload",
                    "payload": "whatsapp_qr_3628805c41a3905d0f8e0208733d43f8",
                }
            ],
        },
        {
            "type": "button",
            "sub_type": "url",
            "index": "1",
            "parameters": [
                {"type": "text", "text": "Pedido%20S%C3%A3o%20Paulo"}
            ],
        },
    ]


def test_named_dynamic_url_emits_parameter_name_and_encodes_once():
    template = {
        "name": "acompanhar_pedido",
        "language": "pt_BR",
        "parameter_format": "NAMED",
        "components": [
            {"type": "BODY", "text": "Acompanhe seu pedido"},
            {
                "type": "BUTTONS",
                "buttons": [
                    {
                        "type": "URL",
                        "text": "Acompanhar",
                        "url": "https://example.com/pedido?codigo={{codigo}}",
                    }
                ],
            },
        ],
    }

    components, _ = service.build_template_components(
        template,
        {},
        button_url_parameters={"0": "ABC ç"},
    )

    assert components == [
        {
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [
                {
                    "type": "text",
                    "text": "ABC%20%C3%A7",
                    "parameter_name": "codigo",
                }
            ],
        }
    ]
    assert service.normalize_button_url_parameters({"0": "  ABC ç  "}) == {
        "0": "ABC ç"
    }


@pytest.mark.parametrize(
    ("button_url_parameters", "message"),
    [
        ({}, "Informe o parâmetro"),
        ({"0": "pedido", "1": "extra"}, "não correspondem"),
        ({"0": "pedido\n123"}, "inválido"),
        ({"01": "pedido"}, "Índice"),
    ],
)
def test_dynamic_url_rejects_missing_extra_or_invalid_global_index_values(
    button_url_parameters,
    message,
):
    template = {
        "parameter_format": "POSITIONAL",
        "components": [
            {
                "type": "BUTTONS",
                "buttons": [
                    {
                        "type": "URL",
                        "text": "Abrir",
                        "url": "https://example.com/{{1}}",
                    }
                ],
            }
        ],
    }

    with pytest.raises(MetaWhatsAppValidationError, match=message):
        service.build_template_components(
            template,
            [],
            button_url_parameters=button_url_parameters,
        )


def test_template_button_metadata_strips_examples_and_payloads():
    template = {
        "components": [
            {
                "type": "BUTTONS",
                "buttons": [
                    {
                        "type": "QUICK_REPLY",
                        "text": "Confirmar",
                        "payload": "provider-private-payload",
                    },
                    {
                        "type": "URL",
                        "text": "Abrir",
                        "url": "https://example.com/{{1}}",
                        "example": ["sensitive-example"],
                    },
                    {
                        "type": "PHONE_NUMBER",
                        "text": "Ligar",
                        "phone_number": "+5511999999999",
                    },
                ],
            }
        ]
    }

    assert service.template_button_metadata(template) == [
        {"type": "QUICK_REPLY", "text": "Confirmar"},
        {
            "type": "URL",
            "text": "Abrir",
            "url": "https://example.com/{{1}}",
        },
        {
            "type": "PHONE_NUMBER",
            "text": "Ligar",
            "phone_number": "+5511999999999",
        },
    ]


@pytest.mark.parametrize(
    ("template", "reason_fragment"),
    [
        (
            {
                "name": "unsupported_button",
                "status": "APPROVED",
                "category": "UTILITY",
                "language": "pt_BR",
                "components": [{
                    "type": "BUTTONS",
                    "buttons": [{
                        "type": "FLOW",
                        "text": "Abrir",
                    }],
                }],
            },
            "FLOW",
        ),
        (
            {
                "name": "multi_component",
                "status": "APPROVED",
                "category": "UTILITY",
                "language": "pt_BR",
                "parameter_format": "POSITIONAL",
                "components": [
                    {"type": "HEADER", "format": "TEXT", "text": "Olá {{1}}"},
                    {"type": "BODY", "text": "Código {{2}}"},
                ],
            },
            "múltiplos componentes",
        ),
    ],
)
def test_normalize_template_marks_unsupported_payload_shapes(template, reason_fragment):
    normalized = service.normalize_template(template)

    assert normalized["supported"] is False
    assert reason_fragment in normalized["unsupported_reason"]


def test_normalize_template_supports_dynamic_url_buttons():
    normalized = service.normalize_template(
        {
            "name": "dynamic_button",
            "status": "APPROVED",
            "category": "UTILITY",
            "language": "pt_BR",
            "parameter_format": "POSITIONAL",
            "components": [
                {"type": "BODY", "text": "Abra seu pedido"},
                {
                    "type": "BUTTONS",
                    "buttons": [
                        {
                            "type": "URL",
                            "text": "Abrir",
                            "url": "https://example.com/{{1}}",
                        }
                    ],
                },
            ],
        }
    )

    assert normalized["supported"] is True
    assert normalized["unsupported_reason"] is None


def test_normalize_template_trusts_meta_approved_formatted_phone_button():
    normalized = service.normalize_template(
        {
            "name": "phone_button",
            "status": "APPROVED",
            "category": "UTILITY",
            "language": "pt_BR",
            "components": [
                {"type": "BODY", "text": "Fale com a equipe"},
                {
                    "type": "BUTTONS",
                    "buttons": [
                        {
                            "type": "PHONE_NUMBER",
                            "text": "Ligar",
                            "phone_number": "+55 (11) 99999-9999",
                        }
                    ],
                },
            ],
        }
    )

    assert normalized["supported"] is True
    assert normalized["unsupported_reason"] is None


def test_normalize_template_supports_media_header_for_explicit_media_send():
    normalized = service.normalize_template(
        {
            "name": "media_header",
            "status": "APPROVED",
            "category": "MARKETING",
            "language": "pt_BR",
            "components": [
                {
                    "type": "HEADER",
                    "format": "IMAGE",
                    "example": {"header_handle": ["4::sensitive-handle"]},
                },
                {"type": "BODY", "text": "Confira a novidade"},
            ],
        }
    )

    assert normalized["supported"] is True
    assert "example" not in normalized["components"][0]
    components, _ = service.build_template_components(
        normalized,
        [],
        header_media_id="123456789",
        header_media_type="IMAGE",
    )
    assert components[0] == {
        "type": "header",
        "parameters": [
            {"type": "image", "image": {"id": "123456789"}},
        ],
    }


def test_normalize_template_keeps_named_text_header_and_body_supported():
    normalized = service.normalize_template({
        "name": "text_only",
        "status": "APPROVED",
        "category": "UTILITY",
        "language": "pt_BR",
        "parameter_format": "NAMED",
        "components": [
            {"type": "HEADER", "format": "TEXT", "text": "Olá {{nome}}"},
            {"type": "BODY", "text": "Seu protocolo é {{protocolo}}"},
        ],
    })

    assert normalized["supported"] is True
    assert normalized["unsupported_reason"] is None


def test_find_approved_template_rejects_unsupported_before_send(monkeypatch):
    monkeypatch.setattr(
        service,
        "list_approved_templates",
        lambda *_args, **_kwargs: [{
            "name": "media_header",
            "language": "pt_BR",
            "supported": False,
            "unsupported_reason": "Cabeçalho de mídia ainda não é suportado",
        }],
    )

    with pytest.raises(MetaWhatsAppValidationError, match="Cabeçalho de mídia"):
        service.find_approved_template(
            object(),
            company_id=7,
            template_name="media_header",
            language_code="pt_BR",
        )
