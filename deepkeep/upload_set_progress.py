"""Terminal progress for upload set preparation."""

from __future__ import annotations

from contextlib import contextmanager
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)


@contextmanager
def stage(console: Console | None, title: str, total: int | None = None, *, bytes_total: bool = False):
    if console is not None:
        console.print(title, markup=False, highlight=False)
    if console is None or not console.is_terminal:
        yield lambda amount=0, detail=None: None
        return
    counter = DownloadColumn(binary_units=True) if bytes_total else MofNCompleteColumn()
    columns = (BarColumn(), counter) if total is not None else (SpinnerColumn(),)
    with Progress(
        *columns, TimeElapsedColumn(), TextColumn("{task.fields[detail]}", markup=False),
        console=console, transient=True, redirect_stdout=False, redirect_stderr=False,
    ) as progress:
        task = progress.add_task(title, total=total, detail=title)

        def update(amount: int = 0, detail: str | None = None) -> None:
            fields = {} if detail is None else {"detail": detail}
            progress.update(task, advance=amount, **fields)

        yield update
