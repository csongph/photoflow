from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, select

from ..database import SessionLocal
from ..models import Event, Job, Photo, Setting, Upload
from ..processing.pipeline import UnsupportedRawError, process_photo
from ..sync.cloud import delete_photo_strip_asset, enabled as cloud_sync_enabled, list_cloud_event_index, list_cloud_events, sync_card_template, sync_event, sync_photo, sync_photo_strip_asset
from ..uploader.storage import GoogleAuthorizationExpired, env_provider

log = logging.getLogger("photoflow")


REQUIRED_GALLERY_UPLOADS = {"finished", "preview", "thumbnail"}


class PublishDeferred(RuntimeError):
    """A publish job is waiting for an event or its Drive uploads."""


def required_uploads_done(db, photo_id: str) -> bool:
    uploaded = {
        upload.variant
        for upload in db.query(Upload).filter(
            Upload.photo_id == photo_id,
            Upload.variant.in_(REQUIRED_GALLERY_UPLOADS),
            Upload.state == "UPLOADED",
            Upload.object_id != "",
        )
    }
    return REQUIRED_GALLERY_UPLOADS.issubset(uploaded)


def recover_publish_jobs(db, event_id: str | None = None) -> None:
    query = db.query(Photo).filter(
        Photo.published.is_(False),
        Photo.hidden.is_(False),
        Photo.status.in_(("PROCESSED", "AWAITING_REVIEW")),
        Photo.finished_path != "",
    )
    if event_id:
        query = query.filter(Photo.event_id == event_id)
    for photo in query.all():
        event = db.get(Event, photo.event_id)
        if not event or event.publishing_paused or not auto_publish_enabled(event):
            continue
        if gallery_uploads_required(event) and not required_uploads_done(db, photo.id):
            continue
        pending = db.query(Job).filter(
            Job.event_id == event.id,
            Job.photo_id == photo.id,
            Job.type == "PUBLISH_PHOTO",
            Job.state.in_(("QUEUED", "RETRYING", "PROCESSING")),
        ).first()
        if pending:
            if pending.state != "PROCESSING":
                pending.state = "QUEUED"
                pending.attempts = 0
                pending.error = ""
                pending.available_at = datetime.utcnow()
        else:
            db.add(Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO", priority=70))
    db.commit()


def drive_required(event: Event) -> bool:
    try:
        drive = json.loads(event.drive_json or "{}")
    except json.JSONDecodeError:
        drive = {}
    return bool(drive.get("upload_finished_photos"))


def gallery_uploads_required(event: Event) -> bool:
    """Cloud galleries need remote variants even when Drive upload is optional locally."""
    return drive_required(event) or cloud_sync_enabled()


def auto_publish_enabled(event: Event) -> bool:
    return True


def drive_filename(event: Event | None, upload: Upload) -> str:
    source = Path(upload.local_path)
    event_name = (event.slug if event and event.slug else event.name if event else upload.event_id).strip()
    safe_event = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in event_name)[:70] or "event"
    return f"{safe_event}__{source.name}"


class JobWorker:
    def __init__(self, worker_count: int = 2):
        self.worker_count = max(1, min(worker_count, 6))
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []
        self._claim_lock = threading.Lock()
        self._cloud_poll_thread: threading.Thread | None = None
        self._last_cloud_poll = float("-inf")

    def start(self) -> None:
        if self.threads:
            return
        self._recover_publish_jobs()
        self._cloud_poll_thread = threading.Thread(target=self._poll_cloud_events, name="photoflow-cloud-events", daemon=True)
        self._cloud_poll_thread.start()
        for idx in range(self.worker_count):
            thread = threading.Thread(target=self._run, name=f"photoflow-worker-{idx}", daemon=True)
            thread.start()
            self.threads.append(thread)

    def _recover_publish_jobs(self) -> None:
        with SessionLocal() as db:
            recover_publish_jobs(db)

    def stop(self) -> None:
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=2)
        if self._cloud_poll_thread:
            self._cloud_poll_thread.join(timeout=2)

    def _poll_cloud_events(self) -> None:
        try:
            interval = min(3600, max(30, int(os.getenv("CLOUD_EVENT_POLL_SECONDS", "60"))))
        except ValueError:
            interval = 60
            log.warning("Invalid CLOUD_EVENT_POLL_SECONDS; using 60 seconds")
        try:
            import_interval = min(86400, max(60, int(os.getenv("CLOUD_EVENT_IMPORT_POLL_SECONDS", "300"))))
        except ValueError:
            import_interval = 300
            log.warning("Invalid CLOUD_EVENT_IMPORT_POLL_SECONDS; using 300 seconds")
        while not self.stop_event.is_set():
            if cloud_sync_enabled():
                try:
                    cloud_index = list_cloud_event_index(strict=True)
                    with SessionLocal() as db:
                        repairs = self._enqueue_cloud_repairs(db, cloud_index)
                    if repairs["events"] or repairs["photos"]:
                        log.warning(
                            "Cloud sync repair queued: %s missing event(s), %s missing photo(s)",
                            repairs["events"],
                            repairs["photos"],
                        )
                except Exception:
                    log.exception("Cloud sync reconciliation failed; will retry")
                if time.monotonic() - self._last_cloud_poll >= import_interval:
                    try:
                        from ..routers.events import import_cloud_events
                        with SessionLocal() as db:
                            cursor_setting = db.get(Setting, "last_cloud_events_updated_since")
                            cursor = cursor_setting.value if cursor_setting and cursor_setting.value else None
                        cloud_events = list_cloud_events(strict=True, updated_since=cursor)
                        with SessionLocal() as db:
                            result = import_cloud_events(db, cloud_events)
                            latest = max((str(row.get("updated_at") or "") for row in cloud_events), default="")
                            if latest:
                                latest_cursor = datetime.fromisoformat(latest.replace("Z", "+00:00")) + timedelta(microseconds=1)
                                db.merge(Setting(key="last_cloud_events_updated_since", value=latest_cursor.isoformat()))
                                db.commit()
                        self._last_cloud_poll = time.monotonic()
                        if result["created"] or result["updated"]:
                            log.info("Cloud event import: imported %s new event(s), updated %s", result["created"], result["updated"])
                    except Exception:
                        log.exception("Cloud event import failed; will retry")
            self.stop_event.wait(interval)

    def _enqueue_cloud_repairs(self, db, cloud_events: list[dict]) -> dict[str, int]:
        """Queue local published data that is missing from Cloud for automatic recovery."""
        remote_photos: dict[str, set[str]] = {}
        remote_photo_variants: dict[str, dict[str, set[str]]] = {}
        remote_ids: set[str] = set()
        for remote in cloud_events:
            public_id = str(remote.get("public_id") or "").strip()
            if not public_id:
                continue
            remote_ids.add(public_id)
            photos = remote.get("photos") if isinstance(remote.get("photos"), list) else None
            if photos is not None:
                remote_photos[public_id] = {
                    str(photo.get("local_photo_id") or "").strip()
                    for photo in photos
                    if isinstance(photo, dict) and photo.get("published") is True and photo.get("local_photo_id")
                }
                remote_photo_variants[public_id] = {
                    str(photo.get("local_photo_id") or "").strip(): {
                        str(variant.get("kind") or "").strip()
                        for variant in photo.get("variants", [])
                        if isinstance(variant, dict) and variant.get("kind")
                    }
                    for photo in photos
                    if isinstance(photo, dict) and photo.get("published") is True and photo.get("local_photo_id")
                }
            elif isinstance(remote.get("photo_ids"), list):
                remote_photos[public_id] = {str(photo_id).strip() for photo_id in remote["photo_ids"] if photo_id}
                remote_photo_variants[public_id] = {}
            else:
                photos = []
                remote_photos[public_id] = {
                    str(photo.get("local_photo_id") or "").strip()
                    for photo in photos
                    if isinstance(photo, dict) and photo.get("published") is True and photo.get("local_photo_id")
                }
                remote_photo_variants[public_id] = {}

        queued_events = queued_photos = 0
        local_events = db.query(Event).all()
        active_states = ("QUEUED", "RETRYING", "PROCESSING")
        for event in local_events:
            try:
                settings = json.loads(event.gallery_json or "{}")
            except (TypeError, json.JSONDecodeError):
                settings = {}
            if not isinstance(settings, dict):
                settings = {}
            if settings.get("cloud_mirror") or event.status == "CLOUD":
                continue

            event_missing = event.public_id not in remote_ids
            if event_missing:
                pending_event = db.query(Job.id).filter(
                    Job.event_id == event.id,
                    Job.type == "SYNC_EVENT",
                    Job.state.in_(active_states),
                ).first()
                if not pending_event:
                    db.add(Job(
                        event_id=event.id,
                        type="SYNC_EVENT",
                        priority=25,
                        payload_json=json.dumps({"repair_gallery": True}),
                    ))
                    queued_events += 1

            present_photo_ids = remote_photos.get(event.public_id, set())
            for photo in db.query(Photo).filter(Photo.event_id == event.id, Photo.published.is_(True)).all():
                # The repair SYNC_EVENT job enqueues this event's photos only
                # after its metadata has reached Cloud, avoiding a 409 race.
                if event_missing:
                    continue
                if photo.id in present_photo_ids:
                    remote_kinds = remote_photo_variants.get(event.public_id, {}).get(photo.id)
                    if remote_kinds is None:
                        continue
                    missing_kinds = REQUIRED_GALLERY_UPLOADS - remote_kinds
                    if not missing_kinds:
                        continue
                    needs_upload = False
                    repair_possible = True
                    for kind in missing_kinds:
                        path = getattr(photo, {"finished": "finished_path", "preview": "preview_path", "thumbnail": "thumbnail_path"}[kind], "")
                        upload = db.query(Upload).filter(Upload.photo_id == photo.id, Upload.variant == kind).first()
                        if upload and upload.state in {"READY_TO_UPLOAD", "FAILED"}:
                            repair_possible = False
                            continue
                        if not path or not Path(path).is_file():
                            repair_possible = False
                            continue
                        if upload and upload.state == "UPLOADING":
                            needs_upload = True
                            continue
                        pending_upload = db.query(Job.id).filter(
                            Job.event_id == event.id,
                            Job.photo_id == photo.id,
                            Job.type == "UPLOAD_VARIANT",
                            Job.state.in_(active_states),
                            Job.payload_json.contains(upload.id if upload else ""),
                        ).first() if upload else None
                        if pending_upload:
                            needs_upload = True
                            continue
                        if not upload:
                            upload = Upload(event_id=event.id, photo_id=photo.id, variant=kind, local_path=path)
                            db.add(upload)
                            db.flush()
                        upload.local_path = path
                        # The Cloud index says this variant is absent, so an
                        # old Drive object ID cannot be trusted as proof of upload.
                        upload.object_id = ""
                        upload.state = "QUEUED"
                        upload.error = ""
                        db.add(Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", priority=25, payload_json=json.dumps({"upload_id": upload.id})))
                        queued_photos += 1
                        needs_upload = True
                    if not needs_upload and repair_possible:
                        pending_photo = db.query(Job.id).filter(
                            Job.event_id == event.id,
                            Job.photo_id == photo.id,
                            Job.type == "SYNC_PHOTO",
                            Job.state.in_(active_states),
                        ).first()
                        if not pending_photo:
                            db.add(Job(event_id=event.id, photo_id=photo.id, type="SYNC_PHOTO", priority=35))
                            queued_photos += 1
                    continue
                pending_photo = db.query(Job.id).filter(
                    Job.event_id == event.id,
                    Job.photo_id == photo.id,
                    Job.type == "SYNC_PHOTO",
                    Job.state.in_(active_states),
                ).first()
                if not pending_photo:
                    db.add(Job(event_id=event.id, photo_id=photo.id, type="SYNC_PHOTO", priority=35))
                    queued_photos += 1

        if queued_events or queued_photos:
            db.commit()
        return {"events": queued_events, "photos": queued_photos}

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                handled = self._handle_one()
            except Exception:
                # A worker must survive unexpected queue/database errors. An
                # uncaught exception here permanently kills this worker thread.
                log.exception("Unexpected error in %s; worker will continue", threading.current_thread().name)
                time.sleep(1)
                continue
            if not handled:
                time.sleep(0.7)

    def _claim_job(self, db) -> Job | None:
        with self._claim_lock:
            job = db.execute(
                select(Job)
                .where(and_(Job.state.in_(["QUEUED", "RETRYING"]), Job.available_at <= datetime.utcnow()))
                .order_by(Job.priority.asc(), Job.created_at.asc())
                .limit(1)
            ).scalar_one_or_none()
            if not job:
                return None
            job.state = "PROCESSING"
            job.attempts += 1
            db.commit()
            db.refresh(job)
            return job

    def _handle_one(self) -> bool:
        with SessionLocal() as db:
            job = self._claim_job(db)
            if not job:
                return False
            # Save the scalar key before processing. The job row may be removed
            # concurrently when its event is deleted while a network upload is
            # in progress, which expires the ORM object's attributes.
            job_id = job.id
            try:
                if job.type == "PROCESS_PHOTO":
                    self._process_photo(db, job)
                elif job.type == "UPLOAD_VARIANT":
                    self._upload_variant(db, job)
                elif job.type == "PUBLISH_PHOTO":
                    self._publish_photo(db, job)
                elif job.type == "SYNC_EVENT":
                    self._sync_event(db, job)
                elif job.type == "SYNC_CARD_TEMPLATE":
                    event = db.get(Event, job.event_id)
                    if not event or not sync_card_template(event, strict=True):
                        raise RuntimeError("Could not sync card template")
                elif job.type == "SYNC_PHOTO_STRIP_ASSET":
                    event = db.get(Event, job.event_id)
                    payload = json.loads(job.payload_json or "{}")
                    if not event or not sync_photo_strip_asset(event, str(payload.get("theme_id") or ""), int(payload.get("photo_count") or 0), strict=True):
                        raise RuntimeError("Could not sync Photo Strip layout")
                elif job.type == "DELETE_PHOTO_STRIP_ASSET":
                    event = db.get(Event, job.event_id)
                    payload = json.loads(job.payload_json or "{}")
                    if event and not delete_photo_strip_asset(event, str(payload.get("theme_id") or ""), int(payload.get("photo_count") or 0), strict=True):
                        raise RuntimeError("Could not delete Photo Strip layout from cloud")
                elif job.type == "SYNC_PHOTO":
                    self._sync_photo(db, job)
                job.state = "PROCESSED"
                db.commit()
            except PublishDeferred as exc:
                db.rollback()
                current_job = db.get(Job, job_id)
                if current_job is not None:
                    current_job.state = "RETRYING"
                    current_job.attempts = max(0, current_job.attempts - 1)
                    current_job.available_at = datetime.utcnow() + timedelta(seconds=30)
                    current_job.error = str(exc)[:2000]
                    db.commit()
            except Exception as exc:
                log.exception("Job failed: %s", job_id)
                db.rollback()
                current_job = db.get(Job, job_id)
                if current_job is None:
                    log.info("Discarding result for job %s because it was deleted during processing", job_id)
                else:
                    self._fail_or_retry(db, current_job, str(exc))
            return True

    def _process_photo(self, db, job: Job) -> None:
        event = db.get(Event, job.event_id)
        photo = db.get(Photo, job.photo_id)
        if not event or not photo:
            raise RuntimeError("Missing event or photo")
        try:
            photo.status = "PROCESSING"
            db.commit()
            process_photo(db, event, photo)
        except UnsupportedRawError as exc:
            photo.status = "FAILED"
            photo.error = str(exc)
            db.commit()
            return
        for variant, local_path in (("finished", photo.finished_path), ("preview", photo.preview_path), ("thumbnail", photo.thumbnail_path)):
            if not local_path:
                continue
            upload = db.query(Upload).filter(Upload.photo_id == photo.id, Upload.variant == variant).first()
            if not upload:
                upload = Upload(event_id=event.id, photo_id=photo.id, variant=variant, local_path=local_path)
                db.add(upload)
                db.flush()
            else:
                upload.local_path = local_path
                upload.object_id = ""
                upload.state = "QUEUED"
                upload.error = ""
            db.add(Job(event_id=event.id, photo_id=photo.id, type="UPLOAD_VARIANT", priority=30, payload_json=json.dumps({"upload_id": upload.id})))
        if gallery_uploads_required(event):
            if self._required_uploads_done(db, photo.id):
                if not event.publishing_paused and auto_publish_enabled(event):
                    db.add(Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO", priority=70))
                elif not auto_publish_enabled(event):
                    photo.status = "AWAITING_REVIEW"
            else:
                photo.status = "AWAITING_UPLOAD"
        elif not gallery_uploads_required(event) and not event.publishing_paused and auto_publish_enabled(event):
            db.add(Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO", priority=70))
        elif not gallery_uploads_required(event) and not auto_publish_enabled(event):
            photo.status = "AWAITING_REVIEW"
        db.commit()

    def _upload_variant(self, db, job: Job) -> None:
        payload = json.loads(job.payload_json or "{}")
        upload = db.get(Upload, payload.get("upload_id"))
        if not upload:
            return
        already_uploaded = bool(upload.object_id)
        if not Path(upload.local_path).exists():
            raise RuntimeError("Variant file is missing")
        from ..routers.google import google_refresh_token

        refresh_token = google_refresh_token(db)
        root_folder = (db.get(Setting, "drive_root").value if db.get(Setting, "drive_root") else "CS.BXXM Events")
        provider = env_provider(refresh_token, root_folder)
        if not provider.configured:
            upload.state = "READY_TO_UPLOAD"
            upload.error = "Google Drive is not connected; waiting for setup."
            event = db.get(Event, upload.event_id)
            photo = db.get(Photo, upload.photo_id)
            if event and photo and cloud_sync_enabled():
                photo.status = "AWAITING_UPLOAD"
            db.commit()
            return
        event = db.get(Event, upload.event_id)
        photo = db.get(Photo, upload.photo_id)
        remote_key = drive_filename(event, upload)
        result = {"id": upload.object_id} if already_uploaded else None
        try:
            if not already_uploaded:
                upload.state = "UPLOADING"
                db.commit()
                result = provider.upload_file(Path(upload.local_path), remote_key, "")
                upload.object_id = result["id"]
                upload.state = "UPLOADED"
                upload.error = ""
                db.commit()
            assert result is not None
            provider.ensure_public_permission(upload.object_id)
        except GoogleAuthorizationExpired as exc:
            token_setting = db.get(Setting, "google_refresh_token")
            if token_setting:
                token_setting.value = ""
            upload.state = "UPLOADED" if upload.object_id else "READY_TO_UPLOAD"
            upload.error = str(exc)
            db.commit()
            log.warning("Google Drive authorization expired; uploads paused until reconnect")
            return
        upload.state = "UPLOADED"
        upload.error = ""
        all_gallery_files_uploaded = False
        if photo:
            photo.storage_provider = provider.name
            if upload.variant == "finished":
                photo.storage_object_id = result["id"]
            elif upload.variant == "thumbnail":
                photo.thumbnail_object_id = result["id"]
            elif upload.variant == "preview":
                photo.preview_object_id = result["id"]
            # SessionLocal disables autoflush, so persist the completed upload
            # before checking whether every required file is ready to publish.
            db.flush()
            all_gallery_files_uploaded = bool(event and gallery_uploads_required(event) and self._required_uploads_done(db, photo.id))
            if all_gallery_files_uploaded and not photo.published:
                if auto_publish_enabled(event):
                    db.add(Job(event_id=event.id, photo_id=photo.id, type="PUBLISH_PHOTO", priority=70))
                else:
                    photo.status = "AWAITING_REVIEW"
            elif all_gallery_files_uploaded and photo.published and cloud_sync_enabled():
                pending_sync = db.query(Job).filter(
                    Job.event_id == event.id,
                    Job.photo_id == photo.id,
                    Job.type == "SYNC_PHOTO",
                    Job.state.in_(["QUEUED", "RETRYING", "PROCESSING"]),
                ).first()
                if not pending_sync:
                    db.add(Job(event_id=event.id, photo_id=photo.id, type="SYNC_PHOTO", priority=60))
        db.commit()

    def _publish_photo(self, db, job: Job) -> None:
        event = db.get(Event, job.event_id)
        photo = db.get(Photo, job.photo_id)
        if not event or not photo:
            return
        if gallery_uploads_required(event) and not self._required_uploads_done(db, photo.id):
            raise PublishDeferred("Waiting for Google Drive uploads before publishing")
        if event.publishing_paused:
            raise PublishDeferred("Publishing is paused")
        if not auto_publish_enabled(event):
            photo.status = "AWAITING_REVIEW"
            db.commit()
            return
        photo.published = True
        photo.hidden = False
        photo.status = "PUBLISHED"
        db.flush()
        sync_photo(event, photo, strict=cloud_sync_enabled())
        db.commit()

    def _sync_event(self, db, job: Job) -> None:
        event = db.get(Event, job.event_id)
        if event:
            sync_event(event, strict=cloud_sync_enabled())
            try:
                repair_gallery = json.loads(job.payload_json or "{}").get("repair_gallery") is True
            except (TypeError, json.JSONDecodeError):
                repair_gallery = False
            if repair_gallery:
                for photo in db.query(Photo).filter(Photo.event_id == event.id, Photo.published.is_(True)).all():
                    pending = db.query(Job.id).filter(
                        Job.event_id == event.id,
                        Job.photo_id == photo.id,
                        Job.type == "SYNC_PHOTO",
                        Job.state.in_(("QUEUED", "RETRYING", "PROCESSING")),
                    ).first()
                    if not pending:
                        db.add(Job(event_id=event.id, photo_id=photo.id, type="SYNC_PHOTO", priority=35))

    def _sync_photo(self, db, job: Job) -> None:
        event = db.get(Event, job.event_id)
        photo = db.get(Photo, job.photo_id)
        if event and photo:
            sync_photo(event, photo, strict=cloud_sync_enabled())

    def _required_uploads_done(self, db, photo_id: str) -> bool:
        return required_uploads_done(db, photo_id)

    def _fail_or_retry(self, db, job: Job, error: str) -> None:
        job.error = error[:2000]
        if job.attempts < job.max_attempts:
            job.state = "RETRYING"
            job.available_at = datetime.utcnow() + timedelta(seconds=min(1800, 2 ** job.attempts))
        else:
            job.state = "FAILED"
            if job.type == "UPLOAD_VARIANT":
                try:
                    upload_id = json.loads(job.payload_json or "{}").get("upload_id")
                except (TypeError, json.JSONDecodeError):
                    upload_id = None
                upload = db.get(Upload, upload_id) if upload_id else None
                if upload:
                    upload.state = "FAILED"
                    upload.error = error[:2000]
            photo = db.get(Photo, job.photo_id) if job.photo_id else None
            if photo and not photo.finished_path:
                photo.status = "FAILED"
                photo.error = error[:2000]
        db.commit()


def recover_jobs() -> None:
    with SessionLocal() as db:
        for job in db.execute(select(Job).where(Job.state.in_(["PROCESSING", "UPLOADING", "UPLOADING_VARIANT"]))).scalars():
            job.state = "RETRYING"
            job.available_at = datetime.utcnow()
        db.commit()
