"""Backup operations."""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable

from .catalog import (
    bind_or_validate_backend_identity,
    close_db,
    commit_pack,
    connect_db,
    current_path_row,
    fail_stale_runs,
    has_hash,
    lookup_file_blob,
    quick_validate_catalog,
    record_path_version,
    run_has_committed_packs,
    should_record_path_version,
    start_backup_run,
    store_backend_label,
    update_backup_run,
    upsert_file_path,
)
from .common import DeepKeepError, ISO, error_note, utc_now, wrap_error
from . import crypto
from .dedupe import matches_tail, sha256_file
from .models import Entry, StagedPack
from .packs import make_manifest, pack_object_key, write_tar
from .progress import PackProgress, ScanProgress, console, spinner_phase
from .snapshots import snapshot_catalog
from .storage import StorageBackend, get_backend


def iter_files(source: Path) -> Iterable[Path]:
    for path in sorted(source.iterdir(), key=lambda item: item.name):
        if path.is_dir():
            yield from iter_files(path)
        elif path.is_file():
            yield path


def build_entry(source_root: Path, path: Path) -> Entry:
    rel = path.relative_to(source_root).as_posix()
    stat = path.stat()
    return Entry(
        source=path,
        rel_path=rel,
        member_path=f"files/{rel}",
        size=stat.st_size,
        sha256=sha256_file(path),
        mtime=datetime.fromtimestamp(stat.st_mtime, UTC).strftime(ISO),
    )


def motion_photo_pair(video: Entry, jpeg: Entry) -> bool:
    return matches_tail(
        video.source, jpeg.source, video_size=video.size, jpeg_size=jpeg.size,
        expected_sha256=video.sha256,
    )


def backup_entries(source: Path) -> Iterable[tuple[tuple[Entry, Entry | None], ...]]:
    paired_jpegs: set[Path] = set()
    for path in iter_files(source):
        if path in paired_jpegs:
            paired_jpegs.remove(path)
            continue
        entry = build_entry(source, path)
        companion = path.with_name(path.name + ".jpg")
        if path.suffix == ".MP" and entry.size and companion.is_file():
            stat = companion.stat()
            jpeg = build_entry(source, companion)
            if motion_photo_pair(entry, jpeg):
                after = companion.stat()
                if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns
                ):
                    raise DeepKeepError(f"motion photo changed while scanning: {companion}")
                paired_jpegs.add(companion)
                yield ((jpeg, None), (entry, jpeg))
                continue
        yield ((entry, None),)


def scan_backup_entries(source: Path) -> Iterable[tuple[Entry, Entry | None, bool]]:
    for group in backup_entries(source):
        for index, (entry, jpeg) in enumerate(group):
            yield entry, jpeg, index == len(group) - 1


def count_motion_match(stats: dict[str, int], entry: Entry, jpeg: Entry | None) -> None:
    if jpeg is not None:
        stats["motion_files"] += 1
        stats["motion_bytes"] += entry.size


def link_motion_member(db: sqlite3.Connection, stage: StagedPack, video: Entry, jpeg: Entry) -> None:
    video.byte_offset = jpeg.size - video.size
    for item in reversed(stage.entries):
        if item["sha256"] == jpeg.sha256:
            video.member_path = item["member_path"]
            video.member_pack_id = item.get("member_pack_id")
            video.byte_offset += item.get("byte_offset") or 0
            return
    row = db.execute("SELECT pack_id, tar_path, byte_offset FROM files WHERE sha256 = ?", (jpeg.sha256,)).fetchone()
    if row is None:
        raise DeepKeepError(f"missing motion photo companion in catalog: {jpeg.rel_path}")
    video.member_path = row["tar_path"]
    video.member_pack_id = row["pack_id"]
    video.byte_offset += row["byte_offset"] or 0


def read_stage(path: Path) -> StagedPack:
    return StagedPack.from_dict(json.loads(path.read_text()))


def write_stage(path: Path, data: StagedPack) -> None:
    path.write_text(json.dumps(data.as_dict(), indent=2, sort_keys=True))


def stage_root(config: dict[str, object]) -> Path:
    root = Path(str(config["work_root"]))
    root.mkdir(parents=True, exist_ok=True)
    return root


def pending_stages(config: dict[str, object]) -> list[StagedPack]:
    return [read_stage(path) for path in sorted(stage_root(config).glob("packs/*/state.json"))]


def resumable_stage_hashes(config: dict[str, object]) -> set[str]:
    hashes: set[str] = set()
    for stage in pending_stages(config):
        if stage.status not in {"ENCRYPTED", "UPLOADED"}:
            continue
        for item in stage.entries:
            hashes.add(str(item["sha256"]))
    return hashes


def resume_pending(config: dict[str, object], db: sqlite3.Connection, backend: StorageBackend) -> int:
    committed = 0
    for state_path in sorted(stage_root(config).glob("packs/*/state.json")):
        stage = read_stage(state_path)
        enc = stage.enc_file()
        progress = PackProgress(stage.pack_id)
        if stage.status == "ENCRYPTED":
            with progress.stage("upload"):
                backend.put_object(stage.object_key, str(enc))
            stage.status = "UPLOADED"
            write_stage(state_path, stage)
        if stage.status == "UPLOADED":
            with progress.stage("commit"):
                commit_pack(db, stage)
            stage.status = "COMMITTED"
            write_stage(state_path, stage)
            shutil.rmtree(state_path.parent)
            committed += 1
    return committed


def new_pack_state(config: dict[str, object], run_id: str) -> tuple[StagedPack, Path]:
    pack_id = uuid.uuid4().hex[:12]
    created_at = utc_now()
    object_key = pack_object_key(pack_id, created_at)
    pack_dir = stage_root(config) / "packs" / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    state = StagedPack(
        pack_id=pack_id,
        run_id=run_id,
        created_at=created_at,
        object_key=object_key,
        status="BUILDING",
        tar_path=str(pack_dir / "pack.tar"),
        enc_path=str(pack_dir / "pack.tar.age"),
        entries=[],
    )
    return state, pack_dir


def seal_pack(config: dict[str, object], db: sqlite3.Connection, backend: StorageBackend, state: StagedPack, pack_label: str) -> None:
    entries = state.entry_objects()
    manifest = make_manifest(entries, state.created_at)
    tar_path = state.tar_file()
    enc_path = state.enc_file()
    progress = PackProgress(pack_label, compact_backup=True)
    try:
        with progress.build(sum(entry.size for entry in entries if entry.byte_offset is None)) as build_progress:
            write_tar(tar_path, manifest, entries, on_progress=build_progress.advance)
    except Exception as exc:
        raise wrap_error("pack build failed", exc) from exc
    write_stage(state.state_file(), state)
    try:
        with progress.stage("encrypt"):
            crypto.encrypt_file(tar_path, enc_path, config)
    except Exception as exc:
        raise wrap_error("pack encryption failed", exc) from exc
    state.status = "ENCRYPTED"
    write_stage(state.state_file(), state)
    try:
        with progress.stage("upload"):
            backend.put_object(state.object_key, str(enc_path))
    except Exception as exc:
        raise wrap_error("pack upload failed", exc) from exc
    state.status = "UPLOADED"
    write_stage(state.state_file(), state)
    try:
        commit_pack(db, state)
    except Exception as exc:
        raise wrap_error("pack commit failed", exc) from exc
    shutil.rmtree(tar_path.parent)


def backup_source(config: dict[str, object], source: Path, dry_run: bool = False) -> dict[str, int]:
    db = connect_db(config, persist=not dry_run)
    if dry_run:
        try:
            with spinner_phase("Dry run: scanning source size..."):
                prescan = pre_scan_source(config, source)
            console.print("Dry run: hashing files and checking catalog dedupe...")
            return plan_backup(db, config, source, progress_total=prescan["bytes_total_scanned"])
        finally:
            close_db(db)
    prescan = pre_scan_source(config, source)

    backend = get_backend(config)
    bind_or_validate_backend_identity(db, config)
    store_backend_label(db, config)
    unfinished = pending_stages(config)
    pack_total = prescan["packs_estimated"]
    if unfinished:
        console.print("Found unfinished backup state. Running a dedupe scan for an exact remaining pack estimate.")
        planned = plan_backup(
            db,
            config,
            source,
            existing_hashes=resumable_stage_hashes(config),
            progress_total=prescan["bytes_total_scanned"],
        )
        pack_total = planned["packs_created"]
    resume_pending(config, db, backend)
    fail_stale_runs(db)
    run_id, started = start_backup_run(db, source)
    stats = empty_backup_stats()
    target = int(config["pack_size_mb"]) * 1024 * 1024
    state, _ = new_pack_state(config, run_id)
    current_size = 0
    run_hashes: set[str] = set()
    next_pack_number = 1
    try:
        with ScanProgress(prescan["bytes_total_scanned"]) as scan_progress:
            for entry, jpeg, end_of_group in scan_backup_entries(source):
                scan_progress.advance(entry.size)
                previous = current_path_row(db, entry.rel_path)
                stats["files_scanned"] += 1
                stats["bytes_total_scanned"] += entry.size
                count_motion_match(stats, entry, jpeg)
                if entry.sha256 in run_hashes or has_hash(db, entry.sha256):
                    upsert_file_path(db, entry)
                    handle_deduped_entry(db, run_id, started, stats, previous, entry)
                else:
                    if jpeg is not None:
                        link_motion_member(db, state, entry, jpeg)
                    current_size += append_new_entry(state, entry, stats, run_hashes)
                if end_of_group and current_size >= target:
                    state, next_pack_number = finalize_stage_pack(
                        config,
                        db,
                        backend,
                        state,
                        stats,
                        scan_progress,
                        next_pack_number,
                        pack_total,
                    )
                    current_size = 0
            if state.entries:
                scan_progress.suspend()
                try:
                    stats["packs_created"] += 1
                    seal_pack(config, db, backend, state, f"{next_pack_number}/{pack_total}")
                finally:
                    scan_progress.resume()
        update_backup_run(db, run_id, stats, status="COMPLETED")
        quick_validate_catalog(db)
        snapshot_catalog(config, backend, db)
        return stats
    except Exception as exc:
        status = "PARTIAL" if run_has_committed_packs(db, run_id) else "FAILED"
        update_backup_run(db, run_id, stats, status=status, notes=error_note(exc))
        raise
    finally:
        close_db(db)


def plan_backup(
    db: sqlite3.Connection,
    config: dict[str, object],
    source: Path,
    *,
    existing_hashes: set[str] | None = None,
    progress_total: int | None = None,
    progress_phase: str = "dedupe scan",
) -> dict[str, int]:
    stats = empty_backup_stats()
    target = int(config["pack_size_mb"]) * 1024 * 1024
    current_size = 0
    pack_has_entries = False
    run_hashes: set[str] = set(existing_hashes or set())
    with ScanProgress(progress_total, phase=progress_phase) if progress_total is not None else nullcontext() as progress:
        for entry, jpeg, end_of_group in scan_backup_entries(source):
            if progress is not None:
                progress.advance(entry.size)
            stats["files_scanned"] += 1
            stats["bytes_total_scanned"] += entry.size
            count_motion_match(stats, entry, jpeg)
            if entry.sha256 in run_hashes or has_hash(db, entry.sha256):
                stats["files_deduped"] += 1
            else:
                stats["files_new"] += 1
                run_hashes.add(entry.sha256)
                pack_has_entries = True
                if jpeg is None:
                    stats["bytes_new"] += entry.size
                    current_size += entry.size
                else:
                    stats["motion_bytes_saved"] += entry.size
            if end_of_group and current_size >= target:
                stats["packs_created"] += 1
                current_size = 0
                pack_has_entries = False
    if pack_has_entries:
        stats["packs_created"] += 1
    return stats


def pre_scan_source(config: dict[str, object], source: Path) -> dict[str, int]:
    total_files = 0
    total_bytes = 0
    for path in iter_files(source):
        stat = path.stat()
        total_files += 1
        total_bytes += stat.st_size
    target = int(config["pack_size_mb"]) * 1024 * 1024
    packs_estimated = max(1, math.ceil(total_bytes / target)) if total_bytes else 0
    return {"files_scanned": total_files, "bytes_total_scanned": total_bytes, "packs_estimated": packs_estimated}


def empty_backup_stats() -> dict[str, int]:
    return dict.fromkeys(
        ("files_scanned", "files_new", "files_deduped", "bytes_new", "bytes_total_scanned",
         "packs_created", "motion_files", "motion_bytes", "motion_bytes_saved"), 0
    )


def handle_deduped_entry(
    db: sqlite3.Connection,
    run_id: str,
    started: str,
    stats: dict[str, int],
    previous: sqlite3.Row | None,
    entry: Entry,
) -> None:
    stats["files_deduped"] += 1
    if should_record_path_version(previous, entry):
        blob = lookup_file_blob(db, entry.sha256)
        record_path_version(
            db,
            path=entry.rel_path,
            sha256=entry.sha256,
            mtime=entry.mtime,
            run_id=run_id,
            recorded_at=started,
            pack_id=None if blob is None else blob["pack_id"],
        )


def append_new_entry(state: StagedPack, entry: Entry, stats: dict[str, int], run_hashes: set[str]) -> int:
    stats["files_new"] += 1
    payload = entry.size if entry.byte_offset is None else 0
    stats["bytes_new"] += payload
    stats["motion_bytes_saved"] += entry.size - payload
    run_hashes.add(entry.sha256)
    state.append_entry(entry)
    return payload


def finalize_stage_pack(
    config: dict[str, object],
    db: sqlite3.Connection,
    backend: StorageBackend,
    state: StagedPack,
    stats: dict[str, int],
    scan_progress: ScanProgress,
    pack_number: int,
    pack_total: int,
) -> tuple[StagedPack, int]:
    stats["packs_created"] += 1
    scan_progress.suspend()
    try:
        seal_pack(config, db, backend, state, f"{pack_number}/{pack_total}")
    finally:
        scan_progress.resume()
    return new_pack_state(config, state.run_id)[0], pack_number + 1
