import time
from typing import Any

import pytest
from anyio import sleep_forever
from pydantic import ValidationError

from ..cluster import NotOwnedError
from ..context_test import FakeKube, make_ctx
from .lease_pileup import LeasePileup, LeasePileupLoad
from .lease_scheduling_test import _exporter, _lease


class PileupKube(FakeKube):
    """FakeKube plus the lease snapshots and ownership reads lease-pileup uses."""

    def __init__(self, observer=None, **kwargs):
        super().__init__(observer, **kwargs)
        self.lease_objects: dict[str, dict[str, Any]] = {}
        self.lease_deletions: list[tuple[str, str | None]] = []

    async def owned_uid(self, plural, name, labels, *, client=None):
        obj = self.lease_objects.get(name)
        if obj is None:
            return None
        metadata = obj["metadata"]
        if any(metadata["labels"].get(key) != value for key, value in labels.items()):
            raise NotOwnedError(f"{plural}/{name} is not owned by this pool")
        if client is not None and obj["spec"]["clientRef"]["name"] != client:
            raise NotOwnedError(f"{plural}/{name} is not held by client {client}")
        return metadata["uid"]

    async def list_leases(self, selector):
        wanted = dict(term.split("=", 1) for term in selector.split(","))
        return [
            obj
            for obj in self.lease_objects.values()
            if all(obj["metadata"]["labels"].get(key) == value for key, value in wanted.items())
        ]

    async def delete(self, plural, name, uid=None):
        if plural == "leases":
            self.lease_deletions.append((name, uid))
            obj = self.lease_objects.get(name)
            if obj is not None and uid is not None and obj["metadata"]["uid"] != uid:
                return  # UID precondition failed: a replacement holds the name
            self.lease_objects.pop(name, None)
        await super().delete(plural, name, uid)


class PileupController:
    """Plays the controller for prefill and measured cycles, including the ended label."""

    def __init__(self, kube: PileupKube, observer, exporters, labels):
        self.kube = kube
        self.observer = observer
        self.free = list(exporters)
        self.labels = labels
        self.leases: dict[str, tuple[str, str]] = {}
        self.fail_release = False

    def service(self, client_name: str):
        return PileupService(self, client_name)

    def create(self, name: str, client_name: str) -> None:
        exporter = self.free.pop(0)
        uid = f"uid-{name}"
        labels = dict(self.labels)
        self.kube.lease_objects[name] = {
            "metadata": {"name": name, "uid": uid, "labels": labels},
            "spec": {"clientRef": {"name": client_name}},
            "status": {},
        }
        self.kube.objects[("leases", name)] = labels
        self.kube.uids[("leases", name)] = uid
        self.leases[name] = (exporter, client_name)
        ref = {"name": exporter}
        self.observer.record("leases", "ADDED", _lease(name))
        self.observer.record("leases", "MODIFIED", _lease(name, exporterRef=ref))
        self.observer.record("exporters", "MODIFIED", _exporter(exporter, "Available", lease=name))
        ready = {"type": "Ready", "status": "True"}
        self.observer.record("leases", "MODIFIED", _lease(name, exporterRef=ref, conditions=[ready]))
        self.observer.record("exporters", "MODIFIED", _exporter(exporter, "LeaseReady", lease=name))

    def release(self, name: str) -> None:
        exporter, _client = self.leases.pop(name)
        self.free.append(exporter)
        if self.fail_release:
            return
        obj = self.kube.lease_objects[name]
        obj["status"]["ended"] = True
        obj["metadata"]["labels"]["jumpstarter.dev/lease-ended"] = "true"
        self.observer.record("leases", "MODIFIED", _lease(name, ended=True))
        self.observer.record("exporters", "MODIFIED", _exporter(exporter, "Available"))


class PileupService:
    def __init__(self, controller: PileupController, client_name: str):
        self.controller = controller
        self.client_name = client_name

    async def CreateLease(self, *, selector, duration, lease_id, timeout):
        self.controller.create(lease_id, self.client_name)

    async def DeleteLease(self, *, name, timeout):
        self.controller.release(name)


def _load(**overrides) -> LeasePileupLoad:
    return LeasePileupLoad(
        **(
            {
                "exporters": 2,
                "clients": 2,
                "concurrent_leases": 2,
                "retained": 3,
                "hold": 0,
                "warmup": 0,
                "duration": 0.05,
                "operation_timeout": 1,
            }
            | overrides
        )
    )


def _ctx(tmp_path, step, monkeypatch):
    kube = PileupKube()
    ctx = make_ctx(tmp_path, kube, step)
    controller = PileupController(
        kube, ctx.observer, [f"{ctx.pool}-e{i:04d}" for i in range(step.n("exporters"))], ctx.labels
    )

    async def create(*, clients, exporters):
        ctx.clients = {f"{ctx.pool}-c{i:04d}": controller.service(f"{ctx.pool}-c{i:04d}") for i in range(clients)}
        ctx.exporters = [f"{ctx.pool}-e{i:04d}" for i in range(exporters)]

    async def ready():
        pass

    monkeypatch.setattr(ctx, "create_clients_and_mock_exporters", create)
    monkeypatch.setattr(ctx, "wait_for_available_exporters", ready)
    return ctx, controller


@pytest.mark.anyio
async def test_prefill_retains_a_fixed_set_and_measured_cycles_leave_it_alone(tmp_path, monkeypatch):
    step = _load()
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()

    await scenario.setup(ctx, step)
    retained = set(controller.kube.lease_objects)
    assert len(retained) == 3
    assert all(obj["status"]["ended"] for obj in controller.kube.lease_objects.values())
    assert all(
        obj["metadata"]["labels"]["jumpstarter.dev/lease-ended"] == "true"
        for obj in controller.kube.lease_objects.values()
    )
    assert ctx.recorder.records[-1]["setup"] is True
    assert ctx.recorder.records[-1]["prefill_ms"] >= 0
    assert ctx.recorder.records[-1]["retained"] == 3

    await scenario.run_step(ctx, step)
    assert set(controller.kube.lease_objects) == retained
    # Measured cycles deleted their own leases; only the retained set remains.
    assert controller.kube.lease_deletions
    assert all(name not in retained for name, _uid in controller.kube.lease_deletions)

    assert await scenario.cleanup(ctx) == []
    assert controller.kube.lease_objects == {}


@pytest.mark.anyio
async def test_failed_prefill_uses_uid_cleanup_and_retains_nothing(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1, operation_timeout=0.05)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    controller.fail_release = True
    scenario = LeasePileup()

    with pytest.RaisesGroup(TimeoutError):
        await scenario.setup(ctx, step)

    assert scenario._retained == {}
    assert controller.kube.lease_objects == {}
    assert controller.kube.lease_deletions
    assert all(uid == f"uid-{name}" for name, uid in controller.kube.lease_deletions)


@pytest.mark.anyio
async def test_retained_verification_checks_uid_labels_and_client_binding(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained
    name = next(iter(expected))
    obj = controller.kube.lease_objects[name]

    obj["metadata"]["uid"] = "replacement"
    with pytest.raises(RuntimeError, match="uid changed"):
        await scenario._verify_retained(ctx, expected, 0.1)
    obj["metadata"]["uid"] = expected[name][0]

    # The selector still finds it, but the snapshot no longer matches the pool labels.
    ctx.labels = {**ctx.labels, "overdrive.jumpstarter.dev/pool": "another-pool"}
    with pytest.raises(RuntimeError, match="pool labels changed"):
        await scenario._verify_retained(ctx, expected, 0.1)
    ctx.labels = {**ctx.labels, "overdrive.jumpstarter.dev/pool": ctx.pool}

    obj["spec"]["clientRef"]["name"] = "another-client"
    with pytest.raises(RuntimeError, match="client binding changed"):
        await scenario._verify_retained(ctx, expected, 0.1)
    obj["spec"]["clientRef"]["name"] = expected[name][1]

    obj["status"]["ended"] = False
    with pytest.raises(RuntimeError, match="end not confirmed"):
        await scenario._verify_retained(ctx, expected, 0.1)


@pytest.mark.anyio
async def test_retained_verification_waits_for_the_delayed_ended_label(tmp_path, monkeypatch):
    """The controller persists status.ended before the metadata label; the boundary waits for both."""
    step = _load(retained=1, concurrent_leases=1)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained
    obj = controller.kube.lease_objects[next(iter(expected))]
    real_list = ctx.kube.list_leases
    calls = 0

    async def without_the_label_then_real(selector):
        nonlocal calls
        calls += 1
        if calls == 1:
            snapshot = {**obj, "metadata": {**obj["metadata"], "labels": {**obj["metadata"]["labels"]}}}
            del snapshot["metadata"]["labels"]["jumpstarter.dev/lease-ended"]
            return [snapshot]
        return await real_list(selector)

    monkeypatch.setattr(ctx.kube, "list_leases", without_the_label_then_real)
    await scenario._verify_retained(ctx, expected, 5)
    assert calls == 2


@pytest.mark.anyio
async def test_retained_verification_rejects_an_unlabeled_or_terminating_snapshot(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained
    obj = controller.kube.lease_objects[next(iter(expected))]

    obj["metadata"]["labels"].pop("jumpstarter.dev/lease-ended")
    with pytest.raises(RuntimeError, match="ended label not set"):
        await scenario._verify_retained(ctx, expected, 0.1)
    obj["metadata"]["labels"]["jumpstarter.dev/lease-ended"] = "true"

    obj["metadata"]["deletionTimestamp"] = "2026-12-25T00:00:00Z"
    with pytest.raises(RuntimeError, match="lease is terminating"):
        await scenario._verify_retained(ctx, expected, 0.1)


@pytest.mark.anyio
async def test_zero_retained_control_checks_the_post_run_boundary(tmp_path, monkeypatch):
    step = _load(retained=0, concurrent_leases=1)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    await scenario.run_step(ctx, step)
    assert controller.kube.lease_objects == {}

    controller.kube.lease_objects["stray"] = {
        "metadata": {"name": "stray", "uid": "uid-stray", "labels": dict(ctx.labels)},
        "spec": {"clientRef": {"name": "someone"}},
        "status": {"ended": True},
    }
    with pytest.raises(RuntimeError, match="unexpected lease"):
        await scenario._verify_retained(ctx, scenario._retained, 0.1)


@pytest.mark.anyio
async def test_verify_retained_bounds_list_calls_by_the_whole_budget(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1)
    ctx, _controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained

    async def hanging(selector):
        await sleep_forever()

    monkeypatch.setattr(ctx.kube, "list_leases", hanging)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out after 0.05s"):
        await scenario._verify_retained(ctx, expected, 0.05)
    assert time.monotonic() - started < 0.5


@pytest.mark.anyio
async def test_verify_retained_timeout_keeps_the_last_exact_set_diagnostics(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1)
    ctx, _controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained
    calls = 0

    async def mismatch_then_hang(selector):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [{"metadata": {"name": "unexpected", "uid": "u"}, "spec": {}, "status": {"ended": True}}]
        await sleep_forever()

    monkeypatch.setattr(ctx.kube, "list_leases", mismatch_then_hang)
    with pytest.raises(RuntimeError, match="unexpected lease"):
        await scenario._verify_retained(ctx, expected, 0.1)


@pytest.mark.anyio
async def test_verify_retained_malformed_entries_cannot_be_exact_set_success(tmp_path, monkeypatch):
    step = _load(retained=1, concurrent_leases=1)
    ctx, controller = _ctx(tmp_path, step, monkeypatch)
    scenario = LeasePileup()
    await scenario.setup(ctx, step)
    expected = scenario._retained
    valid = controller.kube.lease_objects[next(iter(expected))]

    async def malformed(selector):
        return [valid, {"metadata": {"uid": "no-name"}}, "garbage"]

    monkeypatch.setattr(ctx.kube, "list_leases", malformed)
    with pytest.raises(RuntimeError, match="no usable name"):
        await scenario._verify_retained(ctx, expected, 0.1)


def test_retained_range_expands_and_counts_against_quota():
    load = LeasePileupLoad.model_validate(
        {
            "exporters": 10,
            "clients": 10,
            "concurrent_leases": 2,
            "retained": {"min": 100, "max": 300, "step": 100},
        }
    )
    steps = load.steps()
    assert [step.n("retained") for step in steps] == [100, 200, 300]
    assert [LeasePileup().objects(step)["leases"] for step in steps] == [102, 202, 302]


@pytest.mark.parametrize("retained", [-1, {"min": 0, "max": 100, "step": 100}])
def test_invalid_retained(retained):
    with pytest.raises(ValidationError):
        LeasePileupLoad.model_validate({"exporters": 2, "clients": 2, "concurrent_leases": 1, "retained": retained})
