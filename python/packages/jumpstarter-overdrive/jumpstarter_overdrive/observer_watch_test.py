from types import SimpleNamespace

import aiohttp
import pytest
from anyio import TASK_STATUS_IGNORED, create_task_group, fail_after, sleep, sleep_forever
from anyio.lowlevel import checkpoint
from kubernetes_asyncio.client.exceptions import ApiException

from . import observer as observer_module
from .observer import PLURALS, Observer


def _obj(name, rv, **status):
    return {"metadata": {"name": name, "resourceVersion": rv}, "status": status}


class FakeApi:
    """Each list call returns the plural's next configured items, the last ones repeating, and a new resourceVersion."""

    def __init__(self, lists: dict[str, list[list[dict] | BaseException]]):
        self.lists = lists
        self.version = 100
        self.listed: list[str] = []

    async def list_namespaced_custom_object(self, group, version, namespace, plural, *, label_selector, **kwargs):
        assert (group, version, namespace, label_selector) == ("jumpstarter.dev", "v1alpha1", "perf", "run=r1")
        self.version += 1
        self.listed.append(plural)
        results = self.lists.get(plural, [[]])
        items = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(items, BaseException):
            raise items
        return {"items": items, "metadata": {"resourceVersion": str(self.version)}}


@pytest.fixture
def streams(monkeypatch):
    """Scripts the watch: each stream call plays the next list of events and exceptions for its plural."""
    scripts: dict[str, list[list]] = {}
    calls: list[tuple[str, dict]] = []

    class FakeWatch:
        def __init__(self):
            self.resource_version = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def stream(self, func, group, version, namespace, plural, **kwargs):
            calls.append((plural, kwargs))
            if not scripts.get(plural):
                await sleep_forever()
            for item in scripts[plural].pop(0):
                if isinstance(item, BaseException):
                    raise item
                self.resource_version = item["raw_object"]["metadata"]["resourceVersion"]
                yield item

    monkeypatch.setattr(observer_module, "watch", SimpleNamespace(Watch=FakeWatch))
    monkeypatch.setattr(observer_module, "sleep", lambda seconds: checkpoint())
    return scripts, calls


async def _until(condition):
    with fail_after(2):
        while not condition():
            await sleep(0.001)


@pytest.mark.anyio
async def test_watch_records_events_and_recovers_from_interruptions(streams):
    scripts, calls = streams
    # The re-list after the expired watch shows l1 as it is now.
    api = FakeApi({"leases": [[_obj("l0", "50")], [_obj("l1", "110")]]})
    observer = Observer(api, "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    for name in ("l0", "l1"):
        observer.track_lease(name)
    scripts["leases"] = [
        [
            {"type": "ADDED", "raw_object": _obj("l1", "105")},
            {"type": "BOOKMARK", "raw_object": {"metadata": {"resourceVersion": "106"}}},
            ApiException(status=410, reason="Gone"),
        ],
        [TimeoutError()],
        [aiohttp.ClientPayloadError()],
        [{"type": "MODIFIED", "raw_object": _obj("l1", "120", ended=True)}],
    ]
    async with create_task_group() as tg:
        await tg.start(observer._watch, "leases")
        await _until(lambda: len(calls) == 5)
        tg.cancel_scope.cancel()

    # Each watch resumes from the newest resourceVersion: initial list, bookmark lost to the 410, re-list, last event.
    assert [kwargs["resource_version"] for _, kwargs in calls] == ["101", "102", "102", "102", "120"]
    assert all(kwargs["allow_watch_bookmarks"] for _, kwargs in calls)
    assert all(kwargs["_request_timeout"] > kwargs["timeout_seconds"] for _, kwargs in calls)
    assert observer.gaps == 1
    assert observer.interruptions == 2
    # l0 is missing from the re-list, so it was deleted during the gap.
    assert [(e.type, e.synthetic) for e in observer.history("leases", "l0")] == [("LISTED", False), ("DELETED", True)]
    assert [(e.type, e.synthetic) for e in observer.history("leases", "l1")] == [
        ("ADDED", False),
        ("LISTED", True),
        ("MODIFIED", False),
    ]
    assert observer.seq == 5


@pytest.mark.anyio
async def test_relist_reports_deletions_only_for_objects_still_tracked():
    observer = Observer(FakeApi({"leases": [[_obj("l3", "110")]]}), "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    for name in ("l0", "l1", "l2"):
        observer.track_lease(name)
        observer.record("leases", "ADDED", _obj(name, "50"))
    observer.track_lease("l3")
    observer.forget("leases", "l1")
    observer.record("leases", "DELETED", _obj("l2", "102"))
    assert await observer._list("leases", synthetic=True) == "101"
    assert [(e.type, e.synthetic) for e in observer.history("leases", "l0")] == [("ADDED", False), ("DELETED", True)]
    assert observer.history("leases", "l1") == []
    assert [e.type for e in observer.history("leases", "l2")] == ["ADDED", "DELETED"]
    assert [(e.type, e.synthetic) for e in observer.history("leases", "l3")] == [("LISTED", True)]


@pytest.mark.anyio
async def test_transient_errors_are_retried_with_backoff(streams, monkeypatch):
    scripts, calls = streams
    delays = []

    def backoff(seconds):
        delays.append(seconds)
        return sleep(seconds / 1000)

    monkeypatch.setattr(observer_module, "sleep", backoff)
    # The re-list after the expired watch fails once.
    api = FakeApi({"leases": [[], ApiException(status=500, reason="Internal"), [_obj("l1", "110")]]})
    observer = Observer(api, "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    observer.track_lease("l1")
    scripts["leases"] = [
        [ApiException(status=503, reason="Unavailable")],
        [ApiException(status=429, reason="Too Many Requests")],
        [aiohttp.ClientConnectionError()],
        [ApiException(status=410, reason="Gone")],
        [{"type": "MODIFIED", "raw_object": _obj("l1", "120")}],
        # An event resets the backoff.
        [ApiException(status=503, reason="Unavailable")],
    ]
    async with create_task_group() as tg:
        await tg.start(observer._watch, "leases")
        await _until(lambda: len(calls) == 7)
        tg.cancel_scope.cancel()
    assert delays == [1, 2, 4, 8, 1]
    assert (observer.interruptions, observer.gaps) == (5, 1)
    assert observer.downtime >= sum(delays) / 1000
    assert [(e.type, e.synthetic) for e in observer.history("leases", "l1")] == [("LISTED", True), ("MODIFIED", False)]


@pytest.mark.anyio
async def test_persistent_errors_end_the_watch_after_the_last_retry(streams):
    scripts, _ = streams
    observer = Observer(FakeApi({}), "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    scripts["clients"] = [[ApiException(status=503, reason="Unavailable")] for _ in range(6)]
    with pytest.raises(ApiException, match="Unavailable"):
        await observer._watch("clients", task_status=TASK_STATUS_IGNORED)
    assert observer.interruptions == 5
    assert observer.unavailable
    assert scripts["clients"] == []


@pytest.mark.anyio
async def test_other_api_errors_end_the_watch(streams):
    scripts, _ = streams
    observer = Observer(FakeApi({}), "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    scripts["clients"] = [[ApiException(status=403, reason="Forbidden")]]
    with pytest.raises(ApiException, match="Forbidden"):
        await observer._watch("clients", task_status=TASK_STATUS_IGNORED)
    assert observer.gaps == 0


@pytest.mark.anyio
async def test_run_lists_every_plural_before_reporting_started(streams):
    _, calls = streams
    api = FakeApi({plural: [[_obj(f"{plural}-1", "1")]] for plural in PLURALS})
    observer = Observer(api, "perf", "run=r1")  # ty: ignore[invalid-argument-type]
    observer.track_lease("leases-1")
    async with create_task_group() as tg:
        await tg.start(observer.run)
        assert api.listed == list(PLURALS)
        assert all(observer.latest(plural, f"{plural}-1") for plural in PLURALS)
        await _until(lambda: len(calls) == len(PLURALS))
        tg.cancel_scope.cancel()
