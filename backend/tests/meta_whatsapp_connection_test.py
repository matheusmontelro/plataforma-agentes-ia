import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import ValidationError


os.environ.setdefault("DATABASE_URL", "postgresql://localhost/agentive_test")
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault(
    "JWT_SECRET_KEY",
    "test-secret-key-with-at-least-32-characters",
)

from backend.models import Client, Company, WhatsAppCloudIntegration
from backend.routes import meta_whatsapp_integration as routes
from backend.services import meta_whatsapp_connection_service as service


BUSINESS_ID = "12345678901"
WABA_ID = "22345678901"
PHONE_NUMBER_ID = "32345678901"


class _Query:
    def __init__(self, first_value=None):
        self.first_value = first_value

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.first_value


class _FakeDB:
    def __init__(
        self,
        *,
        duplicate=None,
        fail_commit=False,
        fail_commit_at=None,
    ):
        self.duplicate = duplicate
        self.fail_commit = fail_commit
        self.fail_commit_at = fail_commit_at
        self.added = []
        self.deleted = []
        self.commits = 0
        self.rollbacks = 0
        self.flushes = 0
        self.refreshed = []
        self.info = {}

    def query(self, _model):
        return _Query(self.duplicate)

    def add(self, value):
        self.added.append(value)

    def delete(self, value):
        self.deleted.append(value)

    def commit(self):
        self.commits += 1
        if self.fail_commit or self.commits == self.fail_commit_at:
            raise RuntimeError("commit failed")

    def rollback(self):
        self.rollbacks += 1

    def flush(self):
        self.flushes += 1

    def refresh(self, value):
        self.refreshed.append(value)


class _HappyClient:
    def __init__(self):
        self.calls = []
        self.registered = False

    def exchange_code(self, **kwargs):
        self.calls.append(("exchange", kwargs))
        return {"access_token": "EA-company-secret", "expires_in": 3600}

    def validate_business_assets(self, **kwargs):
        self.calls.append(("validate", kwargs))
        return {
            "business_id": BUSINESS_ID,
            "waba_id": WABA_ID,
            "phone_number_id": PHONE_NUMBER_ID,
            "display_phone_number": "+55 11 99999-0000",
            "verified_name": "Empresa Oficial",
            "platform_type": "CLOUD_API" if self.registered else "NOT_APPLICABLE",
            "status": "CONNECTED" if self.registered else "DISCONNECTED",
        }

    def subscribe_app(self, **kwargs):
        self.calls.append(("subscribe", kwargs))
        return {"success": True}

    def register_phone_number(self, **kwargs):
        self.calls.append(("register", kwargs))
        self.registered = True
        return {"success": True}


class _DirectClient(_HappyClient):
    def debug_access_token(self, access_token):
        self.calls.append(("debug", {"access_token": access_token}))
        return {
            "data": {
                "app_id": "98765432100",
                "type": "SYSTEM_USER",
                "is_valid": True,
                "expires_at": 0,
                "data_access_expires_at": 0,
                "scopes": [
                    "whatsapp_business_management",
                    "whatsapp_business_messaging",
                ],
            }
        }

    def validate_business_assets(self, **kwargs):
        assets = super().validate_business_assets(**kwargs)
        return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

    def exchange_code(self, **_kwargs):
        raise AssertionError("conexão direta não deve trocar OAuth code")

    def register_phone_number(self, **_kwargs):
        raise AssertionError("conexão direta não deve registrar o número")


def _set_global_configuration(monkeypatch):
    values = {
        "META_WHATSAPP_APP_ID": "98765432100",
        "META_WHATSAPP_APP_SECRET": "app-secret-never-return",
        "META_WHATSAPP_GRAPH_API_VERSION": "v25.0",
        "META_WHATSAPP_CONFIGURATION_ID": "45678901234",
        "META_WHATSAPP_WEBHOOK_VERIFY_TOKEN": "verify-never-return",
        "META_WHATSAPP_CALLBACK_URL": (
            "https://app.example.com/webhook/meta/whatsapp"
        ),
        "META_WHATSAPP_CREDENTIALS_KEY": (
            Fernet.generate_key().decode("ascii")
        ),
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        service,
        "_generate_registration_pin",
        lambda: "123456",
        raising=False,
    )
    return values


def _owner(company_id=7):
    return Client(
        id=1,
        email="owner@example.com",
        company_id=company_id,
        ownership_company_id=company_id,
    )


def _company(company_id=7, *, waha_enabled=True):
    return Company(
        id=company_id,
        name="Empresa",
        cnpj="12345678901234",
        operational_status="active",
        waha_enabled=waha_enabled,
    )


def _integration(*, status="active", previous_waha_enabled=True):
    return WhatsAppCloudIntegration(
        id=10,
        company_id=7,
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        display_phone_number="+55 11 99999-0000",
        verified_name="Empresa Oficial",
        access_token_encrypted="ciphertext",
        status=status,
        webhook_subscription_status="subscribed",
        integration_metadata={
            "coexistence": False,
            "previous_waha_enabled": previous_waha_enabled,
        },
    )


def _isolate_db_helpers(monkeypatch, *, existing=None, company=None):
    monkeypatch.setattr(
        service,
        "lock_company_whatsapp_cloud_configuration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        service,
        "get_company_whatsapp_cloud_integration",
        lambda _db, _company_id: (
            existing
            if existing is not None
            else (_db.added[-1] if _db.added else None)
        ),
    )
    if company is not None:
        monkeypatch.setattr(
            service,
            "_locked_operational_company",
            lambda _db, _company_id: company,
        )


def test_complete_encrypts_secrets_and_preserves_existing_waha_after_success(
    monkeypatch,
):
    config = _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    generated_pins = []
    observed_checkpoint = []

    def _generate_registration_pin():
        generated_pins.append("123456")
        return "123456"

    monkeypatch.setattr(
        service,
        "_generate_registration_pin",
        _generate_registration_pin,
    )

    class _CheckpointAwareClient(_HappyClient):
        def subscribe_app(self, **kwargs):
            checkpoint = db.added[0]
            observed_checkpoint.append(
                {
                    "commits": db.commits,
                    "status": checkpoint.status,
                    "waha_enabled": company.waha_enabled,
                    "has_encrypted_pin": bool(
                        checkpoint.registration_pin_encrypted
                    ),
                    "pin_is_encrypted": (
                        checkpoint.registration_pin_encrypted != "123456"
                    ),
                    "decrypted_pin": service.decrypt_registration_pin(
                        checkpoint.registration_pin_encrypted
                    ),
                }
            )
            return super().subscribe_app(**kwargs)

    client = _CheckpointAwareClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)
    fixed_now = datetime(2026, 8, 31, 20, 30, tzinfo=timezone.utc)

    integration = service.complete_company_whatsapp_cloud_connection(
        db,
        7,
        code="single-use-code",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        coexistence=False,
        client=client,
        now=fixed_now,
    )

    assert db.added == [integration]
    assert company.waha_enabled is True
    assert integration.status == "active"
    assert integration.webhook_subscription_status == "subscribed"
    assert integration.integration_metadata["coexistence"] is False
    assert integration.integration_metadata["previous_waha_enabled"] is True
    assert integration.integration_metadata["onboarding_phase"] == (
        "remote_configured"
    )
    assert integration.integration_metadata["subscription_confirmed"] is True
    assert integration.integration_metadata["registration_required"] is True
    assert integration.integration_metadata[
        "registration_credential_source"
    ] == service.META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
    assert integration.integration_metadata["registration_confirmed"] is True
    assert db.commits == 1
    assert "EA-company-secret" not in integration.access_token_encrypted
    assert integration.registration_pin_encrypted is None
    assert service.decrypt_access_token(
        integration.access_token_encrypted
    ) == "EA-company-secret"
    assert integration.token_expires_at == fixed_now + timedelta(hours=1)
    assert generated_pins == ["123456"]
    assert observed_checkpoint == [
        {
            "commits": 1,
            "status": "pending",
            "waha_enabled": True,
            "has_encrypted_pin": True,
            "pin_is_encrypted": True,
            "decrypted_pin": "123456",
        }
    ]
    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
        "subscribe",
        "register",
        "validate",
    ]
    assert client.calls[2][1]["override_callback_uri"] == (
        config["META_WHATSAPP_CALLBACK_URL"]
    )
    assert client.calls[2][1]["verify_token"] == (
        config["META_WHATSAPP_WEBHOOK_VERIFY_TOKEN"]
    )
    assert client.calls[0][1] == {
        "code": "single-use-code",
        "redirect_uri": "",
    }
    assert next(
        payload for name, payload in client.calls if name == "register"
    )["pin"] == "123456"


def test_complete_failure_never_disables_existing_waha(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _FailingClient(_HappyClient):
        def subscribe_app(self, **kwargs):
            self.calls.append(("subscribe", kwargs))
            raise RuntimeError("access_token=EA-company-secret")

    with pytest.raises(
        service.MetaWhatsAppProviderError,
        match="não conseguiu concluir",
    ) as exc_info:
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=False,
            client=_FailingClient(),
        )

    assert company.waha_enabled is True
    assert len(db.added) == 1
    assert db.added[0].status == "pending"
    assert db.added[0].webhook_subscription_status == "pending"
    assert db.commits == 1
    assert "EA-company-secret" not in str(exc_info.value)


def test_complete_rejects_reonboarding_while_cloud_is_active(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    existing = _integration(status="active")
    client = _HappyClient()
    _isolate_db_helpers(
        monkeypatch,
        existing=existing,
        company=company,
    )

    with pytest.raises(
        service.MetaWhatsAppConflictError,
        match="já está ativa",
    ):
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=False,
            client=client,
        )

    assert client.calls == []
    assert db.commits == 0
    assert company.waha_enabled is False
    assert existing.status == "active"
    assert existing.webhook_subscription_status == "subscribed"


def test_complete_rejects_concurrent_reonboarding_while_checkpoint_is_pending(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    existing = _integration(status="pending")
    existing.webhook_subscription_status = "pending"
    client = _HappyClient()
    _isolate_db_helpers(
        monkeypatch,
        existing=existing,
        company=company,
    )

    with pytest.raises(
        service.MetaWhatsAppConflictError,
        match="Validar conexão",
    ):
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="another-single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=False,
            client=client,
        )

    assert client.calls == []
    assert db.commits == 0
    assert company.waha_enabled is True
    assert existing.status == "pending"


def test_pending_checkpoint_failure_happens_before_remote_mutations(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB(fail_commit_at=1)
    company = _company(waha_enabled=True)
    client = _HappyClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    with pytest.raises(RuntimeError, match="commit failed"):
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=False,
            client=client,
        )

    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
    ]
    assert db.added[0].status == "pending"
    assert db.added[0].webhook_subscription_status == "pending"
    assert company.waha_enabled is True


def test_failed_final_commit_after_remote_effects_keeps_retry_checkpoint(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB(fail_commit_at=2)
    company = _company(waha_enabled=True)
    observed_before_remote = []
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _CommitAwareClient(_HappyClient):
        def subscribe_app(self, **kwargs):
            integration = db.added[0]
            observed_before_remote.append(
                {
                    "commits": db.commits,
                    "status": integration.status,
                    "webhook_status": integration.webhook_subscription_status,
                    "waha_enabled": company.waha_enabled,
                    "token_is_encrypted": (
                        "EA-company-secret"
                        not in integration.access_token_encrypted
                    ),
                    "pin_is_encrypted": (
                        integration.registration_pin_encrypted != "123456"
                    ),
                    "decrypted_pin": service.decrypt_registration_pin(
                        integration.registration_pin_encrypted
                    ),
                }
            )
            return super().subscribe_app(**kwargs)

    client = _CommitAwareClient()
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: client,
    )
    payload = routes.MetaWhatsAppCompleteRequest(
        code="single-use-code",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        coexistence=False,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.complete_meta_whatsapp_integration(
            payload=payload,
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 503
    assert "salva como pendente" in str(exc_info.value.detail)
    assert observed_before_remote == [
        {
            "commits": 1,
            "status": "pending",
            "webhook_status": "pending",
            "waha_enabled": True,
            "token_is_encrypted": True,
            "pin_is_encrypted": True,
            "decrypted_pin": "123456",
        }
    ]
    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
        "subscribe",
        "register",
        "validate",
    ]
    assert next(
        payload for name, payload in client.calls if name == "register"
    )["pin"] == "123456"
    assert db.commits == 2
    assert db.rollbacks == 1


def test_validate_reconciles_pending_registration_after_failed_final_commit(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    integration = _integration(status="pending")
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = service.encrypt_registration_pin(
        "123456"
    )
    integration.integration_metadata = {
        "coexistence": False,
        "previous_waha_enabled": True,
        "onboarding_attempt_id": "attempt-after-uncertain-commit",
        "onboarding_phase": "credentials_persisted",
        "subscription_confirmed": False,
        "registration_required": True,
        "registration_credential_source": (
            service.META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
        ),
        "registration_confirmed": False,
    }
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _ReconcileClient(_HappyClient):
        def exchange_code(self, **_kwargs):
            raise AssertionError("validate não deve trocar outro OAuth code")

        def validate_business_assets(self, **kwargs):
            self.calls.append(("validate", kwargs))
            return {
                "business_id": BUSINESS_ID,
                "waba_id": WABA_ID,
                "phone_number_id": PHONE_NUMBER_ID,
                "display_phone_number": "+55 11 99999-0000",
                "verified_name": "Empresa Oficial",
                "platform_type": "CLOUD_API",
                "status": "CONNECTED",
            }

        def register_phone_number(self, **_kwargs):
            raise AssertionError(
                "número já registrado não deve repetir POST /register"
            )

    client = _ReconcileClient()
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: client,
    )

    response = routes.validate_meta_whatsapp_integration(
        db=db,
        current_user=_owner(),
    )

    assert response.status == "active"
    assert response.webhook_subscription_status == "subscribed"
    assert company.waha_enabled is True
    assert integration.integration_metadata["onboarding_phase"] == (
        "remote_configured"
    )
    assert integration.integration_metadata["subscription_confirmed"] is True
    assert integration.integration_metadata["registration_confirmed"] is True
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in client.calls] == [
        "validate",
        "subscribe",
    ]
    assert db.commits == 1


def test_new_number_already_registered_skips_pin_generation_and_register(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()

    def _unexpected_pin_generation():
        raise AssertionError("número CLOUD_API não deve gerar PIN")

    monkeypatch.setattr(
        service,
        "_generate_registration_pin",
        _unexpected_pin_generation,
    )

    class _AlreadyRegisteredClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

        def register_phone_number(self, **_kwargs):
            raise AssertionError(
                "número CLOUD_API não deve repetir POST /register"
            )

    client = _AlreadyRegisteredClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    integration = service.complete_company_whatsapp_cloud_connection(
        db,
        7,
        code="single-use-code",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        coexistence=False,
        client=client,
    )

    assert integration.status == "active"
    assert integration.registration_pin_encrypted is None
    assert integration.integration_metadata["registration_required"] is False
    assert integration.integration_metadata["registration_confirmed"] is True
    assert company.waha_enabled is True
    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
        "subscribe",
    ]


def test_direct_connection_uses_durable_encrypted_checkpoint_without_pin(
    monkeypatch,
):
    config = _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    client = _DirectClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)
    fixed_now = datetime(2026, 9, 1, 20, 30, tzinfo=timezone.utc)

    integration = service.stage_company_whatsapp_cloud_direct_connection(
        db,
        7,
        access_token="EA-direct-system-secret",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        client=client,
        now=fixed_now,
    )

    assert db.commits == 1
    assert integration.status == "pending"
    assert integration.webhook_subscription_status == "pending"
    assert integration.registration_pin_encrypted is None
    assert integration.token_expires_at is None
    assert "EA-direct-system-secret" not in integration.access_token_encrypted
    assert service.decrypt_access_token(
        integration.access_token_encrypted
    ) == "EA-direct-system-secret"
    assert integration.integration_metadata["direct_connection"] is True
    assert integration.integration_metadata["credential_source"] == (
        service.META_WHATSAPP_DIRECT_CREDENTIAL_SOURCE
    )
    assert integration.integration_metadata["registration_required"] is False
    assert integration.integration_metadata["registration_confirmed"] is True
    assert company.waha_enabled is True
    assert [name for name, _payload in client.calls] == [
        "debug",
        "validate",
    ]

    activated = service.validate_company_whatsapp_cloud_connection(
        db,
        7,
        client=client,
        now=fixed_now,
    )

    assert activated is integration
    assert integration.status == "active"
    assert integration.webhook_subscription_status == "subscribed"
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is True
    assert [name for name, _payload in client.calls] == [
        "debug",
        "validate",
        "validate",
        "subscribe",
    ]
    assert client.calls[-1][1]["override_callback_uri"] == (
        config["META_WHATSAPP_CALLBACK_URL"]
    )
    assert client.calls[-1][1]["verify_token"] == (
        config["META_WHATSAPP_WEBHOOK_VERIFY_TOKEN"]
    )


@pytest.mark.parametrize(
    "debug_override",
    [
        {"app_id": "11111111111"},
        {"type": "USER"},
        {"scopes": ["whatsapp_business_management"]},
        {"is_valid": False},
    ],
)
def test_direct_connection_rejects_untrusted_token_before_checkpoint(
    monkeypatch,
    debug_override,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _UntrustedClient(_DirectClient):
        def debug_access_token(self, access_token):
            payload = super().debug_access_token(access_token)
            payload["data"].update(debug_override)
            return payload

    with pytest.raises(service.MetaWhatsAppValidationError):
        service.stage_company_whatsapp_cloud_direct_connection(
            db,
            7,
            access_token="EA-untrusted-secret",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            client=_UntrustedClient(),
        )

    assert db.added == []
    assert db.commits == 0
    assert company.waha_enabled is True


def test_direct_connection_requires_existing_cloud_registration(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _NotRegisteredClient(_DirectClient):
        def validate_business_assets(self, **kwargs):
            assets = _HappyClient.validate_business_assets(self, **kwargs)
            return {**assets, "platform_type": "NOT_APPLICABLE"}

    with pytest.raises(
        service.MetaWhatsAppValidationError,
        match="já registrado na Cloud API",
    ):
        service.stage_company_whatsapp_cloud_direct_connection(
            db,
            7,
            access_token="EA-direct-system-secret",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            client=_NotRegisteredClient(),
        )

    assert db.added == []
    assert db.commits == 0
    assert company.waha_enabled is True


@pytest.mark.parametrize("phone_status", ["DISCONNECTED", "PENDING", None])
def test_direct_connection_rejects_cloud_number_without_connected_status(
    monkeypatch, phone_status,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _DisconnectedClient(_DirectClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "status": phone_status}

    client = _DisconnectedClient()
    with pytest.raises(service.MetaWhatsAppValidationError):
        service.stage_company_whatsapp_cloud_direct_connection(
            db, 7, access_token="EA-direct-system-secret",
            business_id=BUSINESS_ID, waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID, client=client,
        )

    assert db.commits == 0
    assert db.added == []
    assert company.waha_enabled is True
    assert [name for name, _ in client.calls] == ["debug", "validate"]


@pytest.mark.parametrize("phone_status", ["DISCONNECTED", "PENDING", None])
def test_onboarding_never_generates_new_pin_for_disconnected_existing_cloud_number(
    monkeypatch, phone_status,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)
    monkeypatch.setattr(
        service, "_generate_registration_pin",
        lambda: pytest.fail("número existente não deve receber um novo PIN"),
    )

    class _DisconnectedClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": phone_status}

    client = _DisconnectedClient()
    with pytest.raises(service.MetaWhatsAppValidationError, match="número existente"):
        service.complete_company_whatsapp_cloud_connection(
            db, 7, code="single-use-code", business_id=BUSINESS_ID,
            waba_id=WABA_ID, phone_number_id=PHONE_NUMBER_ID,
            coexistence=False, client=client,
        )

    assert db.commits == 0
    assert db.added == []
    assert company.waha_enabled is True
    assert [name for name, _ in client.calls] == ["exchange", "validate"]


@pytest.mark.parametrize("phone_status", ["DISCONNECTED", "PENDING", None])
def test_validate_invalidates_disconnected_direct_connection_without_remote_writes(
    monkeypatch, phone_status,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    integration = _integration()
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    original_token = integration.access_token_encrypted
    integration.integration_metadata.update(
        registration_required=False, registration_confirmed=True,
        direct_connection=True,
    )
    _isolate_db_helpers(monkeypatch, existing=integration, company=company)

    class _DisconnectedClient(_DirectClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "status": phone_status}

    client = _DisconnectedClient()
    monkeypatch.setattr(service, "build_meta_whatsapp_cloud_client", lambda *_a: client)
    with pytest.raises(HTTPException) as captured:
        routes.validate_meta_whatsapp_integration(db=db, current_user=_owner())

    assert captured.value.status_code == 422
    assert "não confirmou o número como conectado" in captured.value.detail
    assert integration.status == "invalid"
    assert integration.integration_metadata["registration_confirmed"] is False
    assert integration.last_error == captured.value.detail
    assert integration.access_token_encrypted == original_token
    assert company.waha_enabled is True
    assert db.commits == 1
    assert db.deleted == []
    assert [name for name, _ in client.calls] == ["validate"]


def test_successful_register_keeps_checkpoint_pending_until_remote_connected(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _DelayedRegistrationClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "status": "DISCONNECTED"}

    client = _DelayedRegistrationClient()
    with pytest.raises(service.MetaWhatsAppProviderError, match="ainda não confirmou"):
        service.complete_company_whatsapp_cloud_connection(
            db, 7, code="single-use-code", business_id=BUSINESS_ID,
            waba_id=WABA_ID, phone_number_id=PHONE_NUMBER_ID,
            coexistence=False, client=client,
        )

    integration = db.added[0]
    assert integration.status == "pending"
    assert integration.integration_metadata["registration_confirmed"] is False
    assert service.decrypt_registration_pin(
        integration.registration_pin_encrypted
    ) == "123456"
    assert company.waha_enabled is True
    assert [name for name, _ in client.calls] == [
        "exchange", "validate", "subscribe", "register", "validate",
    ]


def test_validate_disconnected_signup_without_saved_pin_never_subscribes(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    integration = _integration()
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.integration_metadata.update(
        registration_required=True, registration_confirmed=True,
        registration_credential_source=service.META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE,
    )
    _isolate_db_helpers(monkeypatch, existing=integration, company=company)

    class _DisconnectedClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "DISCONNECTED"}

    client = _DisconnectedClient()
    monkeypatch.setattr(service, "build_meta_whatsapp_cloud_client", lambda *_a: client)
    with pytest.raises(HTTPException) as captured:
        routes.validate_meta_whatsapp_integration(db=db, current_user=_owner())

    assert captured.value.status_code == 422
    assert integration.status == "invalid"
    assert integration.integration_metadata["registration_confirmed"] is False
    assert company.waha_enabled is True
    assert [name for name, _ in client.calls] == ["validate"]


def test_coexistence_skips_pin_generation_and_registration(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()

    def _unexpected_pin_generation():
        raise AssertionError("coexistência não deve gerar PIN")

    monkeypatch.setattr(
        service,
        "_generate_registration_pin",
        _unexpected_pin_generation,
    )

    class _ConfirmedCoexistenceClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

        def register_phone_number(self, **_kwargs):
            raise AssertionError(
                "coexistência não deve executar POST /register"
            )

    client = _ConfirmedCoexistenceClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    integration = service.complete_company_whatsapp_cloud_connection(
        db,
        7,
        code="single-use-code",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        coexistence=True,
        client=client,
    )

    assert integration.registration_pin_encrypted is None
    assert integration.integration_metadata["coexistence"] is True
    assert integration.integration_metadata["registration_required"] is False
    assert integration.integration_metadata["registration_confirmed"] is True
    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
        "subscribe",
    ]


def test_coexistence_without_remote_cloud_proof_fails_before_checkpoint(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company()
    client = _HappyClient()
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    with pytest.raises(
        service.MetaWhatsAppValidationError,
        match="não confirmou a conclusão do fluxo de coexistência",
    ):
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=True,
            client=client,
        )

    assert db.added == []
    assert db.commits == 0
    assert company.waha_enabled is True
    assert [name for name, _payload in client.calls] == [
        "exchange",
        "validate",
    ]


def test_reconnect_keeps_current_waha_state_independent_of_old_metadata(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    existing = _integration(status="invalid", previous_waha_enabled=False)
    existing.webhook_subscription_status = "error"
    client = _HappyClient()
    _isolate_db_helpers(
        monkeypatch,
        existing=existing,
        company=company,
    )

    result = service.complete_company_whatsapp_cloud_connection(
        db,
        7,
        code="new-single-use-code",
        business_id=BUSINESS_ID,
        waba_id=WABA_ID,
        phone_number_id=PHONE_NUMBER_ID,
        coexistence=False,
        client=client,
    )

    assert result is existing
    assert result.integration_metadata["previous_waha_enabled"] is True
    assert company.waha_enabled is True


def test_pending_coexistence_without_fresh_cloud_proof_becomes_invalid(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(status="pending", previous_waha_enabled=True)
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = None
    integration.integration_metadata = {
        "coexistence": True,
        "previous_waha_enabled": True,
        "registration_required": False,
        "registration_confirmed": False,
    }
    client = _HappyClient()
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: client,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 422
    assert integration.status == "invalid"
    assert integration.webhook_subscription_status == "error"
    assert company.waha_enabled is False
    assert [name for name, _payload in client.calls] == ["validate"]


def test_expiration_helper_invalidates_cloud_without_enabling_waha(
    monkeypatch,
):
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.registration_pin_encrypted = "encrypted-registration-secret"
    fixed_now = datetime(2026, 8, 31, 22, 0, tzinfo=timezone.utc)
    integration.token_expires_at = fixed_now - timedelta(seconds=1)
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    assert service.expire_company_whatsapp_cloud_integration_if_needed(
        db,
        7,
        now=fixed_now,
    ) is True

    assert integration.status == "invalid"
    assert integration.webhook_subscription_status == "error"
    assert integration.last_error == "A credencial da Meta expirou"
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False
    assert db.flushes == 1
    assert db.info[
        service.META_WHATSAPP_EXPIRATION_RECONCILED_INFO_KEY
    ] is True


def test_expiration_helper_does_not_take_exclusive_fence_for_valid_token(
    monkeypatch,
):
    db = _FakeDB()
    integration = _integration(previous_waha_enabled=True)
    fixed_now = datetime(2026, 8, 31, 22, 0, tzinfo=timezone.utc)
    integration.token_expires_at = fixed_now + timedelta(hours=1)
    lock_calls = []

    monkeypatch.setattr(
        service,
        "get_company_whatsapp_cloud_integration",
        lambda _db, _company_id: integration,
    )
    monkeypatch.setattr(
        service,
        "lock_company_whatsapp_cloud_configuration",
        lambda *_args, **_kwargs: lock_calls.append(True),
    )

    assert service.expire_company_whatsapp_cloud_integration_if_needed(
        db,
        7,
        now=fixed_now,
        precheck_before_lock=True,
    ) is False
    assert lock_calls == []


def test_expiration_helper_keeps_default_fence_for_webhook_resolution(
    monkeypatch,
):
    db = _FakeDB()
    integration = _integration(previous_waha_enabled=True)
    fixed_now = datetime(2026, 8, 31, 22, 0, tzinfo=timezone.utc)
    integration.token_expires_at = fixed_now + timedelta(hours=1)
    lock_calls = []

    monkeypatch.setattr(
        service,
        "get_company_whatsapp_cloud_integration",
        lambda _db, _company_id: integration,
    )
    monkeypatch.setattr(
        service,
        "lock_company_whatsapp_cloud_configuration",
        lambda *_args, **_kwargs: lock_calls.append(True),
    )

    assert service.expire_company_whatsapp_cloud_integration_if_needed(
        db,
        7,
        now=fixed_now,
    ) is False
    assert lock_calls == [True]


@pytest.mark.parametrize(
    "field,value",
    [
        ("business_id", "../../etc/passwd"),
        ("waba_id", "12345/phone_numbers"),
        ("phone_number_id", " 32345678901 "),
        ("phone_number_id", "1234"),
    ],
)
def test_complete_request_rejects_path_like_or_whitespace_ids(field, value):
    payload = {
        "code": "secret-code",
        "business_id": BUSINESS_ID,
        "waba_id": WABA_ID,
        "phone_number_id": PHONE_NUMBER_ID,
        "coexistence": True,
    }
    payload[field] = value

    with pytest.raises(ValidationError):
        routes.MetaWhatsAppCompleteRequest(**payload)


def test_complete_request_rejects_external_registration_pin():
    assert "registration_pin" not in (
        routes.MetaWhatsAppCompleteRequest.model_json_schema()["properties"]
    )

    with pytest.raises(ValidationError) as exc_info:
        routes.MetaWhatsAppCompleteRequest(
            code="secret-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=False,
            registration_pin="654321",
        )

    assert any(
        error["type"] == "extra_forbidden"
        and error["loc"] == ("registration_pin",)
        for error in exc_info.value.errors()
    )


def test_service_rejects_unsafe_id_before_lock_or_network(monkeypatch):
    lock_calls = []
    monkeypatch.setattr(
        service,
        "lock_company_whatsapp_cloud_configuration",
        lambda *_args, **_kwargs: lock_calls.append(True),
    )

    with pytest.raises(
        service.MetaWhatsAppValidationError,
        match="Phone Number ID",
    ):
        service.complete_company_whatsapp_cloud_connection(
            _FakeDB(),
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id="12345/messages",
            coexistence=True,
            client=_HappyClient(),
        )

    assert lock_calls == []


def test_remote_asset_validation_requires_exact_phone_and_waba(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=True)
    _isolate_db_helpers(monkeypatch, existing=None, company=company)

    class _IncompleteAssetsClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            self.calls.append(("validate", kwargs))
            return {}

    with pytest.raises(
        service.MetaWhatsAppValidationError,
        match="número validado",
    ):
        service.complete_company_whatsapp_cloud_connection(
            db,
            7,
            code="single-use-code",
            business_id=BUSINESS_ID,
            waba_id=WABA_ID,
            phone_number_id=PHONE_NUMBER_ID,
            coexistence=True,
            client=_IncompleteAssetsClient(),
        )

    assert company.waha_enabled is True
    assert db.added == []


def test_expired_validation_commits_status_without_enabling_waha(
    monkeypatch,
):
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.registration_pin_encrypted = "encrypted-registration-secret"
    integration.token_expires_at = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 422
    assert integration.status == "invalid"
    assert integration.webhook_subscription_status == "error"
    assert integration.last_error == "A credencial da Meta expirou"
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False
    assert db.commits == 1
    assert db.rollbacks == 0


def test_provider_validation_failure_commits_error_without_enabling_waha(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.registration_pin_encrypted = "encrypted-registration-secret"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _FailingValidationClient:
        def validate_business_assets(self, **_kwargs):
            raise RuntimeError("access_token=EA-provider-secret")

    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: _FailingValidationClient(),
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 502
    assert integration.status == "error"
    assert integration.webhook_subscription_status == "error"
    assert integration.last_error == (
        "A Meta não respondeu à validação da conexão"
    )
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False
    assert db.commits == 1
    assert "EA-provider-secret" not in str(exc_info.value.detail)


def test_pending_transient_failure_preserves_credential_for_retry(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(
        status="pending",
        previous_waha_enabled=True,
    )
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = service.encrypt_registration_pin(
        "123456"
    )
    integration.integration_metadata = {
        "coexistence": False,
        "previous_waha_enabled": True,
        "onboarding_attempt_id": "recoverable-attempt",
        "registration_required": True,
        "registration_credential_source": (
            service.META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE
        ),
        "registration_confirmed": False,
    }
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _TransientFailureClient:
        def validate_business_assets(self, **_kwargs):
            raise RuntimeError("temporary Meta outage")

    recovery_client = _HappyClient()
    clients = iter([_TransientFailureClient(), recovery_client])
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: next(clients),
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 502
    assert integration.status == "pending"
    assert integration.webhook_subscription_status == "pending"
    assert service.decrypt_registration_pin(
        integration.registration_pin_encrypted
    ) == "123456"
    assert company.waha_enabled is False

    response = routes.validate_meta_whatsapp_integration(
        db=db,
        current_user=_owner(),
    )

    assert response.status == "active"
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in recovery_client.calls] == [
        "validate",
        "subscribe",
        "register",
        "validate",
    ]
    assert next(
        payload for name, payload in recovery_client.calls if name == "register"
    )["pin"] == "123456"
    assert company.waha_enabled is False


def test_pending_legacy_client_pin_is_never_sent_during_recovery(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(
        status="pending",
        previous_waha_enabled=True,
    )
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = service.encrypt_registration_pin(
        "654321"
    )
    integration.integration_metadata = {
        "coexistence": False,
        "previous_waha_enabled": True,
        "onboarding_attempt_id": "legacy-client-pin",
        "registration_required": True,
        "registration_confirmed": False,
    }
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _LegacyCheckpointClient(_HappyClient):
        def subscribe_app(self, **_kwargs):
            raise AssertionError(
                "checkpoint legado não deve alterar assinatura remota"
            )

        def register_phone_number(self, **_kwargs):
            raise AssertionError(
                "credencial legada do cliente nunca deve chegar à Meta"
            )

    client = _LegacyCheckpointClient()
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: client,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 422
    assert "nova autorização" in str(exc_info.value.detail)
    assert integration.status == "invalid"
    assert integration.webhook_subscription_status == "error"
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in client.calls] == ["validate"]
    assert company.waha_enabled is False


def test_legacy_pending_scrubs_pin_before_transient_remote_failure(monkeypatch):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(
        status="pending",
        previous_waha_enabled=True,
    )
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = service.encrypt_registration_pin(
        "654321"
    )
    integration.integration_metadata = {
        "coexistence": False,
        "previous_waha_enabled": True,
        "onboarding_attempt_id": "legacy-before-remote-failure",
        "registration_required": True,
        "registration_confirmed": False,
    }
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _TransientFailureClient:
        def validate_business_assets(self, **_kwargs):
            raise RuntimeError("temporary Meta outage")

    class _CloudRecoveryClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

        def register_phone_number(self, **_kwargs):
            raise AssertionError("número CLOUD_API não deve repetir registro")

    recovery_client = _CloudRecoveryClient()
    clients = iter([_TransientFailureClient(), recovery_client])
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: next(clients),
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 502
    assert integration.status == "pending"
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False

    response = routes.validate_meta_whatsapp_integration(
        db=db,
        current_user=_owner(),
    )

    assert response.status == "active"
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in recovery_client.calls] == [
        "validate",
        "subscribe",
    ]
    assert company.waha_enabled is False


@pytest.mark.parametrize(
    "credential_source",
    [None, service.META_WHATSAPP_REGISTRATION_CREDENTIAL_SOURCE],
)
def test_registered_pending_clears_credential_before_subscribe_retry(
    monkeypatch,
    credential_source,
):
    _set_global_configuration(monkeypatch)
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(
        status="pending",
        previous_waha_enabled=True,
    )
    integration.webhook_subscription_status = "pending"
    integration.access_token_encrypted = service.encrypt_access_token(
        "EA-provider-secret"
    )
    integration.registration_pin_encrypted = service.encrypt_registration_pin(
        "654321"
    )
    integration.integration_metadata = {
        "coexistence": False,
        "previous_waha_enabled": True,
        "onboarding_attempt_id": "registered-before-subscribe",
        "registration_required": True,
        "registration_confirmed": False,
        **(
            {"registration_credential_source": credential_source}
            if credential_source is not None
            else {}
        ),
    }
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    class _CloudSubscribeFailureClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

        def subscribe_app(self, **kwargs):
            self.calls.append(("subscribe", kwargs))
            raise RuntimeError("temporary subscribe outage")

        def register_phone_number(self, **_kwargs):
            raise AssertionError("número CLOUD_API não deve repetir registro")

    class _CloudRecoveryClient(_HappyClient):
        def validate_business_assets(self, **kwargs):
            assets = super().validate_business_assets(**kwargs)
            return {**assets, "platform_type": "CLOUD_API", "status": "CONNECTED"}

        def register_phone_number(self, **_kwargs):
            raise AssertionError("número CLOUD_API não deve repetir registro")

    failing_client = _CloudSubscribeFailureClient()
    recovery_client = _CloudRecoveryClient()
    clients = iter([failing_client, recovery_client])
    monkeypatch.setattr(
        service,
        "build_meta_whatsapp_cloud_client",
        lambda *_args, **_kwargs: next(clients),
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 502
    assert integration.status == "pending"
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in failing_client.calls] == [
        "validate",
        "subscribe",
    ]
    assert company.waha_enabled is False

    response = routes.validate_meta_whatsapp_integration(
        db=db,
        current_user=_owner(),
    )

    assert response.status == "active"
    assert integration.registration_pin_encrypted is None
    assert [name for name, _payload in recovery_client.calls] == [
        "validate",
        "subscribe",
    ]
    assert company.waha_enabled is False


def test_invalid_saved_asset_id_does_not_enable_waha(
    monkeypatch,
):
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.registration_pin_encrypted = "encrypted-registration-secret"
    integration.phone_number_id = "12345/messages"
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 422
    assert integration.status == "invalid"
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False
    assert db.commits == 1


def test_missing_encryption_configuration_does_not_enable_waha(
    monkeypatch,
):
    _set_global_configuration(monkeypatch)
    encrypted = service.encrypt_access_token("EA-provider-secret")
    monkeypatch.delenv("META_WHATSAPP_CREDENTIALS_KEY")
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.registration_pin_encrypted = "encrypted-registration-secret"
    integration.access_token_encrypted = encrypted
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    with pytest.raises(HTTPException) as exc_info:
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert exc_info.value.status_code == 503
    assert integration.status == "error"
    assert integration.last_error == (
        "A credencial salva não pode ser usada com a configuração atual"
    )
    assert integration.registration_pin_encrypted is None
    assert company.waha_enabled is False
    assert db.commits == 1
    assert "EA-provider-secret" not in str(exc_info.value.detail)


def test_validation_commit_failure_rolls_back(monkeypatch):
    db = _FakeDB(fail_commit=True)
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    integration.token_expires_at = datetime.now(timezone.utc) - timedelta(
        minutes=1
    )
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        routes.validate_meta_whatsapp_integration(
            db=db,
            current_user=_owner(),
        )

    assert db.commits == 1
    assert db.rollbacks == 1


def test_delete_preserves_disabled_waha_without_remote_unsubscribe(monkeypatch):
    db = _FakeDB()
    company = _company(waha_enabled=False)
    integration = _integration(previous_waha_enabled=True)
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    assert service.delete_company_whatsapp_cloud_connection(db, 7) is True

    assert company.waha_enabled is False
    assert db.deleted == [integration]


def test_delete_rejects_pending_onboarding_to_avoid_untracked_remote_side_effects(
    monkeypatch,
):
    db = _FakeDB()
    company = _company(waha_enabled=True)
    integration = _integration(status="pending", previous_waha_enabled=True)
    _isolate_db_helpers(
        monkeypatch,
        existing=integration,
        company=company,
    )

    with pytest.raises(
        service.MetaWhatsAppConflictError,
        match="Validar conexão",
    ):
        service.delete_company_whatsapp_cloud_connection(db, 7)

    assert company.waha_enabled is True
    assert db.deleted == []


def test_bootstrap_and_status_never_return_secrets(monkeypatch):
    values = _set_global_configuration(monkeypatch)
    bootstrap = routes.get_meta_whatsapp_bootstrap(current_user=_owner())
    bootstrap_payload = bootstrap.model_dump()

    assert bootstrap_payload == {
        "available": True,
        "app_id": values["META_WHATSAPP_APP_ID"],
        "configuration_id": values["META_WHATSAPP_CONFIGURATION_ID"],
        "graph_api_version": "v25.0",
        "callback_url": values["META_WHATSAPP_CALLBACK_URL"],
        "missing_configuration": [],
    }
    serialized = str(bootstrap_payload)
    assert values["META_WHATSAPP_APP_SECRET"] not in serialized
    assert values["META_WHATSAPP_WEBHOOK_VERIFY_TOKEN"] not in serialized
    assert values["META_WHATSAPP_CREDENTIALS_KEY"] not in serialized

    integration = _integration()
    integration.access_token_encrypted = "encrypted-secret-never-return"
    integration.registration_pin_encrypted = "encrypted-pin-never-return"
    response_payload = routes._integration_response(integration).model_dump()
    assert "access_token" not in response_payload
    assert "registration_pin" not in response_payload
    assert "never-return" not in str(response_payload)


def test_profile_picture_uses_active_tenant_connection_without_writes(
    monkeypatch,
):
    service._clear_meta_whatsapp_profile_picture_cache()
    _set_global_configuration(monkeypatch)
    integration = _integration()
    integration.access_token_encrypted = service.encrypt_access_token(
        "tenant-profile-secret"
    )
    monkeypatch.setattr(
        service,
        "get_active_company_whatsapp_cloud_integration",
        lambda _db, company_id: integration if company_id == 7 else None,
    )
    calls = []

    class _ProfileClient:
        def get_business_profile_picture_url(self, **kwargs):
            calls.append(kwargs)
            return "https://pps.whatsapp.net/profile.jpg?sig=temporary"

    db = _FakeDB()
    result = service.get_company_whatsapp_cloud_profile_picture_url(
        db,
        7,
        client=_ProfileClient(),
    )

    assert result == "https://pps.whatsapp.net/profile.jpg?sig=temporary"
    assert service.get_company_whatsapp_cloud_profile_picture_url(
        db,
        7,
        client=_ProfileClient(),
    ) == result
    assert calls == [{
        "access_token": "tenant-profile-secret",
        "phone_number_id": PHONE_NUMBER_ID,
    }]
    assert db.commits == 0
    assert db.flushes == 0
    assert integration.status == "active"
    assert integration.webhook_subscription_status == "subscribed"


def test_profile_picture_failure_does_not_break_connection_status(monkeypatch):
    service._clear_meta_whatsapp_profile_picture_cache()
    _set_global_configuration(monkeypatch)
    integration = _integration()
    integration.access_token_encrypted = service.encrypt_access_token(
        "tenant-profile-secret"
    )
    monkeypatch.setattr(
        service,
        "get_active_company_whatsapp_cloud_integration",
        lambda _db, _company_id: integration,
    )

    attempts = []

    class _UnavailableProfileClient:
        def get_business_profile_picture_url(self, **_kwargs):
            attempts.append(True)
            raise RuntimeError("provider unavailable")

    db = _FakeDB()
    result = service.get_company_whatsapp_cloud_profile_picture_url(
        db,
        7,
        client=_UnavailableProfileClient(),
    )

    assert result is None
    assert service.get_company_whatsapp_cloud_profile_picture_url(
        db,
        7,
        client=_UnavailableProfileClient(),
    ) is None
    assert attempts == [True]
    assert db.commits == 0
    assert db.flushes == 0
    assert integration.status == "active"
    assert integration.webhook_subscription_status == "subscribed"


def test_profile_picture_skips_inactive_connection(monkeypatch):
    service._clear_meta_whatsapp_profile_picture_cache()
    monkeypatch.setattr(
        service,
        "get_active_company_whatsapp_cloud_integration",
        lambda _db, _company_id: None,
    )

    class _UnexpectedProfileClient:
        def get_business_profile_picture_url(self, **_kwargs):
            raise AssertionError("cliente não deve ser chamado")

    assert service.get_company_whatsapp_cloud_profile_picture_url(
        _FakeDB(),
        7,
        client=_UnexpectedProfileClient(),
    ) is None


def test_profile_picture_concurrent_fetch_uses_immediate_fallback(monkeypatch):
    service._clear_meta_whatsapp_profile_picture_cache()
    _set_global_configuration(monkeypatch)
    integration = _integration()
    integration.access_token_encrypted = service.encrypt_access_token(
        "tenant-profile-secret"
    )
    monkeypatch.setattr(
        service,
        "get_active_company_whatsapp_cloud_integration",
        lambda _db, _company_id: integration,
    )
    cache_key = (7, PHONE_NUMBER_ID)
    fetch_lock = service._get_profile_picture_fetch_lock(cache_key)
    fetch_lock.acquire()
    try:
        assert service.get_company_whatsapp_cloud_profile_picture_url(
            _FakeDB(),
            7,
            client=SimpleNamespace(
                get_business_profile_picture_url=lambda **_kwargs: (
                    pytest.fail("consulta concorrente não deve chamar a Meta")
                )
            ),
        ) is None
    finally:
        fetch_lock.release()


@pytest.mark.parametrize(
    "profile_picture_url",
    [
        "https://pps.whatsapp.net/profile.jpg?sig=temporary",
        None,
    ],
)
def test_status_returns_optional_profile_picture_without_secrets(
    monkeypatch,
    profile_picture_url,
):
    integration = _integration()
    integration.access_token_encrypted = "encrypted-secret-never-return"
    monkeypatch.setattr(
        service,
        "get_company_whatsapp_cloud_integration",
        lambda _db, company_id: integration if company_id == 7 else None,
    )
    monkeypatch.setattr(
        service,
        "get_company_whatsapp_cloud_profile_picture_url",
        lambda _db, company_id: (
            profile_picture_url if company_id == 7 else None
        ),
    )

    response = routes.get_meta_whatsapp_integration(
        db=_FakeDB(),
        current_user=_owner(),
    )
    payload = response.model_dump()

    assert payload["configured"] is True
    assert payload["status"] == "active"
    assert payload["profile_picture_url"] == profile_picture_url
    assert "access_token" not in payload
    assert "never-return" not in str(payload)


def test_dedicated_fernet_key_is_required(monkeypatch):
    values = _set_global_configuration(monkeypatch)
    monkeypatch.delenv("META_WHATSAPP_CREDENTIALS_KEY")
    monkeypatch.setenv(
        "INTEGRATION_TOKEN_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )

    with pytest.raises(
        service.MetaWhatsAppConfigurationError,
        match="ainda não está disponível",
    ):
        service.encrypt_access_token("EA-no-cross-domain-fallback")
    assert values["META_WHATSAPP_APP_SECRET"] not in str(
        service.get_global_configuration().missing_configuration
    )


def test_configuration_lock_covers_company_and_phone_in_stable_order(
    monkeypatch,
):
    refund_locks = []
    operational_checks = []
    monkeypatch.setattr(
        service,
        "lock_entities_for_mutation",
        lambda _db, **kwargs: refund_locks.append(kwargs),
    )
    monkeypatch.setattr(
        service,
        "ensure_company_operational",
        lambda _db, company_id: operational_checks.append(company_id),
    )

    class _LockDB:
        def __init__(self):
            self.calls = []

        def get_bind(self):
            return SimpleNamespace(
                dialect=SimpleNamespace(name="postgresql")
            )

        def execute(self, statement, params):
            self.calls.append((str(statement), params))

    db = _LockDB()

    service.lock_company_whatsapp_cloud_configuration(
        db,
        7,
        phone_number_id=PHONE_NUMBER_ID,
    )

    assert len(db.calls) == 2
    assert all("pg_advisory_xact_lock" in call[0] for call in db.calls)
    assert [call[1]["lock_key"] for call in db.calls] == sorted(
        [
            "whatsapp-cloud:configuration:7",
            f"whatsapp-cloud:phone:{PHONE_NUMBER_ID}",
        ]
    )
    assert refund_locks == [{"company_ids": [7]}]
    assert operational_checks == [7]
