from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import sys
import tarfile
import gzip
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

import io
import subprocess

from deepkeep import backup as backup_ops
from deepkeep import cli as commands
from deepkeep import config as config_module
from deepkeep import restore as restore_ops
from deepkeep import catalog as catalog_db
from deepkeep import storage as storage_ops
from deepkeep import common, crypto, packs, process, progress, snapshots


@pytest.fixture()
def fake_crypto(monkeypatch):
    monkeypatch.setattr(crypto, "encrypt_file", lambda src, dest, config: shutil.copy2(src, dest))
    monkeypatch.setattr(crypto, "decrypt_file", lambda src, dest, config: shutil.copy2(src, dest))


@pytest.fixture()
def repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    source = tmp_path / "source"
    storage = tmp_path / "storage"
    source.mkdir()
    storage.mkdir()
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                f"catalog_path: {tmp_path / 'catalog.sqlite'}",
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                f"work_root: {tmp_path / '.work'}",
                "backend:",
                "  type: local",
                f"  root: {storage}",
            ]
        )
    )
    return source, storage, config


def db_rows(config: Path, sql: str):
    loaded = config_module.load_config(config)
    db = catalog_db.connect_db(loaded, persist=False)
    try:
        return db.execute(sql).fetchall()
    finally:
        catalog_db.close_db(db)


def cli_args(config: Path, *args: str) -> list[str]:
    return ["--config", str(config), *args]


def test_load_config_requires_age_pass_entry(tmp_path: Path) -> None:
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                f"catalog_path: {tmp_path / 'catalog.sqlite'}",
                "pack_size_mb: 1",
                f"work_root: {tmp_path / '.work'}",
                "backend:",
                "  type: local",
                f"  root: {tmp_path / 'storage'}",
            ]
        )
    )
    with pytest.raises(common.DeepKeepError, match="age_pass_entry"):
        config_module.load_config(config)


def test_load_config_requires_single_backend_mapping(tmp_path: Path) -> None:
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                f"catalog_path: {tmp_path / 'catalog.sqlite'}",
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                f"work_root: {tmp_path / '.work'}",
                "backend: local",
            ]
        )
    )
    with pytest.raises(common.DeepKeepError, match="config.backend"):
        config_module.load_config(config)


def test_load_config_expands_user_and_env_paths(tmp_path: Path, monkeypatch) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    local_root = tmp_path / "storage"
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("DEEPKEEP_TEST_ROOT", str(local_root))
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                "catalog_path: ~/catalog.sqlite",
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                "work_root: $DEEPKEEP_TEST_ROOT/work",
                "backend:",
                "  type: local",
                "  root: $DEEPKEEP_TEST_ROOT/archive",
            ]
        )
    )

    loaded = config_module.load_config(config)

    assert loaded["catalog_path"] == str(home_dir / "catalog.sqlite")
    assert loaded["work_root"] == str(local_root / "work")
    assert loaded["backend"]["root"] == str(local_root / "archive")


def test_load_config_sets_default_glacier_restore_settings_for_s3(tmp_path: Path) -> None:
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                "backend:",
                "  type: s3",
                "  bucket: my-bucket",
                "  prefix: deepkeep",
            ]
        )
    )

    loaded = config_module.load_config(config)

    assert loaded["backend"]["glacier_restore_tier"] == "Bulk"
    assert loaded["backend"]["glacier_restore_days"] == 5


def test_load_config_validates_glacier_restore_settings(tmp_path: Path) -> None:
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                "backend:",
                "  type: s3",
                "  bucket: my-bucket",
                "  prefix: deepkeep",
                "  glacier_restore_tier: Slowest",
                "  glacier_restore_days: 0",
            ]
        )
    )

    with pytest.raises(common.DeepKeepError, match="glacier_restore_tier"):
        config_module.load_config(config)

    config.write_text(
        "\n".join(
            [
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                "backend:",
                "  type: s3",
                "  bucket: my-bucket",
                "  prefix: deepkeep",
                "  glacier_restore_tier: Bulk",
                "  glacier_restore_days: 0",
            ]
        )
    )

    with pytest.raises(common.DeepKeepError, match="glacier_restore_days"):
        config_module.load_config(config)


def test_default_catalog_path_does_not_require_gz_suffix(tmp_path: Path) -> None:
    config = tmp_path / "deepkeep.yaml"
    config.write_text(
        "\n".join(
            [
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                f"work_root: {tmp_path / '.work'}",
                "backend:",
                "  type: local",
                f"  root: {tmp_path / 'storage'}",
            ]
        )
    )

    loaded = config_module.load_config(config)

    assert loaded["catalog_path"] == str(tmp_path / "deepkeep.sqlite")


def test_resolve_catalog_path_finds_gz_sibling_when_configured_path_is_absent(tmp_path: Path) -> None:
    configured = tmp_path / "catalog.sqlite"
    gz = tmp_path / "catalog.sqlite.gz"
    gz.write_bytes(b"placeholder")

    assert catalog_db.resolve_catalog_path(configured) == gz


def test_resolve_catalog_path_prefers_exact_configured_path(tmp_path: Path) -> None:
    configured = tmp_path / "catalog.sqlite"
    gz = tmp_path / "catalog.sqlite.gz"
    configured.write_bytes(b"plain")
    gz.write_bytes(b"compressed")

    assert catalog_db.resolve_catalog_path(configured) == configured


def test_should_write_catalog_snapshot_weekly_policy() -> None:
    now = "2026-04-07T12:00:00Z"
    assert snapshots.should_write_catalog_snapshot(now, []) is True
    assert snapshots.should_write_catalog_snapshot(
        now,
        ["catalog/snapshots/catalog-20260401T120000Z.sqlite.gz.age"],
    ) is False
    assert snapshots.should_write_catalog_snapshot(
        now,
        ["catalog/snapshots/catalog-20260331T115959Z.sqlite.gz.age"],
    ) is True
    assert snapshots.should_write_catalog_snapshot(
        now,
        ["catalog/snapshots/not-a-timestamp.sqlite.gz.age"],
    ) is True


def test_snapshot_catalog_writes_latest_every_run_but_weekly_snapshots(tmp_path: Path, monkeypatch) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    catalog = tmp_path / "catalog.sqlite"
    catalog.write_text("catalog")
    config = {
        "catalog_path": str(catalog),
        "work_root": str(tmp_path / ".work"),
        "backend": {"type": "local", "root": str(storage)},
        "age_pass_entry": "backups/deepkeep",
    }
    backend = storage_ops.LocalBackend("local", storage)
    monkeypatch.setattr(crypto, "encrypt_file", lambda src, dest, cfg: shutil.copy2(src, dest))
    monkeypatch.setattr(snapshots, "utc_now", lambda: "2026-04-07T12:00:00Z")

    snapshots.snapshot_catalog(config, backend)
    latest = storage / "catalog" / "latest.sqlite.gz.age"
    snapshot_files = sorted((storage / "catalog" / "snapshots").glob("*.age"))
    assert latest.exists()
    assert len(snapshot_files) == 1

    snapshots.snapshot_catalog(config, backend)
    snapshot_files = sorted((storage / "catalog" / "snapshots").glob("*.age"))
    assert latest.exists()
    assert len(snapshot_files) == 1


def test_upload_catalog_command_runs_quick_check_and_uploads(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, storage, config = repo
    (source / "one.txt").write_text("one")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    seen = {"quick_check": 0}
    original = catalog_db.quick_validate_catalog

    def wrapped_quick_check(db) -> None:
        seen["quick_check"] += 1
        original(db)

    monkeypatch.setattr(commands, "quick_validate_catalog", wrapped_quick_check)
    result = runner.invoke(commands.cli, cli_args(config, "upload-catalog"))
    assert result.exit_code == 0, result.output
    assert seen["quick_check"] == 1
    assert "Started:" in result.output
    assert "Completed:" in result.output
    assert "catalog upload" in result.output
    assert (storage / "catalog" / "latest.sqlite.gz.age").exists()


def test_backup_writes_local_catalog_as_gzip(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _storage, config = repo
    (source / "one.txt").write_text("one")
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    catalog = config.parent / "catalog.sqlite"
    with gzip.open(catalog, "rb") as fh:
        header = fh.read(16)
    assert header.startswith(b"SQLite format 3")


def test_mutating_catalog_open_gunzips_in_place_and_close_gzips(repo: tuple[Path, Path, Path]) -> None:
    _, _, config_path = repo
    config = config_module.load_config(config_path)
    catalog = Path(str(config["catalog_path"]))
    db = catalog_db.connect_db(config)
    catalog_db.close_db(db)
    assert catalog_db.is_gzip_file(catalog)

    db = catalog_db.connect_db(config)
    assert catalog.exists()
    assert not catalog_db.is_gzip_file(catalog)
    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", ("test", "value"))
    catalog_db.close_db(db)

    assert catalog_db.is_gzip_file(catalog)
    assert db_rows(config_path, "SELECT value FROM settings WHERE key = 'test'")[0][0] == "value"


def test_plain_catalog_left_by_interruption_is_supported(repo: tuple[Path, Path, Path]) -> None:
    _, _, config_path = repo
    config = config_module.load_config(config_path)
    db = catalog_db.connect_db(config)
    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", ("interrupted", "yes"))
    db.commit()
    catalog_db.CATALOG_DB_STATE.pop(id(db), None)
    db.close()

    catalog = Path(str(config["catalog_path"]))
    assert not catalog_db.is_gzip_file(catalog)
    assert db_rows(config_path, "SELECT value FROM settings WHERE key = 'interrupted'")[0][0] == "yes"

    db = catalog_db.connect_db(config)
    catalog_db.close_db(db)
    assert catalog_db.is_gzip_file(catalog)


def test_readonly_catalog_open_does_not_gunzip_in_place(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config_path = repo
    (source / "one.txt").write_text("one")
    result = CliRunner().invoke(commands.cli, cli_args(config_path, "backup", str(source)))
    assert result.exit_code == 0, result.output

    config = config_module.load_config(config_path)
    catalog = Path(str(config["catalog_path"]))
    assert catalog_db.is_gzip_file(catalog)
    assert db_rows(config_path, "SELECT COUNT(*) FROM backup_runs")[0][0] == 1
    assert catalog_db.is_gzip_file(catalog)


def test_catalog_command_reads_gz_sibling_when_config_omits_gz(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config_path = repo
    (source / "one.txt").write_text("one")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config_path, "backup", str(source)))
    assert result.exit_code == 0, result.output

    config = config_module.load_config(config_path)
    configured = Path(str(config["catalog_path"]))
    sibling = catalog_db.gzip_sibling(configured)
    configured.rename(sibling)

    result = runner.invoke(commands.cli, cli_args(config_path, "catalog", "files"))
    assert result.exit_code == 0, result.output
    assert "one.txt" in result.output
    assert "none" not in result.output
    assert sibling.exists()
    assert not configured.exists()


def test_remote_catalog_snapshot_includes_completed_status(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config_path = repo
    (source / "one.txt").write_text("one")
    result = CliRunner().invoke(commands.cli, cli_args(config_path, "backup", str(source)))
    assert result.exit_code == 0, result.output

    latest = storage / "catalog" / "latest.sqlite.gz.age"
    snapshot = config_path.parent / "snapshot.sqlite"
    with gzip.open(latest, "rb") as inp, snapshot.open("wb") as out:
        shutil.copyfileobj(inp, out)
    db = sqlite3.connect(snapshot)
    try:
        assert db.execute("SELECT status FROM backup_runs").fetchone()[0] == "COMPLETED"
    finally:
        db.close()


def test_s3_list_objects_returns_empty_for_missing_prefix(monkeypatch) -> None:
    monkeypatch.setattr(storage_ops, "require_tool", lambda name: None)
    backend = storage_ops.S3Backend(
        "glacier",
        {"type": "s3", "bucket": "deepkeeptest", "prefix": "dkt", "storage_class": "DEEP_ARCHIVE"},
    )

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="NoSuchKey")

    monkeypatch.setattr(storage_ops, "run", fake_run)
    assert backend.list_objects("catalog/snapshots") == []


def test_s3_restore_status_is_ready_for_standard_storage(monkeypatch) -> None:
    monkeypatch.setattr(storage_ops, "require_tool", lambda name: None)
    backend = storage_ops.S3Backend(
        "glacier",
        {"type": "s3", "bucket": "deepkeeptest", "prefix": "dkt", "storage_class": "DEEP_ARCHIVE"},
    )

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout='{"StorageClass":"STANDARD"}',
            stderr="",
        )

    monkeypatch.setattr(storage_ops, "run", fake_run)
    assert backend.restore_status("packs/x.tar.age") == "ready"
    assert backend.request_restore("packs/x.tar.age") == "ready"


def test_s3_restore_status_uses_restore_header_for_archive_storage(monkeypatch) -> None:
    monkeypatch.setattr(storage_ops, "require_tool", lambda name: None)
    backend = storage_ops.S3Backend(
        "glacier",
        {"type": "s3", "bucket": "deepkeeptest", "prefix": "dkt", "storage_class": "DEEP_ARCHIVE"},
    )

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout='{"StorageClass":"DEEP_ARCHIVE","Restore":"ongoing-request=\\"true\\""}',
            stderr="",
        )

    monkeypatch.setattr(storage_ops, "run", fake_run)
    assert backend.restore_status("packs/x.tar.age") == "pending"


def test_s3_request_restore_uses_configured_tier_and_days(monkeypatch) -> None:
    monkeypatch.setattr(storage_ops, "require_tool", lambda name: None)
    backend = storage_ops.S3Backend(
        "glacier",
        {
            "type": "s3",
            "bucket": "deepkeeptest",
            "prefix": "dkt",
            "storage_class": "DEEP_ARCHIVE",
            "glacier_restore_tier": "Bulk",
            "glacier_restore_days": 5,
        },
    )

    seen: list[list[str]] = []

    def fake_run(args, **kwargs):
        seen.append(args)
        if "head-object" in args:
            return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"StorageClass":"DEEP_ARCHIVE"}', stderr="")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(storage_ops, "run", fake_run)

    assert backend.request_restore("packs/x.tar.age") == "pending"
    restore_args = next(args for args in seen if "restore-object" in args)
    request_payload = restore_args[restore_args.index("--restore-request") + 1]
    assert request_payload == '{"Days": 5, "GlacierJobParameters": {"Tier": "Bulk"}}'


def test_s3_request_restore_reports_failed_aws_request(monkeypatch) -> None:
    monkeypatch.setattr(storage_ops, "require_tool", lambda name: None)
    backend = storage_ops.S3Backend(
        "glacier",
        {
            "type": "s3",
            "bucket": "deepkeeptest",
            "prefix": "dkt",
            "storage_class": "DEEP_ARCHIVE",
            "glacier_restore_tier": "Bulk",
            "glacier_restore_days": 5,
        },
    )

    def fake_subprocess_run(args, **kwargs):
        if "head-object" in args:
            return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"StorageClass":"DEEP_ARCHIVE"}', stderr="")
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args,
            output="restore request output",
            stderr="InvalidObjectState",
        )

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    with pytest.raises(common.DeepKeepError) as exc:
        backend.request_restore("packs/x.tar.age")
    message = str(exc.value)
    assert "command failed with exit code 1" in message
    assert "stdout:\nrestore request output" in message
    assert "stderr:\nInvalidObjectState" in message


def test_backup_dry_run_is_non_mutating_and_human_readable(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo
    (source / "alpha.txt").write_text("alpha")
    (source / "beta.txt").write_text("beta")

    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", "--dry-run", str(source)))
    assert result.exit_code == 0, result.output
    assert "dry run" in result.output
    assert "To back up" in result.output
    assert "Source size" in result.output
    assert "9 B" in result.output
    assert "Dry run: scanning source size..." in result.output
    assert "Dry run: hashing files and checking catalog dedupe..." in result.output

    assert db_rows(config, "SELECT * FROM backup_runs") == []
    assert db_rows(config, "SELECT * FROM file_paths") == []
    assert db_rows(config, "SELECT * FROM run_files") == []
    assert db_rows(config, "SELECT * FROM path_versions") == []
    assert db_rows(config, "SELECT * FROM packs") == []
    assert list(storage.rglob("*")) == []
    assert not (config.parent / ".work").exists()


def test_backup_dry_run_handles_empty_source(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo

    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", "--dry-run", str(source)))

    assert result.exit_code == 0, result.output
    assert "Dry run: scanning source size..." in result.output
    assert "Dry run: hashing files and checking catalog dedupe..." in result.output
    assert "Source scanned" in result.output
    assert "Payload avoided: 0 B (0.0%)" in result.output
    assert "Estimated packs: 0" in result.output
    assert db_rows(config, "SELECT * FROM backup_runs") == []
    assert list(storage.rglob("*")) == []


def test_backup_summary_uses_source_unit(repo, monkeypatch):
    source, _, config = repo
    gib = 1024 ** 3
    stats = backup_ops.empty_backup_stats()
    stats.update(files_scanned=2, files_new=1, files_deduped=1,
                 bytes_total_scanned=2 * gib, bytes_new=gib + gib // 4,
                 bytes_deduped=3 * gib // 4, packs_created=1)
    monkeypatch.setattr(commands, "backup_source", lambda *args, **kwargs: stats)
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", "--dry-run", str(source)))
    assert result.exit_code == 0, result.output
    assert "MiB" not in result.output
    assert "0.00 GiB" in result.output
    assert "Payload avoided: 0.75 GiB (37.5%)" in result.output


def test_backup_summary_reconciles_in_dry_run_and_backup(fake_crypto, repo, monkeypatch):
    source, _, config = repo
    files = {
        "a.txt": b"one",
        "b.txt": b"one",
        "photo.MP": b"clip",
        "photo.MP.jpg": b"jpeg clip",
        "photo.MP.json": b"{}",
    }
    for name, data in files.items():
        (source / name).write_bytes(data)
    summaries = []

    def collect_stats(*args, **kwargs):
        stats = backup_ops.backup_source(*args, **kwargs)
        summaries.append(stats)
        return stats

    monkeypatch.setattr(commands, "backup_source", collect_stats)
    runner = CliRunner()

    dry = runner.invoke(commands.cli, cli_args(config, "backup", "--dry-run", str(source)))
    assert dry.exit_code == 0, dry.output
    real = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert real.exit_code == 0, real.output

    assert summaries[0] == summaries[1]
    for result, payload_label in [(dry, "To back up"), (real, "Backed up")]:
        assert all(label in result.output for label in ("Outcome", "Files", "Source size"))
        rows = {}
        for line in result.output.splitlines():
            if line.startswith("│"):
                label, count, size = (value.strip() for value in line.strip("│").split("│"))
                rows[label] = [count, size]
        assert rows == {
            "Source scanned": ["5", "21 B"],
            payload_label: ["2", "12 B"],
            "Whole-file duplicates": ["1", "3 B"],
            "Motion Photo clips omitted": ["1", "4 B"],
            "Motion Photo sidecars omitted": ["1", "2 B"],
        }
        assert "Payload avoided: 9 B (42.9%)" in result.output
    assert "Estimated packs: 1" in dry.output
    assert "Packs used: 1" in real.output


def test_dry_run_does_not_bind_backend_identity(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "a.txt").write_text("one")
    runner = CliRunner()

    result = runner.invoke(commands.cli, cli_args(config, "backup", "--dry-run", str(source)))
    assert result.exit_code == 0, result.output

    loaded = config_module.load_config(config)
    db = catalog_db.connect_db(loaded)
    row = db.execute("SELECT value FROM settings WHERE key = 'catalog_backend_identity'").fetchone()
    catalog_db.close_db(db)
    assert row is None


def test_backup_rejects_changed_backend_config(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo
    (source / "one.txt").write_text("one")
    runner = CliRunner()

    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    other_storage = config.parent / "other-storage"
    other_storage.mkdir()
    config.write_text(
        "\n".join(
            [
                f"catalog_path: {config.parent / 'catalog.sqlite'}",
                "pack_size_mb: 1",
                "age_pass_entry: backups/deepkeep",
                f"work_root: {config.parent / '.work'}",
                "backend:",
                "  type: local",
                f"  root: {other_storage}",
            ]
        )
    )

    (source / "two.txt").write_text("two")
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0
    assert "catalog is bound to a different backend" in result.output
    assert str(storage) in result.output
    assert str(other_storage) in result.output


def test_run_formats_called_process_error(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=["aws", "s3", "ls", "s3://bucket/prefix"],
            output="objects",
            stderr="AccessDenied",
        )

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(common.DeepKeepError) as exc:
        process.run(["aws", "s3", "ls", "s3://bucket/prefix"])
    message = str(exc.value)
    assert "command failed with exit code 1" in message
    assert "command: aws s3 ls s3://bucket/prefix" in message
    assert "stdout:\nobjects" in message
    assert "stderr:\nAccessDenied" in message


@pytest.mark.parametrize("jpeg_already_archived", [False, True])
def test_motion_photo_dedupe(fake_crypto, repo, tmp_path, jpeg_already_archived):
    source, storage, config = repo
    clip = b"motion video"
    image = b"jpeg bytes" * 110_000 + clip
    jpeg = source / "photo.MP.jpg"
    jpeg.write_bytes(image)
    jpeg_sidecar = source / "photo.MP.jpg.json"
    if jpeg_already_archived:
        jpeg_sidecar.write_bytes(b'{"jpeg":true}')
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(commands.cli, cli_args(config, *args))
        assert result.exit_code == 0, result.output
        return result.output

    if jpeg_already_archived:
        invoke("backup", str(source))
    video = source / "photo.MP"
    video.write_bytes(clip)
    sidecars = [source / ("photo.MP" + suffix) for suffix in (".json", ".supplemental-metadata.json")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"{}")
    if not jpeg_already_archived:
        jpeg_sidecar.write_bytes(b'{"jpeg":true}')
    loaded = config_module.load_config(config)
    catalog = Path(loaded["catalog_path"])
    before = catalog.read_bytes() if catalog.exists() else None
    objects = set(storage.rglob("*"))
    work = set(Path(loaded["work_root"]).rglob("*"))
    assert "Motion Photo sidecars omitted" in invoke("backup", "--dry-run", str(source))
    preview = backup_ops.backup_source(loaded, source, dry_run=True)
    assert preview["motion_files"] == 1
    assert preview["motion_sidecars"] == 2
    assert preview["motion_bytes"] == len(clip)
    assert preview["motion_sidecar_bytes"] == 4
    assert (catalog.read_bytes() if catalog.exists() else None) == before
    assert set(storage.rglob("*")) == objects
    assert set(Path(loaded["work_root"]).rglob("*")) == work
    assert backup_ops.backup_source(loaded, source) == preview
    if jpeg_already_archived:
        assert preview["packs_created"] == 0
    assert len(list(storage.rglob("pack-*.age"))) == 2
    members = []
    for pack in storage.rglob("pack-*.age"):
        with tarfile.open(pack) as tf:
            members.extend(tf.getnames())
    assert members.count("files/photo.MP.jpg") == 1
    assert "files/photo.MP" not in members
    assert {row[0] for row in db_rows(config, "SELECT path FROM file_paths")} == {jpeg.name, jpeg_sidecar.name}
    assert db_rows(config, "SELECT byte_offset FROM files WHERE byte_offset IS NOT NULL") == []
    assert all(path.exists() for path in [video, *sidecars])
    repeat = backup_ops.backup_source(loaded, source, dry_run=True)
    assert repeat["motion_files"] == 1
    assert repeat["packs_created"] == 0

    for (pack_id,) in db_rows(config, "SELECT pack_id FROM packs"):
        invoke("verify-pack", pack_id)
    catalog.unlink()
    invoke("rebuild-catalog")
    dest = tmp_path / "both"
    invoke("restore", "--dest", str(dest), "--all")
    assert not (dest / video.name).exists()
    assert all(not (dest / path.name).exists() for path in sidecars)
    assert (dest / jpeg_sidecar.name).read_bytes() == jpeg_sidecar.read_bytes()
    assert (dest / jpeg.name).read_bytes() == image


@pytest.mark.parametrize("clip", [b"", b"mismatch"])
def test_motion_photo_nonmatches_are_stored(fake_crypto, repo, clip):
    source, storage, config = repo
    (source / "photo.MP").write_bytes(clip)
    (source / "photo.MP.jpg").write_bytes(b"jpeg and different video")
    (source / "photo.MP.json").write_bytes(b"{}")
    stats = backup_ops.backup_source(config_module.load_config(config), source)
    assert stats["motion_files"] == stats["motion_sidecars"] == 0
    with tarfile.open(next(storage.rglob("pack-*.age"))) as tf:
        assert tf.extractfile("files/photo.MP").read() == clip
        assert tf.extractfile("files/photo.MP.json").read() == b"{}"


def test_motion_photo_rejects_invalid_range(tmp_path):
    tar = tmp_path / "pack.tar"
    with tarfile.open(tar, "w") as tf:
        info = tarfile.TarInfo("files/photo.MP.jpg")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"jpeg"))
    with tarfile.open(tar) as tf:
        with pytest.raises(common.DeepKeepError, match="invalid byte range"):
            packs.pack_member_digest(tf, {"member_path": info.name, "byte_offset": 3, "size": 2})


def test_motion_photo_backup_resumes_interrupted_upload(fake_crypto, repo, tmp_path, monkeypatch):
    source, storage, config = repo
    (source / "photo.MP").write_bytes(b"video")
    (source / "photo.MP.jpg").write_bytes(b"jpeg video")
    loaded = config_module.load_config(config)

    def fail_upload(*args):
        raise common.DeepKeepError("interrupted upload")

    with monkeypatch.context() as patch:
        patch.setattr(storage_ops.LocalBackend, "put_object", fail_upload)
        with pytest.raises(common.DeepKeepError, match="interrupted upload"):
            backup_ops.backup_source(loaded, source)
    assert db_rows(config, "SELECT * FROM files") == []
    stats = backup_ops.backup_source(loaded, source)
    assert stats["files_new"] == 0
    assert len(list(storage.rglob("pack-*.age"))) == 1
    dest = tmp_path / "resumed"
    assert restore_ops.restore_prefixes(loaded, (), dest, restore_all=True) == (1, 0)
    assert (dest / "photo.MP.jpg").read_bytes() == b"jpeg video"
    assert not (dest / "photo.MP").exists()


def test_motion_photo_already_archived_video_is_counted_as_omitted(fake_crypto, repo):
    source, _, config = repo
    (source / "photo.MP").write_bytes(b"video")
    loaded = config_module.load_config(config)
    backup_ops.backup_source(loaded, source)
    (source / "photo.MP.jpg").write_bytes(b"jpeg video")
    stats = backup_ops.backup_source(loaded, source)
    assert stats["motion_files"] == 1
    assert stats["motion_bytes"] == 5
    assert stats["files_deduped"] == stats["bytes_deduped"] == 0
    assert stats["bytes_total_scanned"] == stats["bytes_new"] + stats["motion_bytes"]
    assert stats["bytes_new"] == len(b"jpeg video")
    assert all(row[0] is None for row in db_rows(config, "SELECT byte_offset FROM files"))


def test_motion_photo_changed_after_scan_is_not_uploaded(fake_crypto, repo, monkeypatch):
    source, storage, config = repo
    (source / "photo.MP").write_bytes(b"video")
    jpeg = source / "photo.MP.jpg"
    jpeg.write_bytes(b"jpeg video")
    write_tar = packs.write_tar

    def write_changed_tar(*args, **kwargs):
        jpeg.write_bytes(b"edit video")
        return write_tar(*args, **kwargs)

    monkeypatch.setattr(backup_ops, "write_tar", write_changed_tar)
    with pytest.raises(common.DeepKeepError, match="motion photo changed while packing"):
        backup_ops.backup_source(config_module.load_config(config), source)
    assert list(storage.rglob("pack-*.age")) == []
    assert db_rows(config, "SELECT * FROM files") == []


def test_motion_photo_catalog_migrates_existing_files(repo):
    _, _, config = repo
    loaded = config_module.load_config(config)
    db = sqlite3.connect(loaded["catalog_path"])
    db.execute("CREATE TABLE files(sha256 TEXT PRIMARY KEY, size INTEGER, pack_id TEXT, tar_path TEXT)")
    db.execute("INSERT INTO files VALUES ('old', 1, 'pack', 'files/old')")
    db.commit()
    db.close()
    assert [tuple(row) for row in db_rows(config, "SELECT sha256, byte_offset FROM files")] == [("old", None)]
    db = catalog_db.connect_db(loaded)
    catalog_db.close_db(db)
    assert [tuple(row) for row in db_rows(config, "SELECT sha256, byte_offset FROM files")] == [("old", None)]


def test_backup_restore_verify_and_rebuild(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, storage, config = repo
    (source / "a").mkdir()
    (source / "a" / "one.txt").write_text("one")
    (source / "a" / "two.txt").write_text("two")
    (source / "dup.txt").write_text("one")

    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    assert "pack 1/1" in result.output
    assert " b " in result.output
    assert " e " in result.output
    assert " u " in result.output
    assert "Packs used" in result.output

    pack_files = sorted(storage.rglob("*.age"))
    assert any("pack-" in path.name for path in pack_files)
    assert any("catalog" in path.as_posix() for path in pack_files)
    assert len(db_rows(config, "SELECT * FROM files")) == 2
    assert len(db_rows(config, "SELECT * FROM file_paths")) == 3
    assert len(db_rows(config, "SELECT * FROM run_files")) == 2
    assert len(db_rows(config, "SELECT * FROM path_versions")) == 3

    pack_path = next(path for path in pack_files if "pack-" in path.name)
    with tarfile.open(pack_path) as tf:
        names = tf.getnames()
    assert names == ["MANIFEST.json", "files/a/one.txt", "files/a/two.txt"]

    dest = tmp_path / "restore"
    result = CliRunner().invoke(
        commands.cli,
        cli_args(config, "restore", "--dest", str(dest), "a/"),
    )
    assert result.exit_code == 0, result.output
    assert "check     finished" in result.output
    assert "download  finished" in result.output
    assert "decrypt   finished" in result.output
    assert "restore   finished" in result.output
    assert (dest / "a" / "one.txt").read_text() == "one"
    assert (dest / "a" / "two.txt").read_text() == "two"
    assert not (dest / "dup.txt").exists()

    pack_id = db_rows(config, "SELECT pack_id FROM packs")[0][0]
    result = CliRunner().invoke(commands.cli, cli_args(config, "verify-pack", pack_id))
    assert result.exit_code == 0, result.output

    catalog = config.parent / "catalog.sqlite"
    catalog.unlink()
    result = CliRunner().invoke(commands.cli, cli_args(config, "rebuild-catalog"))
    assert result.exit_code == 0, result.output
    assert len(db_rows(config, "SELECT * FROM files")) == 2
    assert len(db_rows(config, "SELECT * FROM file_paths")) == 2
    assert len(db_rows(config, "SELECT * FROM run_files")) == 0
    assert len(db_rows(config, "SELECT * FROM path_versions")) == 0


def test_dedupe_second_backup_creates_no_new_pack(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo
    (source / "x.txt").write_text("same")
    runner = CliRunner()
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0
    first_count = len(list(storage.rglob("pack-*.age")))
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0
    assert len(list(storage.rglob("pack-*.age"))) == first_count
    assert len(db_rows(config, "SELECT * FROM run_files")) == 1
    assert len(db_rows(config, "SELECT * FROM path_versions")) == 1


def test_oversize_file_becomes_single_pack(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo
    (source / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    packs = list(storage.rglob("pack-*.age"))
    assert len(packs) == 1


def test_restore_skips_existing_without_force(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "keep.txt").write_text("fresh")
    runner = CliRunner()
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0
    dest = tmp_path / "restore"
    dest.mkdir()
    (dest / "keep.txt").write_text("old")
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "keep"))
    assert result.exit_code == 0, result.output
    assert (dest / "keep.txt").read_text() == "old"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "--force", "keep"))
    assert result.exit_code == 0, result.output
    assert (dest / "keep.txt").read_text() == "fresh"


def test_restore_reapplies_original_mtime(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    original = source / "stamp.txt"
    original.write_text("ts")
    ts = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()
    os.utime(original, (ts, ts))

    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "stamp"))
    assert result.exit_code == 0, result.output
    restored = dest / "stamp.txt"
    assert restored.exists()
    assert int(restored.stat().st_mtime) == int(ts)


def test_restore_deduped_alias_path(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "first.txt").write_text("same-bytes")
    (source / "alias.txt").write_text("same-bytes")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "alias"))
    assert result.exit_code == 0, result.output
    assert (dest / "alias.txt").read_text() == "same-bytes"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="hardlink behavior is enabled by default on Linux only")
def test_restore_duplicates_as_hardlinks_on_linux(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "first.txt").write_text("same-bytes")
    (source / "alias.txt").write_text("same-bytes")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "--all"))
    assert result.exit_code == 0, result.output
    first = dest / "alias.txt"
    second = dest / "first.txt"
    assert first.read_text() == "same-bytes"
    assert second.read_text() == "same-bytes"
    assert first.stat().st_ino == second.stat().st_ino


def test_restore_duplicates_as_full_copies_with_no_hardlinks(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "first.txt").write_text("same-bytes")
    (source / "alias.txt").write_text("same-bytes")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(
        commands.cli,
        cli_args(config, "restore", "--dest", str(dest), "--all", "--no-hardlinks"),
    )
    assert result.exit_code == 0, result.output
    first = dest / "alias.txt"
    second = dest / "first.txt"
    assert first.read_text() == "same-bytes"
    assert second.read_text() == "same-bytes"
    assert first.stat().st_ino != second.stat().st_ino


def test_restore_duplicates_as_pointer_files_on_windows(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path, monkeypatch) -> None:
    source, _, config = repo
    (source / "first.txt").write_text("same-bytes")
    (source / "alias.txt").write_text("same-bytes")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    monkeypatch.setattr(restore_ops, "is_windows_platform", lambda: True)
    monkeypatch.setattr(restore_ops, "is_linux_platform", lambda: False)
    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "--all"))
    assert result.exit_code == 0, result.output
    assert (dest / "alias.txt").read_text() == "same-bytes"
    pointer = (dest / "first.txt").read_text()
    assert "deepkeep duplicate placeholder" in pointer
    assert "original: alias.txt" in pointer
    assert "sha256:" in pointer


def test_restore_all_restores_everything(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "a").mkdir()
    (source / "a" / "one.txt").write_text("one")
    (source / "two.txt").write_text("two")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "--all"))
    assert result.exit_code == 0, result.output
    assert (dest / "a" / "one.txt").read_text() == "one"
    assert (dest / "two.txt").read_text() == "two"


def test_restore_requires_prefix_or_all(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "only.txt").write_text("one")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest)))
    assert result.exit_code != 0
    assert "provide at least one path prefix, or use --all" in result.output


def test_restore_rejects_all_with_prefixes(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "only.txt").write_text("one")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(
        commands.cli,
        cli_args(config, "restore", "--dest", str(dest), "--all", "only"),
    )
    assert result.exit_code != 0
    assert "use either PREFIXES or --all, not both" in result.output


def test_verify_detects_corruption(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, storage, config = repo
    (source / "bad.txt").write_text("good")
    runner = CliRunner()
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0
    pack_path = next(storage.rglob("pack-*.age"))
    with tarfile.open(pack_path, "a") as tf:
        payload = b"evil"
        info = tarfile.TarInfo("files/bad.txt")
        info.size = len(payload)
        tf.addfile(info, fileobj=io.BytesIO(payload))
    pack_id = db_rows(config, "SELECT pack_id FROM packs")[0][0]
    result = runner.invoke(commands.cli, cli_args(config, "verify-pack", pack_id))
    assert result.exit_code == 1


def test_resume_pending_upload(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, storage, config_path = repo
    (source / "resume.txt").write_text("resume")
    config = config_module.load_config(config_path)
    db = catalog_db.connect_db(config)
    backend = storage_ops.get_backend(config)
    run_id = "run123"
    state, pack_dir = backup_ops.new_pack_state(config, run_id)
    entry = backup_ops.build_entry(source, source / "resume.txt")
    state.entries = [
        {
            "source": str(entry.source),
            "original_path": entry.rel_path,
            "member_path": entry.member_path,
            "size": entry.size,
            "sha256": entry.sha256,
            "mtime": entry.mtime,
        }
    ]

    calls = {"put": 0}

    def flaky_put(key: str, path: str) -> None:
        calls["put"] += 1
        if calls["put"] == 1:
            raise RuntimeError("boom")
        shutil.copy2(path, storage / key)

    monkeypatch.setattr(backend, "put_object", flaky_put)
    with pytest.raises(RuntimeError):
        backup_ops.seal_pack(config, db, backend, state, "1/1")
    assert (pack_dir / "state.json").exists()
    stage = backup_ops.read_stage(pack_dir / "state.json")
    assert stage.status == "ENCRYPTED"

    def copy_ok(key: str, path: str) -> None:
        dest = (storage / key).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    seen: list[str] = []

    def capture_print(*args, **kwargs) -> None:
        seen.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr(progress.console, "print", capture_print)
    monkeypatch.setattr(backend, "put_object", copy_ok)
    committed = backup_ops.resume_pending(config, db, backend)
    assert committed == 1
    assert any("upload" in line for line in seen)
    assert any("commit" in line for line in seen)
    rows = db.execute("SELECT pack_id FROM packs").fetchall()
    assert len(rows) == 1
    run_rows = db.execute("SELECT path, pack_id FROM run_files").fetchall()
    assert len(run_rows) == 1
    assert run_rows[0][0] == "resume.txt"
    catalog_db.close_db(db)


def test_backup_rerun_after_failed_upload_reports_resume_scan(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "resume.txt").write_text("resume")
    runner = CliRunner()
    calls = {"put": 0}

    def flaky_put(self, key: str, path: str) -> None:
        calls["put"] += 1
        if calls["put"] == 1:
            raise RuntimeError("boom")
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    monkeypatch.setattr(storage_ops.LocalBackend, "put_object", flaky_put)
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0

    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    assert "Found unfinished backup state" in result.output
    assert "upload" in result.output
    assert "commit" in result.output


def test_catalog_default_lists_summary_and_runs(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "a.txt").write_text("alpha")
    (source / "b.txt").write_text("beta")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    result = runner.invoke(commands.cli, cli_args(config, "catalog"))
    assert result.exit_code == 0, result.output
    assert "Catalog Summary" in result.output
    assert "Backend" in result.output
    assert "Backup Runs" in result.output
    assert "COMPLETED" in result.output
    assert socket.gethostname() in result.output
    assert "Run sources:" not in result.output


def test_catalog_plaintext_is_pipe_friendly(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "plain.txt").write_text("hello")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "--plaintext"))
    assert result.exit_code == 0, result.output
    assert "Catalog Summary" not in result.output
    assert "Backup Runs" not in result.output
    assert "SUMMARY\t" in result.output
    assert f"SUMMARY\tlocal:{config.parent / 'storage'}\t" in result.output
    assert "RUN\t" in result.output
    assert socket.gethostname() in result.output
    assert str(source) in result.output


def test_catalog_run_shows_files_for_specific_backup(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "one.txt").write_text("one")
    runner = CliRunner()
    first = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert first.exit_code == 0, first.output
    first_run = db_rows(config, "SELECT run_id FROM backup_runs ORDER BY started_at DESC")[0][0]

    (source / "two.txt").write_text("two")
    second = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert second.exit_code == 0, second.output

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "run", first_run))
    assert result.exit_code == 0, result.output
    assert "Run Detail" in result.output
    assert "Run Files" in result.output
    assert socket.gethostname() in result.output
    assert "one.txt" in result.output
    assert "two.txt" not in result.output


def test_catalog_files_supports_run_filter_and_plaintext(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "keep-a.txt").write_text("a")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    run_id = db_rows(config, "SELECT run_id FROM backup_runs ORDER BY started_at DESC")[0][0]

    (source / "keep-b.txt").write_text("b")
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    result = runner.invoke(
        commands.cli,
        cli_args(config, "catalog", "files", "--run-id", run_id, "--plaintext"),
    )
    assert result.exit_code == 0, result.output
    assert "FILE\tkeep-a.txt\t" in result.output
    assert "keep-b.txt" not in result.output


def test_catalog_packs_and_file_detail(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "detail.txt").write_text("detail")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "packs", "--plaintext"))
    assert result.exit_code == 0, result.output
    assert "PACK\t" in result.output

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "file", "detail.txt", "--plaintext"))
    assert result.exit_code == 0, result.output
    assert "FILE_DETAIL\tdetail.txt\t" in result.output


def test_restore_can_restore_older_version_as_of_run(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    target = source / "versioned.txt"
    target.write_text("old")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    first_run = db_rows(config, "SELECT run_id FROM backup_runs ORDER BY started_at ASC")[0][0]

    target.write_text("new")
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    latest_dest = tmp_path / "latest"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(latest_dest), "versioned"))
    assert result.exit_code == 0, result.output
    assert (latest_dest / "versioned.txt").read_text() == "new"

    old_dest = tmp_path / "old"
    result = runner.invoke(
        commands.cli,
        cli_args(config, "restore", "--dest", str(old_dest), "--as-of-run", first_run, "versioned"),
    )
    assert result.exit_code == 0, result.output
    assert (old_dest / "versioned.txt").read_text() == "old"


def test_catalog_file_history_lists_versions(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    target = source / "history.txt"
    target.write_text("v1")
    runner = CliRunner()
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0
    target.write_text("v2")
    assert runner.invoke(commands.cli, cli_args(config, "backup", str(source))).exit_code == 0

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "file", "history.txt", "--plaintext"))
    assert result.exit_code == 0, result.output
    assert result.output.count("FILE_DETAIL\thistory.txt\t") == 1
    assert result.output.rstrip().endswith("\t2")

    result = runner.invoke(commands.cli, cli_args(config, "catalog", "file-history", "history.txt", "--plaintext"))
    assert result.exit_code == 0, result.output
    assert result.output.count("FILE_VERSION\thistory.txt\t") == 2


def test_verify_catalog_command_reports_consistency_issues(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    (source / "verify.txt").write_text("hello")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    loaded = config_module.load_config(config)
    db = catalog_db.connect_db(loaded)
    db.execute("DELETE FROM packs")
    db.commit()
    catalog_db.close_db(db)

    result = runner.invoke(commands.cli, cli_args(config, "verify-catalog"))
    assert result.exit_code == 1
    assert "files reference missing packs rows" in result.output


def test_restore_as_of_run_requires_known_run(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path) -> None:
    source, _, config = repo
    (source / "only.txt").write_text("one")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    dest = tmp_path / "restore"
    result = runner.invoke(
        commands.cli,
        cli_args(config, "restore", "--dest", str(dest), "--as-of-run", "missing-run", "only"),
    )
    assert result.exit_code != 0
    assert "Error: unknown run_id: missing-run" in result.output


def test_restore_reports_pending_archive_pack(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path, monkeypatch) -> None:
    source, _, config = repo
    (source / "cold.txt").write_text("cold")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    statuses = iter(["cold", "pending"])

    def fake_restore_status(self, key: str) -> str:
        return next(statuses)

    monkeypatch.setattr(storage_ops.LocalBackend, "restore_status", fake_restore_status)
    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "cold"))
    assert result.exit_code == 0, result.output
    assert "check     finished" in result.output
    assert "requesting restore finished" in result.output
    assert "packs pending glacier restore: 1" in result.output


def test_restore_reports_already_pending_archive_pack(fake_crypto, repo: tuple[Path, Path, Path], tmp_path: Path, monkeypatch) -> None:
    source, _, config = repo
    (source / "cold.txt").write_text("cold")
    runner = CliRunner()
    result = runner.invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output

    monkeypatch.setattr(storage_ops.LocalBackend, "restore_status", lambda self, key: "pending")
    dest = tmp_path / "restore"
    result = runner.invoke(commands.cli, cli_args(config, "restore", "--dest", str(dest), "cold"))
    assert result.exit_code == 0, result.output
    assert "restore already pending finished" in result.output
    assert "requesting restore finished" not in result.output
    assert "packs pending glacier restore: 1" in result.output


def test_cli_reports_deepkeep_errors_cleanly(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "file.txt").write_text("x")

    def fail_backup(*args, **kwargs):
        raise common.DeepKeepError("command failed with exit code 1\nstderr:\nAccessDenied")

    monkeypatch.setattr(commands, "backup_source", fail_backup)
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0
    assert "Error: command failed with exit code 1" in result.output
    assert "AccessDenied" in result.output
    assert "Traceback" not in result.output


def test_backup_marks_run_failed_when_snapshot_errors(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "fail.txt").write_text("data")
    monkeypatch.setattr(
        backup_ops, "snapshot_catalog",
        lambda *args, **kwargs: (_ for _ in ()).throw(common.DeepKeepError("catalog snapshot failed\nstderr:\nboom")),
    )

    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0
    assert "pack 1/1" in result.output
    assert " u " in result.output
    row = db_rows(config, "SELECT status, notes, files_new, packs_created FROM backup_runs ORDER BY started_at DESC")[0]
    assert row[0] == "PARTIAL"
    assert row[1] == "catalog snapshot failed"
    assert row[2] == 1
    assert row[3] == 1


def test_backup_marks_run_failed_when_quick_check_errors(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "fail.txt").write_text("data")
    monkeypatch.setattr(
        backup_ops, "quick_validate_catalog",
        lambda db: (_ for _ in ()).throw(common.DeepKeepError("catalog quick check failed\ncorruption")),
    )

    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0
    assert "catalog quick check failed" in result.output
    row = db_rows(config, "SELECT status, notes FROM backup_runs ORDER BY started_at DESC")[0]
    assert row[0] == "PARTIAL"
    assert row[1] == "catalog quick check failed"


def test_new_backup_marks_stale_running_rows_failed(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    config_data = config_module.load_config(config)
    db = catalog_db.connect_db(config_data)
    db.execute(
        "INSERT INTO backup_runs(run_id, started_at, machine, source_path, status) VALUES (?, ?, ?, ?, ?)",
        ("stale123", "2026-04-09T03:17:38Z", "LIONLAP", "/tmp/source", "RUNNING"),
    )
    db.commit()
    catalog_db.close_db(db)

    (source / "fresh.txt").write_text("fresh")
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    stale = db_rows(config, "SELECT status, notes FROM backup_runs WHERE run_id = 'stale123'")[0]
    assert stale[0] == "FAILED"
    assert "marked incomplete after a later backup detected an unfinished run" in stale[1]


def test_new_backup_marks_stale_running_rows_partial_when_committed_packs_exist(fake_crypto, repo: tuple[Path, Path, Path]) -> None:
    source, _, config = repo
    config_data = config_module.load_config(config)
    db = catalog_db.connect_db(config_data)
    db.execute(
        "INSERT INTO backup_runs(run_id, started_at, machine, source_path, status) VALUES (?, ?, ?, ?, ?)",
        ("partial123", "2026-04-09T03:17:38Z", "LIONLAP", "/tmp/source", "RUNNING"),
    )
    db.execute(
        "INSERT INTO packs(pack_id, object_key, created_at, compression, encryption, uploaded, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("pack123", "packs/2026/04/pack-pack123.tar.age", "2026-04-09T03:18:00Z", "off", "age", 1, "partial123"),
    )
    db.commit()
    catalog_db.close_db(db)

    (source / "fresh.txt").write_text("fresh")
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code == 0, result.output
    stale = db_rows(config, "SELECT status, notes FROM backup_runs WHERE run_id = 'partial123'")[0]
    assert stale[0] == "PARTIAL"
    assert "marked incomplete after a later backup detected an unfinished run" in stale[1]


def test_backup_reports_failed_stage(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "oops.txt").write_text("oops")
    monkeypatch.setattr(crypto, "encrypt_file", lambda src, dest, cfg: (_ for _ in ()).throw(common.DeepKeepError("nope")))
    result = CliRunner().invoke(commands.cli, cli_args(config, "backup", str(source)))
    assert result.exit_code != 0
    assert "pack 1/1" in result.output
    assert "encrypt" in result.output
    assert "failed" in result.output


def test_cli_uses_deepkeep_config_env_var(fake_crypto, repo: tuple[Path, Path, Path], monkeypatch) -> None:
    source, _, config = repo
    (source / "env.txt").write_text("env")
    monkeypatch.setenv("DEEPKEEP_CONFIG", str(config))

    result = CliRunner().invoke(commands.cli, ["backup", str(source)])
    assert result.exit_code == 0, result.output
    row = db_rows(config, "SELECT files_new FROM backup_runs ORDER BY started_at DESC")[0]
    assert row[0] == 1
