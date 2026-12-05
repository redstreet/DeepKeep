import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

import prepare_takeout as prep


def put(root: Path, name: str, data: bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def roots(tmp_path, monkeypatch):
    takeout, phone, output = (tmp_path / name for name in ("takeout", "phone", "output"))
    takeout.mkdir()
    phone.mkdir()
    monkeypatch.setattr(prep.shutil, "which", lambda _: "/tool")
    return takeout, phone, output


def test_prepares_year_first_and_leaves_inputs_intact(roots):
    takeout, phone, output = roots
    primary = put(takeout, "Photos from 2026/photo.MP.jpg", b"jpeg embedded")
    album = put(takeout, "Album/photo.MP.jpg", primary.read_bytes())
    motion = put(takeout, "Album/photo.MP", b"embedded")
    put(takeout, "Album/unique.jpg", b"only in album")
    put(takeout, "Album/unique.jpg.json", b"{}")
    other = put(takeout, "Album/other.MP", b"different")
    put(takeout, "Album/other.MP.jpg", b"jpeg and other tail")
    runner = CliRunner()
    args = [str(takeout), str(phone), str(output)]
    preview = runner.invoke(prep.main, [*args, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert not output.exists()
    result = runner.invoke(prep.main, args)
    assert result.exit_code == 0, result.output
    assert (output / "Photos from 2026/photo.MP.jpg").read_bytes() == primary.read_bytes()
    assert (output / "Unsorted/unique.jpg").read_bytes() == b"only in album"
    assert (output / "Takeout metadata/unique.jpg.json").read_bytes() == b"{}"
    assert (output / "Unsorted/other.MP").read_bytes() == other.read_bytes()
    assert not list(output.rglob("photo.MP"))
    assert not (output / "Album").exists()
    assert album.exists() and motion.exists()
    report = json.loads((output / "preparation-report.json").read_text())
    assert report == json.loads(preview.stdout)
    assert len(report["sha256_duplicates"]) == len(report["embedded_motion_videos"]) == 1
    assert runner.invoke(prep.main, args).exit_code != 0


def test_replaces_unique_match_and_keeps_ambiguous_copy(roots, monkeypatch):
    takeout, phone, output = roots
    first = put(takeout, "Photos from 2026/photo.jpg", b"small")
    second = put(takeout, "Photos from 2026/another.jpg", b"other small")
    original = put(phone, "DCIM/photo.jpg", b"full resolution")
    put(phone, "DCIM/another.jpg", b"one candidate")
    put(phone, "Downloads/another.jpg", b"another candidate")
    monkeypatch.setattr(prep, "confidently_matches", lambda *_: True)
    result = CliRunner().invoke(prep.main, [str(takeout), str(phone), str(output)])
    assert result.exit_code == 0, result.output
    assert (output / "Photos from 2026/photo.jpg").read_bytes() == original.read_bytes()
    assert (output / "Photos from 2026/another.jpg").read_bytes() == second.read_bytes()
    assert first.read_bytes() == b"small"
    assert original.read_bytes() == b"full resolution"


def test_refuses_output_inside_phone(roots):
    takeout, phone, _ = roots
    result = CliRunner().invoke(prep.main, [str(takeout), str(phone), str(phone / "nested/output")])
    assert result.exit_code != 0
    assert not list(phone.iterdir())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg tools")
def test_matcher_accepts_resized_image_and_rejects_different_image(tmp_path):
    width = 96
    pixels = bytes(channel for y in range(width) for x in range(width)
                   for channel in (x * 2, y * 2, (x + y) // 2))
    ppm = put(tmp_path, "source.ppm", b"P6\n96 96\n255\n" + pixels)
    original = tmp_path / "full.jpg"
    small = tmp_path / "small.jpg"
    other = tmp_path / "other.jpg"
    for dest, filters in ((original, "null"), (small, "scale=48:48"), (other, "hflip")):
        prep.media_command("ffmpeg", "-v", "error", "-i", str(ppm), "-vf", filters,
                           "-frames:v", "1", "-threads", "1", str(dest))
    assert prep.confidently_matches(small, original)
    assert not prep.confidently_matches(small, other)
    assert not prep.confidently_matches(original, small)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg tools")
def test_video_matcher_rejects_shorter_edit(tmp_path):
    original = tmp_path / "full.mp4"
    small = tmp_path / "small.mp4"
    short = tmp_path / "short.mp4"
    prep.media_command(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "nullsrc=size=96x96:rate=10",
        "-vf", "geq=lum='32+X*1.6+T*8':cb='96+Y/2':cr=128",
        "-t", "2", "-c:v", "mpeg4", "-q:v", "2", str(original),
    )
    for dest, seconds in ((small, "2"), (short, "1")):
        prep.media_command("ffmpeg", "-v", "error", "-i", str(original), "-t", seconds,
                           "-vf", "scale=48:48", "-c:v", "mpeg4", "-q:v", "2", str(dest))
    assert prep.confidently_matches(small, original)
    assert not prep.confidently_matches(short, original)
