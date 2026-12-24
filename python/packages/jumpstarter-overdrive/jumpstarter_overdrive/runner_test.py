import json
from types import SimpleNamespace

import grpc
import pytest
from anyio import CancelScope, Event, create_task_group, fail_after, sleep, sleep_forever
from grpc.aio import AioRpcError, Metadata

from . import context
from .cluster import Ledger
from .config import Load, MockExportersConfig
from .context import StepContext
from .observer import Observer, UnobservedError
from .recorder import Recorder
from .runner import RunError, print_plan, run_repetition
from .scenarios.base import Scenario
from jumpstarter.common.grpc import translate_grpc_exceptions


@pytest.fixture(autouse=True)
def _no_failure_pause(monkeypatch):
    monkeypatch.setattr(context, "_FAILED_CYCLE_PAUSE", 0)


def _ctx(tmp_path, **timing) -> StepContext:
    return StepContext(
        run_id="ovd-test",
        pool="ovd-test-s001-r001",
        kube=None,  # ty: ignore[invalid-argument-type]
        observer=Observer(api=None, namespace="perf", label_selector="x=y"),  # ty: ignore[invalid-argument-type]
        ledger=Ledger(tmp_path / "owned.jsonl"),
        workdir=tmp_path,
        step=Load(**({"warmup": 0.05, "duration": 0.15, "operation_timeout": 1} | timing)),
        recorder=Recorder(tmp_path / "operations.jsonl"),
        mock_exporters=MockExportersConfig(),
    )


class FakeScenario(Scenario):
    name = "fake"
    description = "test"
    load_model = Load
    metrics = ("cycle_ms",)
    table_metric = "cycle_ms"

    def __init__(self, fail_setup=False, cleanup_errors=()):
        self.fail_setup = fail_setup
        self.cleanup_errors = list(cleanup_errors)
        self.cleaned = False
        self.calls = 0

    async def setup(self, ctx, step):
        if self.fail_setup:
            raise RuntimeError("setup broke halfway")

    async def run_step(self, ctx, step):
        async def cycle(worker, record):
            self.calls += 1
            record["cycle_ms"] = 10.0
            if self.calls % 5 == 0:
                raise TimeoutError
            if self.calls % 7 == 0:
                raise UnobservedError("gap")
            if self.calls % 11 == 0:
                raise ValueError("boom")

        await ctx.run_workers(1, cycle)

    async def cleanup(self, ctx):
        self.cleaned = True
        return self.cleanup_errors


@pytest.mark.anyio
async def test_repetition_records_outcomes_and_writes_summary(tmp_path, monkeypatch):
    from itertools import count

    ticks = count()
    monkeypatch.setattr(context, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    ctx = _ctx(tmp_path, warmup=4, duration=24)
    summary = await run_repetition(FakeScenario(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    records = [json.loads(line) for line in (tmp_path / "operations.jsonl").read_text().splitlines()]
    assert records, "workers ran no cycles"
    assert any(r["warmup"] for r in records) and any(not r["warmup"] for r in records)
    assert {r["outcome"] for r in records if not r["warmup"]} == {"ok", "timeout", "unobserved", "error"}
    assert all(r["worker"] in (0, 1) for r in records)
    on_disk = json.loads((tmp_path / "s01-r1.summary.json").read_text())
    assert on_disk == summary
    assert summary["status"] == "complete"
    assert summary["completed_cycles"] == sum(1 for r in records if not r["warmup"] and r["outcome"] == "ok")
    assert summary["resource_metrics"] == {"status": "unavailable", "reason": "monitoring is not configured"}
    assert summary["controller_metrics"]["status"] == "unavailable"


@pytest.mark.anyio
async def test_a_halt_ends_the_repetition_instead_of_starting_another_cycle(tmp_path):
    ctx = _ctx(tmp_path, warmup=0, duration=10)

    async def cycle(worker, record):
        if worker == 0:
            raise context.HaltRepetitionError("mock exporter e0: no reply from host process")
        await sleep(0.05)

    with pytest.raises(context.HaltRepetitionError, match="no reply from host process"):
        await ctx.run_workers(2, cycle)
    # The halted cycle keeps the ordinary error outcome and detail, so summaries count it.
    halted = [r for r in ctx.recorder.records if r["outcome"] == "error" and "HaltRepetitionError" in r["error"]]
    assert len(halted) == 1 and halted[0]["worker"] == 0
    assert halted[0]["error"] == "HaltRepetitionError: mock exporter e0: no reply from host process"
    assert halted[0]["duration_ms"] >= 0
    # Sibling workers were cancelled rather than finishing the window.
    assert all(r["outcome"] in ("ok", "error") for r in ctx.recorder.records)


@pytest.mark.anyio
async def test_cleanup_runs_after_partial_setup(tmp_path):
    ctx = _ctx(tmp_path)
    scenario = FakeScenario(fail_setup=True)
    with pytest.raises(RuntimeError, match="halfway"):
        await run_repetition(scenario, ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    assert scenario.cleaned
    summary = json.loads((tmp_path / "s01-r1.summary.json").read_text())
    assert summary["status"] == "failed"
    assert "halfway" in summary["error"]


@pytest.mark.anyio
async def test_cancellation_keeps_partial_results_and_cleans_up(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, warmup=0, duration=10)
    now = 0.0
    recorded = Event()
    write = ctx.recorder.write
    monkeypatch.setattr(context, "time", SimpleNamespace(monotonic=lambda: now))

    def write_and_signal(record):
        write(record)
        recorded.set()

    monkeypatch.setattr(ctx.recorder, "write", write_and_signal)

    class Interruptible(FakeScenario):
        async def run_step(self, ctx, step):
            async def cycle(worker, record):
                nonlocal now
                if recorded.is_set():
                    await sleep_forever()
                now = 0.25
                record["cycle_ms"] = 250

            await ctx.run_workers(1, cycle)

    scenario = Interruptible()
    scope = CancelScope()

    async def run():
        with scope:
            await run_repetition(scenario, ctx, ctx.step, 1, 1, tmp_path / "s01-r1")

    with fail_after(2):
        async with create_task_group() as tg:
            tg.start_soon(run)
            await recorded.wait()
            scope.cancel()
    assert scenario.cleaned
    summary = json.loads((tmp_path / "s01-r1.summary.json").read_text())
    assert summary["status"] == "interrupted"
    assert summary["completed_cycles"] > 0
    # Throughput uses the time actually measured, not the configured 10s.
    assert summary["measurement_seconds"] < 1
    assert summary["completed_cycles_per_second"] > summary["completed_cycles"]


@pytest.mark.anyio
async def test_cleanup_failure_fails_the_repetition(tmp_path):
    ctx = _ctx(tmp_path)
    with pytest.raises(RunError, match="leases/x"):
        scenario = FakeScenario(cleanup_errors=["delete leases/x: Forbidden"])
        await run_repetition(scenario, ctx, ctx.step, 1, 1, tmp_path / "s01-r1")


def _translated(code: grpc.StatusCode) -> Exception:
    try:
        with translate_grpc_exceptions():
            raise AioRpcError(code, Metadata(), Metadata(), details="x")
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("not raised")


@pytest.mark.anyio
async def test_grpc_deadline_counts_as_timeout(tmp_path, monkeypatch):
    from itertools import count

    ticks = count()
    monkeypatch.setattr(context, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    ctx = _ctx(tmp_path, warmup=0, duration=7)
    failures = iter([_translated(grpc.StatusCode.DEADLINE_EXCEEDED), _translated(grpc.StatusCode.INTERNAL)])

    async def cycle(worker, record):
        if (failure := next(failures, None)) is not None:
            raise failure

    await ctx.run_workers(1, cycle)
    assert [r["outcome"] for r in ctx.recorder.records][:3] == ["timeout", "error", "ok"]


def test_print_plan_names_context_or_service_account(capsys, monkeypatch):
    from .config import RunConfig

    def config(cluster):
        return RunConfig.model_validate({"cluster": {"namespace": "perf", **cluster}, "scenarios": {}})

    print_plan("ovd-test", config({"context": "kind"}), [])
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    print_plan("ovd-test", config({}), [])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Run ovd-test against context kind, namespace perf"
    assert lines[1] == "Run ovd-test against the in-cluster service account, namespace perf"
