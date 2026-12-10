import json
import os
import signal
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from anyio import create_task_group, fail_after, open_process, sleep, sleep_forever
from kubernetes_asyncio.client.exceptions import ApiException

from . import cluster, runner
from .cluster import RUN_LABEL, Ledger, owns_process
from .config import ClusterConfig, Dimension, Load, RunConfig, ScenarioConfig
from .context_test import SLEEPER, FakeKube, linux_only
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


def test_repetition_files_are_named_by_step_and_repetition_and_sort_by_step():
    prefix = runner.repetition_prefix(Path("fake"), 12, 3, 99)
    assert prefix == Path("fake/s12-r3")
    assert runner.artifact_path(prefix, "metrics.jsonl") == Path("fake/s12-r3.metrics.jsonl")
    assert runner.repetition_prefix(Path("fake"), 7, 1, 100) == Path("fake/s007-r1")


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
    assert summary["cluster"] == await kube.cluster_info({})
    assert kube.cluster_components[0] == {
        "controller": ("perf", "component=controller"),
        "router": ("perf", "component=router"),
    }
    assert summary["quota"] == {"warnings": []}
    assert summary["repetitions"] == [{"summary": f"fake/s0{i}-r1.summary.json", "status": "complete"} for i in (1, 2)]
    for i in (1, 2):
        rep = json.loads((out / "fake" / f"s0{i}-r1.summary.json").read_text())
        assert (rep["status"], rep["step"], rep["load"]["workers"]) == ("complete", i, i)
        assert rep["completed_cycles"] > 0
        assert rep["operations_file"] == f"s0{i}-r1.operations.jsonl"
        assert (out / "fake" / rep["operations_file"]).exists()
    assert sorted(p.name for p in out.iterdir()) == ["config.yaml", "fake", "owned.jsonl", "report.md", "summary.json"]
    report = (out / "report.md").read_text()
    assert all(
        f"[summary](fake/s0{i}-r1.summary.json), [operations](fake/s0{i}-r1.operations.jsonl)" in report for i in (1, 2)
    )
    # Nothing is monitored, so there are no samples to keep.
    assert not list((out / "fake").glob("*.metrics.jsonl"))
    # Each repetition sweeps its pool; the run's final sweep catches what carries only the run label.
    assert kube.selectors[-1] == f"{RUN_LABEL}={run_id}"
    assert kube.observer.label_selector == f"{RUN_LABEL}={run_id}"
    assert kube.objects == {}
    output = capsys.readouterr().out
    assert f"Run {run_id} against context kind, namespace perf" in output
    assert "Cluster: Kubernetes v1.34.0; unreadable: nodes" in output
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
async def test_run_warns_when_quotas_leave_too_little_room(tmp_path, monkeypatch, kube, capsys):
    class Planned(FakeScenario):
        def objects(self, step):
            return {"clients": step.n("workers"), "exporters": 2 * step.n("workers"), "leases": 1}

    _scenario(monkeypatch, Planned)
    # The largest step has 3 clients and 6 exporters, each with a credential Secret.
    kube.headroom = {"count/secrets": 8, "count/exporters.jumpstarter.dev": 6, "pods": 0}
    assert await runner.run(_config(tmp_path, workers={"min": 1, "max": 3, "step": 2})) == 0
    warning = "count/secrets: the run needs 9 at once, the namespace quota leaves 8"
    assert json.loads((_run_dir(tmp_path) / "summary.json").read_text())["quota"] == {"warnings": [warning]}
    assert f"Warning: {warning}" in capsys.readouterr().err


@pytest.mark.anyio
async def test_run_without_quota_access_records_it_and_continues(tmp_path, monkeypatch, kube):
    async def forbidden():
        raise ApiException(status=403, reason="Forbidden")

    _scenario(monkeypatch)
    monkeypatch.setattr(kube, "quota_headroom", forbidden)
    assert await runner.run(_config(tmp_path)) == 0
    summary = json.loads((_run_dir(tmp_path) / "summary.json").read_text())
    assert summary["quota"] == {"unavailable": "403 Forbidden"}
    assert summary["status"] == "complete"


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
    assert summary["repetitions"] == [{"summary": "fake/s01-r1.summary.json", "status": "failed"}]
    rep = json.loads((out / "fake/s01-r1.summary.json").read_text())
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
    summary = json.loads((out / "summary.json").read_text())
    assert summary["status"] == "interrupted"
    assert [entry["status"] for entry in summary["repetitions"]] == ["interrupted"]
    rep = json.loads((out / "fake/s01-r1.summary.json").read_text())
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


@linux_only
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
        with fail_after(5):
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
