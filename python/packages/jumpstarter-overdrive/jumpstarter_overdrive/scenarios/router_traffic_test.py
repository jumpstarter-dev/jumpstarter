import socket
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from anyio import (
    BrokenResourceError,
    CancelScope,
    connect_tcp,
    create_memory_object_stream,
    create_task_group,
    fail_after,
    sleep,
    sleep_forever,
)
from anyio.abc import ByteReceiveStream
from anyio.from_thread import BlockingPortal
from anyio.streams.stapled import StapledByteStream, StapledObjectStream
from grpc import StatusCode
from grpc.aio import AioRpcError, Metadata
from jumpstarter_driver_composite.driver import Composite
from jumpstarter_driver_network.driver import EchoNetwork
from pydantic import ValidationError

from .. import context
from ..cluster import Ledger
from ..context import StepContext
from ..observer import Observer
from ..recorder import Recorder, summarize
from . import router_traffic
from .router_traffic import EchoMismatchError, RouterTraffic, RouterTrafficLoad, dial, echo, hold, routed_echo_stream
from jumpstarter.common import ExporterStatus
from jumpstarter.common.exceptions import MissingDriverError
from jumpstarter.common.importlib import import_class
from jumpstarter.exporter import Session
from jumpstarter.streams.common import forward_stream


def test_router_payload_cap_applies_to_expanded_steps():
    limits = {"exporters": 1, "clients": 1, "concurrent_sessions": 1}
    cap = 3 * 1024 * 1024
    assert RouterTrafficLoad.model_validate(limits | {"payload_bytes": cap}).n("payload_bytes") == cap
    with pytest.raises(ValueError, match="payload_bytes must not exceed"):
        RouterTrafficLoad.model_validate(limits | {"payload_bytes": {"min": cap, "max": cap + 1, "step": 1}})


def test_the_client_allowlist_admits_only_the_mock_drivers():
    # The routed echo test exercises the real EchoNetwork through client_from_path end to end;
    # this pins the allow list against MOCK_EXPORTS, so a new export cannot silently fall back
    # to a stub, and a report naming anything else is rejected before any import happens.
    for class_path in (driver["type"] for driver in context.MOCK_EXPORTS.values()):
        assert import_class(class_path, router_traffic._CLIENT_ALLOW, unsafe=False) is not None
    with pytest.raises(MissingDriverError):
        import_class("jumpstarter_driver_qemu.driver.Qemu", router_traffic._CLIENT_ALLOW, unsafe=False)


def test_jep_example_expands_into_steps():
    load = RouterTrafficLoad.model_validate(
        {"exporters": 60, "clients": 50, "concurrent_sessions": {"min": 10, "max": 50, "step": 10}}
    )
    steps = load.steps()
    assert [s.n("concurrent_sessions") for s in steps] == [10, 20, 30, 40, 50]
    assert all(s.n("payload_bytes") == 4096 for s in steps)


def test_capacity_checked_for_every_step():
    with pytest.raises(ValidationError, match="at least as many exporters and clients"):
        RouterTrafficLoad.model_validate(
            {"exporters": 30, "clients": 20, "concurrent_sessions": {"min": 10, "max": 30, "step": 10}}
        )


def _loopback():
    tx, rx = create_memory_object_stream[bytes](32)
    return StapledObjectStream(tx, rx)


class Chunked:
    """Echoes in small chunks, with an empty read in between like a router ping frame."""

    def __init__(self, corrupt=False):
        self.pending = b""
        self.corrupt = corrupt

    async def send(self, item):
        self.pending = item[:-1] + b"?" if self.corrupt else item

    async def receive(self):
        chunk, self.pending = self.pending[:1000], self.pending[1000:]
        return chunk or b""


@pytest.mark.anyio
async def test_echo_round_trip():
    async with _loopback() as stream:
        await echo(stream, b"x" * 4096, timeout=1)
    await echo(Chunked(), bytes(range(256)) * 20, timeout=1)  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_echo_detects_corruption_and_stalls():
    with pytest.raises(EchoMismatchError):
        await echo(Chunked(corrupt=True), b"abcdef" * 1000, timeout=1)  # ty: ignore[invalid-argument-type]
    tx, rx = create_memory_object_stream[bytes](1)
    _, silent = create_memory_object_stream[bytes](1)
    async with tx, rx, silent:
        with pytest.raises(TimeoutError):
            await echo(StapledObjectStream(tx, silent), b"x", timeout=0.05)


class FakeChannel:
    """Answers Dial with the given errors in turn, then succeeds."""

    def __init__(self, *errors):
        self.errors = list(errors)

    def __getattr__(self, name):
        # The stub builds a callable for every controller method from unary_unary, unary_stream, ...
        return lambda *args, **kwargs: self.dial

    async def dial(self, request, timeout=None):
        if self.errors:
            raise AioRpcError(self.errors.pop(0), Metadata(), Metadata(), details="exporter is not ready")
        return "response"


@pytest.mark.anyio
async def test_dial_retries_until_exporter_is_ready_and_counts_attempts(monkeypatch):
    monkeypatch.setattr(router_traffic, "_DIAL_RETRY_DELAY", 0)
    service = SimpleNamespace(channel=FakeChannel(StatusCode.UNAVAILABLE, StatusCode.FAILED_PRECONDITION))
    record = {}
    assert await dial(service, "lease", 1, record) == "response"  # ty: ignore[invalid-argument-type]
    assert record["dial_attempts"] == 3

    service = SimpleNamespace(channel=FakeChannel(StatusCode.PERMISSION_DENIED))
    with pytest.raises(Exception, match="not ready") as raised:
        await dial(service, "lease", 1, record)  # ty: ignore[invalid-argument-type]
    assert isinstance(raised.value.__cause__, AioRpcError)
    assert record["dial_attempts"] == 1


@pytest.mark.anyio
async def test_hold_keeps_connection_open_until_closed():
    events = []

    @asynccontextmanager
    async def connection():
        events.append("open")
        yield "stream"
        events.append("close")
        raise RuntimeError("closing failed")

    async with create_task_group() as tg:
        stream, closed = await tg.start(hold, connection())
        assert stream == "stream"
        await sleep(0.01)
        assert events == ["open"]
        closed.set()
    # The error after handover does not cancel the task group.
    assert events == ["open", "close"]


@pytest.mark.anyio
async def test_hold_reports_failure_to_open():
    @asynccontextmanager
    async def connection():
        raise ConnectionError("dial failed")
        yield

    async with create_task_group() as tg:
        with pytest.raises(ConnectionError, match="dial failed"):
            await tg.start(hold, connection())


@asynccontextmanager
async def _exporter():
    """A local exporter serving the mock pool's echo driver on loopback, standing in for the far router end.

    Loopback TCP rather than a Unix socket, see ShieldedReceive.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with Session(root_device=Composite(children={"echo": EchoNetwork()})) as session:
        async with session.serve_port_async(f"127.0.0.1:{port}"):
            session.update_status(ExporterStatus.LEASE_READY)
            yield port


class ShieldedReceive(ByteReceiveStream):
    """Receives that teardown cannot cancel; they end with the client's EOF instead.

    anyio 4.10 (asyncio) fails the test with InvalidStateError when a Unix socket receive is cancelled in the same
    loop iteration the socket turns readable, which closing the client right before the tunnel regularly provokes.
    """

    def __init__(self, stream):
        self.stream = stream

    async def receive(self, max_bytes=65536):
        with CancelScope(shield=True):
            return await self.stream.receive(max_bytes)

    async def aclose(self):
        await self.stream.aclose()


async def _dial_ok(service, lease, timeout, record):
    record["dial_attempts"] = 2
    return SimpleNamespace(router_endpoint="router:443", router_token="token")


@pytest.mark.anyio
async def test_routed_echo_stream_tunnels_to_the_exporter_echo_driver(monkeypatch):
    tunnels = []

    @asynccontextmanager
    async def router(endpoint, token, conn, tls, options):
        tunnels.append((endpoint, token, tls))
        conn = StapledByteStream(conn, ShieldedReceive(conn))
        async with forward_stream(conn, await connect_tcp("127.0.0.1", port)):
            yield

    monkeypatch.setattr(router_traffic, "dial", _dial_ok)
    monkeypatch.setattr(router_traffic, "connect_router_stream", router)
    record = {}
    with fail_after(10):
        async with (
            _exporter() as port,
            BlockingPortal() as portal,
            routed_echo_stream(None, "lease", "tls", portal, 5, record) as stream,  # ty: ignore[invalid-argument-type]
        ):
            for _ in range(3):
                await echo(stream, bytes(range(256)) * 16, timeout=5)
    assert tunnels == [("router:443", "token", "tls")]
    assert record["dial_attempts"] == 2
    assert 0 <= record["dial_ms"] <= record["connect_ms"]


@pytest.mark.anyio
async def test_routed_echo_stream_fails_when_the_tunnel_fails(monkeypatch):
    @asynccontextmanager
    async def router(endpoint, token, conn, tls, options):
        raise ConnectionError("router refused the token")
        yield

    monkeypatch.setattr(router_traffic, "dial", _dial_ok)
    monkeypatch.setattr(router_traffic, "connect_router_stream", router)
    with fail_after(10):
        async with BlockingPortal() as portal:
            with pytest.raises(Exception, match="did not respond"):
                async with routed_echo_stream(None, "lease", "tls", portal, 5, {}):  # ty: ignore[invalid-argument-type]
                    pass


@pytest.fixture
def _no_failure_pause(monkeypatch):
    monkeypatch.setattr(context, "_FAILED_CYCLE_PAUSE", 0)


class FakeService:
    """CreateLease and DeleteLease, recording the lease watch events the controller would send."""

    def __init__(self, observer: Observer, name: str, mode: str = "ok", ready_delay: float = 0):
        self.observer = observer
        self.exporter = f"{name}-exporter"
        self.mode = mode
        self.ready_delay = ready_delay
        self.deleted: list[str] = []
        self.duration_seconds: float | None = None

    async def CreateLease(self, *, selector, duration, lease_id, timeout):
        self.duration_seconds = duration.total_seconds()
        if self.mode == "create_error":
            raise RuntimeError("controller unavailable")
        await sleep(self.ready_delay)
        condition = "Unsatisfiable" if self.mode == "unsatisfiable" else "Ready"
        status = {"exporterRef": {"name": self.exporter}, "conditions": [{"type": condition, "status": "True"}]}
        self.observer.record("leases", "MODIFIED", {"metadata": {"name": lease_id}, "status": status})

    async def DeleteLease(self, *, name, timeout):
        await sleep(0.01)  # a checkpoint: an unshielded release would be cancelled here
        self.deleted.append(name)
        if self.mode == "create_error":
            raise RuntimeError(f"lease {name} not found")


class FakeKube:
    def __init__(self):
        self.clients = self

    async def get_ca_bundle(self):
        return "ca"


class FakeEcho:
    """An in-memory echo that breaks on the send after ``sends_left`` sends, when given."""

    def __init__(self, stream, sends_left: int | None, delay: float):
        self.stream = stream
        self.sends_left = sends_left
        self.delay = delay

    async def send(self, item):
        await sleep(self.delay)  # paces cycles so the measurement window holds a handful
        if self.sends_left is not None:
            if self.sends_left == 0:
                raise BrokenResourceError
            self.sends_left -= 1
        await self.stream.send(item)

    async def receive(self):
        return await self.stream.receive()


class FakeRouter:
    """Stands in for routed_echo_stream, recording which leases' connections opened and closed."""

    def __init__(
        self,
        *,
        break_first_after: int | None = None,
        fail: str | None = None,
        connect_delay: float = 0,
        echo_delay: float = 0.005,
    ):
        self.break_first_after = break_first_after
        self.fail = fail
        self.connect_delay = connect_delay
        self.echo_delay = echo_delay
        self.opened: list[str] = []
        self.closed: list[str] = []

    @asynccontextmanager
    async def __call__(self, service, lease, tls, portal, timeout, record):
        record["dial_attempts"] = 3
        if self.fail == "hang":
            await sleep_forever()
        if self.fail == "error":
            raise ConnectionError("dial failed")
        await sleep(self.connect_delay)
        first = lease not in self.opened
        self.opened.append(lease)
        tx, rx = create_memory_object_stream[bytes](1)
        try:
            async with StapledObjectStream(tx, rx) as loop:
                yield FakeEcho(loop, self.break_first_after if first else None, self.echo_delay)
        finally:
            self.closed.append(lease)


def _ctx(
    tmp_path, monkeypatch, router: FakeRouter, modes=("ok", "ok"), duration=0.2, ready_delay=0, warmup=0
) -> StepContext:
    monkeypatch.setattr(router_traffic, "routed_echo_stream", router)
    observer = Observer(api=None, namespace="perf", label_selector="x=y")  # ty: ignore[invalid-argument-type]
    n = len(modes)
    ctx = StepContext(
        run_id="ovd-test",
        pool="ovd-20261130-120000-abcd-s001-r001",
        kube=FakeKube(),  # ty: ignore[invalid-argument-type]
        observer=observer,
        ledger=Ledger(tmp_path / "owned.jsonl"),
        workdir=tmp_path,
        step=RouterTrafficLoad(
            exporters=n,
            clients=n,
            concurrent_sessions=n,
            payload_bytes=64,
            warmup=warmup,
            duration=duration,
            operation_timeout=0.5,
        ),
        recorder=Recorder(tmp_path / "operations.jsonl"),
    )
    ctx.clients = {f"c{i}": FakeService(observer, f"c{i}", mode, ready_delay) for i, mode in enumerate(modes)}  # ty: ignore[invalid-assignment]
    return ctx


def _released(ctx: StepContext, router: FakeRouter) -> None:
    for service in ctx.clients.values():
        assert len(service.deleted) == 1  # ty: ignore[missing-attribute]
        assert ctx.observer.history("leases", service.deleted[0]) == []  # ty: ignore[missing-attribute]
    assert sorted(router.closed) == sorted(router.opened)


@pytest.mark.anyio
@pytest.mark.usefixtures("_no_failure_pause")
async def test_sessions_echo_reconnect_after_a_broken_stream_and_release(tmp_path, monkeypatch):
    # The first connection carries the setup echo and one cycle, then breaks.
    router = FakeRouter(break_first_after=2)
    ctx = _ctx(tmp_path, monkeypatch, router)
    await RouterTraffic().run_step(ctx, ctx.step)

    setup = [r for r in ctx.recorder.records if r.get("setup")]
    cycles = [r for r in ctx.recorder.records if not r.get("setup")]
    echoes = [r for r in cycles if r["op"] == "echo"]
    buckets = [r for r in cycles if r["op"] == "echo_bucket"]
    leases = sorted(r["lease"] for r in setup)
    assert len(set(leases)) == 2
    for r in setup:
        assert r["op"] == "session_setup" and r["outcome"] == "ok" and "stage" not in r
        assert r["exporter"] == f"{r['client']}-exporter" and r["dial_attempts"] == 3
        assert r["lease_ready_ms"] >= 0 and r["session_ready_ms"] >= 0
    for lease in leases:
        mine = [r for r in echoes if r["lease"] == lease]
        # Only the failed echo and the cycle that reconnected are recorded whole; the other echoes are bucketed.
        failed, reconnected = sorted(mine, key=lambda r: r["outcome"])
        assert failed["outcome"] == "error" and failed["stage"] == "echo"
        assert failed["error"].startswith("BrokenResourceError")
        assert reconnected["outcome"] == "ok" and reconnected["reconnect_ms"] >= 0
        assert reconnected["op"] == "echo" and reconnected["bytes"] == 128 and reconnected["rtt_ms"] >= 0
        assert router.opened.count(lease) == 2
    _released(ctx, router)

    # Setup samples are neither cycles nor measured time.
    summary = summarize(
        ctx.recorder.records, RouterTraffic.metrics, ctx.measured_seconds, setup_metrics=RouterTraffic.setup_metrics
    )
    assert summary["completed_cycles"] == sum(r["count"] for r in buckets) + 2
    assert (summary["errors"], summary["timeouts"]) == (2, 0)
    assert summary["reconnect_ms"] is not None
    assert summary["setup"]["completed"] == 2
    # A cycle lasts at least its round trip, and little more here.
    busy = (sum(r["rtt_ms_sum"] for r in buckets) + sum(r["rtt_ms"] for r in echoes if "rtt_ms" in r)) / 1000
    assert ctx.achieved_concurrency is not None
    cycle_seconds = ctx.achieved_concurrency * ctx.measured_seconds
    assert 0.8 * cycle_seconds <= busy <= 1.02 * cycle_seconds


@pytest.mark.anyio
async def test_latencies_match_the_known_delays(tmp_path, monkeypatch):
    router = FakeRouter(connect_delay=0.1, echo_delay=0.05)
    ctx = _ctx(tmp_path, monkeypatch, router, duration=0.3, ready_delay=0.1)
    await RouterTraffic().run_step(ctx, ctx.step)

    setup = [r for r in ctx.recorder.records if r.get("setup")]
    cycles = [r for r in ctx.recorder.records if not r.get("setup")]
    assert len(setup) == 2 and cycles
    # Waits start before the delays do, so they can only add scheduling overhead.
    expected = {"lease_ready_ms": 100, "session_ready_ms": 150}
    for r in setup:
        for metric, delay_ms in expected.items():
            assert delay_ms - 5 <= r[metric] < delay_ms + 500, (metric, r[metric])
    for r in cycles:
        assert r["op"] == "echo_bucket" and 45 <= r["rtt_ms_min"] <= r["rtt_ms_max"] < 130, r
        assert 45 <= r["rtt_ms_sum"] / r["count"] < 130
    summary = summarize(ctx.recorder.records, RouterTraffic.metrics, ctx.measured_seconds, totals=("bytes",))
    assert 45 <= summary["rtt_ms"]["p50"] <= summary["rtt_ms"]["p99"] < 130
    assert summary["bytes"] == 128 * summary["completed_cycles"] > 0


@pytest.mark.anyio
async def test_echoes_are_bucketed_and_warmup_is_excluded(tmp_path, monkeypatch):
    router = FakeRouter(echo_delay=0.001)
    ctx = _ctx(tmp_path, monkeypatch, router, duration=0.3, warmup=0.2)
    await RouterTraffic().run_step(ctx, ctx.step)
    for service in ctx.clients.values():
        assert isinstance(service, FakeService)
        assert service.duration_seconds == pytest.approx(0.2 + 0.3 + 4 * 0.5 + 2 * 0.5 + 1)

    cycles = [r for r in ctx.recorder.records if not r.get("setup")]
    warmup = [r for r in cycles if r["warmup"]]
    measured = [r for r in cycles if not r["warmup"]]
    # Hundreds of echoes, one record per worker and second (the window is shorter than a second).
    assert [len(warmup), len(measured)] == [2, 2]
    assert all(r["op"] == "echo_bucket" and r["outcome"] == "ok" for r in cycles)
    assert {r["second"] for r in warmup} == {-1} and {r["second"] for r in measured} == {0}
    assert sum(r["count"] for r in cycles) > 50
    assert (tmp_path / "operations.jsonl").read_text().count("\n") == len(ctx.recorder.records)

    summary = summarize(ctx.recorder.records, RouterTraffic.metrics, ctx.measured_seconds, totals=("bytes",))
    assert summary["warmup_cycles"] == sum(r["count"] for r in warmup)
    assert summary["completed_cycles"] == sum(r["count"] for r in measured)
    assert summary["bytes"] == 128 * summary["completed_cycles"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode, fail, stage, outcome, error",
    [
        ("unsatisfiable", None, "lease_ready", "error", "ConditionFailedError"),
        ("create_error", None, "lease_ready", "error", "RuntimeError: controller unavailable"),
        ("ok", "error", "connect", "error", "ConnectionError: dial failed"),
        ("ok", "hang", "connect", "timeout", "TimeoutError"),
    ],
)
async def test_setup_failure_fails_the_repetition_and_releases(
    tmp_path, monkeypatch, mode, fail, stage, outcome, error
):
    router = FakeRouter(fail=fail)
    ctx = _ctx(tmp_path, monkeypatch, router, modes=(mode, "ok"))
    # Raised inside run_step's task groups; the CLI unwraps them for display.
    failure = pytest.RaisesExc(RuntimeError, match="sessions failed to open")
    with fail_after(5), pytest.RaisesGroup(failure, flatten_subgroups=True):
        await RouterTraffic().run_step(ctx, ctx.step)

    records = {r["client"]: r for r in ctx.recorder.records}
    assert all(r.get("setup") for r in records.values())  # no cycle ran
    failed = records["c0"]
    assert (failed["stage"], failed["outcome"]) == (stage, outcome) and failed["error"].startswith(error)
    if stage == "connect":
        assert failed["dial_attempts"] == 3 and "lease_ready_ms" in failed
    else:
        assert records["c1"]["outcome"] == "ok"
    _released(ctx, router)


@pytest.mark.anyio
async def test_cancelled_run_still_closes_sessions_and_releases_leases(tmp_path, monkeypatch):
    router = FakeRouter()
    ctx = _ctx(tmp_path, monkeypatch, router, duration=30)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(RouterTraffic().run_step, ctx, ctx.step)
            while ctx.window is None:
                await sleep(0.01)
            await sleep(0.1)
            tg.cancel_scope.cancel()
    assert len(router.opened) == 2
    # The echoes so far are written even though their second never ended.
    assert [r["op"] for r in ctx.recorder.records if not r.get("setup")] == ["echo_bucket"] * 2
    _released(ctx, router)


@pytest.mark.anyio
async def test_a_hanging_ca_bundle_read_ends_at_the_operation_timeout(tmp_path, monkeypatch):
    # The CA read happens before any session opens, so it must not outlive the step's own bound.
    router = FakeRouter()
    ctx = _ctx(tmp_path, monkeypatch, router)

    async def hang():
        await sleep_forever()

    monkeypatch.setattr(ctx.kube, "get_ca_bundle", hang)
    start = time.monotonic()
    with fail_after(3):
        with pytest.raises(TimeoutError):
            await RouterTraffic().run_step(ctx, ctx.step)
    # The 0.5s operation timeout ended it, well before the outer guard; no session ever opened.
    assert time.monotonic() - start < 2
    assert router.opened == []


def test_objects_are_the_planned_counts():
    load = RouterTrafficLoad(exporters=3, clients=4, concurrent_sessions=2)
    assert RouterTraffic().objects(load.steps()[0]) == {"clients": 4, "exporters": 3, "leases": 2}


@pytest.mark.anyio
async def test_setup_creates_the_pool_and_waits_for_exporters():
    calls = []

    class Ctx:
        async def create_clients_and_mock_exporters(self, **counts):
            calls.append(counts)

        async def wait_for_available_exporters(self):
            calls.append("wait")

    load = RouterTrafficLoad(exporters=3, clients=2, concurrent_sessions=2)
    await RouterTraffic().setup(Ctx(), load)  # ty: ignore[invalid-argument-type]
    assert calls == [{"clients": 2, "exporters": 3}, "wait"]
