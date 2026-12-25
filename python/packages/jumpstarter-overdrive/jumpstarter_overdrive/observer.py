import logging
import time
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp
from anyio import Event, create_task_group, fail_after, sleep
from anyio.abc import TaskStatus
from kubernetes_asyncio import watch
from kubernetes_asyncio.client import CustomObjectsApi
from kubernetes_asyncio.client.exceptions import ApiException

from .cluster import POOL_LABEL, REQUEST_TIMEOUT

logger = logging.getLogger(__name__)

PLURALS = ("clients", "exporters", "leases")
OBSERVATION_METHOD = "k8s-watch"
# The API server ends each watch after this long; we resume from the last resourceVersion.
_WATCH_SECONDS = 300
# Backoff before each retry of a failed watch or re-list; failing once more after the last one ends the run.
_RETRY_DELAYS = (1, 2, 4, 8, 16)


class UnobservedError(Exception):
    """The matching state was only seen in a re-list after a watch gap, so its timing is unknown."""


class ConditionFailedError(Exception):
    pass


class ObserverUnavailableError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ObservedEvent:
    seq: int
    monotonic: float
    utc: str
    type: str
    obj: dict[str, Any]
    synthetic: bool = False  # produced by a re-list, not delivered by the watch


Predicate = Callable[[ObservedEvent], bool]


def for_uid(uid: str, predicate: Predicate) -> Predicate:
    """Wrap ``predicate`` so only events for the object carrying ``uid`` match.

    Watch and re-list events both carry the object's body, so the identity check also holds
    for synthetic events; a same-name replacement can no longer supply another object's timing.
    """

    def matched(event: ObservedEvent) -> bool:
        return predicate(event) and event.obj.get("metadata", {}).get("uid") == uid

    return matched


class Observer:
    """Watches run-owned Jumpstarter objects and lets workers wait for states with exact receipt times.

    Every event gets a global sequence number. A worker notes ``seq`` before acting and then waits for
    a matching event with a higher number, so an event that arrives before the wait starts is not lost.
    """

    def __init__(self, api: CustomObjectsApi, namespace: str, label_selector: str):
        self.api = api
        self.namespace = namespace
        self.label_selector = label_selector
        self.seq = 0
        self.gaps = 0
        self.interruptions = 0
        self.downtime = 0.0
        self._interrupted_at: dict[str, float] = {}
        self.unavailable = False
        self._history: dict[tuple[str, str], list[ObservedEvent]] = defaultdict(list)
        self._active_leases: set[str] = set()
        # Exporter names a churn pool still tracks, and the pools that opted into per-cycle forgetting.
        self._active_exporters: set[str] = set()
        self._churn_pools: set[str] = set()
        # Names each plural's events show as existing, so a re-list can tell which were deleted.
        self._live: dict[str, set[str]] = defaultdict(set)
        self._changed = Event()
        self._retired_pools: set[str] = set()

    def watch_stats(self) -> dict[str, float]:
        """Run totals of what may have hidden or delayed events, so samples taken meanwhile aren't trusted blindly."""
        now = time.monotonic()
        return {
            "watch_gaps": self.gaps,
            "watch_interruptions": self.interruptions,
            "watch_downtime_seconds": self.downtime + sum(now - start for start in self._interrupted_at.values()),
        }

    def record(self, plural: str, type: str, obj: dict[str, Any], synthetic: bool = False) -> ObservedEvent:
        self.seq += 1
        event = ObservedEvent(
            seq=self.seq,
            monotonic=time.monotonic(),
            utc=datetime.now(UTC).isoformat(),
            type=type,
            obj=obj,
            synthetic=synthetic,
        )
        metadata = obj["metadata"]
        if metadata.get("labels", {}).get(POOL_LABEL) in self._retired_pools:
            return event
        name = metadata["name"]
        if plural == "leases" and name not in self._active_leases:
            return event
        # Churn pools forget exporters per cycle while the pool keeps running; accept only active names
        # so a late event cannot recreate forgotten history. Fixed pools never opt in.
        if (
            plural == "exporters"
            and metadata.get("labels", {}).get(POOL_LABEL) in self._churn_pools
            and name not in self._active_exporters
        ):
            return event
        self._history[(plural, name)].append(event)
        if type == "DELETED":
            self._live[plural].discard(name)
        else:
            self._live[plural].add(name)
        self._notify()
        return event

    def _notify(self) -> None:
        self._changed.set()
        self._changed = Event()

    def track_lease(self, name: str) -> None:
        # Lease names are unique, so accepting only active names needs no tombstones.
        self._active_leases.add(name)

    def track_exporter(self, name: str, pool: str) -> None:
        """Accept this churn pool's exporter events only while the name is active (no per-object tombstones)."""
        self._churn_pools.add(pool)
        self._active_exporters.add(name)

    def forget(self, plural: str, name: str) -> None:
        if plural == "leases":
            self._active_leases.discard(name)
        if plural == "exporters":
            self._active_exporters.discard(name)
        self._history.pop((plural, name), None)
        self._live[plural].discard(name)

    def retire_pool(self, pool: str) -> None:
        """Discard late churn events without retaining a tombstone per object."""
        self._retired_pools.add(pool)
        for plural, name in list(self._history):
            if self._history[plural, name][-1].obj["metadata"].get("labels", {}).get(POOL_LABEL) == pool:
                self.forget(plural, name)

    def history(self, plural: str, name: str) -> list[ObservedEvent]:
        return self._history.get((plural, name), [])

    def latest(self, plural: str, name: str) -> ObservedEvent | None:
        history = self._history.get((plural, name))
        return history[-1] if history else None

    async def wait_until(self, ready: Callable[[], bool], *, timeout: float) -> None:
        with fail_after(timeout):
            while not ready():
                if self.unavailable:
                    raise ObserverUnavailableError("watch confirmation unavailable")
                await self._changed.wait()

    async def wait(
        self,
        plural: str,
        name: str,
        predicate: Predicate,
        *,
        after: int,
        timeout: float,
        fail: Predicate | None = None,
        timed: bool = True,
    ) -> ObservedEvent:
        """Return the first event for the object, newer than ``after``, that matches ``predicate``.

        Raises ConditionFailedError if ``fail`` matches first, UnobservedError if the match came from a
        re-list (unless ``timed`` is false: the caller only needs the state, not when it was reached),
        and TimeoutError after ``timeout`` seconds.
        """
        index = bisect_right(self.history(plural, name), after, key=lambda event: event.seq)
        with fail_after(timeout):
            while True:
                changed = self._changed
                history = self._history.get((plural, name), [])
                for event in history[index:]:
                    if event.seq <= after:
                        continue
                    if fail is not None and fail(event):
                        raise ConditionFailedError(f"{plural}/{name}: {describe(event.obj)}")
                    if predicate(event):
                        if event.synthetic and timed:
                            raise UnobservedError(f"{plural}/{name} changed during a watch gap")
                        return event
                index = len(history)
                if self.unavailable:
                    raise ObserverUnavailableError("watch confirmation unavailable")
                await changed.wait()

    async def run(self, *, task_status: TaskStatus[None]) -> None:
        async with create_task_group() as tg:
            for plural in PLURALS:
                await tg.start(self._watch, plural)
            task_status.started()

    async def _list(self, plural: str, synthetic: bool) -> str:
        result = await self.api.list_namespaced_custom_object(
            "jumpstarter.dev",
            "v1alpha1",
            self.namespace,
            plural,
            label_selector=self.label_selector,
            _request_timeout=REQUEST_TIMEOUT,
        )
        listed = set()
        for obj in result["items"]:
            # A re-list cannot show intermediate states; record what it shows as synthetic.
            self.record(plural, "LISTED", obj, synthetic=synthetic)
            listed.add(obj["metadata"]["name"])
        # Known objects missing from a re-list were deleted during the gap.
        for name in self._live[plural] - listed:
            self.record(plural, "DELETED", self._history[(plural, name)][-1].obj, synthetic=True)
        return result["metadata"]["resourceVersion"]

    async def _watch(self, plural: str, *, task_status: TaskStatus[None]) -> None:
        try:
            await self._watch_stream(plural, task_status=task_status)
        except Exception:
            self.unavailable = True
            self._notify()
            raise
        finally:
            self._settle_downtime(plural)

    def _settle_downtime(self, plural: str) -> None:
        if (start := self._interrupted_at.pop(plural, None)) is not None:
            self.downtime += time.monotonic() - start

    async def _watch_stream(self, plural: str, *, task_status: TaskStatus[None]) -> None:
        resource_version: str | None = await self._list(plural, synthetic=False)
        task_status.started()
        failures = 0
        while True:
            try:
                if resource_version is None:
                    resource_version = await self._list(plural, synthetic=True)
                self._settle_downtime(plural)
                w = watch.Watch()
                async with w:
                    async for event in w.stream(
                        self.api.list_namespaced_custom_object,
                        "jumpstarter.dev",
                        "v1alpha1",
                        self.namespace,
                        plural,
                        label_selector=self.label_selector,
                        resource_version=resource_version,
                        allow_watch_bookmarks=True,
                        timeout_seconds=_WATCH_SECONDS,
                        _request_timeout=_WATCH_SECONDS + REQUEST_TIMEOUT,
                    ):
                        failures = 0
                        if event["type"] != "BOOKMARK":
                            self.record(plural, event["type"], event["raw_object"])
                        resource_version = w.resource_version or resource_version
                failures = 0
            except ApiException as e:
                if e.status == 410:
                    # Our resourceVersion is too old: events between it and now are lost.
                    self.gaps += 1
                    logger.warning("Watch on %s expired; re-listing (gap %d)", plural, self.gaps)
                    resource_version = None
                    continue
                if e.status is None or (e.status != 429 and e.status < 500):
                    raise
                failures = await self._backoff(plural, e, failures)
            except (TimeoutError, aiohttp.ClientError) as e:
                # Resuming from our resourceVersion replays what we missed, so this is not a gap.
                failures = await self._backoff(plural, e, failures)

    async def _backoff(self, plural: str, error: Exception, failures: int) -> int:
        """Count an interruption and wait before retrying; after the last retry, the error ends the watch."""
        self._interrupted_at.setdefault(plural, time.monotonic())
        if failures == len(_RETRY_DELAYS):
            raise error
        self.interruptions += 1
        logger.warning("Watch on %s interrupted (%s); retrying in %ds", plural, error, _RETRY_DELAYS[failures])
        await sleep(_RETRY_DELAYS[failures])
        return failures + 1


def condition_true(obj: dict[str, Any], type: str) -> bool:
    return any(c.get("type") == type and c.get("status") == "True" for c in obj.get("status", {}).get("conditions", []))


def describe(obj: dict[str, Any]) -> str:
    status = obj.get("status", {})
    conditions = ", ".join(
        f"{c.get('type')}={c.get('status')} ({c.get('reason')}: {c.get('message')})"
        for c in status.get("conditions", [])
    )
    return conditions or str(status)
