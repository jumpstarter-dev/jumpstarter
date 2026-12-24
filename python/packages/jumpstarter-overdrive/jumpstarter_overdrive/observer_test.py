import pytest
from anyio import Event, create_task_group, fail_after

from . import observer as observer_module
from .observer import ConditionFailedError, Observer, UnobservedError


def _obj(name, **status):
    return {"metadata": {"name": name}, "status": status}


def _observer():
    return Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_wait_finds_event_recorded_before_the_wait():
    observer = _observer()
    after = observer.seq
    observer.record("exporters", "MODIFIED", _obj("e1", exporterStatus="Available"))
    event = await observer.wait(
        "exporters", "e1", lambda e: e.obj["status"]["exporterStatus"] == "Available", after=after, timeout=1
    )
    assert event.seq == after + 1


@pytest.mark.anyio
async def test_wait_ignores_events_before_after():
    observer = _observer()
    observer.record("exporters", "MODIFIED", _obj("e1", exporterStatus="Available"))
    after = observer.seq
    with pytest.raises(TimeoutError):
        await observer.wait("exporters", "e1", lambda e: True, after=after, timeout=0.05)


@pytest.mark.anyio
async def test_wait_wakes_on_new_event_for_the_object():
    observer = _observer()
    observer.track_lease("l1")
    result = []
    entered = Event()
    changed = observer._changed

    class Handshake:
        async def wait(self):
            entered.set()
            await changed.wait()

        def set(self):
            changed.set()

    observer._changed = Handshake()

    async def waiter():
        result.append(await observer.wait("leases", "l1", lambda e: e.obj["status"].get("ended"), after=0, timeout=1))

    async with create_task_group() as tg:
        tg.start_soon(waiter)
        with fail_after(1):
            await entered.wait()
        observer.record("leases", "MODIFIED", _obj("other", ended=True))
        observer.record("leases", "MODIFIED", _obj("l1", ended=False))
        observer.record("leases", "MODIFIED", _obj("l1", ended=True))
    assert result[0].seq == 3


@pytest.mark.anyio
async def test_fail_predicate_stops_the_wait():
    observer = _observer()
    observer.track_lease("l1")
    observer.record(
        "leases",
        "MODIFIED",
        _obj("l1", conditions=[{"type": "Unsatisfiable", "status": "True", "reason": "NoAccess", "message": "no"}]),
    )
    with pytest.raises(ConditionFailedError, match="Unsatisfiable=True"):
        await observer.wait("leases", "l1", lambda e: False, after=0, timeout=1, fail=lambda e: True)


@pytest.mark.anyio
async def test_state_seen_only_in_a_relist_is_unobserved():
    observer = _observer()
    observer.record("exporters", "LISTED", _obj("e1", exporterStatus="Available"), synthetic=True)
    with pytest.raises(UnobservedError):
        await observer.wait("exporters", "e1", lambda e: True, after=0, timeout=1)


@pytest.mark.anyio
async def test_untimed_wait_accepts_a_relist():
    observer = _observer()
    deleted = observer.record("exporters", "DELETED", _obj("e1"), synthetic=True)
    assert await observer.wait("exporters", "e1", lambda e: True, after=0, timeout=1, timed=False) == deleted


def test_forget_drops_history():
    observer = _observer()
    observer.track_lease("l1")
    observer.record("leases", "ADDED", _obj("l1"))
    observer.forget("leases", "l1")
    assert observer.latest("leases", "l1") is None


def test_active_downtime_included_without_double_counting(monkeypatch):
    from types import SimpleNamespace

    now = 5.0
    monkeypatch.setattr(observer_module, "time", SimpleNamespace(monotonic=lambda: now))
    observer = _observer()
    observer._interrupted_at.update(leases=1.0, clients=3.0)
    assert observer.watch_stats()["watch_downtime_seconds"] == 6
    observer._settle_downtime("leases")
    now = 6.0
    observer._settle_downtime("leases")
    assert observer.watch_stats()["watch_downtime_seconds"] == 7
