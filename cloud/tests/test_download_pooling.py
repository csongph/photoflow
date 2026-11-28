from __future__ import annotations

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from cloud.app.models import CardTemplate, Event, GallerySettings, Photo, PhotoVariant
from cloud.app.routers import gallery as gallery_router


pytestmark = pytest.mark.cloud
_current_session: ContextVar[object] = ContextVar("test_download_session")


class FakeQuery:
    def __init__(self, db, entities):
        self.db = db
        self.entities = entities

    def join(self, *_args):
        return self

    def filter(self, *_args):
        return self

    def first(self):
        if len(self.entities) == 2 and self.entities[0] is Photo.event_id and self.entities[1] is Photo.filename:
            return self.db.event.id, "photo.jpg"
        if len(self.entities) == 1 and self.entities[0] is Event:
            return self.db.event
        if len(self.entities) == 1 and self.entities[0] is CardTemplate.event_id:
            return None
        return None

    def all(self):
        return self.db.variants if len(self.entities) == 1 and self.entities[0] is PhotoVariant else []

    def count(self):
        return 0


class FakeSession:
    def __init__(self, event, settings, variants):
        self.event = event
        self.settings = settings
        self.variants = variants
        self.closed = False

    def query(self, *entities):
        return FakeQuery(self, entities)

    def get(self, model, _identity):
        if model is Event:
            return self.event
        if model is GallerySettings:
            return self.settings
        return None

    def close(self):
        self.closed = True


def _request() -> Request:
    return Request({
        "type": "http", "scheme": "https", "method": "GET", "path": "/api/gallery/event/photos/photo/download",
        "headers": [], "query_string": b"", "server": ("localhost", 443), "client": ("127.0.0.1", 1),
    })


def test_twenty_slow_downloads_release_db_and_leave_event_loop_responsive(monkeypatch):
    async def run():
        event = SimpleNamespace(id="event-id", public_id="event", pin_hash="", name="Test Event", event_date="")
        settings = SimpleNamespace(enabled=True, allow_download=True, card_template_name="", photo_strip_config_json="{}", credit_text="", report_contact="")
        variants = [SimpleNamespace(kind="finished", storage_provider="google_drive", storage_object_id="drive-photo")]
        sessions = []
        first_started = asyncio.Event()
        active = 0
        max_active = 0

        class SlowResponse:
            status_code = 200
            headers = {"content-type": "image/jpeg"}

            async def __aenter__(self):
                nonlocal active, max_active
                session = _current_session.get()
                assert session.closed, "DB connection must be released before the upstream download"
                active += 1
                max_active = max(max_active, active)
                first_started.set()
                await asyncio.sleep(3)
                return self

            async def __aexit__(self, *_args):
                nonlocal active
                active -= 1

            async def aiter_bytes(self, _chunk_size):
                yield b"\xff\xd8\xff" + b"0" * 32

        class SlowClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def stream(self, *_args, **_kwargs):
                return SlowResponse()

        monkeypatch.setattr(gallery_router.httpx, "AsyncClient", SlowClient)

        async def download_once():
            db = FakeSession(event, settings, variants)
            sessions.append(db)
            token = _current_session.set(db)
            try:
                return await gallery_router.download_photo("event", "photo", _request(), Response(), db)
            finally:
                _current_session.reset(token)

        downloads = [asyncio.create_task(download_once()) for _ in range(20)]
        await asyncio.wait_for(first_started.wait(), timeout=1)

        # This synchronous gallery route runs while all download tasks are awaiting Drive.
        started = asyncio.get_running_loop().time()
        gallery_result = await asyncio.to_thread(gallery_router.gallery, "event", _request(), FakeSession(event, settings, variants), Response())
        assert gallery_result["event"]["name"] == "Test Event"
        assert asyncio.get_running_loop().time() - started < 0.5

        responses = await asyncio.gather(*downloads)
        assert max_active <= 8
        assert all(db.closed for db in sessions)
        for result in responses:
            assert result.media_type == "image/jpeg"
            if result.background:
                await result.background()

    asyncio.run(run())
