from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
RAW_EXTENSIONS = {".cr2", ".cr3", ".nef", ".arw"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | RAW_EXTENSIONS


def safe_slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._ -]+", "", value).strip()
    value = re.sub(r"\s+", "_", value)
    return value[:120] or "event"


def sanitize_filename(value: str) -> str:
    name = str(value or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.rstrip(" .")[:180].rstrip(" .")
    stem = name.split(".", 1)[0].upper()
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", stem):
        name = f"_{name}"
    return name or "photo"


def unique_path(path: Path) -> Path:
    """Return a non-existing sibling path without deleting or overwriting files."""
    if not path.exists():
        return path
    stem = path.stem[:150]
    suffix = path.suffix
    for idx in range(1, 10_000):
        candidate = path.with_name(f"{stem}_{idx:04d}{suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not allocate a unique filename for {path.name}")


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_EXTENSIONS


def is_raw(path: Path) -> bool:
    return path.suffix.lower() in RAW_EXTENSIONS


def guess_mime(path: Path) -> str:
    image_mime_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }
    image_mime = image_mime_types.get(path.suffix.lower())
    if image_mime:
        return image_mime
    try:
        guessed = mimetypes.guess_type(path.name)[0]
    except PermissionError:
        # Windows may deny registry access in locked-down or service accounts.
        guessed = None
    if guessed:
        return guessed
    return "application/octet-stream"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wait_until_stable(path: Path, checks: int = 3, interval: float = 0.6, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    stable = 0
    last: tuple[int, int] | None = None
    while time.time() < deadline:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return False
        current = (stat.st_size, stat.st_mtime_ns)
        if current == last and stat.st_size > 0:
            stable += 1
            if stable >= checks:
                return True
        else:
            stable = 0
            last = current
        time.sleep(interval)
    return False


def atomic_copy(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(src, tmp)
        stem = dest.stem[:150]
        for index in range(10_000):
            candidate = dest if index == 0 else dest.with_name(f"{stem}_{index:04d}{dest.suffix}")
            try:
                os.link(tmp, candidate)
                return candidate
            except FileExistsError:
                continue
            except PermissionError:
                # Windows hosts may deny hard-link creation even for files on
                # the same volume. A same-directory rename is still atomic and
                # fails when the destination already exists, so it preserves
                # the no-overwrite guarantee under concurrent imports.
                if os.name != "nt":
                    raise
                try:
                    os.rename(tmp, candidate)
                    return candidate
                except FileExistsError:
                    continue
        raise RuntimeError(f"Could not allocate a unique filename for {dest.name}")
    finally:
        tmp.unlink(missing_ok=True)


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
