import os
from types import SimpleNamespace

import pytest


os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-template-service.db")

from backend.services import meta_whatsapp_template_service as service
from backend.services.meta_whatsapp_connection_service import (
    MetaWhatsAppValidationError,
)


class _Client:
    def __init__(self):
        self.created = None
        self.uploaded = None

    def create_message_template(self, payload):
        self.created = payload
        return {"id": "template-1", "status": "PENDING"}

    def list_message_templates(self, *, status=None):
        self.list_status = status
        return [
            {
                "id": "template-1",
                "name": "rejeitado",
                "status": "FUTURE_META_STATUS",
                "category": "UTILITY",
                "language": "pt_BR",
                "parameter_format": "NAMED",
                "rejected_reason": "Motivo retornado pela Meta",
                "components": [],
            },
        ]

    def upload_template_sample(self, content, mimetype, filename):
        self.uploaded = (content, mimetype, filename, "sample")
        return "4::sample-handle"

    def upload_media(self, content, mimetype, filename):
        self.uploaded = (content, mimetype, filename, "send")
        return "123456789"


def _install_client(monkeypatch):
    client = _Client()
    monkeypatch.setattr(
        service.chat_service,
        "require_active_meta_integration",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(
        service.chat_service,
        "_client_for_integration",
        lambda *_args, **_kwargs: client,
    )
    return client


def test_build_named_template_payload_uses_official_named_examples():
    payload = service.build_create_payload(
        {
            "name": "lembrete_consulta",
            "category": "utility",
            "language": "pt_BR",
            "parameter_format": "named",
            "header": {
                "format": "TEXT",
                "text": "Olá {{nome}}",
                "examples": {"nome": "Maria"},
            },
            "body": {
                "text": "Sua consulta será em {{data}}.",
                "examples": {"data": "10/09/2026"},
            },
            "footer": "Equipe Agentive",
        }
    )

    assert payload["parameter_format"] == "NAMED"
    assert payload["components"] == [
        {
            "type": "HEADER",
            "format": "TEXT",
            "text": "Olá {{nome}}",
            "example": {
                "header_text_named_params": [
                    {"param_name": "nome", "example": "Maria"},
                ],
            },
        },
        {
            "type": "BODY",
            "text": "Sua consulta será em {{data}}.",
            "example": {
                "body_text_named_params": [
                    {"param_name": "data", "example": "10/09/2026"},
                ],
            },
        },
        {"type": "FOOTER", "text": "Equipe Agentive"},
    ]


def test_build_positional_body_uses_nested_body_text_examples():
    payload = service.build_create_payload(
        {
            "name": "confirmacao_consulta",
            "category": "UTILITY",
            "language": "pt_BR",
            "parameter_format": "POSITIONAL",
            "body": {
                "text": "Olá {{1}}, sua consulta será em {{2}}.",
                "examples": ["Maria", "10/09/2026"],
            },
        }
    )

    assert payload["components"][0]["example"] == {
        "body_text": [["Maria", "10/09/2026"]],
    }


def test_build_media_template_uses_sample_handle_only_in_creation_payload():
    payload = service.build_create_payload(
        {
            "name": "proposta_pdf",
            "category": "UTILITY",
            "language": "pt_BR",
            "parameter_format": "POSITIONAL",
            "header": {
                "format": "DOCUMENT",
                "media_handle": "4::sample/handle+value==",
            },
            "body": {"text": "Segue sua proposta.", "examples": []},
        }
    )

    assert payload["components"][0] == {
        "type": "HEADER",
        "format": "DOCUMENT",
        "example": {"header_handle": ["4::sample/handle+value=="]},
    }


@pytest.mark.parametrize("handle", ["4::bad\nhandle", "4::bad\x7fhandle"])
def test_build_media_template_rejects_control_characters_in_handle(handle):
    with pytest.raises(MetaWhatsAppValidationError, match="amostra de mídia inválido"):
        service.build_create_payload(
            {
                "name": "proposta_pdf",
                "category": "UTILITY",
                "language": "pt_BR",
                "parameter_format": "POSITIONAL",
                "header": {"format": "DOCUMENT", "media_handle": handle},
                "body": {"text": "Segue sua proposta.", "examples": []},
            }
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"name": "Nome Invalido"}, "nome deve"),
        ({"category": "AUTHENTICATION"}, "MARKETING ou UTILITY"),
        (
            {
                "parameter_format": "POSITIONAL",
                "body": {"text": "Olá {{2}}", "examples": ["Maria"]},
            },
            "contínuas",
        ),
        ({"body": {"text": "Olá {{nome}}", "examples": {"outro": "Maria"}}}, "exemplos"),
        ({"header": {"format": "AUDIO"}}, "não suporta AUDIO"),
    ],
)
def test_create_payload_rejects_invalid_contract(mutation, message):
    payload = {
        "name": "mensagem_valida",
        "category": "UTILITY",
        "language": "pt_BR",
        "parameter_format": "NAMED",
        "body": {"text": "Olá {{nome}}", "examples": {"nome": "Maria"}},
    }
    payload.update(mutation)

    with pytest.raises(MetaWhatsAppValidationError, match=message):
        service.build_create_payload(payload)


def test_positionals_in_header_and_body_are_rejected_instead_of_flattened():
    with pytest.raises(MetaWhatsAppValidationError, match="cabeçalho e no corpo"):
        service.build_create_payload(
            {
                "name": "dois_componentes",
                "category": "UTILITY",
                "language": "pt_BR",
                "parameter_format": "POSITIONAL",
                "header": {
                    "format": "TEXT",
                    "text": "Olá {{1}}",
                    "examples": ["Maria"],
                },
                "body": {
                    "text": "Código {{1}}",
                    "examples": ["123"],
                },
            }
        )


def test_create_template_merges_graph_status_without_returning_credentials(monkeypatch):
    client = _install_client(monkeypatch)

    result = service.create_template(
        object(),
        company_id=7,
        payload={
            "name": "mensagem_valida",
            "category": "UTILITY",
            "language": "pt_BR",
            "parameter_format": "POSITIONAL",
            "body": {"text": "Olá", "examples": []},
        },
    )

    assert result["id"] == "template-1"
    assert result["status"] == "PENDING"
    assert client.created["components"][0]["type"] == "BODY"
    assert "access_token" not in result


def test_list_all_preserves_unknown_status_and_rejected_reason(monkeypatch):
    client = _install_client(monkeypatch)

    result = service.list_templates(object(), company_id=7, status="ALL")

    assert client.list_status is None
    assert result[0]["status"] == "FUTURE_META_STATUS"
    assert result[0]["rejected_reason"] == "Motivo retornado pela Meta"


def test_upload_sample_validates_signature_before_graph(monkeypatch):
    client = _install_client(monkeypatch)

    with pytest.raises(MetaWhatsAppValidationError, match="não corresponde"):
        service.upload_template_sample(
            object(),
            company_id=7,
            content=b"not-a-png",
            mimetype="image/png",
            filename="sample.png",
        )

    assert client.uploaded is None


def test_upload_send_media_validates_approved_header_before_upload(monkeypatch, tmp_path):
    monkeypatch.setenv("META_WHATSAPP_MEDIA_DIR", str(tmp_path))
    client = _install_client(monkeypatch)
    monkeypatch.setattr(
        service.chat_service,
        "find_approved_template",
        lambda *_args, **_kwargs: {
            "name": "proposta_pdf",
            "components": [{"type": "HEADER", "format": "DOCUMENT"}],
        },
    )

    media_id, media = service.upload_template_send_media(
        object(),
        company_id=7,
        template_name="proposta_pdf",
        language_code="pt_BR",
        expected_type="DOCUMENT",
        content=b"%PDF-private",
        mimetype="application/pdf",
        filename="proposta.pdf",
    )

    assert media_id == "123456789"
    assert media.media_type == "DOCUMENT"
    assert client.uploaded[-1] == "send"


def test_upload_send_media_rejects_wrong_header_before_upload(monkeypatch):
    client = _install_client(monkeypatch)
    monkeypatch.setattr(
        service.chat_service,
        "find_approved_template",
        lambda *_args, **_kwargs: {
            "name": "banner",
            "components": [{"type": "HEADER", "format": "IMAGE"}],
        },
    )

    with pytest.raises(MetaWhatsAppValidationError, match="não corresponde"):
        service.upload_template_send_media(
            object(),
            company_id=7,
            template_name="banner",
            language_code="pt_BR",
            expected_type="DOCUMENT",
            content=b"%PDF-private",
            mimetype="application/pdf",
            filename="proposta.pdf",
        )

    assert client.uploaded is None


def test_audio_media_is_rejected_with_clear_validation_error():
    with pytest.raises(MetaWhatsAppValidationError, match="não suporta AUDIO"):
        service.validate_media(
            b"audio",
            mimetype="audio/ogg",
            filename="audio.ogg",
            expected_type="AUDIO",
        )


def test_document_limit_leaves_margin_below_nginx_50_mib_body_limit():
    _, document_limit = service.MEDIA_RULES["DOCUMENT"]

    assert document_limit == 49 * 1024 * 1024


def _button_payload(buttons, *, parameter_format="POSITIONAL"):
    return {
        "name": "oferta_com_botoes",
        "category": "MARKETING",
        "language": "pt_BR",
        "parameter_format": parameter_format,
        "body": {"text": "Escolha uma opção", "examples": []},
        "buttons": buttons,
    }


def test_build_create_payload_emits_exact_graph_buttons_component():
    graph_payload = service.build_create_payload(
        _button_payload(
            [
                {"type": "QUICK_REPLY", "text": "Tenho interesse"},
                {
                    "type": "URL",
                    "text": "Ver pedido",
                    "url": "https://example.com/pedido/{{1}}",
                    "example": ["Pedido São Paulo"],
                },
                {
                    "type": "PHONE_NUMBER",
                    "text": "Ligar agora",
                    "phone_number": "+554831977483",
                },
            ]
        )
    )

    assert graph_payload["components"] == [
        {"type": "BODY", "text": "Escolha uma opção"},
        {
            "type": "BUTTONS",
            "buttons": [
                {"type": "QUICK_REPLY", "text": "Tenho interesse"},
                {
                    "type": "URL",
                    "text": "Ver pedido",
                    "url": "https://example.com/pedido/{{1}}",
                    "example": ["Pedido São Paulo"],
                },
                {
                    "type": "PHONE_NUMBER",
                    "text": "Ligar agora",
                    "phone_number": "554831977483",
                },
            ],
        },
    ]


def test_named_dynamic_url_preserves_named_variable_and_example():
    graph_payload = service.build_create_payload(
        _button_payload(
            [
                {
                    "type": "URL",
                    "text": "Acompanhar",
                    "url": "https://example.com/pedido?codigo={{codigo}}",
                    "example": ["ABC ção"],
                }
            ],
            parameter_format="NAMED",
        )
    )

    assert graph_payload["components"][-1] == {
        "type": "BUTTONS",
        "buttons": [
            {
                "type": "URL",
                "text": "Acompanhar",
                "url": "https://example.com/pedido?codigo={{codigo}}",
                "example": ["ABC ção"],
            }
        ],
    }


def test_dynamic_url_allows_variable_as_fragment_suffix():
    graph_payload = service.build_create_payload(
        _button_payload(
            [
                {
                    "type": "URL",
                    "text": "Abrir seção",
                    "url": "https://example.com/pedido#{{1}}",
                    "example": ["detalhes"],
                }
            ]
        )
    )

    assert graph_payload["components"][-1]["buttons"][0]["url"] == (
        "https://example.com/pedido#{{1}}"
    )


@pytest.mark.parametrize(
    "phone_number",
    [
        "+1234567",
        "1234567",
        "+5511999999999",
        "5511999999999",
        "+55 (11) 99999-9999",
    ],
)
def test_phone_button_accepts_common_international_formatting_and_normalizes_digits(
    phone_number,
):
    graph_payload = service.build_create_payload(
        _button_payload(
            [
                {
                    "type": "PHONE_NUMBER",
                    "text": "Ligar",
                    "phone_number": phone_number,
                }
            ]
        )
    )

    assert graph_payload["components"][-1]["buttons"][0]["phone_number"] == "".join(
        character for character in phone_number if character.isdigit()
    )


def test_duplicate_button_labels_are_allowed():
    graph_payload = service.build_create_payload(
        _button_payload(
            [
                {"type": "QUICK_REPLY", "text": "Continuar"},
                {"type": "QUICK_REPLY", "text": "Continuar"},
            ]
        )
    )

    assert [
        button["text"] for button in graph_payload["components"][-1]["buttons"]
    ] == ["Continuar", "Continuar"]


@pytest.mark.parametrize(
    ("buttons", "message"),
    [
        ([{"type": "FLOW", "text": "Abrir"}], "QUICK_REPLY, URL ou PHONE_NUMBER"),
        ([{"type": "QUICK_REPLY", "text": "x" * 26}], "excede 25"),
        (
            [{"type": "QUICK_REPLY", "text": "Responder", "url": "https://example.com"}],
            "apenas o texto",
        ),
        (
            [{"type": "URL", "text": "Abrir", "url": "http://example.com"}],
            "HTTPS válida",
        ),
        (
            [
                {
                    "type": "URL",
                    "text": "Abrir",
                    "url": "https://example.com/{{1}}",
                }
            ],
            "exatamente um exemplo",
        ),
        (
            [
                {
                    "type": "URL",
                    "text": "Abrir",
                    "url": "https://{{1}}.example.com/",
                    "example": ["tenant"],
                }
            ],
            "deve ficar no final",
        ),
        (
            [
                {
                    "type": "URL",
                    "text": "Abrir",
                    "url": "https://example.com/{{1}}/detalhe",
                    "example": ["123"],
                }
            ],
            "deve ficar no final",
        ),
        (
            [
                {
                    "type": "PHONE_NUMBER",
                    "text": "Ligar",
                    "phone_number": "+01234567",
                }
            ],
            "formato internacional",
        ),
        (
            [
                {"type": "QUICK_REPLY", "text": "Sim"},
                {"type": "URL", "text": "Site", "url": "https://example.com"},
                {"type": "QUICK_REPLY", "text": "Não"},
            ],
            "blocos contíguos",
        ),
    ],
)
def test_create_payload_rejects_invalid_button_contract(buttons, message):
    with pytest.raises(MetaWhatsAppValidationError, match=message):
        service.build_create_payload(_button_payload(buttons))


def test_create_payload_enforces_button_type_limits():
    with pytest.raises(MetaWhatsAppValidationError, match="no máximo 2 botões de URL"):
        service.build_create_payload(
            _button_payload(
                [
                    {
                        "type": "URL",
                        "text": f"Site {index}",
                        "url": f"https://example.com/{index}",
                    }
                    for index in range(3)
                ]
            )
        )

    with pytest.raises(MetaWhatsAppValidationError, match="no máximo 1 botão de telefone"):
        service.build_create_payload(
            _button_payload(
                [
                    {
                        "type": "PHONE_NUMBER",
                        "text": f"Ligar {index}",
                        "phone_number": "+5511999999999",
                    }
                    for index in range(2)
                ]
            )
        )

    with pytest.raises(MetaWhatsAppValidationError, match="1 a 10 botões"):
        service.build_create_payload(
            _button_payload(
                [
                    {"type": "QUICK_REPLY", "text": f"Opção {index}"}
                    for index in range(11)
                ]
            )
        )
