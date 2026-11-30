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
from anyio import TASK_STATUS_IGNORED, sleep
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
        self._last_error: str | None = None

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
            try:
                await self._discover()
            except Exception as e:  # noqa: BLE001 - collection gaps are reported, not fatal
                self._warn(f"listing component pods failed: {_reason(e)}")
            if self.scraping:
                await self._scrape()
            await sleep(self.period)

    def _warn(self, message: str) -> None:
        if message != self._last_error:
            logger.warning("%s", message)
        self._last_error = message

    # shortcut: a pod that lives less than one period between listings is missed; watch pods if that matters.
    async def _discover(self) -> None:
        now = time.time()
        for component, (namespace, selector) in self.components.items():
            result = await self.core.list_namespaced_pod(
                namespace, label_selector=selector, _request_timeout=_REQUEST_TIMEOUT
            )
            for item in result.items:
                if item.status.phase != "Running":
                    continue
                uid = item.metadata.uid
                pod = self.pods.setdefault(uid, Pod(component, namespace, item.metadata.name, uid, now, now))
                pod.last_seen = now
        self._discovered = now

    async def _scrape(self) -> None:
        assert self.scraping is not None
        for pod in self.pods.values():
            if pod.component != "controller" or pod.last_seen != self._discovered:
                continue
            try:
                text = await self.core.connect_get_namespaced_pod_proxy_with_path(
                    f"{pod.name}:{self.scraping.port}", pod.namespace, "metrics", _request_timeout=_REQUEST_TIMEOUT
                )
                self.scrapes[pod.uid].append((time.time(), parse(text)))
            except Exception as e:  # noqa: BLE001 - a failed scrape is a gap in the samples
                message = f"scraping {pod.name} failed: {_reason(e)}"
                self.scrape_errors.append((time.time(), message))
                self._warn(message)

    def _pods_in(self, component: str, start: float, end: float) -> list[Pod]:
        return [
            pod
            for pod in self.pods.values()
            if pod.component == component
            and pod.first_seen <= end + self.period
            and pod.last_seen >= start - self.period
        ]

    async def collect(self, window: tuple[float, float] | None, rep_dir: Path, *, wait: bool) -> dict[str, Any]:
        """Summaries for one repetition's measurement window, given in monotonic time.

        With ``wait``, first give the monitoring source time to store samples that end the window.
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
        if self.scraping:
            controller = self._controller_metrics(start, end, rep_dir)
        if self.monitoring:
            if wait:
                await sleep(max(0.0, end + self.monitoring.interval - time.time()))
            resources = await self._resource_metrics(start, end, rep_dir)
        return {"resource_metrics": resources, "controller_metrics": controller}

    async def _resource_metrics(self, start: float, end: float, rep_dir: Path) -> dict[str, Any]:
        assert self.monitoring is not None
        window = {"window_utc": [_utc(start), _utc(end)]}
        try:
            await self._discover()
            components = {name: await self._component_resources(name, start, end, rep_dir) for name in self.components}
        except Exception as e:  # noqa: BLE001 - reported as unavailable rather than failing the run
            reason = _reason(e)
            logger.warning("resource metrics unavailable: %s", reason)
            return unavailable(reason) | window
        statuses = {c["status"] for c in components.values()}
        if statuses == {"unavailable"}:
            return unavailable("; ".join(f"{name}: {c['reason']}" for name, c in components.items())) | window
        return {
            "status": "complete" if statuses == {"complete"} else "partial",
            "source": "prometheus",
            **window,
            "samples_directory": "resources/",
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
            ) as response,
        ):
            try:
                body = await response.json(content_type=None)
            except ValueError:
                body = {}
            if response.status != 200 or body.get("status") != "success":
                raise RuntimeError(f"Prometheus query failed: HTTP {response.status} {body.get('error', '')}".strip())
            return body["data"]["result"]

    async def _component_resources(self, component: str, start: float, end: float, rep_dir: Path) -> dict[str, Any]:
        assert self.monitoring is not None
        namespace, selector = self.components[component]
        pods = {pod.name: pod for pod in self._pods_in(component, start, end)}
        if not pods:
            return unavailable(f"no running pods match {selector} in namespace {namespace}")
        max_gap = 2 * self.monitoring.interval
        # Raw samples from one interval before the window to one after, so the edges are covered.
        at, seconds = end + max_gap, math.ceil(end - start + 2 * max_gap)
        names = "|".join(re.escape(name) for name in pods)
        series: dict[str, dict[str, dict[str, list[Sample]]]] = defaultdict(lambda: defaultdict(dict))
        lines: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
        for field, (metric, extra, _, key) in _RESOURCES.items():
            query = f'{metric}{{namespace="{namespace}",pod=~`{names}`{extra}}}[{seconds}s]'
            for result in await self._query(query, at):
                pod = pods.get(result["metric"].get("pod", ""))
                if pod is None:
                    continue
                part = result["metric"].get(key, "")
                # A restarted container is a new series under the same name; merged, its reset is visible.
                samples = series[pod.uid][field].setdefault(part, [])
                for t, value in result["values"]:
                    t, v = float(t), float(value)
                    if math.isfinite(v):
                        samples.append((t, v))
                        line = {"time_utc": _utc(t), "metric": metric, "namespace": namespace, "pod": pod.name}
                        lines[pod.uid].append((t, line | {key: part, "value": v}))
        replicas = []
        for pod in pods.values():
            entry: dict[str, Any] = {"pod": pod.name, "namespace": namespace, "uid": pod.uid, "samples_file": None}
            if lines[pod.uid]:
                path = Path("resources") / component / f"{pod.uid}.jsonl"
                _write_jsonl(rep_dir / path, [line for _, line in sorted(lines[pod.uid], key=lambda x: x[0])])
                entry["samples_file"] = str(path)
            for field, (_, _, counter, _) in _RESOURCES.items():
                parts = list(series[pod.uid][field].values())
                entry[field] = summarize(parts, start, end, counter=counter, max_gap=max_gap)
            replicas.append(entry)
        aggregate = {
            field: summarize(
                [s for pod in pods.values() for s in series[pod.uid][field].values()],
                start,
                end,
                counter=counter,
                max_gap=max_gap,
            )
            for field, (_, _, counter, _) in _RESOURCES.items()
        }
        return {
            "status": "complete" if coverage(aggregate) >= 1 and coverage(replicas) >= 1 else "partial",
            "namespace": namespace,
            "selector": selector,
            "aggregate": aggregate,
            "replicas": replicas,
        }

    def _controller_metrics(self, start: float, end: float, rep_dir: Path) -> dict[str, Any]:
        assert self.scraping is not None
        max_gap = 2 * self.scraping.interval
        pods, scrapes = [], []
        for pod in self._pods_in("controller", start, end):
            mine = [s for s in self.scrapes.get(pod.uid, []) if start - max_gap <= s[0] <= end + max_gap]
            entry = {"pod": pod.name, "namespace": pod.namespace, "uid": pod.uid, "scrapes": len(mine)}
            if mine:
                path = Path("controller-metrics") / f"{pod.uid}.jsonl"
                _write_jsonl(
                    rep_dir / path,
                    [{"time_utc": _utc(t), "pod": pod.name, "namespace": pod.namespace, "series": s} for t, s in mine],
                )
                entry["samples_file"] = str(path)
            pods.append(entry)
            scrapes.append(mine)
            # Later windows start after this one ends.
            self.scrapes[pod.uid] = [s for s in self.scrapes.get(pod.uid, []) if s[0] >= end - max_gap]
        errors = [message for t, message in self.scrape_errors if start - max_gap <= t <= end + max_gap]
        controllers = summarize_controllers(scrapes, start, end, max_gap)
        if not controllers:
            reason = errors[-1] if errors else "no controller metrics scraped during the window"
            return unavailable(reason) | {"pods": pods}
        return {
            "status": "complete" if coverage(controllers) >= 1 else "partial",
            "source": f"pod proxy :{self.scraping.port}/metrics",
            "window_utc": [_utc(start), _utc(end)],
            "interval_seconds": self.scraping.interval,
            "pods": pods,
            "scrape_errors": errors,
            "controllers": controllers,
        }
