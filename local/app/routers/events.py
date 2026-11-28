from __future__ import annotations

import json
import math
import os
import secrets
import shutil
from datetime import datetime
from pathlib import Path

import qrcode
from functools import lru_cache
from io import BytesIO
from threading import Lock
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageChops
from io import BytesIO
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models import Event, Job, Photo, Setting, Upload
from ..schemas.local import EventCreate, EventOut
from ..security import COOKIE_NAME, auth_enabled, valid_session
from ..security import hash_gallery_pin
from ..queue.worker import recover_publish_jobs
from ..sync.cloud import CloudSyncError, delete_cloud_event, enabled as cloud_sync_enabled
from ..utils.files import atomic_json, safe_slug, sha256_file
from ..utils.local_paths import ensure_event_root
from ..utils.public_url import public_gallery_url
from ..watcher.service import watcher_manager

router = APIRouter(prefix="/api/events", tags=["events"])


EVENT_DIRS = ["INCOMING", "ORIGINAL", "PROCESSING", "FINISHED", "THUMBNAILS", "PREVIEWS", "FAILED", "CACHE"]
PHOTO_STRIP_COUNTS = (2, 3, 4)


def gallery_url(db: Session, public_id: str) -> str:
    return public_gallery_url(db, public_id)


def enqueue_unique_job(db: Session, event_id: str, job_type: str, photo_id: str | None = None, priority: int = 60) -> None:
    pending = db.query(Job).filter(
        Job.event_id == event_id,
        Job.photo_id == photo_id,
        Job.type == job_type,
        Job.state.in_(["QUEUED", "RETRYING", "PROCESSING"]),
    ).first()
    if not pending:
        db.add(Job(event_id=event_id, photo_id=photo_id, type=job_type, priority=priority))


def enqueue_reprocess_job(db: Session, event_id: str, photo_id: str, priority: int = 15) -> None:
    # A currently running process cannot be interrupted. Supersede only queued
    # retries and always schedule a fresh pass so it picks up newly uploaded
    # frame assets when the older worker finishes.
    db.query(Job).filter(
        Job.event_id == event_id,
        Job.photo_id == photo_id,
        Job.type == "PROCESS_PHOTO",
        Job.state.in_(["QUEUED", "RETRYING"]),
    ).update({Job.state: "CANCELLED", Job.error: "Superseded by a newer reprocess request"}, synchronize_session=False)
    db.add(Job(event_id=event_id, photo_id=photo_id, type="PROCESS_PHOTO", priority=priority))


def to_out(db: Session, event: Event) -> EventOut:
    return EventOut(
        id=event.id,
        public_id=event.public_id,
        name=event.name,
        status=event.status,
        root_path=event.root_path,
        incoming_path=event.incoming_path,
        gallery_url=gallery_url(db, event.public_id),
    )


def event_drive_required(event: Event) -> bool:
    try:
        drive = json.loads(event.drive_json or "{}")
    except json.JSONDecodeError:
        drive = {}
    return bool(drive.get("upload_finished_photos"))


def gallery_settings(event: Event) -> dict:
    try:
        return json.loads(event.gallery_json or "{}")
    except json.JSONDecodeError:
        return {}


def default_photo_strip_slots(photo_count: int) -> list[dict[str, float]]:
    if photo_count == 4:
        return [{"x": .12, "y": round(.16 + index * .19, 4), "width": .76, "height": .165} for index in range(photo_count)]
    heights = {2: .27, 3: .205, 4: .165}
    gaps = {2: .07, 3: .05, 4: .025}
    height, gap = heights[photo_count], gaps[photo_count]
    total = photo_count * height + (photo_count - 1) * gap
    top = (1 - total) / 2
    return [{"x": .12, "y": round(top + index * (height + gap), 4), "width": .76, "height": height} for index in range(photo_count)]


def normalize_photo_strip_theme(raw: object, existing: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        raise HTTPException(422, "ธีม Photo Strip ต้องเป็นข้อมูล object")
    theme_id = str(raw.get("id") or (existing or {}).get("id") or "").strip()
    if not theme_id or len(theme_id) > 64 or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in theme_id):
        raise HTTPException(422, "รหัสธีมไม่ถูกต้อง")
    name = str(raw.get("name") or "").strip()
    description = str(raw.get("description") or "").strip()
    if not name or len(name) > 80 or len(description) > 300:
        raise HTTPException(422, "กรุณาระบุชื่อธีม (ไม่เกิน 80 ตัวอักษร) และคำอธิบายไม่เกิน 300 ตัวอักษร")
    colors = {}
    for key, default in (("background_color", "#FFFFFF"), ("accent_color", "#E98672"), ("text_color", "#33283F")):
        value = str(raw.get(key) or (existing or {}).get(key) or default).upper()
        if len(value) != 7 or value[0] != "#" or any(ch not in "0123456789ABCDEF" for ch in value[1:]):
            raise HTTPException(422, f"สี {key} ต้องอยู่ในรูปแบบ #RRGGBB")
        colors[key] = value
    caption = str(raw.get("caption") or (existing or {}).get("caption") or "").strip()
    if len(caption) > 100:
        raise HTTPException(422, "ข้อความบน Photo Strip ต้องไม่เกิน 100 ตัวอักษร")
    incoming_layouts = raw.get("layouts") if isinstance(raw.get("layouts"), dict) else {}
    old_layouts = (existing or {}).get("layouts", {})
    layouts: dict[str, dict] = {}
    for count in PHOTO_STRIP_COUNTS:
        key = str(count)
        incoming = incoming_layouts.get(key) if isinstance(incoming_layouts.get(key), dict) else {}
        old = old_layouts.get(key) if isinstance(old_layouts, dict) and isinstance(old_layouts.get(key), dict) else {}
        slots_raw = incoming.get("slots", old.get("slots", default_photo_strip_slots(count)))
        if not isinstance(slots_raw, list) or len(slots_raw) != count:
            raise HTTPException(422, f"Layout {count} ภาพต้องมีช่องภาพ {count} ช่อง")
        slots = []
        for slot in slots_raw:
            if not isinstance(slot, dict):
                raise HTTPException(422, "ตำแหน่งช่องภาพไม่ถูกต้อง")
            normalized = {}
            for key_name in ("x", "y", "width", "height"):
                value = slot.get(key_name)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                    raise HTTPException(422, "ค่าตำแหน่งช่องภาพต้องเป็นตัวเลข")
                normalized[key_name] = float(value)
            if normalized["x"] < 0 or normalized["y"] < 0 or normalized["width"] <= 0 or normalized["height"] <= 0 or normalized["x"] + normalized["width"] > 1 or normalized["y"] + normalized["height"] > 1:
                raise HTTPException(422, "ช่องภาพต้องอยู่ภายในขอบเขตของ Photo Strip")
            slots.append(normalized)
        for index, first in enumerate(slots):
            for second in slots[index + 1:]:
                overlap_x = min(first["x"] + first["width"], second["x"] + second["width"]) - max(first["x"], second["x"])
                overlap_y = min(first["y"] + first["height"], second["y"] + second["height"]) - max(first["y"], second["y"])
                if overlap_x > .005 and overlap_y > .005:
                    raise HTTPException(422, f"ช่องภาพใน Layout {count} ภาพห้ามซ้อนทับกัน")
        layouts[key] = {"slots": slots, "template_name": str(incoming.get("template_name") or old.get("template_name") or "")[:160]}
    return {"id": theme_id, "name": name, "description": description, **colors, "caption": caption, "layouts": layouts}


def can_publish_from_disk(photo: Photo) -> bool:
    return bool(photo.finished_path and photo.preview_path and photo.thumbnail_path)


def required_uploads_done(db: Session, photo_id: str) -> bool:
    required = {"finished", "preview", "thumbnail"}
    uploaded = {
        row.variant
        for row in db.query(Upload).filter(
            Upload.photo_id == photo_id,
            Upload.variant.in_(required),
            Upload.state == "UPLOADED",
            Upload.object_id != "",
        )
    }
    return required.issubset(uploaded)


def ensure_photo(event_id: str, photo_id: str, db: Session) -> Photo:
    photo = db.get(Photo, photo_id)
    if not photo or photo.event_id != event_id:
        raise HTTPException(404, "Photo not found")
    return photo


def event_preflight(db: Session, event: Event) -> dict:
    checks: list[dict] = []
    incoming = Path(event.incoming_path)
    checks.append({"key": "incoming_folder", "ok": incoming.exists(), "required": True, "message": str(incoming)})
    if incoming.exists():
        try:
            probe = incoming / f".momentlink_preflight_{secrets.token_hex(8)}"
            try:
                with probe.open("x", encoding="utf-8") as handle:
                    handle.write("ok")
            finally:
                probe.unlink(missing_ok=True)
            checks.append({"key": "incoming_writable", "ok": True, "required": True, "message": "INCOMING is writable"})
        except OSError as exc:
            checks.append({"key": "incoming_writable", "ok": False, "required": True, "message": str(exc)})
        usage = shutil.disk_usage(incoming)
        checks.append({"key": "disk_space", "ok": usage.free > 2 * 1024 * 1024 * 1024, "required": True, "message": f"{round(usage.free / 1024 / 1024 / 1024, 1)} GB free"})

    public_url = gallery_url(db, event.public_id)
    local_only = "127.0.0.1" in public_url or "localhost" in public_url
    checks.append({
        "key": "public_gallery_url",
        "ok": not local_only,
        "required": True,
        "message": public_url if not local_only else (
            "ลิงก์แกลเลอรีชี้ไป localhost ซึ่งแขกเปิดจากอุปกรณ์อื่นไม่ได้; "
            "ตั้ง PUBLIC_GALLERY_BASE_URL ในไฟล์ .env เป็น URL สาธารณะของ Gallery แล้ว restart แอป"
        ),
    })

    frame_settings = gallery_settings(event)
    if frame_settings.get("photobooth_frame_enabled"):
        frame_cache = Path(event.root_path) / "CACHE"
        for orientation, label in (("portrait", "แนวตั้ง"), ("landscape", "แนวนอน")):
            frame_path = frame_cache / f"photobooth-frame-{orientation}.png"
            exists = frame_path.is_file()
            frame_details = ""
            if exists:
                try:
                    with Image.open(frame_path) as frame_image:
                        frame_image.verify()
                    with Image.open(frame_path) as frame_image:
                        frame_details = f" · {frame_image.width} × {frame_image.height} px"
                        if frame_image.format != "PNG":
                            exists = False
                            frame_details += " · ไฟล์ไม่ใช่ PNG"
                        detected_orientation = "landscape" if frame_image.width >= frame_image.height else "portrait"
                        has_transparency = "A" in frame_image.getbands() and frame_image.getchannel("A").getextrema()[0] < 255
                        if exists and detected_orientation != orientation:
                            exists = False
                            frame_details += " · ทิศทางไม่ตรงกับช่อง"
                        elif exists and not has_transparency:
                            exists = False
                            frame_details += " · ไม่มีพื้นหลังโปร่งใส"
                except Exception:
                    exists = False
                    frame_details = " · เปิดไฟล์ไม่ได้"
            checks.append({
                "key": f"photobooth_frame_{orientation}",
                "ok": exists,
                "required": True,
                "message": f"กรอบ{label} {'พร้อมใช้' if exists else 'ยังไม่ได้อัปโหลดหรือไฟล์เสีย'}: {frame_path.name}{frame_details}",
            })

    drive_required = event_drive_required(event)
    google_connected = bool(db.get(Setting, "google_refresh_token") and db.get(Setting, "google_refresh_token").value)
    checks.append({
        "key": "google_drive",
        "ok": google_connected if drive_required else True,
        "required": drive_required,
        "message": "connected" if google_connected else "not connected",
    })
    failed = [check for check in checks if check["required"] and not check["ok"]]
    return {"ok": not failed, "checks": checks, "failed": failed}


def read_event_payload(folder: Path) -> dict:
    marker = folder / "event.json"
    if not marker.exists():
        raise HTTPException(400, "event.json not found")
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"Cannot read event.json: {exc}")


def import_finished_photos(db: Session, event: Event) -> int:
    root = Path(event.root_path)
    finished_dir = root / "FINISHED"
    if not finished_dir.exists():
        return 0
    count = 0
    for finished in sorted(finished_dir.glob("*")):
        if not finished.is_file() or finished.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            continue
        checksum = sha256_file(finished)
        if db.query(Photo).filter(Photo.event_id == event.id, Photo.checksum == checksum).first():
            continue
        thumb = root / "THUMBNAILS" / f"{finished.stem}.jpg"
        preview = root / "PREVIEWS" / f"{finished.stem}.jpg"
        original = root / "ORIGINAL" / finished.name
        photo = Photo(
            event_id=event.id,
            capture_id=finished.stem,
            filename=finished.name,
            original_path=str(original) if original.exists() else str(finished),
            checksum=checksum,
            file_size=finished.stat().st_size,
            mime_type="image/jpeg",
            status="QUEUED",
            published=False,
        )
        db.add(photo)
        db.flush()
        db.add(Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO", priority=20))
        count += 1
    return count


def import_event_folder(db: Session, folder: Path) -> tuple[Event | None, int]:
    data = read_event_payload(folder)
    payload = data.get("event") or {}
    paths = data.get("paths") or {}
    event_id = str(data.get("id") or "").strip()
    public_id = str(data.get("public_id") or "").strip() or secrets.token_urlsafe(24)
    existing = db.get(Event, event_id) if event_id else None
    if existing:
        return existing, import_finished_photos(db, existing)
    if db.query(Event).filter(Event.public_id == public_id).first():
        public_id = secrets.token_urlsafe(24)
    name = str(payload.get("name") or folder.name).strip()
    event = Event(
        id=event_id or secrets.token_hex(16),
        public_id=public_id,
        name=name,
        description=str(payload.get("description") or ""),
        event_date=str(payload.get("event_date") or ""),
        slug=safe_slug(name),
        status="IMPORTED",
        root_path=str(folder),
        incoming_path=str(paths.get("incoming") or folder / "INCOMING"),
        preset_id="neutral",
        processing_profile="Passthrough",
        auto_correction_json="{}",
        gallery_json=json.dumps(payload.get("gallery") or {}),
        drive_json=json.dumps(payload.get("drive") or {}),
    )
    db.add(event)
    db.flush()
    return event, import_finished_photos(db, event)


def import_cloud_events(db: Session, rows: list[dict]) -> dict[str, int]:
    """Idempotently mirror cloud event/photo metadata without copying originals."""
    created = updated = photo_count = 0
    root = ensure_event_root(db)
    for remote in rows:
        public_id = str(remote.get("public_id") or "").strip()
        name = str(remote.get("name") or "").strip()
        if not public_id or not name or len(name) > 180:
            continue
        event = db.query(Event).filter(Event.public_id == public_id).first()
        if event and not gallery_settings(event).get("cloud_mirror"):
            continue
        if not event:
            slug = safe_slug(name)
            folder = root / f"cloud_{slug}_{secrets.token_hex(4)}"
            for dirname in EVENT_DIRS:
                (folder / dirname).mkdir(parents=True, exist_ok=True)
            event = Event(
                public_id=public_id,
                name=name,
                description=str(remote.get("description") or "")[:10000],
                event_date=str(remote.get("event_date") or "")[:20],
                slug=slug,
                status="CLOUD",
                root_path=str(folder),
                incoming_path=str(folder / "INCOMING"),
                preset_id="neutral",
                processing_profile="Passthrough",
                auto_correction_json="{}",
                gallery_json=json.dumps({"cloud_mirror": True, **(remote.get("gallery_settings") if isinstance(remote.get("gallery_settings"), dict) else {})}),
                drive_json="{}",
            )
            db.add(event)
            db.flush()
            atomic_json(folder / "event.json", {"id": event.id, "public_id": public_id, "event": {"name": name}, "paths": {"root": str(folder), "incoming": str(folder / "INCOMING")}, "source": "cloud"})
            created += 1
        else:
            event.name = name
            event.description = str(remote.get("description") or "")[:10000]
            event.event_date = str(remote.get("event_date") or "")[:20]
            settings_payload = remote.get("gallery_settings") if isinstance(remote.get("gallery_settings"), dict) else {}
            settings_payload["cloud_mirror"] = True
            event.gallery_json = json.dumps(settings_payload)
            updated += 1

        existing = {photo.capture_id: photo for photo in db.query(Photo).filter(Photo.event_id == event.id).all()}
        for item in remote.get("photos") if isinstance(remote.get("photos"), list) else []:
            if not isinstance(item, dict):
                continue
            capture_id = str(item.get("local_photo_id") or "").strip()[:220]
            filename = str(item.get("filename") or "").strip()[:260]
            if not capture_id or not filename:
                continue
            photo = existing.get(capture_id)
            if not photo:
                photo = Photo(event_id=event.id, capture_id=capture_id, filename=filename, checksum=secrets.token_hex(32), status="PUBLISHED" if item.get("published") else "CLOUD", published=item.get("published") is True, hidden=item.get("hidden") is True)
                db.add(photo)
                db.flush()
                photo_count += 1
            photo.storage_provider = str(item.get("storage_provider") or "")[:60]
            photo.storage_object_id = str(item.get("storage_object_id") or "")[:300]
    db.commit()
    return {"created": created, "updated": updated, "photos": photo_count}


@router.get("")
def list_events(db: Session = Depends(get_db)):
    events = db.query(Event).order_by(Event.created_at.desc()).all()
    return [to_out(db, e) for e in events]


@router.post("/sync-cloud")
def sync_cloud_now(db: Session = Depends(get_db)):
    from ..sync.cloud import CloudSyncError, list_cloud_events

    try:
        result = import_cloud_events(db, list_cloud_events(strict=True))
    except CloudSyncError as exc:
        raise HTTPException(502, f"ดึงรายการ Event จาก Cloud ไม่สำเร็จ: {exc}") from exc
    return {"ok": True, **result}


@router.get("/importable")
def importable_events(root_path: str = "", db: Session = Depends(get_db)):
    root = Path(root_path).expanduser() if root_path.strip() else ensure_event_root(db)
    if not root.exists() or not root.is_dir():
        raise HTTPException(404, "Root folder not found")
    rows = []
    for marker in sorted(root.glob("*/event.json")):
        folder = marker.parent
        try:
            data = read_event_payload(folder)
        except HTTPException:
            continue
        event_id = str(data.get("id") or "")
        payload = data.get("event") or {}
        exists = bool(event_id and db.get(Event, event_id))
        rows.append({
            "id": event_id,
            "name": str(payload.get("name") or folder.name),
            "path": str(folder),
            "exists": exists,
            "finished_photos": len([p for p in (folder / "FINISHED").glob("*") if p.is_file()]) if (folder / "FINISHED").exists() else 0,
        })
    return {"root_path": str(root), "events": rows}


@router.post("/import-local")
def import_local_events(payload: dict[str, str] | None = None, db: Session = Depends(get_db)):
    payload = payload or {}
    root = Path(payload.get("root_path") or "").expanduser() if (payload.get("root_path") or "").strip() else ensure_event_root(db)
    event_folder = (payload.get("event_folder") or "").strip()
    folders = [Path(event_folder).expanduser()] if event_folder else [marker.parent for marker in sorted(root.glob("*/event.json"))]
    imported = []
    for folder in folders:
        if not folder.exists():
            continue
        event, photos = import_event_folder(db, folder.resolve())
        if event:
            imported.append({"id": event.id, "name": event.name, "path": event.root_path, "photos": photos})
    db.commit()
    return {"ok": True, "imported": imported}


@router.post("", response_model=EventOut)
def create_event(payload: EventCreate, db: Session = Depends(get_db)):
    public_id = secrets.token_urlsafe(24)
    slug = safe_slug(payload.name)
    suffix = secrets.token_hex(4)
    root = ensure_event_root(db) / f"{slug}_{suffix}"
    for dirname in EVENT_DIRS:
        (root / dirname).mkdir(parents=True, exist_ok=True)

    event = Event(
        public_id=public_id,
        name=payload.name.strip(),
        description=payload.description,
        event_date=payload.event_date,
        slug=slug,
        root_path=str(root),
        incoming_path=str(root / "INCOMING"),
        preset_id="neutral",
        processing_profile="Passthrough",
        auto_correction_json="{}",
        gallery_json=json.dumps({**payload.gallery.model_dump(), "optional_pin": hash_gallery_pin(payload.gallery.optional_pin)}, ensure_ascii=False),
        drive_json=payload.drive.model_dump_json(),
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    atomic_json(
        root / "event.json",
        {
            "id": event.id,
            "public_id": event.public_id,
            "event": payload.model_dump(),
            "paths": {"root": event.root_path, "incoming": event.incoming_path},
            "gallery_url": gallery_url(db, event.public_id),
            "created_at": datetime.utcnow().isoformat() + "Z",
        },
    )
    make_qr(db, event)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
        db.commit()
    return to_out(db, event)


@router.post("/{event_id}/photobooth-frame")
async def upload_photobooth_frame(
    event_id: str,
    frame: UploadFile = File(...),
    orientation: str = "landscape",
    db: Session = Depends(get_db),
):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    if orientation not in {"landscape", "portrait"}:
        raise HTTPException(422, "Frame orientation must be landscape or portrait")
    if not (frame.filename or "").lower().endswith(".png"):
        raise HTTPException(415, "กรอบโฟโต้บูทต้องเป็นไฟล์ PNG ที่มีพื้นหลังโปร่งใส")
    content = await frame.read(20 * 1024 * 1024 + 1)
    if len(content) > 20 * 1024 * 1024:
        raise HTTPException(413, "ไฟล์กรอบต้องมีขนาดไม่เกิน 20 MB")
    try:
        with Image.open(BytesIO(content)) as source:
            if source.format != "PNG":
                raise HTTPException(415, "รองรับเฉพาะไฟล์ PNG")
            source.load()
            rgba = source.convert("RGBA")
            detected_orientation = "landscape" if rgba.width >= rgba.height else "portrait"
            if detected_orientation != orientation:
                expected = "แนวนอน" if orientation == "landscape" else "แนวตั้ง"
                raise HTTPException(422, f"ไฟล์นี้เป็นกรอบ{('แนวนอน' if detected_orientation == 'landscape' else 'แนวตั้ง')} แต่ระบุเป็นกรอบ{expected}")
            if min(rgba.getchannel("A").getextrema()) == 255:
                raise HTTPException(422, "PNG ต้องมีส่วนโปร่งใสเพื่อให้เห็นภาพถ่ายด้านใน")
            if rgba.width < 300 or rgba.height < 300 or rgba.width > 8000 or rgba.height > 8000:
                raise HTTPException(422, "ขนาดกรอบต้องอยู่ระหว่าง 300 ถึง 8000 พิกเซลต่อด้าน")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "อ่านไฟล์ PNG ไม่ได้ กรุณาเลือกไฟล์กรอบที่ถูกต้อง") from exc

    frame_path = Path(event.root_path) / "CACHE" / f"photobooth-frame-{orientation}.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    # Two orientations can be uploaded during the same submit. Give each
    # request a private temp file so parallel requests cannot overwrite or
    # replace one another's staged PNG.
    temp_path = frame_path.with_name(f".{frame_path.stem}-{secrets.token_hex(8)}.tmp.png")
    try:
        rgba.save(temp_path, format="PNG", optimize=True)
        temp_path.replace(frame_path)
    finally:
        temp_path.unlink(missing_ok=True)
    gallery = gallery_settings(event)
    gallery["photobooth_frame_enabled"] = True
    gallery["photobooth_frame_auto_orientation"] = True
    event.gallery_json = json.dumps(gallery)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
    db.commit()
    return {"ok": True, "orientation": orientation, "filename": frame_path.name, "width": rgba.width, "height": rgba.height}


@router.post("/{event_id}/card-template")
async def upload_card_template(
    event_id: str,
    template: UploadFile = File(...),
    enabled: bool = Form(True),
    db: Session = Depends(get_db),
):
    raise HTTPException(404, "Card templates are no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    if not (template.filename or "").lower().endswith(".png"):
        raise HTTPException(415, "เทมเพลตการ์ดต้องเป็นไฟล์ PNG โปร่งใส")
    content = await template.read(8 * 1024 * 1024 + 1)
    if len(content) > 8 * 1024 * 1024:
        raise HTTPException(413, "ไฟล์เทมเพลตต้องมีขนาดไม่เกิน 8 MB")
    try:
        with Image.open(BytesIO(content)) as source:
            if source.format != "PNG":
                raise HTTPException(415, "รองรับเฉพาะเทมเพลต PNG")
            if min(source.size) < 300 or max(source.size) > 5000 or source.width >= source.height:
                raise HTTPException(422, "เทมเพลตต้องเป็นแนวตั้ง ขนาด 300–5000 พิกเซล และสูงกว่ากว้าง")
            source.load()
            rgba = source.convert("RGBA")
            preview = rgba.resize((100, 100))
            alpha = preview.getchannel("A")
            preview_pixels = preview.load()
            transparent_slots = []
            white_slots = []
            for cy in (.2425,.4325,.6225,.8125):
                sample = alpha.crop((35, round((cy-.05)*100), 65, round((cy+.05)*100)))
                transparent_slots.append(sum(value < 40 for value in sample.getdata()) >= sample.width * sample.height * .6)
                x0, x1 = 35, 65
                y0, y1 = round((cy-.05)*100), round((cy+.05)*100)
                white_count = sum(
                    preview_pixels[x, y][3] >= 240
                    and min(preview_pixels[x, y][:3]) >= 248
                    for y in range(y0, y1) for x in range(x0, x1)
                )
                white_slots.append(white_count >= (x1-x0)*(y1-y0)*.6)
            if not all(transparent_slots) and not all(white_slots):
                raise HTTPException(422, "เทมเพลตต้องมี 4 ช่องภาพโปร่งใสเรียงลงมาตรงกลาง หรือช่องสีขาวที่ระบบจะตัดให้อัตโนมัติ")
            if all(white_slots):
                # Canva exports from plans without transparent PNG export can use a white page.
                # Remove the white page, then cut the four fixed photo apertures to alpha.
                red, green, blue = rgba.convert("RGB").split()
                white_mask = ImageChops.darker(ImageChops.darker(red, green), blue).point(lambda value: 255 if value >= 252 else 0)
                rgba.putalpha(ImageChops.multiply(rgba.getchannel("A"), ImageChops.invert(white_mask)))
                cutouts = rgba.getchannel("A")
                for index in range(4):
                    top = .16 + index * .19
                    cutouts.paste(0, (round(.125*rgba.width), round((top+.005)*rgba.height), round(.875*rgba.width), round((top+.160)*rgba.height)))
                rgba.putalpha(cutouts)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "อ่านไฟล์ PNG ไม่ได้ กรุณาเลือกเทมเพลตที่ถูกต้อง") from exc

    template_path = Path(event.root_path) / "CACHE" / "card-template.png"
    template_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = template_path.with_suffix(".tmp.png")
    rgba.save(temp_path, format="PNG", optimize=True)
    temp_path.replace(template_path)
    gallery = gallery_settings(event)
    gallery["card_maker_enabled"] = enabled
    gallery["card_template_name"] = Path((template.filename or "การ์ด.png").replace("\\", "/")).name[:160]
    event.gallery_json = json.dumps(gallery, ensure_ascii=False)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
        enqueue_unique_job(db, event.id, "SYNC_CARD_TEMPLATE", priority=45)
    db.commit()
    return {"ok": True, "filename": gallery["card_template_name"], "width": rgba.width, "height": rgba.height}


@router.get("/{event_id}/photo-strip")
def get_photo_strip_settings(event_id: str, db: Session = Depends(get_db)):
    raise HTTPException(404, "Photo Strip is no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    gallery = gallery_settings(event)
    config = gallery.get("photo_strip") if isinstance(gallery.get("photo_strip"), dict) else {}
    themes = config.get("themes") if isinstance(config.get("themes"), list) else []
    result = []
    for theme in themes:
        if not isinstance(theme, dict):
            continue
        item = dict(theme)
        layouts = item.get("layouts") if isinstance(item.get("layouts"), dict) else {}
        for count in PHOTO_STRIP_COUNTS:
            layout = layouts.get(str(count)) if isinstance(layouts.get(str(count)), dict) else {}
            layout["asset_present"] = (Path(event.root_path) / "CACHE" / "photo-strip" / item["id"] / f"{count}.png").is_file()
            layouts[str(count)] = layout
        item["layouts"] = layouts
        result.append(item)
    return {"enabled": bool(config.get("enabled")), "active_theme_id": str(config.get("active_theme_id") or ""), "themes": result}


@router.get("/{event_id}/photo-strip/themes/{theme_id}/layouts/{photo_count}.png")
def preview_photo_strip_layout(event_id: str, theme_id: str, photo_count: int, db: Session = Depends(get_db)):
    raise HTTPException(404, "Photo Strip is no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    if photo_count not in PHOTO_STRIP_COUNTS:
        raise HTTPException(404, "Photo Strip layout not found")
    gallery = gallery_settings(event)
    config = gallery.get("photo_strip") if isinstance(gallery.get("photo_strip"), dict) else {}
    themes = config.get("themes") if isinstance(config.get("themes"), list) else []
    theme = next((item for item in themes if isinstance(item, dict) and item.get("id") == theme_id), None)
    if not theme or not theme.get("layouts", {}).get(str(photo_count), {}).get("template_name"):
        raise HTTPException(404, "Photo Strip layout not found")
    path = Path(event.root_path) / "CACHE" / "photo-strip" / theme_id / f"{photo_count}.png"
    if not path.is_file():
        raise HTTPException(404, "Photo Strip layout file not found")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=60"})


@router.put("/{event_id}/photo-strip")
def update_photo_strip_settings(event_id: str, payload: dict, db: Session = Depends(get_db)):
    raise HTTPException(404, "Photo Strip is no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    incoming_themes = payload.get("themes")
    if not isinstance(incoming_themes, list) or len(incoming_themes) > 20:
        raise HTTPException(422, "ธีมต้องเป็นรายการไม่เกิน 20 ธีม")
    gallery = gallery_settings(event)
    prior = gallery.get("photo_strip") if isinstance(gallery.get("photo_strip"), dict) else {}
    old_themes = {str(item.get("id")): item for item in prior.get("themes", []) if isinstance(item, dict) and item.get("id")}
    themes = [normalize_photo_strip_theme(item, old_themes.get(str(item.get("id")))) for item in incoming_themes]
    if len({item["id"] for item in themes}) != len(themes):
        raise HTTPException(422, "รหัสธีมซ้ำกัน")
    active_theme_id = str(payload.get("active_theme_id") or "")
    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise HTTPException(422, "สถานะ Photo Strip ต้องเป็น true หรือ false")
    active_theme = next((item for item in themes if item["id"] == active_theme_id), None)
    if active_theme_id and not active_theme:
        raise HTTPException(422, "ไม่พบธีมที่เลือก")
    if enabled:
        if not active_theme:
            raise HTTPException(422, "เลือกธีมก่อนเปิดใช้งาน Photo Strip")
        for count in PHOTO_STRIP_COUNTS:
            asset = Path(event.root_path) / "CACHE" / "photo-strip" / active_theme_id / f"{count}.png"
            if not asset.is_file():
                raise HTTPException(422, f"อัปโหลดไฟล์ Layout {count} ภาพให้ครบก่อนเปิดใช้งาน")
    gallery["photo_strip"] = {"enabled": enabled, "active_theme_id": active_theme_id, "themes": themes}
    event.gallery_json = json.dumps(gallery, ensure_ascii=False)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
    db.commit()
    return {"ok": True, **gallery["photo_strip"]}


@router.delete("/{event_id}/photo-strip/themes/{theme_id}")
def delete_photo_strip_theme(event_id: str, theme_id: str, db: Session = Depends(get_db)):
    raise HTTPException(404, "Photo Strip is no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    gallery = gallery_settings(event)
    config = gallery.get("photo_strip") if isinstance(gallery.get("photo_strip"), dict) else {}
    themes = config.get("themes") if isinstance(config.get("themes"), list) else []
    if not any(isinstance(theme, dict) and theme.get("id") == theme_id for theme in themes):
        raise HTTPException(404, "ไม่พบธีม Photo Strip")
    config["themes"] = [theme for theme in themes if not isinstance(theme, dict) or theme.get("id") != theme_id]
    if config.get("active_theme_id") == theme_id:
        config["active_theme_id"] = config["themes"][0]["id"] if config["themes"] else ""
        config["enabled"] = False
    gallery["photo_strip"] = config
    event.gallery_json = json.dumps(gallery, ensure_ascii=False)
    theme_dir = Path(event.root_path) / "CACHE" / "photo-strip" / theme_id
    if theme_dir.is_dir():
        shutil.rmtree(theme_dir)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
        for photo_count in PHOTO_STRIP_COUNTS:
            db.add(Job(event_id=event.id, type="DELETE_PHOTO_STRIP_ASSET", priority=45, payload_json=json.dumps({"theme_id": theme_id, "photo_count": photo_count})))
    db.commit()
    return {"ok": True, "theme_id": theme_id}


@router.post("/{event_id}/photo-strip/themes/{theme_id}/layouts/{photo_count}")
async def upload_photo_strip_layout(event_id: str, theme_id: str, photo_count: int, template: UploadFile = File(...), db: Session = Depends(get_db)):
    raise HTTPException(404, "Photo Strip is no longer supported")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    if photo_count not in PHOTO_STRIP_COUNTS:
        raise HTTPException(422, "Photo Strip Layout รองรับ 2, 3 หรือ 4 ภาพ")
    if not (template.filename or "").lower().endswith(".png"):
        raise HTTPException(415, "เทมเพลต Layout ต้องเป็น PNG")
    content = await template.read(8 * 1024 * 1024 + 1)
    if len(content) > 8 * 1024 * 1024:
        raise HTTPException(413, "ไฟล์เทมเพลตต้องไม่เกิน 8 MB")
    gallery = gallery_settings(event)
    config = gallery.get("photo_strip") if isinstance(gallery.get("photo_strip"), dict) else {}
    themes = config.get("themes") if isinstance(config.get("themes"), list) else []
    theme = next((item for item in themes if isinstance(item, dict) and item.get("id") == theme_id), None)
    if not theme:
        raise HTTPException(404, "ไม่พบธีม Photo Strip")
    layout = theme.get("layouts", {}).get(str(photo_count), {})
    slots = layout.get("slots") if isinstance(layout, dict) else None
    if not isinstance(slots, list) or len(slots) != photo_count:
        raise HTTPException(422, "กำหนดช่องภาพของ Layout ให้ครบก่อนอัปโหลด")
    try:
        with Image.open(BytesIO(content)) as source:
            if source.format != "PNG" or min(source.size) < 300 or max(source.size) > 5000 or source.width >= source.height:
                raise HTTPException(422, "เทมเพลตต้องเป็น PNG แนวตั้ง ขนาด 300–5000 พิกเซล")
            source.load()
            rgba = source.convert("RGBA")
            small = rgba.resize((100, 100))
            pixels = small.load()
            alpha = small.getchannel("A")
            transparent_ok, white_ok = [], []
            for slot in slots:
                x, y, width, height = (slot[key] for key in ("x", "y", "width", "height"))
                x0, x1 = max(0, round((x + width*.35)*100)), min(100, round((x + width*.65)*100))
                y0, y1 = max(0, round((y + height*.35)*100)), min(100, round((y + height*.65)*100))
                if x1 <= x0 or y1 <= y0:
                    raise HTTPException(422, "พื้นที่ช่องภาพเล็กเกินไป")
                sample = alpha.crop((x0, y0, x1, y1))
                area = (x1-x0)*(y1-y0)
                transparent_ok.append(sum(value < 40 for value in sample.getdata()) >= area*.6)
                white_count = sum(pixels[px, py][3] >= 240 and min(pixels[px, py][:3]) >= 248 for py in range(y0, y1) for px in range(x0, x1))
                white_ok.append(white_count >= area*.6)
            if not all(transparent_ok) and not all(white_ok):
                raise HTTPException(422, f"Layout {photo_count} ต้องมีช่องภาพโปร่งใสหรือช่องสีขาวครบ {photo_count} ช่องตามตำแหน่งที่กำหนด")
            if all(white_ok):
                red, green, blue = rgba.convert("RGB").split()
                white_mask = ImageChops.darker(ImageChops.darker(red, green), blue).point(lambda value: 255 if value >= 252 else 0)
                rgba.putalpha(ImageChops.multiply(rgba.getchannel("A"), ImageChops.invert(white_mask)))
                cutouts = rgba.getchannel("A")
                for slot in slots:
                    x0 = round((slot["x"] + slot["width"]*.02)*rgba.width)
                    y0 = round((slot["y"] + slot["height"]*.02)*rgba.height)
                    x1 = round((slot["x"] + slot["width"]*.98)*rgba.width)
                    y1 = round((slot["y"] + slot["height"]*.98)*rgba.height)
                    cutouts.paste(0, (x0, y0, x1, y1))
                rgba.putalpha(cutouts)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "อ่านไฟล์เทมเพลต PNG ไม่ได้") from exc

    destination = Path(event.root_path) / "CACHE" / "photo-strip" / theme_id
    destination.mkdir(parents=True, exist_ok=True)
    file_path = destination / f"{photo_count}.png"
    temp_path = file_path.with_suffix(".tmp.png")
    rgba.save(temp_path, format="PNG", optimize=True)
    temp_path.replace(file_path)
    layout["template_name"] = Path((template.filename or "template.png").replace("\\", "/")).name[:160]
    theme["layouts"][str(photo_count)] = layout
    gallery["photo_strip"] = config
    event.gallery_json = json.dumps(gallery, ensure_ascii=False)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
        db.add(Job(event_id=event.id, type="SYNC_PHOTO_STRIP_ASSET", priority=45, payload_json=json.dumps({"theme_id": theme_id, "photo_count": photo_count})))
    db.commit()
    return {"ok": True, "theme_id": theme_id, "photo_count": photo_count, "filename": layout["template_name"], "width": rgba.width, "height": rgba.height}


@router.post("/{event_id}/start")
def start_event(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    preflight = event_preflight(db, event)
    if not preflight["ok"]:
        raise HTTPException(400, {"message": "Preflight check failed", "checks": preflight["checks"]})
    usage = shutil.disk_usage(Path(event.incoming_path))
    warning = ""
    if usage.free < 2 * 1024 * 1024 * 1024:
        warning = "Disk space is low."
    event.status = "LIVE"
    db.commit()
    watcher_manager.start_event(event)
    return {"ok": True, "warning": warning}


@router.get("/{event_id}/preflight")
def preflight(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    return event_preflight(db, event)


@router.post("/{event_id}/pause-publishing")
def pause_publishing(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    event.publishing_paused = not event.publishing_paused
    db.commit()
    if not event.publishing_paused:
        recover_publish_jobs(db, event.id)
    return {"paused": event.publishing_paused}


@router.post("/{event_id}/drive-requirement")
def update_drive_requirement(event_id: str, payload: dict[str, bool], db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    try:
        drive = json.loads(event.drive_json or "{}")
    except json.JSONDecodeError:
        drive = {}
    drive["upload_finished_photos"] = bool(payload.get("upload_finished_photos"))
    event.drive_json = json.dumps(drive)
    db.commit()
    return {"ok": True, "drive": drive}


@router.get("/{event_id}/gallery-settings")
def get_gallery_settings(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    settings = gallery_settings(event)
    return {
        "credit_text": settings.get("credit_text") or "Photo Booth Experience by CS.BXXM STUDIO",
        "report_contact": settings.get("report_contact") or "",
        "card_maker_enabled": bool(settings.get("card_maker_enabled")),
        "card_template_present": (Path(event.root_path) / "CACHE" / "card-template.png").is_file(),
        "card_template_name": settings.get("card_template_name") or "",
    }


@router.post("/{event_id}/gallery-settings")
def update_gallery_settings(event_id: str, payload: dict, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    settings = gallery_settings(event)
    settings["credit_text"] = str(payload.get("credit_text") or "Photo Booth Experience by CS.BXXM STUDIO").strip()
    settings["report_contact"] = str(payload.get("report_contact") or "").strip()
    if "card_maker_enabled" in payload:
        if not isinstance(payload["card_maker_enabled"], bool):
            raise HTTPException(422, "card_maker_enabled must be a boolean")
        if payload["card_maker_enabled"] and not (Path(event.root_path) / "CACHE" / "card-template.png").is_file():
            raise HTTPException(422, "อัปโหลดเทมเพลตการ์ดก่อนเปิดฟีเจอร์ให้ลูกค้า")
        settings["card_maker_enabled"] = payload["card_maker_enabled"]
    for key in ("sponsor_name", "sponsor_logo", "sponsor_hashtag", "sponsor_promo", "sponsor_promo_link"):
        settings.pop(key, None)
    event.gallery_json = json.dumps(settings)
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_EVENT", priority=40)
    db.commit()
    return {"ok": True, "gallery": settings}


@router.post("/{event_id}/end")
def end_event(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    watcher_manager.stop_event(event.id)
    event.status = "ENDED"
    db.commit()
    return {"ok": True}


@router.delete("/{event_id}")
def delete_event(event_id: str, delete_files: bool = Query(False), db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")

    # Clear the public URL before removing local data. This fails closed if
    # the cloud still serves the gallery, while retrying a timed-out delete is safe.
    if cloud_sync_enabled():
        try:
            delete_cloud_event(event.public_id, strict=True)
        except CloudSyncError as exc:
            raise HTTPException(502, f"ยังยืนยันการปิด Gallery ออนไลน์ไม่ได้: {exc}") from exc

    watcher_manager.stop_event(event.id)
    root = Path(event.root_path).resolve()
    folder_deleted = False
    folder_warning = ""

    db.query(Upload).filter(Upload.event_id == event.id).delete(synchronize_session=False)
    db.delete(event)
    db.commit()

    if delete_files:
        marker = root / "event.json"
        if not root.exists():
            folder_warning = "Event folder was already missing."
        elif not root.is_dir() or not marker.exists():
            folder_warning = "Skipped folder delete because this path does not look like a CS.BXXM STUDIO event folder."
        else:
            try:
                shutil.rmtree(root)
                folder_deleted = True
            except OSError as exc:
                folder_warning = f"Database deleted, but folder delete failed: {exc}"

    return {"ok": True, "deleted_files": folder_deleted, "warning": folder_warning}


@router.post("/{event_id}/open-folder")
def open_event_folder(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    path = Path(event.root_path).resolve()
    if not path.exists():
        raise HTTPException(404, "Event folder not found")
    try:
        os.startfile(path)  # type: ignore[attr-defined]
    except AttributeError:
        raise HTTPException(400, "Open Folder is available on Windows local runs")
    except OSError as exc:
        raise HTTPException(500, f"Could not open folder: {exc}")
    return {"ok": True}


@router.post("/{event_id}/simulate-photo")
def simulate_photo(event_id: str, db: Session = Depends(get_db)):
    if os.getenv("ENABLE_DEMO_TOOLS", "false").strip().lower() != "true":
        raise HTTPException(404, "Demo tools are disabled")
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    from PIL import Image, ImageDraw

    incoming = Path(event.incoming_path)
    incoming.mkdir(parents=True, exist_ok=True)
    filename = f"SIM_{datetime.utcnow().strftime('%H%M%S')}.jpg"
    path = incoming / filename
    img = Image.new("RGB", (2200, 1450), (38, 41, 45))
    draw = ImageDraw.Draw(img)
    draw.rectangle((100, 100, 2100, 1350), outline=(230, 230, 220), width=10)
    draw.text((180, 180), f"CS.BXXM STUDIO Demo\n{event.name}\n{filename}", fill=(245, 245, 235))
    img.save(path, "JPEG", quality=94)
    return {"ok": True, "path": str(path)}


@router.get("/{event_id}/photos")
def event_photos(event_id: str, db: Session = Depends(get_db)):
    photos = db.query(Photo).filter(Photo.event_id == event_id).order_by(Photo.created_at.desc()).limit(200).all()
    return [
        {
            "id": p.id,
            "filename": p.filename,
            "status": p.status,
            "published": p.published,
            "hidden": p.hidden,
            "error": p.error,
            "thumbnail": f"/media/{p.event_id}/THUMBNAILS/{Path(p.thumbnail_path).name}" if p.thumbnail_path else "",
            "preview": f"/media/{p.event_id}/PREVIEWS/{Path(p.preview_path).name}" if p.preview_path else "",
            "finished": f"/media/{p.event_id}/FINISHED/{Path(p.finished_path).name}" if p.finished_path else "",
        }
        for p in photos
    ]


@router.get("/{event_id}/gallery-photos")
def event_gallery_photos(event_id: str, request: Request, response: Response = None, page: int = 1, page_size: int = 100, db: Session = Depends(get_db)):
    """Return only public gallery photos for the local Kiosk slideshow."""
    from .gallery import event_by_public_id, has_gallery_access, require_gallery_access

    if response:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    public_event = event_by_public_id(db, event.public_id)
    is_admin = not auth_enabled() or valid_session(request.cookies.get(COOKIE_NAME, ""))
    if not is_admin and not has_gallery_access(public_event, request):
        require_gallery_access(public_event)
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    rows = (
        db.query(Photo)
        .filter(Photo.event_id == event.id, Photo.published == True, Photo.hidden == False)
        .order_by(Photo.created_at.desc(), Photo.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return [
        {
            "id": photo.id,
            "filename": photo.filename,
            "preview": f"/media/{photo.event_id}/PREVIEWS/{Path(photo.preview_path).name}" if photo.preview_path else "",
            "finished": f"/media/{photo.event_id}/FINISHED/{Path(photo.finished_path).name}" if photo.finished_path else "",
        }
        for photo in rows
        if photo.preview_path or photo.finished_path
    ]


@router.post("/{event_id}/photos/{photo_id}/publish")
def publish_photo(event_id: str, photo_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    photo = ensure_photo(event_id, photo_id, db)
    if not can_publish_from_disk(photo):
        raise HTTPException(400, "Photo is not processed yet")
    if event_drive_required(event) and not required_uploads_done(db, photo.id):
        raise HTTPException(400, "Google Drive uploads are not complete for this photo")
    photo.published = True
    photo.hidden = False
    photo.status = "PUBLISHED"
    photo.error = ""
    if cloud_sync_enabled():
        enqueue_unique_job(db, event.id, "SYNC_PHOTO", photo.id, 60)
    db.commit()
    return {"ok": True, "photo_id": photo.id, "published": True}


@router.post("/{event_id}/photos/publish-all")
def publish_all_photos(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    published = 0
    blocked = 0
    photos = db.query(Photo).filter(Photo.event_id == event_id, Photo.hidden == False).all()
    for photo in photos:
        if not can_publish_from_disk(photo):
            blocked += 1
            continue
        if event_drive_required(event) and not required_uploads_done(db, photo.id):
            blocked += 1
            continue
        photo.published = True
        photo.hidden = False
        photo.status = "PUBLISHED"
        photo.error = ""
        if cloud_sync_enabled():
            enqueue_unique_job(db, event.id, "SYNC_PHOTO", photo.id, 60)
        published += 1
    db.commit()
    return {"ok": True, "published": published, "blocked": blocked}


@router.post("/{event_id}/photos/{photo_id}/visibility")
def update_photo_visibility(event_id: str, photo_id: str, payload: dict[str, bool], db: Session = Depends(get_db)):
    photo = ensure_photo(event_id, photo_id, db)
    hidden = bool(payload.get("hidden"))
    photo.hidden = hidden
    if hidden and photo.published:
        photo.status = "HIDDEN"
    elif photo.published:
        photo.status = "PUBLISHED"
    elif can_publish_from_disk(photo):
        photo.status = "AWAITING_REVIEW" if gallery_settings(photo.event).get("review_before_publish") else "PROCESSED"
    if cloud_sync_enabled():
        enqueue_unique_job(db, photo.event_id, "SYNC_PHOTO", photo.id, 60)
    db.commit()
    return {"ok": True, "photo_id": photo.id, "hidden": photo.hidden}


@router.post("/{event_id}/photos/{photo_id}/reprocess")
def reprocess_photo(event_id: str, photo_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    photo = ensure_photo(event_id, photo_id, db)
    if not photo.original_path or not Path(photo.original_path).exists():
        raise HTTPException(400, "Original file is missing")
    photo.error = ""
    enqueue_reprocess_job(db, event.id, photo.id, priority=40)
    db.commit()
    return {"ok": True, "photo_id": photo.id}


@router.post("/{event_id}/photos/reprocess")
def reprocess_photos(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    count = 0
    photos = db.query(Photo).filter(Photo.event_id == event_id).all()
    for photo in photos:
        if not photo.original_path or not Path(photo.original_path).exists():
            continue
        photo.error = ""
        for upload in db.query(Upload).filter(Upload.photo_id == photo.id, Upload.variant.in_(["finished", "preview", "thumbnail"])).all():
            upload.state = "QUEUED"
            upload.object_id = ""
            upload.error = ""
        enqueue_reprocess_job(db, event.id, photo.id, priority=40)
        count += 1
    db.commit()
    return {"ok": True, "queued": count}


@router.post("/{event_id}/photos/reupload-gallery-variants")
def reupload_gallery_variants(event_id: str, db: Session = Depends(get_db)):
    """Rebuild Drive thumbnail/preview/finished assets for existing processed photos."""
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    if not event_drive_required(event):
        return {"ok": True, "queued": 0, "message": "Google Drive upload is disabled for this event"}
    queued = 0
    for photo in db.query(Photo).filter(Photo.event_id == event.id, Photo.published == True, Photo.hidden == False).all():
        variants = (("finished", photo.finished_path), ("preview", photo.preview_path), ("thumbnail", photo.thumbnail_path))
        if not all(path and Path(path).is_file() for _, path in variants):
            continue
        for variant, local_path in variants:
            upload = db.query(Upload).filter(Upload.photo_id == photo.id, Upload.variant == variant).first()
            if not upload:
                upload = Upload(event_id=event.id, photo_id=photo.id, variant=variant, local_path=local_path)
                db.add(upload)
                db.flush()
            upload.local_path = local_path
            upload.object_id = ""
            upload.state = "QUEUED"
            upload.error = ""
            db.add(Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", priority=25, payload_json=json.dumps({"upload_id": upload.id})))
        queued += 1
    db.commit()
    return {"ok": True, "queued": queued}


@router.get("/{event_id}/failed-jobs")
def failed_jobs(event_id: str, db: Session = Depends(get_db)):
    rows = db.query(Job).filter(Job.event_id == event_id, Job.state == "FAILED").order_by(Job.updated_at.desc()).limit(200).all()
    return [
        {
            "id": job.id,
            "photo_id": job.photo_id,
            "type": job.type,
            "stage": job.type.replace("_", " ").title(),
            "error": job.error,
            "attempts": job.attempts,
            "timestamp": job.updated_at.isoformat(),
        }
        for job in rows
    ]


@router.post("/{event_id}/failed-jobs/{job_id}/retry")
def retry_failed_job(event_id: str, job_id: str, db: Session = Depends(get_db)):
    job = db.get(Job, job_id)
    if not job or job.event_id != event_id:
        raise HTTPException(404, "Job not found")
    if job.state != "FAILED":
        raise HTTPException(409, "Only failed jobs can be retried")
    job.state = "RETRYING"
    job.error = ""
    job.attempts = 0
    job.available_at = datetime.utcnow()
    db.commit()
    return {"ok": True}


@router.post("/{event_id}/failed-jobs/retry-all")
def retry_all_failed_jobs(event_id: str, db: Session = Depends(get_db)):
    count = 0
    for job in db.query(Job).filter(Job.event_id == event_id, Job.state == "FAILED").all():
        job.state = "RETRYING"
        job.error = ""
        job.attempts = 0
        job.available_at = datetime.utcnow()
        count += 1
    db.commit()
    return {"ok": True, "count": count}


@router.get("/{event_id}/qr.png")
def qr_png(event_id: str, db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    return Response(content=qr_png_bytes(gallery_url(db, event.public_id)), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


_qr_lock = Lock()


@lru_cache(maxsize=512)
def _qr_png_bytes_cached(url: str) -> bytes:
    output = BytesIO()
    qrcode.make(url).save(output, format="PNG")
    return output.getvalue()


def qr_png_bytes(url: str) -> bytes:
    with _qr_lock:
        return _qr_png_bytes_cached(url)


qr_png_bytes.cache_clear = _qr_png_bytes_cached.cache_clear
qr_png_bytes.cache_info = _qr_png_bytes_cached.cache_info


def make_qr(db: Session, event: Event) -> bytes:
    return qr_png_bytes(gallery_url(db, event.public_id))
