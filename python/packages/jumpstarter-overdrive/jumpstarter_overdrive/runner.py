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
import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
import yaml
from anyio import TASK_STATUS_IGNORED, CancelScope, create_task_group, get_cancelled_exc_class, open_signal_receiver
from anyio.abc import TaskStatus
from kubernetes_asyncio.client import CoreV1Api
from kubernetes_asyncio.client.exceptions import ApiException

from .cluster import RUN_LABEL, Kube, Ledger, open_kube, stop_orphan
from .cluster_info import REQUEST_TIMEOUT
from .cluster_info import describe as describe_cluster
from .config import Load, RunConfig
from .context import StepContext
from .monitoring import Monitor, unavailable
from .observer import OBSERVATION_METHOD, Observer
from .recorder import Recorder, summarize
from .report import scenario_rows, write_report
from .scenarios import SCENARIOS, Scenario

logger = logging.getLogger(__name__)

# Quota resources counting what a run creates, from Scenario.objects; each client and exporter has a credential Secret.
_QUOTA_RESOURCES = {
    "count/clients.jumpstarter.dev": ("clients",),
    "count/exporters.jumpstarter.dev": ("exporters",),
    "count/leases.jumpstarter.dev": ("leases",),
    "count/secrets": ("clients", "exporters"),
}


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


def _describe(error: BaseException) -> str:
    return "; ".join(f"{type(leaf).__name__}: {leaf}" for leaf in leaf_errors(error))


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n")


def repetition_prefix(scenario_dir: Path, step_index: int, repetition: int, steps: int) -> Path:
    """The path prefix of a repetition's files, like `<scenario>/s01-r1`; steps are padded so files sort."""
    return scenario_dir / f"s{step_index:0{max(2, len(str(steps)))}d}-r{repetition}"


def artifact_path(prefix: Path, name: str) -> Path:
    """A repetition's file, like `s01-r1.summary.json`, next to the others."""
    return prefix.with_name(f"{prefix.name}.{name}")


async def run_repetition(
    scenario: Scenario,
    ctx: StepContext,
    step: Load,
    step_index: int,
    repetition: int,
    prefix: Path,
    monitor: Monitor | None = None,
) -> dict[str, Any]:
    """Setup, measure and clean up one repetition. The summary is written even if this fails or is cancelled."""
    usage_before = _usage()
    watch_before = ctx.observer.watch_stats()
    status, error, cleanup_errors = "complete", None, []
    try:
        await scenario.setup(ctx, step)
        await scenario.run_step(ctx, step)
    except BaseException as e:
        if isinstance(e, get_cancelled_exc_class()):
            status = "interrupted"
        else:
            status, error = "failed", _describe(e)
        raise
    finally:
        with CancelScope(shield=True):
            # Before cleanup, so that the sample closing the window sees idle time, not cleanup load.
            if monitor and status == "complete":
                await monitor.wait_for_samples(ctx.window)
            # Samples after this measure teardown, not the window; collect excludes them and reports
            # the uncovered tail, so an interrupted repetition stays prompt instead of waiting.
            cleanup_started = time.time()
            try:
                cleanup_errors = await scenario.cleanup(ctx)
            except Exception as e:  # noqa: BLE001 - reported like any cleanup failure, once the summary is written
                cleanup_errors = [_describe(e)]
            ctx.recorder.close()
            usage_after = _usage()
            metrics = (
                await monitor.collect(
                    ctx.window, artifact_path(prefix, "metrics.jsonl"), cleanup_started=cleanup_started
                )
                if monitor
                else {
                    "resource_metrics": unavailable("monitoring is not configured"),
                    "controller_metrics": unavailable("controller_metrics is not configured"),
                }
            )
            summary: dict[str, Any] = {
                "run_id": ctx.run_id,
                "scenario": scenario.name,
                "step": step_index,
                "repetition": repetition,
                "status": status,
                "error": error,
                "load": step.model_dump(),
                "mock_exporter_runtime": ctx.mock_exporter_runtime,
                "observation_method": OBSERVATION_METHOD,
            }
            # Guarded so that summary.json is still written, and an error from the repetition still propagates.
            try:
                summary |= {
                    **{k: round(v - watch_before[k], 2) for k, v in ctx.observer.watch_stats().items()},
                    **summarize(
                        ctx.recorder.records,
                        scenario.metrics,
                        ctx.measured_seconds,
                        setup_metrics=scenario.setup_metrics,
                        totals=scenario.totals,
                    ),
                    "achieved_concurrency": ctx.achieved_concurrency,
                    "exporters_lost_during_measurement": ctx.lost_exporters,
                }
            except Exception as e:  # noqa: BLE001 - recorded in the summary and raised below
                summary["summary_error"] = _describe(e)
            summary |= {
                "cleanup_errors": cleanup_errors,
                "runner": {k: round(usage_after[k] - usage_before[k], 2) for k in usage_after if k != "max_rss_mib"}
                | {"max_rss_mib": usage_after["max_rss_mib"]},
                "operations_file": ctx.recorder.path.name,
                **metrics,
            }
            _write_json(artifact_path(prefix, "summary.json"), summary)
    if cleanup_errors:
        raise RunError(f"cleanup failed for {ctx.pool}: {'; '.join(cleanup_errors)}")
    if "summary_error" in summary:
        raise RunError(f"summarizing {ctx.pool} failed: {summary['summary_error']}")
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


async def check_quotas(kube: Kube, selected: list[tuple[Scenario, list[Load]]]) -> dict[str, Any]:
    """Warn when namespace quotas leave less room than the run needs at once. Listing quotas is optional."""
    try:
        headroom = await kube.quota_headroom()
    except ApiException as e:
        return {"unavailable": f"{e.status} {e.reason}"}
    except TimeoutError:
        return {"unavailable": f"request timed out after {REQUEST_TIMEOUT}s"}
    plans = [scenario.objects(step) for scenario, steps in selected for step in steps]
    warnings = []
    for name, kinds in _QUOTA_RESOURCES.items():
        needed = max(sum(plan.get(kind, 0) for kind in kinds) for plan in plans)
        if name in headroom and headroom[name] < needed:
            warnings.append(f"{name}: the run needs {needed} at once, the namespace quota leaves {headroom[name]:g}")
    for warning in warnings:
        click.echo(f"Warning: {warning}", err=True)
    return {"warnings": warnings}


async def preflight(
    kube: Kube, config: RunConfig, monitor: Monitor, selected: list[tuple[Scenario, list[Load]]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Refuse to run where the test would fail, and return the quota check and the cluster facts."""
    try:
        missing = await kube.missing_permissions(monitor.permissions())
    except TimeoutError:
        raise RunError("Kubernetes access review timed out") from None
    if missing:
        raise RunError(f"missing permissions in namespace {config.cluster.namespace}: {', '.join(missing)}")
    if policies := await kube.access_policies():
        raise RunError(
            f"namespace {config.cluster.namespace} has exporter access policies ({', '.join(policies)}); "
            "the controller would deny the test clients, so leases would fail. Use a namespace without them."
        )
    quota = await check_quotas(kube, selected)
    cluster = await kube.cluster_info(monitor.components)
    click.echo(f"Cluster: {describe_cluster(cluster)}")
    return quota, cluster


def print_table(summaries: list[dict[str, Any]]) -> None:
    for name in dict.fromkeys(s["scenario"] for s in summaries):
        header, rows = scenario_rows([s for s in summaries if s["scenario"] == name])
        lines = [header, *rows]
        widths = [max(len(line[i]) for line in lines) for i in range(len(header))]
        click.echo(f"\n{name}")
        for line in lines:
            click.echo("  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)))


def _check_monitoring(config: RunConfig) -> None:
    """Refuse a monitoring config that would send its bearer token in cleartext, before any work."""
    if config.monitoring and (token_env := config.monitoring.token_env) is not None:
        if not os.environ.get(token_env):
            raise RunError(f"monitoring.token_env names {token_env}, which is unset or empty")
        if urlsplit(config.monitoring.url).scheme != "https":
            # Anonymous http and credentialed https stay valid; verify_tls still governs only TLS.
            raise RunError(
                f"monitoring.token_env {token_env} requires an https monitoring.url; "
                "anonymous http monitoring stays valid"
            )


async def run(config: RunConfig, include: tuple[str, ...] = (), exclude: tuple[str, ...] = ()) -> int:
    selected = select_scenarios(config, include, exclude)
    _check_monitoring(config)
    run_id = f"ovd-{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"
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
        quota, cluster = await preflight(kube, config, monitor, selected)
        observer = Observer(kube.api, config.cluster.namespace, f"{RUN_LABEL}={run_id}")
        # Stop the watch and monitor before the final sweep, but keep receiving signals through it.
        async with create_task_group() as signals:
            work = CancelScope()
            try:
                await signals.start(_cancel_on_signal, work)
                async with create_task_group() as tg:
                    with work:
                        await tg.start(observer.run)
                        await tg.start(monitor.run)
                        for scenario_index, (scenario, steps) in enumerate(selected, 1):
                            (out / scenario.name).mkdir()
                            for step_index, step in enumerate(steps, 1):
                                for repetition in range(1, step.repetitions + 1):
                                    prefix = repetition_prefix(out / scenario.name, step_index, repetition, len(steps))
                                    ctx = StepContext(
                                        run_id=run_id,
                                        pool=f"{run_id}-a{scenario_index:02d}-s{step_index:03d}-r{repetition:03d}",
                                        kube=kube,
                                        observer=observer,
                                        ledger=ledger,
                                        workdir=workdir,
                                        step=step,
                                        recorder=Recorder(artifact_path(prefix, "operations.jsonl")),
                                        mock_exporters=config.mock_exporters,
                                        # The monitoring bearer stays with the runner: children
                                        # never need it, so they do not inherit it when configured.
                                        drop_env=config.monitoring.token_env if config.monitoring else None,
                                    )
                                    click.echo(f"{scenario.name} step {step_index} repetition {repetition}...")
                                    rep_summary = artifact_path(prefix, "summary.json")
                                    try:
                                        summary = await run_repetition(
                                            scenario, ctx, step, step_index, repetition, prefix, monitor
                                        )
                                        summaries.append(summary)
                                    finally:
                                        if rep_summary.exists():
                                            index.append(
                                                {
                                                    "summary": str(rep_summary.relative_to(out)),
                                                    "status": json.loads(rep_summary.read_text())["status"],
                                                }
                                            )
                    tg.cancel_scope.cancel()
            except BaseException:
                status = "failed"
                raise
            finally:
                with CancelScope(shield=True):
                    leftovers = await kube.delete_matching(f"{RUN_LABEL}={run_id}")
                    if work.cancel_called:
                        status = "interrupted"
                    run_summary = {
                        "run_id": run_id,
                        "status": status,
                        "started_utc": started,
                        "finished_utc": datetime.now(UTC).isoformat(),
                        "versions": _versions(),
                        "cluster": cluster,
                        "quota": quota,
                        "repetitions": index,
                        "cleanup_errors": leftovers,
                    }
                    _write_json(out / "summary.json", run_summary)
                    write_report(out, run_summary)
                signals.cancel_scope.cancel()
    print_table(summaries)
    click.echo(f"\nResults: {out}\nReport: {out / 'report.md'}\nExporter logs: {workdir}")
    if leftovers:
        raise RunError(f"cleanup failed: {'; '.join(leftovers)}")
    return 130 if status == "interrupted" else 0


async def _cancel_on_signal(scope: CancelScope, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED) -> None:
    with open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        task_status.started()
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
    failures = await _cleanup_local(Ledger(config.output / run_id / "owned.jsonl"), run_id)
    async with open_kube(config.cluster) as kube:
        failures += await kube.delete_matching(f"{RUN_LABEL}={run_id}")
    for failure in failures:
        click.echo(f"cleanup: {failure}", err=True)
    return 1 if failures else 0


async def _cleanup_local(ledger: Ledger, run_id: str) -> list[str]:  # noqa: C901 - a linear fail-closed cleanup
    failures = []
    damaged_records = 0
    workdir = None
    try:
        entries = ledger.entries()
        if not entries and not ledger.damaged:
            failures.append("no local recovery ledger; check the run's output path and working directory")
        if ledger.damaged:
            # The count only, never the lines: their content is untrusted. Keeping the files
            # conservatively preserves evidence for repair while damage is still reported.
            failures.append(f"{ledger.damaged} damaged line(s) in the local recovery ledger; keeping recovery files")
        for entry in entries:
            # Per-record validation: one structurally damaged record — no kind, an unrecognized
            # kind value, or a workdir path of the wrong type — is counted as damage, never
            # quoted, and never stops the valid records after it. The fail-closed net below
            # stays for what cannot be read.
            try:
                if entry["kind"] == "process":
                    if not await stop_orphan(entry):
                        failures.append("could not verify or stop a run-owned process; keeping recovery files")
                elif entry["kind"] == "workdir":
                    workdir = Path(entry["path"])
                    if not workdir.is_absolute() or not workdir.name.startswith(f"overdrive-{run_id}-"):
                        failures.append("invalid private workdir in recovery ledger")
                else:
                    damaged_records += 1
            except (KeyError, TypeError, ValueError):
                damaged_records += 1
        if damaged_records:
            failures.append(f"{damaged_records} damaged record(s) in the local recovery ledger; keeping recovery files")
    except (KeyError, OSError, TypeError, ValueError):
        failures.append("unreadable local recovery ledger; keeping recovery files")
    if not failures and workdir is not None:
        try:
            shutil.rmtree(workdir)
        except FileNotFoundError:
            pass  # Already removed by an earlier cleanup.
        except OSError:
            failures.append("could not remove the private workdir")
    return failures
