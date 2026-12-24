import pytest
from anyio import CancelScope, create_task_group, get_cancelled_exc_class, sleep
from pydantic import ValidationError

from .. import context
from ..cluster import Ledger, NotOwnedError
from ..context import HaltRepetitionError, StepContext
from ..observer import Observer
from ..recorder import Recorder
from .client_churn import ClientChurn, ClientChurnLoad
from .lease_scheduling_test import DelayedObserver


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["create", "delete"])
async def test_failed_cycle_drains_original_deletion_boundary(tmp_path, monkeypatch, stage):
    ctx = _ctx(tmp_path)
    observer = ctx.observer
    calls = []
    wait = observer.wait

    async def expect(plural, name, predicate, **kwargs):
        calls.append(kwargs)
        if stage == "create" and len(calls) == 1:
            observer.forget(plural, name)
            raise TimeoutError("before first observation")
        if stage == "delete" and len(calls) == 2:
            raise TimeoutError("after delete response")
        return await wait(plural, name, predicate, **kwargs)

    monkeypatch.setattr(observer, "wait", expect)
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", {})
    assert calls[-1]["timed"] is False
    if stage == "delete":
        assert calls[-1]["after"] == calls[-2]["after"]
    assert not observer.history("clients", "c1")


def test_pool_retirement_removes_history_and_rejects_late_events(tmp_path):
    ctx = _ctx(tmp_path)
    observer = ctx.observer
    obj = {"metadata": {"name": "c1", "labels": ctx.labels}}
    observer.record("clients", "ADDED", obj)
    observer.retire_pool(ctx.pool)
    observer.record("clients", "DELETED", obj)
    assert not observer.history("clients", "c1")
    observer.record("clients", "ADDED", {"metadata": {"name": "c1", "labels": {}}})
    assert observer.latest("clients", "c1") is not None


@pytest.fixture(autouse=True)
def _no_failure_pause(monkeypatch):
    monkeypatch.setattr(context, "_FAILED_CYCLE_PAUSE", 0)


class FakeKube:
    """Creates and deletes clients by recording the watch events the API server and controller would send."""

    def __init__(self, observer: Observer, issue_credentials: bool = True):
        self.observer = observer
        self.issue_credentials = issue_credentials
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.deletions: list[tuple[str, str | None]] = []
        # What a fresh read would return: name -> {"labels": ..., "uid": ...} while the object exists.
        self.objects: dict[str, dict] = {}

    async def create(self, plural, name, labels):
        self.created.append(name)
        self.objects[name] = {"labels": labels, "uid": f"uid-{name}"}
        self.observer.record(plural, "ADDED", {"metadata": {"name": name, "labels": labels, "uid": f"uid-{name}"}})
        if self.issue_credentials:
            self.observer.record(
                plural,
                "MODIFIED",
                {
                    "metadata": {"name": name, "uid": f"uid-{name}"},
                    "status": {"credential": {"name": f"{name}-client"}},
                },
            )
        return f"uid-{name}"

    async def delete(self, plural, name, uid=None):
        self.deleted.append(name)
        self.deletions.append((name, uid))
        obj = self.objects.get(name)
        if uid is not None and obj is not None and obj["uid"] != uid:
            return  # the UID precondition failed: a replacement holds the name
        self.objects.pop(name, None)
        self.observer.record(plural, "DELETED", {"metadata": {"name": name, "uid": f"uid-{name}"}})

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


def _ctx(tmp_path, **kube) -> StepContext:
    observer = Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]
    return StepContext(
        run_id="ovd-test",
        pool="ovd-20261130-120000-abcd-s001-r001",
        kube=FakeKube(observer, **kube),  # ty: ignore[invalid-argument-type]
        observer=observer,
        ledger=Ledger(tmp_path / "owned.jsonl"),
        workdir=tmp_path,
        step=ClientChurnLoad(concurrent_clients=2, warmup=0, duration=0.05, operation_timeout=0.05),
        recorder=Recorder(tmp_path / "operations.jsonl"),
    )


@pytest.mark.anyio
async def test_cycles_create_and_delete_unique_clients(tmp_path):
    ctx = _ctx(tmp_path)
    await ClientChurn().run_step(ctx, ctx.step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "ok" for r in records)
    assert all(r["create_ms"] >= 0 and r["delete_ms"] >= 0 and "stage" not in r for r in records)
    names = [r["client"] for r in records]
    assert len(set(names)) == len(names) and all(len(n) <= 63 for n in names)
    assert sorted(ctx.kube.created) == sorted(ctx.kube.deleted) == sorted(names)  # ty: ignore[missing-attribute]
    # Every delete is preconditioned with the created object's UID, never by name alone.
    assert sorted(ctx.kube.deletions) == sorted((n, f"uid-{n}") for n in names)  # ty: ignore[missing-attribute]
    assert not any(ctx.observer.history("clients", n) for n in names)


@pytest.mark.anyio
async def test_client_without_credential_times_out_and_is_deleted(tmp_path):
    ctx = _ctx(tmp_path, issue_credentials=False)
    await ClientChurn().run_step(ctx, ctx.step)
    records = ctx.recorder.records
    assert records and all(r["outcome"] == "timeout" and r["stage"] == "create" for r in records)
    assert sorted(ctx.kube.created) == sorted(ctx.kube.deleted)  # ty: ignore[missing-attribute]
    assert not any(ctx.observer.history("clients", r["client"]) for r in records)


@pytest.mark.anyio
async def test_a_credential_for_a_different_uid_does_not_satisfy_the_wait(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)

    async def foreign_credential(plural, n, labels):
        ctx.kube.objects[n] = {"labels": labels, "uid": f"uid-{n}"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "ADDED", {"metadata": {"name": n, "labels": labels, "uid": f"uid-{n}"}})
        # A same-name object's credential must not supply this cycle's create timing.
        ctx.observer.record(
            plural,
            "MODIFIED",
            {
                "metadata": {"name": n, "uid": "uid-other"},
                "status": {"credential": {"name": f"{n}-client"}},
            },
        )
        return f"uid-{n}"

    monkeypatch.setattr(ctx.kube, "create", foreign_credential)
    record = {}
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert "create_ms" not in record
    assert ctx.kube.deletions == [("c1", "uid-c1")]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_latencies_match_the_controllers_delays(tmp_path):
    ctx = _ctx(tmp_path)
    step = ctx.step.model_copy(update={"operation_timeout": 5})
    record = {}
    async with create_task_group() as tg:
        # In the order FakeKube sends them: client added, credential issued; then on delete: DELETED.
        ctx.kube.observer = DelayedObserver(ctx.observer, tg, [0, 0.1, 0.2])  # ty: ignore[missing-attribute]
        await ClientChurn()._cycle(ctx, step, "c0", record)
    for metric, expected in {"create_ms": 100, "delete_ms": 200}.items():
        # Waits start before the delays do, so they can only add scheduling overhead.
        assert expected - 5 <= record[metric] < expected + 500, (metric, record[metric])


@pytest.mark.anyio
async def test_an_ambiguous_create_deletes_only_an_object_with_this_pools_labels(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    name = "c1"
    # Another writer already holds the generated name, so the create never returned.
    ctx.kube.objects[name] = {"labels": {"pool": "another-pool"}, "uid": "foreign-uid"}  # ty: ignore[missing-attribute]

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, name, {})
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    assert ctx.kube.objects[name]["uid"] == "foreign-uid"  # ty: ignore[missing-attribute]

    # The same call that lands with this pool's labels is ours, deleted under the UID precondition.
    ctx = _ctx(tmp_path)

    async def landed(plural, n, labels):
        uid = f"uid-{n}"
        ctx.kube.objects[n] = {"labels": labels, "uid": uid}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "ADDED", {"metadata": {"name": n, "labels": labels}})
        raise TimeoutError

    monkeypatch.setattr(ctx.kube, "create", landed)
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, name, {})
    assert ctx.kube.deletions == [(name, f"uid-{name}")]  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_unknown_ownership_fails_closed(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    async def unreachable(plural, n, labels):
        raise OSError("api unreachable")

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    monkeypatch.setattr(ctx.kube, "owned_uid", unreachable)
    record = {}
    # Ownership could not be checked — unknown, not confirmed absence — so the repetition halts
    # instead of starting another cycle against possibly-leftover quota; the sweep is the backstop.
    with pytest.raises(HaltRepetitionError, match="api unreachable"):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert ctx.kube.deleted == []  # ty: ignore[missing-attribute]
    assert record["cleanup_error"] == "delete c1: api unreachable"


@pytest.mark.anyio
async def test_a_synthetic_deleted_event_cannot_confirm_a_live_client(tmp_path, monkeypatch):
    # The pool label flips while a finalizer retains the client, and a label-filtered re-list
    # during a watch gap no longer shows it: the observer records a synthetic DELETED for an
    # object that still exists. Only a fresh read by UID refuses that as confirmation.
    ctx = _ctx(tmp_path)

    async def retained_through_a_watch_gap(plural, n, uid=None):
        ctx.kube.objects[n]["labels"] = {"pool": "another-pool"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", {"metadata": {"name": n, "uid": f"uid-{n}"}}, synthetic=True)

    monkeypatch.setattr(ctx.kube, "delete", retained_through_a_watch_gap)
    record = {}
    with pytest.raises(HaltRepetitionError, match="not deleted after"):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert ctx.kube.objects["c1"]["labels"] == {"pool": "another-pool"}  # ty: ignore[missing-attribute]
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_an_unresolved_client_deletion_halts_the_repetition(tmp_path, monkeypatch):
    # A delete the API accepted but never completed leaves a live client the cycle knows it owns:
    # the repetition must halt instead of churning against leftover quota.
    ctx = _ctx(tmp_path)
    ctx.step = ctx.step.model_copy(update={"concurrent_clients": 1})

    async def held_by_finalizer(plural, n, uid=None):
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", held_by_finalizer)
    with pytest.raises(HaltRepetitionError, match="not deleted after"):
        await ClientChurn().run_step(ctx, ctx.step)
    # The halt is an ordinary failed cycle in the outcome counts, and ends the repetition: one
    # cycle ran, no worker started another against the quota the undeleted client still holds.
    [record] = ctx.recorder.records
    assert record["outcome"] == "error"
    assert record["error"] == (
        f"HaltRepetitionError: client {record['client']}: "
        f"clients/{record['client']} not deleted after 0s (uid uid-{record['client']})"
    )
    assert ctx.observer.history("clients", record["client"]) == []


@pytest.mark.anyio
async def test_a_label_flip_during_a_pending_client_delete_still_halts(tmp_path, monkeypatch):
    # A namespace writer flips the pool label while the client is still terminating: the labels no
    # longer identify it, but its UID still does, so absence cannot be checked by labels.
    ctx = _ctx(tmp_path)
    ctx.step = ctx.step.model_copy(update={"concurrent_clients": 1})

    async def label_flipped(plural, n, uid=None):
        ctx.kube.objects[n]["labels"] = {"pool": "another-pool"}  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", label_flipped)
    with pytest.raises(HaltRepetitionError, match="not deleted after"):
        await ClientChurn().run_step(ctx, ctx.step)
    [record] = ctx.recorder.records
    assert ctx.kube.objects[record["client"]]["labels"] == {"pool": "another-pool"}  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_a_missed_delete_event_does_not_halt_when_a_fresh_read_confirms_absence(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)

    async def silent_delete(plural, n, uid=None):
        # The object is gone, but the watch never delivers the DELETED event.
        ctx.kube.deleted.append(n)  # ty: ignore[missing-attribute]
        ctx.kube.objects.pop(n, None)  # ty: ignore[missing-attribute]

    monkeypatch.setattr(ctx.kube, "delete", silent_delete)
    record = {}
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert ctx.kube.deleted == ["c1"]  # ty: ignore[missing-attribute]
    assert "cleanup_error" not in record


@pytest.mark.anyio
async def test_a_genuine_watch_deleted_event_cannot_confirm_a_live_client(tmp_path, monkeypatch):
    # A label flip takes a live client out of the selector: a label-filtered watch emits a
    # genuine DELETED — not a re-list synthetic — which the normal-path wait accepts. Only the
    # post-stage read of the created UID refuses that event as deletion proof.
    ctx = _ctx(tmp_path)

    async def leaves_the_object_after_leaving_the_selector(plural, n, uid=None):
        ctx.kube.objects[n]["labels"] = {"pool": "another-pool"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", {"metadata": {"name": n, "uid": f"uid-{n}"}}, synthetic=False)

    monkeypatch.setattr(ctx.kube, "delete", leaves_the_object_after_leaving_the_selector)
    record = {}
    # The halt from the unconfirmed confirmation falls through to the shielded fallback, whose
    # fresh read also refuses the flip: the propagated halt carries the object's UID for the
    # operator, since its labels can no longer identify it.
    with pytest.raises(HaltRepetitionError, match="not deleted after"):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert ctx.kube.objects["c1"]["uid"] == "uid-c1"  # ty: ignore[missing-attribute]
    # Both causes, in order: the confirmation refused the event, and the fallback's fresh read
    # could not confirm absence either.
    assert record["cleanup_error"] == (
        "clients/c1 remained after the deletion event (uid uid-c1); clients/c1 not deleted after 0s (uid uid-c1)"
    )


@pytest.mark.anyio
async def test_a_replacements_deleted_event_cannot_supply_the_cycle_timing(tmp_path, monkeypatch):
    # Our UID-preconditioned delete 404s because a foreign replacement holds the name, and the
    # replacement is deleted in turn: its DELETED event must not satisfy this cycle's waits, so
    # the cycle reports the timeout it observed and never records a delete_ms for an object it
    # did not create. The replacement itself is left alone for the labeled sweeps to report.
    ctx = _ctx(tmp_path)

    async def replaced_then_deleted(plural, n, uid=None):
        ctx.kube.deletions.append((n, uid))  # ty: ignore[missing-attribute]
        ctx.kube.objects[n] = {"labels": ctx.labels, "uid": "uid-replacement"}  # ty: ignore[missing-attribute]
        ctx.observer.record(plural, "DELETED", {"metadata": {"name": n, "uid": "uid-replacement"}})

    monkeypatch.setattr(ctx.kube, "delete", replaced_then_deleted)
    record = {}
    with pytest.raises(TimeoutError):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert "delete_ms" not in record
    assert "cleanup_error" not in record
    assert ctx.kube.deletions == [("c1", "uid-c1")]  # ty: ignore[missing-attribute]
    assert ctx.kube.objects["c1"]["uid"] == "uid-replacement"  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_a_hanging_confirmation_read_on_the_normal_path_halts(tmp_path, monkeypatch):
    # The normal-path absence read is bounded by the operation timeout, not the API client's
    # request timeout: a read that hangs past the budget is unconfirmed cleanup, never absence.
    # The interrupted confirmation keeps the shielded fallback armed, and its own absence read
    # must also finish within the budget before the cycle can end.
    ctx = _ctx(tmp_path)

    async def hanging(plural, n):
        await sleep(1)

    monkeypatch.setattr(ctx.kube, "uid_of", hanging)
    record = {}
    with pytest.raises(HaltRepetitionError, match="did not finish within"):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_a_cleanup_read_slow_past_the_operation_timeout_halts(tmp_path, monkeypatch):
    # The ownership read is bounded by the operation timeout like the rest of the cleanup: a
    # read slow past the budget leaves unknown state that reads as unconfirmed cleanup, never
    # as confirmed absence.
    ctx = _ctx(tmp_path)

    async def ambiguous(plural, n, labels):
        raise TimeoutError

    async def slow(plural, n, labels):
        await sleep(1)
        return "uid-c1"

    monkeypatch.setattr(ctx.kube, "create", ambiguous)
    monkeypatch.setattr(ctx.kube, "owned_uid", slow)
    record = {}
    with pytest.raises(HaltRepetitionError, match="did not finish within"):
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    assert "cleanup_error" in record


@pytest.mark.anyio
async def test_parent_cancellation_during_the_confirmation_read_runs_the_shielded_fallback(tmp_path, monkeypatch):
    # The trigger for the deletion_seen ordering itself: the parent cancels the cycle while the
    # normal-path UID confirmation read is in flight — the same delivery the runner's work scope
    # makes on a signal. The shielded fallback must still verify absence by UID, without a second
    # delete; with absence confirmed, no cleanup problem is recorded and the original
    # cancellation keeps propagating instead of turning into a halt.
    ctx = _ctx(tmp_path)
    reads: list[str] = []
    scopes: dict[str, CancelScope] = {}

    async def cancel_then_confirm(plural, n):
        reads.append(n)
        if len(reads) == 1:
            scopes["work"].cancel()
            await sleep(1)  # the cancellation is delivered here, mid-read
        # The fallback's absence read: the client is gone.

    monkeypatch.setattr(ctx.kube, "uid_of", cancel_then_confirm)
    record = {}
    outcomes: list[BaseException] = []

    with CancelScope() as work:
        scopes["work"] = work
        try:
            await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
        except BaseException as e:
            outcomes.append(e)
            raise
    assert isinstance(outcomes[0], get_cancelled_exc_class())  # not a halt: absence was confirmed
    assert reads == ["c1", "c1"]  # the confirmation read, then the fallback's absence read
    assert ctx.kube.deletions == [("c1", "uid-c1")]  # ty: ignore[missing-attribute]  # no duplicate delete
    assert "cleanup_error" not in record
    assert not ctx.observer.history("clients", "c1")  # the shielded fallback completed


@pytest.mark.anyio
async def test_a_confirmation_error_leads_the_final_halt_over_an_inconclusive_fallback(tmp_path, monkeypatch):
    # When the normal-path confirmation fails outright and the shielded fallback cannot
    # re-verify either, the final halt must carry both causes in order: the first failure is
    # the diagnostic, the fallback's is the consequence, and neither may be silently dropped.
    ctx = _ctx(tmp_path)
    reads: list[str] = []

    async def failing_then_hanging(plural, n):
        reads.append(n)
        if len(reads) == 1:
            raise OSError("api unreachable")
        await sleep(1)  # the fallback's absence read never finishes within the budget

    monkeypatch.setattr(ctx.kube, "uid_of", failing_then_hanging)
    record = {}
    with pytest.raises(HaltRepetitionError) as excinfo:
        await ClientChurn()._cycle(ctx, ctx.step, "c1", record)
    message = str(excinfo.value)
    assert "could not confirm deletion of c1: api unreachable" in message
    assert "absence read for c1 did not finish within" in message
    assert message.index("could not confirm") < message.index("absence read")
    assert ctx.kube.deletions == [("c1", "uid-c1")]  # ty: ignore[missing-attribute]  # no duplicate delete


def test_concurrent_clients_range_expands_into_steps():
    load = ClientChurnLoad.model_validate({"concurrent_clients": {"min": 10, "max": 30, "step": 10}, "duration": "30s"})
    assert [(s.n("concurrent_clients"), s.duration) for s in load.steps()] == [(10, 30), (20, 30), (30, 30)]
    assert ClientChurn().objects(load.steps()[1]) == {"clients": 20}


@pytest.mark.parametrize("load", [{}, {"concurrent_clients": 0}, {"concurrent_clients": 1, "exporters": 1}])
def test_invalid_load(load):
    with pytest.raises(ValidationError):
        ClientChurnLoad.model_validate(load)
