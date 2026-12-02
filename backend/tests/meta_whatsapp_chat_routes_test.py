import base64
import io
import json
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-chat-routes.db")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-with-at-least-32-characters")
os.environ.setdefault("WAHA_API_KEY", "test-waha-api-key")
os.environ.setdefault("WAHA_BASE_URL", "http://waha.local")

from backend.integrations import whatsapp_provider
from backend.routes import meta_whatsapp_integration, webhook
from backend.services import meta_whatsapp_chat_service
from backend.services import meta_whatsapp_template_delivery
from backend.services import whatsapp_conversation_service
from backend.services.whatsapp_conversation_service import WhatsAppConversationContext


def _meta_conversation_context():
    return WhatsAppConversationContext(
        conversation_id=92,
        company_id=7,
        client_id=1,
        contact_id=77,
        contact_phone="5521998332217",
        channel_account_id=82,
        provider="meta_cloud",
        external_account_id="1690281492011637",
    )


class _Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _DB:
    def __init__(self, events):
        self.events = events

    def execute(self, query, params=None):
        sql = " ".join(str(query).split())
        self.events.append(("sql", sql, params or {}))
        if "INSERT INTO messages" in sql:
            return _Result(SimpleNamespace(id=44))
        return _Result()

    def commit(self):
        self.events.append(("commit",))

    def rollback(self):
        self.events.append(("rollback",))


class _Upload:
    def __init__(self, content, filename="proposta.pdf", content_type="application/pdf"):
        self.file = io.BytesIO(content)
        self.filename = filename
        self.content_type = content_type


def test_text_window_expiring_after_pending_insert_blocks_remote_send(monkeypatch):
    events = []
    db = _DB(events)
    window_checks = 0
    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)

    def check_window(*_args, **_kwargs):
        nonlocal window_checks
        window_checks += 1
        events.append(("window", window_checks))
        if window_checks == 2:
            raise HTTPException(status_code=409, detail="janela fechada")

    monkeypatch.setattr(webhook, "_require_meta_freeform_window", check_window)

    def provider_send(**kwargs):
        events.append(("provider-enter",))
        kwargs["before_provider_request"]()
        events.append(("remote-send",))
        return {"id": "must-not-send"}

    monkeypatch.setattr(whatsapp_provider, "send_text", provider_send)

    with pytest.raises(HTTPException) as captured:
        webhook.send_text(
            webhook.WhatsAppSendTextBody(
                phone="5521998332217",
                message="Olá",
            ),
            client_id=1,
            company_id=7,
            db=db,
            user=SimpleNamespace(),
        )

    assert captured.value.status_code == 409
    assert window_checks == 2
    assert not any(event[0] == "remote-send" for event in events)
    insert_position = next(
        index
        for index, event in enumerate(events)
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    second_window_position = events.index(("window", 2))
    assert insert_position < second_window_position
    failed_update = next(
        event
        for event in events
        if event[0] == "sql" and "delivery_status = 'failed'" in event[1]
    )
    assert failed_update[2]["failed_ack"] == -1


def test_send_file_uses_multipart_bytes_and_persists_only_safe_metadata(monkeypatch):
    events = []
    db = _DB(events)
    stored = {}
    sent = {}
    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        webhook,
        "_resolve_outbound_conversation_context",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(webhook, "_require_meta_freeform_window", lambda *_args, **_kwargs: None)

    def store_media(company_id, filename, content, mimetype):
        stored.update({
            "company_id": company_id,
            "filename": filename,
            "content": content,
            "mimetype": mimetype,
        })
        return "/api/integrations/whatsapp-cloud/media/7/private.pdf"

    def provider_send(**kwargs):
        sent.update(kwargs)
        kwargs["before_provider_request"]()
        return {"id": "wamid.document", "provider": "meta_cloud"}

    monkeypatch.setattr(whatsapp_provider, "_store_meta_outbound_media", store_media)
    monkeypatch.setattr(whatsapp_provider, "send_document", provider_send)
    monkeypatch.setattr(
        webhook,
        "update_message_delivery_status",
        lambda **_kwargs: None,
    )

    response = webhook.send_file(
        phone="5521998332217",
        file=_Upload(b"%PDF-document"),
        filename="proposta.pdf",
        mimeType="application/pdf",
        caption="Proposta",
        localMessageId="local-file-1",
        conversationId=92,
        client_id=1,
        company_id=7,
        db=db,
        user=SimpleNamespace(),
    )

    assert response["providerMessageId"] == "wamid.document"
    assert stored["content"] == b"%PDF-document"
    assert sent["document_bytes"] == b"%PDF-document"
    assert sent["db"] is db
    assert sent["conversation_id"] == 92
    insert = next(
        event
        for event in events
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    persisted = json.loads(insert[2]["content"])
    assert persisted == {
        "url": "/api/integrations/whatsapp-cloud/media/7/private.pdf",
        "filename": "proposta.pdf",
        "mimeType": "application/pdf",
        "fileSize": len(b"%PDF-document"),
        "caption": "Proposta",
    }
    assert "base64" not in insert[2]["content"]
    assert insert[2]["conversation_id"] == 92
    assert response["conversationId"] == 92


def test_send_image_persists_private_media_url_instead_of_data_uri(monkeypatch):
    events = []
    db = _DB(events)
    stored = {}
    sent = {}
    png_bytes = b"\x89PNG\r\n\x1a\nprivate-image"
    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")

    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        webhook,
        "_resolve_outbound_conversation_context",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(webhook, "_require_meta_freeform_window", lambda *_args, **_kwargs: None)

    def store_media(company_id, filename, content, mimetype):
        stored.update({
            "company_id": company_id,
            "filename": filename,
            "content": content,
            "mimetype": mimetype,
        })
        return "/api/integrations/whatsapp-cloud/media/7/private.png"

    def provider_send(**kwargs):
        sent.update(kwargs)
        kwargs["before_provider_request"]()
        return {"id": "wamid.image", "provider": "meta_cloud"}

    monkeypatch.setattr(whatsapp_provider, "_store_meta_outbound_media", store_media)
    monkeypatch.setattr(whatsapp_provider, "send_image", provider_send)
    monkeypatch.setattr(
        webhook,
        "update_message_delivery_status",
        lambda **_kwargs: None,
    )

    response = webhook.send_image(
        webhook.WhatsAppSendImageBody(
            phone="5521998332217",
            image=data_uri,
            caption="Imagem privada",
            localMessageId="local-image-1",
            conversationId=92,
        ),
        client_id=1,
        company_id=7,
        db=db,
        user=SimpleNamespace(),
    )

    assert response["providerMessageId"] == "wamid.image"
    assert stored == {
        "company_id": 7,
        "filename": "image",
        "content": png_bytes,
        "mimetype": "image/png",
    }
    assert sent["image_bytes"] == png_bytes
    assert sent["db"] is db
    assert sent["conversation_id"] == 92
    insert = next(
        event
        for event in events
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    assert insert[2]["content"] == "/api/integrations/whatsapp-cloud/media/7/private.png"
    assert "base64" not in insert[2]["content"]
    assert insert[2]["conversation_id"] == 92
    assert response["conversationId"] == 92
    assert response["image"] == {
        "url": "/api/integrations/whatsapp-cloud/media/7/private.png",
        "mimeType": "image/png",
    }


def test_send_audio_meta_persists_private_url_and_returns_hydration_metadata(monkeypatch):
    events = []
    db = _DB(events)
    sent = {}
    status_update = {}
    audio_bytes = b"OggS" + (b"x" * 16) + b"OpusHead"
    data_uri = "data:audio/ogg;base64," + base64.b64encode(audio_bytes).decode("ascii")

    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        webhook,
        "_resolve_outbound_conversation_context",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(webhook, "_require_meta_freeform_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        whatsapp_provider,
        "_store_meta_outbound_media",
        lambda *_args, **_kwargs: "/api/integrations/whatsapp-cloud/media/7/private.ogg",
    )

    def provider_send(**kwargs):
        sent.update(kwargs)
        kwargs["before_provider_request"]()
        return {"id": "wamid.audio", "provider": "meta_cloud"}

    monkeypatch.setattr(whatsapp_provider, "send_audio", provider_send)
    monkeypatch.setattr(
        webhook,
        "update_message_delivery_status",
        lambda **kwargs: status_update.update(kwargs),
    )

    response = webhook.send_audio(
        webhook.WhatsAppSendAudioBody(
            phone="5521998332217",
            audio=data_uri,
            voice=True,
            localMessageId="local-audio-1",
            conversationId=92,
        ),
        client_id=1,
        company_id=7,
        db=db,
        user=SimpleNamespace(),
    )

    insert = next(
        event
        for event in events
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    assert insert[2]["content"] == "/api/integrations/whatsapp-cloud/media/7/private.ogg"
    assert "base64" not in insert[2]["content"]
    assert sent["audio_bytes"] == audio_bytes
    assert sent["audio_path"] is None
    assert sent["db"] is db
    assert sent["persist_message"] is False
    assert sent["conversation_id"] == 92
    assert status_update["local_message_id"] == "local-audio-1"
    assert insert[2]["conversation_id"] == 92
    assert response["conversationId"] == 92
    assert response["providerMessageId"] == "wamid.audio"
    assert response["audio"] == {
        "url": "/api/integrations/whatsapp-cloud/media/7/private.ogg",
        "mimeType": "audio/ogg",
    }


def test_send_video_meta_persists_pending_private_media_before_remote(monkeypatch):
    events = []
    db = _DB(events)
    sent = {}
    stored = {}
    status_update = {}
    video_bytes = b"\x00\x00\x00\x18ftypisom-private-video"
    normalized_video_bytes = b"\x00\x00\x00\x18ftypisom-h264-video"
    data_uri = "data:video/mp4;base64," + base64.b64encode(video_bytes).decode("ascii")

    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        webhook,
        "_resolve_outbound_conversation_context",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(webhook, "_require_meta_freeform_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        whatsapp_provider,
        "_normalize_meta_video",
        lambda content: normalized_video_bytes if content == video_bytes else content,
    )

    def store_media(company_id, filename, content, mimetype):
        stored.update(
            company_id=company_id,
            filename=filename,
            content=content,
            mimetype=mimetype,
        )
        return "/api/integrations/whatsapp-cloud/media/7/private.mp4"

    monkeypatch.setattr(
        whatsapp_provider,
        "_store_meta_outbound_media",
        store_media,
    )

    def provider_send(**kwargs):
        events.append(("remote-send",))
        sent.update(kwargs)
        kwargs["before_provider_request"]()
        return {"id": "wamid.video", "provider": "meta_cloud"}

    monkeypatch.setattr(whatsapp_provider, "send_video", provider_send)
    monkeypatch.setattr(
        webhook,
        "update_message_delivery_status",
        lambda **kwargs: status_update.update(kwargs),
    )

    response = webhook.send_video(
        webhook.WhatsAppSendVideoBody(
            phone="5521998332217",
            video=data_uri,
            caption="Vídeo privado",
            localMessageId="local-video-1",
            conversationId=92,
        ),
        client_id=1,
        company_id=7,
        db=db,
        user=SimpleNamespace(),
    )

    insert_position = next(
        index
        for index, event in enumerate(events)
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    assert insert_position < events.index(("remote-send",))
    insert = events[insert_position]
    assert insert[2]["content"] == "/api/integrations/whatsapp-cloud/media/7/private.mp4"
    assert "base64" not in insert[2]["content"]
    assert stored["content"] == normalized_video_bytes
    assert stored["mimetype"] == "video/mp4"
    assert stored["filename"] == "video.mp4"
    assert sent["video_bytes"] == normalized_video_bytes
    assert sent["video_path"] is None
    assert sent["db"] is db
    assert sent["persist_message"] is False
    assert sent["conversation_id"] == 92
    assert any(
        event[0] == "sql"
        and "delivery_status = 'sent'" in event[1]
        and event[2]["message_id"] == 44
        for event in events
    )
    assert status_update["local_message_id"] == "local-video-1"
    assert insert[2]["conversation_id"] == 92
    assert response["conversationId"] == 92
    assert response["providerMessageId"] == "wamid.video"
    assert response["video"] == {
        "url": "/api/integrations/whatsapp-cloud/media/7/private.mp4",
        "mimeType": "video/mp4",
    }


def test_send_video_meta_marks_pending_row_failed_when_provider_fails(monkeypatch):
    events = []
    db = _DB(events)
    video_bytes = b"\x00\x00\x00\x18ftypisom-private-video"
    data_uri = "data:video/mp4;base64," + base64.b64encode(video_bytes).decode("ascii")

    monkeypatch.setattr(webhook, "_require_whatsapp_scope", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(webhook, "_company_uses_meta_cloud", lambda *_args: True)
    monkeypatch.setattr(webhook, "_require_meta_freeform_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        whatsapp_provider,
        "_normalize_meta_video",
        lambda content: content,
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "_store_meta_outbound_media",
        lambda *_args, **_kwargs: "/api/integrations/whatsapp-cloud/media/7/private.mp4",
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "send_video",
        lambda **_kwargs: (_ for _ in ()).throw(
            HTTPException(status_code=502, detail="falha Meta")
        ),
    )

    with pytest.raises(HTTPException) as captured:
        webhook.send_video(
            webhook.WhatsAppSendVideoBody(
                phone="5521998332217",
                video=data_uri,
            ),
            client_id=1,
            company_id=7,
            db=db,
            user=SimpleNamespace(),
        )

    assert captured.value.status_code == 502
    failed_update = next(
        event
        for event in events
        if event[0] == "sql" and "delivery_status = 'failed'" in event[1]
    )
    assert failed_update[2]["message_db_id"] == 44
    assert failed_update[2]["failed_ack"] == -1


def test_send_template_persists_safe_audit_json_for_reload(monkeypatch):
    events = []
    db = _DB(events)
    status_update = {}
    build_request = {}
    template = {
        "id": "template-1",
        "name": "confirmacao_consulta",
        "status": "APPROVED",
        "category": "UTILITY",
        "language": "pt_BR",
        "parameter_format": "NAMED",
        "variables": ["nome"],
        "components": [
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Confirmar"},
                    {
                        "type": "URL",
                        "text": "Detalhes",
                        "url": "https://example.com/pedido/{{codigo}}",
                        "example": ["sensitive-provider-example"],
                    },
                ],
            }
        ],
    }
    monkeypatch.setattr(
        meta_whatsapp_chat_service,
        "find_approved_template",
        lambda *_args, **_kwargs: template,
    )
    def _build_template_components(*_args, **kwargs):
        build_request.update(kwargs)
        return (
            [{"type": "body", "parameters": [{"type": "text", "text": "Maria"}]}],
            "Olá Maria, sua consulta está confirmada.",
        )

    monkeypatch.setattr(
        meta_whatsapp_chat_service,
        "build_template_components",
        _build_template_components,
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "send_template",
        lambda **_kwargs: {"id": "wamid.template", "provider": "meta_cloud"},
    )
    monkeypatch.setattr(
        meta_whatsapp_template_delivery,
        "update_message_delivery_status",
        lambda **kwargs: status_update.update(kwargs),
    )
    monkeypatch.setattr(
        whatsapp_conversation_service,
        "require_conversation",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(
        meta_whatsapp_integration,
        "_require_visible_meta_conversation",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )

    response = meta_whatsapp_integration.send_meta_whatsapp_template(
        meta_whatsapp_integration.MetaWhatsAppSendTemplateRequest(
            phone="5521998332217",
            template_name="confirmacao_consulta",
            language_code="pt_BR",
            parameters={"nome": "Maria"},
            button_url_parameters={"1": "  pedido São Paulo  "},
            localMessageId="local-template-1",
            conversationId=92,
        ),
        db=db,
        current_user=SimpleNamespace(company_id=7, client_id=1),
    )

    insert = next(
        event
        for event in events
        if event[0] == "sql" and "INSERT INTO messages" in event[1]
    )
    assert json.loads(insert[2]["content"]) == {
        "templateName": "confirmacao_consulta",
        "languageCode": "pt_BR",
        "category": "UTILITY",
        "body": "Olá Maria, sua consulta está confirmada.",
        "parameters": {"nome": "Maria"},
        "buttons": [
            {"type": "QUICK_REPLY", "text": "Confirmar"},
            {
                "type": "URL",
                "text": "Detalhes",
                "url": "https://example.com/pedido/{{codigo}}",
            },
        ],
        "buttonUrlParameters": {"1": "pedido São Paulo"},
    }
    assert "components" not in insert[2]["content"]
    assert build_request["button_url_parameters"] == {"1": "  pedido São Paulo  "}
    assert status_update["local_message_id"] == "local-template-1"
    assert status_update["conversation_id"] == 92
    assert response.providerMessageId == "wamid.template"


def test_send_template_marks_pending_row_failed_with_numeric_ack(monkeypatch):
    events = []
    db = _DB(events)
    template = {
        "name": "confirmacao_consulta",
        "category": "UTILITY",
        "language": "pt_BR",
    }
    monkeypatch.setattr(
        meta_whatsapp_chat_service,
        "find_approved_template",
        lambda *_args, **_kwargs: template,
    )
    monkeypatch.setattr(
        meta_whatsapp_chat_service,
        "build_template_components",
        lambda *_args, **_kwargs: ([], "Consulta confirmada"),
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "send_template",
        lambda **_kwargs: (_ for _ in ()).throw(
            HTTPException(status_code=502, detail="falha Meta")
        ),
    )
    monkeypatch.setattr(
        whatsapp_conversation_service,
        "require_conversation",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )
    monkeypatch.setattr(
        meta_whatsapp_integration,
        "_require_visible_meta_conversation",
        lambda *_args, **_kwargs: _meta_conversation_context(),
    )

    with pytest.raises(HTTPException) as captured:
        meta_whatsapp_integration.send_meta_whatsapp_template(
            meta_whatsapp_integration.MetaWhatsAppSendTemplateRequest(
                phone="5521998332217",
                template_name="confirmacao_consulta",
                language_code="pt_BR",
                parameters={},
                conversationId=92,
            ),
            db=db,
            current_user=SimpleNamespace(company_id=7, client_id=1),
        )

    assert captured.value.status_code == 502
    failed_update = next(
        event
        for event in events
        if event[0] == "sql" and "delivery_status = 'failed'" in event[1]
    )
    assert failed_update[2]["message_db_id"] == 44
    assert failed_update[2]["failed_ack"] == -1


def test_send_file_rejects_upload_above_explicit_limit():
    upload = _Upload(b"x" * 17)

    with pytest.raises(HTTPException) as captured:
        webhook._read_limited_upload(upload, limit=16)

    assert captured.value.status_code == 413
