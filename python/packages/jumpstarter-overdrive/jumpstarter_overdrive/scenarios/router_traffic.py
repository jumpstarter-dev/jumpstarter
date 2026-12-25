import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from anyio import CancelScope, Event, create_task_group, current_time, fail_after, sleep
from anyio.abc import AnyByteStream, TaskStatus
from anyio.from_thread import BlockingPortal
from grpc import StatusCode
from grpc.aio import AioRpcError
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc
from pydantic import model_validator

from ..config import Dimension, Load
from ..context import StepContext, deadline_exceeded, ms
from ..recorder import Buckets
from .base import Scenario
from .lease_scheduling import _failed, _lease_status, _ready
from jumpstarter.client import client_from_path
from jumpstarter.client.grpc import ClientService
from jumpstarter.common import TemporaryUnixListener
from jumpstarter.common.grpc import translate_grpc_exceptions
from jumpstarter.common.streams import connect_router_stream
from jumpstarter.config.tls import TLSConfigV1Alpha1

logger = logging.getLogger(__name__)

# The jumpstarter client's first Dial retry delay; it doubles up to 2s.
_DIAL_RETRY_DELAY = 0.3
# Leave 1 MiB of headroom for protobuf overhead under the standard 4 MiB gRPC limit.
_MAX_PAYLOAD_BYTES = 3 * 1024 * 1024
# The only driver classes the leased exporter may load into the runner: the two MOCK_EXPORTS
# configures. Anything else in a report falls back to StubDriverClient instead of importing.
_CLIENT_ALLOW = ["jumpstarter_driver_network.*", "jumpstarter_driver_power.*"]


class RouterTrafficLoad(Load):
    exporters: Dimension
    clients: Dimension
    concurrent_sessions: Dimension
    payload_bytes: Dimension = 4096

    @model_validator(mode="after")
    def _check_capacity(self) -> Self:
        for step in self.steps():
            if step.n("payload_bytes") > _MAX_PAYLOAD_BYTES:
                raise ValueError(f"payload_bytes must not exceed {_MAX_PAYLOAD_BYTES} per echo message")
            sessions = step.n("concurrent_sessions")
            if step.n("exporters") < sessions or step.n("clients") < sessions:
                raise ValueError(
                    f"every step needs at least as many exporters and clients as concurrent sessions, got "
                    f"exporters={step.n('exporters')} clients={step.n('clients')} concurrent_sessions={sessions}"
                )
        return self


class EchoMismatchError(Exception):
    pass


async def echo(stream: AnyByteStream, payload: bytes, timeout: float) -> None:
    """Send the payload and read it back; the echo may arrive in several chunks."""
    received = bytearray()
    with fail_after(timeout):
        await stream.send(payload)
        while len(received) < len(payload):
            received += await stream.receive()
    if received != payload:
        raise EchoMismatchError(f"sent {len(payload)} bytes, received {len(received)} different bytes")


def dial_retryable(e: AioRpcError) -> bool:
    """Lease ready can precede the exporter's readiness or its Listen stream reaching the controller."""
    details = e.details() or ""
    return e.code() == StatusCode.UNAVAILABLE or (e.code() == StatusCode.FAILED_PRECONDITION and "not ready" in details)


async def dial(service: ClientService, lease: str, timeout: float, record: dict[str, Any]):
    """Dial like Lease._dial_with_retry: retry while the exporter is not ready, within the timeout. Counts tries."""
    stub = jumpstarter_pb2_grpc.ControllerServiceStub(service.channel)
    deadline = time.monotonic() + timeout
    delay = _DIAL_RETRY_DELAY
    record["dial_attempts"] = 0
    with translate_grpc_exceptions():
        while True:
            record["dial_attempts"] += 1
            try:
                return await stub.Dial(
                    jumpstarter_pb2.DialRequest(lease_name=lease), timeout=max(deadline - time.monotonic(), 0.01)
                )
            except AioRpcError as e:
                if not dial_retryable(e) or time.monotonic() + delay >= deadline:
                    raise
            await sleep(delay)
            delay = min(delay * 2, 2.0)


@asynccontextmanager
async def routed_echo_stream(
    service: ClientService,
    lease: str,
    tls: TLSConfigV1Alpha1,
    portal: BlockingPortal,
    timeout: float,
    record: dict[str, Any],
):
    """Connect like ``jmp shell``: Dial, tunnel a local socket through the router, open the exporter's echo driver.

    Unlike Lease.serve_unix_async, a connection dials only once, as its router token is all the tunnel needs.
    """
    start = time.monotonic()
    response = await dial(service, lease, timeout, record)
    record["dial_ms"] = ms(time.monotonic() - start)

    async def tunnel(conn):
        # An exception here would stop the listener; the client sees the closed connection instead.
        try:
            async with connect_router_stream(response.router_endpoint, response.router_token, conn, tls, None):
                pass
        except Exception as e:  # noqa: BLE001
            logger.debug("Router tunnel for %s failed: %s", lease, e)
            await conn.aclose()

    with ExitStack() as stack:
        async with (
            TemporaryUnixListener(tunnel) as path,
            client_from_path(path, portal, stack, allow=_CLIENT_ALLOW, unsafe=False) as client,
        ):
            record["connect_ms"] = ms(time.monotonic() - start)
            async with client.children["echo"].stream_async("connect") as stream:
                yield stream


async def hold(connection: AbstractAsyncContextManager[AnyByteStream], *, task_status: TaskStatus) -> None:
    """Own a connection in this task, so it outlives the call that opened it. Closes when the event is set."""
    closed = Event()
    started = False
    try:
        async with connection as stream:
            task_status.started((stream, closed))
            started = True
            await closed.wait()
    except Exception as e:
        if not started:
            raise
        # After the handover an exception would cancel every session; the worker sees the broken stream instead.
        logger.debug("Routed connection ended with an error: %s", e)


@dataclass
class Session:
    worker: int
    client: str
    service: ClientService
    lease: str
    stream: AnyByteStream | None = None
    closed: Event | None = None

    def disconnect(self) -> None:
        if self.closed is not None:
            self.closed.set()
        self.stream = self.closed = None


Connect = Callable[[Session, dict[str, Any]], Awaitable[None]]


class RouterTraffic(Scenario):
    name = "router-traffic"
    description = "Hold leased sessions and exchange fixed-size echo payloads through the router."
    load_model = RouterTrafficLoad
    metrics = ("rtt_ms", "reconnect_ms")
    setup_metrics = ("lease_ready_ms", "dial_attempts", "dial_ms", "connect_ms", "session_ready_ms")
    totals = ("bytes",)
    table_metric = "rtt_ms"

    def objects(self, step: Load) -> dict[str, int]:
        return {"clients": step.n("clients"), "exporters": step.n("exporters"), "leases": step.n("concurrent_sessions")}

    async def setup(self, ctx: StepContext, step: Load) -> None:
        await ctx.create_clients_and_mock_exporters(clients=step.n("clients"), exporters=step.n("exporters"))
        await ctx.wait_for_available_exporters()

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        assert isinstance(step, RouterTrafficLoad)
        timeout = step.operation_timeout
        payload = os.urandom(step.n("payload_bytes"))
        # Bounded like the sibling session reads: the sweep must not stall before any session opens.
        with fail_after(timeout):
            tls = TLSConfigV1Alpha1(ca=await ctx.kube.clients.get_ca_bundle())
        clients = sorted(ctx.clients.items())[: step.n("concurrent_sessions")]
        sessions = [
            Session(worker=i, client=name, service=service, lease=ctx.next_lease_name())
            for i, (name, service) in enumerate(clients)
        ]
        buckets = Buckets(ctx.recorder, "echo_bucket", "rtt_ms")
        # Opening all sessions can take four deadlines (create, ready, connect, echo).
        # After the window, allow one reconnect and echo to drain, plus BeginTime's one-second precision loss.
        duration = timedelta(seconds=step.warmup + step.duration + 6 * timeout + 1)
        try:
            # Sessions open here, not in setup, because tasks of this group own their connections. They still open
            # before run_workers starts the measurement window, and their samples are summarized separately.
            async with BlockingPortal() as portal, create_task_group() as tg:

                async def connect(session: Session, record: dict[str, Any]) -> None:
                    with fail_after(timeout):
                        session.stream, session.closed = await tg.start(
                            hold, routed_echo_stream(session.service, session.lease, tls, portal, timeout, record)
                        )

                async def cycle(worker: int, record: dict[str, Any]) -> bool:
                    """Returns True when the echo went into a bucket; failures and reconnects are recorded whole."""
                    session = sessions[worker]
                    record.update(op="echo", client=session.client, lease=session.lease)
                    if session.stream is None:
                        # An earlier cycle broke the connection; the lease is still ours, so only reconnect.
                        record["stage"] = "reconnect"
                        start = time.monotonic()
                        await connect(session, record)
                        record["reconnect_ms"] = ms(time.monotonic() - start)
                    assert session.stream is not None
                    record["stage"] = "echo"
                    start = time.monotonic()
                    try:
                        await echo(session.stream, payload, timeout)
                    except BaseException:
                        session.disconnect()
                        raise
                    record["rtt_ms"] = ms(time.monotonic() - start)
                    record["bytes"] = 2 * len(payload)
                    del record["stage"]
                    if "reconnect_ms" in record:
                        return False
                    assert ctx.window is not None
                    # Seconds since the measurement window opened; negative during warmup.
                    second = math.floor(start - ctx.window[0])
                    buckets.add(second, record, record["rtt_ms"], bytes=record["bytes"])
                    return True

                failures: list[str] = []
                async with create_task_group() as opening:
                    for session in sessions:
                        opening.start_soon(self._open, ctx, session, duration, connect, payload, failures)
                if failures:
                    raise RuntimeError(f"{len(failures)} of {len(sessions)} sessions failed to open: {failures[0]}")
                try:
                    await ctx.run_workers(len(sessions), cycle)
                finally:
                    buckets.flush()
                for session in sessions:
                    session.disconnect()
                tg.cancel_scope.deadline = current_time() + timeout
        finally:
            with CancelScope(shield=True):
                await self._release(ctx, sessions, timeout)

    async def _open(
        self,
        ctx: StepContext,
        session: Session,
        duration: timedelta,
        connect: Connect,
        payload: bytes,
        failures: list[str],
    ) -> None:
        """Acquire the session's lease and connect. Session ready spans lease ready to the first verified echo."""
        observer, timeout = ctx.observer, ctx.step.operation_timeout
        record: dict[str, Any] = {
            "op": "session_setup",
            "setup": True,
            "worker": session.worker,
            "client": session.client,
            "lease": session.lease,
            "start_utc": datetime.now(UTC).isoformat(),
            "stage": "lease_ready",
        }
        start, after = time.monotonic(), observer.seq
        try:
            await session.service.CreateLease(
                selector=ctx.selector, duration=duration, lease_id=session.lease, timeout=timeout
            )
            ready = await observer.wait("leases", session.lease, _ready, after=after, timeout=timeout, fail=_failed)
            record["lease_ready_ms"] = ms(ready.monotonic - start)
            record["exporter"] = _lease_status(ready).get("exporterRef", {}).get("name")
            record["stage"] = "connect"
            await connect(session, record)
            assert session.stream is not None
            record["stage"] = "echo"
            await echo(session.stream, payload, timeout)
            record["session_ready_ms"] = ms(time.monotonic() - ready.monotonic)
            del record["stage"]
            record["outcome"] = "ok"
        except Exception as e:  # noqa: BLE001 - a sample; run_step fails the repetition once every session tried
            record["outcome"] = "timeout" if isinstance(e, TimeoutError) or deadline_exceeded(e) else "error"
            record["error"] = f"{type(e).__name__}: {e}"
            failures.append(f"{session.lease} at {record['stage']}: {record['error']}")
            session.disconnect()
        record["duration_ms"] = ms(time.monotonic() - start)
        ctx.recorder.write(record)

    async def _release(self, ctx: StepContext, sessions: list[Session], timeout: float) -> None:
        async def release(session: Session) -> None:
            # Also for leases whose creation failed: a timed-out CreateLease may still have created one.
            with suppress(Exception):
                await session.service.DeleteLease(name=session.lease, timeout=timeout)
            ctx.observer.forget("leases", session.lease)

        async with create_task_group() as tg:
            for session in sessions:
                tg.start_soon(release, session)
