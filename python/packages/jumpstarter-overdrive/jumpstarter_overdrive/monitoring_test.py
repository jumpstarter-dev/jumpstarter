import json
import re
import time
from types import SimpleNamespace

import pytest
from anyio import create_task_group, sleep

from . import monitoring
from .config import RunConfig
from .controller_metrics import parse, summarize_controllers
from .monitoring import Monitor

PODS = [
    ("jumpstarter-controller-a", "uid-c1", "component=controller"),
    ("jumpstarter-router-0-a", "uid-r1", "component=router"),
    ("jumpstarter-router-1-a", "uid-r2", "component=router"),
]
# CPU cores and network bytes/s per pod.
RATES = {"jumpstarter-controller-a": 0.5, "jumpstarter-router-0-a": 0.1, "jumpstarter-router-1-a": 0.2}

METRICS_TEXT = """\
# TYPE controller_runtime_reconcile_total counter
controller_runtime_reconcile_total{{controller="lease",result="success"}} {success}
controller_runtime_reconcile_total{{controller="lease",result="error"}} {errors}
# TYPE controller_runtime_reconcile_errors_total counter
controller_runtime_reconcile_errors_total{{controller="lease"}} {errors}
# TYPE workqueue_depth gauge
workqueue_depth{{controller="lease",name="lease",priority=""}} {depth}
# TYPE workqueue_adds_total counter
workqueue_adds_total{{controller="lease",name="lease"}} {success}
# TYPE controller_runtime_max_concurrent_reconciles gauge
controller_runtime_max_concurrent_reconciles{{controller="lease"}} 1
# TYPE controller_runtime_active_workers gauge
controller_runtime_active_workers{{controller="lease"}} 1
# TYPE controller_runtime_reconcile_time_seconds histogram
controller_runtime_reconcile_time_seconds_bucket{{controller="lease",le="+Inf"}} 3
controller_runtime_reconcile_time_seconds_sum{{controller="lease"}} 0.5
controller_runtime_reconcile_time_seconds_count{{controller="lease"}} 3
# TYPE go_goroutines gauge
go_goroutines 42
"""


class FakeCore:
    def __init__(self):
        self.scrapes = 0
        self.pods = list(PODS)
        self.failing: set[str] = set()

    async def list_namespaced_pod(self, namespace, label_selector, _request_timeout=None):
        if label_selector in self.failing:
            raise ConnectionError("API unreachable")
        return SimpleNamespace(
            items=[
                SimpleNamespace(metadata=SimpleNamespace(name=n, uid=u), status=SimpleNamespace(phase="Running"))
                for n, u, selector in self.pods
                if selector == label_selector
            ]
        )

    async def connect_get_namespaced_pod_proxy_with_path(self, name, namespace, path, _request_timeout=None):
        assert (name, path) == ("jumpstarter-controller-a:8080", "metrics")
        self.scrapes += 1
        return METRICS_TEXT.format(success=10 * self.scrapes, errors=self.scrapes // 4, depth=self.scrapes % 3)


def _config(**extra):
    return RunConfig.model_validate({"cluster": {"context": "c", "namespace": "lab"}, "scenarios": {}} | extra)


def _window(seconds: float) -> tuple[float, float]:
    now = time.monotonic()
    return now - seconds, now


async def fake_query(self, query, at):
    """Prometheus samples every 10s, from the query's range to its time, for the pods it selects."""
    match = re.fullmatch(r'(\w+)\{namespace="lab",pod=~`([^`]*)`[^}]*\}\[(\d+)s\]', query)
    assert match, query
    metric, names, seconds = match[1], match[2].replace("\\", "").split("|"), int(match[3])
    results = []
    for name in names:
        rate = RATES[name]
        if metric.startswith("container_network"):
            parts = [{"pod": name, "container": "POD", "interface": "eth0"}]
            rate *= 1000
        else:
            # Two containers per pod; the second one restarts halfway, resetting its counter.
            parts = [{"pod": name, "container": "main"}, {"pod": name, "container": "sidecar"}]
        for labels in parts:
            ts = [at - seconds + 10 * i for i in range(seconds // 10 + 1)]
            if metric == "container_memory_working_set_bytes":
                values = [100e6 for _ in ts]
            elif labels["container"] == "sidecar":
                values = [rate * ((t - ts[0]) % (seconds / 2)) for t in ts]
            else:
                values = [rate * (t - ts[0]) for t in ts]
            results.append({"metric": labels, "values": [[t, str(v)] for t, v in zip(ts, values, strict=True)]})
    return results


@pytest.mark.anyio
async def test_unwritable_samples_file_keeps_the_summaries(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "10s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    result = await monitor.collect(_window(60), blocker / "metrics.jsonl")
    resources = result["resource_metrics"]
    assert resources["status"] == "complete"
    assert resources["samples_error"].startswith("writing metrics.jsonl failed: ")
    assert result["controller_metrics"]["samples_error"] == resources["samples_error"]


@pytest.mark.anyio
async def test_resource_metrics_one_file_and_aggregates(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "10s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    result = await monitor.collect(_window(60), tmp_path / "metrics.jsonl")
    resources = result["resource_metrics"]
    assert resources["status"] == "complete"
    router = resources["components"]["router"]
    assert [r["uid"] for r in router["replicas"]] == ["uid-r1", "uid-r2"]
    # Two containers per pod, one with a reset: rates add up, and the reset loses at most one segment's
    # increase instead of producing a spike.
    assert router["replicas"][0]["cpu_cores"]["mean"] == pytest.approx(0.2, rel=0.1)
    assert router["replicas"][0]["cpu_cores"]["peak"] == pytest.approx(0.2)
    assert router["aggregate"]["cpu_cores"]["mean"] == pytest.approx(0.6, rel=0.1)
    assert router["aggregate"]["cpu_cores"]["peak"] == pytest.approx(0.6)
    assert router["aggregate"]["memory_bytes"]["mean"] == 400e6
    rx = router["aggregate"]["network_receive_bytes_per_second"]
    assert rx["mean"] == pytest.approx(300, rel=0.05)
    assert rx["total"] == pytest.approx(300 * 60, rel=0.05)
    assert resources["samples_file"] == "metrics.jsonl"
    assert [r["samples_file"] for r in router["replicas"]] == ["metrics.jsonl"] * 2
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.jsonl"]
    assert result["controller_metrics"] == {"status": "unavailable", "reason": "controller_metrics is not configured"}


@pytest.mark.anyio
async def test_all_samples_of_a_repetition_go_to_one_tagged_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    core = FakeCore()
    config = _config(monitoring={"url": "http://prom", "interval": "10s"}, controller_metrics={"interval": "20ms"})
    monitor = Monitor(config, core)  # ty: ignore[invalid-argument-type]
    async with create_task_group() as tg:
        await tg.start(monitor.run)
        await sleep(0.1)
        window = _window(0.1)
        tg.cancel_scope.cancel()
    path = tmp_path / "metrics.jsonl"
    await monitor.collect(window, path)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["time_utc"] for r in records] == sorted(r["time_utc"] for r in records)
    resource = {(r["component"], r["pod"], r["uid"]) for r in records if r["kind"] == "resource"}
    assert resource == {
        ("router", "jumpstarter-router-0-a", "uid-r1"),
        ("router", "jumpstarter-router-1-a", "uid-r2"),
        ("controller", "jumpstarter-controller-a", "uid-c1"),
    }
    assert all(r["namespace"] == "lab" for r in records)
    assert {r.get("container") for r in records if r.get("metric") == "container_cpu_usage_seconds_total"} == {
        "main",
        "sidecar",
    }
    assert {r["interface"] for r in records if r.get("metric") == "container_network_receive_bytes_total"} == {"eth0"}
    scrapes = [r for r in records if r["kind"] == "controller"]
    assert scrapes and {(r["component"], r["pod"], r["uid"]) for r in scrapes} == {
        ("controller", "jumpstarter-controller-a", "uid-c1")
    }
    assert all("series" in r for r in scrapes)


@pytest.mark.anyio
async def test_unreachable_monitoring_is_unavailable_with_a_reason(tmp_path):
    monitor = Monitor(_config(monitoring={"url": "http://127.0.0.1:1"}), FakeCore())  # ty: ignore[invalid-argument-type]
    resources = (await monitor.collect(_window(30), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] == "unavailable"
    assert "127.0.0.1" in resources["reason"] or "connect" in resources["reason"].lower()
    assert "components" not in resources
    assert not (tmp_path / "metrics.jsonl").exists()


@pytest.mark.anyio
async def test_no_window_and_not_configured(tmp_path):
    monitor = Monitor(_config(monitoring={"url": "http://prom"}), FakeCore())  # ty: ignore[invalid-argument-type]
    result = await monitor.collect(None, tmp_path / "metrics.jsonl")
    assert result["resource_metrics"]["status"] == "unavailable"
    assert "no measurement window" in result["resource_metrics"]["reason"]
    assert result["controller_metrics"]["reason"] == "controller_metrics is not configured"
    assert Monitor(_config(), FakeCore()).permissions() == []  # ty: ignore[invalid-argument-type]


def test_permissions_cover_component_namespaces():
    config = _config(
        components={"router": {"namespace": "routers", "selector": "app=r"}},
        monitoring={"url": "http://prom"},
        controller_metrics={},
    )
    assert Monitor(config, FakeCore()).permissions() == [  # ty: ignore[invalid-argument-type]
        ("lab", "pods", "list"),
        ("routers", "pods", "list"),
        ("lab", "pods/proxy", "get"),
    ]


def test_parse_keeps_controller_series_without_buckets():
    names = {s["name"] for s in parse(METRICS_TEXT.format(success=1, errors=0, depth=2))}
    assert "controller_runtime_reconcile_total" in names
    assert "controller_runtime_reconcile_time_seconds_sum" in names
    assert not any(n.endswith("_bucket") for n in names)
    assert "go_goroutines" not in names


def test_controller_summary_rates_depth_and_resets():
    def scrape(t, success, depth):
        return (t, parse(METRICS_TEXT.format(success=success, errors=0, depth=depth)))

    # 2 reconciles/s, with a controller restart (counter reset) at t=30, and a scrape before the window.
    scrapes = [scrape(0, 0, 0), scrape(10, 20, 4), scrape(20, 40, 2), scrape(30, 20, 0), scrape(40, 40, 6)]
    lease = summarize_controllers([scrapes], 10, 40, max_gap=15)["lease"]
    assert lease["reconciles"]["success"]["mean"] == 2.0
    assert lease["reconciles"]["success"]["total"] == 60.0
    assert lease["reconciles"]["error"]["total"] == 0
    assert lease["workqueue_depth"]["peak"] == 4
    assert lease["workqueue_depth"]["mean"] == pytest.approx(2.0)
    assert lease["max_concurrent_reconciles"] == 1


@pytest.mark.anyio
async def test_controller_scrapes_are_aligned_to_the_window(tmp_path):
    core = FakeCore()
    monitor = Monitor(_config(controller_metrics={"interval": "20ms"}), core)  # ty: ignore[invalid-argument-type]
    async with create_task_group() as tg:
        await tg.start(monitor.run)
        await sleep(0.15)
        start = time.monotonic()
        await sleep(0.3)
        window = (start, time.monotonic())
        await sleep(0.1)
        tg.cancel_scope.cancel()
    metrics = (await monitor.collect(window, tmp_path / "metrics.jsonl"))["controller_metrics"]
    assert metrics["status"] == "complete", metrics
    lease = metrics["controllers"]["lease"]
    # 10 reconciles per scrape: the rate follows the scrape rate, and only scrapes near the window count.
    assert lease["reconciles"]["success"]["total"] == pytest.approx(10 * 0.3 / 0.02, rel=0.5)
    assert metrics["pods"][0]["scrapes"] < core.scrapes
    lines = (tmp_path / "metrics.jsonl").read_text().splitlines()
    assert len(lines) == metrics["pods"][0]["scrapes"]
    assert metrics["pods"][0]["samples_file"] == "metrics.jsonl"
    assert json.loads(lines[0])["pod"] == "jumpstarter-controller-a"


@pytest.mark.anyio
async def test_a_pod_discovered_during_a_scrape_does_not_break_it():
    class Replaced(FakeCore):
        async def connect_get_namespaced_pod_proxy_with_path(self, name, namespace, path, _request_timeout=None):
            if not self.scrapes:
                self.pods.append(("jumpstarter-controller-b", "uid-c2", "component=controller"))
                await monitor._discover()
            return await super().connect_get_namespaced_pod_proxy_with_path(name, namespace, path)

    monitor = Monitor(_config(controller_metrics={}), Replaced())  # ty: ignore[invalid-argument-type]
    await monitor._discover()
    await monitor._scrape()
    assert set(monitor.pods) >= {"uid-c1", "uid-c2"}
    assert [uid for uid, scrapes in monitor.scrapes.items() if scrapes] == ["uid-c1"]


@pytest.mark.anyio
async def test_failed_listings_keep_known_pods_and_are_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    core = FakeCore()
    monitor = Monitor(_config(controller_metrics={}, monitoring={"url": "http://prom", "interval": "10s"}), core)  # ty: ignore[invalid-argument-type]
    await monitor._discover()
    core.failing = {"component=controller", "component=router"}
    await monitor._discover()
    assert len(monitor.pods) == 3
    await monitor._scrape()  # the known controller is still scraped, and nothing raises
    assert core.scrapes == 1
    resources = (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] == "complete"

    # With nothing known to fall back on, the reason says why.
    fresh = Monitor(_config(monitoring={"url": "http://prom"}), core)  # ty: ignore[invalid-argument-type]
    resources = (await fresh.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] == "unavailable"
    assert "listing pods failed: ConnectionError: API unreachable" in resources["reason"]


@pytest.mark.anyio
async def test_one_components_prometheus_failure_keeps_the_other(tmp_path, monkeypatch):
    async def router_fails(self, query, at):
        if "router" in query:
            raise RuntimeError("Prometheus query failed: HTTP 500")
        return await fake_query(self, query, at)

    monkeypatch.setattr(Monitor, "_query", router_fails)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "10s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    resources = (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] == "partial"
    assert resources["components"]["controller"]["status"] == "complete"
    assert resources["components"]["router"] == {
        "status": "unavailable",
        "reason": "RuntimeError: Prometheus query failed: HTTP 500",
    }


@pytest.mark.anyio
async def test_controller_metrics_errors_are_unavailable_not_raised(tmp_path, monkeypatch):
    def broken(self, start, end, samples_file, records):
        raise OSError("disk full")

    monkeypatch.setattr(Monitor, "_controller_metrics", broken)
    monitor = Monitor(_config(controller_metrics={}), FakeCore())  # ty: ignore[invalid-argument-type]
    result = await monitor.collect(_window(10), tmp_path / "metrics.jsonl")
    assert result["controller_metrics"] == {"status": "unavailable", "reason": "OSError: disk full"}


@pytest.mark.anyio
async def test_waiting_for_samples_ends_one_interval_after_the_window(monkeypatch):
    sleeps = []

    async def record(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(monitoring, "sleep", record)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "60s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    await monitor.wait_for_samples((time.monotonic() - 100, time.monotonic() - 10))
    await monitor.wait_for_samples((time.monotonic() - 100, time.monotonic() - 70))  # already stored
    await monitor.wait_for_samples(None)
    await Monitor(_config(controller_metrics={}), FakeCore()).wait_for_samples(_window(5))  # ty: ignore[invalid-argument-type]
    assert sleeps[0] == pytest.approx(50, abs=1)
    assert sleeps[1:] == [0.0]


@pytest.mark.anyio
async def test_short_windows_are_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "10s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    [warning] = (await monitor.collect(_window(40), tmp_path / "metrics.jsonl"))["resource_metrics"]["warnings"]
    assert "40s) is shorter than 50s (5 monitoring intervals)" in warning
    assert "warnings" not in (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
