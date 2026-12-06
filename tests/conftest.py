"""Fixtures for CLI tests using real encryption and a temporary local backend."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def local_archive(tmp_path, monkeypatch):
    if os.name != "posix" or not all(shutil.which(tool) for tool in ("age", "age-plugin-batchpass")):
        pytest.skip("encrypted local CLI tests require POSIX, age, and age-plugin-batchpass")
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

    def run(*args, command=None):
        if command is None:
            command = [sys.executable, str(ROOT / "deepkeep.py")]
        return subprocess.run(
            [*command, "--config", str(config), *map(str, args)],
            cwd=tmp_path, text=True, capture_output=True, check=False, timeout=120,
        )

    return run, source, backend, catalog
