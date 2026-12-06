"""Catalog operations."""

from __future__ import annotations

import gzip
import json
import shutil
import socket
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from .common import DeepKeepError, utc_now
from .config import configured_backend_label
from .models import Entry, StagedPack

GZIP_MAGIC = b"\x1f\x8b"


@dataclass
class CatalogDbState:
    catalog_path: Path
    persist: bool
    temp_dir: Path | None = None


CATALOG_DB_STATE: dict[int, CatalogDbState] = {}


def is_gzip_file(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 2:
        return False
    with path.open("rb") as fh:
        return fh.read(2) == GZIP_MAGIC


def write_gzip_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    with src.open("rb") as inp, gzip.open(tmp, "wb") as out:
        shutil.copyfileobj(inp, out)
    tmp.replace(dest)


def write_gunzip_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    with gzip.open(src, "rb") as inp, tmp.open("wb") as out:
        shutil.copyfileobj(inp, out)
    tmp.replace(dest)


def gzip_sibling(path: Path) -> Path:
    return Path(str(path) + ".gz")


def resolve_catalog_path(configured_path: Path) -> Path:
    if configured_path.exists():
        return configured_path
    if configured_path.suffix != ".gz":
        sibling = gzip_sibling(configured_path)
        if sibling.exists():
            return sibling
    return configured_path


def gunzip_catalog_in_place(catalog_path: Path) -> None:
    if is_gzip_file(catalog_path):
        write_gunzip_file(catalog_path, catalog_path)


def gzip_catalog_in_place(catalog_path: Path) -> None:
    if catalog_path.exists() and not is_gzip_file(catalog_path):
        write_gzip_file(catalog_path, catalog_path)


def prepare_readonly_catalog_db(catalog_path: Path) -> tuple[Path, Path]:
    temp_dir = Path(tempfile.mkdtemp(prefix="deepkeep-catalog-"))
    temp_path = temp_dir / "catalog.sqlite"
    if catalog_path.exists():
        if is_gzip_file(catalog_path):
            with gzip.open(catalog_path, "rb") as inp, temp_path.open("wb") as out:
                shutil.copyfileobj(inp, out)
        else:
            shutil.copyfile(catalog_path, temp_path)
    return temp_dir, temp_path


def sync_catalog_db(db: sqlite3.Connection) -> None:
    state = CATALOG_DB_STATE.get(id(db))
    if state is None or not state.persist:
        return
    db.commit()


def close_db(db: sqlite3.Connection) -> None:
    state = CATALOG_DB_STATE.get(id(db))
    try:
        if state is not None and state.persist:
            sync_catalog_db(db)
    finally:
        CATALOG_DB_STATE.pop(id(db), None)
        db.close()
        if state is not None and state.persist:
            gzip_catalog_in_place(state.catalog_path)
        if state is not None and state.temp_dir is not None:
            shutil.rmtree(state.temp_dir, ignore_errors=True)


def connect_db(config: dict[str, object], *, persist: bool = True) -> sqlite3.Connection:
    catalog_path = resolve_catalog_path(Path(str(config["catalog_path"])))
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    if persist:
        gunzip_catalog_in_place(catalog_path)
        db_path = catalog_path
        state = CatalogDbState(catalog_path=catalog_path, persist=True)
    else:
        temp_dir, db_path = prepare_readonly_catalog_db(catalog_path)
        state = CatalogDbState(catalog_path=catalog_path, persist=False, temp_dir=temp_dir)
    db = sqlite3.connect(str(db_path))
    CATALOG_DB_STATE[id(db)] = state
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
            sha256 TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            pack_id TEXT NOT NULL,
            tar_path TEXT NOT NULL,
            byte_offset INTEGER
        );
        CREATE TABLE IF NOT EXISTS packs (
            pack_id TEXT PRIMARY KEY,
            object_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            compression TEXT NOT NULL,
            encryption TEXT NOT NULL,
            uploaded INTEGER NOT NULL,
            run_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS file_paths (
            path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            mtime TEXT
        );
        CREATE TABLE IF NOT EXISTS backup_runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            machine TEXT,
            source_path TEXT NOT NULL,
            files_scanned INTEGER NOT NULL DEFAULT 0,
            files_new INTEGER NOT NULL DEFAULT 0,
            files_deduped INTEGER NOT NULL DEFAULT 0,
            bytes_new INTEGER NOT NULL DEFAULT 0,
            bytes_total_scanned INTEGER NOT NULL DEFAULT 0,
            packs_created INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            notes TEXT
        );
        CREATE TABLE IF NOT EXISTS run_files (
            run_id TEXT NOT NULL,
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime TEXT,
            pack_id TEXT,
            PRIMARY KEY (run_id, path)
        );
        CREATE TABLE IF NOT EXISTS path_versions (
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            mtime TEXT,
            run_id TEXT NOT NULL,
            pack_id TEXT,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (run_id, path)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_run_files_run_id ON run_files(run_id);
        CREATE INDEX IF NOT EXISTS idx_run_files_pack_id ON run_files(pack_id);
        CREATE INDEX IF NOT EXISTS idx_path_versions_path_recorded ON path_versions(path, recorded_at);
        """
    )
    if "byte_offset" not in {row["name"] for row in db.execute("PRAGMA table_info(files)")}:
        db.execute("ALTER TABLE files ADD COLUMN byte_offset INTEGER")
    db.commit()
    return db


def sqlite_check_issues(db: sqlite3.Connection, pragma: str) -> list[str]:
    rows = db.execute(f"PRAGMA {pragma}").fetchall()
    issues = [str(row[0]) for row in rows if row and str(row[0]) != "ok"]
    return issues


def quick_validate_catalog(db: sqlite3.Connection) -> None:
    issues = sqlite_check_issues(db, "quick_check")
    if issues:
        raise DeepKeepError(f"catalog quick check failed\n" + "\n".join(issues))


def catalog_reference_issues(db: sqlite3.Connection) -> list[str]:
    queries = [
        (
            "file_paths reference missing files rows",
            "SELECT COUNT(*) FROM file_paths fp LEFT JOIN files f ON f.sha256 = fp.sha256 WHERE f.sha256 IS NULL",
        ),
        (
            "files reference missing packs rows",
            "SELECT COUNT(*) FROM files f LEFT JOIN packs p ON p.pack_id = f.pack_id WHERE p.pack_id IS NULL",
        ),
        (
            "run_files reference missing backup_runs rows",
            "SELECT COUNT(*) FROM run_files rf LEFT JOIN backup_runs br ON br.run_id = rf.run_id WHERE br.run_id IS NULL",
        ),
        (
            "run_files reference missing files rows",
            "SELECT COUNT(*) FROM run_files rf LEFT JOIN files f ON f.sha256 = rf.sha256 WHERE f.sha256 IS NULL",
        ),
        (
            "run_files reference missing packs rows",
            "SELECT COUNT(*) FROM run_files rf LEFT JOIN packs p ON p.pack_id = rf.pack_id WHERE rf.pack_id IS NOT NULL AND p.pack_id IS NULL",
        ),
        (
            "path_versions reference missing backup_runs rows",
            "SELECT COUNT(*) FROM path_versions pv LEFT JOIN backup_runs br ON br.run_id = pv.run_id WHERE br.run_id IS NULL",
        ),
        (
            "path_versions reference missing files rows",
            "SELECT COUNT(*) FROM path_versions pv LEFT JOIN files f ON f.sha256 = pv.sha256 WHERE f.sha256 IS NULL",
        ),
        (
            "path_versions reference missing packs rows",
            "SELECT COUNT(*) FROM path_versions pv LEFT JOIN packs p ON p.pack_id = pv.pack_id WHERE pv.pack_id IS NOT NULL AND p.pack_id IS NULL",
        ),
    ]
    issues: list[str] = []
    for label, query in queries:
        count = int(db.execute(query).fetchone()[0])
        if count:
            issues.append(f"{label}: {count}")
    return issues


def verify_catalog(config: dict[str, object]) -> list[str]:
    db = connect_db(config, persist=False)
    try:
        return sqlite_check_issues(db, "integrity_check") + catalog_reference_issues(db)
    finally:
        close_db(db)


def catalog_backend_label(config: dict[str, object]) -> str:
    db = connect_db(config, persist=False)
    try:
        row = db.execute("SELECT value FROM settings WHERE key = ?", ("catalog_backend_label",)).fetchone()
        return configured_backend_label(config) if row is None else str(row["value"])
    finally:
        close_db(db)


def backend_identity(config: dict[str, object]) -> str:
    return json.dumps(config["backend"], sort_keys=True, separators=(",", ":"))


def stored_backend_identity(db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT value FROM settings WHERE key = ?", ("catalog_backend_identity",)).fetchone()
    return None if row is None else str(row["value"])


def bind_or_validate_backend_identity(db: sqlite3.Connection, config: dict[str, object]) -> None:
    current = backend_identity(config)
    stored = stored_backend_identity(db)
    if stored is None:
        db.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
            ("catalog_backend_identity", current),
        )
        db.commit()
        return
    if stored != current:
        row = db.execute("SELECT value FROM settings WHERE key = ?", ("catalog_backend_label",)).fetchone()
        stored_label = row["value"] if row is not None else "configured backend"
        raise DeepKeepError(
            f"catalog is bound to a different backend\n"
            f"catalog backend: {stored_label}\n"
            f"configured backend: {configured_backend_label(config)}"
        )


def store_backend_label(db: sqlite3.Connection, config: dict[str, object]) -> None:
    db.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
        ("catalog_backend_label", configured_backend_label(config)),
    )
    db.commit()


def upsert_file_path(db: sqlite3.Connection, entry: Entry) -> None:
    db.execute(
        "INSERT OR REPLACE INTO file_paths(path, sha256, mtime) VALUES (?, ?, ?)",
        (entry.rel_path, entry.sha256, entry.mtime),
    )


def current_path_row(db: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    return db.execute("SELECT sha256, mtime FROM file_paths WHERE path = ?", (path,)).fetchone()


def has_hash(db: sqlite3.Connection, sha256: str) -> bool:
    return db.execute("SELECT 1 FROM files WHERE sha256 = ?", (sha256,)).fetchone() is not None


def lookup_file_blob(db: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    return db.execute("SELECT pack_id, size FROM files WHERE sha256 = ?", (sha256,)).fetchone()


def should_record_path_version(previous: sqlite3.Row | None, entry: Entry) -> bool:
    return previous is None or previous["sha256"] != entry.sha256


def record_path_version(
    db: sqlite3.Connection,
    *,
    path: str,
    sha256: str,
    mtime: str | None,
    run_id: str,
    recorded_at: str,
    pack_id: str | None,
) -> None:
    db.execute(
        "INSERT OR REPLACE INTO path_versions(path, sha256, mtime, run_id, pack_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
        (path, sha256, mtime, run_id, pack_id, recorded_at),
    )


def update_backup_run(
    db: sqlite3.Connection,
    run_id: str,
    stats: dict[str, int],
    *,
    status: str,
    notes: str | None = None,
) -> None:
    db.execute(
        """
        UPDATE backup_runs
        SET completed_at = ?, files_scanned = ?, files_new = ?, files_deduped = ?, bytes_new = ?,
            bytes_total_scanned = ?, packs_created = ?, status = ?, notes = ?
        WHERE run_id = ?
        """,
        (
            utc_now(),
            stats["files_scanned"],
            stats["files_new"],
            stats["files_deduped"],
            stats["bytes_new"],
            stats["bytes_total_scanned"],
            stats["packs_created"],
            status,
            notes,
            run_id,
        ),
    )
    db.commit()


def run_has_committed_packs(db: sqlite3.Connection, run_id: str) -> bool:
    row = db.execute("SELECT 1 FROM packs WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
    return row is not None


def fail_stale_runs(db: sqlite3.Connection) -> None:
    for row in db.execute("SELECT run_id FROM backup_runs WHERE status = ?", ("RUNNING",)).fetchall():
        status = "PARTIAL" if run_has_committed_packs(db, row["run_id"]) else "FAILED"
        db.execute(
            """
            UPDATE backup_runs
            SET completed_at = COALESCE(completed_at, ?), status = ?, notes = COALESCE(notes, ?)
            WHERE run_id = ?
            """,
            (utc_now(), status, "marked incomplete after a later backup detected an unfinished run", row["run_id"]),
        )
    db.commit()


def commit_pack(db: sqlite3.Connection, stage: StagedPack) -> None:
    db.execute(
        "INSERT OR REPLACE INTO packs(pack_id, object_key, created_at, compression, encryption, uploaded, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            stage.pack_id,
            stage.object_key,
            stage.created_at,
            "off",
            "age",
            1,
            stage.run_id,
        ),
    )
    for item in stage.entries:
        member_pack_id = store_pack_member(db, stage.pack_id, item)
        db.execute(
            "INSERT OR REPLACE INTO file_paths(path, sha256, mtime) VALUES (?, ?, ?)",
            (item["original_path"], item["sha256"], item.get("mtime")),
        )
        db.execute(
            "INSERT OR REPLACE INTO run_files(run_id, path, sha256, size, mtime, pack_id) VALUES (?, ?, ?, ?, ?, ?)",
            (stage.run_id, item["original_path"], item["sha256"], item["size"], item.get("mtime"), member_pack_id),
        )
        record_path_version(
            db,
            path=item["original_path"],
            sha256=item["sha256"],
            mtime=item.get("mtime"),
            run_id=stage.run_id,
            recorded_at=stage.created_at,
            pack_id=member_pack_id,
        )
    db.commit()


def store_pack_member(db: sqlite3.Connection, pack_id: str, item: dict[str, object]) -> str:
    member_pack_id = item.get("member_pack_id") or pack_id
    db.execute(
        "INSERT OR IGNORE INTO files(sha256, size, pack_id, tar_path, byte_offset) VALUES (?, ?, ?, ?, ?)",
        (item["sha256"], item["size"], member_pack_id, item["member_path"], item.get("byte_offset")),
    )
    return member_pack_id


def start_backup_run(db: sqlite3.Connection, source: Path) -> tuple[str, str]:
    run_id = uuid.uuid4().hex[:12]
    started = utc_now()
    db.execute(
        "INSERT INTO backup_runs(run_id, started_at, machine, source_path, status) VALUES (?, ?, ?, ?, ?)",
        (run_id, started, socket.gethostname(), str(source), "RUNNING"),
    )
    db.commit()
    return run_id, started


def select_restore_rows(
    db: sqlite3.Connection,
    prefixes: tuple[str, ...],
    restore_all: bool,
    as_of_run: str | None,
) -> list[sqlite3.Row]:
    if as_of_run is None:
        rows = db.execute(
            """
            SELECT fp.path, fp.mtime, fp.sha256, f.size, f.pack_id, f.tar_path, f.byte_offset, p.object_key
            FROM file_paths fp
            JOIN files f ON f.sha256 = fp.sha256
            JOIN packs p ON p.pack_id = f.pack_id
            ORDER BY fp.path
            """
        ).fetchall()
    else:
        target_run = db.execute("SELECT started_at FROM backup_runs WHERE run_id = ?", (as_of_run,)).fetchone()
        if target_run is None:
            raise DeepKeepError(f"unknown run_id: {as_of_run}")
        rows = db.execute(
            """
            SELECT pv.path, pv.mtime, pv.sha256, f.size, f.pack_id, f.tar_path, f.byte_offset, p.object_key
            FROM path_versions pv
            JOIN backup_runs br ON br.run_id = pv.run_id
            JOIN files f ON f.sha256 = pv.sha256
            JOIN packs p ON p.pack_id = f.pack_id
            WHERE br.started_at = (
                SELECT MAX(br2.started_at)
                FROM path_versions pv2
                JOIN backup_runs br2 ON br2.run_id = pv2.run_id
                WHERE pv2.path = pv.path AND br2.started_at <= ?
            )
            ORDER BY pv.path
            """,
            (target_run["started_at"],),
        ).fetchall()
    if restore_all:
        return rows
    return [row for row in rows if any(row["path"].startswith(prefix) for prefix in prefixes)]


def catalog_summary(config: dict[str, object]) -> sqlite3.Row:
    db = connect_db(config, persist=False)
    row = db.execute(
        """
        SELECT
            ? AS backend,
            (SELECT COUNT(*) FROM backup_runs) AS run_count,
            (SELECT COUNT(*) FROM file_paths) AS path_count,
            (SELECT COUNT(*) FROM files) AS unique_file_count,
            (SELECT COUNT(*) FROM packs) AS pack_count,
            COALESCE((SELECT SUM(f.size) FROM file_paths fp JOIN files f ON f.sha256 = fp.sha256), 0) AS logical_bytes,
            COALESCE((SELECT SUM(size) FROM files), 0) AS unique_bytes
        """,
        (catalog_backend_label(config),),
    ).fetchone()
    close_db(db)
    return row


def catalog_runs(config: dict[str, object]) -> list[sqlite3.Row]:
    db = connect_db(config, persist=False)
    rows = db.execute(
        """
        SELECT run_id, started_at, completed_at, machine, source_path, files_scanned, files_new, files_deduped,
               bytes_new, bytes_total_scanned, packs_created, status
        FROM backup_runs
        ORDER BY started_at DESC
        """
    ).fetchall()
    close_db(db)
    return rows


def catalog_run_detail(config: dict[str, object], run_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row], list[sqlite3.Row]]:
    db = connect_db(config, persist=False)
    run_row = db.execute(
        """
        SELECT run_id, started_at, completed_at, machine, source_path, files_scanned, files_new, files_deduped,
               bytes_new, bytes_total_scanned, packs_created, status
        FROM backup_runs
        WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    pack_rows = db.execute(
        """
        SELECT p.pack_id, p.created_at, p.object_key, p.run_id, COUNT(f.sha256) AS file_count, COALESCE(SUM(f.size), 0) AS total_bytes
        FROM packs p
        LEFT JOIN files f ON f.pack_id = p.pack_id
        WHERE p.run_id = ?
        GROUP BY p.pack_id, p.created_at, p.object_key, p.run_id
        ORDER BY p.created_at, p.pack_id
        """,
        (run_id,),
    ).fetchall()
    file_rows = db.execute(
        """
        SELECT path, size, mtime, pack_id
        FROM run_files
        WHERE run_id = ?
        ORDER BY path
        """,
        (run_id,),
    ).fetchall()
    close_db(db)
    return run_row, pack_rows, file_rows


def catalog_files(config: dict[str, object], prefix: str | None = None, pack_id: str | None = None, run_id: str | None = None) -> list[sqlite3.Row]:
    db = connect_db(config, persist=False)
    sql = [
        """
        SELECT fp.path, f.size, fp.mtime, f.pack_id, rf.run_id
        FROM file_paths fp
        JOIN files f ON f.sha256 = fp.sha256
        LEFT JOIN run_files rf ON rf.path = fp.path AND rf.sha256 = fp.sha256
        """
    ]
    params: list[object] = []
    conditions: list[str] = []
    if prefix:
        conditions.append("fp.path LIKE ?")
        params.append(f"{prefix}%")
    if pack_id:
        conditions.append("f.pack_id = ?")
        params.append(pack_id)
    if run_id:
        conditions.append("rf.run_id = ?")
        params.append(run_id)
    if conditions:
        sql.append("WHERE " + " AND ".join(conditions))
    sql.append("ORDER BY fp.path")
    rows = db.execute("\n".join(sql), params).fetchall()
    close_db(db)
    return rows


def catalog_packs(config: dict[str, object]) -> list[sqlite3.Row]:
    db = connect_db(config, persist=False)
    rows = db.execute(
        """
        SELECT p.pack_id, p.created_at, p.object_key, p.run_id, COUNT(f.sha256) AS file_count, COALESCE(SUM(f.size), 0) AS total_bytes
        FROM packs p
        LEFT JOIN files f ON f.pack_id = p.pack_id
        GROUP BY p.pack_id, p.created_at, p.object_key, p.run_id
        ORDER BY p.created_at DESC, p.pack_id DESC
        """
    ).fetchall()
    close_db(db)
    return rows


def catalog_file_detail(config: dict[str, object], path: str) -> sqlite3.Row | None:
    db = connect_db(config, persist=False)
    row = db.execute(
        """
        SELECT fp.path, f.size, fp.mtime, fp.sha256, f.pack_id, f.tar_path,
               (SELECT pv.run_id FROM path_versions pv WHERE pv.path = fp.path AND pv.sha256 = fp.sha256 ORDER BY pv.recorded_at DESC LIMIT 1) AS run_id,
               (SELECT COUNT(*) FROM path_versions pv WHERE pv.path = fp.path) AS version_count
        FROM file_paths fp
        JOIN files f ON f.sha256 = fp.sha256
        JOIN packs p ON p.pack_id = f.pack_id
        WHERE fp.path = ?
        """,
        (path,),
    ).fetchone()
    close_db(db)
    return row


def catalog_file_history(config: dict[str, object], path: str) -> list[sqlite3.Row]:
    db = connect_db(config, persist=False)
    rows = db.execute(
        """
        SELECT pv.path, f.size, pv.mtime, pv.sha256, f.pack_id, pv.run_id, pv.recorded_at
        FROM path_versions pv
        JOIN files f ON f.sha256 = pv.sha256
        WHERE pv.path = ?
        ORDER BY pv.recorded_at
        """,
        (path,),
    ).fetchall()
    close_db(db)
    return rows
