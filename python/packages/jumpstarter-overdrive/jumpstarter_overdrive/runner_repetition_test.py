import json
import time

import pytest
from anyio import CancelScope, Event, sleep

from . import runner
from .config import Load
from .context import HaltRepetitionError
from .context_test import FakeKube, make_ctx
from .runner import RunError, run_repetition
from .scenarios.base import Scenario

OFFLINE = {"exporterStatus": "Offline", "conditions": [{"type": "Online", "status": "False"}]}


class PoolScenario(Scenario):
    """Two exporters, one of which goes offline during the measurement; cleanup is the default sweep."""

    name = "pool"
    description = "test"
    load_model = Load
    metrics = ()
    table_metric = "duration_ms"

    async def setup(self, ctx, step):
        for name in ("e0", "e1"):
            await ctx._create("exporters", name)
            ctx.exporters.append(name)

    async def run_step(self, ctx, step):
        lost = False

        async def cycle(worker, record):
            nonlocal lost
            if not lost:
                lost = True
                ctx.observer.record("exporters", "MODIFIED", {"metadata": {"name": "e1"}, "status": OFFLINE})
            await sleep(0.02)

        await ctx.run_workers(2, cycle)


def _ctx(tmp_path):
    return make_ctx(tmp_path, FakeKube(), Load(warmup=0, duration=0.2, operation_timeout=1))


@pytest.mark.anyio
async def test_summary_reports_capacity_lost_although_cleanup_forgets_it(tmp_path):
    ctx = _ctx(tmp_path)
    summary = await run_repetition(PoolScenario(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    assert ctx.kube.objects == {}
    assert ctx.observer.history("exporters", "e1") == []
    assert summary["exporters_lost_during_measurement"] == ["e1"]
    # Two closed-loop workers that never pause keep about two cycles in flight.
    assert 1.6 < summary["achieved_concurrency"] < 2.4


@pytest.mark.anyio
async def test_summary_records_the_mock_exporter_runtime(tmp_path):
    ctx = _ctx(tmp_path)
    summary = await run_repetition(PoolScenario(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    assert summary["mock_exporter_runtime"] == ctx.mock_exporter_runtime


@pytest.mark.anyio
async def test_watch_counters_cover_only_their_repetition(tmp_path):
    class Gappy(PoolScenario):
        async def run_step(self, ctx, step):
            ctx.observer.gaps += 1
            ctx.observer.interruptions += 2
            ctx.observer.downtime += 1.5

    ctx = _ctx(tmp_path)
    ctx.observer.gaps, ctx.observer.interruptions, ctx.observer.downtime = 3, 4, 10.0
    summary = await run_repetition(Gappy(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    assert (summary["watch_gaps"], summary["watch_interruptions"], summary["watch_downtime_seconds"]) == (1, 2, 1.5)
    assert summary["achieved_concurrency"] is None


@pytest.mark.anyio
async def test_a_halt_stops_sibling_admission_before_the_cleanup_ends(tmp_path):
    # Once a halt is decided — here while the failing worker's shielded cleanup is still
    # pending — no sibling may admit a new cycle against the unconfirmed state; the sibling
    # cycle already in flight still finishes.
    ctx = _ctx(tmp_path)
    sibling_cycles = 0
    sibling_in_flight, halt_decided, release = Event(), Event(), Event()

    async def cycle(worker, record):
        nonlocal sibling_cycles
        if worker == 0:
            await sibling_in_flight.wait()
            halt_decided.set()
            try:
                ctx.halt("stop unconfirmed")
            finally:
                with CancelScope(shield=True):
                    await release.wait()
        else:
            # This sibling cycle was admitted before the halt and stays in flight until the
            # halt is decided; when it finishes it opens the gate for worker 0's cleanup.
            # What must not happen afterwards is a *new* admission.
            sibling_in_flight.set()
            await halt_decided.wait()
            sibling_cycles += 1
            release.set()

    with pytest.raises(HaltRepetitionError, match="stop unconfirmed"):
        await ctx.run_workers(2, cycle)
    assert sibling_cycles == 1


@pytest.mark.anyio
async def test_cleanup_exception_is_a_cleanup_failure(tmp_path):
    class BrokenCleanup(PoolScenario):
        async def cleanup(self, ctx):
            raise OSError("disk full")

    ctx = _ctx(tmp_path)
    with pytest.raises(RunError, match="cleanup failed for .*: OSError: disk full"):
        await run_repetition(BrokenCleanup(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    summary = json.loads((tmp_path / "s01-r1.summary.json").read_text())
    assert summary["status"] == "complete"
    assert summary["cleanup_errors"] == ["OSError: disk full"]


@pytest.mark.anyio
async def test_summary_error_is_written_without_hiding_the_repetition_error(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise KeyError("outcome")

    class Failing(PoolScenario):
        async def run_step(self, ctx, step):
            raise RuntimeError("scenario broke")

    monkeypatch.setattr(runner, "summarize", broken)
    ctx = _ctx(tmp_path)
    with pytest.raises(RuntimeError, match="scenario broke"):
        await run_repetition(Failing(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1")
    summary = json.loads((tmp_path / "s01-r1.summary.json").read_text())
    assert (summary["status"], summary["error"]) == ("failed", "RuntimeError: scenario broke")
    assert summary["summary_error"] == "KeyError: 'outcome'"
    assert summary["cleanup_errors"] == []
    # The runtime is an unconditional field: it identifies the repetition even when summarizing fails.
    assert summary["mock_exporter_runtime"] == "process"

    # Without an error to propagate, the incomplete summary fails the repetition.
    (tmp_path / "again").mkdir()
    with pytest.raises(RunError, match="summarizing .* failed: KeyError"):
        await run_repetition(PoolScenario(), _ctx(tmp_path / "again"), ctx.step, 1, 1, tmp_path / "again" / "s01-r1")


class OrderedMonitor:
    """Records when the repetition waits for samples and collects them, relative to its cleanup."""

    def __init__(self, calls):
        self.calls = calls
        self.cleanup_started = None

    async def wait_for_samples(self, window):
        self.calls.append("wait")

    async def collect(self, window, samples_path, cleanup_started=None):
        self.calls.append("collect")
        self.cleanup_started = cleanup_started
        return {"resource_metrics": {"status": "complete"}, "controller_metrics": {"status": "complete"}}


@pytest.mark.anyio
async def test_samples_are_awaited_before_cleanup_and_queried_after(tmp_path):
    calls: list[str] = []

    class Recording(PoolScenario):
        async def cleanup(self, ctx):
            calls.append("cleanup")
            cleaned_at.append(time.time())
            return await super().cleanup(ctx)

    cleaned_at: list[float] = []
    ctx = _ctx(tmp_path)
    monitor = OrderedMonitor(calls)
    summary = await run_repetition(Recording(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1", monitor)  # ty: ignore[invalid-argument-type]
    assert calls == ["wait", "cleanup", "collect"]
    # Collect learns when cleanup started, so samples after it are excluded on every window.
    assert monitor.cleanup_started is not None
    assert abs(monitor.cleanup_started - cleaned_at[0]) < 1
    assert summary["resource_metrics"] == {"status": "complete"}


@pytest.mark.anyio
async def test_a_repetition_that_did_not_complete_does_not_wait_for_samples(tmp_path):
    calls: list[str] = []

    class Failing(PoolScenario):
        async def run_step(self, ctx, step):
            raise RuntimeError("scenario broke")

    ctx = _ctx(tmp_path)
    monitor = OrderedMonitor(calls)
    with pytest.raises(RuntimeError):
        await run_repetition(Failing(), ctx, ctx.step, 1, 1, tmp_path / "s01-r1", monitor)  # ty: ignore[invalid-argument-type]
    assert calls == ["collect"]
    # The failed repetition still tells collect where cleanup began.
    assert monitor.cleanup_started is not None
