import hashlib
import json
from io import StringIO
from pathlib import Path

import pytest
from click.testing import CliRunner

from deepkeep import upload_set as prep
from deepkeep import upload_set_cli


def put(root: Path, name: str, data: bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def roots(tmp_path):
    takeout, phone = (tmp_path / name for name in ("takeout", "phone"))
    takeout.mkdir()
    phone.mkdir()
    return takeout, phone


def inventory(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def matching_exif(monkeypatch):
    monkeypatch.setattr(prep, "read_create_dates", lambda paths: {
        path: ("2026:04:01 12:00:00", "01", "-07:00") for path in paths
    })


def test_passes_preview_and_apply(roots, matching_exif):
    takeout, phone = roots
    root = takeout / "Takeout/Google Photos"
    put(root, "Photos from 2026/photo.jpg", b"compressed")
    put(root, "Album/nested/photo.jpg", b"compressed")
    put(root, "Album/photo.jpg.json", b"{}")
    put(root, "Sidecars only/info.xmp", b"metadata")
    put(root, "Photos from 2026/motion.MP.jpg", b"jpeg embedded")
    put(root, "Motion album/motion.MP.jpg", b"jpeg embedded")
    put(root, "Motion album/motion.MP", b"embedded")
    put(root, "Keep album/unique.jpg", b"unique")
    put(root, "Keep album/unknown.txt", b"unrecognized")
    put(root, "Keep album/unmatched.MP", b"unmatched")
    put(phone, "DCIM/photo.jpg", b"original resolution")
    put(phone, "DCIM/addition.mp4", b"new video")
    put(phone, "DCIM/skip.json", b"phone metadata")
    old_takeout, old_phone = inventory(root), inventory(phone)
    old_paths = set(root.rglob("*"))
    runner = CliRunner()
    args = [str(takeout), str(phone)]

    preview = runner.invoke(upload_set_cli.main, args)
    assert preview.exit_code == 0, preview.output
    lines = preview.stdout
    assert lines.index("REMOVE Album/photo.jpg.json") < lines.index("REMOVE Album/nested/photo.jpg")
    assert lines.index("RMDIR Album (") < lines.index("REMOVE Motion album/motion.MP (")
    assert "exact tail match in Photos from 2026/motion.MP.jpg" in lines
    assert lines.index("REMOVE Motion album/motion.MP (") < lines.index("REPLACE Photos from 2026/photo.jpg")
    assert "ADD addition.mp4 (new media" in lines
    assert "KEEP Keep album (album still contains files" in lines
    assert inventory(root) == old_takeout
    assert set(root.rglob("*")) == old_paths
    assert inventory(phone) == old_phone

    result = runner.invoke(upload_set_cli.main, [*args, "--apply"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1:] == preview.stdout.splitlines()[1:]
    assert inventory(root) == {
        Path("Photos from 2026/photo.jpg"): b"original resolution",
        Path("Photos from 2026/motion.MP.jpg"): b"jpeg embedded",
        Path("Keep album/unique.jpg"): b"unique",
        Path("Keep album/unknown.txt"): b"unrecognized",
        Path("Keep album/unmatched.MP"): b"unmatched",
        Path("addition.mp4"): b"new video",
    }
    assert not any((root / name).exists() for name in ("Album", "Sidecars only", "Motion album"))
    assert inventory(phone) == old_phone
    repeat = runner.invoke(upload_set_cli.main, args)
    assert not any(f"  {verb} " in repeat.output for verb in ("ADD", "REPLACE", "REMOVE", "RMDIR"))


def test_reports_ambiguous_names_and_ignores_symlinks(roots, monkeypatch):
    monkeypatch.setattr(prep, "read_create_dates", lambda paths: {})
    takeout, phone = roots
    first = put(takeout, "Photos from 2026/photo.jpg", b"first")
    second = put(takeout, "Album/photo.jpg", b"second")
    put(phone, "DCIM/photo.jpg", b"original")
    secret = put(phone, "DCIM/hidden.jpg", b"hidden")
    (takeout / "symlink.jpg").symlink_to(secret)
    (takeout / "linked-album").symlink_to(secret.parent, target_is_directory=True)
    put(phone, "DCIM/symlink.jpg", b"would replace a symlink")
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--apply"])
    assert result.exit_code == 0, result.output
    assert "ambiguous filename" in result.output
    assert "destination is occupied" in result.output
    assert first.read_bytes() == b"first" and second.read_bytes() == b"second"
    assert (takeout / "symlink.jpg").is_symlink()
    assert (takeout / "linked-album").is_symlink()
    assert secret.read_bytes() == b"hidden"


def test_refuses_overlapping_inputs(roots):
    takeout, _ = roots
    phone = takeout / "DCIM"
    phone.mkdir()
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--apply"])
    assert result.exit_code != 0
    assert "separate directories" in result.output


def test_list_stages_without_directories():
    result = CliRunner().invoke(upload_set_cli.main, ["--list"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == list(prep.STAGES.values())
    assert not result.stderr


@pytest.mark.parametrize("value", ["", "0", "7", "1,,2", "1,x"])
def test_rejects_invalid_skip(roots, value):
    takeout, phone = roots
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--skip", value])
    assert result.exit_code == 2
    assert "comma-separated stage numbers" in result.output


def test_skip_early_stages_preserves_files_and_scans_only_needed_media(roots, monkeypatch):
    takeout, phone = roots
    put(takeout, "Photos from 2026/photo.jpg", b"same")
    duplicate = put(takeout, "Album/photo.jpg", b"same")
    sidecar = put(takeout, "Album/photo.jpg.json", b"{}")
    clip = put(takeout, "Motion/photo.MP", b"video")
    jpeg = put(takeout, "Motion/photo.MP.jpg", b"jpeg video")
    digest = prep.digest_file

    def check_digest(path, advance=None):
        assert path in {clip, jpeg}
        return digest(path, advance)

    monkeypatch.setattr(prep, "digest_file", check_digest)
    result = CliRunner().invoke(upload_set_cli.main, [
        str(takeout), str(phone), "--skip", "1, 2,3,5", "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert "Skipping 2. Deduplicate album media" in result.stderr
    assert "Hashing Takeout media" not in result.stderr
    assert duplicate.exists() and sidecar.exists()
    assert not clip.exists() and jpeg.exists()


def test_changed_retained_copy_prevents_deletion(roots):
    takeout, phone = roots
    kept = put(takeout, "Photos from 2026/photo.jpg", b"same")
    duplicate = put(takeout, "Album/photo.jpg", b"same")
    action = next(a for _, actions in prep.plan_changes(takeout, phone) for a in actions if a.path == duplicate)
    kept.write_bytes(b"changed after scanning")
    with pytest.raises(prep.click.ClickException, match="file changed since scan"):
        prep.apply_action(action)
    assert duplicate.read_bytes() == b"same"


def test_failed_android_copy_preserves_takeout(roots, monkeypatch, matching_exif):
    takeout, phone = roots
    target = put(takeout, "Photos from 2026/photo.jpg", b"takeout")
    source = put(phone, "DCIM/photo.jpg", b"phone original")
    action = next(a for _, actions in prep.plan_changes(takeout, phone) for a in actions if a.path == target)

    def partial_copy(source, staged):
        staged.write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(prep.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        prep.apply_action(action)
    assert target.read_bytes() == b"takeout"
    assert source.read_bytes() == b"phone original"
    assert list(target.parent.iterdir()) == [target]


def test_status_precedes_hashing_and_apply(roots, monkeypatch, matching_exif):
    takeout, phone = roots
    put(takeout, "Photos from 2026/photo.jpg", b"takeout")
    put(phone, "DCIM/photo.jpg", b"phone original")
    digest, apply_action = prep.digest_file, prep.apply_action
    messages = []
    console_print = prep.Console.print

    def record_status(console, title, **kwargs):
        messages.append(title)
        return console_print(console, title, **kwargs)

    def checked_digest(path, advance=None):
        assert not path.is_relative_to(phone)
        assert any("Hashing Takeout media" in message for message in messages)
        return digest(path, advance)

    def checked_apply(action):
        assert any("Applying 5. Copy Android originals" in message for message in messages)
        return apply_action(action)

    monkeypatch.setattr(prep.Console, "print", record_status)
    monkeypatch.setattr(prep, "digest_file", checked_digest)
    monkeypatch.setattr(upload_set_cli, "apply_action", checked_apply)
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--apply"])
    assert result.exit_code == 0, result.output
    assert "REPLACE Photos from 2026/photo.jpg" in result.stdout
    assert "Hashing" not in result.stdout
    assert "Scanning Takeout directories" in result.stderr
    assert "\x1b" not in result.stderr


@pytest.mark.parametrize("data,date,reason", [
    (b"small", None, "same size or smaller"),
    (b"x", None, "same size or smaller"),
    (b"larger copy", None, "missing or unreadable EXIF CreateDate"),
    (b"larger copy", ("2026:04:01 12:00:00", "02", "-07:00"), "EXIF CreateDate differs"),
    (b"larger copy", ("2026:04:01 12:00:00", "01", "+01:00"), "EXIF CreateDate differs"),
    (b"larger copy", ("2026:04:01 12:00:01", "01", "-07:00"), "EXIF CreateDate differs"),
])
def test_android_keeps_takeout_when_replacement_rule_fails(roots, monkeypatch, data, date, reason):
    takeout, phone = roots
    target = put(takeout, "photo.jpg", b"small")
    source = put(phone, "photo.jpg", data)

    def dates(paths):
        assert len(data) > 5
        assert paths == [target, source]
        result = {target: ("2026:04:01 12:00:00", "01", "-07:00")}
        if date is not None:
            result[source] = date
        return result

    monkeypatch.setattr(prep, "read_create_dates", dates)
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--skip", "1,2,3,4,6", "--apply"])
    assert result.exit_code == 0, result.output
    assert reason in result.stdout
    assert target.read_bytes() == b"small"


@pytest.mark.parametrize("changed", ["source", "target"])
def test_android_copy_detects_changes_during_staging(roots, monkeypatch, matching_exif, changed):
    takeout, phone = roots
    target = put(takeout, "photo.jpg", b"small")
    source = put(phone, "photo.jpg", b"larger phone copy")
    action = prep.plan_changes(takeout, phone, skip=frozenset({1, 2, 3, 4, 6}))[0][1][0]
    copy = prep.shutil.copy2

    def changed_copy(src, staged):
        copy(src, staged)
        (source if changed == "source" else target).write_bytes(b"changed")

    monkeypatch.setattr(prep.shutil, "copy2", changed_copy)
    with pytest.raises(prep.click.ClickException, match="file changed since scan"):
        prep.apply_action(action)
    assert target.read_bytes() == (b"small" if changed == "source" else b"changed")
    assert list(takeout.iterdir()) == [target]


def test_android_addition_never_hashes_or_overwrites(roots, monkeypatch):
    takeout, phone = roots
    source = put(phone, "new.mp4", b"new video")

    def unexpected(*args):
        pytest.fail("Android additions should not hash files or read EXIF")

    monkeypatch.setattr(prep, "digest_file", unexpected)
    monkeypatch.setattr(prep, "read_create_dates", unexpected)
    action = prep.plan_changes(takeout, phone, skip=frozenset({1, 2, 3, 4, 6}))[0][1][0]
    target = put(takeout, "new.mp4", b"occupied")
    with pytest.raises(FileExistsError):
        prep.apply_action(action)
    assert target.read_bytes() == b"occupied"
    target.unlink()
    prep.apply_action(action)
    assert target.read_bytes() == source.read_bytes() == b"new video"


def test_hash_progress_updates_for_each_chunk(tmp_path):
    data = b"x" * (2 * 1024 * 1024 + 1)
    path = put(tmp_path, "large.mp4", data)
    chunks = []
    assert prep.digest_file(path, chunks.append) == hashlib.sha256(data).hexdigest()
    assert chunks == [1024 * 1024, 1024 * 1024, 1]


@pytest.mark.parametrize("other_date,other_data,removed", [
    (("2026:04:01 12:00:00", "01", "-07:00"), b"larger image", True),
    (("2026:04:01 12:00:00", "02", "-07:00"), b"larger image", False),
    (None, b"larger image", False),
    (("2026:04:01 12:00:00", "01", "-07:00"), b"same!", False),
])
def test_same_name_exif_dedupe(roots, monkeypatch, other_date, other_data, removed):
    takeout, phone = roots
    small = put(takeout, "Photos from 2026/photo.jpg", b"small")
    other = put(takeout, "Album/photo.jpg", other_data)
    dates = {small: ("2026:04:01 12:00:00", "01", "-07:00")}
    if other_date:
        dates[other] = other_date
    monkeypatch.setattr(prep, "read_create_dates", lambda paths: {p: dates[p] for p in paths if p in dates})
    runner = CliRunner()
    args = [str(takeout), str(phone)]
    preview = runner.invoke(upload_set_cli.main, args)
    assert preview.exit_code == 0, preview.output
    assert ("same filename and EXIF CreateDate" in preview.stdout) == removed
    assert small.exists()
    assert preview.stdout.index("Deduplicate album media") < preview.stdout.index("by EXIF date")
    assert preview.stdout.index("by EXIF date") < preview.stdout.index("Remove embedded motion videos")
    applied = runner.invoke(upload_set_cli.main, [*args, "--apply"])
    assert applied.exit_code == 0, applied.output
    assert small.exists() != removed
    assert other.read_bytes() == other_data
    repeated = runner.invoke(upload_set_cli.main, [*args, "--apply"])
    assert repeated.exit_code == 0, repeated.output
    assert "  REMOVE " not in repeated.stdout


def test_read_create_dates_uses_exif_tags(roots, monkeypatch):
    takeout, _ = roots
    first, missing = takeout / "a.jpg", takeout / "b.jpg"

    def read(args, **kwargs):
        assert args == ["exiftool", "-j", "-G1", "-EXIF:CreateDate", "-EXIF:SubSecTimeDigitized",
                        "-EXIF:OffsetTimeDigitized", "-QuickTime:CreateDate", str(first), str(missing)]
        return prep.subprocess.CompletedProcess(args, 0, json.dumps([
            {"SourceFile": str(first), "ExifIFD:CreateDate": "2026:04:01 12:00:00",
             "ExifIFD:SubSecTimeDigitized": "01", "ExifIFD:OffsetTimeDigitized": "-07:00"},
            {"SourceFile": str(missing), "QuickTime:CreateDate": "2026:04:01 12:00:00"},
        ]), "")

    monkeypatch.setattr(prep.subprocess, "run", read)
    assert prep.read_create_dates([first, missing]) == {first: ("2026:04:01 12:00:00", "01", "-07:00")}


def test_android_replaces_mp4_with_matching_quicktime_date(roots, monkeypatch):
    takeout, phone = roots
    target = put(takeout, "Photos from 2026/video.mp4", b"small")
    source = put(phone, "video.mp4", b"larger video")

    def read(args, **kwargs):
        records = [
            {"SourceFile": str(path), "QuickTime:CreateDate": "2026:06:23 18:16:17"}
            for path in (target, source)
        ]
        return prep.subprocess.CompletedProcess(args, 0, json.dumps(records), "")

    monkeypatch.setattr(prep.subprocess, "run", read)
    result = CliRunner().invoke(upload_set_cli.main, [str(takeout), str(phone), "--skip", "1,2,3,4,6", "--apply"])
    assert result.exit_code == 0, result.output
    assert "matching QuickTime CreateDate" in result.stdout
    assert target.read_bytes() == source.read_bytes() == b"larger video"


def test_hash_progress_renders_in_terminal(tmp_path):
    output = StringIO()
    console = prep.Console(file=output, force_terminal=True, width=100)
    path = put(tmp_path, "example.mp4", b"x" * 1024)
    assert prep.hash_files([path], console, "Hashing media") == {path: prep.digest_file(path)}
    assert "Hashing media" in output.getvalue()
    assert "\x1b" in output.getvalue()
