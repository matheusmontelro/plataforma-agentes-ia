import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-cloud-test.db")

from backend.integrations import whatsapp_provider
from backend.integrations.meta_whatsapp_cloud import (
    MetaMediaDownload,
    MetaWhatsAppCloudClient,
    MetaWhatsAppCloudError,
    build_meta_inbound_envelope,
    materialize_meta_inbound_media,
)
from backend.integrations.whatsapp_provider import WhatsAppConfig


class _Response:
    def __init__(self, payload=None, *, status_code=200, content=b"", headers=None):
        self.payload = payload if payload is not None else {}
        self.status_code = status_code
        self._content = content
        self.headers = headers or {}

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        del chunk_size
        yield self._content


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        return self.responses.pop(0)


class _MediaResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _MediaDB:
    def __init__(self, row):
        self.row = row
        self.params = None

    def execute(self, _query, params):
        self.params = params
        return _MediaResult(self.row)


@contextmanager
def _passthrough_company_operation(_company_id, db, *, shared=False):
    assert shared is True
    yield db


def test_send_text_uses_bearer_body_and_legacy_compatible_message_id():
    session = _Session([
        _Response({
            "messaging_product": "whatsapp",
            "messages": [{"id": "wamid.HBgLTEST"}],
        })
    ])
    client = MetaWhatsAppCloudClient(
        access_token="secret-token",
        phone_number_id="123456",
        graph_api_version="v25.0",
        session=session,
    )

    result = client.send_text("+55 (11) 99999-9999", "Ola", reply_to="wamid.quoted")

    assert result["id"] == "wamid.HBgLTEST"
    assert result["messageId"] == "wamid.HBgLTEST"
    assert result["provider"] == "meta_cloud"
    method, url, request = session.requests[0]
    assert method == "POST"
    assert url == "https://graph.facebook.com/v25.0/123456/messages"
    assert "secret-token" not in url
    assert request["headers"] == {"Authorization": "Bearer secret-token"}
    assert request["json"] == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "5511999999999",
        "type": "text",
        "text": {"body": "Ola", "preview_url": False},
        "context": {"message_id": "wamid.quoted"},
    }


def test_send_template_posts_exact_graph_button_components():
    session = _Session([
        _Response({"messages": [{"id": "wamid.template-buttons"}]})
    ])
    client = MetaWhatsAppCloudClient(
        access_token="secret-token",
        phone_number_id="123456",
        graph_api_version="v25.0",
        session=session,
    )
    components = [
        {
            "type": "button",
            "sub_type": "quick_reply",
            "index": "0",
            "parameters": [{"type": "payload", "payload": "agentive_qr_hash"}],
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

    result = client.send_template(
        "5521999999999",
        "oferta_botoes",
        "pt_BR",
        components=components,
    )

    assert result["id"] == "wamid.template-buttons"
    method, url, request = session.requests[0]
    assert method == "POST"
    assert url == "https://graph.facebook.com/v25.0/123456/messages"
    assert request["json"] == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "5521999999999",
        "type": "template",
        "template": {
            "name": "oferta_botoes",
            "language": {"code": "pt_BR"},
            "components": components,
        },
    }


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"messages": []},
        {"messages": [{}]},
        {"messages": [{"id": "  "}]},
    ],
)
def test_send_message_rejects_success_response_without_provider_id(payload):
    client = MetaWhatsAppCloudClient(
        access_token="secret-token",
        phone_number_id="123456",
        session=_Session([_Response(payload)]),
    )

    with pytest.raises(MetaWhatsAppCloudError, match="ID da mensagem"):
        client.send_text("5511999999999", "Ola")


def test_graph_error_never_exposes_access_token():
    session = _Session([
        _Response(
            {"error": {"message": "Invalid access_token=secret-token", "code": 190}},
            status_code=401,
        )
    ])
    client = MetaWhatsAppCloudClient(
        access_token="secret-token",
        phone_number_id="123456",
        session=session,
    )

    with pytest.raises(MetaWhatsAppCloudError) as captured:
        client.get_phone_status()

    assert "secret-token" not in str(captured.value)
    assert "[REDACTED]" in str(captured.value)
    assert captured.value.graph_code == 190


def test_get_phone_status_requests_remote_connection_status():
    payload = {
        "id": "phone-1",
        "platform_type": "CLOUD_API",
        "status": "DISCONNECTED",
    }
    session = _Session([_Response(payload)])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )

    result = client.get_phone_status()

    assert result["status"] == "DISCONNECTED"
    method, url, request = session.requests[0]
    assert method == "GET"
    assert url.endswith("/phone-1")
    assert "status" in request["params"]["fields"].split(",")


@pytest.mark.parametrize("operation_name", ["get_instance_status", "get_device_data"])
@pytest.mark.parametrize(
    "remote_status, expected_status, expected_connected",
    [
        ("DISCONNECTED", "DISCONNECTED", False),
        ("CONNECTED", "CONNECTED", True),
        (None, "UNKNOWN", False),
    ],
)
def test_provider_status_requires_remote_connected_state(
    monkeypatch,
    operation_name,
    remote_status,
    expected_status,
    expected_connected,
):
    phone = {
        "id": "phone-1",
        "display_phone_number": "+55 11 99999-9999",
        "verified_name": "Empresa Oficial",
        "platform_type": "CLOUD_API",
        "quality_rating": "GREEN",
    }
    if remote_status is not None:
        phone["status"] = remote_status
    session = _Session([_Response(phone)])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )
    config = WhatsAppConfig("meta_cloud", phone_number_id="phone-1")
    monkeypatch.setattr(
        whatsapp_provider,
        "_resolve_outbound_whatsapp_config",
        lambda *_args, **_kwargs: config,
    )
    monkeypatch.setattr(whatsapp_provider, "_meta_client", lambda _config: client)
    monkeypatch.setattr(
        whatsapp_provider,
        "get_waha_client",
        lambda **_kwargs: pytest.fail("status oficial não deve consultar WAHA"),
    )

    result = getattr(whatsapp_provider, operation_name)(company_id=7, db=object())

    assert result["provider"] == "meta_cloud"
    assert result["status"] == expected_status
    assert result["connected"] is expected_connected
    assert len(session.requests) == 1


def test_debug_access_token_uses_app_auth_and_keeps_tokens_out_of_url():
    session = _Session([
        _Response({
            "data": {
                "app_id": "app-123",
                "type": "SYSTEM_USER",
                "is_valid": True,
            }
        })
    ])
    client = MetaWhatsAppCloudClient(
        app_id="app-123",
        app_secret="app-secret",
        graph_api_version="v25.0",
        session=session,
    )

    result = client.debug_access_token("system-user-secret")

    assert result["data"]["is_valid"] is True
    method, url, request = session.requests[0]
    assert method == "GET"
    assert url == "https://graph.facebook.com/v25.0/debug_token"
    assert "system-user-secret" not in url
    assert "app-secret" not in url
    assert request["headers"] == {
        "Authorization": "Bearer app-123|app-secret"
    }
    assert request["params"] == {"input_token": "system-user-secret"}


def test_debug_access_token_sanitizes_override_token_from_graph_error():
    session = _Session([
        _Response(
            {
                "error": {
                    "message": "Invalid input_token=system-user-secret",
                    "code": 190,
                }
            },
            status_code=401,
        )
    ])
    client = MetaWhatsAppCloudClient(
        app_id="app-123",
        app_secret="app-secret",
        session=session,
    )

    with pytest.raises(MetaWhatsAppCloudError) as captured:
        client.debug_access_token("system-user-secret")

    assert "system-user-secret" not in str(captured.value)
    assert "[REDACTED]" in str(captured.value)


def test_subscribe_app_sets_and_confirms_waba_callback_override():
    session = _Session([
        _Response({
            "data": [
                {
                    "override_callback_uri": (
                        "https://app.agentive.com.br/webhook/meta/whatsapp"
                    )
                }
            ]
        }),
        _Response({
            "data": [
                {
                    "whatsapp_business_api_data": {
                        "id": "app-123",
                        "name": "Sminy.ai",
                    },
                    "override_callback_uri": (
                        "https://app.agentive.com.br/webhook/meta/whatsapp"
                    ),
                },
                {
                    "whatsapp_business_api_data": {
                        "id": "other-app",
                        "name": "Outro app",
                    },
                },
            ]
        }),
    ])
    client = MetaWhatsAppCloudClient(
        app_id="app-123",
        graph_api_version="v25.0",
        session=session,
    )

    result = client.subscribe_app(
        access_token="system-user-secret",
        waba_id="waba-123",
        override_callback_uri=(
            "https://app.agentive.com.br/webhook/meta/whatsapp"
        ),
        verify_token="verify-never-return",
    )

    assert result == {
        "success": True,
        "override_callback_uri": (
            "https://app.agentive.com.br/webhook/meta/whatsapp"
        ),
    }
    assert len(session.requests) == 2

    override_method, override_url, override_request = session.requests[0]
    assert override_method == "POST"
    assert override_url == (
        "https://graph.facebook.com/v25.0/waba-123/subscribed_apps"
    )
    assert override_request["json"] == {
        "override_callback_uri": (
            "https://app.agentive.com.br/webhook/meta/whatsapp"
        ),
        "verify_token": "verify-never-return",
    }

    readback_method, readback_url, readback_request = session.requests[1]
    assert readback_method == "GET"
    assert readback_url == override_url
    assert readback_request["params"] == {
        "fields": (
            "whatsapp_business_api_data{id,name},override_callback_uri"
        ),
        "limit": 100,
    }
    assert all(
        "system-user-secret" not in url
        and "verify-never-return" not in url
        for _method, url, _request in session.requests
    )


@pytest.mark.parametrize(
    ("override_callback_uri", "verify_token"),
    [
        ("https://app.agentive.com.br/webhook/meta/whatsapp", ""),
        ("", "verify-never-return"),
        ("http://app.agentive.com.br/webhook/meta/whatsapp", "token"),
    ],
)
def test_subscribe_app_rejects_incomplete_or_insecure_override(
    override_callback_uri,
    verify_token,
):
    client = MetaWhatsAppCloudClient(app_id="app-123", session=_Session([]))

    with pytest.raises(MetaWhatsAppCloudError):
        client.subscribe_app(
            access_token="system-user-secret",
            waba_id="waba-123",
            override_callback_uri=override_callback_uri,
            verify_token=verify_token,
        )


def test_subscribe_app_redacts_verify_token_from_graph_error():
    session = _Session([
        _Response(
            {
                "error": {
                    "message": "Invalid verify_token=verify-never-return",
                    "code": 100,
                }
            },
            status_code=400,
        ),
    ])
    client = MetaWhatsAppCloudClient(app_id="app-123", session=session)

    with pytest.raises(MetaWhatsAppCloudError) as captured:
        client.subscribe_app(
            access_token="system-user-secret",
            waba_id="waba-123",
            override_callback_uri=(
                "https://app.agentive.com.br/webhook/meta/whatsapp"
            ),
            verify_token="verify-never-return",
        )

    assert "verify-never-return" not in str(captured.value)
    assert "[REDACTED]" in str(captured.value)


def test_subscribe_app_rejects_callback_not_confirmed_by_readback():
    session = _Session([
        _Response({"success": True}),
        _Response({
            "data": [
                {
                    "whatsapp_business_api_data": {"id": "app-123"},
                    "override_callback_uri": "https://outro.example/webhook",
                }
            ]
        }),
    ])
    client = MetaWhatsAppCloudClient(app_id="app-123", session=session)

    with pytest.raises(
        MetaWhatsAppCloudError,
        match="nao confirmou o callback alternativo",
    ):
        client.subscribe_app(
            access_token="system-user-secret",
            waba_id="waba-123",
            override_callback_uri=(
                "https://app.agentive.com.br/webhook/meta/whatsapp"
            ),
            verify_token="verify-never-return",
        )


def test_subscribe_app_rejects_unconfirmed_override_response():
    session = _Session([_Response({})])
    client = MetaWhatsAppCloudClient(app_id="app-123", session=session)

    with pytest.raises(
        MetaWhatsAppCloudError,
        match="nao confirmou a assinatura",
    ):
        client.subscribe_app(
            access_token="system-user-secret",
            waba_id="waba-123",
            override_callback_uri=(
                "https://app.agentive.com.br/webhook/meta/whatsapp"
            ),
            verify_token="verify-never-return",
        )

    assert len(session.requests) == 1


def test_get_business_profile_picture_uses_bearer_and_returns_safe_url():
    profile_picture_url = (
        "https://pps.whatsapp.net/v/t61.24694-24/profile.jpg?ccb=11-4"
    )
    session = _Session([
        _Response({"data": [{"profile_picture_url": profile_picture_url}]})
    ])
    client = MetaWhatsAppCloudClient(
        graph_api_version="v25.0",
        session=session,
    )

    result = client.get_business_profile_picture_url(
        access_token="tenant-secret",
        phone_number_id="123456",
    )

    assert result == profile_picture_url
    method, url, request = session.requests[0]
    assert method == "GET"
    assert url == (
        "https://graph.facebook.com/v25.0/"
        "123456/whatsapp_business_profile"
    )
    assert "tenant-secret" not in url
    assert request["headers"] == {
        "Authorization": "Bearer tenant-secret"
    }
    assert request["params"] == {"fields": "profile_picture_url"}
    assert "tenant-secret" not in str(request["params"])
    assert request["timeout"] == (3, 5)


@pytest.mark.parametrize(
    "profile_picture_url",
    [
        "http://pps.whatsapp.net/profile.jpg",
        "https://evil.example/profile.jpg",
        "https://pps.whatsapp.net.evil.example/profile.jpg",
        "https://user:password@pps.whatsapp.net/profile.jpg",
        "https://pps.whatsapp.net:444/profile.jpg",
        "https://pps.whatsapp.net/profile.jpg#fragment",
        "https://pps.whatsapp.net/profile.jpg\nX-Test: injected",
        "https://pps.whatsapp.net\\@evil.example/profile.jpg",
        "https://pps.whatsapp.net/profile.jpg?sig=tenant%2Dsecret",
        "https://pps.whatsapp.net/profile.jpg?sig=tenant%252Dsecret",
    ],
)
def test_get_business_profile_picture_rejects_unsafe_url(
    profile_picture_url,
):
    session = _Session([
        _Response({"data": [{"profile_picture_url": profile_picture_url}]})
    ])
    client = MetaWhatsAppCloudClient(session=session)

    assert client.get_business_profile_picture_url(
        access_token="tenant-secret",
        phone_number_id="123456",
    ) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": []},
        {"data": [None]},
        {"data": [{}, {}]},
    ],
)
def test_get_business_profile_picture_rejects_ambiguous_payload(payload):
    client = MetaWhatsAppCloudClient(
        session=_Session([_Response(payload)]),
    )

    assert client.get_business_profile_picture_url(
        access_token="tenant-secret",
        phone_number_id="123456",
    ) is None


def test_cloud_media_path_must_be_registered_for_same_company(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    foreign_path = media_root / "client_9" / "company_22" / "audio" / "foreign.mp3"
    foreign_path.parent.mkdir(parents=True)
    foreign_path.write_bytes(b"foreign-audio")
    monkeypatch.setattr(whatsapp_provider, "MEDIA_BASE_PATH", str(media_root))

    db = _MediaDB(row=None)
    with pytest.raises(Exception) as captured:
        whatsapp_provider._read_media_bytes(
            None,
            str(foreign_path),
            "Audio",
            db=db,
            company_id=7,
        )

    assert getattr(captured.value, "status_code", None) == 400
    assert db.params["company_id"] == 7


def test_cloud_media_path_reads_only_canonical_tenant_file(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    owned_path = media_root / "client_3" / "company_7" / "audio" / "owned.mp3"
    owned_path.parent.mkdir(parents=True)
    owned_path.write_bytes(b"owned-audio")
    monkeypatch.setattr(whatsapp_provider, "MEDIA_BASE_PATH", str(media_root))
    db = _MediaDB(
        row=SimpleNamespace(
            client_id=3,
            company_id=7,
            file_path=str(owned_path),
            file_size=owned_path.stat().st_size,
        )
    )

    loaded = whatsapp_provider._read_media_bytes(
        None,
        str(owned_path),
        "Audio",
        db=db,
        company_id=7,
    )

    assert loaded == b"owned-audio"


def test_cloud_media_path_rejects_registered_path_outside_tenant_root(
    tmp_path,
    monkeypatch,
):
    media_root = tmp_path / "media"
    outside_path = tmp_path / "outside.mp3"
    outside_path.write_bytes(b"outside")
    monkeypatch.setattr(whatsapp_provider, "MEDIA_BASE_PATH", str(media_root))
    db = _MediaDB(
        row=SimpleNamespace(
            client_id=3,
            company_id=7,
            file_path=str(outside_path),
            file_size=outside_path.stat().st_size,
        )
    )

    with pytest.raises(Exception) as captured:
        whatsapp_provider._read_media_bytes(
            None,
            str(outside_path),
            "Audio",
            db=db,
            company_id=7,
        )

    assert getattr(captured.value, "status_code", None) == 400


def test_validate_phone_number_requests_and_preserves_remote_status():
    phone = {
        "id": "phone-1",
        "display_phone_number": "+55 11 99999-9999",
        "platform_type": "CLOUD_API",
        "status": "DISCONNECTED",
    }
    session = _Session([
        _Response(phone),
        _Response({"data": [phone]}),
    ])
    client = MetaWhatsAppCloudClient(session=session)

    result = client.validate_phone_number(
        access_token="tenant-token",
        phone_number_id="phone-1",
        waba_id="waba-1",
    )

    assert result["status"] == "DISCONNECTED"
    assert result["platform_type"] == "CLOUD_API"
    assert len(session.requests) == 2
    for method, _url, request in session.requests:
        assert method == "GET"
        assert "status" in request["params"]["fields"].split(",")


def test_validate_phone_number_requires_membership_in_waba():
    session = _Session([
        _Response({"id": "phone-1", "display_phone_number": "+55 11 99999-9999"}),
        _Response({"data": [{"id": "phone-2"}]}),
    ])
    client = MetaWhatsAppCloudClient(session=session)

    with pytest.raises(MetaWhatsAppCloudError, match="nao pertence"):
        client.validate_phone_number(
            access_token="tenant-token",
            phone_number_id="phone-1",
            waba_id="waba-1",
        )

    assert session.requests[1][1].endswith("/waba-1/phone_numbers")
    assert session.requests[1][2]["headers"]["Authorization"] == "Bearer tenant-token"


def test_validate_business_assets_requires_waba_owner_match():
    session = _Session([
        _Response({"id": "phone-1"}),
        _Response({"data": [{"id": "phone-1"}]}),
        _Response({
            "id": "waba-1",
            "owner_business_info": {"id": "business-2"},
        }),
    ])
    client = MetaWhatsAppCloudClient(session=session)

    with pytest.raises(MetaWhatsAppCloudError, match="nao pertence"):
        client.validate_business_assets(
            access_token="tenant-token",
            business_id="business-1",
            waba_id="waba-1",
            phone_number_id="phone-1",
        )

    assert session.requests[2][1].endswith("/waba-1")
    assert session.requests[2][2]["params"] == {
        "fields": "id,owner_business,owner_business_info",
    }


def test_validate_business_assets_returns_confirmed_owner():
    session = _Session([
        _Response({"id": "phone-1"}),
        _Response({"data": [{"id": "phone-1"}]}),
        _Response({
            "id": "waba-1",
            "owner_business": {"id": "business-1"},
        }),
    ])
    client = MetaWhatsAppCloudClient(session=session)

    result = client.validate_business_assets(
        access_token="tenant-token",
        business_id="business-1",
        waba_id="waba-1",
        phone_number_id="phone-1",
    )

    assert result["business_id"] == "business-1"


def test_contact_accepts_existing_phone_number_contract():
    session = _Session([_Response({"messages": [{"id": "wamid.contact"}]})])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )

    client.send_contacts("5511888888888", [{
        "fullName": "Maria",
        "phoneNumber": "+55 11 97777-7777",
        "whatsappId": "5511977777777",
    }])

    payload = session.requests[0][2]["json"]
    assert payload["contacts"] == [{
        "name": {"formatted_name": "Maria", "first_name": "Maria"},
        "phones": [{"phone": "5511977777777", "type": "CELL"}],
    }]


def test_build_and_materialize_inbound_media_uses_private_meta_route(tmp_path):
    envelope = build_meta_inbound_envelope(
        {
            "id": "wamid/inbound",
            "from": "5511999999999",
            "timestamp": "1770000000",
            "type": "image",
            "image": {"id": "media-1", "mime_type": "image/jpeg", "caption": "Foto"},
        },
        contact_name="Cliente",
        phone_number_id="phone-1",
    )
    fake_client = SimpleNamespace(
        download_media=lambda _media_id: MetaMediaDownload(
            content=b"\xff\xd8\xfftest",
            mimetype="image/jpeg",
            filename="media-1.jpg",
        )
    )

    materialized = materialize_meta_inbound_media(
        envelope,
        client=fake_client,
        company_id=7,
        media_directory=str(tmp_path / "waha"),
    )

    media = materialized["payload"]["media"]
    assert media["url"].startswith(
        "/api/integrations/whatsapp-cloud/media/7/"
    )
    assert media["filesize"] == len(b"\xff\xd8\xfftest")
    assert (tmp_path / "waha" / "company_7" / media["url"].rsplit("/", 1)[-1]).read_bytes() == b"\xff\xd8\xfftest"
    assert "meta_media_id" not in materialized["payload"]


def test_build_inbound_contact_preserves_vcard_for_existing_worker():
    envelope = build_meta_inbound_envelope({
        "id": "wamid.contact.inbound",
        "from": "5511999999999",
        "timestamp": "1770000000",
        "type": "contacts",
        "contacts": [{
            "name": {"formatted_name": "Joao"},
            "phones": [{"wa_id": "5511888888888", "phone": "+55 11 88888-8888"}],
        }],
    })

    payload = envelope["payload"]
    assert payload["type"] == "vcard"
    assert "FN:Joao" in payload["_data"]["Message"]["contactMessage"]["vcard"]
    assert "waid=5511888888888" in payload["_data"]["Message"]["contactMessage"]["vcard"]


def test_list_message_templates_uses_opaque_cursor_and_filters_approved():
    session = _Session([
        _Response({
            "data": [
                {"id": "1", "name": "approved_one", "status": "APPROVED"},
                {"id": "2", "name": "pending", "status": "PENDING"},
            ],
            "paging": {
                "cursors": {"after": "opaque-cursor"},
                "next": "https://graph.facebook.com/do-not-follow?access_token=secret",
            },
        }),
        _Response({
            "data": [{"id": "3", "name": "approved_two", "status": "APPROVED"}],
        }),
    ])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        waba_id="waba-1",
        session=session,
    )

    templates = client.list_message_templates(status="APPROVED")

    assert [template["name"] for template in templates] == [
        "approved_one",
        "approved_two",
    ]
    assert session.requests[0][1].endswith("/waba-1/message_templates")
    assert session.requests[1][1] == session.requests[0][1]
    assert session.requests[1][2]["params"]["after"] == "opaque-cursor"
    assert "access_token" not in session.requests[1][1]


def test_create_message_template_posts_exact_payload_to_active_waba():
    session = _Session([
        _Response({"id": "template-1", "status": "PENDING", "category": "UTILITY"}),
    ])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        waba_id="waba-1",
        session=session,
    )
    payload = {
        "name": "lembrete_consulta",
        "category": "UTILITY",
        "language": "pt_BR",
        "parameter_format": "NAMED",
        "components": [
            {
                "type": "BODY",
                "text": "Olá {{nome}}",
                "example": {
                    "body_text_named_params": [
                        {"param_name": "nome", "example": "Maria"},
                    ],
                },
            },
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Confirmar"},
                    {
                        "type": "URL",
                        "text": "Detalhes",
                        "url": "https://example.com/{{codigo}}",
                        "example": ["ABC-123"],
                    },
                ],
            },
        ],
    }

    result = client.create_message_template(payload)

    assert result["status"] == "PENDING"
    method, url, request = session.requests[0]
    assert method == "POST"
    assert url.endswith("/waba-1/message_templates")
    assert request["json"] == payload
    assert request["headers"] == {"Authorization": "Bearer tenant-token"}


def test_upload_template_sample_uses_resumable_session_and_oauth_raw_upload():
    upload_id = "upload:opaque-session=?sig=signed+value"
    opaque_handle = "4::opaque/sample+handle=="
    session = _Session([
        _Response({"id": upload_id}),
        _Response({"h": opaque_handle}),
    ])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        app_id="app-123",
        session=session,
    )

    handle = client.upload_template_sample(
        b"\x89PNG\r\n\x1a\ncontent",
        "image/png",
        "amostra.png",
    )

    assert handle == opaque_handle
    first_method, first_url, first_request = session.requests[0]
    assert first_method == "POST"
    assert first_url.endswith("/app-123/uploads")
    assert first_request["params"] == {
        "file_name": "amostra.png",
        "file_length": 15,
        "file_type": "image/png",
    }
    second_method, second_url, second_request = session.requests[1]
    assert second_method == "POST"
    assert second_url.endswith(f"/{upload_id}")
    assert second_request["headers"] == {
        "file_offset": "0",
        "Content-Type": "image/png",
        "Authorization": "OAuth tenant-token",
    }
    assert second_request["data"] == b"\x89PNG\r\n\x1a\ncontent"


@pytest.mark.parametrize(
    "upload_id",
    [
        "not-an-upload",
        "upload:contains/slash",
        "upload:abc%2Fdef",
        "upload:contains#fragment",
        "upload:contains whitespace",
    ],
)
def test_upload_template_sample_rejects_unsafe_upload_session_id(upload_id):
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        app_id="app-123",
        session=_Session([_Response({"id": upload_id})]),
    )

    with pytest.raises(MetaWhatsAppCloudError, match="sessao de upload"):
        client.upload_template_sample(b"content", "image/png", "sample.png")


@pytest.mark.parametrize(
    "handle",
    ["", "4::bad\nhandle", "4::bad\x00handle", "x" * 4097],
)
def test_upload_template_sample_rejects_invalid_opaque_handle(handle):
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        app_id="app-123",
        session=_Session([
            _Response({"id": "upload:opaque-session=?sig=signed"}),
            _Response({"h": handle}),
        ]),
    )

    with pytest.raises(MetaWhatsAppCloudError, match="identificador de amostra"):
        client.upload_template_sample(b"content", "image/png", "sample.png")


@pytest.mark.parametrize(
    ("content", "mimetype", "expects_voice"),
    [
        (b"OggS" + (b"x" * 16) + b"OpusHead", "audio/ogg", True),
        (b"OggS-vorbis", "audio/ogg", False),
        (b"\x1a\x45\xdf\xa3-webm", "audio/webm", False),
    ],
)
def test_send_audio_marks_voice_only_for_ogg(content, mimetype, expects_voice):
    session = _Session([
        _Response({"id": "media-1"}),
        _Response({"messages": [{"id": "wamid.audio"}]}),
    ])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )

    client.send_audio(
        "5511999999999",
        content,
        mimetype,
        filename="voice",
        voice=True,
    )

    message_payload = session.requests[1][2]["json"]
    assert message_payload["type"] == "audio"
    assert (message_payload["audio"].get("voice") is True) is expects_voice


def test_send_document_uploads_private_bytes_then_sends_filename_and_caption():
    session = _Session([
        _Response({"id": "media-document"}),
        _Response({"messages": [{"id": "wamid.document"}]}),
    ])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )

    result = client.send_document(
        "5511999999999",
        b"%PDF-document",
        "application/pdf",
        filename="proposta.pdf",
        caption="Proposta",
    )

    assert result["id"] == "wamid.document"
    upload = session.requests[0][2]
    assert upload["files"]["file"] == (
        "proposta.pdf",
        b"%PDF-document",
        "application/pdf",
    )
    message_payload = session.requests[1][2]["json"]
    assert message_payload["document"] == {
        "id": "media-document",
        "caption": "Proposta",
        "filename": "proposta.pdf",
    }


def test_media_window_is_rechecked_after_upload_and_before_message_request():
    session = _Session([_Response({"id": "uploaded-before-expiry"})])
    client = MetaWhatsAppCloudClient(
        access_token="tenant-token",
        phone_number_id="phone-1",
        session=session,
    )
    checks = []

    with pytest.raises(
        MetaWhatsAppCloudError,
        match="authorization denied",
    ):
        client.send_document(
            "5511999999999",
            b"%PDF-document",
            "application/pdf",
            filename="proposta.pdf",
            before_provider_request=lambda: checks.append(len(session.requests)) or False,
        )

    assert checks == [1]
    assert len(session.requests) == 1
    assert session.requests[0][1].endswith("/phone-1/media")


def test_provider_send_text_uses_cloud_without_waha_fallback(monkeypatch):
    sent = []
    persisted = []
    monkeypatch.setattr(
        whatsapp_provider,
        "_locked_company_remote_operation",
        _passthrough_company_operation,
    )
    monkeypatch.setattr(
        WhatsAppConfig,
        "from_company",
        classmethod(lambda cls, company_id, db=None: WhatsAppConfig(
            "meta_cloud",
            access_token="tenant-token",
            phone_number_id="phone-1",
            waba_id="waba-1",
            graph_api_version="v25.0",
        )),
    )

    class _Client:
        def send_text(self, phone, message, reply_to=None):
            sent.append((phone, message, reply_to))
            return {"id": "wamid.out", "provider": "meta_cloud"}

    monkeypatch.setattr(whatsapp_provider, "_meta_client", lambda _config: _Client())
    monkeypatch.setattr(
        whatsapp_provider,
        "_persist_successful_meta_send",
        lambda *args, **kwargs: persisted.append((args, kwargs)),
    )
    monkeypatch.setattr(
        whatsapp_provider,
        "get_waha_client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("WAHA nao pode ser fallback")),
    )

    result = whatsapp_provider.send_text(
        company_id=7,
        phone="5511999999999",
        message="Ola",
        db=SimpleNamespace(),
        reply_to="wamid.previous",
    )

    assert result["provider"] == "meta_cloud"
    assert sent == [("5511999999999", "Ola", "wamid.previous")]
    assert len(persisted) == 1


def test_meta_persistence_never_claims_an_unrelated_pending_bubble(monkeypatch):
    persisted = []

    class _DB:
        def execute(self, *_args, **_kwargs):
            raise AssertionError(
                "persistencia Meta nao pode procurar a bolha pending mais recente"
            )

    monkeypatch.setattr(
        whatsapp_provider,
        "_persist_waha_message",
        lambda *args, **kwargs: persisted.append((args, kwargs)),
    )

    whatsapp_provider._persist_successful_meta_send(
        _DB(),
        7,
        "5511999999999",
        "text",
        {"id": "wamid.concurrent", "provider": "meta_cloud"},
        content="Mensagem do fluxo",
    )

    assert len(persisted) == 1
    assert persisted[0][0][5] == "wamid.concurrent"
