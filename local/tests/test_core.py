from __future__ import annotations

import ast
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import create_engine, inspect, text

from PIL import Image
from PIL import ImageStat

from local.app.processing.corrections import apply_natural_corrections
from local.app.processing.pipeline import apply_photobooth_frame, fit_long_edge, open_source_image, save_jpeg_atomic
from local.app.models import Event, Setting
from local.app.database import SessionLocal, engine, init_db, migrate_sqlite_schema
from local.app.routers.events import qr_png_bytes
from local.app.token_crypto import decrypt_token, encrypt_token
from local.app.security import make_session, valid_session
from local.app.utils.files import atomic_copy, safe_slug, sanitize_filename, sha256_file, unique_path, wait_until_stable


def test_safe_slug():
    assert safe_slug("Freshy 2026 !!") == "Freshy_2026"


def test_sqlite_connections_use_wal_and_foreign_keys():
    if engine.dialect.name != "sqlite":
        return
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() >= 1000
    init_db()
    with SessionLocal() as db:
        assert db.get(Setting, "schema_version").value == "3"


def test_sqlite_migration_adds_columns_to_legacy_tables(tmp_path: Path):
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'legacy.sqlite'}")
    with legacy_engine.begin() as connection:
        connection.execute(text("CREATE TABLE events (id TEXT PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE photos (id TEXT PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE jobs (id TEXT PRIMARY KEY)"))
        connection.execute(text("INSERT INTO jobs(id) VALUES ('old-job')"))
        connection.execute(text("CREATE TABLE uploads (id TEXT PRIMARY KEY)"))
    migrate_sqlite_schema(legacy_engine)
    assert "publishing_paused" in {col["name"] for col in inspect(legacy_engine).get_columns("events")}
    assert "published" in {col["name"] for col in inspect(legacy_engine).get_columns("photos")}
    with legacy_engine.connect() as connection:
        assert connection.execute(text("SELECT available_at FROM jobs WHERE id='old-job'")).scalar()
    legacy_engine.dispose()


def test_sqlite_handles_four_concurrent_writers():
    if engine.dialect.name != "sqlite":
        return
    prefix = "concurrent-test-"

    def write_batch(worker: int):
        with SessionLocal() as db:
            db.add_all([Setting(key=f"{prefix}{worker}-{index}", value="ok") for index in range(200)])
            db.commit()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write_batch, range(4)))
    with SessionLocal() as db:
        assert db.query(Setting).filter(Setting.key.like(f"{prefix}%")).count() == 800
        db.query(Setting).filter(Setting.key.like(f"{prefix}%")).delete(synchronize_session=False)
        db.commit()


def test_qr_png_cache_returns_valid_shared_bytes_concurrently():
    qr_png_bytes.cache_clear()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _index: qr_png_bytes("https://example.test/gallery/one"), range(50)))
    assert all(result.startswith(b"\x89PNG\r\n\x1a\n") for result in results)
    assert len(set(results)) == 1
    assert qr_png_bytes.cache_info().misses == 1


def test_google_token_encryption_round_trip_and_legacy_read(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    encrypted = encrypt_token("refresh-token-never-plaintext")
    assert encrypted.startswith("fernet:v1:")
    assert "refresh-token-never-plaintext" not in encrypted
    assert decrypt_token(encrypted) == "refresh-token-never-plaintext"
    assert decrypt_token("legacy-token") == "legacy-token"


def test_gallery_pin_rate_limits_are_scoped_to_each_client_ip():
    from local.app.routers.gallery import _pin_failures, _pin_public_failures, check_pin_rate, record_pin_failure
    client = lambda ip: __import__("starlette.requests", fromlist=["Request"]).Request({
        "type": "http", "method": "POST", "path": "/unlock", "headers": [(b"x-forwarded-for", ip.encode())],
        "query_string": b"", "server": ("localhost", 80), "client": ("127.0.0.1", 1), "scheme": "http",
    })
    _pin_failures.clear()
    _pin_public_failures.clear()
    for _ in range(8):
        record_pin_failure(client("198.51.100.1"), "event")
    assert check_pin_rate(client("198.51.100.1"), "event") > 0
    assert check_pin_rate(client("198.51.100.2"), "event") == 0


def test_gallery_pin_rate_limit_has_a_global_per_gallery_ceiling():
    from local.app.routers.gallery import _pin_public_failures, check_pin_rate
    _pin_public_failures["global-cap-test"] = [__import__("time").monotonic()] * 400
    request = __import__("starlette.requests", fromlist=["Request"]).Request({
        "type": "http", "method": "POST", "path": "/unlock", "headers": [],
        "query_string": b"", "server": ("localhost", 80), "client": ("192.0.2.1", 1), "scheme": "http",
    })
    assert check_pin_rate(request, "global-cap-test") > 0
    _pin_public_failures.pop("global-cap-test", None)


def test_sync_event_skips_unchanged_payload(monkeypatch):
    import local.app.sync.cloud as sync_cloud
    event = Event(public_id="event-hash-test", name="Same", slug="same", root_path="", incoming_path="")
    sync_cloud._synced_event_hashes.pop(event.public_id, None)
    calls = []
    monkeypatch.setattr(sync_cloud, "post", lambda path, payload, strict=False: calls.append(payload) or True)
    assert sync_cloud.sync_event(event)
    assert sync_cloud.sync_event(event)
    event.name = "Changed"
    assert sync_cloud.sync_event(event)
    assert len(calls) == 2


def test_cloud_event_listing_sends_incremental_cursor(monkeypatch):
    import local.app.sync.cloud as sync_cloud

    class Response:
        def __init__(self, value): self.value = value
        def raise_for_status(self): pass
        def json(self): return self.value

    class Client:
        def __init__(self): self.calls = []
        def get(self, url, *, params, headers):
            self.calls.append((url, params))
            return Response([{"public_id": "public-event", "updated_at": "2026-11-29T00:00:00"}] if url.endswith("/api/sync/events") else [])

    client = Client()
    monkeypatch.setattr(sync_cloud, "cloud_api_url", lambda: "https://cloud.example")
    monkeypatch.setattr(sync_cloud, "_HTTP_CLIENT", client)
    rows = sync_cloud.list_cloud_events(strict=True, updated_since="2026-11-28T00:00:00")
    assert rows[0]["public_id"] == "public-event"
    assert client.calls[0][1]["updated_since"] == "2026-11-28T00:00:00"


def test_file_stability_and_checksum(tmp_path: Path):
    path = tmp_path / "a.jpg"
    Image.new("RGB", (20, 20), "white").save(path)
    assert wait_until_stable(path, checks=1, interval=0.01)
    assert len(sha256_file(path)) == 64


def test_image_open_and_resize(tmp_path: Path):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (2000, 1000), "white").save(path)
    img = open_source_image(path)
    small = fit_long_edge(img, 400)
    assert max(small.size) == 400


def test_image_pipeline_handles_cmyk_tiff_alpha_and_extreme_aspect(tmp_path: Path):
    cmyk = tmp_path / "print.tiff"
    Image.new("CMYK", (32, 24), (0, 80, 180, 20)).save(cmyk)
    assert open_source_image(cmyk).mode == "RGB"
    sixteen_bit = tmp_path / "sixteen.tiff"
    Image.new("I;16", (8, 8), 30000).save(sixteen_bit)
    assert open_source_image(sixteen_bit).mode == "RGB"
    alpha = tmp_path / "alpha.png"
    Image.new("RGBA", (10, 10), (255, 0, 0, 0)).save(alpha)
    assert open_source_image(alpha).getpixel((0, 0)) == (0, 0, 0)
    extreme = fit_long_edge(Image.new("RGB", (5000, 1), "white"), 1)
    assert extreme.size == (1, 1)


def test_atomic_processing_does_not_modify_original(tmp_path: Path):
    original = tmp_path / "ORIGINAL" / "photo.jpg"
    finished = tmp_path / "FINISHED" / "photo.jpg"
    original.parent.mkdir()
    Image.new("RGB", (80, 80), "white").save(original, "JPEG", quality=95)
    before = sha256_file(original)

    img = Image.new("RGB", (80, 80), "black")
    save_jpeg_atomic(img, finished, 90)

    assert finished.exists()
    assert sha256_file(original) == before


def test_unique_path_prevents_original_overwrite(tmp_path: Path):
    original_dir = tmp_path / "ORIGINAL"
    original_dir.mkdir()
    first = original_dir / "same.jpg"
    second_source = tmp_path / "incoming_same.jpg"
    Image.new("RGB", (20, 20), "white").save(first)
    Image.new("RGB", (20, 20), "black").save(second_source)
    first_checksum = sha256_file(first)

    dest = unique_path(first)
    atomic_copy(second_source, dest)

    assert dest.name == "same_0001.jpg"
    assert sha256_file(first) == first_checksum
    assert sha256_file(dest) != first_checksum


def test_atomic_copy_allocates_unique_names_under_concurrency(tmp_path: Path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"original bytes")
    requested = tmp_path / "ORIGINAL" / "photo.jpg"
    with ThreadPoolExecutor(max_workers=12) as pool:
        copies = list(pool.map(lambda _index: atomic_copy(source, requested), range(24)))
    assert len(set(copies)) == 24
    assert all(path.read_bytes() == b"original bytes" for path in copies)
    assert source.read_bytes() == b"original bytes"


def test_sanitize_filename_keeps_unicode_and_windows_safe_names():
    assert sanitize_filename("งานรูป.jpg") == "งานรูป.jpg"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("bad:name?.jpg") == "bad_name_.jpg"


def test_processing_corrections_keep_color_and_change_tone():
    img = Image.new("RGB", (80, 80), (88, 78, 62))
    corrected = apply_natural_corrections(
        img,
        {
            "auto_exposure": True,
            "auto_white_balance": True,
            "highlight_recovery": True,
            "shadow_recovery": True,
            "sharpening": True,
        },
    )
    assert corrected.mode == "RGB"
    assert corrected.getpixel((20, 20)) != img.getpixel((20, 20))
    assert len(set(corrected.getpixel((20, 20)))) > 1


def test_processing_corrections_do_not_darken_normal_event_photo():
    img = Image.new("RGB", (160, 100), (144, 137, 132))
    corrected = apply_natural_corrections(
        img,
        {
            "auto_exposure": True,
            "auto_white_balance": True,
            "highlight_recovery": True,
            "shadow_recovery": True,
            "face_aware_brightness": False,
            "noise_reduction": False,
            "sharpening": False,
        },
    )
    before = ImageStat.Stat(img.convert("L")).mean[0]
    after = ImageStat.Stat(corrected.convert("L")).mean[0]
    assert after >= before - 3


def test_face_aware_correction_never_darkens_scene():
    img = Image.new("RGB", (160, 100), (155, 148, 140))
    corrected = apply_natural_corrections(
        img,
        {
            "auto_exposure": False,
            "auto_white_balance": False,
            "highlight_recovery": False,
            "shadow_recovery": False,
            "face_aware_brightness": True,
            "noise_reduction": False,
            "sharpening": False,
        },
    )
    before = ImageStat.Stat(img.convert("L")).mean[0]
    after = ImageStat.Stat(corrected.convert("L")).mean[0]
    assert after >= before - 1


def test_admin_pin_session_is_signed(monkeypatch):
    monkeypatch.setenv("ADMIN_PIN", "824026")
    token = make_session()
    assert valid_session(token)
    assert not valid_session(token + "x")


def test_photobooth_uses_orientation_specific_frame(tmp_path: Path):
    cache = tmp_path / "CACHE"
    cache.mkdir()
    landscape = Image.new("RGBA", (600, 300), (255, 0, 0, 255))
    landscape.paste((0, 0, 0, 0), (100, 50, 500, 250))
    portrait = Image.new("RGBA", (300, 600), (0, 0, 255, 255))
    portrait.paste((0, 0, 0, 0), (50, 100, 250, 500))
    landscape.save(cache / "photobooth-frame-landscape.png")
    portrait.save(cache / "photobooth-frame-portrait.png")
    event = Event(root_path=str(tmp_path), gallery_json='{"photobooth_frame_enabled": true}')

    wide = apply_photobooth_frame(Image.new("RGB", (800, 400), "white"), event)
    tall = apply_photobooth_frame(Image.new("RGB", (400, 800), "white"), event)

    assert wide.getpixel((10, 10))[0] > wide.getpixel((10, 10))[2]
    assert tall.getpixel((10, 10))[2] > tall.getpixel((10, 10))[0]
    assert wide.getpixel((400, 200)) == (255, 255, 255)
    assert tall.getpixel((200, 400)) == (255, 255, 255)


def test_photobooth_frame_preserves_artwork_aspect_ratio(tmp_path: Path):
    cache = tmp_path / "CACHE"
    cache.mkdir()
    frame = Image.new("RGBA", (600, 300), (255, 0, 0, 255))
    frame.paste((0, 0, 0, 0), (80, 40, 520, 260))
    frame.save(cache / "photobooth-frame-landscape.png")
    event = Event(root_path=str(tmp_path), gallery_json='{"photobooth_frame_enabled": true}')

    result = apply_photobooth_frame(Image.new("RGB", (600, 400), "white"), event)

    assert result.size == (600, 400)
    assert result.getpixel((10, 10))[0] > result.getpixel((10, 10))[1]
    assert result.getpixel((300, 150)) == (255, 255, 255)


def test_retired_gallery_routes_have_no_unreachable_bodies():
    root = Path(__file__).resolve().parents[2]
    targets = {
        root / "local/app/routers/events.py": {
            "upload_card_template", "get_photo_strip_settings", "preview_photo_strip_layout",
            "update_photo_strip_settings", "delete_photo_strip_theme", "upload_photo_strip_layout",
        },
        root / "local/app/routers/gallery.py": {"card_template", "photo_strip_template"},
        root / "cloud/app/routers/gallery.py": {"card_template", "photo_strip_template"},
    }
    for path, names in targets.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = {node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in names:
            assert len(functions[name].body) == 1
            assert isinstance(functions[name].body[0], ast.Raise)
