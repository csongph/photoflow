from __future__ import annotations

import json

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import ensure_directories, settings


class Base(DeclarativeBase):
    pass


ensure_directories()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
if settings.database_url.startswith("sqlite"):
    connect_args["timeout"] = 30
engine = create_engine(settings.database_url, connect_args=connect_args, future=True)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def migrate_sqlite_schema(target_engine=engine) -> None:
    if target_engine.dialect.name != "sqlite":
        return
    inspector = inspect(target_engine)
    additions = {
        "events": {"publishing_paused": "BOOLEAN NOT NULL DEFAULT 0"},
        "photos": {
            "working_path": "TEXT NOT NULL DEFAULT ''", "raw_path": "TEXT NOT NULL DEFAULT ''",
            "storage_provider": "VARCHAR(60) NOT NULL DEFAULT ''", "storage_object_id": "VARCHAR(300) NOT NULL DEFAULT ''",
            "thumbnail_object_id": "VARCHAR(300) NOT NULL DEFAULT ''", "preview_object_id": "VARCHAR(300) NOT NULL DEFAULT ''",
            "published": "BOOLEAN NOT NULL DEFAULT 0", "hidden": "BOOLEAN NOT NULL DEFAULT 0",
        },
        "jobs": {
            "priority": "INTEGER NOT NULL DEFAULT 50", "attempts": "INTEGER NOT NULL DEFAULT 0",
            "max_attempts": "INTEGER NOT NULL DEFAULT 5", "payload_json": "TEXT NOT NULL DEFAULT '{}'",
            "error": "TEXT NOT NULL DEFAULT ''", "available_at": "DATETIME",
        },
        "uploads": {
            "provider": "VARCHAR(60) NOT NULL DEFAULT 'google_drive'", "object_id": "VARCHAR(300) NOT NULL DEFAULT ''",
            "state": "VARCHAR(40) NOT NULL DEFAULT 'QUEUED'", "attempts": "INTEGER NOT NULL DEFAULT 0",
            "error": "TEXT NOT NULL DEFAULT ''",
        },
    }
    with target_engine.begin() as connection:
        table_names = set(inspector.get_table_names())
        for table, columns in additions.items():
            if table not in table_names:
                continue
            present = {column["name"] for column in inspector.get_columns(table)}
            for name, declaration in columns.items():
                if name not in present:
                    connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {declaration}'))
        if "jobs" in table_names:
            connection.execute(text("UPDATE jobs SET available_at = CURRENT_TIMESTAMP WHERE available_at IS NULL"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from .models import local_models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    migrate_sqlite_schema(engine)
    from .models import Event, Setting
    from .security import hash_gallery_pin

    with SessionLocal() as db:
        version = db.get(Setting, "schema_version")
        if version is None:
            db.add(Setting(key="schema_version", value="3"))
        else:
            version.value = "3"
        changed = False
        for event in db.query(Event).all():
            try:
                gallery = json.loads(event.gallery_json or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            pin = str(gallery.get("optional_pin") or "").strip()
            if pin and not pin.startswith(("hmac256$", "sha256$")):
                gallery["optional_pin"] = hash_gallery_pin(pin)
                event.gallery_json = json.dumps(gallery, ensure_ascii=False)
                changed = True
        db.commit()

