import time

import pytest
from anyio import create_task_group, sleep
from pydantic import ValidationError

from .. import context
from ..cluster import NotOwnedError
from ..context_test import FakeKube, make_ctx, use_stand_in
from ..observer import Observer
from .base import Scenario
from .lease_scheduling import LeaseScheduling, LeaseSchedulingLoad


@pytest.fixture(autouse=True)
def _no_failure_pause(monkeypatch):
    monkeypatch.setattr(context, "_FAILED_CYCLE_PAUSE", 0)


def _lease(name, **status):
    return {"metadata": {"name": name}, "status": status}


def _exporter(name, exporter_status, lease=None):
    status = {"exporterStatus": exporter_status, "conditions": [{"type": "Online", "status": "True"}]}
    if lease:
        status["leaseRef"] = {"name": lease}
    return {"metadata": {"name": name}, "status": status}


class FakeController:
    """Plays the controller and the exporters: records the lease and exporter events a lease cycle waits for."""

    def __init__(self, observer: Observer, exporters=(), *, fail_create=False, unsatisfiable=False, lose_release=False):
        self.observer = observer
        self.free: list[str] = list(exporters)
        self.fail_create = fail_create
        self.unsatisfiable = unsatisfiable
        self.lose_release = lose_release
        self.leases: dict[str, str | None] = {}
        self.created: list[str] = []
        self.releases: list[str] = []
        self.durations: list[float] = []

    def service(self, channel=None, namespace=None):
        return FakeLeaseService(self)

    def create(self, name, selector):
        self.created.append(name)
        if self.fail_create:
            raise RuntimeError("controller unavailable")
        record = self.observer.record
        record("leases", "ADDED", _lease(name))
        if self.unsatisfiable:
            self.leases[name] = None
            condition = {"type": "Unsatisfiable", "status": "True", "reason": "NoMatch", "message": selector}
            record("leases", "MODIFIED", _lease(name, conditions=[condition]))
            return
        exporter = self.free.pop(0)
        self.leases[name] = exporter
        ref = {"name": exporter}
        record("leases", "MODIFIED", _lease(name, exporterRef=ref))
        record("exporters", "MODIFIED", _exporter(exporter, "Available", lease=name))
        record("leases", "MODIFIED", _lease(name, exporterRef=ref, conditions=[{"type": "Ready", "status": "True"}]))
        record("exporters", "MODIFIED", _exporter(exporter, "LeaseReady", lease=name))

    def release(self, name):
        self.releases.append(name)
        if name not in self.leases:
            raise RuntimeError(f"lease {name} not found")
        exporter = self.leases.pop(name)
        if exporter is not None:
            self.free.append(exporter)
        if self.lose_release:
            return
        self.observer.record("leases", "MODIFIED", _lease(name, ended=True))
        if exporter is not None:
            self.observer.record("exporters", "MODIFIED", _exporter(exporter, "Available"))


class FakeLeaseService:
    def __init__(self, controller: FakeController):
        self.controller = controller

    async def CreateLease(self, *, selector, duration, lease_id, timeout):
        self.controller.durations.append(duration.total_seconds())
        self.controller.create(lease_id, selector)

    async def DeleteLease(self, *, name, timeout):
        self.controller.release(name)


def _load(**dims):
    return LeaseSchedulingLoad(
        **({"exporters": 1, "clients": 1, "concurrent_leases": 1, "hold": 0} | dims),
        warmup=0,
        duration=0.05,
        operation_timeout=0.05,
    )


def _ctx(tmp_path, step, **controller):
    ctx = make_ctx(tmp_path, FakeKube(), step)
    exporters = [f"e{i}" for i in range(step.n("exporters"))]
    fake = FakeController(ctx.observer, exporters, **controller)
    ctx.clients = {f"c{i}": fake.service() for i in range(step.n("clients"))}
    return ctx, fake


@pytest.mark.anyio
async def test_lease_scheduling_end_to_end(tmp_path, monkeypatch):
    use_stand_in(monkeypatch)
    step = _load(exporters=2, clients=2, concurrent_leases=2).model_copy(update={"operation_timeout": 5})
    ctx = make_ctx(tmp_path, FakeKube(), step)
    exporters = [f"{ctx.pool}-e0000", f"{ctx.pool}-e0001"]
    fake = FakeController(ctx.observer, exporters)
    monkeypatch.setattr(context, "ClientService", fake.service)
    scenario = LeaseScheduling()

    await scenario.setup(ctx, step)
    await scenario.run_step(ctx, step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "ok" and "stage" not in r for r in records)
    assert {r["client"] for r in records} == set(ctx.clients)
    assert {r["exporter"] for r in records} <= set(exporters)
    for record in records:
        assert all(record[metric] >= 0 for metric in scenario.metrics)
    leases = [r["lease"] for r in records]
    assert len(set(leases)) == len(leases)
    # Every lease was released once and deleted, and nothing is left holding an exporter.
    assert fake.releases == fake.created and fake.leases == {}
    assert {("leases", name) for name in leases} <= set(ctx.kube.deleted)  # ty: ignore[missing-attribute]
    assert not any(ctx.observer.history("leases", name) for name in leases)

    assert await scenario.cleanup(ctx) == []
    assert ctx.kube.objects == {}  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_lease_budget_and_delete_do_not_depend_on_watch_delivery(tmp_path):
    step = _load(hold=0.01)
    ctx, fake = _ctx(tmp_path, step)
    record = {}
    await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record)
    assert fake.durations == pytest.approx([0.01 + 6 * 0.05 + 1])
    assert "delete_ms" in record and "stage" not in record
    name = record["lease"]
    # The delete RPC already returned; queued watch events must not reopen history.
    for type in ("MODIFIED", "DELETED"):
        ctx.observer.record("leases", type, _lease(name, ended=True))
    assert ctx.observer.history("leases", name) == []


@pytest.mark.anyio
async def test_unsatisfiable_lease_fails_and_is_released(tmp_path):
    step = _load()
    ctx, fake = _ctx(tmp_path, step, unsatisfiable=True)
    await LeaseScheduling().run_step(ctx, step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "error" and r["stage"] == "assignment" for r in records)
    assert all("Unsatisfiable=True (NoMatch" in r["error"] for r in records)
    assert fake.releases == fake.created == [r["lease"] for r in records]


@pytest.mark.anyio
async def test_failed_create_still_releases_the_lease(tmp_path):
    step = _load()
    ctx, fake = _ctx(tmp_path, step, fail_create=True)
    await LeaseScheduling().run_step(ctx, step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "error" and r["stage"] == "create" for r in records)
    # The release of a lease the controller never made fails, and that failure is not the sample's error.
    assert all(r["error"] == "RuntimeError: controller unavailable" for r in records)
    assert fake.releases == fake.created


@pytest.mark.anyio
async def test_a_failed_create_never_deletes_a_foreign_lease_at_the_name(tmp_path, monkeypatch):
    # Another client's lease can carry our selector labels — the controller copies them from the
    # request — so the fallback read must also see this worker's client in the lease's clientRef
    # on the same snapshot before its delete is allowed.
    step = _load()
    ctx, _fake = _ctx(tmp_path, step, fail_create=True)
    clients = []
    deletions = []

    async def foreign_at_the_name(plural, n, labels, *, client=None):
        clients.append(client)
        raise NotOwnedError(f"{plural}/{n} is not held by client {client}")

    async def delete(plural, n, uid=None):
        deletions.append((plural, n, uid))

    monkeypatch.setattr(ctx.kube, "owned_uid", foreign_at_the_name, raising=False)
    monkeypatch.setattr(ctx.kube, "delete", delete, raising=False)
    record = {}
    with pytest.raises(RuntimeError, match="controller unavailable"):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record)
    name = record["lease"]
    assert clients == ["c0"]
    assert record["cleanup_error"] == f"delete {name}: leases/{name} is not held by client c0"
    assert deletions == []

    # The same read with this worker's client bound to the lease deletes it, UID-preconditioned.
    async def ours_at_the_name(plural, n, labels, *, client=None):
        assert client == "c0"
        return f"uid-{n}"

    monkeypatch.setattr(ctx.kube, "owned_uid", ours_at_the_name)
    record = {}
    with pytest.raises(RuntimeError, match="controller unavailable"):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record)
    assert deletions == [("leases", record["lease"], f"uid-{record['lease']}")]


@pytest.mark.anyio
async def test_retain_never_deletes_by_name_when_the_first_ownership_read_fails(tmp_path, monkeypatch):
    step = _load()
    ctx, _fake = _ctx(tmp_path, step)
    deletions = []

    async def mismatch(plural, n, labels, *, client=None):
        raise NotOwnedError(f"{plural}/{n} is not held by client {client}")

    async def delete(plural, n, uid=None):
        deletions.append((plural, n, uid))

    monkeypatch.setattr(ctx.kube, "owned_uid", mismatch, raising=False)
    monkeypatch.setattr(ctx.kube, "delete", delete, raising=False)
    record = {}
    with pytest.raises(NotOwnedError, match="not held by client c0"):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record, retain=True)
    assert deletions == []
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_retain_missing_ownership_read_does_not_delete_by_name(tmp_path, monkeypatch):
    step = _load()
    ctx, _fake = _ctx(tmp_path, step)
    deletions = []

    async def missing(plural, n, labels, *, client=None):
        return None

    async def delete(plural, n, uid=None):
        deletions.append((plural, n, uid))

    monkeypatch.setattr(ctx.kube, "owned_uid", missing, raising=False)
    monkeypatch.setattr(ctx.kube, "delete", delete, raising=False)
    record = {}
    with pytest.raises(RuntimeError, match="disappeared after its create returned"):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record, retain=True)
    assert deletions == []


@pytest.mark.anyio
async def test_retain_retries_a_failed_ownership_read_and_deletes_only_with_uid(tmp_path, monkeypatch):
    step = _load()
    ctx, _fake = _ctx(tmp_path, step)
    calls = []
    deletions = []

    async def flaky(plural, n, labels, *, client=None):
        calls.append(client)
        if len(calls) == 1:
            raise OSError("api unreachable")
        return f"uid-{n}"

    async def delete(plural, n, uid=None):
        deletions.append((plural, n, uid))

    monkeypatch.setattr(ctx.kube, "owned_uid", flaky, raising=False)
    monkeypatch.setattr(ctx.kube, "delete", delete, raising=False)
    record = {}
    with pytest.raises(OSError, match="api unreachable"):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record, retain=True)
    assert calls == ["c0", "c0"]
    assert deletions == [("leases", record["lease"], f"uid-{record['lease']}")]


@pytest.mark.anyio
async def test_retain_bounds_the_first_ownership_read(tmp_path, monkeypatch):
    step = _load()
    ctx, _fake = _ctx(tmp_path, step)
    deletions = []

    async def hanging(*args, **kwargs):
        await sleep(1)

    async def delete(plural, n, uid=None):
        deletions.append((plural, n, uid))

    monkeypatch.setattr(ctx.kube, "owned_uid", hanging, raising=False)
    monkeypatch.setattr(ctx.kube, "delete", delete, raising=False)
    record = {}
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await LeaseScheduling()._cycle(ctx, step, ctx.clients["c0"], "c0", record, retain=True)
    assert time.monotonic() - started < 0.5
    assert deletions == []
    assert "timed out" in record["cleanup_error"]


@pytest.mark.anyio
async def test_lost_release_times_out_without_a_second_release(tmp_path):
    step = _load()
    ctx, fake = _ctx(tmp_path, step, lose_release=True)
    await LeaseScheduling().run_step(ctx, step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "timeout" and r["stage"] == "release" for r in records)
    assert fake.releases == fake.created


@pytest.mark.anyio
async def test_failed_release_rpc_retries_and_drains_lease(tmp_path, monkeypatch):
    step = _load()
    ctx, fake = _ctx(tmp_path, step)
    service = fake.service()
    release = service.DeleteLease
    calls = []

    async def fail_once(*, name, timeout):
        calls.append(name)
        if len(calls) == 1:
            raise TimeoutError("release not delivered")
        await release(name=name, timeout=timeout)

    monkeypatch.setattr(service, "DeleteLease", fail_once)
    record = {}
    with pytest.raises(TimeoutError, match="release not delivered"):
        await LeaseScheduling()._cycle(ctx, step, service, "c0", record)
    name = record["lease"]
    assert record["stage"] == "release" and calls == [name, name]
    assert ("leases", name) in ctx.kube.deleted


class DelayedObserver:
    """Records each event the fake controller sends a known delay after it sends it."""

    def __init__(self, observer: Observer, tg, delays):
        self.observer = observer
        self.tg = tg
        self.delays = iter(delays)

    def record(self, plural, type, obj):
        self.tg.start_soon(self._record, next(self.delays), plural, type, obj)

    async def _record(self, delay, plural, type, obj):
        await sleep(delay)
        self.observer.record(plural, type, obj)


@pytest.mark.anyio
async def test_latencies_match_the_controllers_delays(tmp_path):
    step = _load().model_copy(update={"operation_timeout": 5})
    ctx = make_ctx(tmp_path, FakeKube(), step)
    record = {}
    async with create_task_group() as tg:
        # In the order FakeController sends them: lease added, assigned, exporter leased, lease ready,
        # exporter LeaseReady; then on release: lease ended, exporter Available.
        delays = [0, 0.1, 0.1, 0.2, 0.3, 0.1, 0.2]
        fake = FakeController(DelayedObserver(ctx.observer, tg, delays), ["e0"])  # ty: ignore[invalid-argument-type]
        await LeaseScheduling()._cycle(ctx, step, fake.service(), "c0", record)
    expected = {
        "assignment_ms": 100,
        "lease_ready_ms": 200,
        "exporter_lease_ready_ms": 300,
        "release_lease_ended_ms": 100,
        "release_exporter_available_ms": 200,
        "delete_ms": 0,
    }
    for metric, ms in expected.items():
        # Waits start before the delays do, so they can only add scheduling overhead. The upper margin is wide
        # because a loaded CI runner can pause the event loop; the bugs this catches are far larger.
        assert ms - 5 <= record[metric] < ms + 500, (metric, record[metric])


def test_load_needs_capacity_for_every_step():
    load = LeaseSchedulingLoad.model_validate(
        {
            "exporters": {"min": 2, "max": 4, "step": 2},
            "clients": 4,
            "concurrent_leases": {"min": 1, "max": 3, "step": 2},
        }
    )
    assert [(s.n("exporters"), s.n("concurrent_leases")) for s in load.steps()] == [(2, 1), (4, 3)]
    assert LeaseScheduling().objects(load.steps()[1]) == {"clients": 4, "exporters": 4, "leases": 3}
    with pytest.raises(ValidationError, match="at least as many exporters and clients"):
        LeaseSchedulingLoad.model_validate({"exporters": 1, "clients": 4, "concurrent_leases": 2})


@pytest.mark.anyio
async def test_base_scenario_has_no_setup_and_requires_run_step(tmp_path):
    ctx = make_ctx(tmp_path)
    assert await Scenario().setup(ctx, ctx.step) is None
    assert Scenario().objects(ctx.step) == {}
    with pytest.raises(NotImplementedError):
        await Scenario().run_step(ctx, ctx.step)
