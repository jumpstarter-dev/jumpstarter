import json
import logging
import math
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
from anyio import TASK_STATUS_IGNORED, Event, Lock, create_task_group, move_on_after, sleep
from anyio.abc import TaskStatus
from kubernetes_asyncio.client import CoreV1Api
from kubernetes_asyncio.client.exceptions import ApiException

from .config import RunConfig
from .controller_metrics import Scrape, parse, summarize_controllers
from .timeseries import Sample, summarize
from jumpstarter.common.http import client_session

logger = logging.getLogger(__name__)

# How often pods are listed when the controller is not being scraped.
_DISCOVERY_SECONDS = 10.0
_REQUEST_TIMEOUT = 10
# Windows shorter than this many monitoring intervals have only a few samples, so resource figures are coarse.
_MIN_WINDOW_INTERVALS = 5
# Summary field -> (metric, extra selector, is a counter, the label telling a pod's series apart).
# Network is a pod-level metric: series are told apart by interface, so it is counted once per pod.
_RESOURCES = {
    "cpu_cores": ("container_cpu_usage_seconds_total", ',container!="",container!="POD"', True, "container"),
    "memory_bytes": ("container_memory_working_set_bytes", ',container!="",container!="POD"', False, "container"),
    "network_receive_bytes_per_second": ("container_network_receive_bytes_total", "", True, "interface"),
    "network_transmit_bytes_per_second": ("container_network_transmit_bytes_total", "", True, "interface"),
}


def unavailable(reason: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason}


def _utc(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def _reason(e: Exception) -> str:
    if isinstance(e, ApiException):
        return f"Kubernetes API: {e.status} {e.reason}"
    return f"{type(e).__name__}: {e}"


def _redact(message: str, token: str | None) -> str:
    if token:
        # A gateway that echoes the bearer token inside a *successful* response would otherwise
        # persist it into the unavailable reasons, summary.json and report.md, which are shareable.
        message = message.replace(token, "<redacted>")
    return message


def coverage(value: Any) -> float:
    """The lowest coverage of any metric summary nested in the value; unavailable ones count as 0."""
    if isinstance(value, list):
        return min((coverage(v) for v in value), default=1.0)
    if not isinstance(value, dict):
        return 1.0
    if "coverage" in value or value.get("status") == "unavailable":
        return value.get("coverage", 0.0)
    return min((coverage(v) for v in value.values()), default=1.0)


def _write_jsonl(path: Path, lines: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


@dataclass
class Pod:
    component: str
    namespace: str
    name: str
    uid: str
    first_seen: float
    last_seen: float
    created: float = -math.inf
    absent_since: float = math.inf


class Monitor:
    """Collects controller and router metrics for each repetition's measurement window.

    Pods are listed periodically, so replicas replaced during a run are included. Controller metrics are
    scraped as the run goes; resource metrics are queried from Prometheus after each window. Failures
    are reported as unavailable with a reason, never as zero usage, and never fail the run.
    """

    def __init__(self, config: RunConfig, core: CoreV1Api):
        self.core = core
        self.components = {
            name: (component.namespace or config.cluster.namespace, component.selector)
            for name, component in config.components
        }
        self.monitoring = config.monitoring
        self.scraping = config.controller_metrics
        self.period = self.scraping.interval if self.scraping else _DISCOVERY_SECONDS
        self.pods: dict[str, Pod] = {}
        self.scrapes: dict[str, list[Scrape]] = defaultdict(list)
        self.scrape_errors: list[tuple[float, str]] = []
        self._discovered = 0.0
        self._discovery_errors: dict[str, str] = {}
        self._last_error: str | None = None
        self._scrape_finished = Event()
        self._last_scrape_started = -math.inf
        # run() and collect() list pods; the lock serializes listing and applying, so a listing that
        # started before a pod existed cannot mark a pod absent after a newer listing discovered it.
        self._discover_lock = Lock()

    def permissions(self) -> list[tuple[str, str, str]]:
        """(namespace, resource, verb) needed by the configured collection."""
        if not (self.monitoring or self.scraping):
            return []
        needed = [(namespace, "pods", "list") for namespace in sorted({ns for ns, _ in self.components.values()})]
        if self.scraping:
            needed.append((self.components["controller"][0], "pods/proxy", "get"))
        return needed

    async def run(self, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED) -> None:
        task_status.started()
        if not (self.monitoring or self.scraping):
            return
        while True:
            await self._discover()
            if self.scraping:
                started = time.monotonic()
                await self._scrape()
                self._last_scrape_started = started
                self._scrape_finished.set()
                self._scrape_finished = Event()
            await sleep(self.period)

    def _safe_reason(self, e: Exception) -> str:
        """The failure reason with the configured monitoring token redacted.

        Every reason that is logged or persisted goes through here: a gateway echoing the
        token inside a successful response must not reach the logs, summary.json or report.md.
        """
        token = None
        if self.monitoring is not None and self.monitoring.token_env:
            token = os.environ.get(self.monitoring.token_env)
        return _redact(_reason(e), token)

    def _warn(self, message: str) -> None:
        if message != self._last_error:
            logger.warning("%s", message)
        self._last_error = message

    # shortcut: a pod that lives less than one period between listings is missed; watch pods if that matters.
    async def _discover(self) -> None:
        """List the component pods. A failed listing is a gap, and keeps the pods already known."""
        async with self._discover_lock:
            now = time.time()
            for component, (namespace, selector) in self.components.items():
                listed_at = time.time()
                try:
                    result = await self.core.list_namespaced_pod(
                        namespace, label_selector=selector, _request_timeout=_REQUEST_TIMEOUT
                    )
                except Exception as e:  # noqa: BLE001 - collection gaps are reported, not fatal
                    reason = self._safe_reason(e)
                    self._discovery_errors[component] = reason
                    self._warn(f"listing {component} pods failed: {reason}")
                    continue
                self._discovery_errors.pop(component, None)
                present = {
                    item.metadata.uid for item in result.items if item.status.phase not in {"Failed", "Succeeded"}
                }
                for pod in self.pods.values():
                    if pod.component == component and pod.uid not in present:
                        pod.absent_since = min(pod.absent_since, time.time())
                for item in result.items:
                    if item.status.phase != "Running":
                        continue
                    uid = item.metadata.uid
                    pod = self.pods.setdefault(uid, Pod(component, namespace, item.metadata.name, uid, now, now))
                    if created := getattr(item.metadata, "creation_timestamp", None):
                        pod.created = min(created.timestamp(), listed_at)
                    pod.last_seen = now
                    # A UID that returns as Running reopens its lifetime: a closed lifetime
                    # would silently exclude a live replica from scrapes and windows.
                    pod.absent_since = math.inf
            self._discovered = now

    async def _scrape(self) -> None:
        assert self.scraping is not None
        # A snapshot: a listing that adds pods may run while this awaits a scrape.
        for pod in list(self.pods.values()):
            # Without a fresh listing, keep trying pods that were not already confirmed gone.
            if (
                pod.component != "controller"
                or math.isfinite(pod.absent_since)
                or (pod.last_seen != self._discovered and "controller" not in self._discovery_errors)
            ):
                continue
            try:
                text = await self.core.connect_get_namespaced_pod_proxy_with_path(
                    f"{pod.name}:{self.scraping.port}", pod.namespace, "metrics", _request_timeout=_REQUEST_TIMEOUT
                )
                self.scrapes[pod.uid].append((time.time(), parse(text)))
            except Exception as e:  # noqa: BLE001 - a failed scrape is a gap in the samples
                message = f"scraping {pod.name} failed: {self._safe_reason(e)}"
                self.scrape_errors.append((time.time(), message))
                self._warn(message)

    def _pods_in(self, component: str, start: float, end: float) -> list[Pod]:
        return [
            pod
            for pod in self.pods.values()
            if pod.component == component and pod.created < end and pod.absent_since > start
        ]

    async def wait_for_samples(self, window: tuple[float, float] | None) -> None:
        """Give the monitoring source time to store the sample that closes the window (monotonic time).

        Call it while the load is idle, so that sample doesn't include later work such as cleanup.
        """
        if window is None:
            return

        async def controller() -> None:
            with move_on_after(self.period + _REQUEST_TIMEOUT):
                while self._last_scrape_started < window[1]:
                    await self._scrape_finished.wait()

        async with create_task_group() as tg:
            if self.scraping:
                tg.start_soon(controller)
            if self.monitoring:
                await sleep(max(0.0, window[1] + self.monitoring.interval - time.monotonic()))

    async def collect(
        self, window: tuple[float, float] | None, samples_path: Path, cleanup_started: float | None = None
    ) -> dict[str, Any]:
        """Summaries for one repetition's measurement window, given in monotonic time.

        The raw samples of all pods go to one file, each record tagged with its kind, component and pod.
        ``cleanup_started`` (unix time) excludes later samples from every window: cleanup work must not
        enter the measurement, and the uncovered tail is reported as missing coverage.
        """
        resources = unavailable("monitoring is not configured")
        controller = unavailable("controller_metrics is not configured")
        if window is None:
            reason = "no measurement window: the repetition ended before measuring"
            return {
                "resource_metrics": unavailable(reason) if self.monitoring else resources,
                "controller_metrics": unavailable(reason) if self.scraping else controller,
            }
        offset = time.time() - time.monotonic()
        start, end = window[0] + offset, window[1] + offset
        cutoff = cleanup_started if cleanup_started is not None else math.inf
        records: list[tuple[float, dict[str, Any]]] = []
        if self.scraping:
            try:
                controller = self._controller_metrics(start, end, samples_path.name, records, cutoff)
            except Exception as e:  # noqa: BLE001 - reported as unavailable rather than failing the run
                reason = self._safe_reason(e)
                logger.warning("controller metrics unavailable: %s", reason)
                controller = unavailable(reason)
        if self.monitoring:
            resources = await self._resource_metrics(start, end, samples_path.name, records, cutoff)
            needed = _MIN_WINDOW_INTERVALS * self.monitoring.interval
            if resources["status"] != "unavailable" and end - start < needed:
                resources["warnings"] = [
                    (
                        f"the measurement window ({end - start:.0f}s) is shorter than {needed:.0f}s "
                        f"({_MIN_WINDOW_INTERVALS} monitoring intervals), so resource figures are coarse"
                    )
                ]
        if records:
            try:
                _write_jsonl(samples_path, [line for _, line in sorted(records, key=lambda r: r[0])])
            except OSError as e:
                # The summaries still hold; only the raw samples they point to are missing.
                logger.warning("writing %s failed: %s", samples_path, e)
                for section in (resources, controller):
                    section["samples_error"] = f"writing {samples_path.name} failed: {e.strerror or e}"
        return {"resource_metrics": resources, "controller_metrics": controller}

    async def _resource_metrics(
        self, start: float, end: float, samples_file: str, records: list[tuple[float, dict[str, Any]]], cutoff: float
    ) -> dict[str, Any]:
        assert self.monitoring is not None
        window = {"window_utc": [_utc(start), _utc(end)]}
        await self._discover()
        components = {}
        for name in self.components:
            try:
                components[name] = await self._component_resources(name, start, end, samples_file, records, cutoff)
            except Exception as e:  # noqa: BLE001 - reported as unavailable rather than failing the run
                reason = self._safe_reason(e)
                logger.warning("%s resource metrics unavailable: %s", name, reason)
                components[name] = unavailable(reason)
        statuses = {c["status"] for c in components.values()}
        if statuses == {"unavailable"}:
            return unavailable("; ".join(f"{name}: {c['reason']}" for name, c in components.items())) | window
        return {
            "status": "complete" if statuses == {"complete"} else "partial",
            "source": "prometheus",
            **window,
            "samples_file": samples_file,
            "components": components,
        }

    async def _query(self, query: str, at: float) -> list[dict[str, Any]]:
        assert self.monitoring is not None
        token = os.environ.get(self.monitoring.token_env) if self.monitoring.token_env else None
        async with (
            client_session(
                headers={"Authorization": f"Bearer {token}"} if token else None,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as session,
            session.get(
                f"{self.monitoring.url.rstrip('/')}/api/v1/query",
                params={"query": query, "time": f"{at:.3f}"},
                ssl=self.monitoring.verify_tls,
                # A redirect must never carry the token to another endpoint, so authenticated
                # queries are not followed; anonymous ones keep aiohttp's default.
                allow_redirects=not token,
            ) as response,
        ):
            try:
                body = await response.json(content_type=None)
            except ValueError:
                body = {}
            if response.status != 200 or body.get("status") != "success":
                error = f"Prometheus query failed: HTTP {response.status} {body.get('error', '')}".strip()
                if token:
                    if 300 <= response.status < 400:
                        error += "; redirects are not followed when a token is configured"
                    # A gateway that echoes request headers would otherwise persist the bearer token
                    # into the unavailable reason, summaries and report.md, which are shareable.
                    error = _redact(error, token)
                raise RuntimeError(error)
            return body["data"]["result"]

    def _no_pods_reason(self, component: str) -> str:
        namespace, selector = self.components[component]
        reason = f"no running pods match {selector} in namespace {namespace}"
        if error := self._discovery_errors.get(component):
            reason += f"; listing pods failed: {error}"
        return reason

    async def _component_resources(  # noqa: C901 - keep attribution and raw rows adjacent to aggregation
        self,
        component: str,
        start: float,
        end: float,
        samples_file: str,
        records: list[tuple[float, dict[str, Any]]],
        cutoff: float,
    ) -> dict[str, Any]:
        assert self.monitoring is not None
        # The same redaction as every other persisted string: a gateway echoing the bearer into
        # an accepted series' label must not reach the shareable samples file.
        token = os.environ.get(self.monitoring.token_env) if self.monitoring.token_env else None
        namespace, selector = self.components[component]
        pods = self._pods_in(component, start, end)
        if not pods:
            return unavailable(self._no_pods_reason(component))
        max_gap = 2 * self.monitoring.interval
        # Raw samples from one interval before the window to one after, so the edges are covered.
        at, seconds = end + max_gap, math.ceil(end - start + 2 * max_gap)
        by_name: dict[str, dict[str, Pod]] = defaultdict(dict)
        for pod in self.pods.values():
            if pod.component == component:
                by_name[pod.name][pod.uid] = pod
        names = "|".join(re.escape(name) for name in sorted({pod.name for pod in pods}))
        expected_uids = {pod.uid for pod in pods}
        series: dict[str, dict[str, dict[str, list[Sample]]]] = defaultdict(lambda: defaultdict(dict))
        lines: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
        ambiguous: set[str] = set()
        for field, (metric, extra, _, key) in _RESOURCES.items():
            query = f'{metric}{{namespace="{namespace}",pod=~`{names}`{extra}}}[{seconds}s]'
            for result in await self._query(query, at):
                labels = result["metric"]
                name = labels.get("pod", "")
                candidates = by_name.get(name, {})
                if not candidates:
                    continue
                uid = labels.get("uid") or labels.get("pod_uid")
                pod = candidates.get(uid) if uid else None
                if not uid and len(candidates) == 1:
                    pod = next(iter(candidates.values()))
                if (uid and pod is None) or (pod is not None and pod.uid not in expected_uids):
                    continue
                # Group by the provider's label as received: two distinct labels that redact
                # identically must stay separate series, or their counters would merge. The
                # token redaction applies only to the persisted row below.
                part = labels.get(key, "")
                # A restarted container is a new series under the same name; merged, its reset is visible.
                if pod is None:
                    ambiguous.add(name)
                samples = series[pod.uid][field].setdefault(part, []) if pod else None
                for t, value in result["values"]:
                    t, v = float(t), float(value)
                    # Cleanup work after the cutoff must not enter the measurement via interpolation.
                    if math.isfinite(v) and t <= cutoff:
                        if samples is not None:
                            samples.append((t, v))
                        line = {
                            "time_utc": _utc(t),
                            "kind": "resource",
                            "component": component,
                            "namespace": namespace,
                            "pod": name,
                            "uid": pod.uid if pod else None,
                            "metric": metric,
                            key: _redact(part, token),
                            "value": v,
                        }
                        if pod is None:
                            line["candidate_uids"] = sorted(candidates)
                            records.append((t, line))
                        else:
                            lines[pod.uid].append((t, line))
        replicas = []
        for pod in pods:
            entry: dict[str, Any] = {"pod": pod.name, "namespace": namespace, "uid": pod.uid}
            entry["samples_file"] = samples_file if lines[pod.uid] else None
            records += lines[pod.uid]
            for field, (_, _, counter, _) in _RESOURCES.items():
                parts = list(series[pod.uid][field].values())
                entry[field] = summarize(parts, start, end, counter=counter, max_gap=max_gap)
            replicas.append(entry)
        aggregate = {
            field: summarize(
                [],
                start,
                end,
                counter=counter,
                max_gap=max_gap,
                expected=[(p.created, p.absent_since, list(series[p.uid][field].values())) for p in pods],
            )
            for field, (_, _, counter, _) in _RESOURCES.items()
        }
        return {
            "status": "complete" if not ambiguous and coverage(aggregate) >= 1 else "partial",
            "namespace": namespace,
            "selector": selector,
            "aggregate": aggregate,
            "replicas": replicas,
            "ambiguous_pods": sorted(ambiguous),
        }

    def _controller_metrics(
        self, start: float, end: float, samples_file: str, records: list[tuple[float, dict[str, Any]]], cutoff: float
    ) -> dict[str, Any]:
        assert self.scraping is not None
        max_gap = 2 * self.scraping.interval
        pods, scrapes = [], []
        for pod in self._pods_in("controller", start, end):
            # Scrapes after cleanup started measure teardown, not the window.
            mine = [s for s in self.scrapes.get(pod.uid, []) if start - max_gap <= s[0] <= min(end + max_gap, cutoff)]
            entry = {"pod": pod.name, "namespace": pod.namespace, "uid": pod.uid, "scrapes": len(mine)}
            usable = [(t, 1.0) for t, values in mine if values]
            lifetime = (max(start, pod.created), min(end, pod.absent_since))
            entry["coverage"] = coverage(summarize([usable], *lifetime, counter=False, max_gap=max_gap))
            if mine:
                records += [
                    (
                        t,
                        {
                            "time_utc": _utc(t),
                            "kind": "controller",
                            "component": pod.component,
                            "namespace": pod.namespace,
                            "pod": pod.name,
                            "uid": pod.uid,
                            "series": s,
                        },
                    )
                    for t, s in mine
                ]
                entry["samples_file"] = samples_file
            pods.append(entry)
            scrapes.append(mine)
            # Later windows start after this one ends. Keep the normal carry-over: a scrape taken
            # during this repetition's cleanup may be the next one's only baseline near its start,
            # and each window applies its own cleanup-start cutoff to what it uses.
            self.scrapes[pod.uid] = [s for s in self.scrapes.get(pod.uid, []) if s[0] >= end - max_gap]
        errors = [message for t, message in self.scrape_errors if start - max_gap <= t <= end + max_gap]
        controllers = summarize_controllers(scrapes, start, end, max_gap)
        if not controllers:
            reason = errors[-1] if errors else "no controller metrics scraped during the window"
            return unavailable(reason) | {"pods": pods}
        return {
            "status": "complete" if coverage(controllers) >= 1 and coverage(pods) >= 1 else "partial",
            "source": f"pod proxy :{self.scraping.port}/metrics",
            "window_utc": [_utc(start), _utc(end)],
            "interval_seconds": self.scraping.interval,
            "pods": pods,
            "scrape_errors": errors,
            "controllers": controllers,
        }
