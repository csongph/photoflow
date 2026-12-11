from __future__ import annotations
import json
from pathlib import Path

from PIL import Image, ImageOps

# Guard against decompression bombs while retaining headroom for high-resolution event cameras.
Image.MAX_IMAGE_PIXELS = 100_000_000

from ..config import settings
from ..models import Event, Photo
from ..utils.files import IMAGE_EXTENSIONS, is_raw


class UnsupportedRawError(RuntimeError):
    pass


def open_source_image(path: Path) -> Image.Image:
    if is_raw(path):
        try:
            import rawpy  # type: ignore

            with rawpy.imread(str(path)) as raw:
                rgb = raw.postprocess()
            return Image.fromarray(rgb)
        except Exception as exc:
            raise UnsupportedRawError(f"Unsupported RAW file: {exc}") from exc
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise UnsupportedRawError("Unsupported file type")
    try:
        with Image.open(path) as source:
            # Apply camera rotation before converting modes. Converting a JPEG
            # first can discard its EXIF orientation, which makes landscape shots
            # look portrait to the frame auto-selector.
            oriented = ImageOps.exif_transpose(source)
            if "A" in oriented.getbands() or oriented.mode in ("P", "LA"):
                rgba = oriented.convert("RGBA")
            else:
                return oriented.convert("RGB")
    except Image.DecompressionBombError as exc:
        raise UnsupportedRawError("Image exceeds the safe pixel limit (100 megapixels)") from exc
    if rgba.getchannel("A").getextrema()[0] < 255:
        # Flatten transparent cutouts before dropping alpha. PNG editors often
        # keep a checkerboard preview in the hidden RGB pixels; converting
        # straight to RGB would expose that checkerboard in the final photo.
        background = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    return rgba.convert("RGB")


def fit_long_edge(img: Image.Image, long_edge: int) -> Image.Image:
    width, height = img.size
    scale = long_edge / max(width, height)
    if scale >= 1:
        return img.copy()
    return img.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS)


def save_jpeg_atomic(img: Image.Image, path: Path, quality: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".processing.tmp")
    img.save(tmp, "JPEG", quality=quality, optimize=True, icc_profile=img.info.get("icc_profile"))
    tmp.replace(path)


def apply_photobooth_frame(img: Image.Image, event: Event) -> Image.Image:
    try:
        gallery = json.loads(event.gallery_json or "{}")
    except json.JSONDecodeError:
        gallery = {}
    if not gallery.get("photobooth_frame_enabled"):
        return img

    orientation = "landscape" if img.width >= img.height else "portrait"
    cache = Path(event.root_path) / "CACHE"
    frame_path = cache / f"photobooth-frame-{orientation}.png"
    if not frame_path.is_file():
        # Frames are event-owned assets. Never fall back to the opposite
        # orientation or a legacy/default file, which could silently apply a
        # different theme than the administrator uploaded for this event.
        raise RuntimeError(
            f"Photobooth {orientation} frame is missing for event {event.id}; "
            "upload the matching frame in this event's admin setup"
        )
    with Image.open(frame_path) as source:
        frame = source.convert("RGBA")
    try:
        configured_scale = float(gallery.get("photobooth_frame_scale", 1))
        scale = min(1.35, max(0.7, configured_scale)) if 0.7 <= configured_scale <= 1.35 else 1.0
        offset_x = min(0.15, max(-0.15, float(gallery.get("photobooth_frame_x", 0))))
        offset_y = min(0.15, max(-0.15, float(gallery.get("photobooth_frame_y", 0))))
    except (TypeError, ValueError):
        scale, offset_x, offset_y = 1, 0, 0
    # Fit the overlay to the original photo canvas. The photo remains full-size;
    # only excess frame pixels are cropped when aspect ratios differ.
    cover = max(img.width / frame.width, img.height / frame.height)
    frame = frame.resize((max(1, round(frame.width * cover)), max(1, round(frame.height * cover))), Image.Resampling.LANCZOS)
    crop_x = max(0, (frame.width - img.width) // 2)
    crop_y = max(0, (frame.height - img.height) // 2)
    frame = frame.crop((crop_x, crop_y, crop_x + img.width, crop_y + img.height))
    frame = frame.resize((max(1, round(frame.width * scale)), max(1, round(frame.height * scale))), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", img.size, (0, 0, 0, 0))
    x = (img.width - frame.width) // 2 + round(img.width * offset_x)
    y = (img.height - frame.height) // 2 + round(img.height * offset_y)
    left, top = max(0, x), max(0, y)
    right, bottom = min(img.width, x + frame.width), min(img.height, y + frame.height)
    if right > left and bottom > top:
        visible = frame.crop((left - x, top - y, right - x, bottom - y))
        canvas.alpha_composite(visible, (left, top))
    return Image.alpha_composite(img.convert("RGBA"), canvas).convert("RGB")


def process_photo(db, event: Event, photo: Photo) -> None:
    source = Path(photo.original_path)
    img = open_source_image(source)
    img = ImageOps.exif_transpose(img)
    img = apply_photobooth_frame(img, event)

    event_root = Path(event.root_path)
    base = f"{Path(photo.filename).stem[:160]}_{photo.id[:8]}"
    finished = event_root / "FINISHED" / f"{base}.jpg"
    preview = event_root / "PREVIEWS" / f"{base}.jpg"
    thumb = event_root / "THUMBNAILS" / f"{base}.jpg"

    save_jpeg_atomic(img, finished, settings.jpeg_quality)
    save_jpeg_atomic(fit_long_edge(img, 1600), preview, 86)
    save_jpeg_atomic(fit_long_edge(img, 400), thumb, 82)

    photo.finished_path = str(finished)
    photo.preview_path = str(preview)
    photo.thumbnail_path = str(thumb)
    photo.status = "PROCESSED"
    photo.error = ""
    db.commit()
