"""Shared errors and UTC timestamps."""

from __future__ import annotations

from datetime import UTC, datetime

ISO = "%Y-%m-%dT%H:%M:%SZ"


class DeepKeepError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).strftime(ISO)


def parse_utc(value: str) -> datetime:
    return datetime.strptime(value, ISO).replace(tzinfo=UTC)


def wrap_error(summary: str, exc: Exception) -> DeepKeepError:
    details = str(exc).strip()
    if not details:
        return DeepKeepError(summary)
    return DeepKeepError(f"{summary}\n{details}")


def error_note(exc: Exception) -> str:
    message = str(exc).strip()
    return message.splitlines()[0] if message else "backup failed"
