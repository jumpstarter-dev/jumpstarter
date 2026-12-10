import json
import math
import re
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from anyio import Event, create_task_group, fail_after, sleep

from . import monitoring
from .config import RunConfig
from .controller_metrics import parse, summarize_controllers
from .monitoring import Monitor, Pod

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
        self.phases: dict[str, str] = {}
        self.failing: set[str] = set()

    async def list_namespaced_pod(self, namespace, label_selector, _request_timeout=None):
        if label_selector in self.failing:
            raise ConnectionError("API unreachable")
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    metadata=SimpleNamespace(name=n, uid=u), status=SimpleNamespace(phase=self.phases.get(u, "Running"))
                )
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


@pytest.mark.anyio
async def test_same_name_samples_need_unique_uid(monkeypatch):
    config = _config(monitoring={"url": "http://localhost", "interval": 10})
    monitor = Monitor(config, FakeCore())  # ty: ignore[invalid-argument-type]
    for uid in ("old", "new"):
        monitor.pods[uid] = Pod("router", "lab", "same", uid, 0, 20)

    async def query(query, at):
        return [
            {"metric": {"pod": "same"}, "values": [[0, 8], [10, 8], [20, 8]]},
            {"metric": {"pod": "same", "uid": "new"}, "values": [[0, 1], [10, 1], [20, 1]]},
        ]

    monkeypatch.setattr(monitor, "_query", query)
    raw = []
    result = await monitor._component_resources("router", 0, 20, "metrics.jsonl", raw, cutoff=math.inf)
    assert result["status"] == "partial" and result["ambiguous_pods"] == ["same"]
    old, new = result["replicas"]
    assert old["uid"] == "old" and old["memory_bytes"]["status"] == "unavailable"
    assert new["uid"] == "new" and new["memory_bytes"]["mean"] == 1
    assert result["aggregate"]["memory_bytes"]["status"] == "unavailable"
    assert {row["uid"] for _, row in raw} == {None, "new"}


def test_unscraped_controller_replica_makes_totals_partial():
    monitor = Monitor(_config(controller_metrics={"interval": 10}), FakeCore())  # ty: ignore[invalid-argument-type]
    for uid in ("seen", "missing"):
        monitor.pods[uid] = Pod("controller", "lab", uid, uid, 0, 20)
    sample = parse(METRICS_TEXT.format(success=1, errors=0, depth=2))
    monitor.scrapes["seen"] = [(t, sample) for t in (0, 10, 20)]
    result = monitor._controller_metrics(0, 20, "metrics.jsonl", [], cutoff=math.inf)
    assert result["status"] == "partial"
    assert result["controllers"]["lease"]["workqueue_depth"]["mean"] == 2
    assert {p["uid"]: p["coverage"] for p in result["pods"]} == {"seen": 1, "missing": 0}


@pytest.mark.anyio
async def test_controller_only_waits_for_post_window_scrape_completion(monkeypatch):
    monitor = Monitor(_config(controller_metrics={"interval": 1}), FakeCore())  # ty: ignore[invalid-argument-type]
    entered, finish, waiting, closed = Event(), Event(), Event(), Event()

    class WaitSignal:
        async def wait(self):
            waiting.set()
            await signal.wait()

        def set(self):
            signal.set()

    signal = monitor._scrape_finished
    monkeypatch.setattr(monitor, "_scrape_finished", WaitSignal())

    async def scrape():
        entered.set()
        await finish.wait()

    monkeypatch.setattr(monitor, "_scrape", scrape)

    async def close_window():
        await monitor.wait_for_samples(_window(1))
        closed.set()

    with fail_after(2):
        async with create_task_group() as tg:
            tg.start_soon(close_window)
            await waiting.wait()
            await tg.start(monitor.run)
            await entered.wait()
            assert not closed.is_set()
            finish.set()
            await closed.wait()
            tg.cancel_scope.cancel()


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
async def test_a_stale_listing_cannot_close_a_pod_a_fresh_one_discovered():
    release = Event()

    class StaleCore(FakeCore):
        """Answers each listing with the pods that existed when it started; pod B appears during the first."""

        def __init__(self):
            super().__init__()
            self.listings = 0
            self.started = Event()

        async def list_namespaced_pod(self, namespace, label_selector, _request_timeout=None):
            self.listings += 1
            snapshot = [
                SimpleNamespace(
                    metadata=SimpleNamespace(name=n, uid=u),
                    status=SimpleNamespace(phase=self.phases.get(u, "Running")),
                )
                for n, u, selector in self.pods
                if selector == label_selector
            ]
            if self.listings == 1:
                self.pods.append(("jumpstarter-controller-b", "uid-c2", "component=controller"))
                self.started.set()
                await release.wait()
            return SimpleNamespace(items=snapshot)

    core = StaleCore()
    monitor = Monitor(_config(controller_metrics={}), core)  # ty: ignore[invalid-argument-type]
    async with create_task_group() as tg:
        tg.start_soon(monitor._discover)
        await core.started.wait()  # the first listing is in flight with a snapshot that predates pod B
        tg.start_soon(monitor._discover)
        await sleep(0.05)  # an unserialized second listing would apply while the first is in flight
        release.set()
    assert monitor.pods["uid-c2"].absent_since == math.inf
    now = time.time()
    assert {p.uid for p in monitor._pods_in("controller", now, now + 60)} == {"uid-c1", "uid-c2"}


@pytest.mark.anyio
async def test_a_uid_listed_running_again_reopens_its_lifetime():
    class Vanishing(FakeCore):
        """The controller pod is missing from the second listing and back in the third."""

        def __init__(self):
            super().__init__()
            self.listings = 0

        async def list_namespaced_pod(self, namespace, label_selector, _request_timeout=None):
            pods = [p for p in self.pods if p[2] == label_selector]
            if label_selector == "component=controller":
                self.listings += 1
                if self.listings == 2:
                    pods = [p for p in pods if p[1] != "uid-c1"]
            return SimpleNamespace(
                items=[
                    SimpleNamespace(
                        metadata=SimpleNamespace(name=n, uid=u),
                        status=SimpleNamespace(phase=self.phases.get(u, "Running")),
                    )
                    for n, u, selector in pods
                ]
            )

    core = Vanishing()
    monitor = Monitor(_config(controller_metrics={}), core)  # ty: ignore[invalid-argument-type]
    await monitor._discover()  # uid-c1 first seen Running
    await monitor._discover()  # missing: its lifetime closes
    assert monitor.pods["uid-c1"].absent_since != math.inf
    await monitor._discover()  # back as Running: the lifetime reopens instead of staying closed
    assert monitor.pods["uid-c1"].absent_since == math.inf
    now = time.time()
    assert "uid-c1" in {p.uid for p in monitor._pods_in("controller", now, now + 60)}


@pytest.mark.anyio
async def test_resource_samples_after_cleanup_starts_are_excluded(monkeypatch):
    config = _config(monitoring={"url": "http://localhost", "interval": 10})
    monitor = Monitor(config, FakeCore())  # ty: ignore[invalid-argument-type]
    monitor.pods["uid-r1"] = Pod("router", "lab", "jumpstarter-router-0-a", "uid-r1", 0, 20)

    async def query(query, at):
        # The last sample is cleanup load: taking it would credit the window with its increase.
        return [
            {"metric": {"pod": "jumpstarter-router-0-a", "uid": "uid-r1"}, "values": [[0, "0"], [4, "0.4"], [10, "1"]]}
        ]

    monkeypatch.setattr(monitor, "_query", query)
    raw = []
    result = await monitor._component_resources("router", 0, 20, "metrics.jsonl", raw, cutoff=6)
    cpu = result["replicas"][0]["cpu_cores"]
    assert cpu["total"] == pytest.approx(0.4)
    assert cpu["coverage"] < 1  # the uncovered tail is reported, not filled with cleanup numbers
    assert result["status"] == "partial"
    assert sorted({t for t, _ in raw}) == [0.0, 4.0]


def test_controller_scrapes_after_cleanup_starts_are_excluded():
    monitor = Monitor(_config(controller_metrics={"interval": 10}), FakeCore())  # ty: ignore[invalid-argument-type]
    monitor.pods["uid-c1"] = Pod("controller", "lab", "jumpstarter-controller-a", "uid-c1", 0, 100)
    sample = parse(METRICS_TEXT.format(success=1, errors=0, depth=1))
    monitor.scrapes["uid-c1"] = [(t, sample) for t in (0, 5, 10, 15, 20, 25)]
    result = monitor._controller_metrics(0, 20, "metrics.jsonl", [], cutoff=12)
    assert result["pods"][0]["scrapes"] == 3
    # This window filtered its scrapes at the cutoff, but the next window keeps its normal
    # carry-over: a cleanup-period scrape can still serve as its baseline near its start.
    assert [t for t, _ in monitor.scrapes["uid-c1"]] == [0, 5, 10, 15, 20, 25]


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["Succeeded", "Failed"])
async def test_listed_terminal_pod_closes_its_lifetime_without_expiring_unknown_pods(monkeypatch, phase):
    clock = 10.0
    monkeypatch.setattr(monitoring, "time", SimpleNamespace(time=lambda: clock))
    core = FakeCore()
    monitor = Monitor(_config(controller_metrics={}), core)  # ty: ignore[invalid-argument-type]
    await monitor._discover()
    clock = 20.0
    core.phases.update({"uid-c1": phase, "uid-r1": "Unknown"})
    await monitor._discover()
    assert [p.uid for p in monitor._pods_in("controller", 15, 20)] == ["uid-c1"]
    assert monitor._pods_in("controller", 20, 30) == []
    assert {p.uid for p in monitor._pods_in("router", 20, 30)} == {"uid-r1", "uid-r2"}
    clock = 25.0
    core.failing.add("component=controller")
    await monitor._discover()
    await monitor._scrape()
    assert core.scrapes == 0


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
async def test_a_prometheus_error_body_cannot_persist_the_token(monkeypatch):
    monkeypatch.setenv("OVERDRIVE_PROMETHEUS_TOKEN", "sekret-token")

    @asynccontextmanager
    async def echoing_gateway(**kwargs):
        assert kwargs["headers"] == {"Authorization": "Bearer sekret-token"}

        class Response:
            status = 502

            @staticmethod
            async def json(content_type=None):
                # A gateway that echoes request headers in its JSON error body.
                return {"status": "error", "error": "upstream rejected Bearer sekret-token"}

        class Session:
            @asynccontextmanager
            async def get(self, *args, **kwargs):
                yield Response()

        yield Session()

    monkeypatch.setattr(monitoring, "client_session", echoing_gateway)
    monitor = Monitor(
        _config(monitoring={"url": "http://prom", "token_env": "OVERDRIVE_PROMETHEUS_TOKEN"}),
        FakeCore(),  # ty: ignore[invalid-argument-type]
    )
    with pytest.raises(RuntimeError) as failed:
        await monitor._query("up", 0)
    # Prometheus's own error text stays; the configured token never reaches the message that
    # flows into the unavailable reason, the summaries and report.md.
    assert "sekret-token" not in str(failed.value)
    assert "<redacted>" in str(failed.value)


@pytest.mark.anyio
async def test_a_successful_response_cannot_persist_the_token(tmp_path, monkeypatch):
    # A sample value that echoes the configured token fails float parsing on the success path;
    # the stored reason must be redacted like the query-error branch, not leak the credential.
    monkeypatch.setenv("OVERDRIVE_PROMETHEUS_TOKEN", "sekret-token")

    async def echoing(self, query, at):
        # The router's series carries the token as a sample value; the controller's name set
        # does not contain this pod, so only the router component fails.
        return [{"metric": {"pod": "jumpstarter-router-0-a", "uid": "uid-r1"}, "values": [[10, "sekret-token"]]}]

    monkeypatch.setattr(Monitor, "_query", echoing)
    monitor = Monitor(
        _config(monitoring={"url": "http://prom", "token_env": "OVERDRIVE_PROMETHEUS_TOKEN"}),
        FakeCore(),  # ty: ignore[invalid-argument-type]
    )
    resources = (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] == "partial"
    assert resources["components"]["router"] == {
        "status": "unavailable",
        "reason": "ValueError: could not convert string to float: '<redacted>'",
    }
    assert "sekret-token" not in json.dumps(resources)


@pytest.mark.anyio
async def test_a_successful_series_label_cannot_persist_the_token(tmp_path, monkeypatch):
    # The gateway echoes the bearer inside an otherwise accepted series' attribute label; the
    # label copied into the samples JSONL goes through the same token redaction as every other
    # persisted string, so the shareable artifact never carries the credential.
    monkeypatch.setenv("OVERDRIVE_PROMETHEUS_TOKEN", "sekret-token")

    async def echoing(self, query, at):
        return [
            {
                "metric": {"pod": "jumpstarter-router-0-a", "uid": "uid-r1", "container": "Bearer sekret-token"},
                "values": [[10, "1"]],
            }
        ]

    monkeypatch.setattr(Monitor, "_query", echoing)
    monitor = Monitor(
        _config(monitoring={"url": "http://prom", "token_env": "OVERDRIVE_PROMETHEUS_TOKEN"}),
        FakeCore(),  # ty: ignore[invalid-argument-type]
    )
    resources = (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
    assert resources["status"] != "unavailable"
    samples = json.loads((tmp_path / "metrics.jsonl").read_text().splitlines()[0])
    assert "sekret-token" not in json.dumps(samples)
    assert any("<redacted>" in str(value) for value in samples.values())


@pytest.mark.anyio
async def test_two_series_whose_labels_redact_identically_stay_distinct(monkeypatch):
    # Grouping uses the label as received; redaction applies only to the persisted rows. Two
    # container labels that redact to the same string — one echoing the configured bearer, the
    # other its redacted form — must remain separate series, or their counters would merge.
    monkeypatch.setenv("OVERDRIVE_PROMETHEUS_TOKEN", "sekret-token")
    config = _config(monitoring={"url": "http://prom", "token_env": "OVERDRIVE_PROMETHEUS_TOKEN"})
    monitor = Monitor(config, FakeCore())  # ty: ignore[invalid-argument-type]
    monitor.pods["uid-r1"] = Pod("router", "lab", "jumpstarter-router-0-a", "uid-r1", 0, 20)

    async def echoing(self, query, at):
        return [
            {
                "metric": {"pod": "jumpstarter-router-0-a", "uid": "uid-r1", "container": "sekret-token"},
                "values": [[10, "0"], [20, "10"]],
            },
            {
                "metric": {"pod": "jumpstarter-router-0-a", "uid": "uid-r1", "container": "<redacted>"},
                "values": [[10, "0"], [20, "20"]],
            },
        ]

    monkeypatch.setattr(Monitor, "_query", echoing)
    raw = []
    result = await monitor._component_resources("router", 0, 20, "metrics.jsonl", raw, cutoff=math.inf)
    # Distinct series: the counter field sums two clean rates (1/s and 2/s), not a merged mess.
    assert result["replicas"][0]["cpu_cores"]["mean"] == 3
    assert result["replicas"][0]["cpu_cores"]["peak"] == 3
    # Redaction still applies to the persisted rows: neither label survives as the token.
    assert "sekret-token" not in json.dumps(raw)
    containers = {row["container"] for _, row in raw if "container" in row}
    assert containers == {"<redacted>"}


@pytest.mark.anyio
async def test_an_authenticated_query_never_follows_a_redirect(monkeypatch):
    monkeypatch.setenv("OVERDRIVE_PROMETHEUS_TOKEN", "sekret-token")
    requests = []

    @asynccontextmanager
    async def redirecting_gateway(**kwargs):
        class Response:
            status = 302

            @staticmethod
            async def json(content_type=None):
                return {}

        class Session:
            @asynccontextmanager
            async def get(self, url, **kwargs):
                requests.append(kwargs)
                yield Response()

        yield Session()

    monkeypatch.setattr(monitoring, "client_session", redirecting_gateway)
    monitor = Monitor(
        _config(monitoring={"url": "http://prom", "token_env": "OVERDRIVE_PROMETHEUS_TOKEN"}),
        FakeCore(),  # ty: ignore[invalid-argument-type]
    )
    with pytest.raises(RuntimeError) as failed:
        await monitor._query("up", 0)
    # One request: the redirect target, https or not, was never contacted with the token.
    [kwargs] = requests
    assert kwargs["allow_redirects"] is False
    assert "HTTP 302" in str(failed.value)
    assert "redirects are not followed" in str(failed.value)

    # Anonymous queries keep following redirects, with no credential to leak.
    monitor = Monitor(_config(monitoring={"url": "http://prom"}), FakeCore())  # ty: ignore[invalid-argument-type]
    with pytest.raises(RuntimeError):
        await monitor._query("up", 0)
    assert requests[-1]["allow_redirects"] is True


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
    def broken(self, start, end, samples_file, records, cutoff):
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
    assert sleeps[0] == pytest.approx(50, abs=1)
    assert sleeps[1:] == [0.0]


@pytest.mark.anyio
async def test_a_controller_only_monitor_stops_waiting_at_its_bounded_deadline(monkeypatch):
    # The monitor task never runs, so no scrape can ever close the window: only the watchdog's own
    # deadline (interval + request timeout) ends the wait. Both are shortened so the test stays fast.
    monkeypatch.setattr(monitoring, "_REQUEST_TIMEOUT", 0.1)
    monitor = Monitor(_config(controller_metrics={"interval": 0.1}), FakeCore())  # ty: ignore[invalid-argument-type]
    start = time.monotonic()
    with fail_after(1):
        await monitor.wait_for_samples(_window(5))
    # It waited for a scrape that never came until the deadline, then returned on its own.
    waited = time.monotonic() - start
    assert 0.19 <= waited < 1


@pytest.mark.anyio
async def test_short_windows_are_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(Monitor, "_query", fake_query)
    monitor = Monitor(_config(monitoring={"url": "http://prom", "interval": "10s"}), FakeCore())  # ty: ignore[invalid-argument-type]
    [warning] = (await monitor.collect(_window(40), tmp_path / "metrics.jsonl"))["resource_metrics"]["warnings"]
    assert "40s) is shorter than 50s (5 monitoring intervals)" in warning
    assert "warnings" not in (await monitor.collect(_window(60), tmp_path / "metrics.jsonl"))["resource_metrics"]
