#!/usr/bin/env python3
"""Prepare a Google Photos upload dataset from Takeout and Android originals."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import click

YEAR = re.compile(r"Photos from \d{4}")
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif"}
VIDEOS = {".mp4", ".mov", ".m4v", ".webm", ".3gp", ".mkv"}
FRAME_BYTES = 48 * 48 * 3


@dataclass
class Selection:
    takeout: Path
    source: Path
    destination: Path
    digest: str


def walk_files(root: Path):
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not (Path(folder) / d).is_symlink())
        for name in sorted(files):
            path = Path(folder) / name
            if path.is_file() and not path.is_symlink():
                yield path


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


def media_kind(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix in IMAGES:
        return "image"
    if suffix in VIDEOS:
        return "video"
    return None


def media_command(*args: str) -> bytes:
    return subprocess.run(args, capture_output=True, check=True, timeout=90).stdout


def probe(path: Path) -> dict:
    return json.loads(media_command(
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)
    ))


def frame(path: Path, second: float, *, still: bool = False) -> bytes:
    return media_command(
        "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{second:.6f}", "-i", str(path),
        "-map", "0:v:0", "-frames:v", "2" if still else "1", "-vf", "scale=48:48:flags=area,setsar=1",
        "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "pipe:1",
    )


def frames_match(first: bytes, second: bytes) -> bool:
    if len(first) != FRAME_BYTES or len(second) != FRAME_BYTES:
        return False
    # Low-detail frames provide little evidence of identity.
    gray = [sum(first[i:i + 3]) // 3 for i in range(0, FRAME_BYTES, 3)]
    spread = sorted(gray)
    if spread[-116] - spread[115] < 25:
        return False
    differences = [abs(a - b) for a, b in zip(first, second)]
    return sum(differences) <= 5 * FRAME_BYTES and sum(d > 20 for d in differences) <= FRAME_BYTES // 50


def dimensions(stream: dict) -> tuple[int, int]:
    width, height = int(stream["width"]), int(stream["height"])
    rotations = [item.get("rotation") for item in stream.get("side_data_list", [])]
    rotation = next((value for value in rotations if value is not None), stream.get("tags", {}).get("rotate", 0))
    return (height, width) if int(rotation) % 180 == 90 else (width, height)


def audio_digest(path: Path) -> bytes:
    return media_command(
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
        "-c:a", "pcm_s16le", "-f", "hash", "-hash", "sha256", "pipe:1",
    )


def plain_jpeg(path: Path) -> bool:
    if path.suffix.lower() not in {".jpg", ".jpeg"}:
        return True
    if path.stem.lower().endswith(".mp") or path.stat().st_size < 2:
        return False
    with path.open("rb") as file:
        file.seek(-2, os.SEEK_END)
        return file.read(2) == b"\xff\xd9"


def confidently_matches(takeout: Path, phone: Path) -> bool:
    kind = media_kind(takeout)
    if kind is None or kind != media_kind(phone):
        return False
    try:
        if kind == "image" and not (plain_jpeg(takeout) and plain_jpeg(phone)):
            return False
        a, b = probe(takeout), probe(phone)
        av = [s for s in a["streams"] if s["codec_type"] == "video"]
        bv = [s for s in b["streams"] if s["codec_type"] == "video"]
        if len(av) != 1 or len(bv) != 1:
            return False
        aw, ah = dimensions(av[0])
        bw, bh = dimensions(bv[0])
        if min(aw, ah, bw, bh) <= 0 or bw < aw or bh < ah or bw * bh <= aw * ah:
            return False
        if abs((bw * ah) / (aw * bh) - 1) > 0.01:
            return False
        if kind == "image":
            if len(a["streams"]) != 1 or len(b["streams"]) != 1:
                return False
            return frames_match(frame(takeout, 0, still=True), frame(phone, 0, still=True))

        if any(s["codec_type"] not in {"video", "audio"} for s in a["streams"] + b["streams"]):
            return False
        aa = [s for s in a["streams"] if s["codec_type"] == "audio"]
        ba = [s for s in b["streams"] if s["codec_type"] == "audio"]
        if len(aa) != len(ba) or len(aa) > 1:
            return False
        if aa and any(aa[0].get(key) != ba[0].get(key) for key in ("sample_rate", "channels", "channel_layout")):
            return False
        da, db = float(a["format"]["duration"]), float(b["format"]["duration"])
        if not math.isfinite(da) or not math.isfinite(db) or min(da, db) <= 0 or abs(da - db) > 0.1:
            return False
        duration = min(da, db)
        samples = max(8, min(32, math.ceil(duration)))
        for i in range(samples):
            second = duration * (i + 0.5) / (samples + 1)
            if not frames_match(frame(takeout, second), frame(phone, second)):
                return False
        return not aa or audio_digest(takeout) == audio_digest(phone)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def unique_destination(path: Path, used: set[str]) -> Path:
    candidate = path
    index = 2
    while candidate.as_posix().casefold() in used:
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        index += 1
    used.add(candidate.as_posix().casefold())
    return candidate


def prepare(takeout: Path, phone: Path) -> tuple[list[Selection], dict]:
    files = sorted(walk_files(takeout), key=lambda path: (
        not any(YEAR.fullmatch(p) for p in path.relative_to(takeout).parts[:-1]),
        path.relative_to(takeout).as_posix(),
    ))
    originals = defaultdict(list)
    for path in walk_files(phone):
        if media_kind(path) is not None:
            originals[(media_kind(path), path.stem.casefold())].append(path)

    choices: dict[str, Selection] = {}
    hashes: dict[Path, str] = {}
    report: dict = {"sha256_duplicates": [], "embedded_motion_videos": [], "substitutions": [], "ambiguous": []}
    used: set[str] = set()
    for path in files:
        relative = path.relative_to(takeout)
        digest = digest_file(path)
        hashes[path] = digest
        if digest in choices:
            report["sha256_duplicates"].append({"path": str(relative), "kept": str(choices[digest].takeout)})
            continue
        year = next((p for p in relative.parts[:-1] if YEAR.fullmatch(p)), None)
        folder = "Takeout metadata" if path.suffix.lower() == ".json" else year or "Unsorted"
        choices[digest] = Selection(relative, path, unique_destination(Path(folder) / path.name, used), digest)

    motion_jpegs = set()
    for path in files:
        if path.suffix.lower() != ".mp":
            continue
        jpeg = path.with_name(path.name + ".jpg")
        if jpeg not in hashes or hashes[jpeg] == hashes[path] or hashes[jpeg] not in choices:
            continue
        if hashes[path] in choices and matches_tail(path, jpeg):
            removed = choices.pop(hashes[path])
            motion_jpegs.add(hashes[jpeg])
            report["embedded_motion_videos"].append({
                "path": str(removed.takeout), "jpeg": str(choices[hashes[jpeg]].destination),
                "bytes": path.stat().st_size,
            })

    final: dict[str, Selection] = {}
    for selection in choices.values():
        key = (media_kind(selection.source), selection.source.stem.casefold())
        candidates = () if selection.digest in motion_jpegs else originals.get(key, ())
        matches = {}
        for candidate in candidates:
            if confidently_matches(selection.source, candidate):
                matches.setdefault(digest_file(candidate), candidate)
        if len(matches) > 1:
            report["ambiguous"].append(str(selection.takeout))
        elif matches:
            selection.digest, replacement = next(iter(matches.items()))
            if replacement.suffix.lower() != selection.source.suffix.lower():
                selection.destination = unique_destination(selection.destination.with_suffix(replacement.suffix), used)
            selection.source = replacement
        if selection.digest in final:
            report["sha256_duplicates"].append({"path": str(selection.takeout), "kept": str(final[selection.digest].takeout)})
        else:
            final[selection.digest] = selection
            if len(matches) == 1:
                report["substitutions"].append({
                    "path": str(selection.takeout), "phone": str(selection.source.relative_to(phone)),
                })
    report["files"] = [
        {"takeout": str(s.takeout), "output": str(s.destination), "sha256": s.digest} for s in final.values()
    ]
    return list(final.values()), report


def photos_root(path: Path) -> Path:
    for candidate in (path / "Takeout" / "Google Photos", path / "Google Photos"):
        if candidate.is_dir():
            return candidate.resolve()
    return path


def overlaps(first: Path, second: Path) -> bool:
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


@click.command()
@click.argument("takeout", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("phone", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("output", type=click.Path(path_type=Path))
@click.option("--dry-run", is_flag=True, help="Print the preparation report without writing an output directory.")
def main(takeout: Path, phone: Path, output: Path, dry_run: bool) -> None:
    """Prepare an upload dataset from TAKEOUT and PHONE in a new OUTPUT directory."""
    takeout_input = takeout.resolve()
    takeout = photos_root(takeout_input)
    phone, output = phone.resolve(), output.resolve()
    if any(overlaps(phone, root) for root in (takeout_input, takeout)) or any(
        overlaps(output, root) for root in (takeout_input, takeout, phone)
    ):
        raise click.ClickException("Takeout, phone, and output must be separate directories")
    if output.exists():
        raise click.ClickException(f"output already exists: {output}")
    for tool in ("ffprobe", "ffmpeg"):
        if not shutil.which(tool):
            raise click.ClickException(f"required executable not found: {tool}")
    try:
        click.echo("Scanning Takeout and comparing phone originals...", err=True)
        selections, report = prepare(takeout, phone)
        if dry_run:
            click.echo(json.dumps(report, indent=2))
            return
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".prepare-takeout-", dir=output.parent) as temporary:
            staged = Path(temporary) / "dataset"
            staged.mkdir()
            for selection in selections:
                target = staged / selection.destination
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(selection.source, target)
                if digest_file(target) != selection.digest:
                    raise click.ClickException(f"source changed during preparation: {selection.source}")
            (staged / "preparation-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            output.mkdir()
            try:
                staged.replace(output)
            except OSError:
                output.rmdir()
                raise
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared {len(selections):,} files in {output}")
    click.echo(f"Exact duplicates: {len(report['sha256_duplicates']):,}")
    click.echo(f"Embedded motion videos: {len(report['embedded_motion_videos']):,}")
    click.echo(f"Phone originals substituted: {len(report['substitutions']):,}")
    click.echo(f"Ambiguous matches kept from Takeout: {len(report['ambiguous']):,}")


if __name__ == "__main__":
    main()
