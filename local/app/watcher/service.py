from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from ..database import SessionLocal
from ..models import Event, Job, Photo
from ..utils.files import atomic_copy, guess_mime, is_raw, is_supported, sanitize_filename, sha256_file, unique_path, wait_until_stable

log = logging.getLogger("photoflow")
RETRY_BACKOFF_SECONDS = (5, 15, 45, 45)
WATCHER_WORKERS = 2
WATCHER_QUEUE_SIZE = 256
RESCAN_SECONDS = 30


class FileNotStableError(RuntimeError):
    pass


class IncomingHandler(FileSystemEventHandler):
    def __init__(self, event_id: str):
        self.event_id = event_id
        self._lock = threading.Lock()
        self._processing: set[Path] = set()
        self._pending: set[Path] = set()
        self._queue: queue.Queue[Path] = queue.Queue(maxsize=WATCHER_QUEUE_SIZE)
        self._stop_event = threading.Event()
        self._worker_threads: list[threading.Thread] = []
        self._rescan_thread: threading.Thread | None = None

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self.enqueue(Path(event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self.enqueue(Path(event.src_path))

    def start(self, incoming: Path) -> None:
        self._stop_event.clear()
        self._worker_threads = [
            threading.Thread(target=self._worker, name=f"photoflow-watcher-{self.event_id[:8]}-{index}", daemon=True)
            for index in range(WATCHER_WORKERS)
        ]
        for thread in self._worker_threads:
            thread.start()
        self.rescan(incoming)
        self._rescan_thread = threading.Thread(target=self._rescan_loop, args=(incoming,), name=f"photoflow-rescan-{self.event_id[:8]}", daemon=True)
        self._rescan_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        for thread in self._worker_threads:
            thread.join(timeout=2)
        if self._rescan_thread:
            self._rescan_thread.join(timeout=2)

    def enqueue(self, path: Path) -> None:
        try:
            normalized = path.resolve()
        except OSError:
            normalized = path
        if normalized.name.endswith(".processing.tmp") or not is_supported(normalized):
            return
        with self._lock:
            if normalized in self._pending or normalized in self._processing:
                return
            try:
                self._queue.put_nowait(normalized)
            except queue.Full:
                log.warning("Watcher queue is full; file will be found by rescan: %s", normalized)
                return
            self._pending.add(normalized)

    def rescan(self, incoming: Path) -> None:
        try:
            for path in incoming.iterdir():
                if path.is_file():
                    self.enqueue(path)
        except (PermissionError, OSError):
            log.exception("Could not rescan incoming folder for event %s", self.event_id)

    def _rescan_loop(self, incoming: Path) -> None:
        while not self._stop_event.wait(RESCAN_SECONDS):
            self.rescan(incoming)

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                path = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process_path(path)
            finally:
                self._queue.task_done()

    def process_path(self, path: Path) -> None:
        source = Path(path)
        for attempt in range(len(RETRY_BACKOFF_SECONDS) + 1):
            try:
                path = source.resolve()
                break
            except (PermissionError, OSError):
                if attempt >= len(RETRY_BACKOFF_SECONDS):
                    log.exception("Could not resolve incoming file path after retries: %s", source)
                    return
                time.sleep(RETRY_BACKOFF_SECONDS[attempt])
        with self._lock:
            self._pending.discard(path)
            if path in self._processing:
                return
            self._processing.add(path)
        try:
            if not path.exists():
                return
            for attempt in range(len(RETRY_BACKOFF_SECONDS) + 1):
                try:
                    self._process_stable_path(path)
                    return
                except IntegrityError:
                    return
                except (PermissionError, OSError, SQLAlchemyError):
                    if attempt >= len(RETRY_BACKOFF_SECONDS):
                        log.exception("Giving up after retries for incoming file: %s", path)
                        return
                    delay = RETRY_BACKOFF_SECONDS[attempt]
                    log.exception("Could not process incoming file; retry %s/%s in %s seconds: %s", attempt + 1, len(RETRY_BACKOFF_SECONDS), delay, path)
                    time.sleep(delay)
                except FileNotStableError:
                    if attempt >= len(RETRY_BACKOFF_SECONDS):
                        log.warning("File did not become stable after retries: %s", path)
                        return
                    delay = RETRY_BACKOFF_SECONDS[attempt]
                    log.warning("File is still changing; retry %s/%s in %s seconds: %s", attempt + 1, len(RETRY_BACKOFF_SECONDS), delay, path)
                    time.sleep(delay)
        finally:
            with self._lock:
                self._processing.discard(path)

    def _process_stable_path(self, path: Path) -> None:
        if not is_supported(path):
            return
        if not wait_until_stable(path):
            raise FileNotStableError(path)
        with SessionLocal() as db:
            event = db.get(Event, self.event_id)
            if not event:
                return
            checksum = sha256_file(path)
            existing = db.query(Photo).filter(Photo.event_id == event.id, Photo.checksum == checksum).first()
            if existing:
                return
            filename = sanitize_filename(path.name)
            capture_id = path.stem.lower()
            original_dir = Path(event.root_path) / "ORIGINAL"
            original_path = unique_path(original_dir / filename)
            atomic_copy(path, original_path)
            filename = original_path.name
            photo = Photo(
                event_id=event.id,
                capture_id=capture_id,
                filename=filename,
                original_path=str(original_path),
                checksum=checksum,
                file_size=path.stat().st_size,
                mime_type=guess_mime(path),
                raw_path=str(original_path) if is_raw(path) else "",
                status="BACKED_UP",
            )
            db.add(photo)
            try:
                db.flush()
                if is_raw(path):
                    photo.status = "FAILED"
                    photo.error = "RAW preserved. Gallery processing waits for a JPEG pair or rawpy support."
                else:
                    db.add(Job(event_id=event.id, photo_id=photo.id, type="PROCESS_PHOTO", priority=20))
                    photo.status = "QUEUED"
                db.commit()
            except IntegrityError:
                db.rollback()
                if original_path.exists():
                    log.info("Duplicate capture ignored after original backup: %s", original_path)


class WatcherManager:
    def __init__(self):
        self.observers: dict[str, Observer] = {}
        self.handlers: dict[str, IncomingHandler] = {}

    def start_event(self, event: Event) -> None:
        if event.id in self.observers:
            return
        incoming = Path(event.incoming_path)
        incoming.mkdir(parents=True, exist_ok=True)
        handler = IncomingHandler(event.id)
        observer = Observer()
        observer.schedule(handler, str(incoming), recursive=False)
        observer.start()
        self.observers[event.id] = observer
        self.handlers[event.id] = handler
        handler.start(incoming)

    def stop_event(self, event_id: str) -> None:
        observer = self.observers.pop(event_id, None)
        if observer:
            observer.stop()
            observer.join(timeout=3)
        handler = self.handlers.pop(event_id, None)
        if handler:
            handler.stop()

    def stop_all(self) -> None:
        for event_id in list(self.observers):
            self.stop_event(event_id)


watcher_manager = WatcherManager()
