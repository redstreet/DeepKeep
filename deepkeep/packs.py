"""Pack serialization and member verification."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .common import DeepKeepError, ISO
from .models import Entry


class ProgressReader:
    def __init__(self, fh, callback):
        self.fh = fh
        self.callback = callback

    def read(self, size=-1):
        chunk = self.fh.read(size)
        if chunk:
            self.callback(len(chunk))
        return chunk

    def close(self):
        return self.fh.close()


def make_manifest(entries: list[Entry], created_at: str) -> dict[str, object]:
    return {
        "format_version": 2 if any(entry.byte_offset is not None for entry in entries) else 1,
        "created_at": created_at,
        "files": [entry.manifest() for entry in entries],
    }


def write_tar(tar_path: Path, manifest: dict[str, object], entries: list[Entry], on_progress=None) -> None:
    with tarfile.open(tar_path, "w") as tf:
        data = json.dumps(manifest, indent=2, sort_keys=True).encode()
        info = tarfile.TarInfo("MANIFEST.json")
        info.size = len(data)
        info.mtime = int(datetime.now(UTC).timestamp())
        tf.addfile(info, io.BytesIO(data))
        for entry in entries:
            if entry.byte_offset is not None:
                continue
            with entry.source.open("rb") as fh:
                tarinfo = tf.gettarinfo(str(entry.source), arcname=entry.member_path)
                tf.addfile(tarinfo, fileobj=ProgressReader(fh, on_progress or (lambda _: None)))
    local_ranges = [entry for entry in entries if entry.byte_offset is not None and entry.member_pack_id is None]
    verified = [entry for entry in entries if entry.verify_on_pack]
    if local_ranges or verified:
        members = {entry.member_path: entry for entry in entries if entry.byte_offset is None}
        with tarfile.open(tar_path) as tf:
            for entry in verified:
                if pack_member_digest(tf, entry.manifest()) != entry.sha256:
                    raise DeepKeepError(f"motion photo changed while packing: {entry.rel_path}")
            for member_path in {entry.member_path for entry in local_ranges}:
                jpeg = members[member_path]
                if pack_member_digest(tf, jpeg.manifest()) != jpeg.sha256:
                    raise DeepKeepError(f"motion photo changed while packing: {jpeg.rel_path}")
            for entry in local_ranges:
                if pack_member_digest(tf, entry.manifest()) != entry.sha256:
                    raise DeepKeepError(f"motion photo changed while packing: {entry.rel_path}")


def pack_object_key(pack_id: str, created_at: str) -> str:
    dt = datetime.strptime(created_at, ISO)
    return f"packs/{dt:%Y/%m}/pack-{pack_id}.tar.age"


def read_manifest_from_tar(tar_path: Path) -> dict[str, object]:
    with tarfile.open(tar_path) as tf:
        with tf.extractfile("MANIFEST.json") as fh:
            if fh is None:
                raise DeepKeepError("MANIFEST.json missing from pack")
            return json.load(fh)


@contextmanager
def open_pack_member(tf: tarfile.TarFile, name: str, offset: int | None, size: int):
    try:
        info = tf.getmember(name)
    except KeyError as exc:
        raise DeepKeepError(f"missing member in pack: {name}") from exc
    if not info.isfile():
        raise DeepKeepError(f"invalid file member in pack: {name}")
    start = offset if offset is not None else 0
    if start < 0 or size < 0 or start + size > info.size or (offset is None and size != info.size):
        raise DeepKeepError(f"invalid byte range in pack: {name}")
    with tf.extractfile(info) as member:
        member.seek(start)
        yield member


def pack_member_digest(tf: tarfile.TarFile, item: dict[str, object]) -> str:
    remaining = int(item["size"])
    digest = hashlib.sha256()
    with open_pack_member(tf, str(item["member_path"]), item.get("byte_offset"), remaining) as member:
        while remaining:
            chunk = member.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise DeepKeepError(f"truncated member in pack: {item['member_path']}")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()
