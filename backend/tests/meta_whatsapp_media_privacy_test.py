import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/agentive-meta-media-test.db")
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault(
    "JWT_SECRET_KEY",
    "test-secret-key-with-at-least-32-characters",
)

from backend.auth import get_current_user
from backend.db import get_db
from backend.routes.meta_whatsapp_integration import (
    get_meta_whatsapp_media,
    router,
)
from backend.routes import webhook as whatsapp_routes
from backend.routes import waha_media
from backend.integrations import whatsapp_provider
from backend.services.meta_whatsapp_media_storage import (
    MetaWhatsAppMediaQuotaError,
    get_meta_whatsapp_media_root,
    prune_meta_whatsapp_media,
    resolve_meta_whatsapp_media_path,
    resolve_meta_whatsapp_media_source,
    store_meta_whatsapp_media,
)


def _app(current_company_id=None) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()
    if current_company_id is not None:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            company_id=current_company_id
        )
    return app


def _write_media(monkeypatch, tmp_path, company_id, filename, content):
    monkeypatch.setenv("META_WHATSAPP_MEDIA_DIR", str(tmp_path / "meta-private"))
    media_path = resolve_meta_whatsapp_media_path(company_id, filename)
    media_path.parent.mkdir(parents=True, exist_ok=True)
    media_path.write_bytes(content)
    return media_path


def test_meta_media_rejects_anonymous_access(monkeypatch, tmp_path):
    _write_media(monkeypatch, tmp_path, 7, "inbound.jpg", b"tenant-seven")

    response = TestClient(_app()).get(
        "/api/integrations/whatsapp-cloud/media/7/inbound.jpg"
    )

    assert response.status_code == 401
    assert response.content != b"tenant-seven"


def test_meta_media_serves_only_active_company(monkeypatch, tmp_path):
    _write_media(monkeypatch, tmp_path, 7, "same-name.jpg", b"tenant-seven")
    _write_media(monkeypatch, tmp_path, 8, "same-name.jpg", b"tenant-eight")

    own_response = TestClient(_app(current_company_id=8)).get(
        "/api/integrations/whatsapp-cloud/media/8/same-name.jpg"
    )
    cross_tenant_response = TestClient(_app(current_company_id=8)).get(
        "/api/integrations/whatsapp-cloud/media/7/same-name.jpg"
    )

    assert own_response.status_code == 200
    assert own_response.content == b"tenant-eight"
    assert own_response.headers["cache-control"] == "private, no-store"
    assert cross_tenant_response.status_code == 403
    assert cross_tenant_response.content != b"tenant-seven"


@pytest.mark.parametrize("filename", ["payload.html", "payload.svg"])
def test_meta_media_forces_active_content_to_download(
    monkeypatch,
    tmp_path,
    filename,
):
    _write_media(
        monkeypatch,
        tmp_path,
        7,
        filename,
        b"<script>window.top.location='https://attacker.invalid'</script>",
    )

    response = TestClient(_app(current_company_id=7)).get(
        f"/api/integrations/whatsapp-cloud/media/7/{filename}"
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_public_waha_fallback_cannot_discover_private_meta_media(
    monkeypatch,
    tmp_path,
):
    _write_media(monkeypatch, tmp_path, 7, "private.jpg", b"private-meta")
    monkeypatch.setattr(waha_media, "WAHA_MEDIA_DIR", str(tmp_path / "waha"))

    def not_found(_waha_path):
        raise HTTPException(status_code=404, detail="not found")

    monkeypatch.setattr(waha_media, "fetch_from_waha_directly", not_found)

    with pytest.raises(HTTPException) as captured:
        asyncio.run(waha_media.serve_waha_media("private.jpg"))

    assert captured.value.status_code == 404


def test_server_side_meta_media_resolver_rejects_absolute_untrusted_origin(
    monkeypatch,
    tmp_path,
):
    _write_media(monkeypatch, tmp_path, 7, "private.jpg", b"private-meta")

    resolved = resolve_meta_whatsapp_media_source(
        "https://attacker.invalid/api/integrations/whatsapp-cloud/media/7/private.jpg",
        expected_company_id=7,
    )

    assert resolved is None


def test_meta_media_root_fails_closed_inside_public_waha_tree(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("WAHA_MEDIA_DIR", str(tmp_path / "waha"))
    monkeypatch.setenv(
        "META_WHATSAPP_MEDIA_DIR",
        str(tmp_path / "waha" / "meta"),
    )

    with pytest.raises(RuntimeError, match="fora de WAHA_MEDIA_DIR"):
        get_meta_whatsapp_media_root()


@pytest.mark.parametrize(
    "malicious_filename",
    [
        "../company_8/secret.jpg",
        "..\\company_8\\secret.jpg",
        "/etc/passwd",
        "safe.jpg/../../company_8/secret.jpg",
    ],
)
def test_meta_media_rejects_path_traversal(
    monkeypatch,
    tmp_path,
    malicious_filename,
):
    _write_media(monkeypatch, tmp_path, 8, "secret.jpg", b"tenant-eight")

    with pytest.raises(HTTPException) as captured:
        get_meta_whatsapp_media(
            7,
            malicious_filename,
            current_user=SimpleNamespace(company_id=7),
        )

    assert captured.value.status_code == 400


def test_meta_outbound_local_media_is_scoped_to_authenticated_tenant(
    monkeypatch,
    tmp_path,
):
    media_root = tmp_path / "media"
    own_path = media_root / "client_1" / "company_7" / "image" / "own.jpg"
    other_path = media_root / "client_1" / "company_8" / "image" / "secret.jpg"
    own_path.parent.mkdir(parents=True)
    other_path.parent.mkdir(parents=True)
    own_path.write_bytes(b"own")
    other_path.write_bytes(b"other-tenant")
    monkeypatch.setattr(whatsapp_provider, "MEDIA_BASE_PATH", str(media_root))

    resolved = whatsapp_routes._resolve_meta_outbound_local_path(
        "client_1/company_7/image/own.jpg",
        client_id=1,
        company_id=7,
    )

    assert resolved == str(own_path.resolve())
    with pytest.raises(HTTPException) as cross_tenant:
        whatsapp_routes._resolve_meta_outbound_local_path(
            "client_1/company_7/../company_8/image/secret.jpg",
            client_id=1,
            company_id=7,
        )
    assert cross_tenant.value.status_code == 400
    with pytest.raises(HTTPException) as absolute_path:
        whatsapp_routes._resolve_meta_outbound_local_path(
            str(other_path.resolve()),
            client_id=1,
            company_id=7,
        )
    assert absolute_path.value.status_code == 400


def test_meta_outbound_rejects_external_media_urls():
    with pytest.raises(HTTPException) as captured:
        whatsapp_routes._reject_meta_external_media_url(
            "https://169.254.169.254/latest/meta-data/"
        )

    assert captured.value.status_code == 400
    assert "URL externa" in str(captured.value.detail)


def test_meta_media_retention_never_deletes_referenced_history(monkeypatch, tmp_path):
    media_root = tmp_path / "meta-private"
    monkeypatch.setenv("META_WHATSAPP_MEDIA_RETENTION_DAYS", "1")
    monkeypatch.setenv("META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY", "0")
    now_timestamp = 2_000_000.0
    old_timestamp = now_timestamp - (2 * 24 * 60 * 60)

    own_old = resolve_meta_whatsapp_media_path(
        7,
        "old.jpg",
        media_root=media_root,
    )
    other_old = resolve_meta_whatsapp_media_path(
        8,
        "old.jpg",
        media_root=media_root,
    )
    own_old.parent.mkdir(parents=True)
    other_old.parent.mkdir(parents=True)
    own_old.write_bytes(b"tenant-seven-old")
    other_old.write_bytes(b"tenant-eight-old")
    os.utime(own_old, (old_timestamp, old_timestamp))
    os.utime(other_old, (old_timestamp, old_timestamp))

    fresh = store_meta_whatsapp_media(
        7,
        "fresh.jpg",
        b"tenant-seven-fresh",
        media_root=media_root,
        now_timestamp=now_timestamp,
    )

    assert own_old.read_bytes() == b"tenant-seven-old"
    assert fresh.read_bytes() == b"tenant-seven-fresh"
    assert other_old.read_bytes() == b"tenant-eight-old"


def test_meta_media_quota_fails_without_evicting_existing_history(
    monkeypatch,
    tmp_path,
):
    media_root = tmp_path / "meta-private"
    monkeypatch.setenv("META_WHATSAPP_MEDIA_RETENTION_DAYS", "0")
    monkeypatch.setenv("META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY", "6")

    oldest = store_meta_whatsapp_media(
        7,
        "old.bin",
        b"1234",
        media_root=media_root,
        now_timestamp=100.0,
    )
    os.utime(oldest, (100.0, 100.0))
    with pytest.raises(MetaWhatsAppMediaQuotaError):
        store_meta_whatsapp_media(
            7,
            "new.bin",
            b"5678",
            media_root=media_root,
            now_timestamp=200.0,
        )

    assert oldest.read_bytes() == b"1234"
    assert not resolve_meta_whatsapp_media_path(
        7,
        "new.bin",
        media_root=media_root,
    ).exists()


def test_meta_media_same_filename_is_idempotent_but_never_overwritten(
    monkeypatch,
    tmp_path,
):
    media_root = tmp_path / "meta-private"
    monkeypatch.setenv("META_WHATSAPP_MEDIA_RETENTION_DAYS", "0")
    monkeypatch.setenv("META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY", "1024")

    stored = store_meta_whatsapp_media(
        7,
        "wamid.bin",
        b"original",
        media_root=media_root,
    )

    assert store_meta_whatsapp_media(
        7,
        "wamid.bin",
        b"original",
        media_root=media_root,
    ) == stored
    with pytest.raises(FileExistsError):
        store_meta_whatsapp_media(
            7,
            "wamid.bin",
            b"different",
            media_root=media_root,
        )
    assert stored.read_bytes() == b"original"


def test_meta_media_policy_never_follows_symlink_or_other_tenant(
    monkeypatch,
    tmp_path,
):
    media_root = tmp_path / "meta-private"
    monkeypatch.setenv("META_WHATSAPP_MEDIA_RETENTION_DAYS", "1")
    monkeypatch.setenv("META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY", "1")
    outside = tmp_path / "outside-secret.bin"
    outside.write_bytes(b"outside")
    company_dir = resolve_meta_whatsapp_media_path(
        7,
        "placeholder.bin",
        media_root=media_root,
    ).parent
    company_dir.mkdir(parents=True)
    (company_dir / "escape.bin").symlink_to(outside)
    other_tenant = resolve_meta_whatsapp_media_path(
        8,
        "keep.bin",
        media_root=media_root,
    )
    other_tenant.parent.mkdir(parents=True)
    other_tenant.write_bytes(b"keep")

    prune_meta_whatsapp_media(
        7,
        media_root=media_root,
        now_timestamp=2_000_000.0,
    )

    assert outside.read_bytes() == b"outside"
    assert (company_dir / "escape.bin").is_symlink()
    assert other_tenant.read_bytes() == b"keep"


def test_meta_media_rejects_single_file_larger_than_company_quota(
    monkeypatch,
    tmp_path,
):
    media_root = tmp_path / "meta-private"
    monkeypatch.setenv("META_WHATSAPP_MEDIA_RETENTION_DAYS", "0")
    monkeypatch.setenv("META_WHATSAPP_MEDIA_MAX_BYTES_PER_COMPANY", "3")

    with pytest.raises(MetaWhatsAppMediaQuotaError):
        store_meta_whatsapp_media(
            7,
            "too-large.bin",
            b"1234",
            media_root=media_root,
        )

    assert not resolve_meta_whatsapp_media_path(
        7,
        "too-large.bin",
        media_root=media_root,
    ).exists()
