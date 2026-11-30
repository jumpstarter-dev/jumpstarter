import json
import os
import signal
import sys
import tempfile
from contextlib import asynccontextmanager

import pytest
import yaml
from anyio import create_task_group, open_process, sleep, sleep_forever

from . import cluster, runner
from .cluster import RUN_LABEL, Ledger, owns_process
from .config import ClusterConfig, Dimension, Load, RunConfig, ScenarioConfig
from .context_test import SLEEPER, FakeKube
from .observer import Observer
from .runner import RunError
from .scenarios import SCENARIOS
from .scenarios.base import Scenario


class WorkersLoad(Load):
    workers: Dimension = 1


class FakeScenario(Scenario):
    """Creates one object owned by the run but not the pool, so only the run's final sweep removes it."""

    name = "fake"
    description = "test"
    load_model = WorkersLoad
    metrics = ("cycle_ms",)
    table_metric = "cycle_ms"

    async def setup(self, ctx, step):
        await ctx.kube.create("exporters", f"{ctx.pool}-stray", {RUN_LABEL: ctx.run_id})

    async def run_step(self, ctx, step):
        async def cycle(worker, record):
            await sleep(0.01)
            record["cycle_ms"] = 10.0

        await ctx.run_workers(step.n("workers"), cycle)


class IdleObserver(Observer):
    async def run(self, *, task_status):
        task_status.started()
        await sleep_forever()


def _config(tmp_path, **load) -> RunConfig:
    timing = {"warmup": 0, "duration": 0.05, "repetitions": 1, "operation_timeout": 1}
    return RunConfig(
        cluster=ClusterConfig(context="kind", namespace="perf"),
        scenarios={"fake": ScenarioConfig(load=timing | load)},
        output=tmp_path / "results",
    )


@pytest.fixture
def kube(monkeypatch, tmp_path):
    kube = FakeKube()

    @asynccontextmanager
    async def open_kube(cluster_config):
        assert cluster_config.namespace == "perf"
        yield kube

    def observer(api, namespace, label_selector):
        kube.observer = IdleObserver(api, namespace, label_selector)
        return kube.observer

    monkeypatch.setattr(runner, "open_kube", open_kube)
    monkeypatch.setattr(runner, "Observer", observer)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return kube


def _scenario(monkeypatch, scenario: type[Scenario] = FakeScenario):
    monkeypatch.setitem(SCENARIOS, "fake", scenario)


def _run_dir(tmp_path):
    [out] = (tmp_path / "results").iterdir()
    return out


@pytest.mark.anyio
async def test_run_writes_artifacts_and_sweeps_the_run(tmp_path, monkeypatch, kube, capsys):
    _scenario(monkeypatch)
    assert await runner.run(_config(tmp_path, workers={"min": 1, "max": 2, "step": 1})) == 0

    out = _run_dir(tmp_path)
    run_id = out.name
    assert yaml.safe_load((out / "config.yaml").read_text())["cluster"] == {
        "context": "kind",
        "namespace": "perf",
        "kubeconfig": None,
    }
    [workdir] = Ledger(out / "owned.jsonl").entries()
    assert workdir["kind"] == "workdir" and workdir["path"].startswith(str(tmp_path / f"overdrive-{run_id}-"))
    summary = json.loads((out / "summary.json").read_text())
    assert summary["run_id"] == run_id
    assert summary["status"] == "complete"
    assert summary["cleanup_errors"] == []
    assert summary["versions"]["python"]
    assert summary["repetitions"] == [
        {"summary": f"scenarios/fake/step-00{i}/repetition-001/summary.json"} for i in (1, 2)
    ]
    for i in (1, 2):
        step_dir = out / "scenarios" / "fake" / f"step-00{i}"
        assert json.loads((step_dir / "load.json").read_text())["workers"] == i
        rep = json.loads((step_dir / "repetition-001" / "summary.json").read_text())
        assert (rep["status"], rep["step"], rep["load"]["workers"]) == ("complete", i, i)
        assert rep["completed_cycles"] > 0
        assert (step_dir / "repetition-001" / "operations.jsonl").exists()
    # Each repetition sweeps its pool; the run's final sweep catches what carries only the run label.
    assert kube.selectors[-1] == f"{RUN_LABEL}={run_id}"
    assert kube.observer.label_selector == f"{RUN_LABEL}={run_id}"
    assert kube.objects == {}
    output = capsys.readouterr().out
    assert f"Run {run_id} against context kind, namespace perf" in output
    assert "step 2: workers=2" in output
    assert "cycle_ms p50/p95/p99" in output


@pytest.mark.anyio
async def test_run_refuses_without_permissions(tmp_path, monkeypatch, kube):
    _scenario(monkeypatch)
    kube.missing = ["delete leases", "get secrets"]
    with pytest.raises(RunError, match="missing permissions in namespace perf: delete leases, get secrets"):
        await runner.run(_config(tmp_path))
    assert kube.selectors == []


@pytest.mark.anyio
async def test_run_refuses_namespace_with_access_policies(tmp_path, monkeypatch, kube):
    _scenario(monkeypatch)
    kube.policies = ["lab-only"]
    with pytest.raises(RunError, match=r"exporter access policies \(lab-only\)"):
        await runner.run(_config(tmp_path))


@pytest.mark.anyio
async def test_failed_scenario_marks_the_run_failed(tmp_path, monkeypatch, kube):
    class Broken(FakeScenario):
        async def run_step(self, ctx, step):
            async def fail():
                raise RuntimeError("scenario broke")

            # Scenarios fail inside task groups, which wrap the error in a group.
            async with create_task_group() as tg:
                tg.start_soon(fail)

    _scenario(monkeypatch, Broken)
    with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="scenario broke"), flatten_subgroups=True):
        await runner.run(_config(tmp_path))
    out = _run_dir(tmp_path)
    summary = json.loads((out / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["repetitions"] == []
    rep = json.loads((out / "scenarios/fake/step-001/repetition-001/summary.json").read_text())
    assert rep["error"] == "RuntimeError: scenario broke"
    assert kube.objects == {}


@pytest.mark.anyio
async def test_interrupt_stops_work_and_still_cleans_up(tmp_path, monkeypatch, kube):
    class Interrupted(FakeScenario):
        async def run_step(self, ctx, step):
            await sleep(0.05)  # lets the signal handler start
            os.kill(os.getpid(), signal.SIGINT)
            await sleep_forever()

    _scenario(monkeypatch, Interrupted)
    assert await runner.run(_config(tmp_path)) == 130
    out = _run_dir(tmp_path)
    assert json.loads((out / "summary.json").read_text())["status"] == "interrupted"
    rep = json.loads((out / "scenarios/fake/step-001/repetition-001/summary.json").read_text())
    assert rep["status"] == "interrupted"
    assert kube.objects == {}


@pytest.mark.anyio
async def test_leftovers_fail_the_run_after_writing_the_summary(tmp_path, monkeypatch, kube):
    class NoCleanup(FakeScenario):
        async def cleanup(self, ctx):
            return []

    _scenario(monkeypatch, NoCleanup)
    kube.sweep_failures = ["delete clients/c1: Forbidden"]
    with pytest.raises(RunError, match="cleanup failed: delete clients/c1: Forbidden"):
        await runner.run(_config(tmp_path))
    summary = json.loads((_run_dir(tmp_path) / "summary.json").read_text())
    assert summary["status"] == "complete"
    assert summary["cleanup_errors"] == ["delete clients/c1: Forbidden"]


@pytest.mark.anyio
@pytest.mark.parametrize("run_id", ["../results", "ovd-X", "run-1", "ovd-1/../../x"])
async def test_cleanup_rejects_invalid_run_ids(tmp_path, run_id, kube):
    with pytest.raises(RunError, match="invalid run id"):
        await runner.cleanup(_config(tmp_path), run_id)
    assert kube.selectors == []


@pytest.mark.anyio
async def test_cleanup_stops_orphans_and_removes_leftovers(tmp_path, monkeypatch, kube):
    monkeypatch.setattr(cluster, "sleep", lambda seconds: sleep(0.01))
    config = _config(tmp_path)
    run_id = "ovd-20261201-120000-abcd"
    (config.output / run_id).mkdir(parents=True)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    marker = str(workdir / "e0.yaml")
    orphan = await open_process([sys.executable, "-c", SLEEPER, marker])
    try:
        ledger = Ledger(config.output / run_id / "owned.jsonl")
        ledger.add({"kind": "workdir", "path": str(workdir)})
        ledger.add({"kind": "process", "pid": orphan.pid, "marker": marker})
        # A process that already exited is not a failure.
        ledger.add({"kind": "process", "pid": 2**22 + 12345, "marker": marker})
        while not owns_process(orphan.pid, marker):
            await sleep(0.01)
        kube.objects[("clients", "c1")] = {RUN_LABEL: run_id}

        assert await runner.cleanup(config, run_id) == 0
        assert await orphan.wait() == -signal.SIGTERM
        assert not workdir.exists()
        assert kube.selectors == [f"{RUN_LABEL}={run_id}"]
        assert kube.deleted == [("clients", "c1")]
    finally:
        if orphan.returncode is None:
            orphan.kill()
            await orphan.wait()


@pytest.mark.anyio
async def test_cleanup_reports_failures(tmp_path, monkeypatch, kube, capsys):
    async def stuck(pid, marker):
        return False

    monkeypatch.setattr(runner, "stop_orphan", stuck)
    config = _config(tmp_path)
    run_id = "ovd-20261201-120000-abcd"
    (config.output / run_id).mkdir(parents=True)
    Ledger(config.output / run_id / "owned.jsonl").add({"kind": "process", "pid": 42, "marker": "m"})
    kube.sweep_failures = ["list leases: Forbidden"]
    assert await runner.cleanup(config, run_id) == 1
    assert capsys.readouterr().err.splitlines() == [
        "cleanup: process 42 would not exit",
        "cleanup: list leases: Forbidden",
    ]


@pytest.mark.anyio
async def test_cleanup_without_a_ledger_still_sweeps(tmp_path, kube):
    assert await runner.cleanup(_config(tmp_path), "ovd-unknown") == 0
    assert kube.selectors == [f"{RUN_LABEL}=ovd-unknown"]
