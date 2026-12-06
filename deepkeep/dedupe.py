"""Byte-level deduplication shared by backup and Takeout preparation."""

from collections.abc import Callable
import hashlib
from pathlib import Path

CHUNK_SIZE = 1024 * 1024


def sha256_file(path: Path, advance: Callable[[int], None] | None = None) -> str:
    with path.open("rb") as source:
        if advance is None:
            return hashlib.file_digest(source, "sha256").hexdigest()
        digest = hashlib.sha256()
        while chunk := source.read(CHUNK_SIZE):
            digest.update(chunk)
            advance(len(chunk))
        return digest.hexdigest()


def matches_tail(
    video: Path, jpeg: Path, *, video_size: int | None = None,
    jpeg_size: int | None = None, expected_sha256: str | None = None,
) -> bool:
    size = video.stat().st_size if video_size is None else video_size
    offset = (jpeg.stat().st_size if jpeg_size is None else jpeg_size) - size
    if size <= 0 or offset <= 0:
        return False
    digest = hashlib.sha256() if expected_sha256 is not None else None
    with video.open("rb") as clip, jpeg.open("rb") as image:
        image.seek(offset)
        remaining = size
        while remaining:
            chunk = clip.read(min(remaining, CHUNK_SIZE))
            if not chunk or chunk != image.read(len(chunk)):
                return False
            if digest is not None:
                digest.update(chunk)
            remaining -= len(chunk)
        return not clip.read(1) and not image.read(1) and (
            digest is None or digest.hexdigest() == expected_sha256
        )
