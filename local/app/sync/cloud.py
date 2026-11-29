from __future__ import annotations

import json
import hashlib
import hmac
import logging
import os
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx

from ..config import settings
from ..database import SessionLocal
from ..models import Event, Photo, Setting
from ..security import hash_gallery_pin

log = logging.getLogger("photoflow")
_synced_event_hashes: dict[str, str] = {}
_synced_event_hashes_lock = threading.Lock()
_HTTP_CLIENT = httpx.Client(timeout=httpx.Timeout(connect=10, read=60, write=60, pool=10))


def _gallery_pin_hash(pin: str) -> str:
    if not pin:
        return ""
    pepper = os.getenv("GALLERY_PIN_PEPPER", "").encode("utf-8")
    if pepper:
        return "hmac256$" + hmac.new(pepper, pin.encode("utf-8"), hashlib.sha256).hexdigest()
    return hashlib.sha256(pin.encode("utf-8")).hexdigest()


class CloudSyncError(RuntimeError):
    pass


def cloud_api_url() -> str:
    configured = (os.getenv("CLOUD_API_URL", "") or settings.cloud_api_url).strip()
    if configured:
        return configured.rstrip("/")
    try:
        with SessionLocal() as db:
            row = db.get(Setting, "cloud_api_url")
            return (row.value if row and row.value else "").strip().rstrip("/")
    except Exception:
        return ""


def sync_headers() -> dict[str, str]:
    token = os.getenv("CLOUD_SYNC_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def enabled() -> bool:
    return bool(cloud_api_url())


def event_payload(event: Event) -> dict[str, Any]:
    try:
        gallery_settings = json.loads(event.gallery_json or "{}")
    except json.JSONDecodeError:
        gallery_settings = {}
    pin = str(gallery_settings.pop("optional_pin", "") or "").strip()
    for key in ("sponsor_name", "sponsor_logo", "sponsor_hashtag", "sponsor_promo", "sponsor_promo_link"):
        gallery_settings.pop(key, None)
    gallery_settings.setdefault("instagram_handle", "cs.bxxm")
    gallery_settings["pin_hash"] = pin if pin.startswith(("hmac256$", "sha256$")) else hash_gallery_pin(pin)
    photo_strip = gallery_settings.get("photo_strip") if isinstance(gallery_settings.get("photo_strip"), dict) else {}
    gallery_settings["photo_strip_enabled"] = bool(photo_strip.get("enabled"))
    gallery_settings["photo_strip_config_json"] = json.dumps(photo_strip, ensure_ascii=False, separators=(",", ":"))
    return {
        "public_id": event.public_id,
        "name": event.name,
        "event_date": event.event_date,
        "description": event.description,
        "gallery_settings": gallery_settings,
    }


def photo_payload(event: Event, photo: Photo) -> dict[str, Any]:
    filename = Path(photo.finished_path).name if photo.finished_path else ""
    filename = filename or photo.filename or f"{photo.id}.jpg"
    capture_id = (photo.capture_id or photo.id or filename).strip()
    storage_provider = (photo.storage_provider or "local").strip()
    storage_object_id = (photo.storage_object_id or "").strip()
    variants = []
    for kind, object_id in (
        ("finished", storage_object_id),
        ("preview", (photo.preview_object_id or "").strip()),
        ("thumbnail", (photo.thumbnail_object_id or "").strip()),
    ):
        if object_id:
            variants.append({
                "kind": kind,
                "storage_provider": storage_provider,
                "storage_object_id": object_id,
                "width": 0,
                "height": 0,
            })
    return {
        "public_id": event.public_id,
        "local_photo_id": photo.id,
        "filename": filename[:260],
        "capture_id": capture_id[:220],
        "storage_provider": storage_provider[:60],
        "storage_object_id": storage_object_id[:300],
        "published": bool(photo.published),
        "hidden": bool(photo.hidden),
        "variants": variants,
    }


def post(path: str, payload: dict[str, Any], *, strict: bool = False) -> bool:
    base = cloud_api_url()
    if not base:
        if strict:
            raise CloudSyncError("Cloud API is not configured")
        return False
    with nullcontext(_HTTP_CLIENT) as client:
        try:
            response = client.post(f"{base}{path}", json=payload, headers=sync_headers())
            response.raise_for_status()
            return True
        except httpx.HTTPStatusError as exc:
            body = (exc.response.text or "").strip().replace("\r", " ").replace("\n", " ")[:800]
            log.warning(
                "Cloud sync failed for %s (status=%s, response=%s): %s",
                path,
                exc.response.status_code,
                body or "<empty>",
                exc,
            )
            if strict:
                raise CloudSyncError(f"Cloud sync failed for {path} (HTTP {exc.response.status_code}): {body or exc}") from exc
            return False
        except Exception as exc:
            log.warning("Cloud sync failed for %s: %s", path, exc)
            if strict:
                raise CloudSyncError(f"Cloud sync failed for {path}: {exc}") from exc
            return False


def delete(path: str, *, strict: bool = False) -> bool:
    base = cloud_api_url()
    if not base:
        if strict:
            raise CloudSyncError("Cloud API is not configured")
        return False
    with nullcontext(_HTTP_CLIENT) as client:
        try:
            response = client.delete(f"{base}{path}", headers=sync_headers())
            response.raise_for_status()
            return True
        except Exception as exc:
            log.warning("Cloud delete failed for %s: %s", path, exc)
            if strict:
                raise CloudSyncError(f"Cloud delete failed for {path}: {exc}") from exc
            return False


def sync_event(event: Event, *, strict: bool = False) -> bool:
    payload = event_payload(event)
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    with _synced_event_hashes_lock:
        if _synced_event_hashes.get(event.public_id) == fingerprint:
            return True
    ok = post("/api/sync/event", payload, strict=strict)
    if ok:
        with _synced_event_hashes_lock:
            _synced_event_hashes[event.public_id] = fingerprint
    return ok


def sync_card_template(event: Event, *, strict: bool = False) -> bool:
    base = cloud_api_url()
    path = Path(event.root_path) / "CACHE" / "card-template.png"
    if not base or not path.is_file():
        if strict:
            raise CloudSyncError("Card template or Cloud API is unavailable")
        return False
    try:
        try:
            enabled_value = bool(json.loads(event.gallery_json or "{}").get("card_maker_enabled"))
        except (json.JSONDecodeError, TypeError):
            enabled_value = False
        with nullcontext(_HTTP_CLIENT) as client, path.open("rb") as template:
            response = client.post(
                f"{base}/api/sync/events/{event.public_id}/card-template",
                files={"template": (path.name, template, "image/png")},
                data={"enabled": str(enabled_value).lower()},
                headers=sync_headers(),
            )
            response.raise_for_status()
            return True
    except Exception as exc:
        log.warning("Cloud card template sync failed for %s: %s", event.public_id, exc)
        if strict:
            raise CloudSyncError(f"Cloud card template sync failed: {exc}") from exc
        return False


def sync_photo_strip_asset(event: Event, theme_id: str, photo_count: int, *, strict: bool = False) -> bool:
    base = cloud_api_url()
    path = Path(event.root_path) / "CACHE" / "photo-strip" / theme_id / f"{photo_count}.png"
    if not base or photo_count not in (2, 3, 4) or not path.is_file():
        if strict:
            raise CloudSyncError("Photo Strip layout asset or Cloud API is unavailable")
        return False
    try:
        # Workers can run SYNC_EVENT and asset jobs concurrently; post the latest
        # config first so Cloud validates the uploaded PNG against current slots.
        if not sync_event(event, strict=True):
            raise CloudSyncError("Photo Strip theme config could not be synced")
        with nullcontext(_HTTP_CLIENT) as client, path.open("rb") as template:
            response = client.post(
                f"{base}/api/sync/events/{event.public_id}/photo-strip-asset",
                files={"template": (path.name, template, "image/png")},
                data={"theme_id": theme_id, "photo_count": str(photo_count)},
                headers=sync_headers(),
            )
            response.raise_for_status()
            return True
    except Exception as exc:
        log.warning("Cloud Photo Strip layout sync failed for %s (%s images): %s", event.public_id, photo_count, exc)
        if strict:
            raise CloudSyncError(f"Cloud Photo Strip layout sync failed: {exc}") from exc
        return False


def delete_photo_strip_asset(event: Event, theme_id: str, photo_count: int, *, strict: bool = False) -> bool:
    base = cloud_api_url()
    if not base:
        if strict:
            raise CloudSyncError("Cloud API is not configured")
        return False
    try:
        with nullcontext(_HTTP_CLIENT) as client:
            response = client.delete(
                f"{base}/api/sync/events/{event.public_id}/photo-strip-asset",
                params={"theme_id": theme_id, "photo_count": photo_count},
                headers=sync_headers(),
            )
            response.raise_for_status()
            return True
    except Exception as exc:
        log.warning("Cloud Photo Strip layout delete failed for %s: %s", event.public_id, exc)
        if strict:
            raise CloudSyncError(f"Cloud Photo Strip layout delete failed: {exc}") from exc
        return False


def sync_photo(event: Event, photo: Photo, *, strict: bool = False) -> bool:
    event_ok = sync_event(event, strict=strict)
    photo_ok = post("/api/sync/photo", photo_payload(event, photo), strict=strict)
    return event_ok and photo_ok


def delete_cloud_event(public_id: str, *, strict: bool = False) -> bool:
    return delete(f"/api/sync/event/{public_id}", strict=strict)


def list_cloud_event_index(*, strict: bool = False) -> list[dict[str, Any]]:
    """Fetch only event IDs and published photo IDs for lightweight repair checks."""
    base = cloud_api_url()
    if not base:
        if strict:
            raise CloudSyncError("Cloud API is not configured")
        return []
    try:
        with nullcontext(_HTTP_CLIENT) as client:
            response = client.get(f"{base}/api/sync/events/index", headers=sync_headers())
            if response.status_code == 404:
                # Older Cloud deployments do not have the compact index yet.
                legacy = list_cloud_events(strict=strict)
                return [
                    {
                        "public_id": event.get("public_id"),
                        "photo_ids": [
                            photo.get("local_photo_id")
                            for photo in event.get("photos", [])
                            if isinstance(photo, dict) and photo.get("published") is True
                        ],
                    }
                    for event in legacy
                    if isinstance(event, dict)
                ]
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("Cloud returned an invalid event index")
            return rows
    except Exception as exc:
        log.warning("Could not load cloud event index: %s", exc)
        if strict:
            raise CloudSyncError(f"Cloud event index failed: {exc}") from exc
        return []


def list_cloud_events(*, strict: bool = False, updated_since: str | None = None) -> list[dict[str, Any]]:
    base = cloud_api_url()
    if not base:
        if strict:
            raise CloudSyncError("Cloud API is not configured")
        return []
    try:
        headers = sync_headers()
        result: list[dict[str, Any]] = []
        with nullcontext(_HTTP_CLIENT) as client:
            offset = 0
            while True:
                params = {"offset": offset, "limit": 100}
                if updated_since:
                    params["updated_since"] = updated_since
                response = client.get(f"{base}/api/sync/events", params=params, headers=headers)
                response.raise_for_status()
                events = response.json()
                if not isinstance(events, list):
                    raise ValueError("Cloud returned an invalid event list")
                for event in events:
                    if not isinstance(event, dict):
                        raise ValueError("Cloud returned an invalid event")
                    event["photos"] = []
                    photo_offset = 0
                    while True:
                        photos_response = client.get(
                            f"{base}/api/sync/events/{event['public_id']}/photos",
                            params={"offset": photo_offset, "limit": 200},
                            headers=headers,
                        )
                        photos_response.raise_for_status()
                        photos = photos_response.json()
                        if not isinstance(photos, list):
                            raise ValueError("Cloud returned an invalid photo list")
                        event["photos"].extend(photos)
                        photo_offset += len(photos)
                        if len(photos) < 200:
                            break
                    result.append(event)
                offset += len(events)
                if len(events) < 100:
                    break
        return result
    except Exception as exc:
        log.warning("Could not load cloud events: %s", exc)
        if strict:
            raise CloudSyncError(f"Cloud event listing failed: {exc}") from exc
        return []


def fetch_cloud_events(*, strict: bool = False) -> list[dict[str, Any]]:
    """Read cloud events with the private sync token (legacy alias)."""
    return list_cloud_events(strict=strict)
