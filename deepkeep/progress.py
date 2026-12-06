"""DeepKeep terminal progress."""

from __future__ import annotations

import time
from contextlib import contextmanager
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)


console = Console()


class PackProgress:
    def __init__(self, pack_label: str, *, compact_backup: bool = False) -> None:
        self.pack_label = pack_label
        self.compact_backup = compact_backup
        self.live_enabled = console.is_terminal
        self.backup_stage_durations: dict[str, str] = {}

    def _finish(self, stage: str, started_at: float, ok: bool = True) -> None:
        duration = self._format_duration(time.monotonic() - started_at)
        if self.compact_backup and ok and stage in {"build", "encrypt", "upload"}:
            self.backup_stage_durations[stage] = duration
            if stage == "upload":
                console.print(
                    f"pack {self.pack_label:<8} "
                    f"b {self.backup_stage_durations.get('build', '--:--')} "
                    f"e {self.backup_stage_durations.get('encrypt', '--:--')} "
                    f"u {self.backup_stage_durations.get('upload', '--:--')}"
                )
            return
        outcome = "finished" if ok else "failed"
        console.print(f"pack {self.pack_label:<8} {stage:<9} {outcome:<8} {duration}")

    def _format_duration(self, seconds: float) -> str:
        total = int(seconds)
        minutes, secs = divmod(total, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def build(self, total_bytes: int):
        if not self.live_enabled:
            return _NullBarProgress(self, "build")
        progress = Progress(
            TextColumn(f"pack {self.pack_label}"),
            TextColumn("building"),
            BarColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=True,
        )
        task_id = progress.add_task("building", total=max(total_bytes, 1), completed=0)
        return _BarProgress(self, "build", progress, task_id)

    def restore(self, total_bytes: int):
        if not self.live_enabled:
            return _NullBarProgress(self, "restore")
        progress = Progress(
            TextColumn(f"pack {self.pack_label}"),
            TextColumn("restoring"),
            BarColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            console=console,
            transient=True,
        )
        task_id = progress.add_task("restoring", total=max(total_bytes, 1), completed=0)
        return _BarProgress(self, "restore", progress, task_id)

    @contextmanager
    def stage(self, stage: str):
        started_at = time.monotonic()
        if self.live_enabled:
            progress = Progress(
                SpinnerColumn(),
                TextColumn(f"pack {self.pack_label}"),
                TextColumn(stage),
                TimeElapsedColumn(),
                console=console,
                transient=True,
            )
            task_id = progress.add_task(stage, total=None)
            with progress:
                try:
                    yield
                except Exception:
                    self._finish(stage, started_at, ok=False)
                    raise
        else:
            try:
                yield
            except Exception:
                self._finish(stage, started_at, ok=False)
                raise
        self._finish(stage, started_at, ok=True)


class _NullBarProgress:
    def __init__(self, owner: PackProgress, stage: str) -> None:
        self.owner = owner
        self.stage = stage
        self.started_at = 0.0

    def __enter__(self):
        self.started_at = time.monotonic()
        return self

    def advance(self, amount: int) -> None:
        return

    def __exit__(self, exc_type, exc, tb):
        self.owner._finish(self.stage, self.started_at, ok=exc is None)
        return False


class _BarProgress:
    def __init__(self, owner: PackProgress, stage: str, progress: Progress, task_id: int) -> None:
        self.owner = owner
        self.stage = stage
        self.progress = progress
        self.task_id = task_id
        self.started_at = 0.0

    def __enter__(self):
        self.started_at = time.monotonic()
        self.progress.start()
        return self

    def advance(self, amount: int) -> None:
        self.progress.advance(self.task_id, amount)

    def __exit__(self, exc_type, exc, tb):
        self.progress.stop()
        self.owner._finish(self.stage, self.started_at, ok=exc is None)
        return False


class ScanProgress:
    def __init__(self, total_bytes: int, phase: str = "source scan") -> None:
        self.total_bytes = total_bytes
        self.phase = phase
        self.live_enabled = console.is_terminal
        self.progress = None
        self.task_id = None

    def __enter__(self):
        if self.live_enabled:
            self.progress = Progress(
                TextColumn("overall"),
                TextColumn(self.phase),
                BarColumn(),
                TaskProgressColumn(),
                TimeElapsedColumn(),
                console=console,
                transient=True,
            )
            self.task_id = self.progress.add_task(self.phase, total=max(self.total_bytes, 1), completed=0)
            self.progress.start()
        return self

    def advance(self, amount: int) -> None:
        if self.progress is not None and self.task_id is not None:
            self.progress.advance(self.task_id, amount)

    def suspend(self) -> None:
        if self.progress is not None:
            self.progress.stop()

    def resume(self) -> None:
        if self.progress is not None:
            self.progress.start()

    def __exit__(self, exc_type, exc, tb):
        if self.progress is not None:
            self.progress.stop()
        return False


@contextmanager
def spinner_phase(message: str):
    console.print(message)
    if not console.is_terminal:
        yield
        return
    progress = Progress(
        SpinnerColumn(),
        TextColumn(message),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )
    progress.add_task(message, total=None)
    with progress:
        yield


def format_duration(seconds: float) -> str:
    total = int(seconds)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
