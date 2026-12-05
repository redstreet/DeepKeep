#!/usr/bin/env python3
"""Prepare a Google Photos Takeout tree for upload."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import click

YEAR = re.compile(r"Photos from \d{4}")
SIDECARS = {".json", ".xmp", ".aae"}
MEDIA = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif",
    ".bmp", ".tif", ".tiff", ".dng", ".mp4", ".mov", ".m4v", ".webm",
    ".3gp", ".mkv", ".avi", ".mpg", ".mpeg", ".mts", ".m2ts", ".mp",
}


@dataclass
class Action:
    verb: str
    path: Path
    reason: str
    expected: str | None = None
    source: Path | None = None
    source_digest: str | None = None


def scan_tree(root: Path) -> tuple[set[Path], set[Path], set[Path]]:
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
    return files, directories, other


def digest_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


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


def plan_changes(root: Path, phone: Path) -> list[tuple[str, list[Action]]]:
    files, directories, other = scan_tree(root)
    actions: list[Action] = []
    passes = [("1. Remove sidecars", actions)]

    for path in sorted(files):
        if path.suffix.lower() in SIDECARS:
            actions.append(Action("REMOVE", path, "metadata sidecar", digest_file(path)))
            files.remove(path)
        elif not is_media(path):
            actions.append(Action("KEEP", path, "unrecognized file type"))

    actions = []
    passes.append(("2. Deduplicate album media", actions))
    media = sorted((path for path in files if is_media(path)), key=lambda p: (not in_year_folder(p, root), p))
    digests = {path: digest_file(path) for path in media}
    kept_by_digest: dict[str, Path] = {}
    for path in media:
        digest = digests[path]
        kept = kept_by_digest.setdefault(digest, path)
        if kept != path and not in_year_folder(path, root):
            actions.append(Action("REMOVE", path, f"same SHA-256 as {kept.relative_to(root)}", digest, kept, digest))
            files.remove(path)
    clean_empty_albums(root, files | other, directories, actions)

    actions = []
    passes.append(("3. Remove embedded motion videos", actions))
    for path in sorted(files):
        if path.suffix.lower() != ".mp":
            continue
        jpeg = path.with_name(path.name + ".jpg")
        retained = jpeg if jpeg in files else kept_by_digest.get(digests.get(jpeg))
        if retained in files and matches_tail(path, retained):
            actions.append(Action("REMOVE", path, f"exact tail match in {retained.relative_to(root)}",
                                  digests[path], retained, digests[retained]))
            files.remove(path)
        else:
            actions.append(Action("KEEP", path, "no exact embedded video match"))

    actions = []
    passes.append(("4. Copy Android originals", actions))
    takeout_names = defaultdict(list)
    phone_names = defaultdict(list)
    for path in sorted(files):
        if is_media(path):
            takeout_names[path.name].append(path)
    for path in sorted(scan_tree(phone)[0]):
        if is_media(path):
            phone_names[path.name].append(path)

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
        expected = digests[target] if existing else None
        source_digest = digest_file(source)
        if expected == source_digest:
            continue
        reason = f"same filename as Android/{source.relative_to(phone)}" if existing else (
            f"new media from Android/{source.relative_to(phone)}"
        )
        actions.append(Action("REPLACE" if existing else "ADD", target, reason, expected, source, source_digest))
        files.add(target)

    actions = []
    passes.append(("Album cleanup", actions))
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
    if action.source is not None:
        check_file(action.source, action.source_digest)
    if action.verb == "REMOVE":
        path.unlink()
        return
    with tempfile.TemporaryDirectory(prefix=".prepare-takeout-", dir=path.parent) as temporary:
        staged = Path(temporary) / "media"
        shutil.copy2(action.source, staged)
        check_file(staged, action.source_digest)
        if action.expected is None:
            os.link(staged, path)
        else:
            check_file(path, action.expected)
            staged.replace(path)


def photos_root(path: Path) -> Path:
    for candidate in (path / "Takeout" / "Google Photos", path / "Google Photos"):
        if candidate.is_dir() and candidate.resolve() == candidate:
            return candidate
    return path


@click.command()
@click.argument("takeout", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("android", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--apply", is_flag=True, help="Make the planned changes in Takeout. The default is a preview.")
def main(takeout: Path, android: Path, apply: bool) -> None:
    """Prepare TAKEOUT in place using originals from ANDROID."""
    takeout, android = takeout.resolve(), android.resolve()
    if takeout.is_relative_to(android) or android.is_relative_to(takeout):
        raise click.ClickException("Takeout and Android must be separate directories")
    root = photos_root(takeout)
    try:
        click.echo(f"{'Applying changes to' if apply else 'Preview only for'} {root}")
        for title, actions in plan_changes(root, android):
            click.echo(f"\n{title}")
            for action in actions:
                click.echo(f"  {action.verb} {action.path.relative_to(root)} ({action.reason})")
                if apply:
                    try:
                        apply_action(action)
                    except OSError as exc:
                        raise click.ClickException(f"{action.verb} {action.path}: {exc}") from exc
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc


if __name__ == "__main__":
    main()
