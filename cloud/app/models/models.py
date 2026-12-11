from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base


def new_id() -> str:
    return uuid.uuid4().hex


class Event(Base):
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    public_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(180))
    event_date: Mapped[str] = mapped_column(String(20), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    pin_hash: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    photos: Mapped[list["Photo"]] = relationship(back_populates="event", cascade="all, delete-orphan")
    card_template: Mapped["CardTemplate | None"] = relationship(back_populates="event", cascade="all, delete-orphan", uselist=False)
    photo_strip_assets: Mapped[list["PhotoStripAsset"]] = relationship(back_populates="event", cascade="all, delete-orphan")


class Photo(Base):
    __tablename__ = "photos"
    __table_args__ = (UniqueConstraint("event_id", "local_photo_id", name="uq_photo_event_local"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), index=True)
    local_photo_id: Mapped[str] = mapped_column(String(64), index=True)
    filename: Mapped[str] = mapped_column(String(260))
    capture_id: Mapped[str] = mapped_column(String(220), index=True)
    storage_provider: Mapped[str] = mapped_column(String(60))
    storage_object_id: Mapped[str] = mapped_column(String(300), default="")
    published: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    event: Mapped[Event] = relationship(back_populates="photos")
    variants: Mapped[list["PhotoVariant"]] = relationship(cascade="all, delete-orphan")


class PhotoVariant(Base):
    __tablename__ = "photo_variants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    photo_id: Mapped[str] = mapped_column(ForeignKey("photos.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)
    storage_provider: Mapped[str] = mapped_column(String(60))
    storage_object_id: Mapped[str] = mapped_column(String(300))
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)


class GallerySettings(Base):
    __tablename__ = "gallery_settings"
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_download: Mapped[bool] = mapped_column(Boolean, default=True)
    find_my_photos: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_refresh: Mapped[bool] = mapped_column(Boolean, default=True)
    credit_text: Mapped[str] = mapped_column(String(220), default="")
    report_contact: Mapped[str] = mapped_column(String(220), default="")
    instagram_handle: Mapped[str] = mapped_column(String(30), default="cs.bxxm")
    card_maker_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    card_template_name: Mapped[str] = mapped_column(String(160), default="")
    photo_strip_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    photo_strip_config_json: Mapped[str] = mapped_column(Text, default="{}")


class CardTemplate(Base):
    __tablename__ = "card_templates"
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), primary_key=True)
    image_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    event: Mapped[Event] = relationship(back_populates="card_template")


class PhotoStripAsset(Base):
    __tablename__ = "photo_strip_assets"
    __table_args__ = (UniqueConstraint("event_id", "theme_id", "photo_count", name="uq_photo_strip_event_theme_count"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    theme_id: Mapped[str] = mapped_column(String(64), index=True)
    photo_count: Mapped[int] = mapped_column(Integer)
    image_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    event: Mapped[Event] = relationship(back_populates="photo_strip_assets")


class SyncJob(Base):
    __tablename__ = "sync_jobs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), index=True)
    state: Mapped[str] = mapped_column(String(40), index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PhotoFace(Base):
    __tablename__ = "photo_faces"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), index=True)
    photo_id: Mapped[str] = mapped_column(ForeignKey("photos.id"), index=True)
    embedding: Mapped[bytes] = mapped_column(LargeBinary)
    confidence: Mapped[float] = mapped_column(Float, default=0)
    bounding_box: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class FaceSearchSession(Base):
    __tablename__ = "face_search_sessions"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), index=True)
    status: Mapped[str] = mapped_column(String(40), default="CREATED")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

Index("ix_photo_faces_event_photo", PhotoFace.event_id, PhotoFace.photo_id)
