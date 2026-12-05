"""Exercise the production lifecycle with real session sockets and controlled I/O."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest
import structlog.contextvars
from anyio import Event, create_task_group, fail_after, sleep_forever
from anyio.lowlevel import checkpoint
from google.protobuf import empty_pb2
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc

from jumpstarter.common import ExporterStatus, LeaseHookPhase
from jumpstarter.config.exporter import HookConfigV1Alpha1, HookInstanceConfigV1Alpha1
from jumpstarter.driver import Driver, export
from jumpstarter.exporter.exporter import Exporter
from jumpstarter.exporter.fsm import AwaitingLeaseRelease, BeforeLeaseHook, Leased, LeaseReady, ShutdownMode
from jumpstarter.exporter.fsm.lease_context import LeaseContext
from jumpstarter.exporter.fsm.states import RecoveringLease
from jumpstarter.exporter.hooks import HookExecutionError, HookExecutor
from jumpstarter.exporter.lease_hooks import HOOK_FAILURE_ACTIONS
from jumpstarter.fsm import ExitFSM, FSMRunner

pytestmark = pytest.mark.anyio


class PingDriver(Driver):
    @classmethod
    def client(cls):
        return "jumpstarter.client.DriverClient"

    @export
    def ping(self) -> str:
        return "pong"


@dataclass(kw_only=True)
class LocalExporter(Exporter):
    trace: list[tuple[str, str]] = field(default_factory=list)
    leases: list[LeaseContext] = field(default_factory=list)
    changed: Event = field(default_factory=Event)
    closing: Event = field(default_factory=Event)
    closed: Event = field(default_factory=Event)
    close_gate: Event | None = None
    controller: MagicMock = field(default_factory=lambda: MagicMock(ReleaseLease=AsyncMock()))
    _last_status_lease: str = ""

    @asynccontextmanager
    async def session(self):
        yield  # Registration RPCs have their own tests; lease sessions below are real.

    @asynccontextmanager
    async def _controller_stub(self):
        yield self.controller

    async def _send_report_status_rpc(self, request) -> bool:
        return True

    async def report_status(
        self, status: ExporterStatus, message: str = "", *, lease: LeaseContext | None = None
    ) -> None:
        await super().report_status(status, message, lease=lease)
        self._last_status_lease = lease.key.name if lease else ""
        self.trace.append((status.name, self._last_status_lease))
        changed, self.changed = self.changed, Event()
        changed.set()

    async def wait_status(self, status: ExporterStatus, lease_name: str | None = None) -> None:
        while True:
            changed = self.changed
            if self._exporter_status == status and (lease_name is None or self._last_status_lease == lease_name):
                return
            await changed.wait()

    @asynccontextmanager
    async def session_for_lease(self, reset_device: bool = True):
        # Leased, the state that owns this session, is current while it opens.
        state = self.fsm.runner.current_state if self.fsm.runner else None
        assert isinstance(state, Leased)
        lease = state.lease
        self.trace.append(("open", lease.key.name))
        try:
            async with super().session_for_lease(reset_device=reset_device) as session:
                self.leases.append(lease)
                try:
                    yield session
                finally:
                    self.closing.set()
                    if self.close_gate is not None:
                        with fail_after(3, shield=True):
                            await self.close_gate.wait()
        finally:
            self.trace.append(("close", lease.key.name))
            self.closed.set()

    async def _retry_stream(self, stream_name, stream_factory, send_tx, backoff=0.5, outage_budget=None):
        try:
            await sleep_forever()
        finally:
            self.trace.append(("stream closed", stream_name))


def make_exporter(**kwargs) -> LocalExporter:
    return LocalExporter(
        channel_factory=AsyncMock(), device_factory=PingDriver, labels={}, exporter_name="test-exporter", **kwargs
    )


def hooks() -> HookExecutor:
    hook = HookInstanceConfigV1Alpha1(script="echo hook", timeout=3)
    return HookExecutor(config=HookConfigV1Alpha1(before_lease=hook, after_lease=hook))


async def hook_driver_call(lease: LeaseContext) -> None:
    assert lease.session is not None
    assert Path(lease.socket_path).exists() and Path(lease.hook_socket_path).exists()
    async with grpc.aio.insecure_channel(f"unix://{lease.hook_socket_path}") as channel:
        stub = jumpstarter_pb2_grpc.ExporterServiceStub(channel)
        await stub.DriverCall(
            jumpstarter_pb2.DriverCallRequest(uuid=str(lease.session.root_device.uuid), method="ping"), timeout=2
        )


async def test_end_session_keeps_reservation_socket_and_final_status(monkeypatch):
    executor = hooks()
    after_calls: list[str] = []

    async def before(lease):
        await hook_driver_call(lease)

    async def after(lease):
        after_calls.append(lease.key.name)
        await hook_driver_call(lease)

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)
    exporter = make_exporter(hook_executor=executor)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                jumpstarter_pb2.StatusResponse(leased=True, lease_name="A", client_name="client")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            lease = exporter.leases[0]
            async with grpc.aio.insecure_channel(f"unix://{lease.socket_path}") as channel:
                stub = jumpstarter_pb2_grpc.ExporterServiceStub(channel)
                assert (await stub.EndSession(jumpstarter_pb2.EndSessionRequest(), timeout=2)).success
                await exporter.wait_status(ExporterStatus.AVAILABLE)
                assert not exporter.closed.is_set()
                assert exporter.fsm.runner is not None
                assert isinstance(exporter.fsm.runner.current_state, AwaitingLeaseRelease)
                assert exporter.fsm.runner.current_state.lease is lease
                status = await stub.GetStatus(empty_pb2.Empty(), timeout=2)
                assert status.status == ExporterStatus.AVAILABLE.to_proto()
                await stub.EndSession(jumpstarter_pb2.EndSessionRequest(), timeout=2)
                exporter.stop(wait_for_lease_exit=True)
                await checkpoint()
                assert not exporter.closed.is_set()
                exporter.fsm.inputs.publish_lease_assignment(None)
    assert after_calls == ["A"]
    exporter.controller.ReleaseLease.assert_not_awaited()
    assert exporter.closed.is_set() and not Path(lease.socket_path).exists()
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)
    assert ("stream closed", "Status") in exporter.trace and ("stream closed", "Listen") in exporter.trace


async def test_drain_alone_does_not_finish_active_lease():
    exporter = make_exporter()
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            lease = exporter.leases[0]
            exporter.stop(wait_for_lease_exit=True)
            exporter.fsm.inputs.publish_lease_assignment("A", "reevaluated")
            while lease.client_name != "reevaluated":
                await checkpoint()
            assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, LeaseReady)
            assert not exporter.closed.is_set() and exporter.fsm.inputs.snapshot().end_session is None
            exporter.fsm.inputs.publish_lease_assignment("B")
    assert [lease.key.name for lease in exporter.leases] == ["A"]
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


async def test_drain_while_idle_stops_immediately():
    """An idle exporter has no lease to wait for (#1364): Available honors the drain at once."""
    exporter = make_exporter()
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment(None)
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop(wait_for_lease_exit=True, should_unregister=True)
    assert exporter.leases == []
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


@pytest.mark.parametrize("replacement", ["A", "C"])
async def test_reassignment_waits_for_hooks_and_full_teardown(monkeypatch, replacement):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor, close_gate=Event())
    entered, release = Event(), Event()
    contexts = []

    async def before(lease):
        exporter.trace.append(("before", lease.key.name))
        contexts.append(structlog.contextvars.get_contextvars())
        await hook_driver_call(lease)
        if len(exporter.leases) == 1:
            entered.set()
            with fail_after(3):
                await release.wait()
        exporter.trace.append(("before done", lease.key.name))

    async def after(lease):
        await hook_driver_call(lease)
        exporter.trace.append(("after", lease.key.name))

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)
    with fail_after(8):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A", "client", {"build_id": "42"})
            await entered.wait()
            old = exporter.leases[0]
            exporter.fsm.inputs.publish_lease_assignment(None if replacement == "A" else "B")
            exporter.fsm.inputs.publish_lease_assignment(replacement, "new-client")
            await checkpoint()
            assert ("after", "A") not in exporter.trace
            release.set()
            await exporter.closing.wait()
            assert len(exporter.leases) == 1 and not exporter.closed.is_set()
            assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, Leased)
            assert exporter.close_gate is not None
            exporter.close_gate.set()
            await exporter.wait_status(ExporterStatus.LEASE_READY, replacement)
            assert old.session is not None
            await old.session.EndSession(jumpstarter_pb2.EndSessionRequest(), None)
            await checkpoint()
            assert exporter.fsm.inputs.snapshot().end_session is None
            assert isinstance(exporter.fsm.runner.current_state, LeaseReady)
            exporter.stop()
    assert contexts[0]["build_id"] == "42" and "build_id" not in contexts[1]
    assert [lease.key.name for lease in exporter.leases] == ["A", replacement]
    trace = exporter.trace
    assert trace.index(("before done", "A")) < trace.index(("after", "A")) < trace.index(("close", "A"))
    assert [event for event in trace if event[0] in ("open", "close")] == [
        ("open", "A"),
        ("close", "A"),
        ("open", replacement),
        ("close", replacement),
    ]


@pytest.mark.parametrize("phase", ["before_lease", "after_lease"])
@pytest.mark.parametrize("policy", ["warn", "endLease", "exit", "unexpected"])
async def test_hook_failure_policy_and_cleanup_eligibility(monkeypatch, phase, policy):  # noqa: C901
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    calls: list[str] = []

    async def execute(config, lease, source):
        called = "before_lease" if source.name == "BEFORE_LEASE_HOOK" else "after_lease"
        calls.append(called)
        await hook_driver_call(lease)
        if called != phase:
            return None
        if policy == "warn":
            return "warning"
        if policy == "unexpected":
            raise RuntimeError("unexpected failure")
        raise HookExecutionError("hook failed", policy, phase)

    monkeypatch.setattr(executor, "_execute_hook", execute)
    with fail_after(8):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")  # Cleanup eligibility is not an assigned client name.
            if phase == "after_lease" or policy == "warn":
                await exporter.wait_status(ExporterStatus.LEASE_READY)
                if phase == "before_lease" and policy == "warn":
                    session = exporter.leases[0].session
                    assert session is not None and session._status_message.startswith("[HOOK_WARNING]")
                session = exporter.leases[0].session
                assert session is not None
                await session.EndSession(jumpstarter_pb2.EndSessionRequest(), None)
            if policy == "warn":
                await exporter.wait_status(ExporterStatus.AVAILABLE)
                if phase == "after_lease":
                    session = exporter.leases[0].session
                    assert session is not None and session._status_message.startswith("[HOOK_WARNING]")
            else:
                failed = (
                    ExporterStatus.BEFORE_LEASE_HOOK_FAILED
                    if phase == "before_lease"
                    else ExporterStatus.AFTER_LEASE_HOOK_FAILED
                )
                await exporter.wait_status(failed)
                assert not exporter.closed.is_set()
                if policy == "endLease":
                    await exporter.closed.wait()
                    exporter.fsm.inputs.publish_lease_assignment("A", "duplicate", {"job": "changed"})
                elif policy == "exit":
                    assert exporter.exit_code == 1
                    shutdown = exporter.fsm.inputs.snapshot().shutdown
                    assert shutdown is not None and shutdown.mode == ShutdownMode.DRAIN
                else:
                    session = exporter.leases[0].session
                    assert session is not None
                    await session.EndSession(jumpstarter_pb2.EndSessionRequest(), None)
                    if phase == "before_lease":
                        await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    assert calls == (
        ["before_lease"]
        if phase == "before_lease" and policy in ("endLease", "exit")
        else ["before_lease", "after_lease"]
    )
    assert exporter.controller.ReleaseLease.await_count == (1 if policy == "endLease" else 0)
    assert len(exporter.leases) == 1


@pytest.mark.parametrize("failure", ["auth", "invalid", "outage"])
async def test_terminal_stream_failure_defers_shutdown_and_overrides_hook_exit(monkeypatch, failure):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    entered, finish_hook, fail_stream, failed = Event(), Event(), Event(), Event()
    original_retry = Exporter._retry_stream.__get__(exporter, Exporter)

    async def before(lease):
        entered.set()
        with fail_after(3):
            await finish_hook.wait()

    async def after(lease):
        exporter.trace.append(("after", lease.key.name))

    async def stream(controller):
        await fail_stream.wait()
        if failure == "outage":
            return
        code = grpc.StatusCode.UNAUTHENTICATED if failure == "auth" else grpc.StatusCode.INVALID_ARGUMENT
        raise grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), "terminal failure")
        yield

    async def retry(name, factory, sender, backoff=0.5, outage_budget=None):
        if name == "Listen":
            await sleep_forever()
        try:
            await original_retry(name, stream, sender, outage_budget=0 if failure == "outage" else None)
        finally:
            failed.set()

    monkeypatch.setattr(exporter, "_retry_stream", retry)
    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await entered.wait()
            exporter.stop(wait_for_lease_exit=True, exit_code=1, should_unregister=True)
            fail_stream.set()
            await failed.wait()
            assert not exporter.closed.is_set()
            finish_hook.set()
    assert exporter.exit_code == (1 if failure == "invalid" else 75)
    assert ("after", "A") in exporter.trace and exporter.closed.is_set()
    shutdown = exporter.fsm.inputs.snapshot().shutdown
    assert shutdown is not None and shutdown.should_unregister is False
    exporter.controller.ReleaseLease.assert_not_awaited()


async def test_exit_on_lease_end_stops_sidecar_after_teardown(monkeypatch):
    exporter = make_exporter(exit_on_lease_end=True, close_gate=Event())
    sidecar = MagicMock(side_effect=lambda: exporter.trace.append(("sidecar", "")))
    monkeypatch.setattr("jumpstarter.exporter.exporter.shutdown_runtime_sidecar", sidecar)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            # AVAILABLE is reported with the first status, not at registration.
            await exporter.fsm.inputs.send(jumpstarter_pb2.StatusResponse())
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            assert exporter.fsm.inputs.snapshot().shutdown is None
            exporter.fsm.inputs.publish_lease_assignment("A")
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.fsm.inputs.publish_lease_assignment("B")
            await exporter.closing.wait()
            sidecar.assert_not_called()
            assert exporter.close_gate is not None
            exporter.close_gate.set()
    sidecar.assert_called_once()
    assert exporter.trace.index(("close", "A")) < exporter.trace.index(("sidecar", ""))
    assert len(exporter.leases) == 1


@pytest.mark.parametrize("failure", ["setup", "close", "background"])
async def test_failure_unwinds_resources_and_never_admits_replacement(monkeypatch, failure):  # noqa: C901
    closed: list[str] = []
    fail_stream = Event()

    class FailingDriver(PingDriver):
        def reset(self):
            if failure == "setup":
                raise RuntimeError("setup failed")

        def close(self):
            closed.append("driver")
            if failure == "close":
                raise RuntimeError("close failed")

    exporter = make_exporter()
    exporter.device_factory = FailingDriver

    async def retry(name, factory, sender, backoff=0.5, outage_budget=None):
        if name == "Status":
            await fail_stream.wait()
            raise RuntimeError("background failed")
        await sleep_forever()

    if failure == "background":
        monkeypatch.setattr(exporter, "_retry_stream", retry)

    async def serve() -> None:
        with pytest.raises(ExceptionGroup):
            await exporter.serve()

    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            if failure != "setup":
                await exporter.wait_status(ExporterStatus.LEASE_READY)
                if failure == "background":
                    fail_stream.set()
                else:
                    exporter.fsm.inputs.publish_lease_assignment("B")
    assert closed == ["driver"]
    assert len(exporter.leases) <= 1
    assert exporter.fsm.runner is not None and not isinstance(exporter.fsm.runner.current_state, ExitFSM)
    assert exporter._background_done.is_set()
    if exporter.leases:
        assert not Path(exporter.leases[0].socket_path).exists()


async def test_standalone_keeps_its_hook_and_shutdown_path(monkeypatch):
    executor = hooks()
    calls = []

    async def execute(config, lease, source):
        calls.append(source.name)
        await hook_driver_call(lease)

    monkeypatch.setattr(executor, "_execute_hook", execute)
    exporter = make_exporter(hook_executor=executor)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve_standalone_tcp, "127.0.0.1", 0)
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.stop()
    assert calls == ["BEFORE_LEASE_HOOK", "AFTER_LEASE_HOOK"]
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


@pytest.mark.parametrize("finish", ["end_session", "stop"])
async def test_standalone_defers_requests_and_runs_cleanup_once(monkeypatch, finish):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    entered, release = Event(), Event()
    calls = []

    async def before(lease):
        calls.append("before")
        entered.set()
        with fail_after(3):
            await release.wait()
        calls.append("before done")

    async def after(lease):
        calls.append("after")
        await hook_driver_call(lease)

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve_standalone_tcp, "127.0.0.1", 0)
            await entered.wait()
            assert exporter.fsm.runner is not None
            state = exporter.fsm.runner.current_state
            assert isinstance(state, BeforeLeaseHook)
            lease = state.lease
            assert isinstance(lease, LeaseContext)
            if finish == "end_session":
                assert lease.session is not None
                await lease.session.EndSession(jumpstarter_pb2.EndSessionRequest(), None)
                await lease.session.EndSession(jumpstarter_pb2.EndSessionRequest(), None)
            else:
                exporter.stop(wait_for_lease_exit=True)
            await checkpoint()
            assert calls == ["before"]
            release.set()
            if finish == "end_session":
                await exporter.wait_status(ExporterStatus.AVAILABLE)
                assert Path(lease.socket_path).exists()
                assert exporter.fsm.runner is not None
                assert isinstance(exporter.fsm.runner.current_state, AwaitingLeaseRelease)
                exporter.stop()
    assert calls == ["before", "before done", "after"]
    assert lease is not None and not Path(lease.socket_path).exists()
    assert isinstance(exporter.channel_factory, AsyncMock)
    exporter.channel_factory.assert_not_awaited()


@pytest.mark.parametrize("policy", ["endLease", "exit"])
async def test_standalone_before_failure_skips_after_hook(monkeypatch, policy):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    after = AsyncMock()

    async def before(lease):
        raise HookExecutionError("failed", policy, "before_lease")

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve_standalone_tcp, "127.0.0.1", 0)
            if policy == "endLease":
                await exporter.wait_status(ExporterStatus.BEFORE_LEASE_HOOK_FAILED)
                exporter.stop()
    after.assert_not_awaited()
    assert isinstance(exporter.channel_factory, AsyncMock)
    exporter.channel_factory.assert_not_awaited()
    assert exporter.exit_code == (1 if policy == "exit" else None)
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


async def test_release_during_setup_skips_hooks_and_listen(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="jumpstarter.fsm")
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    prepared, finish_setup = Event(), Event()
    session_for_lease = exporter.session_for_lease
    before, after = AsyncMock(), AsyncMock()
    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", after)

    @asynccontextmanager
    async def prepare(**kwargs):
        async with session_for_lease(**kwargs) as session:
            prepared.set()
            await finish_setup.wait()
            yield session

    monkeypatch.setattr(exporter, "session_for_lease", prepare)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await prepared.wait()
            exporter.fsm.inputs.publish_lease_assignment(None)
            exporter.stop(wait_for_lease_exit=True)
            finish_setup.set()
    before.assert_not_awaited()
    after.assert_not_awaited()
    assert ("stream closed", "Listen") not in exporter.trace
    assert not any(status == "LEASE_READY" for status, _ in exporter.trace)
    assert [
        record.getMessage().split()[-2]
        for record in caplog.records
        if record.getMessage().startswith("FSM exporter/Leased run ") and record.getMessage().endswith(" started")
    ] == ["BeforeLeaseHook", "LeaseReady", "AfterLeaseHook", "AwaitingLeaseRelease"]
    assert exporter.closed.is_set()


async def test_connections_finish_before_session_teardown(monkeypatch):
    exporter = make_exporter()
    connected, finished = Event(), Event()

    async def retry(name, factory, sender, backoff=0.5, outage_budget=None):
        if name == "Listen":
            await sender.send(jumpstarter_pb2.ListenResponse(router_endpoint="router", router_token="token"))
        await sleep_forever()

    async def connection(path, endpoint, token, tls, grpc_options):
        assert (endpoint, token) == ("router", "token")
        connected.set()
        try:
            await sleep_forever()
        finally:
            assert Path(path).exists() and not exporter.closed.is_set()
            with fail_after(1, shield=True):
                await checkpoint()
                finished.set()

    monkeypatch.setattr(exporter, "_retry_stream", retry)
    monkeypatch.setattr(exporter, "_handle_client_conn", connection)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await connected.wait()
            exporter.stop()
    assert finished.is_set() and exporter.closed.is_set()


@pytest.mark.parametrize("failed", [False, True])
async def test_remote_connections_wait_for_published_before_hook_outcome(monkeypatch, failed):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    entered, finish_hook, dialed, connected = Event(), Event(), Event(), Event()

    async def before(lease):
        await hook_driver_call(lease)
        entered.set()
        with fail_after(3):
            await finish_hook.wait()
        if failed:
            raise HookExecutionError("failed", "exit", "before_lease")

    async def retry(name, factory, sender, backoff=0.5, outage_budget=None):
        if name == "Listen":
            await sender.send(jumpstarter_pb2.ListenResponse(router_endpoint="router", router_token="token"))
            dialed.set()
        await sleep_forever()

    async def connection(*args):
        expected = ExporterStatus.BEFORE_LEASE_HOOK_FAILED if failed else ExporterStatus.LEASE_READY
        assert exporter.exporter_status == expected
        connected.set()
        await sleep_forever()

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(executor, "execute_after_lease_hook", AsyncMock(return_value=None))
    monkeypatch.setattr(exporter, "_retry_stream", retry)
    monkeypatch.setattr(exporter, "_handle_client_conn", connection)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await entered.wait()
            await dialed.wait()
            assert not connected.is_set()
            finish_hook.set()
            await connected.wait()
            exporter.stop()
    assert exporter.closed.is_set()


@pytest.mark.parametrize("change", ["same_name", "replacement", "stop_now"])
async def test_release_retries_check_assignment_generation_and_shutdown(monkeypatch, change):
    exporter = make_exporter()
    exporter.fsm.inputs.publish_lease_assignment("A")
    assignment = exporter.fsm.inputs.snapshot().lease_assignment
    assert assignment is not None
    error = grpc.aio.AioRpcError(grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata(), "retry")
    exporter.controller.ReleaseLease.side_effect = error

    async def backoff(delay):
        if change == "stop_now":
            exporter.stop()
        else:
            exporter.fsm.inputs.publish_lease_assignment(None)
            exporter.fsm.inputs.publish_lease_assignment("A" if change == "same_name" else "B")

    monkeypatch.setattr("anyio.sleep", backoff)
    with fail_after(2):
        await exporter.request_lease_release(assignment.key)
    exporter.controller.ReleaseLease.assert_awaited_once()
    assert exporter.controller.ReleaseLease.await_args.args[0].name == "A"


async def test_stop_now_is_bounded_while_release_rpc_is_stalled(monkeypatch):
    executor = hooks()
    exporter = make_exporter(hook_executor=executor)
    releasing = Event()

    async def before(lease):
        raise HookExecutionError("failed", "endLease", "before_lease")

    async def release(request, **kwargs):
        releasing.set()
        await sleep_forever()

    async def visibility_delay(delay):
        await checkpoint()

    monkeypatch.setattr(executor, "execute_before_lease_hook", before)
    monkeypatch.setattr("jumpstarter.exporter.fsm.states.sleep", visibility_delay)
    monkeypatch.setattr("jumpstarter.exporter.exporter._LEASE_RELEASE_TIMEOUT", 0.05)
    exporter.controller.ReleaseLease.side_effect = release
    with fail_after(2):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            exporter.fsm.inputs.publish_lease_assignment("A")
            await releasing.wait()
            exporter.stop()
    assert exporter.closed.is_set()
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


# --- Exporter restarts: the lease outlives the process (controller hook records) ---


def hook_state(phase: LeaseHookPhase, on_failure: str = "warn", message: str = "", attempts: int = 1):
    return jumpstarter_pb2.LeaseHookState(
        phase=jumpstarter_pb2.LeaseHookPhase.ValueType(phase),
        on_failure=HOOK_FAILURE_ACTIONS.get(on_failure, jumpstarter_pb2.LEASE_HOOK_FAILURE_ACTION_UNSPECIFIED),
        message=message,
        attempts=attempts,
    )


def lease_hooks_record(before=None, after=None, lease_name="A", lease_uid="u1", client_name="client"):
    return jumpstarter_pb2.LeaseHooks(
        lease_name=lease_name,
        lease_uid=lease_uid,
        client_name=client_name,
        **({"before_lease": before} if before is not None else {}),
        **({"after_lease": after} if after is not None else {}),
    )


def status_with_hooks(record, *, leased=False, lease_name="", lease_uid=""):
    return jumpstarter_pb2.StatusResponse(
        leased=leased, lease_name=lease_name, lease_uid=lease_uid, lease_hooks=record
    )


class HookRecordController:
    """Controller mock that keeps the exporter's lease hook record like the controller."""

    def __init__(self, refuse_with: grpc.StatusCode | None = None):
        self.record: dict[str, jumpstarter_pb2.LeaseHookState] = {}
        self.refuse_with = refuse_with
        self.controller = MagicMock(ReleaseLease=AsyncMock())
        self.controller.UpdateLeaseHooks = AsyncMock(side_effect=self._update)

    async def _update(self, request, **kwargs):
        if self.refuse_with is not None:
            raise grpc.aio.AioRpcError(self.refuse_with, grpc.aio.Metadata(), grpc.aio.Metadata(), "refused")
        if request.HasField("before_lease"):
            self.record["before_lease"] = request.before_lease
        if request.HasField("after_lease"):
            self.record["after_lease"] = request.after_lease
        return jumpstarter_pb2.LeaseHooks()


def restart_exporter(refuse_with: grpc.StatusCode | None = None) -> tuple[LocalExporter, HookRecordController]:
    exporter = make_exporter(hook_executor=hooks())
    hooks_controller = HookRecordController(refuse_with=refuse_with)
    exporter.controller = hooks_controller.controller
    return exporter, hooks_controller


def counting_driver(calls: list[str]):
    class CountingDriver(PingDriver):
        def reset(self):
            calls.append("reset")

    return CountingDriver


async def test_stop_during_live_tracked_lease_leaves_it_for_the_next_process(monkeypatch):
    exporter, hc = restart_exporter()
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(before=hook_state(LeaseHookPhase.SUCCEEDED)),
                                  leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.stop()
    # The lease is live and tracked: no cleanup, no release, no record of one.
    before.assert_not_awaited()  # resumed, not set up again
    after.assert_not_awaited()
    exporter.controller.ReleaseLease.assert_not_awaited()
    assert exporter._handed_off_lease == "A"
    assert "after_lease" not in hc.record
    assert exporter.closed.is_set()
    assert exporter.fsm.runner is not None and isinstance(exporter.fsm.runner.current_state, ExitFSM)


async def test_stop_during_live_untracked_lease_still_runs_cleanup(monkeypatch):
    exporter = make_exporter(hook_executor=hooks())
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            # A controller that keeps no hook records: the lease cannot outlive the process.
            await exporter.fsm.inputs.send(
                jumpstarter_pb2.StatusResponse(leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.stop()
    before.assert_awaited_once()
    after.assert_awaited_once()
    assert exporter._handed_off_lease is None
    assert exporter.closed.is_set()


@pytest.mark.parametrize("before_phase", [LeaseHookPhase.SUCCEEDED, LeaseHookPhase.SKIPPED])
async def test_resumed_lease_skips_setup_and_device_reset(monkeypatch, before_phase):
    calls: list[str] = []
    exporter, hc = restart_exporter()
    exporter.device_factory = counting_driver(calls)
    before = AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(before=hook_state(before_phase)),
                                  leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            session = exporter.leases[0].session
            exporter.stop()
    before.assert_not_awaited()
    assert hc.record == {}
    assert calls == []  # a resumed lease is not set up again, so its device is not reset
    assert session is not None
    assert session._status_message == "Ready for commands (lease resumed after exporter restart)"


async def test_resumed_lease_reports_its_recorded_setup_outcome(monkeypatch):
    exporter, hc = restart_exporter()
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(before=hook_state(LeaseHookPhase.FAILED, "warn", "boom")),
                                  leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            session = exporter.leases[0].session
            assert session is not None
            assert session._status_message.startswith("[HOOK_WARNING]")
            await exporter.fsm.inputs.send(status_with_hooks(
                lease_hooks_record(before=hook_state(LeaseHookPhase.FAILED, "warn", "boom"))))
            exporter.stop()
    before.assert_not_awaited()
    after.assert_awaited_once()  # the lease ended: its cleanup runs
    assert "before_lease" not in hc.record
    assert hc.record["after_lease"].phase == LeaseHookPhase.SUCCEEDED


@pytest.mark.parametrize("replacement", ["B", "A"])
@pytest.mark.parametrize("settled", [False, True])
async def test_recovery_keeps_recorded_identity_when_assignment_changes(replacement, settled):
    exporter, hc = restart_exporter()
    record = lease_hooks_record(before=hook_state(
        LeaseHookPhase.FAILED if settled else LeaseHookPhase.SUCCEEDED, "endLease"
    ))
    await exporter.fsm.inputs.send(status_with_hooks(record, leased=True, lease_name="A", lease_uid="u1"))
    takeover = exporter.fsm.inputs.snapshot().takeover
    assert takeover is not None
    await exporter.fsm.inputs.send(status_with_hooks(record, leased=True, lease_name=replacement, lease_uid="u2"))

    state = await RecoveringLease(exporter, takeover).run(exporter.fsm.inputs.snapshot())
    assert isinstance(state, Leased)
    key = state.lease.key
    if settled:
        await FSMRunner(BeforeLeaseHook(exporter, state.lease), exporter.fsm.inputs).run()
        assert exporter.leases == []
    else:
        await exporter.record_outcome(state.lease, "after_lease", None)
        await exporter.request_lease_release(key)
    assert key is not None and (key.name, key.uid) == ("A", "u1")
    exporter.fsm.inputs.request_end_session(key)
    assert exporter.fsm.inputs.snapshot().end_session is None
    exporter.controller.ReleaseLease.assert_not_awaited()
    request = hc.controller.UpdateLeaseHooks.call_args.args[0]
    assert (request.lease_name, request.lease_uid) == ("A", "u1")


@pytest.mark.parametrize("before_phase", [LeaseHookPhase.SUCCEEDED, LeaseHookPhase.RUNNING])
async def test_lease_ended_while_down_runs_owed_cleanup(monkeypatch, before_phase):
    exporter, hc = restart_exporter()
    calls: list[str] = []
    exporter.device_factory = counting_driver(calls)
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(before=hook_state(before_phase, attempts=3)))
            )
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    after.assert_awaited_once()
    before.assert_not_awaited()
    assert calls == []
    assert not any(status == "LEASE_READY" for status, _ in exporter.trace)
    if before_phase == LeaseHookPhase.RUNNING:
        assert hc.record["before_lease"].phase == LeaseHookPhase.FAILED
        assert hc.record["before_lease"].attempts == 3
    else:
        assert "before_lease" not in hc.record
    assert hc.record["after_lease"].phase == LeaseHookPhase.SUCCEEDED
    assert exporter.closed.is_set()  # the lease already ended: nothing waits for a release


async def test_cut_off_cleanup_runs_again_as_next_attempt(monkeypatch):
    exporter, hc = restart_exporter()
    after = AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(
                    before=hook_state(LeaseHookPhase.SUCCEEDED),
                    after=hook_state(LeaseHookPhase.RUNNING, attempts=1)))
            )
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    after.assert_awaited_once()
    assert hc.record["after_lease"].phase == LeaseHookPhase.SUCCEEDED
    assert hc.record["after_lease"].attempts == 2  # onInterrupt: rerun, as the next attempt


async def test_cut_off_hook_with_on_interrupt_fail_fails_without_running():
    hook = HookInstanceConfigV1Alpha1(script="echo should-not-run", timeout=3, on_interrupt="fail")
    exporter = make_exporter(hook_executor=HookExecutor(config=HookConfigV1Alpha1(before_lease=hook, after_lease=hook)))
    hc = HookRecordController()
    exporter.controller = hc.controller
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(
                    before=hook_state(LeaseHookPhase.SUCCEEDED),
                    after=hook_state(LeaseHookPhase.RUNNING, on_failure="warn", attempts=1)))
            )
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    # The hook never ran: its cut-off failure is handled by onFailure like any failure.
    assert hc.record["after_lease"].phase == LeaseHookPhase.FAILED
    assert "did not finish" in hc.record["after_lease"].message


async def test_refused_setup_record_skips_hook_and_closes_lease(monkeypatch):
    exporter, hc = restart_exporter(refuse_with=grpc.StatusCode.FAILED_PRECONDITION)
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(), leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.closed.wait()
            exporter.stop()
    # The controller refused the start (the lease is no longer assigned): the
    # hook must not run, and the lease closes without cleanup.
    before.assert_not_awaited()
    after.assert_not_awaited()
    assert hc.record == {}
    assert exporter.closed.is_set()


async def test_controller_without_hook_recording_runs_hooks_untracked(monkeypatch):
    exporter, hc = restart_exporter(refuse_with=grpc.StatusCode.UNIMPLEMENTED)
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(), leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.fsm.inputs.publish_lease_assignment(None)
            exporter.stop()
    before.assert_awaited_once()  # hooks run as before records existed
    after.assert_awaited_once()
    assert hc.record == {}
    assert exporter.closed.is_set()


@pytest.mark.parametrize("after_phase", [None, LeaseHookPhase.SUCCEEDED, LeaseHookPhase.FAILED, LeaseHookPhase.SKIPPED])
async def test_settled_lease_is_never_set_up_again(monkeypatch, caplog, after_phase):
    caplog.set_level(logging.INFO, logger="jumpstarter.fsm")
    exporter, hc = restart_exporter()
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    record = (
        lease_hooks_record(before=hook_state(LeaseHookPhase.FAILED, "endLease", "boom"))
        if after_phase is None
        else lease_hooks_record(before=hook_state(LeaseHookPhase.SUCCEEDED),
                                after=hook_state(after_phase, "endLease"))
    )
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(status_with_hooks(record, leased=True, lease_name="A", lease_uid="u1"))
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            # Leased ticks for the settled lease do not set it up again.
            await exporter.fsm.inputs.send(status_with_hooks(record, leased=True, lease_name="A", lease_uid="u1"))
            await checkpoint()
            assert exporter.leases == []
            exporter.stop()
    before.assert_not_awaited()
    after.assert_not_awaited()
    assert not any(status in ("open", "LEASE_READY") for status, _ in exporter.trace)
    assert [
        record.getMessage().split()[-2]
        for record in caplog.records
        if record.getMessage().startswith("FSM exporter/Leased run ") and record.getMessage().endswith(" started")
    ] == ["BeforeLeaseHook", "LeaseReady", "AfterLeaseHook", "AwaitingLeaseRelease"]
    assert exporter.controller.ReleaseLease.await_count == (1 if after_phase in (None, LeaseHookPhase.FAILED) else 0)
    if after_phase is None:
        assert hc.record["after_lease"].phase == LeaseHookPhase.SKIPPED  # no cleanup owed
    else:
        assert hc.record == {}  # completed outcomes must not be rewritten as skipped


async def test_cut_off_setup_runs_again_as_next_attempt(monkeypatch):
    exporter, hc = restart_exporter()
    before = AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(before=hook_state(LeaseHookPhase.RUNNING, attempts=1)),
                                  leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.fsm.inputs.publish_lease_assignment(None)
            exporter.stop()
    before.assert_awaited_once()  # onInterrupt: rerun, as the next attempt
    assert hc.record["before_lease"].phase == LeaseHookPhase.SUCCEEDED
    assert hc.record["before_lease"].attempts == 2


async def test_new_tracked_lease_records_hooks_and_resets_device(monkeypatch):
    calls: list[str] = []
    exporter, hc = restart_exporter()
    exporter.device_factory = counting_driver(calls)
    before, after = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    monkeypatch.setattr(exporter.hook_executor, "execute_after_lease_hook", after)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(), leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.LEASE_READY)
            exporter.fsm.inputs.publish_lease_assignment(None)
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    assert calls == ["reset"]  # a new lease sets the device up
    before.assert_awaited_once()
    after.assert_awaited_once()
    assert hc.record["before_lease"].phase == LeaseHookPhase.SUCCEEDED
    assert hc.record["after_lease"].phase == LeaseHookPhase.SUCCEEDED


async def test_end_lease_setup_failure_closes_the_hook_record(monkeypatch):
    """The controller holds an exporter whose record owes an afterLease hook, so a
    setup that fails with endLease must record the cleanup it will not run."""
    exporter, hc = restart_exporter()
    before = AsyncMock(side_effect=HookExecutionError("boom", "endLease", "before_lease"))
    monkeypatch.setattr(exporter.hook_executor, "execute_before_lease_hook", before)
    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(exporter.serve)
            await exporter.fsm.inputs.send(
                status_with_hooks(lease_hooks_record(), leased=True, lease_name="A", lease_uid="u1")
            )
            await exporter.wait_status(ExporterStatus.BEFORE_LEASE_HOOK_FAILED)
            # ReleasingLease keeps the failed status observable for a second
            # before releasing, then closes the lease without waiting for the
            # controller's unleased status.
            await exporter.wait_status(ExporterStatus.AVAILABLE)
            exporter.stop()
    before.assert_awaited_once()
    assert hc.record["after_lease"].phase == LeaseHookPhase.SKIPPED
    assert hc.record["after_lease"].message == "beforeLease hook failed"
    assert exporter.controller.ReleaseLease.await_count == 1


async def test_registration_declares_hook_recording_and_defers_available():
    exporter, hc = restart_exporter()
    controller = hc.controller
    # ExporterServiceStub(local_channel) builds its RPCs from channel.unary_unary.
    controller.unary_unary = MagicMock(return_value=AsyncMock(return_value=jumpstarter_pb2.GetReportResponse()))
    controller.Register = AsyncMock()
    controller.GetServiceEndpoints = AsyncMock(side_effect=grpc.aio.AioRpcError(
        grpc.StatusCode.UNIMPLEMENTED, grpc.aio.Metadata(), grpc.aio.Metadata(), "no telemetry"))
    await exporter._register_with_controller(controller)
    register_args = controller.Register.await_args
    assert register_args is not None
    assert register_args.args[0].records_lease_hooks is True
    assert exporter._exporter_status == ExporterStatus.OFFLINE  # AVAILABLE waits for the first status

    plain = make_exporter()  # no hooks configured: nothing to record
    plain_controller = HookRecordController().controller
    plain.controller = plain_controller
    plain_controller.unary_unary = controller.unary_unary
    plain_controller.Register = AsyncMock()
    plain_controller.GetServiceEndpoints = controller.GetServiceEndpoints
    await plain._register_with_controller(plain_controller)
    plain_args = plain_controller.Register.await_args
    assert plain_args is not None
    assert plain_args.args[0].records_lease_hooks is False
