import logging
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import anyio
import click
import yaml
from pydantic import ValidationError

from . import runner
from .config import RunConfig
from .scenarios import SCENARIOS

opt_config = click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Run configuration YAML.",
)


def _load(path: Path) -> RunConfig:
    try:
        return RunConfig.load(path)
    except (ValidationError, yaml.YAMLError) as e:
        raise click.ClickException(f"invalid configuration {path}:\n{e}") from e


def _run(func: Callable[..., Coroutine[Any, Any, int]], *args: Any) -> None:
    try:
        code = anyio.run(func, *args)
    except BaseExceptionGroup as group:
        # Task groups wrap errors; show the underlying ones rather than a group traceback.
        leaves = runner.leaf_errors(group)
        for leaf in leaves:
            if not isinstance(leaf, click.ClickException):
                logging.getLogger(__name__).error("run failed", exc_info=leaf)
        raise click.ClickException("; ".join(str(leaf) for leaf in leaves)) from None
    sys.exit(code)


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Log debug messages.")
def overdrive(verbose: bool) -> None:
    """Scale and performance tests for Jumpstarter clusters."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )


@overdrive.command("list-scenarios")
def list_scenarios() -> None:
    """List the available scenarios."""
    for name, scenario in SCENARIOS.items():
        click.echo(f"{name}: {scenario.description}")


@overdrive.command()
@opt_config
@click.option("--include", multiple=True, help="Run only this scenario (repeatable).")
@click.option("--exclude", multiple=True, help="Skip this scenario (repeatable).")
def run(config_path: Path, include: tuple[str, ...], exclude: tuple[str, ...]) -> None:
    """Run the configured scenarios."""
    _run(runner.run, _load(config_path), include, exclude)


@overdrive.command()
@opt_config
@click.option("--run-id", required=True, help="The run to clean up, as printed by `run`.")
def cleanup(config_path: Path, run_id: str) -> None:
    """Remove processes and cluster objects left by an interrupted run."""
    _run(runner.cleanup, _load(config_path), run_id)
