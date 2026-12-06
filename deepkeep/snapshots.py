"""Catalog snapshot uploads."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .catalog import is_gzip_file, resolve_catalog_path, sync_catalog_db, write_gzip_file
from .common import parse_utc, utc_now, wrap_error
from . import crypto
from .storage import StorageBackend

SNAPSHOT_NAME = "catalog/snapshots/catalog-"


WEEK_SECONDS = 7 * 24 * 60 * 60


def parse_snapshot_key(key: str) -> datetime | None:
    prefix = SNAPSHOT_NAME
    suffix = ".sqlite.gz.age"
    if not key.startswith(prefix) or not key.endswith(suffix):
        return None
    raw = key[len(prefix) : -len(suffix)]
    if len(raw) != 16 or not raw.endswith("Z"):
        return None
    try:
        return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def should_write_catalog_snapshot(now: str, snapshot_keys: list[str]) -> bool:
    current = parse_utc(now)
    latest = max((parsed for key in snapshot_keys if (parsed := parse_snapshot_key(key)) is not None), default=None)
    if latest is None:
        return True
    return (current - latest).total_seconds() >= WEEK_SECONDS


def catalog_object_keys(ts: str) -> tuple[str, str]:
    return "catalog/latest.sqlite.gz.age", f"catalog/snapshots/catalog-{ts.replace(':', '').replace('-', '')}.sqlite.gz.age"


def snapshot_catalog(config: dict[str, object], backend: StorageBackend, db: sqlite3.Connection | None = None) -> None:
    if db is not None:
        sync_catalog_db(db)
    catalog = resolve_catalog_path(Path(str(config["catalog_path"])))
    if not catalog.exists():
        return
    ts = utc_now()
    with tempfile.TemporaryDirectory() as tmp:
        gz = Path(tmp) / "catalog.sqlite.gz"
        enc = Path(tmp) / "catalog.sqlite.gz.age"
        try:
            if is_gzip_file(catalog):
                shutil.copy2(catalog, gz)
            else:
                write_gzip_file(catalog, gz)
            crypto.encrypt_file(gz, enc, config)
        except Exception as exc:
            raise wrap_error("catalog snapshot failed", exc) from exc
        latest_key, snap_key = catalog_object_keys(ts)
        try:
            backend.put_object(latest_key, str(enc))
            if should_write_catalog_snapshot(ts, backend.list_objects("catalog/snapshots")):
                backend.put_object(snap_key, str(enc))
        except Exception as exc:
            raise wrap_error("catalog snapshot failed", exc) from exc
