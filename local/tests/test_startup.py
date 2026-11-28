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
