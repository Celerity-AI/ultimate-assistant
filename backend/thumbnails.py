"""On-disk thumbnail cache for images and PDFs.

Key: sha256(abs_path + mtime_ns + file_size + target_px). File edits change
mtime_ns, which changes the key, which means stale thumbs are naturally
orphaned rather than needing invalidation.
"""
from __future__ import annotations

import asyncio
import logging
import os
from hashlib import sha256
from pathlib import Path
from typing import Callable

from PIL import Image, UnidentifiedImageError

logger = logging.getLogger("ua.thumbnails")

THUMB_DIR = Path(__file__).parent / "data" / "thumb_cache"
THUMB_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico"}
PDF_EXTS = {".pdf"}
ALLOWED_SIZES = {128, 256, 512, 1024}

# Per-key async locks to prevent duplicate concurrent generation
_locks: dict[str, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()


class UnsupportedSourceError(Exception):
    """Raised when the source file extension is not thumbnailable."""


class ThumbnailGenerationError(Exception):
    """Raised when Pillow/PyMuPDF fails to decode the source."""


def _cache_key(abs_path: Path, target_px: int) -> str:
    st = abs_path.stat()
    raw = f"{abs_path}|{st.st_mtime_ns}|{st.st_size}|{target_px}"
    return sha256(raw.encode()).hexdigest()


def _cache_path(key: str) -> Path:
    return THUMB_DIR / f"{key}.webp"


def _generate_image(src: Path, dst: Path, target_px: int) -> None:
    try:
        with Image.open(src) as im:
            im.thumbnail((target_px, target_px))
            if im.mode in ("P", "RGBA"):
                im = im.convert("RGB")
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            im.save(tmp, format="WEBP", quality=80)
            os.replace(tmp, dst)
    except (UnidentifiedImageError, OSError) as e:
        raise ThumbnailGenerationError(f"Cannot decode image {src.name}: {e}") from e


def _generate_pdf(src: Path, dst: Path, target_px: int) -> None:
    import fitz  # PyMuPDF
    try:
        doc = fitz.open(src)
        try:
            if doc.page_count == 0:
                raise ThumbnailGenerationError(f"PDF has no pages: {src.name}")
            page = doc.load_page(0)
            # Compute zoom so longest edge matches target_px
            rect = page.rect
            longest = max(rect.width, rect.height)
            zoom = target_px / longest if longest else 1.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            pix.pil_save(tmp, format="WEBP", quality=80)
            os.replace(tmp, dst)
        finally:
            doc.close()
    except Exception as e:
        if isinstance(e, ThumbnailGenerationError):
            raise
        raise ThumbnailGenerationError(f"Cannot render PDF {src.name}: {e}") from e


def _generate(src: Path, dst: Path, target_px: int) -> None:
    ext = src.suffix.lower()
    if ext in IMAGE_EXTS:
        _generate_image(src, dst, target_px)
    elif ext in PDF_EXTS:
        _generate_pdf(src, dst, target_px)
    else:
        raise UnsupportedSourceError(f"Extension {ext} not thumbnailable")


def get_or_make_thumb(abs_path: Path, target_px: int) -> Path:
    """Synchronous cache lookup + generation. Callers should run in a threadpool."""
    if target_px not in ALLOWED_SIZES:
        raise ValueError(f"target_px must be one of {sorted(ALLOWED_SIZES)}")
    ext = abs_path.suffix.lower()
    if ext not in IMAGE_EXTS and ext not in PDF_EXTS:
        raise UnsupportedSourceError(f"Extension {ext} not thumbnailable")

    key = _cache_key(abs_path, target_px)
    cached = _cache_path(key)
    if cached.exists():
        return cached
    _generate(abs_path, cached, target_px)
    return cached


async def aget_or_make_thumb(
    abs_path: Path,
    target_px: int,
    run_sync: Callable = asyncio.to_thread,
) -> Path:
    """Async wrapper with per-key locking. Uses threadpool for generation."""
    if target_px not in ALLOWED_SIZES:
        raise ValueError(f"target_px must be one of {sorted(ALLOWED_SIZES)}")
    key = _cache_key(abs_path, target_px)
    cached = _cache_path(key)
    if cached.exists():
        return cached

    async with _locks_guard:
        lock = _locks.setdefault(key, asyncio.Lock())

    async with lock:
        # Re-check after acquiring — another task may have generated while we waited
        if cached.exists():
            return cached
        await run_sync(_generate, abs_path, cached, target_px)
        return cached
