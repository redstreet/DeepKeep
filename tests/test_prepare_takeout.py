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
def roots(tmp_path):
    takeout, phone = (tmp_path / name for name in ("takeout", "phone"))
    takeout.mkdir()
    phone.mkdir()
    return takeout, phone


def inventory(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_four_passes_preview_and_apply(roots):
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

    preview = runner.invoke(prep.main, args)
    assert preview.exit_code == 0, preview.output
    lines = preview.output
    assert lines.index("REMOVE Album/photo.jpg.json") < lines.index("REMOVE Album/nested/photo.jpg")
    assert lines.index("RMDIR Album (") < lines.index("REMOVE Motion album/motion.MP (")
    assert "exact tail match in Photos from 2026/motion.MP.jpg" in lines
    assert lines.index("REMOVE Motion album/motion.MP (") < lines.index("REPLACE Photos from 2026/photo.jpg")
    assert "ADD addition.mp4 (new media" in lines
    assert "KEEP Keep album (album still contains files" in lines
    assert inventory(root) == old_takeout
    assert set(root.rglob("*")) == old_paths
    assert inventory(phone) == old_phone

    result = runner.invoke(prep.main, [*args, "--apply"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1:] == preview.output.splitlines()[1:]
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
    repeat = runner.invoke(prep.main, args)
    assert not any(f"  {verb} " in repeat.output for verb in ("ADD", "REPLACE", "REMOVE", "RMDIR"))


def test_reports_ambiguous_names_and_ignores_symlinks(roots):
    takeout, phone = roots
    first = put(takeout, "Photos from 2026/photo.jpg", b"first")
    second = put(takeout, "Album/photo.jpg", b"second")
    put(phone, "DCIM/photo.jpg", b"original")
    secret = put(phone, "DCIM/hidden.jpg", b"hidden")
    (takeout / "symlink.jpg").symlink_to(secret)
    (takeout / "linked-album").symlink_to(secret.parent, target_is_directory=True)
    put(phone, "DCIM/symlink.jpg", b"would replace a symlink")
    result = CliRunner().invoke(prep.main, [str(takeout), str(phone), "--apply"])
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
    result = CliRunner().invoke(prep.main, [str(takeout), str(phone), "--apply"])
    assert result.exit_code != 0
    assert "separate directories" in result.output


def test_changed_retained_copy_prevents_deletion(roots):
    takeout, phone = roots
    kept = put(takeout, "Photos from 2026/photo.jpg", b"same")
    duplicate = put(takeout, "Album/photo.jpg", b"same")
    action = next(a for _, actions in prep.plan_changes(takeout, phone) for a in actions if a.path == duplicate)
    kept.write_bytes(b"changed after scanning")
    with pytest.raises(prep.click.ClickException, match="file changed since scan"):
        prep.apply_action(action)
    assert duplicate.read_bytes() == b"same"


def test_failed_android_copy_preserves_takeout(roots, monkeypatch):
    takeout, phone = roots
    target = put(takeout, "Photos from 2026/photo.jpg", b"takeout")
    source = put(phone, "DCIM/photo.jpg", b"phone")
    action = next(a for _, actions in prep.plan_changes(takeout, phone) for a in actions if a.path == target)

    def partial_copy(source, staged):
        staged.write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(prep.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        prep.apply_action(action)
    assert target.read_bytes() == b"takeout"
    assert source.read_bytes() == b"phone"
    assert list(target.parent.iterdir()) == [target]
