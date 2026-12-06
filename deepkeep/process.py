"""Subprocess execution and diagnostics."""

from __future__ import annotations

import shlex
import shutil
import subprocess

from .common import DeepKeepError


def run(
    args: list[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            text=True,
            input=input_text,
            capture_output=True,
            check=check,
            env=env,
            pass_fds=pass_fds,
        )
    except subprocess.CalledProcessError as exc:
        raise DeepKeepError(format_subprocess_error(exc)) from exc


def format_subprocess_error(exc: subprocess.CalledProcessError) -> str:
    lines = [
        f"command failed with exit code {exc.returncode}",
        f"command: {shlex.join(str(part) for part in exc.cmd)}",
    ]
    stdout = (exc.stdout or "").strip()
    stderr = (exc.stderr or "").strip()
    if stdout:
        lines.append("stdout:")
        lines.append(stdout)
    if stderr:
        lines.append("stderr:")
        lines.append(stderr)
    return "\n".join(lines)


def require_tool(name: str) -> None:
    if shutil.which(name):
        return
    raise DeepKeepError(f"required executable not found on PATH: {name}")
