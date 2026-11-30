import json
import logging
import os
import platform
import re
import resource
import secrets
import shutil
import signal
import tempfile
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import click
import yaml
from anyio import CancelScope, create_task_group, get_cancelled_exc_class, open_signal_receiver
from kubernetes_asyncio.client import CoreV1Api

from .cluster import RUN_LABEL, Ledger, open_kube, stop_orphan
from .config import Load, RunConfig
from .context import StepContext
from .monitoring import Monitor, unavailable
from .observer import OBSERVATION_METHOD, Observer
from .recorder import Recorder, summarize
from .report import scenario_rows, write_report
from .scenarios import SCENARIOS, Scenario

logger = logging.getLogger(__name__)


class RunError(click.ClickException):
    pass


def select_scenarios(
    config: RunConfig, include: tuple[str, ...], exclude: tuple[str, ...]
) -> list[tuple[Scenario, list[Load]]]:
    """Validate the selected scenarios' loads and expand them into steps, before anything touches the cluster."""
    for name in (*config.scenarios, *include, *exclude):
        if name not in SCENARIOS:
            raise RunError(f"unknown scenario {name!r}; known: {', '.join(SCENARIOS)}")
    names = [n for n in config.scenarios if (not include or n in include) and n not in exclude]
    if not names:
        raise RunError("no scenarios selected")
    selected = []
    for name in names:
        scenario = SCENARIOS[name]()
        try:
            load = scenario.load_model.model_validate(config.scenarios[name].load)
        except ValueError as e:
            raise RunError(f"scenario {name}: {e}") from e
        selected.append((scenario, load.steps()))
    return selected


def dimensions(step: Load) -> dict[str, Any]:
    timing = set(Load.model_fields)
    return {k: v for k, v in step.model_dump().items() if k not in timing}


def _usage() -> dict[str, float]:
    own, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return {
        "cpu_seconds": own.ru_utime + own.ru_stime,
        "max_rss_mib": round(own.ru_maxrss / 1024, 1),
        "children_cpu_seconds": children.ru_utime + children.ru_stime,
    }


def _versions() -> dict[str, str]:
    result = {"python": platform.python_version()}
    for package in ("jumpstarter", "jumpstarter-overdrive"):
        try:
            result[package] = version(package)
        except PackageNotFoundError:
            result[package] = "unknown"
    return result


def leaf_errors(error: BaseException) -> list[BaseException]:
    """The underlying errors of an exception, unwrapping the groups task groups raise."""
    if isinstance(error, BaseExceptionGroup):
        return [leaf for e in error.exceptions for leaf in leaf_errors(e)]
    return [error]


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n")


async def run_repetition(
    scenario: Scenario,
    ctx: StepContext,
    step: Load,
    step_index: int,
    repetition: int,
    rep_dir: Path,
    monitor: Monitor | None = None,
) -> dict[str, Any]:
    """Setup, measure and clean up one repetition. The summary is written even if this fails or is cancelled."""
    usage_before = _usage()
    status, error, cleanup_errors = "complete", None, []
    try:
        await scenario.setup(ctx, step)
        await scenario.run_step(ctx, step)
    except BaseException as e:
        if isinstance(e, get_cancelled_exc_class()):
            status = "interrupted"
        else:
            status, error = "failed", "; ".join(f"{type(leaf).__name__}: {leaf}" for leaf in leaf_errors(e))
        raise
    finally:
        with CancelScope(shield=True):
            cleanup_errors = await scenario.cleanup(ctx)
            ctx.recorder.close()
            usage_after = _usage()
            metrics = (
                await monitor.collect(ctx.window, rep_dir, wait=status == "complete")
                if monitor
                else {
                    "resource_metrics": unavailable("monitoring is not configured"),
                    "controller_metrics": unavailable("controller_metrics is not configured"),
                }
            )
            summary = {
                "run_id": ctx.run_id,
                "scenario": scenario.name,
                "step": step_index,
                "repetition": repetition,
                "status": status,
                "error": error,
                "load": step.model_dump(),
                "mock_exporter_runtime": ctx.mock_exporter_runtime,
                "observation_method": OBSERVATION_METHOD,
                "watch_gaps": ctx.observer.gaps,
                **summarize(
                    ctx.recorder.records,
                    scenario.metrics,
                    ctx.measured_seconds,
                    setup_metrics=scenario.setup_metrics,
                    totals=scenario.totals,
                ),
                "exporters_lost_during_measurement": ctx.exporters_lost_during_measurement(),
                "cleanup_errors": cleanup_errors,
                "runner": {k: round(usage_after[k] - usage_before[k], 2) for k in usage_after if k != "max_rss_mib"}
                | {"max_rss_mib": usage_after["max_rss_mib"]},
                "operations_file": ctx.recorder.path.name,
                **metrics,
            }
            _write_json(rep_dir / "summary.json", summary)
    if cleanup_errors:
        raise RunError(f"cleanup failed for {ctx.pool}: {'; '.join(cleanup_errors)}")
    return summary


def print_plan(run_id: str, config: RunConfig, selected: list[tuple[Scenario, list[Load]]]) -> None:
    click.echo(f"Run {run_id} against context {config.cluster.context}, namespace {config.cluster.namespace}")
    for scenario, steps in selected:
        timing = steps[0]
        click.echo(
            f"  {scenario.name}: {len(steps)} step(s) x {timing.repetitions} repetition(s), "
            f"warmup {timing.warmup:g}s, measure {timing.duration:g}s, operation timeout {timing.operation_timeout:g}s"
        )
        for i, step in enumerate(steps, 1):
            click.echo(f"    step {i}: {', '.join(f'{k}={v}' for k, v in dimensions(step).items())}")


def print_table(summaries: list[dict[str, Any]]) -> None:
    for name in dict.fromkeys(s["scenario"] for s in summaries):
        header, rows = scenario_rows([s for s in summaries if s["scenario"] == name])
        lines = [header, *rows]
        widths = [max(len(line[i]) for line in lines) for i in range(len(header))]
        click.echo(f"\n{name}")
        for line in lines:
            click.echo("  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)))


async def run(config: RunConfig, include: tuple[str, ...] = (), exclude: tuple[str, ...] = ()) -> int:
    selected = select_scenarios(config, include, exclude)
    if config.monitoring and config.monitoring.token_env and config.monitoring.token_env not in os.environ:
        raise RunError(f"monitoring.token_env names {config.monitoring.token_env}, which is not set")
    run_id = f"ovd-{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    out = config.output / run_id
    out.mkdir(parents=True)
    with (out / "config.yaml").open("w") as f:
        yaml.safe_dump(config.model_dump(mode="json"), f, sort_keys=False)
    ledger = Ledger(out / "owned.jsonl")
    # Exporter configs hold tokens, so they live in a private directory outside the artifacts.
    workdir = Path(tempfile.mkdtemp(prefix=f"overdrive-{run_id}-"))
    ledger.add({"kind": "workdir", "path": str(workdir)})
    print_plan(run_id, config, selected)

    summaries: list[dict[str, Any]] = []
    index: list[dict[str, Any]] = []
    started = datetime.now(UTC).isoformat()
    status = "complete"
    async with open_kube(config.cluster) as kube:
        monitor = Monitor(config, CoreV1Api(kube.api.api_client))
        if missing := await kube.missing_permissions(monitor.permissions()):
            raise RunError(f"missing permissions in namespace {config.cluster.namespace}: {', '.join(missing)}")
        if policies := await kube.access_policies():
            raise RunError(
                f"namespace {config.cluster.namespace} has exporter access policies ({', '.join(policies)}); "
                "the controller would deny the test clients, so leases would fail. Use a namespace without them."
            )
        observer = Observer(kube.api, config.cluster.namespace, f"{RUN_LABEL}={run_id}")
        try:
            async with create_task_group() as tg:
                await tg.start(observer.run)
                await tg.start(monitor.run)
                with CancelScope() as work:
                    tg.start_soon(_cancel_on_signal, work)
                    for scenario, steps in selected:
                        for step_index, step in enumerate(steps, 1):
                            step_dir = out / "scenarios" / scenario.name / f"step-{step_index:03d}"
                            step_dir.mkdir(parents=True)
                            _write_json(step_dir / "load.json", step.model_dump())
                            for repetition in range(1, step.repetitions + 1):
                                rep_dir = step_dir / f"repetition-{repetition:03d}"
                                rep_dir.mkdir()
                                ctx = StepContext(
                                    run_id=run_id,
                                    pool=f"{run_id}-s{step_index:03d}-r{repetition:03d}",
                                    kube=kube,
                                    observer=observer,
                                    ledger=ledger,
                                    workdir=workdir,
                                    step=step,
                                    recorder=Recorder(rep_dir / "operations.jsonl"),
                                    mock_exporters=config.mock_exporters,
                                )
                                click.echo(f"{scenario.name} step {step_index} repetition {repetition}...")
                                summary = await run_repetition(
                                    scenario, ctx, step, step_index, repetition, rep_dir, monitor
                                )
                                summaries.append(summary)
                                index.append({"summary": str((rep_dir / "summary.json").relative_to(out))})
                if work.cancelled_caught:
                    status = "interrupted"
                tg.cancel_scope.cancel()
        except BaseException:
            status = "failed" if status == "complete" else status
            raise
        finally:
            with CancelScope(shield=True):
                leftovers = await kube.delete_matching(f"{RUN_LABEL}={run_id}")
                run_summary = {
                    "run_id": run_id,
                    "status": status,
                    "started_utc": started,
                    "finished_utc": datetime.now(UTC).isoformat(),
                    "versions": _versions(),
                    "repetitions": index,
                    "cleanup_errors": leftovers,
                }
                _write_json(out / "summary.json", run_summary)
                write_report(out, run_summary)
    print_table(summaries)
    click.echo(f"\nResults: {out}\nReport: {out / 'report.md'}\nExporter logs: {workdir}")
    if leftovers:
        raise RunError(f"cleanup failed: {'; '.join(leftovers)}")
    return 130 if status == "interrupted" else 0


async def _cancel_on_signal(scope: CancelScope) -> None:
    with open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        async for _ in signals:
            if scope.cancel_called:
                click.echo("Interrupted again; exiting without cleanup. Use `cleanup --run-id`.", err=True)
                os._exit(130)
            click.echo("Interrupted; stopping new work and cleaning up (interrupt again to force).", err=True)
            scope.cancel()


async def cleanup(config: RunConfig, run_id: str) -> int:
    """Remove what a crashed run left: its processes, private directory, and labeled cluster objects."""
    if not re.fullmatch(r"ovd-[0-9a-z-]+", run_id):
        raise RunError(f"invalid run id {run_id!r}")
    failures = []
    for entry in Ledger(config.output / run_id / "owned.jsonl").entries():
        if entry["kind"] == "process" and not await stop_orphan(entry["pid"], entry["marker"]):
            failures.append(f"process {entry['pid']} would not exit")
        elif entry["kind"] == "workdir":
            shutil.rmtree(entry["path"], ignore_errors=True)
    async with open_kube(config.cluster) as kube:
        failures += await kube.delete_matching(f"{RUN_LABEL}={run_id}")
    for failure in failures:
        click.echo(f"cleanup: {failure}", err=True)
    return 1 if failures else 0
