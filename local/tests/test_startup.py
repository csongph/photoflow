import asyncio
import base64
import hashlib
import hmac
import time

import pytest
from fastapi.testclient import TestClient


def test_app_starts_and_healthz_works_without_frames_directory(tmp_path, monkeypatch):
    from local.app import main

    monkeypatch.setattr(main.settings, "local_host", "127.0.0.1")
    monkeypatch.setattr(main, "frames_dir", tmp_path / "missing-frames")
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "recover_jobs", lambda: None)
    monkeypatch.setattr(main.worker, "start", lambda: None)
    monkeypatch.setattr(main.worker, "stop", lambda: None)

    class EmptyQuery:
        def filter(self, *_args):
            return self

        def all(self):
            return []

    class EmptySession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def query(self, *_args):
            return EmptyQuery()

    monkeypatch.setattr(main, "SessionLocal", EmptySession)

    with TestClient(main.app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_network_bind_requires_admin_pin(monkeypatch):
    from local.app import main

    monkeypatch.setattr(main.settings, "local_host", "0.0.0.0")
    monkeypatch.delenv("ADMIN_PIN", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    async def start():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(RuntimeError, match="ต้องตั้ง ADMIN_PIN"):
        asyncio.run(start())


def test_session_secret_does_not_fall_back_to_pin(monkeypatch):
    from local.app.security import valid_session

    monkeypatch.delenv("ADMIN_SESSION_SECRET", raising=False)
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.setenv("ADMIN_PIN", "824026")
    payload = f"admin:{int(time.time()) + 60}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    legacy_key = hashlib.sha256(b"824026").digest()
    legacy_signature = hmac.new(legacy_key, encoded.encode("utf-8"), hashlib.sha256).hexdigest()

    assert not valid_session(f"{encoded}.{legacy_signature}")
