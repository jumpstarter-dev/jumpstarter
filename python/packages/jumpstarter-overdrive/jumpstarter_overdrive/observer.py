import logging
import time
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

logger = logging.getLogger(__name__)

PLURALS = ("clients", "exporters", "leases")
OBSERVATION_METHOD = "k8s-watch"
# The API server ends each watch after this long; we resume from the last resourceVersion.
_WATCH_SECONDS = 300


class UnobservedError(Exception):
    """The matching state was only seen in a re-list after a watch gap, so its timing is unknown."""


class ConditionFailedError(Exception):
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
        self._history: dict[tuple[str, str], list[ObservedEvent]] = defaultdict(list)
        self._changed = Event()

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
        self._history[(plural, obj["metadata"]["name"])].append(event)
        self._changed.set()
        self._changed = Event()
        return event

    def forget(self, plural: str, name: str) -> None:
        self._history.pop((plural, name), None)

    def history(self, plural: str, name: str) -> list[ObservedEvent]:
        return self._history.get((plural, name), [])

    def latest(self, plural: str, name: str) -> ObservedEvent | None:
        history = self._history.get((plural, name))
        return history[-1] if history else None

    async def wait(
        self,
        plural: str,
        name: str,
        predicate: Predicate,
        *,
        after: int,
        timeout: float,
        fail: Predicate | None = None,
    ) -> ObservedEvent:
        """Return the first event for the object, newer than ``after``, that matches ``predicate``.

        Raises ConditionFailedError if ``fail`` matches first, UnobservedError if the match came from a
        re-list, and TimeoutError after ``timeout`` seconds.
        """
        index = 0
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
                        if event.synthetic:
                            raise UnobservedError(f"{plural}/{name} changed during a watch gap")
                        return event
                index = len(history)
                await changed.wait()

    async def run(self, *, task_status: TaskStatus[None]) -> None:
        async with create_task_group() as tg:
            for plural in PLURALS:
                await tg.start(self._watch, plural)
            task_status.started()

    async def _list(self, plural: str, synthetic: bool) -> str:
        result = await self.api.list_namespaced_custom_object(
            "jumpstarter.dev", "v1alpha1", self.namespace, plural, label_selector=self.label_selector
        )
        for obj in result["items"]:
            # A re-list cannot show deletions or intermediate states; record what it shows as synthetic.
            self.record(plural, "LISTED", obj, synthetic=synthetic)
        return result["metadata"]["resourceVersion"]

    async def _watch(self, plural: str, *, task_status: TaskStatus[None]) -> None:
        resource_version = await self._list(plural, synthetic=False)
        task_status.started()
        while True:
            w = watch.Watch()
            try:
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
                    ):
                        if event["type"] != "BOOKMARK":
                            self.record(plural, event["type"], event["raw_object"])
                        resource_version = w.resource_version or resource_version
            except ApiException as e:
                if e.status != 410:
                    raise
                # Our resourceVersion is too old: events between it and now are lost.
                self.gaps += 1
                logger.warning("Watch on %s expired; re-listing (gap %d)", plural, self.gaps)
                resource_version = await self._list(plural, synthetic=True)
            except (TimeoutError, aiohttp.ClientError) as e:
                # Resuming from our resourceVersion replays what we missed, so this is not a gap.
                logger.warning("Watch on %s interrupted (%s); resuming", plural, e)
                await sleep(1)


def condition_true(obj: dict[str, Any], type: str) -> bool:
    return any(c.get("type") == type and c.get("status") == "True" for c in obj.get("status", {}).get("conditions", []))


def describe(obj: dict[str, Any]) -> str:
    status = obj.get("status", {})
    conditions = ", ".join(
        f"{c.get('type')}={c.get('status')} ({c.get('reason')}: {c.get('message')})"
        for c in status.get("conditions", [])
    )
    return conditions or str(status)
