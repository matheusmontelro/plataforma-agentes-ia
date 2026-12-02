import asyncio
import io
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers


os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-template-routes.db")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-with-at-least-32-characters")

from backend.models import Client, User
from backend.routes import meta_whatsapp_integration as routes
from backend.services import meta_whatsapp_template_service as template_service
from backend.services.meta_whatsapp_connection_service import (
    MetaWhatsAppValidationError,
)


def _owner():
    return Client(id=1, company_id=7)


def _agent():
    return User(
        id=2,
        client_id=1,
        company_id=7,
        role="agent",
        is_active=True,
    )


def _upload(content: bytes, mimetype: str, filename: str) -> UploadFile:
    return UploadFile(
        io.BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": mimetype}),
    )


@pytest.mark.parametrize("requested_status", ["ALL", "PENDING", "REJECTED"])
def test_non_approved_template_status_requires_management_access(requested_status):
    with pytest.raises(HTTPException) as captured:
        routes.get_meta_whatsapp_templates(
            status_filter=requested_status,
            db=object(),
            current_user=_agent(),
        )

    assert captured.value.status_code == 403


def test_default_approved_listing_preserves_legacy_access(monkeypatch):
    observed = {}
    monkeypatch.setattr(
        routes.template_service,
        "list_templates",
        lambda _db, **kwargs: observed.update(kwargs) or [],
    )

    response = routes.get_meta_whatsapp_templates(
        status_filter="APPROVED",
        db=object(),
        current_user=_agent(),
    )

    assert response.templates == []
    assert observed == {"company_id": 7, "status": "APPROVED"}


def test_unknown_template_status_returns_422_for_manager():
    with pytest.raises(HTTPException) as captured:
        routes.get_meta_whatsapp_templates(
            status_filter="FUTURE_STATUS",
            db=object(),
            current_user=_owner(),
        )

    assert captured.value.status_code == 422
    assert captured.value.detail == "Status de template inválido"


def test_template_send_media_checks_conversation_before_reading_file(monkeypatch):
    class _UnreadableUpload:
        filename = "sample.png"
        content_type = "image/png"

        async def read(self, _size):
            raise AssertionError("arquivo não deve ser lido")

    monkeypatch.setattr(
        routes,
        "_require_visible_meta_conversation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            HTTPException(status_code=404, detail="Conversa WhatsApp não encontrada")
        ),
    )

    with pytest.raises(HTTPException) as captured:
        asyncio.run(
            routes.upload_meta_whatsapp_template_send_media(
                template_name="banner",
                language_code="pt_BR",
                media_type="IMAGE",
                conversation_id=92,
                file=_UnreadableUpload(),
                db=object(),
                current_user=_owner(),
            )
        )

    assert captured.value.status_code == 404


def test_template_send_media_uploads_only_after_visible_meta_conversation(monkeypatch):
    events = []
    monkeypatch.setattr(
        routes,
        "_require_visible_meta_conversation",
        lambda *_args, **_kwargs: events.append("visible") or SimpleNamespace(),
    )

    def upload(_db, **kwargs):
        events.append("upload")
        assert kwargs["expected_type"] == "IMAGE"
        media = template_service.ValidatedTemplateMedia(
            media_type="IMAGE",
            mimetype="image/png",
            filename="banner.png",
            content=kwargs["content"],
        )
        return "123456789", media

    monkeypatch.setattr(routes.template_service, "upload_template_send_media", upload)

    response = asyncio.run(
        routes.upload_meta_whatsapp_template_send_media(
            template_name="banner",
            language_code="pt_BR",
            media_type="IMAGE",
            conversation_id=92,
            file=_upload(b"\x89PNG\r\n\x1a\ncontent", "image/png", "banner.png"),
            db=object(),
            current_user=_owner(),
        )
    )

    assert events == ["visible", "upload"]
    assert response.media_id == "123456789"


def test_template_upload_rejects_audio_with_clear_422():
    with pytest.raises(HTTPException) as captured:
        asyncio.run(
            routes.upload_meta_whatsapp_template_sample(
                file=_upload(b"audio", "audio/ogg", "audio.ogg"),
                db=object(),
                current_user=_owner(),
            )
        )

    assert captured.value.status_code == 422
    assert "não suporta AUDIO" in captured.value.detail


def test_media_extension_must_match_mimetype():
    with pytest.raises(MetaWhatsAppValidationError, match="extensão"):
        template_service.validate_media(
            b"\x89PNG\r\n\x1a\ncontent",
            mimetype="image/png",
            filename="payload.pdf",
        )


def test_template_send_media_form_uses_frontend_conversation_alias():
    route = next(
        item
        for item in routes.router.routes
        if item.path.endswith("/template-send-media")
    )
    body_aliases = {
        field.name: field.alias
        for field in route.dependant.body_params
    }

    assert body_aliases["conversation_id"] == "conversationId"
