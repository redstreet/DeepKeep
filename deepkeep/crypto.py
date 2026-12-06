"""Crypto operations."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .common import DeepKeepError
from .process import require_tool, run


def load_passphrase(config: dict[str, object]) -> str:
    require_tool("pass")
    entry = str(config["age_pass_entry"])
    proc = run(["pass", "show", entry])
    value = proc.stdout.splitlines()[0].strip() if proc.stdout else ""
    if not value:
        raise DeepKeepError(f"pass entry is empty: {entry}")
    return value


def run_age_with_batchpass(args: list[str], passphrase: str) -> subprocess.CompletedProcess[str]:
    require_tool("age")
    require_tool("age-plugin-batchpass")
    rfd, wfd = os.pipe()
    try:
        os.write(wfd, f"{passphrase}\n".encode())
        os.close(wfd)
        env = os.environ.copy()
        env["AGE_PASSPHRASE_FD"] = str(rfd)
        return run(args, check=False, env=env, pass_fds=(rfd,))
    finally:
        try:
            os.close(rfd)
        except OSError:
            pass


def encrypt_file(src: Path, dest: Path, config: dict[str, object]) -> None:
    passphrase = load_passphrase(config)
    proc = run_age_with_batchpass(["age", "--encrypt", "-j", "batchpass", "-o", str(dest), str(src)], passphrase)
    if proc.returncode != 0:
        raise DeepKeepError(proc.stderr.strip() or "age encryption failed")


def decrypt_file(src: Path, dest: Path, config: dict[str, object]) -> None:
    passphrase = load_passphrase(config)
    proc = run_age_with_batchpass(["age", "--decrypt", "-j", "batchpass", "-o", str(dest), str(src)], passphrase)
    if proc.returncode != 0:
        raise DeepKeepError(proc.stderr.strip() or "age decryption failed")
