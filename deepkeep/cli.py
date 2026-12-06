"""DeepKeep command line interface."""

from __future__ import annotations

import click
import sqlite3
from datetime import datetime
from pathlib import Path
from rich.table import Table

from .backup import backup_source
from .catalog import (
    catalog_file_detail,
    catalog_file_history,
    catalog_files,
    catalog_packs,
    catalog_run_detail,
    catalog_runs,
    catalog_summary,
    close_db,
    connect_db,
    quick_validate_catalog,
    verify_catalog,
)
from .common import DeepKeepError, parse_utc
from .config import load_config
from .progress import console, format_duration
from .restore import rebuild_catalog, restore_prefixes, verify_pack
from .snapshots import snapshot_catalog
from .storage import get_backend


class DeepKeepCLI(click.Group):
    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except DeepKeepError as exc:
            raise click.ClickException(str(exc)) from exc


def format_bytes(value: int, *, reference: int) -> str:
    scale = 1
    unit = "B"
    for larger_unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        if reference < scale * 1024:
            break
        scale *= 1024
        unit = larger_unit
    return f"{value} B" if scale == 1 else f"{value / scale:.2f} {unit}"


def format_local_timestamp(moment: datetime | None = None) -> str:
    value = datetime.now().astimezone() if moment is None else moment.astimezone()
    return value.strftime("%Y-%m-%d %H:%M:%S %Z")


def format_catalog_timestamp(value: str | None) -> str:
    if not value:
        return ""
    return format_local_timestamp(parse_utc(value))


def format_int(value: int) -> str:
    return f"{value:,}"


def print_no_rows(label: str, plaintext: bool) -> None:
    if plaintext:
        click.echo(f"INFO\t{label}\tnone")
    else:
        console.print(f"{label}: none")


def render_summary(summary: sqlite3.Row, plaintext: bool) -> None:
    if plaintext:
        click.echo(
            "SUMMARY\t"
            f"{summary['backend']}\t{summary['run_count']}\t{summary['path_count']}\t{summary['unique_file_count']}\t"
            f"{summary['pack_count']}\t{summary['logical_bytes']}\t{summary['unique_bytes']}"
        )
        return
    table = Table(title="Catalog Summary")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    table.add_row("Backend", str(summary["backend"]))
    table.add_row("Runs", format_int(summary["run_count"]))
    table.add_row("Archived paths", format_int(summary["path_count"]))
    table.add_row("Unique blobs", format_int(summary["unique_file_count"]))
    table.add_row("Packs", format_int(summary["pack_count"]))
    table.add_row("Logical bytes", format_int(summary["logical_bytes"]))
    table.add_row("Unique bytes", format_int(summary["unique_bytes"]))
    console.print(table)


def render_runs(rows: list[sqlite3.Row], plaintext: bool) -> None:
    if plaintext:
        for row in rows:
            click.echo(
                "RUN\t"
                f"{row['run_id']}\t{row['started_at']}\t{row['completed_at'] or ''}\t{row['status']}\t{row['machine'] or ''}\t"
                f"{row['files_scanned']}\t{row['files_new']}\t{row['files_deduped']}\t"
                f"{row['bytes_new']}\t{row['packs_created']}\t{row['source_path']}"
            )
        return
    if not rows:
        print_no_rows("Runs", plaintext=False)
        return
    table = Table(title="Backup Runs")
    table.add_column("Run ID")
    table.add_column("Started")
    table.add_column("Status")
    table.add_column("Machine")
    table.add_column("New", justify="right")
    table.add_column("Deduped", justify="right")
    table.add_column("Packs", justify="right")
    table.add_column("Source", overflow="fold")
    for row in rows:
        table.add_row(
            row["run_id"],
            format_catalog_timestamp(row["started_at"]),
            row["status"],
            row["machine"] or "",
            format_int(row["files_new"]),
            format_int(row["files_deduped"]),
            format_int(row["packs_created"]),
            row["source_path"],
        )
    console.print(table)


def render_files(rows: list[sqlite3.Row], plaintext: bool, title: str = "Catalog Files") -> None:
    if plaintext:
        for row in rows:
            click.echo(f"FILE\t{row['path']}\t{row['size']}\t{row['mtime'] or ''}\t{row['pack_id']}\t{row['run_id'] or ''}")
        return
    if not rows:
        print_no_rows("Files", plaintext=False)
        return
    table = Table(title=title)
    table.add_column("Path", overflow="fold")
    table.add_column("Size", justify="right")
    table.add_column("Modified")
    table.add_column("Pack")
    table.add_column("Run")
    for row in rows:
        table.add_row(
            row["path"],
            format_int(row["size"]),
            format_catalog_timestamp(row["mtime"]),
            row["pack_id"],
            row["run_id"] or "",
        )
    console.print(table)


def render_packs(rows: list[sqlite3.Row], plaintext: bool, title: str = "Packs") -> None:
    if plaintext:
        for row in rows:
            click.echo(
                f"PACK\t{row['pack_id']}\t{row['created_at']}\t{row['object_key']}\t{row['run_id']}\t{row['file_count']}\t{row['total_bytes']}"
            )
        return
    if not rows:
        print_no_rows("Packs", plaintext=False)
        return
    table = Table(title=title)
    table.add_column("Pack ID")
    table.add_column("Created")
    table.add_column("Run")
    table.add_column("Files", justify="right")
    table.add_column("Bytes", justify="right")
    table.add_column("Object Key", overflow="fold")
    for row in rows:
        table.add_row(
            row["pack_id"],
            format_catalog_timestamp(row["created_at"]),
            row["run_id"],
            format_int(row["file_count"]),
            format_int(row["total_bytes"]),
            row["object_key"],
        )
    console.print(table)


def render_file_detail(row: sqlite3.Row | None, plaintext: bool) -> None:
    if row is None:
        print_no_rows("File detail", plaintext)
        return
    if plaintext:
        click.echo(
            f"FILE_DETAIL\t{row['path']}\t{row['size']}\t{row['mtime'] or ''}\t{row['sha256']}\t{row['pack_id']}\t{row['tar_path']}\t{row['run_id'] or ''}\t{row['version_count']}"
        )
        return
    table = Table(title="File Detail")
    table.add_column("Field")
    table.add_column("Value", overflow="fold")
    for key, value in (
        ("Path", row["path"]),
        ("Size", format_int(row["size"])),
        ("Modified", format_catalog_timestamp(row["mtime"])),
        ("SHA256", row["sha256"]),
        ("Pack", row["pack_id"]),
        ("Tar Path", row["tar_path"]),
        ("Run", row["run_id"] or ""),
        ("Versions", format_int(row["version_count"])),
    ):
        table.add_row(key, str(value))
    console.print(table)


def render_file_history(rows: list[sqlite3.Row], plaintext: bool) -> None:
    if plaintext:
        for row in rows:
            click.echo(
                f"FILE_VERSION\t{row['path']}\t{row['run_id']}\t{row['recorded_at']}\t{row['sha256']}\t{row['pack_id']}\t{row['size']}\t{row['mtime'] or ''}"
            )
        return
    if not rows:
        print_no_rows("File history", plaintext=False)
        return
    table = Table(title="File History")
    table.add_column("Path", overflow="fold")
    table.add_column("Run")
    table.add_column("Recorded")
    table.add_column("Pack")
    table.add_column("Size", justify="right")
    table.add_column("Modified")
    for row in rows:
        table.add_row(
            row["path"],
            row["run_id"],
            format_catalog_timestamp(row["recorded_at"]),
            row["pack_id"],
            format_int(row["size"]),
            format_catalog_timestamp(row["mtime"]),
        )
    console.print(table)


def cli_config_option(fn):
    return click.option(
        "--config",
        "config_path",
        type=click.Path(path_type=Path),
        envvar="DEEPKEEP_CONFIG",
        default=Path("deepkeep.yaml"),
        show_default=True,
        show_envvar=True,
        help="Path to the DeepKeep YAML config.",
    )(fn)


def current_config(ctx: click.Context) -> dict[str, object]:
    obj = ctx.find_object(dict) or {}
    return obj["config"]


@click.group(cls=DeepKeepCLI)
@cli_config_option
@click.pass_context
def cli(ctx: click.Context, config_path: Path) -> None:
    """Low-cost archival backups for local storage and S3 Glacier."""
    ctx.ensure_object(dict)
    ctx.obj["config"] = load_config(config_path)


@cli.command()
@click.option("--dry-run", is_flag=True, help="Scan and plan packs without writing or uploading them.")
@click.argument("source", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.pass_context
def backup(ctx: click.Context, dry_run: bool, source: Path) -> None:
    """Back up SOURCE in sorted directory order."""
    config = current_config(ctx)
    started_at = datetime.now().astimezone()
    console.print(f"Started: {format_local_timestamp(started_at)}")
    stats = backup_source(config, source.resolve(), dry_run=dry_run)
    title = "Backup Summary (dry run)" if dry_run else "Backup Summary"
    table = Table(title=title)
    table.add_column("Outcome")
    table.add_column("Files", justify="right")
    table.add_column("Source size", justify="right")
    rows = [
        ("Source scanned", "files_scanned", "bytes_total_scanned"),
        ("To back up" if dry_run else "Backed up", "files_new", "bytes_new"),
        ("Whole-file duplicates", "files_deduped", "bytes_deduped"),
        ("Motion Photo clips omitted", "motion_files", "motion_bytes"),
        ("Motion Photo sidecars omitted", "motion_sidecars", "motion_sidecar_bytes"),
    ]
    scanned = stats["bytes_total_scanned"]
    for index, (label, files_key, bytes_key) in enumerate(rows):
        table.add_row(label, format_int(stats[files_key]), format_bytes(stats[bytes_key], reference=scanned),
                      style="bold" if index == 0 else None, end_section=index == 0)
    console.print(table)
    avoided = scanned - stats["bytes_new"]
    percent = avoided / scanned * 100 if scanned else 0
    packs_label = "Estimated packs" if dry_run else "Packs used"
    console.print(f"Payload avoided: {format_bytes(avoided, reference=scanned)} ({percent:.1f}%)")
    console.print(f"{packs_label}: {format_int(stats['packs_created'])}")
    console.print("Sizes are logical file bytes before packing and encryption.", style="dim")
    completed_at = datetime.now().astimezone()
    mode_label = "dry run" if dry_run else "backup"
    console.print(f"Completed: {format_local_timestamp(completed_at)}  total time taken for {mode_label}: {format_duration((completed_at - started_at).total_seconds())}")


@cli.command("restore")
@click.option("--dest", type=click.Path(path_type=Path), required=True)
@click.option("--all", "restore_all", is_flag=True, help="Restore the entire catalog.")
@click.option("--as-of-run", help="Restore the latest versions known at or before the given run.")
@click.option("--no-hardlinks", is_flag=True, help="Do not restore duplicate files as hardlinks on Linux.")
@click.option("--force", is_flag=True, help="Overwrite files already present at the destination.")
@click.argument("prefixes", nargs=-1)
@click.pass_context
def restore_cmd(
    ctx: click.Context,
    dest: Path,
    restore_all: bool,
    as_of_run: str | None,
    no_hardlinks: bool,
    force: bool,
    prefixes: tuple[str, ...],
) -> None:
    """Restore archived files whose original paths match PREFIXES."""
    if restore_all and prefixes:
        raise click.UsageError("use either PREFIXES or --all, not both")
    if not restore_all and not prefixes:
        raise click.UsageError("provide at least one path prefix, or use --all")
    config = current_config(ctx)
    started_at = datetime.now().astimezone()
    console.print(f"Started: {format_local_timestamp(started_at)}")
    restored, pending = restore_prefixes(
        config,
        prefixes,
        dest.resolve(),
        force=force,
        restore_all=restore_all,
        no_hardlinks=no_hardlinks,
        as_of_run=as_of_run,
    )
    console.print(f"restored: {restored}")
    if pending:
        console.print(f"packs pending glacier restore: {pending}")
    completed_at = datetime.now().astimezone()
    console.print(f"Completed: {format_local_timestamp(completed_at)}  total time taken for restore: {format_duration((completed_at - started_at).total_seconds())}")


@cli.command("verify-pack")
@click.argument("pack_id")
@click.pass_context
def verify_pack_cmd(ctx: click.Context, pack_id: str) -> None:
    """Verify MANIFEST.json entries against pack contents."""
    config = current_config(ctx)
    issues = verify_pack(config, pack_id)
    if issues:
        for issue in issues:
            console.print(f"[red]{issue}[/red]")
        raise SystemExit(1)
    console.print("pack verified")


@cli.command("verify-catalog")
@click.pass_context
def verify_catalog_cmd(ctx: click.Context) -> None:
    """Run paranoid SQLite and catalog consistency checks."""
    config = current_config(ctx)
    issues = verify_catalog(config)
    if issues:
        for issue in issues:
            console.print(f"[red]{issue}[/red]")
        raise SystemExit(1)
    console.print("catalog verified")


@cli.command("upload-catalog")
@click.pass_context
def upload_catalog_cmd(ctx: click.Context) -> None:
    """Upload the current local catalog snapshot to the configured backend."""
    config = current_config(ctx)
    started_at = datetime.now().astimezone()
    console.print(f"Started: {format_local_timestamp(started_at)}")
    db = connect_db(config)
    try:
        quick_validate_catalog(db)
    finally:
        close_db(db)
    snapshot_catalog(config, get_backend(config))
    completed_at = datetime.now().astimezone()
    console.print(f"Completed: {format_local_timestamp(completed_at)}  total time taken for catalog upload: {format_duration((completed_at - started_at).total_seconds())}")


@cli.command("rebuild-catalog")
@click.pass_context
def rebuild_catalog_cmd(ctx: click.Context) -> None:
    """Rebuild SQLite from embedded manifests."""
    config = current_config(ctx)
    count = rebuild_catalog(config)
    console.print(f"rebuilt catalog from {count} pack(s)")


@cli.group("catalog", invoke_without_command=True)
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_group(ctx: click.Context, plaintext: bool) -> None:
    """Explore catalog summaries, runs, packs, and files."""
    config = current_config(ctx)
    ctx.obj = {"config": config, "plaintext": plaintext}
    if ctx.invoked_subcommand is None:
        render_summary(catalog_summary(config), plaintext)
        render_runs(catalog_runs(config), plaintext)


def catalog_context(ctx: click.Context) -> tuple[dict[str, object], bool]:
    obj = ctx.find_object(dict) or {}
    return obj["config"], bool(obj["plaintext"])


@catalog_group.command("summary")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_summary_cmd(ctx: click.Context, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_summary(catalog_summary(config), plaintext or default_plaintext)


@catalog_group.command("runs")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_runs_cmd(ctx: click.Context, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_runs(catalog_runs(config), plaintext or default_plaintext)


@catalog_group.command("run")
@click.argument("run_id")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_run_cmd(ctx: click.Context, run_id: str, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    use_plaintext = plaintext or default_plaintext
    run_row, pack_rows, file_rows = catalog_run_detail(config, run_id)
    if run_row is None:
        raise click.ClickException(f"unknown run_id: {run_id}")
    if use_plaintext:
        click.echo(
            "RUN_DETAIL\t"
            f"{run_row['run_id']}\t{run_row['started_at']}\t{run_row['completed_at'] or ''}\t{run_row['status']}\t{run_row['machine'] or ''}\t"
            f"{run_row['files_scanned']}\t{run_row['files_new']}\t{run_row['files_deduped']}\t"
            f"{run_row['bytes_new']}\t{run_row['bytes_total_scanned']}\t{run_row['packs_created']}\t{run_row['source_path']}"
        )
    else:
        table = Table(title="Run Detail")
        table.add_column("Field")
        table.add_column("Value", overflow="fold")
        for key, value in (
            ("Run ID", run_row["run_id"]),
            ("Started", format_catalog_timestamp(run_row["started_at"])),
            ("Completed", format_catalog_timestamp(run_row["completed_at"])),
            ("Status", run_row["status"]),
            ("Machine", run_row["machine"] or ""),
            ("Source", run_row["source_path"]),
            ("Files scanned", format_int(run_row["files_scanned"])),
            ("Files new", format_int(run_row["files_new"])),
            ("Files deduped", format_int(run_row["files_deduped"])),
            ("Bytes new", format_int(run_row["bytes_new"])),
            ("Bytes scanned", format_int(run_row["bytes_total_scanned"])),
            ("Packs created", format_int(run_row["packs_created"])),
        ):
            table.add_row(key, str(value))
        console.print(table)
    render_packs(pack_rows, use_plaintext, title="Run Packs")
    run_files_rows = [
        {"path": row["path"], "size": row["size"], "mtime": row["mtime"], "pack_id": row["pack_id"], "run_id": run_id}
        for row in file_rows
    ]
    render_files(run_files_rows, use_plaintext, title="Run Files")


@catalog_group.command("files")
@click.option("--prefix", help="Only show archived paths under this prefix.")
@click.option("--pack-id", help="Only show files stored in the given pack.")
@click.option("--run-id", help="Only show files newly archived in the given run.")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_files_cmd(ctx: click.Context, prefix: str | None, pack_id: str | None, run_id: str | None, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_files(catalog_files(config, prefix=prefix, pack_id=pack_id, run_id=run_id), plaintext or default_plaintext)


@catalog_group.command("packs")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_packs_cmd(ctx: click.Context, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_packs(catalog_packs(config), plaintext or default_plaintext)


@catalog_group.command("file")
@click.argument("path")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_file_cmd(ctx: click.Context, path: str, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_file_detail(catalog_file_detail(config, path), plaintext or default_plaintext)


@catalog_group.command("file-history")
@click.argument("path")
@click.option("--plaintext", is_flag=True, help="Print line-oriented text instead of rich tables.")
@click.pass_context
def catalog_file_history_cmd(ctx: click.Context, path: str, plaintext: bool) -> None:
    config, default_plaintext = catalog_context(ctx)
    render_file_history(catalog_file_history(config, path), plaintext or default_plaintext)
