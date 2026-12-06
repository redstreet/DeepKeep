"""Restore operations."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path

from .catalog import close_db, connect_db, select_restore_rows, store_pack_member
from .common import DeepKeepError, parse_utc, utc_now
from . import crypto
from .packs import open_pack_member, pack_member_digest, read_manifest_from_tar
from .progress import PackProgress
from .storage import StorageBackend, get_backend


def is_linux_platform() -> bool:
    return sys.platform.startswith("linux")


def is_windows_platform() -> bool:
    return os.name == "nt"


def apply_mtime(path: Path, mtime: str | None) -> None:
    if not mtime:
        return
    ts = parse_utc(str(mtime)).timestamp()
    os.utime(path, (ts, ts))


def remove_existing_target(path: Path) -> None:
    if path.exists() or path.is_symlink():
        path.unlink()


def write_pointer_file(target: Path, canonical_rel: str, canonical_target: Path, sha256: str, mtime: str | None) -> None:
    target.write_text(
        "\n".join(
            [
                "deepkeep duplicate placeholder",
                f"original: {canonical_rel}",
                f"resolved_to: {canonical_target}",
                f"sha256: {sha256}",
            ]
        )
        + "\n"
    )
    apply_mtime(target, mtime)


def write_full_copy(target: Path, canonical_target: Path, mtime: str | None) -> None:
    shutil.copyfile(canonical_target, target)
    apply_mtime(target, mtime)


def fetch_pack(config: dict[str, object], backend: StorageBackend, object_key: str, workdir: Path, progress: PackProgress | None = None) -> Path:
    enc_path = workdir / Path(object_key).name
    tar_path = workdir / enc_path.name.removesuffix(".age")
    if progress is None:
        backend.get_object(object_key, str(enc_path))
        crypto.decrypt_file(enc_path, tar_path, config)
        return tar_path
    with progress.stage("download"):
        backend.get_object(object_key, str(enc_path))
    with progress.stage("decrypt"):
        crypto.decrypt_file(enc_path, tar_path, config)
    return tar_path


def group_restore_rows(rows: list[sqlite3.Row]) -> dict[str, list[sqlite3.Row]]:
    by_pack: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_pack[row["pack_id"]].append(row)
    return by_pack


def restore_pack_ready(backend: StorageBackend, object_key: str, progress: PackProgress) -> str:
    with progress.stage("check"):
        status = backend.restore_status(object_key)
    if status == "cold":
        with progress.stage("requesting restore"):
            return backend.request_restore(object_key)
    if status == "pending":
        with progress.stage("restore already pending"):
            return status
    return status


def restore_one_target(
    tf: tarfile.TarFile,
    row: sqlite3.Row,
    target: Path,
    *,
    force: bool,
    no_hardlinks: bool,
    canonical_by_hash: dict[str, tuple[Path, str]],
) -> int:
    if target.exists() and not force:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    if force:
        remove_existing_target(target)
    canonical = canonical_by_hash.get(row["sha256"])
    if canonical is None:
        with open_pack_member(tf, row["tar_path"], row["byte_offset"], row["size"]) as member:
            data = member.read(row["size"])
        digest = hashlib.sha256(data).hexdigest()
        if digest != row["sha256"]:
            raise DeepKeepError(f"hash mismatch while restoring {row['path']}")
        target.write_bytes(data)
        apply_mtime(target, row["mtime"])
        canonical_by_hash[row["sha256"]] = (target, row["path"])
        return len(data)
    canonical_target, canonical_rel = canonical
    logical_size = int(row["size"])
    if is_windows_platform():
        write_pointer_file(target, canonical_rel, canonical_target, row["sha256"], row["mtime"])
    elif is_linux_platform() and not no_hardlinks:
        try:
            os.link(canonical_target, target)
        except OSError:
            write_full_copy(target, canonical_target, row["mtime"])
    else:
        write_full_copy(target, canonical_target, row["mtime"])
    return logical_size


def restore_rows_from_pack(
    tf: tarfile.TarFile,
    rows_in_pack: list[sqlite3.Row],
    dest: Path,
    *,
    force: bool,
    no_hardlinks: bool,
    pack_progress: PackProgress,
    canonical_by_hash: dict[str, tuple[Path, str]],
) -> int:
    restored = 0
    with pack_progress.restore(sum(int(row["size"]) for row in rows_in_pack)) as restore_progress:
        for row in rows_in_pack:
            restored_bytes = restore_one_target(
                tf,
                row,
                dest / row["path"],
                force=force,
                no_hardlinks=no_hardlinks,
                canonical_by_hash=canonical_by_hash,
            )
            if restored_bytes == 0:
                continue
            restore_progress.advance(restored_bytes)
            restored += 1
    return restored


def restore_prefixes(
    config: dict[str, object],
    prefixes: tuple[str, ...],
    dest: Path,
    force: bool = False,
    restore_all: bool = False,
    no_hardlinks: bool = False,
    as_of_run: str | None = None,
) -> tuple[int, int]:
    db = connect_db(config, persist=False)
    try:
        matches = select_restore_rows(db, prefixes, restore_all, as_of_run)
        if not matches:
            return 0, 0
        by_pack = group_restore_rows(matches)
        restored = 0
        pending = 0
        canonical_by_hash: dict[str, tuple[Path, str]] = {}
        backend = get_backend(config)
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            for rows_in_pack in by_pack.values():
                object_key = rows_in_pack[0]["object_key"]
                pack_progress = PackProgress(rows_in_pack[0]["pack_id"])
                status = restore_pack_ready(backend, object_key, pack_progress)
                if status != "ready":
                    pending += 1
                    continue
                tar_path = fetch_pack(config, backend, object_key, tmpdir, progress=pack_progress)
                with tarfile.open(tar_path) as tf:
                    restored += restore_rows_from_pack(
                        tf,
                        rows_in_pack,
                        dest,
                        force=force,
                        no_hardlinks=no_hardlinks,
                        pack_progress=pack_progress,
                        canonical_by_hash=canonical_by_hash,
                    )
        return restored, pending
    finally:
        close_db(db)


def verify_pack(config: dict[str, object], pack_id: str) -> list[str]:
    db = connect_db(config, persist=False)
    try:
        row = db.execute("SELECT object_key FROM packs WHERE pack_id = ?", (pack_id,)).fetchone()
        if row is None:
            raise DeepKeepError(f"unknown pack_id: {pack_id}")
        backend = get_backend(config)
        issues: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = fetch_pack(config, backend, row["object_key"], Path(tmp))
            manifest = read_manifest_from_tar(tar_path)
            with tarfile.open(tar_path) as tf:
                for item in manifest["files"]:
                    try:
                        external = item.get("member_pack_id")
                        if external is None:
                            digest = pack_member_digest(tf, item)
                        else:
                            parent = db.execute("SELECT object_key FROM packs WHERE pack_id = ?", (external,)).fetchone()
                            if parent is None:
                                raise DeepKeepError(f"missing referenced pack: {external}")
                            parent_tar = Path(tmp) / Path(parent["object_key"]).name.removesuffix(".age")
                            if not parent_tar.exists():
                                parent_tar = fetch_pack(config, backend, parent["object_key"], Path(tmp))
                            with tarfile.open(parent_tar) as parent_tf:
                                digest = pack_member_digest(parent_tf, item)
                    except DeepKeepError as exc:
                        issues.append(f"{item['original_path']}: {exc}")
                        continue
                    if digest != item["sha256"]:
                        issues.append(f"hash mismatch for {item['original_path']}")
        return issues
    finally:
        close_db(db)


def rebuild_catalog(config: dict[str, object]) -> int:
    db = connect_db(config)
    backend = get_backend(config)
    try:
        db.execute("DELETE FROM file_paths")
        db.execute("DELETE FROM files")
        db.execute("DELETE FROM packs")
        db.execute("DELETE FROM path_versions")
        count = 0
        ranges = []
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            for key in backend.list_objects("packs"):
                tar_path = fetch_pack(config, backend, key, tmpdir)
                manifest = read_manifest_from_tar(tar_path)
                name = Path(key).name
                pack_id = name.split("pack-")[-1].split(".tar.age")[0]
                created_at = str(manifest.get("created_at", utc_now()))
                db.execute(
                    "INSERT OR REPLACE INTO packs(pack_id, object_key, created_at, compression, encryption, uploaded, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (pack_id, key, created_at, "off", "age", 1, "rebuild"),
                )
                for item in manifest["files"]:
                    if item.get("byte_offset") is None:
                        store_pack_member(db, pack_id, item)
                    else:
                        ranges.append((pack_id, item))
                    db.execute(
                        "INSERT OR REPLACE INTO file_paths(path, sha256, mtime) VALUES (?, ?, ?)",
                        (item["original_path"], item["sha256"], item.get("mtime")),
                    )
                count += 1
            for pack_id, item in ranges:
                member_pack_id = item.get("member_pack_id") or pack_id
                if db.execute("SELECT 1 FROM packs WHERE pack_id = ?", (member_pack_id,)).fetchone() is None:
                    raise DeepKeepError(f"missing referenced pack: {member_pack_id}")
                store_pack_member(db, pack_id, item)
            db.execute("DELETE FROM run_files")
            db.execute("DELETE FROM path_versions")
            db.commit()
        return count
    except BaseException:
        db.rollback()
        raise
    finally:
        close_db(db)
