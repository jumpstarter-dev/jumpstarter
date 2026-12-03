import logging
from collections.abc import Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Self
from uuid import UUID

import grpc
from anyio import (
    TASK_STATUS_IGNORED,
    ContextManagerMixin,
    Event,
    TypedAttributeLookupError,
    create_task_group,
    sleep,
    sleep_forever,
)
from anyio.abc import TaskStatus
from anyio.from_thread import start_blocking_portal
from jumpstarter_protocol import (
    jumpstarter_pb2,
    jumpstarter_pb2_grpc,
    router_pb2_grpc,
)

from .logging import LogFanOut, LogHandler
from .rpcs_in_flight import RpcsInFlight
from jumpstarter.common import ExporterStatus, LogSource, Metadata, TemporarySocket
from jumpstarter.common.exceptions import ConfigurationError
from jumpstarter.common.ports import Port, coerce_ports
from jumpstarter.common.streams import ResourceStreamRequest, StreamRequestMetadata
from jumpstarter.driver.context import session_env_var
from jumpstarter.logging import set_log_context, unbind_log_context
from jumpstarter.metrics import get_registry
from jumpstarter.streams.common import forward_stream
from jumpstarter.streams.fanout import (
    ExclusiveSessionActive,
    ReadOnlyStreamError,
    WriteTokenRevokedError,
)
from jumpstarter.streams.metadata import MetadataStreamAttributes
from jumpstarter.streams.router import RouterStream

if TYPE_CHECKING:
    from jumpstarter.driver import Driver
    from jumpstarter.exporter.lease_context import LeaseContext

logger = logging.getLogger(__name__)

_GRPC_SERVER_OPTIONS_TCP_KEEPALIVE: list[tuple[str, int]] = [
    ("grpc.http2.min_ping_interval_without_data_ms", 10000),
    ("grpc.keepalive_permit_without_calls", 1),
]


async def _serve_driver(driver: "Driver", *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED) -> None:
    """Hold the driver's serving() open until cancelled, and log its background work failing.

    Entering serving() stays outside the try, so a driver that cannot start
    serving fails the session's start instead of being logged.
    """
    serving = AsyncExitStack()
    await serving.enter_async_context(driver.serving())
    task_status.started()
    try:
        async with serving:
            await sleep_forever()
    except Exception:
        driver.logger.exception("Background work failed; the session goes on serving without it")


@dataclass(kw_only=True)
class Session(
    jumpstarter_pb2_grpc.ExporterServiceServicer,
    router_pb2_grpc.RouterServiceServicer,
    Metadata,
    ContextManagerMixin,
):
    root_device: "Driver"
    exporter_name: str = "unknown"
    mapping: dict[UUID, "Driver"]
    ports: dict[str, tuple["Driver", Port]] = field(init=False, default_factory=dict)
    motd: str | None = None
    lease_context: "LeaseContext | None" = field(init=False, default=None)

    _log_fanout: LogFanOut = field(init=False)
    _logging_handler: LogHandler = field(init=False)
    _current_status: ExporterStatus = field(init=False, default=ExporterStatus.AVAILABLE)
    _status_message: str = field(init=False, default="")
    _status_update_event: Event = field(init=False)
    _status_version: int = field(init=False, default=0)
    _previous_status: ExporterStatus | None = field(init=False, default=None)
    _rpcs_in_flight: RpcsInFlight = field(init=False)

    @property
    def name(self) -> str:
        return self.exporter_name

    @contextmanager
    def __contextmanager__(self) -> Generator[Self]:
        logging.getLogger().addHandler(self._logging_handler)
        self.root_device.reset()
        set_log_context(exporter=self.exporter_name)
        get_registry().adjust_active_sessions(exporter=self.exporter_name, delta=1.0)
        try:
            yield self
        finally:
            try:
                get_registry().adjust_active_sessions(exporter=self.exporter_name, delta=-1.0)
            except Exception:
                logger.warning(
                    "Failed to decrement active sessions metric for exporter %s",
                    self.exporter_name,
                    exc_info=True,
                )
            unbind_log_context("exporter")
            try:
                # shutdown() first: session-end teardown for drivers (e.g. the
                # fan-out console) whose exported close() only kicks clients and
                # must not tear down live resources. No-op for ordinary drivers.
                self.root_device.shutdown()
            except Exception:
                logger.warning("Error during driver shutdown hook", exc_info=True)
            try:
                self.root_device.close()
            except Exception:
                # Get driver name from report for more descriptive logging
                try:
                    report = self.root_device.report()
                    driver_name = report.labels.get("jumpstarter.dev/name", self.root_device.__class__.__name__)
                except AttributeError:
                    driver_name = self.root_device.__class__.__name__
                logger.exception("Error closing driver %s", driver_name)
            finally:
                logging.getLogger().removeHandler(self._logging_handler)

    def __init__(self, *args, root_device, exporter_name="unknown", motd=None, **kwargs):
        super().__init__(*args, **kwargs)

        self.root_device = root_device
        self.root_device.propagate_log_level()
        self.exporter_name = exporter_name
        self.motd = motd
        self.mapping = {u: i for (u, _, _, i) in self.root_device.enumerate()}
        self.ports = self._collect_ports()

        self._log_fanout = LogFanOut(maxlen=256)
        self._logging_handler = LogHandler(self._log_fanout, LogSource.SYSTEM)
        self._status_update_event = Event()
        self._rpcs_in_flight = RpcsInFlight()

        # Map all driver logs to DRIVER source
        self._logging_handler.add_child_handler("driver.", LogSource.DRIVER)

    def _collect_ports(self) -> dict[str, tuple["Driver", Port]]:
        """Find each port by its name: one exporter and one port name give one port (JEP-0016).

        The mapping has each driver one time, also a driver that a proxy refers to.
        """
        ports: dict[str, tuple[Driver, Port]] = {}
        for driver in self.mapping.values():
            for port in coerce_ports(getattr(driver, "ports", None)):
                if port.name in ports:
                    raise ConfigurationError(
                        f"Port name '{port.name}' is declared more than once; "
                        "a port name must be unique in one exporter"
                    )
                ports[port.name] = (driver, port)
        return ports

    def _grpc_server(self, *, interceptors: list | None = None, options: list | None = None) -> grpc.aio.Server:
        return grpc.aio.server(interceptors=[self._rpcs_in_flight, *(interceptors or [])], options=options)

    async def _stop(self, server: grpc.aio.Server, grace: float | None) -> None:
        await server.stop(grace=grace)
        await self._rpcs_in_flight.finished()

    @asynccontextmanager
    async def _drivers_serving(self):
        """Keep every driver's serving() context open while the session serves.

        They are entered before and left after the gRPC server, so no client
        reaches a driver whose background work (a console fan-out reader, for
        example) has stopped, and that work has ended before the session's
        driver shutdown runs. Each driver serves in a task of its own, so work
        that fails ends only that driver's serving(), and every exit, an error
        included, leaves them all cancelled.
        """
        failure = None
        async with create_task_group() as drivers:
            try:
                for driver in self.mapping.values():
                    await drivers.start(_serve_driver, driver)
                yield
            except Exception as error:  # noqa: BLE001 - re-raised below, once the drivers stopped
                # Raised into the task group instead, the session's own error would reach
                # its caller wrapped in an ExceptionGroup.
                failure = error
            finally:
                drivers.cancel_scope.cancel()
        if failure is not None:
            raise failure

    @asynccontextmanager
    async def serve_port_async(self, port):
        server = self._grpc_server()
        server.add_insecure_port(port)

        jumpstarter_pb2_grpc.add_ExporterServiceServicer_to_server(self, server)
        router_pb2_grpc.add_RouterServiceServicer_to_server(self, server)

        async with self._drivers_serving():
            await server.start()
            try:
                yield
            finally:
                await self._stop(server, grace=None)

    @asynccontextmanager
    async def serve_multi_port_async(self, *ports):
        """Serve session on multiple ports simultaneously.

        This is used to create separate sockets for client connections and hook
        j commands, preventing SSL frame corruption when both are active.

        Args:
            *ports: One or more port specifications (e.g., "unix:///path/to/socket")

        Yields:
            None - caller manages socket paths externally
        """
        server = self._grpc_server()
        for port in ports:
            server.add_insecure_port(port)
            logger.debug("Session server listening on %s", port)

        jumpstarter_pb2_grpc.add_ExporterServiceServicer_to_server(self, server)
        router_pb2_grpc.add_RouterServiceServicer_to_server(self, server)

        async with self._drivers_serving():
            await server.start()
            logger.info("Session server started on %d ports", len(ports))
            try:
                yield
            finally:
                logger.info("Stopping session server...")
                # Use a short grace period to allow pending RPCs to complete
                # This helps prevent SSL corruption from abrupt connection termination
                await self._stop(server, grace=1.0)
                # Brief delay to ensure all connections are fully closed
                await sleep(0.1)
                logger.info("Session server stopped")

    @asynccontextmanager
    async def _serve_grpc_server_async(self, server):
        """Register servicers, start server, yield, then shut down gracefully."""
        jumpstarter_pb2_grpc.add_ExporterServiceServicer_to_server(self, server)
        router_pb2_grpc.add_RouterServiceServicer_to_server(self, server)

        async with self._drivers_serving():
            await server.start()
            try:
                yield
            finally:
                logger.info("Stopping session server...")
                await self._stop(server, grace=1.0)
                await sleep(0.1)
                logger.info("Session server stopped")

    def _add_tcp_port(
        self,
        server: grpc.aio.Server,
        host: str,
        port: int,
        tls_credentials: grpc.ServerCredentials | None,
    ) -> int:
        """Add a TCP port to the server, returning the bound port number."""
        address = f"{host}:{port}"
        if tls_credentials is not None:
            bound_port = server.add_secure_port(address, tls_credentials)
            logger.debug("Session server listening on %s (TLS)", address)
        else:
            bound_port = server.add_insecure_port(address)
            logger.debug("Session server listening on %s (insecure)", address)
        return bound_port

    @asynccontextmanager
    async def serve_tcp_async(
        self,
        host: str,
        port: int,
        *,
        tls_credentials: grpc.ServerCredentials | None = None,
        interceptors: list | None = None,
    ):
        """Serve session on a TCP address (and optionally TLS).

        Binds host:port and registers ExporterService and RouterService.
        Use tls_credentials for TLS (e.g. from grpc.ssl_server_credentials);
        when None, uses an insecure port (for development only).

        Channel options enable client keepalive PINGs on idle TCP connections.

        Yields:
            int - the bound port (useful when port=0 to let the OS choose)
        """
        server = self._grpc_server(
            interceptors=interceptors,
            options=list(_GRPC_SERVER_OPTIONS_TCP_KEEPALIVE),
        )
        bound_port = self._add_tcp_port(server, host, port, tls_credentials)

        async with self._serve_grpc_server_async(server):
            logger.info("Session server started on %s:%d", host, bound_port)
            yield bound_port

    @asynccontextmanager
    async def serve_tcp_and_unix_async(
        self,
        host: str,
        port: int,
        unix_path: str,
        *,
        tls_credentials: grpc.ServerCredentials | None = None,
        interceptors: list | None = None,
    ):
        """Serve session on TCP (and optionally TLS) plus a Unix socket (e.g. for hooks).

        One server listens on host:port and unix://unix_path.
        Use for standalone mode where clients use TCP and hook j commands use Unix.

        Note: interceptors (e.g. passphrase auth) apply to ALL ports including
        the Unix socket. Hook j commands inherit the passphrase via env var
        so they authenticate automatically.

        TCP uses keepalive-friendly channel options (see serve_tcp_async).

        Yields:
            None - server runs until context exit
        """
        server = self._grpc_server(
            interceptors=interceptors,
            options=list(_GRPC_SERVER_OPTIONS_TCP_KEEPALIVE),
        )
        server.add_insecure_port(f"unix://{unix_path}")
        logger.debug("Session server listening on unix://%s (hooks)", unix_path)
        self._add_tcp_port(server, host, port, tls_credentials)

        async with self._serve_grpc_server_async(server):
            address = f"{host}:{port}"
            logger.info("Session server started on %s and unix://%s", address, unix_path)
            yield

    @asynccontextmanager
    async def serve_unix_async(self):
        with TemporarySocket() as path:
            async with self.serve_port_async(f"unix://{path}"):
                yield path

    @asynccontextmanager
    async def serve_unix_with_hook_socket_async(self):
        """Serve session on two Unix sockets: one for clients, one for hooks.

        This creates separate sockets to prevent SSL frame corruption when
        hook subprocess j commands access the session concurrently with
        client LogStream connections.

        Yields:
            tuple[str, str]: (main_socket_path, hook_socket_path)
        """
        with TemporarySocket() as main_path, TemporarySocket() as hook_path:
            async with self.serve_multi_port_async(f"unix://{main_path}", f"unix://{hook_path}"):
                yield main_path, hook_path

    @contextmanager
    def serve_unix(self):
        with start_blocking_portal() as portal, portal.wrap_async_context_manager(self.serve_unix_async()) as path:
            yield path

    def __getitem__(self, key: UUID):
        return self.mapping[key]

    async def _check_status_for_driver_call(self, context):
        """Check if the current status allows driver calls.

        Driver calls are allowed during:
        - LEASE_READY: Normal operation
        - BEFORE_LEASE_HOOK: Allows hooks to use `j` commands
        - AFTER_LEASE_HOOK: Allows hooks to use `j` commands

        Args:
            context: gRPC context for aborting with error if status invalid

        Raises:
            Aborts the RPC with FAILED_PRECONDITION if status doesn't allow driver calls
        """
        ALLOWED_STATUSES = {
            ExporterStatus.LEASE_READY,
            ExporterStatus.BEFORE_LEASE_HOOK,
            ExporterStatus.AFTER_LEASE_HOOK,
        }

        if self._current_status not in ALLOWED_STATUSES:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"Exporter not ready for driver calls (status: {self._current_status})",
            )

    async def GetReport(self, request, context):
        logger.debug("GetReport()")
        return jumpstarter_pb2.GetReportResponse(
            uuid=str(self.uuid),
            labels=self.labels,
            motd=self.motd or "",
            reports=[
                instance.report(parent=parent, name=name)
                for (_, parent, name, instance) in self.root_device.enumerate()
            ],
        )

    def _bind_session_env(self) -> None:
        """Make the lease's session reachable from the driver call, see jumpstarter.driver.session_env().

        grpc.aio runs each RPC in a task of its own, so the value goes away with the call.
        """
        if self.lease_context is not None and (self.lease_context.hook_socket_path or self.lease_context.socket_path):
            session_env_var.set(self.lease_context.session_env())

    async def DriverCall(self, request, context):
        """Serve a unary driver call, with the lease's session env bound for it."""
        logger.debug("DriverCall(uuid=%s, method=%s)", request.uuid, request.method)
        await self._check_status_for_driver_call(context)
        self._bind_session_env()
        return await self[UUID(request.uuid)].DriverCall(request, context)

    async def StreamingDriverCall(self, request, context):
        """Serve a streaming driver call, with the lease's session env bound for it."""
        logger.debug("StreamingDriverCall(uuid=%s, method=%s)", request.uuid, request.method)
        await self._check_status_for_driver_call(context)
        self._bind_session_env()
        async for v in self[UUID(request.uuid)].StreamingDriverCall(request, context):
            yield v

    async def Stream(self, _request_iterator, context):  # ty: ignore[incompatible-method-override]
        request = StreamRequestMetadata(**dict(list(context.invocation_metadata()))).request  # type: ignore[call-arg]
        logger.debug("Streaming(%s)", request)
        try:
            driver = self[request.uuid]
            async with driver.Stream(request, context) as stream:
                metadata = []
                with suppress(TypedAttributeLookupError):
                    metadata.extend(stream.extra(MetadataStreamAttributes.metadata).items())
                await context.send_initial_metadata(metadata)

                # A resource upload is complete only when the client ends it with GOAWAY.
                # A bare EOF means the transport was lost; the driver must not read the
                # truncated upload as a clean end.
                async with (
                    RouterStream(
                        context=context, require_goaway=isinstance(request, ResourceStreamRequest)
                    ) as remote,
                    forward_stream(remote, stream, metrics_driver_type=driver.driver_type),
                ):
                    event = Event()
                    context.add_done_callback(lambda _: event.set())
                    await event.wait()
        except (ExclusiveSessionActive, WriteTokenRevokedError, ReadOnlyStreamError) as e:
            # Abort with the exception message so clients see a gRPC status
            # instead of grpcio's "Unexpected <class ...>" UNKNOWN wrapper.
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(e))

    async def LogStream(self, request, context):
        with self._log_fanout.subscribe() as queue:
            while not context.done():
                try:
                    yield queue.popleft()
                except IndexError:
                    # Short polling interval for real-time log streaming
                    await sleep(0.05)

    def update_status(self, status: int | ExporterStatus, message: str = ""):
        """Update the current exporter status for the session and signal status change.

        Tracks previous status and increments version counter for transition detection.
        """
        if isinstance(status, int):
            new_status = ExporterStatus.from_proto(status)
        else:
            new_status = status

        # Track previous status for transition detection
        self._previous_status = self._current_status
        self._current_status = new_status
        self._status_message = message

        # Increment version to help clients detect missed transitions
        self._status_version += 1

        # Signal status change for any waiters
        self._status_update_event.set()
        # Create a new event for the next status change
        self._status_update_event = Event()

    def add_logger_source(self, logger_name: str, source: LogSource):
        """Add a log source mapping for a specific logger."""
        self._logging_handler.add_child_handler(logger_name, source)

    def context_log_source(self, logger_name: str, source: LogSource):
        """Context manager to temporarily set a log source for a specific logger."""
        return self._logging_handler.context_log_source(logger_name, source)

    async def GetStatus(self, request, context):
        """Get the current exporter status with transition tracking."""
        response = jumpstarter_pb2.GetStatusResponse(
            status=self._current_status.to_proto(),
            message=self._status_message,
            status_version=self._status_version,
        )
        if self._previous_status is not None:
            response.previous_status = self._previous_status.to_proto()
        return response

    async def EndSession(self, request, context):
        """End the current session and trigger the afterLease hook.

        This is called by the client when it's done with the session. The method
        signals the end_session_requested event and returns immediately, allowing
        the client to keep receiving logs via LogStream while the afterLease hook
        runs asynchronously.

        The client should:
        1. Keep LogStream running after calling EndSession
        2. Poll GetStatus (using StatusMonitor) to detect when AVAILABLE status is reached
        3. Then disconnect

        This enables the session socket to stay open for controller monitoring and
        supports exporter autonomy - the afterLease hook runs regardless of client state.

        Returns:
            EndSessionResponse with success status and optional message.
        """
        logger.debug("EndSession RPC called by client")

        if self.lease_context is None:
            logger.debug("EndSession called but no lease context available")
            return jumpstarter_pb2.EndSessionResponse(
                success=False,
                message="No active lease context",
            )

        # Signal that the client wants to end the session
        # The afterLease hook will run asynchronously via _handle_end_session
        logger.debug("Setting end_session_requested event...")
        self.lease_context.end_session_requested.set()
        logger.debug("end_session_requested event SET, returning response")

        # Return immediately - don't wait for afterLease hook
        # The client should continue receiving logs and monitor status for AVAILABLE
        return jumpstarter_pb2.EndSessionResponse(
            success=True,
            message="Session end triggered, afterLease hook running asynchronously",
        )
