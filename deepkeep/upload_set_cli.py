"""Upload set preparation command line interface."""

from __future__ import annotations

import click
from pathlib import Path
from rich.console import Console

from .upload_set import STAGES, apply_action, photos_root, plan_changes
from .upload_set_progress import stage


def list_stages(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        for title in STAGES.values():
            click.echo(title)
        ctx.exit()


def parse_skip(_ctx: click.Context, param: click.Parameter, value: str | None) -> frozenset[int]:
    if value is None:
        return frozenset()
    parts = [part.strip() for part in value.split(",")]
    if any(part not in {str(number) for number in STAGES} for part in parts):
        raise click.BadParameter("use comma-separated stage numbers from 1 to 6 (see --list)", param=param)
    return frozenset(map(int, parts))


@click.command()
@click.option("--list", is_flag=True, is_eager=True, expose_value=False, callback=list_stages,
              help="List stages and exit.")
@click.option("--skip", callback=parse_skip, metavar="STAGES", help="Skip comma-separated stages, e.g. 1,2.")
@click.argument("takeout", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("android", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--apply", is_flag=True, help="Make the planned changes in Takeout. The default is a preview.")
def main(takeout: Path, android: Path, apply: bool, skip: frozenset[int]) -> None:
    """Prepare TAKEOUT in place using originals from ANDROID."""
    takeout, android = takeout.resolve(), android.resolve()
    if takeout.is_relative_to(android) or android.is_relative_to(takeout):
        raise click.ClickException("Takeout and Android must be separate directories")
    root = photos_root(takeout)
    console = Console(stderr=True)
    try:
        if apply:
            click.echo(f"Applying changes to {root}")
        else:
            click.echo(f"{click.style('Preview only', fg='yellow')} for {root}")
        for number in sorted(skip):
            click.echo(f"Skipping {STAGES[number]}", err=True)
        if skip == STAGES.keys():
            return
        for title, actions in plan_changes(root, android, console, skip=skip):
            click.echo(f"\n{title}")
            for action in actions:
                click.echo(f"  {action.verb} {action.path.relative_to(root)} ({action.reason})")
            changes = [action for action in actions if action.verb not in {"KEEP", "SKIP"}]
            if apply and changes:
                with stage(console, f"Applying {title}...", len(changes)) as update:
                    for action in changes:
                        update(detail=f"{action.verb} {action.path.relative_to(root)}")
                        try:
                            apply_action(action)
                        except OSError as exc:
                            raise click.ClickException(f"{action.verb} {action.path}: {exc}") from exc
                        update(1)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc
