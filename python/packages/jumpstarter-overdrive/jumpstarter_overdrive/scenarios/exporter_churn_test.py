import json

import pytest
from anyio import CancelScope, Event, create_task_group, get_cancelled_exc_class, sleep
from pydantic import ValidationError

from ..cluster import POOL_LABEL, Ledger, NotOwnedError
from ..context import HaltRepetitionError, StepContext
from ..observer import Observer
from ..recorder import Recorder
from .exporter_churn import ExporterChurn, ExporterChurnLoad
from .lease_scheduling_test import DelayedObserver


def _exporter(name: str, status: str = "", online: bool = False, has_devices: bool = False) -> dict:
    conditions = [
        {"type": "Online", "status": str(online)},
    ]
    return {
        "metadata": {"name": name, "uid": f"uid-{name}"},
        "status": {
            "credential": {"name": f"{name}-token"},
            "exporterStatus": status,
            "conditions": conditions,
            "devices": [{"name": "mock"}] if has_devices else [],
        },
    }


class FakeKube:
    def __init__(self, observer: Observer):
        self.observer = observer
        self.deleted: list[str] = []
        self.deletions: list[tuple[str, str | None]] = []
        # What a fresh read would return: name -> {"labels": ..., "uid": ...} while the object exists.
        self.objects: dict[str, dict] = {}

    async def create(self, plural, name, labels):
        self.objects[name] = {"labels": labels, "uid": f"uid-{name}"}
        self.observer.record(plural, "ADDED", _exporter(name))
        return f"uid-{name}"

    async def delete(self, plural, name, uid=None):
        self.deleted.append(name)
        self.deletions.append((name, uid))
        obj = self.objects.get(name)
        if uid is not None and obj is not None and obj["uid"] != uid:
            return  # the UID precondition failed: a replacement holds the name
        self.objects.pop(name, None)
        self.observer.record(plural, "DELETED", _exporter(name))

    async def owned_uid(self, plural, name, labels):
        obj = self.objects.get(name)
        if obj is None:
            return None
        if not all(obj["labels"].get(key) == value for key, value in labels.items()):
            raise NotOwnedError(f"{plural}/{name} is not owned by this pool")
        return obj["uid"]

    async def uid_of(self, plural, name):
        # Identity only: labels are ignored, so a label flip cannot read as deletion.
        obj = self.objects.get(name)
        return obj["uid"] if obj else None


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

    async def start_mock_exporter(self, name, *, uid):
        self.running.add(name)
        if not self.broken:
            self.sender.record("exporters", "MODIFIED", _exporter(name, "Available", online=True, has_devices=True))

    async def stop_mock_exporter(self, name):
        self.running.discard(name)
        self.sender.record("exporters", "MODIFIED", _exporter(name, "Offline", has_devices=True))
        self.sender.record("exporters", "MODIFIED", _exporter(name, "Offline"))
        return []


@pytest.mark.anyio
async def test_cycle_measures_every_stage_and_forgets_the_exporter(tmp_path):
    ctx = FakeRuntimeContext(tmp_path)
    record = {}
    await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert set(ExporterChurn.metrics) <= set(record)
    assert "stage" not in record
    # The normal-path delete is preconditioned with the created object's UID, never by name alone.
    assert ctx.kube.deletions == [("ovd-test-s001-r001-e000001", "uid-ovd-test-s001-r001-e000001")]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "ovd-test-s001-r001-e000001") is None


@pytest.mark.anyio
async def test_a_credential_for_a_different_uid_does_not_satisfy_the_wait(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def foreign_credential(plural, n, labels):
        ctx.kube.objects[n] = {"labels": labels, "uid": f"uid-{n}"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "ADDED", {"metadata": {"name": n, "uid": f"uid-{n}"}})
        # A same-name object's credential must not supply this cycle's create timing.
        foreign = _exporter(n)
        foreign["metadata"]["uid"] = "uid-other"
        ctx.observer.record(plural, "MODIFIED", foreign)
        return f"uid-{n}"

    monkeypatch.setattr(ctx.kube, "create", foreign_credential)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, name, record)
    assert "create_ms" not in record
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_failed_cycle_still_stops_runtime_and_deletes_exporter(tmp_path):
    ctx = FakeRuntimeContext(tmp_path, broken=True)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert record["stage"] == "available"
    assert not ctx.running
    # The failure path also deletes under the created UID, not by name alone.
    assert ctx.kube.deletions == [("ovd-test-s001-r001-e000001", "uid-ovd-test-s001-r001-e000001")]  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_start_and_stop_failures_still_drain_deletion(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)

    async def fail_start(name, *, uid):
        raise RuntimeError("runtime unavailable")

    async def fail_stop(name):
        raise RuntimeError("runtime unavailable")

    monkeypatch.setattr(ctx, "start_mock_exporter", fail_start)
    monkeypatch.setattr(ctx, "stop_mock_exporter", fail_stop)
    record = {}
    with pytest.raises(HaltRepetitionError, match="stop e0: runtime unavailable"):
        await ExporterChurn()._cycle(ctx, "e0", record)
    assert record["stage"] == "available"
    assert record["cleanup_error"] == "stop e0: runtime unavailable"
    assert ctx.kube.deleted == ["e0"]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "e0") is None


@pytest.mark.anyio
async def test_an_unconfirmed_disconnect_stop_ends_the_repetition(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)

    async def unconfirmed(name):
        return [f"mock exporter {name}: no reply from host process"]

    monkeypatch.setattr(ctx, "stop_mock_exporter", unconfirmed)
    record = {}
    with pytest.raises(HaltRepetitionError, match="no reply from host process"):
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert record["stage"] == "disconnect"
    # Object cleanup still drained, so the repetition's teardown starts from a deleted exporter.
    assert ctx.kube.deleted == ["ovd-test-s001-r001-e000001"]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "ovd-test-s001-r001-e000001") is None


@pytest.mark.anyio
async def test_a_raised_stop_error_at_disconnect_ends_the_repetition(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)

    async def broken(name):
        raise OSError("ipc broken")

    monkeypatch.setattr(ctx, "stop_mock_exporter", broken)
    record = {}
    with pytest.raises(HaltRepetitionError, match="stop ovd-test-s001-r001-e000001: ipc broken"):
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert record["stage"] == "disconnect"
    assert ctx.kube.deleted == ["ovd-test-s001-r001-e000001"]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "ovd-test-s001-r001-e000001") is None


@pytest.mark.anyio
async def test_an_unconfirmed_cleanup_stop_ends_the_repetition(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path, broken=True)

    async def unconfirmed(name):
        return [f"mock exporter {name}: no reply from host process"]

    monkeypatch.setattr(ctx, "stop_mock_exporter", unconfirmed)
    record = {}
    with pytest.raises(HaltRepetitionError, match="no reply from host process"):
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    assert record["stage"] == "available"
    assert record["cleanup_error"] == "mock exporter ovd-test-s001-r001-e000001: no reply from host process"
    assert ctx.kube.deleted == ["ovd-test-s001-r001-e000001"]  # ty: ignore[missing-attribute]
    assert ctx.observer.latest("exporters", "ovd-test-s001-r001-e000001") is None


@pytest.mark.anyio
async def test_a_deleted_event_after_the_cleanup_deadline_does_not_recreate_history(tmp_path):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"
    record = {}
    # The watch delivers DELETED long after the bounded cleanup stopped waiting for it.
    try:
        async with create_task_group() as tg:
            ctx.sender = ctx.kube.observer = DelayedObserver(ctx.observer, tg, [0, 0, 0, 0, 100])  # ty: ignore[invalid-assignment, missing-attribute]
            await ExporterChurn()._cycle(ctx, name, record)
    except ExceptionGroup as eg:  # the task group wraps what its body raises
        assert isinstance(eg.exceptions[0], TimeoutError)
    else:
        raise AssertionError("the deletion wait should have timed out")
    assert ctx.observer.latest("exporters", name) is None
    late = _exporter(name)
    late["metadata"]["labels"] = {POOL_LABEL: ctx.pool}
    ctx.observer.record("exporters", "DELETED", late)
    assert ctx.observer.latest("exporters", name) is None


@pytest.mark.anyio
async def test_a_replacement_at_the_created_name_survives_the_cycle(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def replaced(n, *, uid):
        # A foreign writer replaces the exporter right after our create, labels included.
        ctx.kube.objects[n] = {"labels": ctx.labels, "uid": "foreign-uid"}  # ty: ignore[missing-attribute]
        ctx.sender.record("exporters", "MODIFIED", _exporter(n, "Available", online=True, has_devices=True))

    monkeypatch.setattr(ctx, "start_mock_exporter", replaced)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, name, record)
    # Every delete attempt was UID-preconditioned with the created object, so the replacement
    # survived. A different UID at the name means ours is gone, so the cycle reports the timeout
    # it observed instead of halting on an object it does not own; the labeled sweeps own the
    # replacement.
    assert ctx.kube.objects[name]["uid"] == "foreign-uid"  # ty: ignore[missing-attribute]
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_a_rejected_create_leaves_a_foreign_object_at_the_name_alone(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"
    # Another writer already holds the generated name, so the create is rejected.
    ctx.kube.objects[name] = {"labels": {POOL_LABEL: "another-pool"}, "uid": "foreign-uid"}  # ty: ignore[missing-attribute]

    async def rejected(plural, n, labels):
        raise RuntimeError("already exists")

    monkeypatch.setattr(ctx.kube, "create", rejected)
    record = {}
    with pytest.raises(RuntimeError, match="already exists"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    assert ctx.kube.objects[name]["uid"] == "foreign-uid"  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_a_rejected_create_without_an_object_skips_deletion_entirely(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def rejected(plural, n, labels):
        raise RuntimeError("invalid object")

    monkeypatch.setattr(ctx.kube, "create", rejected)
    record = {}
    with pytest.raises(RuntimeError, match="invalid object"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_an_ambiguous_create_that_landed_deletes_only_the_owned_object(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def ambiguous(plural, n, labels):
        # The create call never returned, but the object landed with our labels.
        ctx.kube.objects[n] = {"labels": labels, "uid": f"uid-{n}"}  # ty: ignore[missing-attribute]
        raise TimeoutError

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, name, record)
    # Deleted under the UID precondition the ownership check returned, not by name alone.
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record
    assert ctx.observer.latest("exporters", name) is None


@pytest.mark.anyio
async def test_unknown_create_ownership_fails_closed(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    async def unreachable(plural, n, labels):
        raise OSError("api unreachable")

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    monkeypatch.setattr(ctx.kube, "owned_uid", unreachable)
    record = {}
    with pytest.raises(HaltRepetitionError, match="api unreachable"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    assert record["cleanup_error"] == f"delete {name}: api unreachable"


@pytest.mark.anyio
async def test_a_malformed_ownership_read_fails_closed(tmp_path, monkeypatch):
    # A malformed API response decodes into a ValueError (JSONDecodeError), which must not read
    # as a definitive foreign object: the cycle halts without deleting anything.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    async def malformed(plural, n, labels):
        raise json.JSONDecodeError("malformed response", "", 0)

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    monkeypatch.setattr(ctx.kube, "owned_uid", malformed)
    record = {}
    with pytest.raises(HaltRepetitionError, match="malformed response"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    # The halt reports the unreadable object, not a foreign-object or absence claim.
    assert record["cleanup_error"].startswith(f"delete {name}: malformed response")


@pytest.mark.anyio
async def test_a_malformed_deletion_check_fails_closed(tmp_path, monkeypatch):
    # The delete landed but the watch missed it, and the confirming read comes back malformed:
    # that must not read as confirmed absence either, or the worker would continue with an
    # exporter it cannot account for.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def silent_delete(plural, n, uid=None):
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects.pop(n, None)  # ty: ignore[missing-attribute]

    async def malformed(plural, n):
        raise json.JSONDecodeError("malformed response", "", 0)

    monkeypatch.setattr(ctx.kube, "delete", silent_delete)
    monkeypatch.setattr(ctx.kube, "uid_of", malformed)
    record = {}
    with pytest.raises(HaltRepetitionError, match="malformed response"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == [name]  # ty: ignore[missing-attribute]
    assert record["cleanup_error"].startswith(f"delete {name}: malformed response")


@pytest.mark.anyio
async def test_a_label_flip_during_a_pending_delete_still_halts(tmp_path, monkeypatch):
    # A namespace writer flips the pool label while the exporter is still terminating: the labels
    # no longer identify it, but its UID still does, so absence is checked by identity.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def label_flipped(plural, n, uid=None):
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects[n]["labels"] = {POOL_LABEL: "another-pool"}  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", label_flipped)
    record = {}
    with pytest.raises(HaltRepetitionError, match=f"exporters/{name} not deleted after"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.objects[name]["labels"] == {POOL_LABEL: "another-pool"}  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_a_synthetic_deleted_event_cannot_confirm_a_live_exporter(tmp_path, monkeypatch):
    # The pool label flips while a finalizer retains the exporter, and a label-filtered re-list
    # during a watch gap no longer shows it: the observer records a synthetic DELETED for an
    # object that still exists. Only a fresh read by UID refuses that as confirmation.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def retained_through_a_watch_gap(plural, n, uid=None):
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects[n]["labels"] = {POOL_LABEL: "another-pool"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", _exporter(n), synthetic=True)

    monkeypatch.setattr(ctx.kube, "delete", retained_through_a_watch_gap)
    record = {}
    with pytest.raises(HaltRepetitionError, match=f"exporters/{name} not deleted after"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == [name]  # ty: ignore[missing-attribute]
    assert record["cleanup_error"] == f"exporters/{name} not deleted after 0s (uid uid-{name})"


@pytest.mark.anyio
async def test_a_missed_delete_event_does_not_halt_when_a_fresh_read_confirms_absence(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def silent_delete(plural, n, uid=None):
        # The object is gone, but the watch never delivers the DELETED event.
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects.pop(n, None)  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", silent_delete)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == [name]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_a_genuine_watch_deleted_event_cannot_confirm_a_live_exporter(tmp_path, monkeypatch):
    # A label flip takes a live exporter out of the selector: a label-filtered watch emits a
    # genuine DELETED — not a re-list synthetic — which the normal-path wait accepts. Only the
    # post-stage read of the created UID refuses that event as deletion proof.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def leaves_the_object_after_leaving_the_selector(plural, n, uid=None):
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects[n]["labels"] = {POOL_LABEL: "another-pool"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", _exporter(n), synthetic=False)

    monkeypatch.setattr(ctx.kube, "delete", leaves_the_object_after_leaving_the_selector)
    record = {}
    # The halt from the unconfirmed confirmation falls through to the shielded fallback, whose
    # fresh read also refuses the flip: the propagated halt carries the object's UID for the
    # operator, since its labels can no longer identify it.
    with pytest.raises(HaltRepetitionError, match="not deleted after"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.objects[name]["uid"] == f"uid-{name}"  # ty: ignore[missing-attribute]
    # Both causes, in order: the confirmation refused the event, and the fallback's fresh read
    # could not confirm absence either.
    assert record["cleanup_error"] == (
        f"exporters/{name} remained after the deletion event (uid uid-{name}); "
        f"exporters/{name} not deleted after 0s (uid uid-{name})"
    )


@pytest.mark.anyio
async def test_a_replacements_deleted_event_cannot_supply_the_cycle_timing(tmp_path, monkeypatch):
    # Our UID-preconditioned delete 404s because a foreign replacement holds the name, and the
    # replacement is deleted in turn: its DELETED event must not satisfy this cycle's wait, so
    # the cycle reports the timeout it observed and never records a delete_ms for an object it
    # did not create. The replacement itself is left alone for the labeled sweeps to report.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def replaced_then_deleted(plural, n, uid=None):
        ctx.kube.deletions.append((n, uid))  # ty: ignore[missing-attribute]
        ctx.kube.objects[n] = {"labels": ctx.labels, "uid": "uid-replacement"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", {"metadata": {"name": n, "uid": "uid-replacement"}})

    monkeypatch.setattr(ctx.kube, "delete", replaced_then_deleted)
    record = {}
    with pytest.raises(TimeoutError):
        await ExporterChurn()._cycle(ctx, name, record)
    assert "delete_ms" not in record
    assert "cleanup_error" not in record
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]
    assert ctx.kube.objects[name]["uid"] == "uid-replacement"  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_a_hanging_confirmation_read_on_the_normal_path_halts(tmp_path, monkeypatch):
    # The normal-path absence read is bounded by the operation timeout, not the API client's
    # request timeout: a read that hangs past the budget is unconfirmed cleanup, never absence.
    # The interrupted confirmation keeps the shielded fallback armed, and its own absence read
    # must also finish within the budget before the cycle can end.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def hanging(plural, n):
        await sleep(1)

    monkeypatch.setattr(ctx.kube, "uid_of", hanging)
    record = {}
    with pytest.raises(HaltRepetitionError, match="did not finish within"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_a_failed_cleanup_stop_stops_sibling_admission_before_deletion_work(tmp_path, monkeypatch):
    # The specific window: the shielded failure cleanup learns its stop failed (a halt is now
    # required) and then awaits the deletion work. Admission must stop at the moment the halt
    # is known — inside note() — not when the cleanup finishes and raises.
    ctx = FakeRuntimeContext(tmp_path, broken=True)
    name = f"{ctx.pool}-e000001"
    sibling_cycles = 0
    deletion_reached, release = Event(), Event()

    async def failing_stop(n):
        return ["stop unconfirmed"]

    real_delete = ctx.kube.delete

    async def blocking_delete(plural, n, uid=None):
        deletion_reached.set()  # the cleanup is awaiting deletion work after the stop failed
        await release.wait()
        return await real_delete(plural, n, uid=uid)

    monkeypatch.setattr(ctx, "stop_mock_exporter", failing_stop)
    monkeypatch.setattr(ctx.kube, "delete", blocking_delete)

    async def cycle(worker, record):
        nonlocal sibling_cycles
        if worker == 0:
            await ExporterChurn()._cycle(ctx, name, record)
        else:
            await deletion_reached.wait()
            # Worker 0 is blocked in its deletion work, after its cleanup stop failed:
            # admission must already be stopped.
            assert ctx.halted
            sibling_cycles += 1
            release.set()

    with pytest.raises(HaltRepetitionError, match="stop unconfirmed"):
        await ctx.run_workers(2, cycle)
    assert sibling_cycles == 1


@pytest.mark.anyio
async def test_a_cleanup_read_slow_past_the_operation_timeout_halts(tmp_path, monkeypatch):
    # The ownership read is bounded by the operation timeout like the rest of the cleanup: a
    # read slow past the budget leaves unknown state that reads as unconfirmed cleanup, never
    # as confirmed absence.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    async def slow(plural, n, labels):
        await sleep(1)
        return f"uid-{n}"

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    monkeypatch.setattr(ctx.kube, "owned_uid", slow)
    record = {}
    with pytest.raises(HaltRepetitionError, match="did not finish within"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_an_unresolved_deletion_halts_instead_of_starting_another_cycle(tmp_path, monkeypatch):
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"

    async def held_by_finalizer(plural, n, uid=None):
        # The delete was accepted, but a finalizer keeps the object in place.
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", held_by_finalizer)
    record = {}
    with pytest.raises(HaltRepetitionError, match=f"exporters/{name} not deleted after"):
        await ExporterChurn()._cycle(ctx, name, record)
    assert ctx.kube.deleted == [name]  # ty: ignore[missing-attribute]
    assert record["cleanup_error"] == f"exporters/{name} not deleted after 0s (uid uid-{name})"


@pytest.mark.anyio
async def test_latencies_match_the_delays(tmp_path):
    ctx = FakeRuntimeContext(tmp_path)
    ctx.step = ctx.step.model_copy(update={"operation_timeout": 5})
    record = {}
    async with create_task_group() as tg:
        # Registered is never set: the first Offline still has devices, the second is unregistered.
        delays = [0.1, 0.2, 0, 0.3, 0.1]
        ctx.sender = ctx.kube.observer = DelayedObserver(ctx.observer, tg, delays)  # ty: ignore[invalid-assignment, missing-attribute]
        await ExporterChurn()._cycle(ctx, "ovd-test-s001-r001-e000001", record)
    expected = {"create_ms": 100, "available_ms": 200, "disconnect_ms": 300, "delete_ms": 100}
    for metric, ms in expected.items():
        # Waits start before the delays do, so they can only add scheduling overhead.
        assert ms - 5 <= record[metric] < ms + 500, (metric, record[metric])


@pytest.mark.anyio
async def test_parent_cancellation_during_the_confirmation_read_runs_the_shielded_fallback(tmp_path, monkeypatch):
    # The trigger for the deletion_seen ordering itself: the parent cancels the cycle while the
    # normal-path UID confirmation read is in flight — the same delivery the runner's work scope
    # makes on a signal. The shielded fallback must still stop the runtime and verify absence by
    # UID, without a second delete; with absence confirmed, no cleanup problem is recorded and
    # the original cancellation keeps propagating instead of turning into a halt.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"
    reads: list[str] = []
    scopes: dict[str, CancelScope] = {}

    async def cancel_then_confirm(plural, n):
        reads.append(n)
        if len(reads) == 1:
            scopes["work"].cancel()
            await sleep(1)  # the cancellation is delivered here, mid-read
        # The fallback's absence read: the exporter is gone.

    monkeypatch.setattr(ctx.kube, "uid_of", cancel_then_confirm)
    record = {}
    outcomes: list[BaseException] = []

    with CancelScope() as work:
        scopes["work"] = work
        try:
            await ExporterChurn()._cycle(ctx, name, record)
        except BaseException as e:
            outcomes.append(e)
            raise
    assert isinstance(outcomes[0], get_cancelled_exc_class())  # not a halt: absence was confirmed
    assert reads == [name, name]  # the confirmation read, then the fallback's absence read
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]  # no duplicate delete
    assert not ctx.running  # the shielded fallback stopped the runtime
    assert "cleanup_error" not in record
    assert not ctx.observer.history("exporters", name)  # the shielded fallback completed


@pytest.mark.anyio
async def test_a_confirmation_error_leads_the_final_halt_over_an_inconclusive_fallback(tmp_path, monkeypatch):
    # When the normal-path confirmation fails outright and the shielded fallback cannot
    # re-verify either, the final halt must carry both causes in order: the first failure is
    # the diagnostic, the fallback's is the consequence, and neither may be silently dropped.
    ctx = FakeRuntimeContext(tmp_path)
    name = f"{ctx.pool}-e000001"
    reads: list[str] = []

    async def failing_then_hanging(plural, n):
        reads.append(n)
        if len(reads) == 1:
            raise OSError("api unreachable")
        await sleep(1)  # the fallback's absence read never finishes within the budget

    monkeypatch.setattr(ctx.kube, "uid_of", failing_then_hanging)
    record = {}
    with pytest.raises(HaltRepetitionError) as excinfo:
        await ExporterChurn()._cycle(ctx, name, record)
    message = str(excinfo.value)
    assert f"could not confirm deletion of {name}: api unreachable" in message
    assert f"absence read for {name} did not finish within" in message
    assert message.index("could not confirm") < message.index("absence read")
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]  # no duplicate delete


def test_load_sweeps_concurrent_exporters():
    load = ExporterChurnLoad.model_validate({"concurrent_exporters": {"min": 5, "max": 25, "step": 5}})
    assert [s.n("concurrent_exporters") for s in load.steps()] == [5, 10, 15, 20, 25]
    assert ExporterChurn().objects(load.steps()[1]) == {"exporters": 10}
    with pytest.raises(ValidationError):
        ExporterChurnLoad.model_validate({})
