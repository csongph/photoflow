from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

import pytest
from fastapi import HTTPException
from PIL import Image
from PIL import ImageChops
from starlette.requests import Request
from starlette.responses import Response

from local.app.database import Base, SessionLocal, engine, init_db
from local.app.models import Event, Job, Photo, Setting, Upload
from local.app.main import media
from local.app.processing.pipeline import process_photo
from local.app.queue.worker import JobWorker, recover_jobs
from local.app.queue.worker import drive_filename
from local.app.routers.events import delete_event, event_preflight, import_cloud_events, import_finished_photos, pause_publishing, reprocess_photos, retry_failed_job
from local.app.routers.events import event_gallery_photos, get_gallery_settings, publish_photo, retry_photo_upload, update_gallery_settings, update_photo_visibility
from local.app.routers.gallery import pin_ok
from local.app.routers.gallery import photos as gallery_photos
from local.app.routers.gallery import download_photo as gallery_download_photo
from local.app.routers.settings import save_settings
from local.app.utils.files import sha256_file
from local.app.uploader.storage import GoogleAuthorizationExpired
from local.app.watcher.service import IncomingHandler


def reset_db() -> None:
    Base.metadata.drop_all(bind=engine)
    init_db()


def make_event(tmp_path: Path) -> Event:
    root = tmp_path / "event"
    for dirname in ["INCOMING", "ORIGINAL", "FINISHED", "THUMBNAILS", "PREVIEWS", "CACHE"]:
        (root / dirname).mkdir(parents=True, exist_ok=True)
    with SessionLocal() as db:
        event = Event(
            public_id="public-test",
            name="Test Event",
            slug="test_event",
            root_path=str(root),
            incoming_path=str(root / "INCOMING"),
            auto_correction_json=json.dumps({"auto_exposure": False, "auto_white_balance": False, "highlight_recovery": False, "shadow_recovery": False}),
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        event_id = event.id
    with SessionLocal() as db:
        return db.get(Event, event_id)


def test_process_photo_preserves_original_and_creates_variants(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (1200, 900), "white").save(original, "JPEG", quality=95)
    before = sha256_file(original)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), checksum=before, file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        process_photo(db, event, photo)
        db.refresh(photo)
        assert Path(photo.finished_path).exists()
        assert Path(photo.preview_path).exists()
        assert Path(photo.thumbnail_path).exists()
        assert photo.status == "PROCESSED"
    assert sha256_file(original) == before


def test_frame_is_baked_into_finished_preview_and_thumbnail(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "framed.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    Image.new("RGBA", (600, 400), (255, 0, 0, 128)).save(Path(event.root_path) / "CACHE" / "photobooth-frame-landscape.png")
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.gallery_json = json.dumps({"photobooth_frame_enabled": True})
        photo = Photo(event_id=event.id, capture_id="framed", filename="framed.jpg", original_path=str(original), checksum=sha256_file(original), file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        process_photo(db, event, photo)
        for image_path in (photo.finished_path, photo.preview_path, photo.thumbnail_path):
            with Image.open(image_path) as rendered:
                red, green, blue = rendered.convert("RGB").getpixel((rendered.width // 2, rendered.height // 2))
                assert red > green and red > blue


def test_cloud_event_poll_imports_metadata_idempotently(tmp_path: Path):
    reset_db()
    with SessionLocal() as db:
        db.add(Setting(key="event_root", value=str(tmp_path / "events")))
        db.commit()
        snapshot = [{
            "public_id": "cloud-event-12345678",
            "name": "School Event",
            "event_date": "2026-10-25",
            "description": "Imported from cloud",
            "gallery_settings": {"enable_gallery": True, "allow_download": True},
            "photos": [{
                "local_photo_id": "photo-1",
                "filename": "one.jpg",
                "storage_provider": "google_drive",
                "storage_object_id": "drive-one",
                "published": True,
                "hidden": False,
            }],
        }]
        assert import_cloud_events(db, snapshot) == {"created": 1, "updated": 0, "photos": 1}
        assert import_cloud_events(db, snapshot) == {"created": 0, "updated": 1, "photos": 0}
        event = db.query(Event).filter_by(public_id="cloud-event-12345678").one()
        photo = db.query(Photo).filter_by(event_id=event.id).one()
        assert event.status == "CLOUD"
        assert photo.published is True
        assert photo.storage_object_id == "drive-one"


def test_process_photo_is_passthrough_without_auto_editing(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "color.jpg"
    Image.new("RGB", (320, 220), (145, 132, 118)).save(original, "JPEG", quality=96)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.preset_id = "clean_skin"
        event.auto_correction_json = json.dumps({"auto_exposure": True, "auto_white_balance": True, "highlight_recovery": True, "shadow_recovery": True})
        photo = Photo(event_id=event.id, capture_id="color", filename="color.jpg", original_path=str(original), checksum=sha256_file(original), file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        process_photo(db, event, photo)
        db.refresh(photo)
        source = Image.open(original).convert("RGB")
        finished = Image.open(photo.finished_path).convert("RGB")
        diff = ImageChops.difference(source, finished)
        assert max(channel[1] for channel in diff.getextrema()) <= 3


def test_watcher_preserves_same_named_distinct_originals(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    incoming = Path(event.incoming_path) / "same.jpg"
    Image.new("RGB", (60, 60), "white").save(incoming)
    handler = IncomingHandler(event.id)
    handler.process_path(incoming)
    first_original = Path(event.root_path) / "ORIGINAL" / "same.jpg"
    first_checksum = sha256_file(first_original)

    Image.new("RGB", (60, 60), "black").save(incoming)
    handler.process_path(incoming)

    second_original = Path(event.root_path) / "ORIGINAL" / "same_0001.jpg"
    assert first_original.exists()
    assert second_original.exists()
    assert sha256_file(first_original) == first_checksum
    assert sha256_file(second_original) != first_checksum


def test_upload_jobs_get_persistent_upload_ids(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    checksum = sha256_file(original)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), checksum=checksum, file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        job = Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO")
        worker = JobWorker(1)
        worker._process_photo(db, job)
        upload_jobs = db.query(Job).filter(Job.type == "UPLOAD_VARIANT").all()
        uploads = db.query(Upload).all()
        assert len(upload_jobs) == 3
        assert len(uploads) == 3
        assert {upload.variant for upload in uploads} == {"finished", "preview", "thumbnail"}
        assert all(json.loads(row.payload_json)["upload_id"] for row in upload_jobs)


def test_drive_required_event_waits_for_uploads_before_publish(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    checksum = sha256_file(original)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), checksum=checksum, file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        job = Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO")
        worker = JobWorker(1)
        worker._process_photo(db, job)
        assert db.query(Job).filter(Job.type == "UPLOAD_VARIANT").count() == 3
        assert db.query(Job).filter(Job.type == "PUBLISH_PHOTO").count() == 0


def test_all_gallery_variant_uploads_are_required_for_manual_publish(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        photo = Photo(
            event_id=event.id,
            capture_id="capture",
            filename="capture.jpg",
            checksum="manual-publish-checksum",
            status="PROCESSED",
            finished_path=str(tmp_path / "FINISHED" / "capture.jpg"),
            preview_path=str(tmp_path / "PREVIEWS" / "capture.jpg"),
            thumbnail_path=str(tmp_path / "THUMBNAILS" / "capture.jpg"),
        )
        db.add(photo)
        db.flush()
        for variant in ("finished", "preview", "thumbnail"):
            db.add(Upload(
                event_id=event.id,
                photo_id=photo.id,
                variant=variant,
                local_path=getattr(photo, f"{variant}_path"),
                state="UPLOADED",
                object_id=f"drive-{variant}-id",
            ))
        db.commit()

        from local.app.routers.events import required_uploads_done

        assert required_uploads_done(db, photo.id) is True


def test_paused_publish_retries_do_not_exhaust_attempts_and_resume(monkeypatch, tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    worker = JobWorker(1)
    monkeypatch.setattr("local.app.queue.worker.cloud_sync_enabled", lambda: False)
    monkeypatch.setattr("local.app.queue.worker.sync_photo", lambda *_args, **_kwargs: None)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        event.publishing_paused = True
        photo = Photo(
            event_id=event.id,
            capture_id="paused-publish",
            filename="paused.jpg",
            checksum="paused-publish-checksum",
            status="PROCESSED",
            finished_path=str(tmp_path / "FINISHED" / "paused.jpg"),
        )
        db.add(photo)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO")
        db.add(job)
        db.commit()
        event_id, job_id, photo_id = event.id, job.id, photo.id

    for _ in range(10):
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            job.available_at = datetime.utcnow() - timedelta(seconds=1)
            db.commit()
        assert worker._handle_one()
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            assert job.state == "RETRYING"
            assert job.attempts == 0

    with SessionLocal() as db:
        for variant in ("finished", "preview", "thumbnail"):
            db.add(Upload(event_id=event_id, photo_id=photo_id, variant=variant, local_path="", state="UPLOADED", object_id=f"drive-{variant}"))
        db.commit()
        assert pause_publishing(event_id, db) == {"paused": False}
        job = db.get(Job, job_id)
        assert job.state == "QUEUED"
        assert job.attempts == 0

    assert worker._handle_one()
    with SessionLocal() as db:
        assert db.get(Photo, photo_id).published is True
        assert db.get(Job, job_id).state == "PROCESSED"


def test_real_publish_error_still_fails_after_max_attempts(monkeypatch, tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    worker = JobWorker(1)
    monkeypatch.setattr("local.app.queue.worker.cloud_sync_enabled", lambda: False)
    monkeypatch.setattr("local.app.queue.worker.sync_photo", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("Drive unavailable")))
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(event_id=event.id, capture_id="publish-error", filename="error.jpg", checksum="publish-error-checksum", status="PROCESSED", finished_path="finished.jpg")
        db.add(photo)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO", max_attempts=5)
        db.add(job)
        db.commit()
        job_id = job.id

    for attempt in range(5):
        if attempt:
            with SessionLocal() as db:
                job = db.get(Job, job_id)
                job.available_at = datetime.utcnow() - timedelta(seconds=1)
                db.commit()
        assert worker._handle_one()

    with SessionLocal() as db:
        job = db.get(Job, job_id)
        assert job.state == "FAILED"
        assert job.attempts == 5


def test_worker_recovers_uploaded_photo_for_auto_publish(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        photo = Photo(
            event_id=event.id,
            capture_id="recovery",
            filename="recovery.jpg",
            checksum="recovery-checksum",
            status="PROCESSED",
            finished_path=str(tmp_path / "FINISHED" / "recovery.jpg"),
            preview_path=str(tmp_path / "PREVIEWS" / "recovery.jpg"),
            thumbnail_path=str(tmp_path / "THUMBNAILS" / "recovery.jpg"),
        )
        db.add(photo)
        db.flush()
        for variant in ("finished", "preview", "thumbnail"):
            db.add(Upload(
                event_id=event.id,
                photo_id=photo.id,
                variant=variant,
                local_path=getattr(photo, f"{variant}_path"),
                state="UPLOADED",
                object_id=f"recovery-{variant}-id",
            ))
        db.commit()
        photo_id = photo.id

    worker = JobWorker(1)
    worker._recover_publish_jobs()

    with SessionLocal() as db:
        recovered = db.query(Job).filter(
            Job.photo_id == photo_id,
            Job.type == "PUBLISH_PHOTO",
            Job.state == "QUEUED",
        ).all()
        assert len(recovered) == 1

    worker._recover_publish_jobs()

    with SessionLocal() as db:
        assert db.query(Job).filter(Job.photo_id == photo_id, Job.type == "PUBLISH_PHOTO").count() == 1


def test_reprocess_with_existing_drive_uploads_requeues_publish(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    checksum = sha256_file(original)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        event.gallery_json = json.dumps({"instant_publish": True, "review_before_publish": False})
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), checksum=checksum, file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.flush()
        root = Path(event.root_path)
        for variant, folder in [("thumbnail", "THUMBNAILS"), ("preview", "PREVIEWS"), ("finished", "FINISHED")]:
            local_path = root / folder / "capture.jpg"
            local_path.parent.mkdir(exist_ok=True)
            Image.new("RGB", (200, 100), "white").save(local_path, "JPEG", quality=90)
            db.add(Upload(event_id=event.id, photo_id=photo.id, variant=variant, local_path=str(local_path), state="UPLOADED", object_id=f"{variant}-id"))
        db.commit()

        job = Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO")
        worker = JobWorker(1)
        worker._process_photo(db, job)
        assert db.query(Job).filter(Job.type == "PUBLISH_PHOTO").count() == 1


def test_reprocess_photos_requeues_uploaded_finished_variant(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    finished = Path(event.root_path) / "FINISHED" / "capture.jpg"
    finished.parent.mkdir(exist_ok=True)
    Image.new("RGB", (800, 600), "black").save(finished, "JPEG", quality=90)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), finished_path=str(finished), checksum=sha256_file(original), file_size=original.stat().st_size, status="PUBLISHED", published=True)
        db.add(photo)
        db.flush()
        upload = Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(finished), state="UPLOADED", object_id="old-drive-id")
        db.add(upload)
        db.commit()

        result = reprocess_photos(event.id, db=db)

        db.refresh(photo)
        db.refresh(upload)
        assert result["queued"] == 1
        assert photo.published is True
        assert upload.state == "QUEUED"
        assert upload.object_id == ""


def test_review_setting_still_auto_publishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_db()
    event = make_event(tmp_path)
    original = Path(event.root_path) / "ORIGINAL" / "capture.jpg"
    Image.new("RGB", (800, 600), "white").save(original, "JPEG", quality=95)
    checksum = sha256_file(original)
    with SessionLocal() as db:
        monkeypatch.setattr("local.app.queue.worker.cloud_sync_enabled", lambda: False)
        monkeypatch.setattr("local.app.routers.events.cloud_sync_enabled", lambda: False)
        event = db.get(Event, event.id)
        event.gallery_json = json.dumps({"instant_publish": True, "review_before_publish": True})
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(original), checksum=checksum, file_size=original.stat().st_size, status="BACKED_UP")
        db.add(photo)
        db.commit()
        job = Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO")
        worker = JobWorker(1)
        worker._process_photo(db, job)
        db.refresh(photo)
        assert photo.status == "PROCESSED"
        assert not photo.published
        assert db.query(Job).filter(Job.type == "PUBLISH_PHOTO").count() == 1

        result = publish_photo(event.id, photo.id, db=db)
        db.refresh(photo)
        assert result["published"]
        assert photo.published
        assert photo.status == "PUBLISHED"


def test_photo_visibility_hides_published_photo_from_gallery(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    finished = Path(event.root_path) / "FINISHED" / "capture.jpg"
    preview = Path(event.root_path) / "PREVIEWS" / "capture.jpg"
    thumb = Path(event.root_path) / "THUMBNAILS" / "capture.jpg"
    for path in [finished, preview, thumb]:
        Image.new("RGB", (200, 120), "white").save(path, "JPEG", quality=90)
    with SessionLocal() as db:
        photo = Photo(
            event_id=event.id,
            capture_id="capture",
            filename="capture.jpg",
            finished_path=str(finished),
            preview_path=str(preview),
            thumbnail_path=str(thumb),
            checksum=sha256_file(finished),
            file_size=finished.stat().st_size,
            status="PUBLISHED",
            published=True,
        )
        db.add(photo)
        db.commit()

        result = update_photo_visibility(event.id, photo.id, {"hidden": True}, db=db)
        db.refresh(photo)
        assert result["hidden"]
        assert photo.hidden
        assert photo.status == "HIDDEN"


def test_gallery_uses_local_media_for_display_and_drive_for_download(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    finished = Path(event.root_path) / "FINISHED" / "capture.jpg"
    preview = Path(event.root_path) / "PREVIEWS" / "capture.jpg"
    thumb = Path(event.root_path) / "THUMBNAILS" / "capture.jpg"
    for path in [finished, preview, thumb]:
        Image.new("RGB", (200, 120), "white").save(path, "JPEG", quality=90)
    with SessionLocal() as db:
        photo = Photo(
            event_id=event.id,
            capture_id="capture",
            filename="capture.jpg",
            finished_path=str(finished),
            preview_path=str(preview),
            thumbnail_path=str(thumb),
            checksum=sha256_file(finished),
            file_size=finished.stat().st_size,
            status="PUBLISHED",
            published=True,
        )
        db.add(photo)
        db.flush()
        db.add(Upload(event_id=event.id, photo_id=photo.id, variant="thumbnail", local_path=str(thumb), state="UPLOADED", object_id="thumb-drive-id"))
        db.add(Upload(event_id=event.id, photo_id=photo.id, variant="preview", local_path=str(preview), state="UPLOADED", object_id="preview-drive-id"))
        db.add(Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(finished), state="UPLOADED", object_id="finished-drive-id"))
        db.commit()

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("localhost", 1), "scheme": "http"})
        rows = gallery_photos(event.public_id, request=request, db=db)
        variants = {item["kind"]: item for item in rows[0]["variants"]}
        assert variants["thumbnail"]["url"].startswith(f"/media/{event.id}/THUMBNAILS/")
        assert variants["preview"]["url"].startswith(f"/media/{event.id}/PREVIEWS/")
        assert variants["finished"]["url"].startswith(f"/api/gallery/{event.public_id}/photos/{photo.id}/download")


def test_gallery_returns_latest_published_photo_first(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    now = datetime.utcnow()
    with SessionLocal() as db:
        older = Photo(event_id=event.id, capture_id="older", filename="older.jpg", checksum="older-checksum", status="PUBLISHED", published=True, created_at=now - timedelta(minutes=1))
        latest = Photo(event_id=event.id, capture_id="latest", filename="latest.jpg", checksum="latest-checksum", status="PUBLISHED", published=True, created_at=now)
        db.add_all((older, latest))
        db.commit()
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("localhost", 1), "scheme": "http"})
        rows = gallery_photos(event.public_id, request=request, db=db)
        assert [row["filename"] for row in rows] == ["latest.jpg", "older.jpg"]


def test_gallery_downloads_best_available_photo_variant(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    preview = Path(event.root_path) / "PREVIEWS" / "preview-only.jpg"
    preview.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 80), "purple").save(preview, "JPEG")
    with SessionLocal() as db:
        photo = Photo(event_id=event.id, capture_id="preview-only", filename="preview-only.jpg", preview_path=str(preview), checksum=sha256_file(preview), file_size=preview.stat().st_size, status="PUBLISHED", published=True)
        db.add(photo)
        db.commit()
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("localhost", 1), "scheme": "http"})
        response = gallery_download_photo(event.public_id, photo.id, request=request, response=Response(), db=db)
        assert Path(response.path) == preview
        assert response.headers["content-disposition"].endswith('filename="preview-only.jpg"')


def test_kiosk_gallery_endpoint_only_returns_visible_published_photos(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    preview = Path(event.root_path) / "PREVIEWS" / "shown.jpg"
    hidden_preview = Path(event.root_path) / "PREVIEWS" / "hidden.jpg"
    Image.new("RGB", (120, 80), "green").save(preview, "JPEG")
    Image.new("RGB", (120, 80), "red").save(hidden_preview, "JPEG")
    with SessionLocal() as db:
        visible = Photo(event_id=event.id, capture_id="shown", filename="shown.jpg", preview_path=str(preview), checksum=sha256_file(preview), file_size=preview.stat().st_size, status="PUBLISHED", published=True)
        hidden = Photo(event_id=event.id, capture_id="hidden", filename="hidden.jpg", preview_path=str(hidden_preview), checksum=sha256_file(hidden_preview), file_size=hidden_preview.stat().st_size, status="HIDDEN", published=True, hidden=True)
        db.add_all((visible, hidden))
        db.commit()
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("localhost", 1), "scheme": "http"})
        result = event_gallery_photos(event.id, request=request, page=1, page_size=100, db=db)
        assert [photo["filename"] for photo in result] == ["shown.jpg"]


def test_media_lookup_scales_to_three_thousand_photos_and_hides_unpublished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_db()
    event = make_event(tmp_path)
    media_dir = Path(event.root_path) / "THUMBNAILS"
    visible_path = media_dir / "photo-2999.jpg"
    hidden_path = media_dir / "hidden.jpg"
    unpublished_path = media_dir / "unpublished.jpg"
    for path in (visible_path, hidden_path, unpublished_path):
        path.write_bytes(b"image")

    with SessionLocal() as db:
        event = db.get(Event, event.id)
        db.add_all([
            Photo(
                event_id=event.id,
                capture_id=f"media-{index}",
                filename=f"photo-{index}.jpg",
                checksum=f"{index:064x}",
                thumbnail_path=str(media_dir / f"photo-{index}.jpg"),
                status="PUBLISHED",
                published=True,
            )
            for index in range(3000)
        ])
        db.add(Photo(event_id=event.id, capture_id="hidden", filename="hidden.jpg", checksum="h" * 64, thumbnail_path=str(hidden_path), published=True, hidden=True))
        db.add(Photo(event_id=event.id, capture_id="unpublished", filename="unpublished.jpg", checksum="u" * 64, thumbnail_path=str(unpublished_path), published=False, hidden=False))
        db.commit()
        event_id = event.id

    monkeypatch.setattr("local.app.main.auth_enabled", lambda: True)
    monkeypatch.setattr("local.app.main.valid_session", lambda _token: False)
    request = Request({"type": "http", "method": "GET", "path": "/media", "headers": [], "query_string": b"", "server": ("localhost", 80), "client": ("127.0.0.1", 1234), "scheme": "http"})
    for _ in range(3):
        media(event_id, "THUMBNAILS", visible_path.name, request)
    timings = []
    for _ in range(10):
        started = perf_counter()
        assert Path(media(event_id, "THUMBNAILS", visible_path.name, request).path) == visible_path.resolve()
        timings.append(perf_counter() - started)
    # Windows SQLite query latency varies more than the Linux CI baseline;
    # this still rejects the former O(number_of_photos) scan by a wide margin.
    assert sum(timings) / len(timings) < 0.050

    for name in (hidden_path.name, unpublished_path.name):
        with pytest.raises(HTTPException) as error:
            media(event_id, "THUMBNAILS", name, request)
        assert error.value.status_code == 404


def test_watcher_retries_permission_error_and_processes_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    incoming = Path(event.incoming_path) / "permission-retry.jpg"
    Image.new("RGB", (40, 30), "blue").save(incoming, "JPEG")
    import local.app.watcher.service as watcher_service

    monkeypatch.setattr(watcher_service, "RETRY_BACKOFF_SECONDS", (0, 0, 0, 0))
    monkeypatch.setattr(watcher_service, "wait_until_stable", lambda _path: True)
    original_checksum = watcher_service.sha256_file
    calls = 0

    def fail_once(path: Path) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("temporary file lock")
        return original_checksum(path)

    monkeypatch.setattr(watcher_service, "sha256_file", fail_once)
    IncomingHandler(event.id).process_path(incoming)

    with SessionLocal() as db:
        photo = db.query(Photo).filter(Photo.event_id == event.id).one()
        assert photo.filename == "permission-retry.jpg"
        assert photo.status == "QUEUED"
        assert calls >= 2


def test_gallery_pin_cookie_authorizes_media_and_expires_after_pin_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_db()
    event = make_event(tmp_path)
    image = Path(event.root_path) / "THUMBNAILS" / "pin.jpg"
    image.write_bytes(b"image")
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.gallery_json = json.dumps({"optional_pin": "246810"})
        photo = Photo(event_id=event.id, capture_id="pin-photo", filename="pin.jpg", checksum="pin-media-checksum", thumbnail_path=str(image), published=True)
        db.add(photo)
        db.commit()
        event_id, public_id = event.id, event.public_id

    from fastapi.testclient import TestClient
    from local.app.main import app

    monkeypatch.setattr("local.app.main.auth_enabled", lambda: True)
    monkeypatch.setattr("local.app.main.valid_session", lambda _token: False)
    client = TestClient(app)
    media_url = f"/media/{event_id}/THUMBNAILS/pin.jpg"
    assert client.get(media_url).status_code == 403
    unlocked = client.post(f"/api/gallery/{public_id}/unlock", json={"pin": "246810"})
    assert unlocked.status_code == 200
    assert "Path=/" in unlocked.headers["set-cookie"]
    assert client.get(media_url).status_code == 200

    with SessionLocal() as db:
        event = db.get(Event, event_id)
        event.gallery_json = json.dumps({"optional_pin": "135790"})
        db.commit()
    assert client.get(media_url).status_code == 403


def test_drive_upload_name_is_flat_inside_root_folder(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    event.name = "งาน รูปนักเรียน"
    event.slug = "student-photo-day"
    upload = Upload(event_id=event.id, photo_id="photo", variant="finished", local_path=str(tmp_path / "DSC_0959.jpg"))
    key = drive_filename(event, upload)
    assert "/" not in key
    assert "\\" not in key
    assert key == "student-photo-day__DSC_0959.jpg"


def test_gallery_optional_pin():
    event = Event(public_id="public-test", name="Pinned", slug="pinned", root_path="", incoming_path="", gallery_json=json.dumps({"optional_pin": "1234"}))
    assert pin_ok(event, "1234")
    assert not pin_ok(event, "")


def test_delete_event_removes_database_rows_and_event_folder(tmp_path: Path, monkeypatch):
    reset_db()
    monkeypatch.setattr("local.app.routers.events.cloud_sync_enabled", lambda: False)
    event = make_event(tmp_path)
    marker = Path(event.root_path) / "event.json"
    marker.write_text("{}", encoding="utf-8")
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(event_id=event.id, capture_id="delete-me", filename="delete.jpg", checksum="abc", file_size=1)
        db.add(photo)
        db.flush()
        db.add(Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO"))
        db.add(Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(marker)))
        db.commit()

        result = delete_event(event.id, delete_files=True, db=db)
        assert result["ok"]
        assert result["deleted_files"]
        assert db.get(Event, event.id) is None
        assert db.query(Photo).count() == 0
        assert db.query(Job).count() == 0
        assert db.query(Upload).count() == 0
    assert not Path(event.root_path).exists()


def test_unconfigured_storage_marks_upload_ready_without_failure(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    variant = Path(event.root_path) / "FINISHED" / "capture.jpg"
    Image.new("RGB", (200, 100), "white").save(variant, "JPEG", quality=90)
    with SessionLocal() as db:
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(variant), checksum=sha256_file(variant), file_size=variant.stat().st_size)
        db.add(photo)
        db.flush()
        upload = Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(variant))
        db.add(upload)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", payload_json=json.dumps({"upload_id": upload.id}))
        db.add(job)
        db.commit()

        worker = JobWorker(1)
        assert worker._handle_one()
        db.refresh(upload)
        db.refresh(job)
        assert upload.state == "READY_TO_UPLOAD"
        assert job.state == "PROCESSED"


def test_expired_google_token_disconnects_and_parks_upload(tmp_path: Path, monkeypatch):
    reset_db()
    event = make_event(tmp_path)
    variant = Path(event.root_path) / "FINISHED" / "capture.jpg"
    Image.new("RGB", (200, 100), "white").save(variant, "JPEG", quality=90)

    class ExpiredProvider:
        configured = True

        def upload_file(self, local_path, remote_key, mime_type):
            raise GoogleAuthorizationExpired("Google Drive authorization expired; reconnect Google Drive")

    monkeypatch.setattr("local.app.queue.worker.env_provider", lambda refresh_token, root_folder: ExpiredProvider())
    with SessionLocal() as db:
        db.add(Setting(key="google_refresh_token", value="revoked-token"))
        photo = Photo(event_id=event.id, capture_id="capture", filename="capture.jpg", original_path=str(variant), checksum=sha256_file(variant), file_size=variant.stat().st_size)
        db.add(photo)
        db.flush()
        upload = Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(variant))
        db.add(upload)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", payload_json=json.dumps({"upload_id": upload.id}))
        db.add(job)
        db.commit()

        assert JobWorker(1)._handle_one()
        db.refresh(upload)
        db.refresh(job)
        assert db.get(Setting, "google_refresh_token").value == ""
        assert upload.state == "READY_TO_UPLOAD"
        assert "reconnect" in upload.error
        assert job.state == "PROCESSED"


def test_successful_drive_upload_queues_auto_publish(tmp_path: Path, monkeypatch):
    reset_db()
    event = make_event(tmp_path)
    variant = Path(event.root_path) / "FINISHED" / "capture.jpg"
    Image.new("RGB", (200, 100), "white").save(variant, "JPEG", quality=90)

    class FakeProvider:
        name = "google_drive"
        configured = True

        def upload_file(self, local_path, remote_key, mime_type):
            return {"id": "uploaded-drive-id"}

        def ensure_public_permission(self, file_id):
            assert file_id == "uploaded-drive-id"

    monkeypatch.setattr("local.app.queue.worker.env_provider", lambda refresh_token, root_folder: FakeProvider())
    monkeypatch.setattr("local.app.queue.worker.sync_photo", lambda event, photo, **kwargs: True)

    with SessionLocal() as db:
        event = db.get(Event, event.id)
        event.drive_json = json.dumps({"upload_finished_photos": True})
        photo = Photo(
            event_id=event.id,
            capture_id="capture",
            filename="capture.jpg",
            original_path=str(variant),
            finished_path=str(variant),
            preview_path=str(variant),
            thumbnail_path=str(variant),
            checksum=sha256_file(variant),
            file_size=variant.stat().st_size,
            status="PROCESSED",
        )
        db.add(photo)
        db.flush()
        for variant_name in ("finished", "preview", "thumbnail"):
            upload = Upload(event_id=event.id, photo_id=photo.id, variant=variant_name, local_path=str(variant))
            db.add(upload)
            db.flush()
            db.add(Job(
                event_id=event.id,
                photo_id=photo.id,
                type="UPLOAD_VARIANT",
                payload_json=json.dumps({"upload_id": upload.id}),
            ))
        db.commit()
        photo_id = photo.id

    worker = JobWorker(1)
    assert worker._handle_one()

    with SessionLocal() as db:
        upload = db.query(Upload).filter(Upload.photo_id == photo_id, Upload.variant == "finished").one()
        publish_jobs = db.query(Job).filter(
            Job.photo_id == photo_id,
            Job.type == "PUBLISH_PHOTO",
            Job.state == "QUEUED",
        ).all()
        assert upload.state == "UPLOADED"
        assert upload.object_id == "uploaded-drive-id"
        assert len(publish_jobs) == 0

    assert worker._handle_one()
    assert worker._handle_one()
    with SessionLocal() as db:
        publish_jobs = db.query(Job).filter(
            Job.photo_id == photo_id,
            Job.type == "PUBLISH_PHOTO",
            Job.state == "QUEUED",
        ).all()
        assert len(publish_jobs) == 1
    assert worker._handle_one()

    with SessionLocal() as db:
        photo = db.get(Photo, photo_id)
        publish_job = db.query(Job).filter(Job.photo_id == photo_id, Job.type == "PUBLISH_PHOTO").one()
        assert photo.published is True
        assert photo.status == "PUBLISHED"
        assert publish_job.state == "PROCESSED"


def test_cloud_sync_event_stays_unpublished_until_all_variants_are_uploaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_db()
    event = make_event(tmp_path)
    monkeypatch.setattr("local.app.queue.worker.cloud_sync_enabled", lambda: True)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        original = Path(event.root_path) / "ORIGINAL" / "cloud-ready.jpg"
        Image.new("RGB", (320, 240), "white").save(original, "JPEG")
        photo = Photo(
            event_id=event.id,
            capture_id="cloud-ready",
            filename="cloud-ready.jpg",
            checksum="cloud-ready-checksum",
            status="PROCESSED",
            original_path=str(original),
            finished_path=str(Path(event.root_path) / "FINISHED" / "cloud-ready.jpg"),
            preview_path=str(Path(event.root_path) / "PREVIEWS" / "cloud-ready.jpg"),
            thumbnail_path=str(Path(event.root_path) / "THUMBNAILS" / "cloud-ready.jpg"),
        )
        db.add(photo)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO")
        JobWorker(1)._process_photo(db, job)
        assert photo.published is False
        assert photo.status == "AWAITING_UPLOAD"
        assert db.query(Job).filter(Job.photo_id == photo.id, Job.type == "PUBLISH_PHOTO").count() == 0


def test_cloud_publish_syncs_metadata_before_marking_photo_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_db()
    event = make_event(tmp_path)
    monkeypatch.setattr("local.app.queue.worker.cloud_sync_enabled", lambda: True)
    synced = []

    def sync_success(_event, photo, **_kwargs):
        synced.append((photo.id, photo.published))
        return True

    monkeypatch.setattr("local.app.queue.worker.sync_photo", sync_success)
    with SessionLocal() as db:
        event = db.get(Event, event.id)
        photo = Photo(
            event_id=event.id,
            capture_id="cloud-publish",
            filename="cloud-publish.jpg",
            checksum="cloud-publish-checksum",
            status="PROCESSED",
            finished_path=str(Path(event.root_path) / "FINISHED" / "cloud-publish.jpg"),
            preview_path=str(Path(event.root_path) / "PREVIEWS" / "cloud-publish.jpg"),
            thumbnail_path=str(Path(event.root_path) / "THUMBNAILS" / "cloud-publish.jpg"),
        )
        db.add(photo)
        db.flush()
        for variant in ("finished", "preview", "thumbnail"):
            db.add(Upload(event_id=event.id, photo_id=photo.id, variant=variant, local_path="uploaded.jpg", state="UPLOADED", object_id=f"drive-{variant}"))
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO")
        db.add(job)
        db.commit()
        assert JobWorker(1)._handle_one()
        db.refresh(photo)
        assert synced == [(photo.id, True)]
        assert photo.published is True
        assert photo.status == "PUBLISHED"


def test_retry_photo_upload_queues_only_missing_variants(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    paths = {}
    for variant in ("finished", "preview", "thumbnail"):
        path = Path(event.root_path) / ("FINISHED" if variant == "finished" else "PREVIEWS" if variant == "preview" else "THUMBNAILS") / f"retry-{variant}.jpg"
        Image.new("RGB", (240, 160), "white").save(path, "JPEG")
        paths[variant] = str(path)
    with SessionLocal() as db:
        photo = Photo(
            event_id=event.id,
            capture_id="retry-upload",
            filename="retry-upload.jpg",
            checksum="retry-upload-checksum",
            finished_path=paths["finished"],
            preview_path=paths["preview"],
            thumbnail_path=paths["thumbnail"],
            status="AWAITING_UPLOAD",
        )
        db.add(photo)
        db.flush()
        db.add_all([
            Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=paths["finished"], state="UPLOADED", object_id="drive-finished"),
            Upload(event_id=event.id, photo_id=photo.id, variant="preview", local_path=paths["preview"], state="FAILED", error="temporary error"),
        ])
        db.commit()
        result = retry_photo_upload(event.id, photo.id, db)
        assert result["queued"] == 2
        queued_jobs = db.query(Job).filter(Job.photo_id == photo.id, Job.type == "UPLOAD_VARIANT", Job.state == "QUEUED").all()
        queued_upload_ids = {json.loads(job.payload_json)["upload_id"] for job in queued_jobs}
        queued_uploads = db.query(Upload).filter(Upload.id.in_(queued_upload_ids)).all()
        assert {upload.variant for upload in queued_uploads} == {"preview", "thumbnail"}
        assert all(upload.state == "QUEUED" for upload in queued_uploads)


def test_drive_permission_retry_does_not_upload_file_twice(tmp_path: Path, monkeypatch):
    reset_db()
    event = make_event(tmp_path)
    variant = Path(event.root_path) / "FINISHED" / "permission.jpg"
    variant.write_bytes(b"image")
    calls = {"upload": 0, "permission": 0}

    class FakeProvider:
        name = "google_drive"
        configured = True

        def upload_file(self, local_path, remote_key, mime_type):
            calls["upload"] += 1
            return {"id": "drive-id-once"}

        def ensure_public_permission(self, file_id):
            calls["permission"] += 1
            assert file_id == "drive-id-once"
            if calls["permission"] == 1:
                raise RuntimeError("temporary permission failure")

    monkeypatch.setattr("local.app.queue.worker.env_provider", lambda refresh_token, root_folder: FakeProvider())
    with SessionLocal() as db:
        photo = Photo(event_id=event.id, capture_id="permission", filename="permission.jpg", original_path=str(variant), checksum="p" * 64)
        db.add(photo)
        db.flush()
        upload = Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(variant))
        db.add(upload)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", payload_json=json.dumps({"upload_id": upload.id}))
        db.add(job)
        db.commit()
        worker = JobWorker(1)
        with pytest.raises(RuntimeError, match="permission failure"):
            worker._upload_variant(db, job)
        db.refresh(upload)
        assert upload.object_id == "drive-id-once"
        assert upload.state == "UPLOADED"
        worker._upload_variant(db, job)
        assert calls == {"upload": 1, "permission": 2}


def test_recover_jobs_requeues_in_progress(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        db.add(Job(event_id=event.id, type="PROCESS_PHOTO", state="PROCESSING"))
        db.add(Job(event_id=event.id, type="UPLOAD_VARIANT", state="UPLOADING"))
        db.commit()
    recover_jobs()
    with SessionLocal() as db:
        assert {job.state for job in db.query(Job).all()} == {"RETRYING"}


def test_imported_finished_photo_enters_real_processing_queue(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    source = Path(event.root_path) / "FINISHED" / "imported.jpg"
    Image.new("RGB", (320, 200), "white").save(source, "JPEG", quality=90)

    with SessionLocal() as db:
        event = db.get(Event, event.id)
        assert import_finished_photos(db, event) == 1
        db.commit()

        photo = db.query(Photo).one()
        job = db.query(Job).one()
        assert photo.original_path == str(source)
        assert photo.status == "QUEUED"
        assert photo.published is False
        assert job.type == "PROCESS_PHOTO"
        assert job.photo_id == photo.id


def test_retry_failed_job_resets_attempt_budget(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        job = Job(event_id=event.id, type="SYNC_EVENT", state="FAILED", attempts=5, error="network")
        db.add(job)
        db.commit()

        result = retry_failed_job(event.id, job.id, db=db)
        db.refresh(job)
        assert result["ok"]
        assert job.state == "RETRYING"
        assert job.attempts == 0
        assert job.error == ""


def test_retry_running_job_returns_conflict(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        job = Job(event_id=event.id, type="SYNC_EVENT", state="PROCESSING")
        db.add(job)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            retry_failed_job(event.id, job.id, db=db)
        assert exc.value.status_code == 409
        assert job.state == "PROCESSING"


def test_preflight_explains_how_to_fix_localhost_gallery_url(tmp_path: Path, monkeypatch):
    reset_db()
    event = make_event(tmp_path)
    monkeypatch.setattr("local.app.routers.events.gallery_url", lambda _db, _public_id: "http://127.0.0.1:8000/gallery/test")
    with SessionLocal() as db:
        result = event_preflight(db, db.get(Event, event.id))
    check = next(check for check in result["checks"] if check["key"] == "public_gallery_url")
    assert not check["ok"]
    assert "PUBLIC_GALLERY_BASE_URL" in check["message"]
    assert ".env" in check["message"]


def test_admin_can_configure_instagram_handle_for_gallery(tmp_path: Path, monkeypatch):
    reset_db()
    event = make_event(tmp_path)
    monkeypatch.setattr("local.app.routers.events.cloud_sync_enabled", lambda: False)
    with SessionLocal() as db:
        before = get_gallery_settings(event.id, db=db)
        assert before["instagram_handle"] == "cs.bxxm"
        result = update_gallery_settings(event.id, {"instagram_handle": "@studio.name_2"}, db=db)
        assert result["gallery"]["instagram_handle"] == "studio.name_2"
        assert get_gallery_settings(event.id, db=db)["instagram_handle"] == "studio.name_2"
        with pytest.raises(HTTPException) as exc:
            update_gallery_settings(event.id, {"instagram_handle": "https://evil.example"}, db=db)
        assert exc.value.status_code == 422


def test_settings_endpoint_rejects_unlisted_secret_keys():
    reset_db()
    with SessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            save_settings({"google_refresh_token": "must-not-be-set-here"}, db=db)
        assert exc.value.status_code == 400
        assert db.get(Setting, "google_refresh_token") is None


def test_init_db_migrates_plaintext_gallery_pin_to_hash(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    with SessionLocal() as db:
        row = db.get(Event, event.id)
        row.gallery_json = json.dumps({"optional_pin": "246810"})
        db.commit()
    init_db()
    with SessionLocal() as db:
        row = db.get(Event, event.id)
        saved_pin = json.loads(row.gallery_json)["optional_pin"]
        assert saved_pin.startswith(("hmac256$", "sha256$"))
        assert saved_pin != "246810"


def test_permanently_failed_upload_job_marks_upload_failed(tmp_path: Path):
    reset_db()
    event = make_event(tmp_path)
    variant = Path(event.root_path) / "FINISHED" / "failed.jpg"
    variant.write_bytes(b"image")
    with SessionLocal() as db:
        photo = Photo(event_id=event.id, capture_id="failed", filename="failed.jpg", checksum="f" * 64)
        db.add(photo)
        db.flush()
        upload = Upload(event_id=event.id, photo_id=photo.id, variant="finished", local_path=str(variant))
        db.add(upload)
        db.flush()
        job = Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", state="PROCESSING", attempts=5, max_attempts=5, payload_json=json.dumps({"upload_id": upload.id}))
        db.add(job)
        db.commit()
        JobWorker(1)._fail_or_retry(db, job, "permanent upload error")
        db.refresh(upload)
        assert upload.state == "FAILED"
        assert upload.error == "permanent upload error"
