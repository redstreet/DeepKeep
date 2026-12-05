#!/usr/bin/env python3
"""Prepare a Google Photos Takeout tree for upload."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import click
from rich.console import Console
from rich.progress import (
    BarColumn, DownloadColumn, MofNCompleteColumn, Progress, SpinnerColumn,
    TextColumn, TimeElapsedColumn,
)

YEAR = re.compile(r"Photos from \d{4}")
STAGES = {
    1: "1. Remove sidecars",
    2: "2. Deduplicate album media",
    3: "3. Deduplicate same-name photos by EXIF date",
    4: "4. Remove embedded motion videos",
    5: "5. Copy Android originals",
    6: "6. Album cleanup",
}
SIDECARS = {".json", ".xmp", ".aae"}
PHOTOS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif",
    ".bmp", ".tif", ".tiff", ".dng",
}
MEDIA = PHOTOS | {
    ".mp4", ".mov", ".m4v", ".webm",
    ".3gp", ".mkv", ".avi", ".mpg", ".mpeg", ".mts", ".m2ts", ".mp",
}


@dataclass(frozen=True)
class FileState:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def file_state(path: Path) -> FileState:
    if path.resolve() != path or not path.is_file():
        raise click.ClickException(f"expected a regular file: {path}")
    stat = path.stat()
    return FileState(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def check_state(path: Path, expected: FileState) -> None:
    if file_state(path) != expected:
        raise click.ClickException(f"file changed since scan: {path}")


@dataclass
class Action:
    verb: str
    path: Path
    reason: str
    expected: str | None = None
    source: Path | None = None
    source_digest: str | None = None
    source_state: FileState | None = None
    target_state: FileState | None = None


@contextmanager
def stage(console: Console | None, title: str, total: int | None = None, *, bytes_total: bool = False):
    if console is not None:
        console.print(title, markup=False, highlight=False)
    if console is None or not console.is_terminal:
        yield lambda amount=0, detail=None: None
        return
    counter = DownloadColumn(binary_units=True) if bytes_total else MofNCompleteColumn()
    columns = (BarColumn(), counter) if total is not None else (SpinnerColumn(),)
    with Progress(
        *columns, TimeElapsedColumn(), TextColumn("{task.fields[detail]}", markup=False),
        console=console, transient=True, redirect_stdout=False, redirect_stderr=False,
    ) as progress:
        task = progress.add_task(title, total=total, detail=title)

        def update(amount: int = 0, detail: str | None = None) -> None:
            fields = {} if detail is None else {"detail": detail}
            progress.update(task, advance=amount, **fields)

        yield update


def scan_tree(root: Path, on_directory: Callable[[int], None] | None = None) -> tuple[set[Path], set[Path], set[Path]]:
    files, directories, other = set(), set(), set()

    def fail(error: OSError) -> None:
        raise error

    for folder, dirs, names in os.walk(root, onerror=fail):
        base = Path(folder)
        for name in dirs[:]:
            path = base / name
            if path.is_symlink():
                other.add(path)
                dirs.remove(name)
            else:
                directories.add(path)
        for name in names:
            path = base / name
            if not path.is_symlink() and path.is_file():
                files.add(path)
            else:
                other.add(path)
        if on_directory is not None:
            on_directory(len(files))
    return files, directories, other


def digest_file(path: Path, advance: Callable[[int], None] | None = None) -> str:
    with path.open("rb") as source:
        if advance is None:
            return hashlib.file_digest(source, "sha256").hexdigest()
        digest = hashlib.sha256()
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            advance(len(chunk))
        return digest.hexdigest()


def cached_digest(digests: dict[Path, str], path: Path) -> str:
    if path not in digests:
        digests[path] = digest_file(path)
    return digests[path]


def hash_files(paths: list[Path], console: Console | None, title: str) -> dict[Path, str]:
    live = console is not None and console.is_terminal
    total = sum(path.stat().st_size for path in paths) if live else None
    with stage(console, title, total, bytes_total=True) as update:
        digests = {}
        for path in paths:
            update(detail=path.name)
            digests[path] = digest_file(path, update if live else None)
        return digests


def matches_tail(video: Path, jpeg: Path) -> bool:
    size = video.stat().st_size
    offset = jpeg.stat().st_size - size
    if size <= 0 or offset <= 0:
        return False
    with video.open("rb") as clip, jpeg.open("rb") as image:
        image.seek(offset)
        remaining = size
        while remaining:
            chunk = clip.read(min(remaining, 1024 * 1024))
            if not chunk or chunk != image.read(len(chunk)):
                return False
            remaining -= len(chunk)
        return not clip.read(1) and not image.read(1)


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA


def in_year_folder(path: Path, root: Path) -> bool:
    return any(YEAR.fullmatch(part) for part in path.relative_to(root).parts[:-1])


def read_create_dates(paths: list[Path]) -> dict[Path, tuple[str, str, str]]:
    try:
        result = subprocess.run(
            ["exiftool", "-j", "-G1", "-EXIF:CreateDate", "-EXIF:SubSecTimeDigitized",
             "-EXIF:OffsetTimeDigitized", "-QuickTime:CreateDate", *map(str, paths)],
            capture_output=True, text=True, check=False,
        )
        records = json.loads(result.stdout)
    except FileNotFoundError as exc:
        raise click.ClickException("ExifTool is required to compare creation dates") from exc
    except ValueError as exc:
        raise click.ClickException("could not read creation dates") from exc
    dates = {}
    for record in records:
        path = Path(record["SourceFile"])
        if path.suffix.lower() in MEDIA - PHOTOS:
            stamp = record.get("QuickTime:CreateDate")
            subsecond, offset = "", ""
        else:
            stamp = record.get("ExifIFD:CreateDate")
            subsecond = str(record.get("ExifIFD:SubSecTimeDigitized", ""))
            offset = str(record.get("ExifIFD:OffsetTimeDigitized", ""))
        if "Error" not in record and isinstance(stamp, str) and re.fullmatch(
            r"[1-9]\d{3}:(?:0[1-9]|1[0-2]):(?:0[1-9]|[12]\d|3[01]) \d{2}:\d{2}:\d{2}", stamp
        ):
            dates[path] = (stamp, subsecond, offset)
    return dates


def plan_same_name_photos(
    root: Path, files: set[Path], digests: dict[Path, str], console: Console | None,
) -> list[Action]:
    photos = defaultdict(list)
    for path in sorted(files):
        if path.suffix.lower() in PHOTOS:
            photos[path.name].append(path)
    candidates = [path for paths in photos.values() if len(paths) > 1 for path in paths]
    by_date = defaultdict(list)
    with stage(console, "3. Checking EXIF creation dates...", len(candidates)) as update:
        for index in range(0, len(candidates), 32):
            batch = candidates[index:index + 32]
            update(detail=batch[0].name)
            for path, date in read_create_dates(batch).items():
                by_date[(path.name, date)].append(path)
            update(len(batch))

    actions = []
    for (_, (stamp, _, _)), paths in by_date.items():
        sizes = {path: path.stat().st_size for path in paths}
        kept = max(paths, key=sizes.__getitem__)
        for path in paths:
            if sizes[path] < sizes[kept]:
                reason = f"same filename and EXIF CreateDate {stamp} as larger {kept.relative_to(root)}"
                actions.append(Action("REMOVE", path, reason, cached_digest(digests, path),
                                      kept, cached_digest(digests, kept)))
                files.remove(path)
    return actions


def clean_empty_albums(root: Path, files: set[Path], directories: set[Path],
                       actions: list[Action], *, report_remaining: bool = False) -> None:
    occupied = {path.parent for path in files}
    for path in sorted(directories, key=lambda p: (-len(p.parts), p)):
        if path in occupied or in_year_folder(path, root) or YEAR.fullmatch(path.name):
            occupied.add(path.parent)
            if report_remaining and path.parent == root and not YEAR.fullmatch(path.name):
                actions.append(Action("KEEP", path, "album still contains files or directories"))
        else:
            actions.append(Action("RMDIR", path, "empty album directory"))
            directories.remove(path)


def plan_changes(root: Path, phone: Path, console: Console | None = None,
                 *, skip: frozenset[int] = frozenset()) -> list[tuple[str, list[Action]]]:
    with stage(console, "Scanning Takeout directories...") as update:
        files, directories, other = scan_tree(root, lambda count: update(detail=f"{count:,} files found"))
    passes: list[tuple[str, list[Action]]] = []
    digests: dict[Path, str] = {}
    kept_by_digest: dict[str, Path] = {}

    if 1 not in skip:
        actions: list[Action] = []
        passes.append((STAGES[1], actions))

        sidecars = hash_files(sorted(p for p in files if p.suffix.lower() in SIDECARS), console, "1. Checking sidecars...")
        for path in sorted(files):
            if path.suffix.lower() in SIDECARS:
                actions.append(Action("REMOVE", path, "metadata sidecar", sidecars[path]))
                files.remove(path)
            elif not is_media(path):
                actions.append(Action("KEEP", path, "unrecognized file type"))

    if 2 not in skip:
        actions = []
        passes.append((STAGES[2], actions))
        media = sorted((path for path in files if is_media(path)), key=lambda p: (not in_year_folder(p, root), p))
        digests = hash_files(media, console, "2. Hashing Takeout media (SHA-256)...")
        for path in media:
            digest = digests[path]
            kept = kept_by_digest.setdefault(digest, path)
            if kept != path and not in_year_folder(path, root):
                actions.append(Action("REMOVE", path, f"same SHA-256 as {kept.relative_to(root)}", digest, kept, digest))
                files.remove(path)
        clean_empty_albums(root, files | other, directories, actions)

    if 3 not in skip:
        actions = plan_same_name_photos(root, files, digests, console)
        passes.append((STAGES[3], actions))

    if 4 not in skip:
        actions = []
        passes.append((STAGES[4], actions))
        clips = sorted(p for p in files if p.suffix.lower() == ".mp")
        with stage(console, "4. Checking embedded motion videos...", len(clips)) as update:
            for path in clips:
                update(detail=path.name)
                jpeg = path.with_name(path.name + ".jpg")
                retained = jpeg if jpeg in files else kept_by_digest.get(digests.get(jpeg))
                if retained in files and matches_tail(path, retained):
                    actions.append(Action("REMOVE", path, f"exact tail match in {retained.relative_to(root)}",
                                          cached_digest(digests, path), retained, cached_digest(digests, retained)))
                    files.remove(path)
                else:
                    actions.append(Action("KEEP", path, "no exact embedded video match"))
                update(1)

    if 5 not in skip:
        actions = []
        passes.append((STAGES[5], actions))
        takeout_names = defaultdict(list)
        phone_names = defaultdict(list)
        for path in sorted(files):
            if is_media(path):
                takeout_names[path.name].append(path)
        with stage(console, "5. Scanning Android directories...") as update:
            phone_files, _, _ = scan_tree(phone, lambda count: update(detail=f"{count:,} files found"))
        for path in sorted(phone_files):
            if is_media(path):
                phone_names[path.name].append(path)

        candidates = []
        for name, originals in sorted(phone_names.items()):
            existing = takeout_names[name]
            if len(originals) != 1 or len(existing) > 1:
                paths = [f"Takeout/{p.relative_to(root)}" for p in existing]
                paths += [f"Android/{p.relative_to(phone)}" for p in originals]
                actions.append(Action("SKIP", root / name, f"ambiguous filename ({', '.join(paths)})"))
                continue
            source = originals[0]
            target = existing[0] if existing else root / name
            if target in other or target in directories:
                actions.append(Action("SKIP", target, "destination is occupied"))
                continue
            source_state = file_state(source)
            target_state = file_state(target) if existing else None
            if target_state is not None and source_state.size <= target_state.size:
                actions.append(Action("SKIP", target, "Android file is the same size or smaller"))
                continue
            candidates.append((target, source, target_state, source_state))
        with stage(console, "5. Checking Android copy candidates...", len(candidates)) as update:
            for index in range(0, len(candidates), 16):
                batch = candidates[index:index + 16]
                exif_paths = [p for target, source, old, _ in batch if old is not None for p in (target, source)]
                update(detail=batch[0][0].name)
                dates = read_create_dates(exif_paths) if exif_paths else {}
                for target, source, old, new in batch:
                    check_state(source, new)
                    origin = f"Android/{source.relative_to(phone)}"
                    if old is not None:
                        check_state(target, old)
                        tag = "EXIF CreateDate" if target.suffix.lower() in PHOTOS else "QuickTime CreateDate"
                        if target not in dates or source not in dates:
                            actions.append(Action("SKIP", target, f"missing or unreadable {tag}"))
                            continue
                        if dates[target] != dates[source]:
                            actions.append(Action("SKIP", target, f"{tag} differs"))
                            continue
                        reason = f"larger copy from {origin} with matching {tag}"
                    else:
                        reason = f"new media from {origin}"
                    actions.append(Action("REPLACE" if old is not None else "ADD", target, reason,
                                          source=source, source_state=new, target_state=old))
                    files.add(target)
                update(len(batch))

    if 6 not in skip:
        actions = []
        passes.append((STAGES[6], actions))
        if console is not None:
            console.print("Checking remaining albums...")
        clean_empty_albums(root, files | other, directories, actions, report_remaining=True)
    return passes


def check_file(path: Path, digest: str | None) -> None:
    if path.resolve() != path or not path.is_file() or digest_file(path) != digest:
        raise click.ClickException(f"file changed since scan: {path}")


def apply_action(action: Action) -> None:
    path = action.path
    if action.verb in {"KEEP", "SKIP"}:
        return
    if path.resolve() != path:
        raise click.ClickException(f"path changed since scan: {path}")
    if action.verb == "RMDIR":
        path.rmdir()
        return
    if action.expected is not None:
        check_file(path, action.expected)
    if action.verb == "REMOVE":
        if action.source is not None:
            check_file(action.source, action.source_digest)
        path.unlink()
        return
    assert action.source is not None and action.source_state is not None
    check_state(action.source, action.source_state)
    if action.target_state is not None:
        check_state(path, action.target_state)
    with tempfile.TemporaryDirectory(prefix=".prepare-takeout-", dir=path.parent) as temporary:
        staged = Path(temporary) / "media"
        shutil.copy2(action.source, staged)
        if staged.stat().st_size != action.source_state.size:
            raise click.ClickException(f"incorrect staged copy size: {action.source}")
        check_state(action.source, action.source_state)
        if path.resolve() != path:
            raise click.ClickException(f"path changed since scan: {path}")
        if action.target_state is None:
            os.link(staged, path)
        else:
            check_state(path, action.target_state)
            staged.replace(path)


def photos_root(path: Path) -> Path:
    for candidate in (path / "Takeout" / "Google Photos", path / "Google Photos"):
        if candidate.is_dir() and candidate.resolve() == candidate:
            return candidate
    return path


def list_stages(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        for title in STAGES.values():
            click.echo(title)
        ctx.exit()


def parse_skip(_ctx: click.Context, param: click.Parameter, value: str | None) -> frozenset[int]:
    if value is None:
        return frozenset()
    parts = [part.strip() for part in value.split(",")]
    if any(part not in {str(number) for number in STAGES} for part in parts):
        raise click.BadParameter("use comma-separated stage numbers from 1 to 6 (see --list)", param=param)
    return frozenset(map(int, parts))


@click.command()
@click.option("--list", is_flag=True, is_eager=True, expose_value=False, callback=list_stages,
              help="List stages and exit.")
@click.option("--skip", callback=parse_skip, metavar="STAGES", help="Skip comma-separated stages, e.g. 1,2.")
@click.argument("takeout", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("android", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--apply", is_flag=True, help="Make the planned changes in Takeout. The default is a preview.")
def main(takeout: Path, android: Path, apply: bool, skip: frozenset[int]) -> None:
    """Prepare TAKEOUT in place using originals from ANDROID."""
    takeout, android = takeout.resolve(), android.resolve()
    if takeout.is_relative_to(android) or android.is_relative_to(takeout):
        raise click.ClickException("Takeout and Android must be separate directories")
    root = photos_root(takeout)
    console = Console(stderr=True)
    try:
        if apply:
            click.echo(f"Applying changes to {root}")
        else:
            click.echo(f"{click.style('Preview only', fg='yellow')} for {root}")
        for number in sorted(skip):
            click.echo(f"Skipping {STAGES[number]}", err=True)
        if skip == STAGES.keys():
            return
        for title, actions in plan_changes(root, android, console, skip=skip):
            click.echo(f"\n{title}")
            for action in actions:
                click.echo(f"  {action.verb} {action.path.relative_to(root)} ({action.reason})")
            changes = [action for action in actions if action.verb not in {"KEEP", "SKIP"}]
            if apply and changes:
                with stage(console, f"Applying {title}...", len(changes)) as update:
                    for action in changes:
                        update(detail=f"{action.verb} {action.path.relative_to(root)}")
                        try:
                            apply_action(action)
                        except OSError as exc:
                            raise click.ClickException(f"{action.verb} {action.path}: {exc}") from exc
                        update(1)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc


if __name__ == "__main__":
    main()
