import pytest
from anyio import create_task_group
from pydantic import ValidationError

from ..cluster import Ledger
from ..context import StepContext
from ..observer import Observer
from ..recorder import Recorder
from .exporter_churn import ExporterChurn, ExporterChurnLoad
from .lease_scheduling_test import DelayedObserver


def _exporter(name: str, status: str = "", online: bool = False, registered: bool = False) -> dict:
    conditions = [
        {"type": "Online", "status": str(online)},
        {"type": "Registered", "status": str(registered)},
    ]
    return {
        "metadata": {"name": name},
        "status": {"credential": {"name": f"{name}-token"}, "exporterStatus": status, "conditions": conditions},
    }


class FakeKube:
    def __init__(self, observer: Observer):
        self.observer = observer
        self.deleted: list[str] = []

    async def create(self, plural, name, labels):
        self.observer.record(plural, "ADDED", _exporter(name))

    async def delete(self, plural, name):
        self.deleted.append(name)
        self.observer.record(plural, "DELETED", _exporter(name))


class FakeRuntimeContext(StepContext):
    """Runtimes that connect and unregister instantly, or never become available when broken."""

    def __init__(self, tmp_path, broken: bool = False):
        observer = Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]
        super().__init__(
            run_id="ovd-test",
            pool="ovd-test-s001-r001",
            kube=FakeKube(observer),  # ty: ignore[invalid-argument-type]
            observer=observer,
            ledger=Ledger(tmp_path / "owned.jsonl"),
            workdir=tmp_path,
            step=ExporterChurnLoad(concurrent_exporters=1, operation_timeout=0.2),
            recorder=Recorder(tmp_path / "operations.jsonl"),
        )
        self.broken = broken
        # Where the runtimes send their events; a test can swap in a delaying sender.
        self.sender = observer
        self.running: set[str] = set()

    async def start_mock_exporter(self, name):
        self.running.add(name)
        if not self.broken:
            self.sender.record("exporters", "MODIFIED", _exporter(name, "Available", online=True, registered=True))

    async def stop_mock_exporter(self, name):
        self.running.discard(name)
        self.sender.record("exporters", "MODIFIED", _exporter(name, "Offline", registered=True))
        self.sender.record("exporters", "MODIFIED", _exporter(name, "Offline"))
        return []


@pytest.mark.anyio
async def test_cycle_measures_every_stage_and_forgets_the_exporter(tmp_path):
    ctx = FakeRuntimeContext(tmp_path)
    record = {}
    await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert set(ExporterChurn.metrics) <= set(record)
    assert "stage" not in record
    assert ctx.kube.deleted == ["ovd-test-s001-r001-e000001"]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "ovd-test-s001-r001-e000001") is None


@pytest.mark.anyio
async def test_failed_cycle_still_stops_runtime_and_deletes_exporter(tmp_path):
    ctx = FakeRuntimeContext(tmp_path, broken=True)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert record["stage"] == "available"
    assert not ctx.running
    assert ctx.kube.deleted == ["ovd-test-s001-r001-e000001"]  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_latencies_match_the_delays(tmp_path):
    ctx = FakeRuntimeContext(tmp_path)
    ctx.step = ctx.step.model_copy(update={"operation_timeout": 5})
    record = {}
    async with create_task_group() as tg:
        # In the order the fakes send them: exporter added (credential present), Available, Offline while still
        # registered, Offline unregistered, DELETED.
        delays = [0.1, 0.2, 0, 0.3, 0.1]
        ctx.sender = ctx.kube.observer = DelayedObserver(ctx.observer, tg, delays)  # ty: ignore[invalid-assignment, missing-attribute]
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    expected = {"create_ms": 100, "available_ms": 200, "disconnect_ms": 300, "delete_ms": 100}
    for metric, ms in expected.items():
        # Waits start before the delays do, so they can only add scheduling overhead.
        assert ms - 5 <= record[metric] < ms + 500, (metric, record[metric])


def test_load_sweeps_concurrent_exporters():
    load = ExporterChurnLoad.model_validate({"concurrent_exporters": {"min": 5, "max": 25, "step": 5}})
    assert [s.n("concurrent_exporters") for s in load.steps()] == [5, 10, 15, 20, 25]
    assert ExporterChurn().objects(load.steps()[1]) == {"exporters": 10}
    with pytest.raises(ValidationError):
        ExporterChurnLoad.model_validate({})
