"""Exercise real CLI processes across the modularization boundary."""

import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "e22cedb25c5505bfce8f5c16f646ccddbcbfa71b"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    if os.name != "posix" or not all(shutil.which(tool) for tool in ("age", "age-plugin-batchpass", "git")):
        pytest.skip("local upgrade test requires POSIX, git, age, and age-plugin-batchpass")
    baseline = subprocess.run(
        ["git", "show", f"{BASELINE}:deepkeep.py"], cwd=ROOT, capture_output=True, check=False
    )
    if baseline.returncode:
        pytest.skip("pre-refactor commit is unavailable in this checkout")
    old = tmp_path / "old-deepkeep.py"
    old.write_bytes(baseline.stdout)
    tools = tmp_path / "bin"
    tools.mkdir()
    password = tools / "pass"
    password.write_text("#!/bin/sh\nprintf '%s\\n' 'local-upgrade-test-only'\n")
    password.chmod(0o700)
    # Any accidental invocation of AWS must fail locally.
    aws = tools / "aws"
    aws.write_text("#!/bin/sh\nexit 99\n")
    aws.chmod(0o700)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    source = tmp_path / "source"
    source.mkdir()
    backend = tmp_path / "backend"
    catalog = tmp_path / "catalog.sqlite"
    config = tmp_path / "deepkeep.yaml"
    config.write_text(yaml.safe_dump({
        "backend": {"type": "local", "root": str(backend)},
        "catalog_path": str(catalog),
        "work_root": str(tmp_path / "work"),
        "pack_size_mb": 1,
        "age_pass_entry": "test",
    }))

    def invoke(*args, legacy=False, interrupted=False):
        launcher = old if legacy else ROOT / "deepkeep.py"
        command = [sys.executable, str(launcher)]
        if interrupted:
            command = [
                sys.executable, "-c",
                "import runpy, sys\n"
                "ns = runpy.run_path(sys.argv.pop(1))\n"
                "def fail(self, key, path):\n"
                "    raise OSError('simulated interrupted upload')\n"
                "ns['LocalBackend'].put_object = fail\n"
                "ns['cli']()\n",
                str(launcher),
            ]
        result = subprocess.run(
            [*command, "--config", str(config), *map(str, args)],
            cwd=tmp_path, text=True, capture_output=True, check=False, timeout=120,
        )
        if interrupted:
            assert result.returncode != 0 and "simulated interrupted upload" in result.stdout + result.stderr
        else:
            assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    return invoke, source, backend, catalog


def inventory(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_backup_upgrade_extension_and_rebuild(archive, tmp_path):
    invoke, source, backend, catalog = archive
    (source / "plain.txt").write_bytes(b"original")
    (source / "motion.MP").write_bytes(b"clip")
    (source / "motion.MP.json").write_bytes(b'{"clip":true}')
    (source / "motion.MP.jpg").write_bytes(b"jpeg clip")
    expected = inventory(source)
    invoke("backup", source, legacy=True)
    packs = {path: path.read_bytes() for path in backend.rglob("pack-*.age")}
    assert packs and all(data.startswith(b"age-encryption.org/v1\n") for data in packs.values())
    before = inventory(backend), catalog.read_bytes()
    invoke("backup", "--dry-run", source)
    assert (inventory(backend), catalog.read_bytes()) == before
    old_run, started_at = next(
        line.split("\t")[1:3] for line in invoke("catalog", "runs", "--plaintext").splitlines()
        if line.startswith("RUN\t")
    )
    # Catalog history orders runs by second-resolution UTC timestamps.
    started = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    time.sleep(max(0, started.timestamp() + 1 - time.time()))
    (source / "plain.txt").write_bytes(b"updated")
    (source / "new.txt").write_bytes(b"added")
    invoke("backup", source)
    assert all(path.read_bytes() == data for path, data in packs.items())
    invoke("verify-catalog")
    for path in backend.rglob("pack-*.age"):
        invoke("verify-pack", path.name.removeprefix("pack-").removesuffix(".tar.age"))
    invoke("restore", "--all", "--as-of-run", old_run, "--dest", tmp_path / "historical")
    assert inventory(tmp_path / "historical") == expected
    invoke("restore", "--all", "--dest", tmp_path / "latest")
    assert inventory(tmp_path / "latest") == inventory(source)
    invoke("restore", "--all", "--dest", tmp_path / "rollback", legacy=True)
    assert inventory(tmp_path / "rollback") == inventory(source)

    catalog.rename(tmp_path / "saved-catalog.sqlite.gz")
    with catalog.open("wb") as output:
        subprocess.run(
            ["age", "--decrypt", "-j", "batchpass", str(backend / "catalog/latest.sqlite.gz.age")],
            env={**os.environ, "AGE_PASSPHRASE": "local-upgrade-test-only"},
            stdout=output, stderr=subprocess.PIPE, check=True, timeout=120,
        )
    invoke("verify-catalog")
    invoke("restore", "--all", "--dest", tmp_path / "from-snapshot")
    assert inventory(tmp_path / "from-snapshot") == inventory(source)
    catalog.rename(tmp_path / "recovered-catalog.sqlite.gz")
    invoke("rebuild-catalog")
    invoke("restore", "--dest", tmp_path / "rebuilt", "motion")
    assert inventory(tmp_path / "rebuilt") == {p: data for p, data in expected.items() if p.name.startswith("motion")}


def test_resume_pre_refactor_staged_pack(archive, tmp_path):
    invoke, source, backend, _ = archive
    (source / "file.txt").write_bytes(b"resume across the upgrade")
    invoke("backup", source, legacy=True, interrupted=True)
    staged, = (tmp_path / "work").rglob("pack.tar.age")
    encrypted = staged.read_bytes()
    invoke("backup", source)
    pack, = backend.rglob("pack-*.age")
    assert pack.read_bytes() == encrypted
    invoke("verify-catalog")
    invoke("restore", "--all", "--dest", tmp_path / "resumed")
    assert inventory(tmp_path / "resumed") == inventory(source)


@pytest.mark.parametrize("launcher", ["prepare_upload_set.py", "prepare_takeout.py"])
def test_upload_set_launcher_preview_and_apply(tmp_path, launcher):
    takeout = tmp_path / "Takeout"
    takeout.mkdir()
    phone = tmp_path / "phone"
    phone.mkdir()
    video = takeout / "motion.MP"
    video.write_bytes(b"clip")
    jpeg = takeout / "motion.MP.jpg"
    jpeg.write_bytes(b"jpeg clip")
    (phone / "new.jpg").write_bytes(b"new")
    command = [sys.executable, str(ROOT / launcher), str(takeout), str(phone)]
    preview = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True, check=True)
    assert "REMOVE motion.MP" in preview.stdout
    assert video.read_bytes() == b"clip"
    assert not (takeout / "new.jpg").exists()
    subprocess.run([*command, "--apply"], cwd=tmp_path, capture_output=True, check=True)
    assert inventory(takeout) == {Path(jpeg.name): b"jpeg clip", Path("new.jpg"): b"new"}
    assert inventory(phone) == {Path("new.jpg"): b"new"}
