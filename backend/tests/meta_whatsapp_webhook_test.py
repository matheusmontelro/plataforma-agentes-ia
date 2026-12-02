import asyncio
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("CLIENT_TOKEN", "test-client-token")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-webhook-test.db")

from backend.routes import meta_whatsapp_webhook
from backend.routes.meta_whatsapp_webhook import MetaTenant


class _Result:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class _Request:
    def __init__(self, body, signature, *, content_length=None, chunks=None):
        self._body = body
        self.headers = {"X-Hub-Signature-256": signature}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self._chunks = chunks

    async def body(self):
        return self._body

    async def stream(self):
        if self._chunks is not None:
            for chunk in self._chunks:
                yield chunk
            return
        yield self._body


def _signature(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _message_payload(phone_number_id="phone-1", message_id="wamid.inbound"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba-1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": phone_number_id},
                    "contacts": [{
                        "wa_id": "5511999999999",
                        "profile": {"name": "Cliente"},
                    }],
                    "messages": [{
                        "id": message_id,
                        "from": "5511999999999",
                        "timestamp": "1770000000",
                        "type": "text",
                        "text": {"body": "Ola"},
                    }],
                },
            }],
        }],
    }


def test_signature_validation_is_constant_contract():
    body = b'{"object":"whatsapp_business_account"}'
    valid = _signature("app-secret", body)

    assert meta_whatsapp_webhook.verify_meta_signature(body, valid, "app-secret") is True
    assert meta_whatsapp_webhook.verify_meta_signature(body + b" ", valid, "app-secret") is False
    assert meta_whatsapp_webhook.verify_meta_signature(body, "sha256=xyz", "app-secret") is False


def test_invalid_signature_stops_before_json_and_database(monkeypatch):
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", "app-secret")

    class _DB:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("DB nao pode ser tocado antes do HMAC")

    with pytest.raises(HTTPException) as captured:
        asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(
            _Request(json.dumps(_message_payload()).encode(), "sha256=" + "0" * 64),
            db=_DB(),
        ))

    assert captured.value.status_code == 401


def test_oversized_webhook_is_rejected_before_hmac_or_database(monkeypatch):
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setenv("META_WHATSAPP_MAX_WEBHOOK_BYTES", str(64 * 1024))

    class _DB:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("DB nao pode ser tocado por corpo oversized")

    request = _Request(
        b"",
        "sha256=" + "0" * 64,
        chunks=[b"a" * (32 * 1024), b"b" * (32 * 1024 + 1)],
    )
    with pytest.raises(HTTPException) as captured:
        asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(request, db=_DB()))

    assert captured.value.status_code == 413


def test_content_length_limit_rejects_without_consuming_stream(monkeypatch):
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setenv("META_WHATSAPP_MAX_WEBHOOK_BYTES", str(64 * 1024))
    class _NeverStreamRequest(_Request):
        async def stream(self):
            raise AssertionError("stream nao deve ser consumido")
            yield b""  # pragma: no cover

    request = _NeverStreamRequest(
        b"",
        "sha256=" + "0" * 64,
        content_length=64 * 1024 + 1,
    )

    with pytest.raises(HTTPException) as captured:
        asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(request, db=SimpleNamespace()))

    assert captured.value.status_code == 413


def test_valid_message_is_routed_by_phone_id_to_existing_queue(monkeypatch):
    secret = "app-secret"
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", secret)
    body = json.dumps(_message_payload(), separators=(",", ":")).encode()
    queued = []
    audits = []
    recorded_windows = []

    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_resolve_meta_tenant",
        lambda _db, phone_number_id: (
            MetaTenant(company_id=7, phone_number_id="phone-1")
            if phone_number_id == "phone-1"
            else None
        ),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (41, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_record_meta_customer_window",
        lambda *_args, **kwargs: recorded_windows.append(kwargs),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "get_company_operational_epoch",
        lambda _db, company_id: 9 if company_id == 7 else 0,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_audit_status",
        lambda *args, **kwargs: audits.append((args, kwargs)),
    )

    from backend.worker import process_message_waha

    monkeypatch.setattr(
        process_message_waha.process_incoming_waha_message,
        "apply_async",
        lambda *, args, queue: (
            queued.append({"args": args, "queue": queue})
            or SimpleNamespace(id="task-meta-1")
        ),
    )

    result = asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(
        _Request(body, _signature(secret, body)),
        db=SimpleNamespace(),
    ))

    assert result == {
        "status": "accepted",
        "queued": 1,
        "completed": 0,
        "ignored": 0,
        "duplicate": 0,
    }
    assert queued[0]["queue"] == "waha_messages_queue"
    task_data = queued[0]["args"][0]
    assert task_data["provider"] == "meta_cloud"
    assert task_data["company_id"] == 7
    assert task_data["phone_number_id"] == "phone-1"
    assert datetime.fromisoformat(task_data["server_received_at"]).tzinfo is not None
    assert task_data["operational_epoch"] == 9
    assert task_data["payload"]["provider"] == "meta_cloud"
    assert task_data["payload"]["payload"]["type"] == "chat"
    assert task_data["payload"]["payload"]["body"] == "Ola"
    assert recorded_windows[0]["contact_phone"] == "5511999999999"
    assert recorded_windows[0]["tenant"].phone_number_id == "phone-1"
    assert "app-secret" not in json.dumps(task_data)
    assert audits[-1][0][2] == "queued"


def test_future_meta_timestamp_is_clamped_once_to_server_received_at():
    from backend.worker.process_message_waha import _meta_provider_timestamp

    received_at = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    provider_future = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)

    persisted = _meta_provider_timestamp(
        str(int(provider_future.timestamp())),
        "meta_cloud",
        server_received_at=received_at.isoformat(),
    )

    assert persisted == received_at


class _WindowDB:
    def __init__(self):
        self.events = []
        self.window = None

    def execute(self, query, params=None):
        sql = " ".join(str(query).split())
        values = params or {}
        self.events.append(("sql", sql, values))
        if "INSERT INTO meta_whatsapp_customer_windows" in sql:
            if self.window is None or (
                self.window["message_id"] != values["message_id"]
                and values["customer_message_at"] > self.window["timestamp"]
            ):
                self.window = {
                    "message_id": values["message_id"],
                    "timestamp": values["customer_message_at"],
                }
        return _Result()

    def commit(self):
        self.events.append(("commit",))

    def rollback(self):
        self.events.append(("rollback",))


def test_customer_window_upsert_clamps_future_and_is_monotonic():
    db = _WindowDB()
    received_at = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    tenant = MetaTenant(company_id=7, phone_number_id="phone-1")

    stored_at = meta_whatsapp_webhook._record_meta_customer_window(
        db,
        tenant=tenant,
        contact_phone="5511999999999",
        message_id="wamid.future",
        provider_timestamp=str(int((received_at.replace(day=7)).timestamp())),
        server_received_at=received_at,
    )

    sql_event = db.events[0]
    assert stored_at == received_at
    assert "IS DISTINCT FROM EXCLUDED.last_customer_message_id" in sql_event[1]
    assert "EXCLUDED.last_customer_message_at >" in sql_event[1]
    assert sql_event[2] == {
        "company_id": 7,
        "phone_number_id": "phone-1",
        "contact_phone": "5511999999999",
        "message_id": "wamid.future",
        "customer_message_at": received_at,
    }
    assert db.events[-1] == ("commit",)


def test_customer_window_replay_same_future_wamid_cannot_slide_expiry():
    db = _WindowDB()
    first_received_at = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    retry_received_at = first_received_at.replace(hour=13)
    provider_future = first_received_at.replace(day=7)
    tenant = MetaTenant(company_id=7, phone_number_id="phone-1")

    first = meta_whatsapp_webhook._record_meta_customer_window(
        db,
        tenant=tenant,
        contact_phone="5511999999999",
        message_id="wamid.same-future",
        provider_timestamp=str(int(provider_future.timestamp())),
        server_received_at=first_received_at,
    )
    retry = meta_whatsapp_webhook._record_meta_customer_window(
        db,
        tenant=tenant,
        contact_phone="5511999999999",
        message_id="wamid.same-future",
        provider_timestamp=str(int(provider_future.timestamp())),
        server_received_at=retry_received_at,
    )

    sql_events = [event for event in db.events if event[0] == "sql"]
    assert first == first_received_at
    assert retry == retry_received_at
    assert sql_events[0][2]["message_id"] == sql_events[1][2]["message_id"]
    assert "IS DISTINCT FROM EXCLUDED.last_customer_message_id" in sql_events[1][1]
    assert db.window == {
        "message_id": "wamid.same-future",
        "timestamp": first_received_at,
    }


def test_customer_window_survives_later_queue_failure(monkeypatch):
    db = _WindowDB()
    events = db.events
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (91, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "get_company_operational_epoch",
        lambda *_args, **_kwargs: 5,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_audit_status",
        lambda *_args, **_kwargs: None,
    )
    from backend.worker import process_message_waha

    def fail_queue(**_kwargs):
        events.append(("queue-failed",))
        raise RuntimeError("fila indisponível")

    monkeypatch.setattr(
        process_message_waha.process_incoming_waha_message,
        "apply_async",
        fail_queue,
    )

    with pytest.raises(HTTPException) as captured:
        meta_whatsapp_webhook._queue_message(
            db,
            tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
            message={
                "id": "wamid.queue-failure",
                "from": "5511999999999",
                "timestamp": "1770000000",
                "type": "text",
                "text": {"body": "Olá"},
            },
            contacts=[],
        )

    assert captured.value.status_code == 503
    commit_position = events.index(("commit",))
    assert commit_position < events.index(("queue-failed",))


def test_unmapped_phone_number_never_reuses_another_tenant(monkeypatch):
    secret = "app-secret"
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", secret)
    body = json.dumps(_message_payload(phone_number_id="unknown-phone")).encode()
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_resolve_meta_tenant",
        lambda _db, _phone_number_id: None,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_queue_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("evento sem mapeamento nao pode entrar na fila")
        ),
    )

    result = asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(
        _Request(body, _signature(secret, body)),
        db=SimpleNamespace(),
    ))

    assert result["ignored"] == 1
    assert result["queued"] == 0


def test_expired_tenant_transition_commits_before_event_is_ignored(
    monkeypatch,
):
    secret = "app-secret"
    monkeypatch.setenv("META_WHATSAPP_APP_SECRET", secret)
    body = json.dumps(_message_payload()).encode()
    operations = []

    class _DB:
        def execute(self, query, params):
            operations.append(("resolve", str(query), params))
            return _Result(rows=[SimpleNamespace(
                company_id=7,
                phone_number_id="phone-1",
            )])

        def commit(self):
            operations.append(("commit",))

    def expire_if_needed(_db, company_id):
        operations.append(("expire", company_id))
        return True

    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "expire_company_whatsapp_cloud_integration_if_needed",
        expire_if_needed,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_queue_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("tenant expirado nao pode chegar na fila")
        ),
    )

    result = asyncio.run(meta_whatsapp_webhook.receive_meta_webhook(
        _Request(body, _signature(secret, body)),
        db=_DB(),
    ))

    assert result["ignored"] == 1
    assert result["queued"] == 0
    assert [operation[0] for operation in operations] == [
        "resolve",
        "expire",
        "commit",
    ]


def test_resolved_tenant_is_rechecked_with_valid_token_filter(monkeypatch):
    queries = []
    row = SimpleNamespace(company_id=7, phone_number_id="phone-1")

    class _DB:
        def execute(self, query, params):
            queries.append((" ".join(str(query).split()), params))
            return _Result(rows=[row])

        def commit(self):
            raise AssertionError("tenant valido nao exige commit antecipado")

    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "expire_company_whatsapp_cloud_integration_if_needed",
        lambda _db, company_id: company_id != 7,
    )

    tenant = meta_whatsapp_webhook._resolve_meta_tenant(_DB(), "phone-1")

    assert tenant == MetaTenant(company_id=7, phone_number_id="phone-1")
    assert len(queries) == 2
    assert "token_expires_at > NOW()" not in queries[0][0]
    assert "token_expires_at > NOW()" in queries[1][0]


def test_persistent_dedupe_locks_company_event_and_message():
    executions = []

    class _DB:
        def execute(self, query, params):
            sql = " ".join(str(query).split())
            executions.append((sql, params))
            if "pg_advisory_xact_lock" in sql:
                return _Result()
            if "FROM webhook_audit" in sql:
                return _Result(row=SimpleNamespace(id=91))
            raise AssertionError(f"insert nao esperado: {sql}")

        def rollback(self):
            executions.append(("ROLLBACK", {}))

    audit_id, duplicate_id = meta_whatsapp_webhook._create_meta_audit_once(
        _DB(),
        tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
        message_id="wamid.same",
        message_type="meta:message",
        phone="5511999999999",
        payload={"provider": "meta_cloud"},
    )

    assert audit_id is None
    assert duplicate_id == 91
    assert executions[0][1]["dedupe_key"] == "meta:7:meta:message:wamid.same"
    assert "status NOT IN ('queue_failed', 'failed')" in executions[1][0]
    assert executions[-1][0] == "ROLLBACK"


def test_delivery_status_publishes_meta_cloud_provider(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (55, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_message_delivery_status",
        lambda **kwargs: captured.update(kwargs) or {"status": kwargs["status"]},
    )
    monkeypatch.setattr(meta_whatsapp_webhook, "update_audit_status", lambda *_args, **_kwargs: None)

    result = meta_whatsapp_webhook._handle_status(
        SimpleNamespace(),
        tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
        status_event={
            "id": "wamid.out",
            "status": "delivered",
            "recipient_id": "5511999999999",
        },
    )

    assert result == "completed"
    assert captured["company_id"] == 7
    assert captured["provider_message_id"] == "wamid.out"
    assert captured["provider"] == "meta_cloud"


def test_delivery_status_before_local_commit_returns_503_then_reconciles_once(
    monkeypatch,
):
    audit_attempts = iter([(55, None), (56, None), (None, 56)])
    delivery_results = iter([None, {"status": "delivered"}])
    audit_updates = []
    delivery_calls = []
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: next(audit_attempts),
    )

    def update_delivery(**kwargs):
        delivery_calls.append(kwargs)
        return next(delivery_results)

    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_message_delivery_status",
        update_delivery,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_audit_status",
        lambda *args, **kwargs: audit_updates.append((args, kwargs)),
    )
    event = {
        "id": "wamid.early-status",
        "status": "delivered",
        "recipient_id": "5511999999999",
    }
    tenant = MetaTenant(company_id=7, phone_number_id="phone-1")

    with pytest.raises(HTTPException) as retry_response:
        meta_whatsapp_webhook._handle_status(
            SimpleNamespace(),
            tenant=tenant,
            status_event=event,
        )

    assert retry_response.value.status_code == 503
    assert retry_response.value.headers == {"Retry-After": "2"}
    assert audit_updates[-1][0][2] == "failed"
    assert audit_updates[-1][1]["error"] == "Status sem mensagem local"

    assert meta_whatsapp_webhook._handle_status(
        SimpleNamespace(),
        tenant=tenant,
        status_event=event,
    ) == "completed"
    assert audit_updates[-1][0][2] == "completed"

    assert meta_whatsapp_webhook._handle_status(
        SimpleNamespace(),
        tenant=tenant,
        status_event=event,
    ) == "duplicate"
    assert len(delivery_calls) == 2


def test_meta_document_is_queued_for_authenticated_media_materialization(monkeypatch):
    queued = []
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (78, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_record_meta_customer_window",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_audit_status",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "get_company_operational_epoch",
        lambda _db, _company_id: 12,
    )
    from backend.worker import process_message_waha

    monkeypatch.setattr(
        process_message_waha.process_incoming_waha_message,
        "apply_async",
        lambda *, args, queue: (
            queued.append((args, queue)) or SimpleNamespace(id="task-document")
        ),
    )

    result = meta_whatsapp_webhook._queue_message(
        SimpleNamespace(),
        tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
        message={
            "id": "wamid.document",
            "from": "5511999999999",
            "timestamp": "1788300000",
            "type": "document",
            "document": {
                "id": "media-document-1",
                "filename": "proposta.pdf",
                "mime_type": "application/pdf",
                "caption": "Proposta",
            },
        },
        contacts=[],
    )

    assert result == "queued"
    assert "document" in meta_whatsapp_webhook.SUPPORTED_MESSAGE_TYPES
    task_data = queued[0][0][0]
    assert queued[0][1] == "waha_messages_queue"
    assert task_data["payload"]["payload"]["type"] == "document"
    assert task_data["payload"]["payload"]["meta_media_id"] == "media-document-1"
    assert task_data["payload"]["payload"]["meta_media_filename"] == "proposta.pdf"


@pytest.mark.parametrize("message_type", ["sticker"])
def test_unrendered_meta_media_types_are_explicitly_ignored_without_queue(
    monkeypatch,
    message_type,
):
    audit_updates = []
    recorded_windows = []
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (77, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_record_meta_customer_window",
        lambda *_args, **kwargs: recorded_windows.append(kwargs),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_audit_status",
        lambda *args, **kwargs: audit_updates.append((args, kwargs)),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "build_meta_inbound_envelope",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("tipo sem UI nao pode ser enfileirado")
        ),
    )

    result = meta_whatsapp_webhook._queue_message(
        SimpleNamespace(),
        tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
        message={
            "id": f"wamid.{message_type}",
            "from": "5511999999999",
            "type": message_type,
            message_type: {"id": "media-1"},
        },
        contacts=[],
    )

    assert result == "ignored"
    assert message_type not in meta_whatsapp_webhook.SUPPORTED_MESSAGE_TYPES
    assert message_type in meta_whatsapp_webhook.EXPLICITLY_UNSUPPORTED_MESSAGE_TYPES
    assert audit_updates[-1][0][2] == "ignored"
    assert audit_updates[-1][1]["error"] == (
        f"Tipo Meta explicitamente nao suportado no chat: {message_type}"
    )
    assert recorded_windows[0]["contact_phone"] == "5511999999999"


def test_reaction_update_publishes_meta_cloud_provider(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "_create_meta_audit_once",
        lambda *_args, **_kwargs: (56, None),
    )
    monkeypatch.setattr(
        meta_whatsapp_webhook,
        "update_message_reactions",
        lambda **kwargs: captured.update(kwargs) or {"reactions": []},
    )
    monkeypatch.setattr(meta_whatsapp_webhook, "update_audit_status", lambda *_args, **_kwargs: None)

    result = meta_whatsapp_webhook._handle_reaction(
        SimpleNamespace(),
        tenant=MetaTenant(company_id=7, phone_number_id="phone-1"),
        message={
            "id": "wamid.reaction",
            "from": "5511999999999",
            "timestamp": "1770000000",
            "type": "reaction",
            "reaction": {"message_id": "wamid.target", "emoji": "👍"},
        },
    )

    assert result == "completed"
    assert captured["provider_message_id"] == "wamid.target"
    assert captured["provider"] == "meta_cloud"


def test_verification_uses_dedicated_webhook_verify_token(monkeypatch):
    monkeypatch.setenv("META_WHATSAPP_WEBHOOK_VERIFY_TOKEN", "verify-token")

    response = asyncio.run(meta_whatsapp_webhook.verify_meta_webhook(
        hub_mode="subscribe",
        hub_verify_token="verify-token",
        hub_challenge="123456",
    ))

    assert response.body == b"123456"
