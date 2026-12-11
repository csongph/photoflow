import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response

pytestmark = pytest.mark.cloud

pytest.importorskip("psycopg")
from cloud.app.main import app
from cloud.app.models import Event, PhotoVariant
from cloud.app.routers.gallery import cookie_pin_ok, finished_variant, grant_pin_access, pin_cookie_value, pin_ok, variant_url
from cloud.app.routers.sync import pin_hash, require_sync_token
from cloud.app.routers.sync import event_out


def test_app_exists():
    assert app.title == "MomentLink Cloud"


def test_render_head_health_checks():
    client = TestClient(app)

    assert client.head("/").status_code == 200
    assert client.head("/healthz").status_code == 200


def test_finished_drive_file_uses_image_urls_for_derived_variants():
    variant = PhotoVariant(
        photo_id="photo-id",
        kind="finished",
        storage_provider="google_drive",
        storage_object_id="drive-file-id",
    )

    assert variant_url(variant, "thumbnail") == "https://drive.google.com/thumbnail?id=drive-file-id&sz=w500"
    assert variant_url(variant, "preview") == "https://drive.google.com/thumbnail?id=drive-file-id&sz=w1600"
    assert variant_url(variant, "finished") == "https://drive.google.com/uc?export=download&id=drive-file-id"


def test_cloud_download_fallback_uses_processed_preview_not_original():
    preview = PhotoVariant(photo_id="photo-id", kind="preview", storage_provider="google_drive", storage_object_id="preview-id")
    thumbnail = PhotoVariant(photo_id="photo-id", kind="thumbnail", storage_provider="google_drive", storage_object_id="thumbnail-id")

    assert finished_variant([thumbnail, preview]) is preview


def test_cloud_gallery_pin_is_hashed_and_checked():
    event = Event(public_id="public-id", name="Pinned", pin_hash=pin_hash("123456"))

    assert pin_ok(event, "123456")
    assert not pin_ok(event, "000000")


def test_cloud_gallery_accepts_peppered_pin_hash(monkeypatch):
    monkeypatch.setenv("GALLERY_PIN_PEPPER", "shared-long-secret")
    event = Event(public_id="public-id", name="Pinned", pin_hash=pin_hash("123456"))
    assert pin_ok(event, "123456")
    assert not pin_ok(event, "654321")


def test_cloud_gallery_event_payload_includes_instagram_handle():
    event = Event(public_id="public-id", name="Photo day")
    settings = __import__("cloud.app.models", fromlist=["GallerySettings"]).GallerySettings(
        event_id="event-id", instagram_handle="studio_name"
    )
    assert event_out(event, settings)["gallery_settings"]["instagram_handle"] == "studio_name"


def test_cloud_gallery_cookie_uses_root_path_and_changes_with_pin():
    event = Event(public_id="public-id", name="Pinned", pin_hash=pin_hash("123456"))
    token = pin_cookie_value(event.public_id, event.pin_hash)
    assert cookie_pin_ok(event, token)

    event.pin_hash = pin_hash("654321")
    assert not cookie_pin_ok(event, token)

    request = Request({"type": "http", "scheme": "http", "method": "POST", "path": "/api/gallery/public-id/unlock", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("127.0.0.1", 1)})
    response = Response()
    event.pin_hash = pin_hash("123456")
    assert grant_pin_access(event, request, response, "123456")
    assert "Path=/" in response.headers["set-cookie"]


def test_cloud_sync_fails_closed_without_token(monkeypatch):
    monkeypatch.delenv("CLOUD_SYNC_TOKEN", raising=False)

    with pytest.raises(HTTPException) as exc:
        require_sync_token("")

    assert exc.value.status_code == 503


def test_cloud_sync_rejects_non_ascii_token_as_401(monkeypatch):
    monkeypatch.setenv("CLOUD_SYNC_TOKEN", "valid-token")
    with pytest.raises(HTTPException) as exc:
        require_sync_token("Bearer トークン")
    assert exc.value.status_code == 401
