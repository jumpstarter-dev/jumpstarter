import inspect
import logging
import math
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Any, Self

import anyio
import anyio.lowlevel
import grpc
from anyio import (
    TASK_STATUS_IGNORED,
    AsyncContextManagerMixin,
    CancelScope,
    Event,
    connect_unix,
    create_memory_object_stream,
    create_task_group,
    move_on_after,
    sleep,
    to_thread,
)
from anyio.abc import TaskGroup, TaskStatus
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from google.protobuf import empty_pb2
from jumpstarter_protocol import (
    jumpstarter_pb2,
    jumpstarter_pb2_grpc,
    telemetry_pb2_grpc,
)

from jumpstarter.common import ExporterStatus, Metadata, TemporarySocket
from jumpstarter.common.exceptions import CertificateDiscoveryError
from jumpstarter.common.streams import connect_router_stream
from jumpstarter.common.telemetry_token import TelemetryCredential
from jumpstarter.config.env import JMP_GRPC_INSECURE, JUMPSTARTER_GRPC_INSECURE
from jumpstarter.config.exporter import DEFAULT_STATUS_STREAM_RETRY_TIMEOUT
from jumpstarter.config.tls import TLSConfigV1Alpha1
from jumpstarter.exporter.hooks import HookExecutor
from jumpstarter.exporter.lease_context import LeaseContext
from jumpstarter.exporter.metrics_stream import MetricsStreamClient
from jumpstarter.exporter.session import Session
from jumpstarter.exporter.telemetry import TelemetryLogHandler
from jumpstarter.exporter.token_refresh import (
    calculate_token_refresh_sleep,
    calculate_token_rotation_retry_sleep,
    is_internal_exporter_token,
)
from jumpstarter.logging import clear_log_context, set_log_context

if TYPE_CHECKING:
    from jumpstarter.driver import Driver

logger = logging.getLogger(__name__)

# gRPC retry configuration
# Worst case ~18 min (21 attempts × 30s timeout + backoff sum ~8 min).
# The exporter has nothing useful to do while the controller is unreachable —
# even a restart just fails at _register_with_controller (no retry).
_TRANSIENT_GRPC_CODES = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED})
_RPC_MAX_RETRIES = 20
_RPC_BACKOFF_BASE = 1.0
_RPC_BACKOFF_CAP = 30.0
_RPC_TIMEOUT = 30
_UNREGISTER_TIMEOUT = 10.0
# Errors after which a status report or the unregistration is sent again: every
# gRPC error its sender does not take as the controller's answer, and failures to
# reach the controller at all. Status reports raise _FAIL_FAST_STREAM_CODES instead.
_RESEND_ERRORS = (grpc.aio.AioRpcError, CertificateDiscoveryError, OSError)
_TOKEN_REFRESH_CHECK_INTERVAL = 3600.0
_TOKEN_ROTATION_RETRY_INTERVAL = 3600.0
_FAIL_FAST_STREAM_CODES = frozenset({
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
    grpc.StatusCode.NOT_FOUND,
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.UNIMPLEMENTED,
})
_RESTARTABLE_STREAM_CODES = frozenset({
    grpc.StatusCode.UNAUTHENTICATED,
    grpc.StatusCode.PERMISSION_DENIED,
})
_TEMPORARY_STREAM_FAILURE_EXIT_CODE = 75  # EX_TEMPFAIL; service managers may restart this.


def _rpc_backoff(attempt: int) -> float:
    # The exponent is clamped so unbounded retry loops cannot overflow.
    return min(_RPC_BACKOFF_BASE * 2 ** min(attempt, 10), _RPC_BACKOFF_CAP)


def _is_retryable_stream_error(error: Exception) -> bool:
    if isinstance(error, grpc.aio.AioRpcError):
        return error.code() not in _FAIL_FAST_STREAM_CODES
    return isinstance(error, (CertificateDiscoveryError, OSError))

# How long after a lease ends to wait for handle_lease's LeaseFinished before
# warning. The loop waits for LeaseFinished indefinitely (it is a real
# happens-before edge, not a timer), so this only logs — it never releases the
# slot — keeping a wedged teardown diagnosable without reintroducing a timeout.
_LEASE_FINISHED_WATCHDOG = 30.0

_SEVERITY_MAP = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


def _severity_to_level(severity: str) -> int:
    """Map a JEP-0013 severity string to a Python logging level."""
    key = severity.lower() if severity else ""
    level = _SEVERITY_MAP.get(key)
    if level is None:
        if key:
            import structlog
            structlog.get_logger(__name__).warning(
                "Unrecognized min_severity value, defaulting to info",
                value=severity,
                accepted=list(_SEVERITY_MAP),
            )
        return logging.INFO
    return level


# Sidecar launcher socket injected by the ExporterSet QEMU provisioner.
_LAUNCHER_SOCKET_ENV = "JUMPSTARTER_LAUNCHER_SOCKET"
_DEFAULT_JMP_EXEC = "/shared/jumpstarter-exec"


def shutdown_runtime_sidecar(
    *,
    socket_path: str | None = None,
    binary: str | None = None,
    timeout: float = 10.0,
) -> bool:
    """Ask jumpstarter-exec serve (runtime container PID 1) to exit cleanly.

    With native sidecars (KEP-753), kubelet already terminates ``target-runtime``
    after the exporter (main) container exits, so Pod completion does not depend
    on this call. Invoking ``jumpstarter-exec shutdown`` is best-effort: it
    SIGTERMs in-flight Exec children (e.g. QEMU) for a faster, cleaner teardown
    than waiting for the Pod termination grace period.

    Returns True if a shutdown was attempted successfully, False if no launcher
    socket is configured (non-sidecar / InPlaceReuse hosts) or shutdown failed.

    Callers on the async event loop must offload this via
    ``await to_thread.run_sync(shutdown_runtime_sidecar)``.
    """
    import os
    import subprocess
    from pathlib import Path

    sock = socket_path or os.environ.get(_LAUNCHER_SOCKET_ENV)
    if not sock:
        return False

    exec_bin = Path(binary) if binary else Path(_DEFAULT_JMP_EXEC)
    if not exec_bin.is_file():
        # Fall back to the binary next to the socket (same shared volume).
        candidate = Path(sock).parent / "jumpstarter-exec"
        if candidate.is_file():
            exec_bin = candidate
        else:
            logger.warning(
                "jumpstarter-exec binary not found at %s or %s; cannot shut down runtime",
                _DEFAULT_JMP_EXEC,
                candidate,
            )
            return False

    cmd = [str(exec_bin), "shutdown", "--socket", sock]
    logger.info("Shutting down runtime sidecar via %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    except OSError as e:
        # FileNotFoundError, PermissionError, and other pre-exec failures.
        logger.warning("jumpstarter-exec not executable at %s: %s", exec_bin, e)
        return False
    except subprocess.TimeoutExpired:
        logger.warning("jumpstarter-exec shutdown timed out after %ss", timeout)
        return False

    if result.returncode != 0:
        logger.warning(
            "jumpstarter-exec shutdown exited %s: stdout=%r stderr=%r",
            result.returncode,
            result.stdout,
            result.stderr,
        )
        return False

    logger.info("Runtime sidecar shutdown acknowledged")
    return True


class LeaseState(Enum):
    IDLE = "idle"
    LEASED = "leased"


@dataclass
class LeaseFinished:
    """Control-plane message: a handle_lease task has fully torn down its lease.

    Sent by handle_lease's finally after session_for_lease has exited (gRPC
    graceful stop included), so receiving it means the transport is gone. The
    control-plane loop is the sole writer of _lease_context; handle_lease hands
    the slot back with this message instead of clearing it from its own task.
    """

    lease_ctx: LeaseContext


async def _standalone_shutdown_waiter():
    """Wait forever; used so serve_standalone_tcp can be cancelled by stop()."""
    await anyio.sleep_forever()


@dataclass(kw_only=True)
class Exporter(AsyncContextManagerMixin, Metadata):
    """Represents a Jumpstarter Exporter runtime instance.

    Inherits from Metadata, which provides:
        uuid: Unique identifier for the exporter instance (UUID4)
        labels: Key-value labels for exporter identification and selector matching
    """

    # Public Configuration Fields

    # JWT subject for this exporter. Register no longer carries
    # jumpstarter.dev/name (#1058), so the name is not stored in labels.
    exporter_name: str = "unknown"

    channel_factory: Callable[[str], Awaitable[grpc.aio.Channel]]
    """Factory function for creating gRPC channels to communicate with the controller.

    Called multiple times throughout the exporter lifecycle to establish connections.
    Receives the current token and handles authentication, credentials, and channel configuration.
    Used when creating controller stubs, unregistering, and establishing streams.
    """

    device_factory: Callable[[], "Driver"]
    """Factory function for creating Driver instances representing the hardware/devices.

    Called when creating Sessions to provide access to the underlying device.
    The Driver can contain child drivers in a composite pattern, representing
    the full device tree being exported. Typically created from ExporterConfigV1Alpha1.
    """

    tls: TLSConfigV1Alpha1 = field(default_factory=TLSConfigV1Alpha1)
    """TLS/SSL configuration for secure communication with router and controller.

    Contains certificate authority (ca) and insecure flag for certificate verification.
    Passed to connect_router_stream() when handling client connections.
    Default creates empty config with ca="" and insecure=False.
    """

    grpc_options: dict[str, str] = field(default_factory=dict)
    """Custom gRPC channel options that override or supplement default settings.

    Merged with defaults (round_robin load balancing, keepalive settings, etc.).
    Configured via YAML as grpcOptions in exporter config.
    Passed to connect_router_stream() for client connections.
    """

    motd: str | None = field(default=None)
    """Message of the day shown to clients when they enter a shell on this exporter.

    Configured via YAML as motd in exporter config and returned to clients in GetReport.
    """

    hook_executor: HookExecutor | None = field(default=None)
    """Optional executor for lifecycle hooks (before-lease and after-lease).

    When configured, runs custom scripts at key points in the lease lifecycle:
    - before-lease: Runs when transitioning to leased state (setup, validation)
    - after-lease: Runs when transitioning from leased state (cleanup, reset)
    Created when hooks.before_lease or hooks.after_lease are defined in config.
    """

    exit_on_lease_end: bool = field(default=False)
    """When True, the exporter exits after serving one lease.

    Triggers the existing _stop_requested mechanism after lease cleanup.
    """

    status_stream_retry_timeout: float = DEFAULT_STATUS_STREAM_RETRY_TIMEOUT
    """Maximum seconds without a Status item after an error or stream EOF."""

    token: str = field(default="")
    """Bearer token used to authenticate with the telemetry service.

    Set from ExporterConfigV1Alpha1.token so PushLogs calls can include
    the exporter's JWT as an Authorization header.
    """

    on_token_rotated: Callable[[str], Awaitable[None] | None] | None = field(default=None)
    """Optional callback invoked when the authentication token is rotated.

    Passed the new token string. Can be async or sync.
    """

    _token_rotation_unsupported: bool = field(init=False, default=False)

    # Internal State Fields

    _registered: bool = field(init=False, default=False)
    """Tracks whether exporter has successfully registered with the controller.

    Set to True after successful registration. Used to determine if unregistration
    is needed during cleanup.
    """

    _unregister: bool = field(init=False, default=False)
    """Internal flag indicating whether to actively unregister during shutdown.

    Set when stop(should_unregister=True) is called. When False, relies on
    heartbeat timeout for implicit unregistration.
    """

    _stop_requested: bool = field(init=False, default=False)
    """Internal flag indicating a graceful stop has been requested.

    Set to True when stop(wait_for_lease_exit=True) is called. The exporter
    waits for the current lease to exit before stopping.
    """

    _deferred_unregister: bool = field(init=False, default=True)
    """Preserved should_unregister value for deferred stop.

    When stop(wait_for_lease_exit=True) is called, the should_unregister
    preference is stored here and applied when the deferred stop executes.
    """

    _started: bool = field(init=False, default=False)
    """Internal flag tracking whether the exporter has started serving.

    Set to True when the first lease is assigned. Used to determine immediate
    vs graceful stop behavior.
    """

    _tg: TaskGroup | None = field(init=False, default=None)
    """Reference to the anyio TaskGroup managing concurrent tasks.

    Manages streams and connection handling tasks. Used to cancel all tasks
    when stopping. Set during serve() and cleared when done.
    """

    _exporter_status: ExporterStatus = field(init=False, default=ExporterStatus.OFFLINE)
    """Current status of the exporter.

    Updated via _update_status() and reported to controller and session.
    Possible values: OFFLINE, AVAILABLE, BEFORE_LEASE_HOOK, LEASE_READY,
    AFTER_LEASE_HOOK, BEFORE_LEASE_HOOK_FAILED, AFTER_LEASE_HOOK_FAILED.
    """

    _exit_code: int | None = field(init=False, default=None)
    """Exit code to use when the exporter shuts down.

    Hook failures with on_failure='exit' use 1 to request shutdown. A Status
    outage or an authentication/authorization error uses 75 to request a
    service-manager restart.
    """

    _controller_stream_failed: bool = field(init=False, default=False)
    """Skip controller RPCs during cleanup after a fatal stream failure."""

    _standalone: bool = field(init=False, default=False)
    """When True, exporter runs without a controller (TCP listener only).

    _report_status and __aexit__ skip controller calls when _standalone is True.
    """

    _last_completed_lease: str | None = field(init=False, default=None)
    """Name of the most recently completed lease. Set by the control-plane loop
    when it processes LeaseFinished; suppresses trailing leased=true ticks for a
    lease that has already torn down."""

    _pending_lease_status: jumpstarter_pb2.StatusResponse | None = field(init=False, default=None)
    """Stashed status from a lease reassignment, replayed by the control-plane
    loop when it processes LeaseFinished (after the old slot is released) so the
    new lease can be acquired."""

    _control_tx: "MemoryObjectSendStream[jumpstarter_pb2.StatusResponse | LeaseFinished] | None" = field(
        init=False, default=None
    )
    """Send side of the control-plane channel. handle_lease posts LeaseFinished
    here to hand its slot back to the loop, and the loop replays
    _pending_lease_status through it after a lease transition."""
    _lease_context: LeaseContext | None = field(init=False, default=None)
    """Encapsulates all resources associated with the current lease.

    Contains the session, socket path, and synchronization event needed
    throughout the lease lifecycle. This replaces the previous individual
    _current_session, _session_socket_path, and _before_lease_hook fields.

    Lifecycle:
    1. Created in serve() when a lease is assigned (session/socket initially None)
    2. Populated in handle_lease() when the session is created
    3. Accessed by hook execution methods and status reporting
    4. Cleared when lease ends or changes

    The session and socket are managed by the context manager in handle_lease(),
    ensuring proper cleanup when the lease ends. The LeaseScope itself is just
    a reference holder and doesn't manage resource lifecycles directly.
    """

    _telemetry_handler: "TelemetryLogHandler | None" = field(init=False, default=None)
    """Optional telemetry log handler that pushes log entries to jumpstarter-telemetry.

    Created after successful registration when GetServiceEndpoints returns a
    telemetry endpoint. None when telemetry is not configured or not available.
    """

    _telemetry_channel: grpc.aio.Channel | None = field(init=False, default=None)
    """gRPC channel to the telemetry service. Closed on exporter shutdown."""

    _metrics_stream: MetricsStreamClient | None = field(init=False, default=None)
    """Optional MetricsStream client. Started next to the log flush loop when telemetry is configured."""

    _telemetry_credential: TelemetryCredential | None = field(init=False, default=None)
    """Token sent on telemetry calls. Renewed next to the log flush loop."""

    _pending_status_request: jumpstarter_pb2.ReportStatusRequest | None = field(init=False, default=None)
    """Latest status report the controller has not answered yet, None once it has.

    It is sent until the controller applies or refuses it. A newer report
    replaces it, also while it is being retried: only the latest status matters,
    and the controller would refuse an older one anyway.
    """

    _status_rpc_event: Event = field(init=False, default_factory=Event)
    """Set when a newer status report is pending; wakes the drain task."""

    _session_epoch: int = field(init=False, default=0)
    """Session epoch the controller returned when this exporter registered.

    Sent with every status report and with the unregistration, so the controller
    can refuse those of an exporter process that a later registration replaced.
    0 from controllers that do not check it.
    """

    _report_sequence: int = field(init=False, default=0)
    """Number of the last status report created. Each report takes the next
    number and keeps it through retries, so the controller can tell a late
    report from a newer one, and a retry from a new report."""

    @property
    def name(self) -> str:
        return self.exporter_name

    @property
    def _lease_state(self) -> LeaseState:
        return LeaseState.LEASED if self._lease_context is not None else LeaseState.IDLE

    def stop(self, wait_for_lease_exit=False, should_unregister=False, exit_code: int | None = None):
        """Signal the exporter to stop.

        Args:
            wait_for_lease_exit (bool): If True, wait for the current lease to
            exit before stopping. If no lease is active, stops immediately.
            should_unregister (bool): If True, unregister from controller. Otherwise rely on heartbeat.
            exit_code (int | None): If set, the exporter will exit with this code.
        """
        # Set exit code if provided
        if exit_code is not None:
            self._exit_code = exit_code

        # Stop immediately if not started yet, if immediate stop is requested,
        # or if no lease is active (an idle exporter has nothing to wait for).
        if (not self._started or not wait_for_lease_exit or self._lease_context is None) and self._tg is not None:
            if should_unregister:
                logger.info("Stopping exporter immediately, unregistering from controller")
            else:
                logger.info("Stopping exporter immediately, will not unregister from controller")
            self._unregister = should_unregister
            # Cancel any ongoing tasks
            self._tg.cancel_scope.cancel()
        elif not self._stop_requested:
            self._stop_requested = True
            self._deferred_unregister = should_unregister
            logger.info("Exporter marked for stop upon lease exit")

    @property
    def exit_code(self) -> int | None:
        """Get the exit code for the exporter.

        Returns:
            The requested exit code, or None if no explicit code was set.
        """
        return self._exit_code

    @asynccontextmanager
    async def _controller_stub(self) -> AsyncGenerator[jumpstarter_pb2_grpc.ControllerServiceStub, None]:
        """Create a controller service stub as a context manager.

        Yields:
            ControllerServiceStub connected to the controller

        The underlying channel is automatically closed when the context exits.
        """
        channel = await self.channel_factory(self.token)
        try:
            yield jumpstarter_pb2_grpc.ControllerServiceStub(channel)
        finally:
            await channel.close()

    async def _retry_stream(
        self,
        stream_name: str,
        stream_factory: Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator],
        send_tx,
        backoff: float = 0.5,
        outage_budget: float | None = None,
    ):
        """Reconnect a controller stream until data resumes or its outage budget expires."""
        delay = backoff
        outage_started = None
        while True:
            deadline = math.inf
            if outage_started is not None and outage_budget is not None:
                deadline = outage_started + outage_budget
            scope = CancelScope(deadline=deadline)
            try:
                with scope:
                    async with self._controller_stub() as controller:
                        async for item in stream_factory(controller):
                            if outage_started is not None:
                                logger.info(
                                    "%s stream reconnected after %.1fs",
                                    stream_name,
                                    anyio.current_time() - outage_started,
                                )
                                outage_started = None
                                scope.deadline = math.inf
                            delay = backoff
                            await send_tx.send(item)
            except Exception as e:
                if not _is_retryable_stream_error(e):
                    if isinstance(e, grpc.aio.AioRpcError):
                        self._record_fatal_controller_error(e)
                    raise
                reason = str(e)
            else:
                reason = "stream ended" if not scope.cancelled_caught else "outage deadline reached"

            now = anyio.current_time()
            if outage_started is None:
                outage_started = now
                logger.warning("%s stream interrupted (%s); retrying", stream_name, reason)
            else:
                logger.debug("%s stream still unavailable: %s", stream_name, reason)

            wait = min(delay, self._remaining_stream_budget(stream_name, now - outage_started, outage_budget))
            # Keep the lease session alive until Status confirms release. EOF
            # needs the same backoff as an error to avoid a busy reconnect loop.
            await sleep(wait)
            delay = min(delay * 2, 5.0)

    def _record_fatal_controller_error(self, error: grpc.aio.AioRpcError) -> None:
        """Set the exit code for an error in _FAIL_FAST_STREAM_CODES, which ends serve()."""
        self._controller_stream_failed = True
        # A new process reloads rotated credentials; PermissionDenied
        # can also mean the controller temporarily lost API access.
        self._exit_code = (
            _TEMPORARY_STREAM_FAILURE_EXIT_CODE
            if error.code() in _RESTARTABLE_STREAM_CODES else 1
        )

    def _remaining_stream_budget(self, stream_name: str, elapsed: float, budget: float | None) -> float:
        if budget is None:
            return math.inf
        remaining = budget - elapsed
        if remaining <= 0:
            self._controller_stream_failed = True
            self._exit_code = _TEMPORARY_STREAM_FAILURE_EXIT_CODE
            message = f"{stream_name} stream unavailable for {elapsed:.1f}s (budget {budget:.1f}s)"
            logger.error(message)
            raise TimeoutError(message)
        return remaining

    def _listen_stream_factory(
        self, lease_name: str
    ) -> Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator[jumpstarter_pb2.ListenResponse, None]]:
        """Create a stream factory for listening to connection requests."""

        def factory(
            ctrl: jumpstarter_pb2_grpc.ControllerServiceStub,
        ) -> AsyncGenerator[jumpstarter_pb2.ListenResponse, None]:
            return ctrl.Listen(jumpstarter_pb2.ListenRequest(lease_name=lease_name))

        return factory

    def _status_stream_factory(
        self,
    ) -> Callable[[jumpstarter_pb2_grpc.ControllerServiceStub], AsyncGenerator[jumpstarter_pb2.StatusResponse, None]]:
        """Create a stream factory for status updates."""

        def factory(
            ctrl: jumpstarter_pb2_grpc.ControllerServiceStub,
        ) -> AsyncGenerator[jumpstarter_pb2.StatusResponse, None]:
            return ctrl.Status(jumpstarter_pb2.StatusRequest())

        return factory

    async def _register_with_controller(self, local_channel: grpc.aio.Channel):
        """Register the exporter with the controller.

        Args:
            local_channel: The local Unix socket channel to get device reports from
        """
        # Get device reports from the local session
        exporter_stub = jumpstarter_pb2_grpc.ExporterServiceStub(local_channel)
        response: jumpstarter_pb2.GetReportResponse = await exporter_stub.GetReport(empty_pb2.Empty())

        # Register with the REMOTE controller (not the local session)
        logger.info("Registering exporter with controller")
        async with self._controller_stub() as controller:
            registration: jumpstarter_pb2.RegisterResponse = await controller.Register(
                jumpstarter_pb2.RegisterRequest(
                    labels=self.labels,
                    reports=response.reports,
                )
            )
        # Registration happens once per exporter, before its first status report,
        # so every report and the unregistration carry this epoch.
        self._session_epoch = registration.session_epoch
        logger.info("Registered with controller, session epoch %d", self._session_epoch)
        # Mark exporter as registered internally
        self._registered = True
        # Only report AVAILABLE status during initial registration (no lease context)
        # During per-lease registration, status is managed by serve() to avoid
        # overwriting LEASE_READY with AVAILABLE
        if self._lease_context is None:
            await self._report_status(ExporterStatus.AVAILABLE, "Exporter registered and available")

        # Discover optional telemetry service endpoint.
        await self._setup_telemetry()

    async def _setup_telemetry(self) -> None:
        """Discover and connect to the optional telemetry service.

        Calls GetServiceEndpoints on the controller. When a telemetry endpoint is
        returned, a gRPC channel is created, TelemetryLogHandler is attached
        to the root Python logger, and a MetricsStreamClient is prepared for
        reverse-scrape. Safe to call multiple times; subsequent calls
        are no-ops if a handler is already configured.
        """
        if self._telemetry_handler is not None:
            return

        try:
            resp = await self._get_service_endpoints()
        except grpc.aio.AioRpcError as e:
            # Older controllers that don't support this RPC return UNIMPLEMENTED.
            # Any other error is also non-fatal — telemetry is best-effort.
            logger.debug("GetServiceEndpoints unavailable: %s", e.code())
            return

        if not resp.telemetry_endpoints:
            logger.debug("No telemetry endpoint configured, skipping telemetry setup")
            return

        ep = resp.telemetry_endpoints[0]
        logger.info("Connecting to telemetry service at %s (min_severity=%s)", ep.endpoint, ep.min_severity)

        grpc_insecure = (
            self.tls.insecure
            or os.getenv(JMP_GRPC_INSECURE) == "1"
            or os.getenv(JUMPSTARTER_GRPC_INSECURE) == "1"
        )

        if ep.certificate:
            # Use CA certificate provided by the controller for the telemetry endpoint.
            self._telemetry_channel = grpc.aio.secure_channel(
                ep.endpoint,
                grpc.ssl_channel_credentials(root_certificates=ep.certificate.encode()),
            )
        elif grpc_insecure:
            # Development/testing mode: plaintext gRPC, no TLS at all.
            self._telemetry_channel = grpc.aio.insecure_channel(ep.endpoint)
        else:
            # Production: TLS with system CA pool.
            self._telemetry_channel = grpc.aio.secure_channel(
                ep.endpoint, grpc.ssl_channel_credentials()
            )
        stub = telemetry_pb2_grpc.TelemetryServiceStub(self._telemetry_channel)
        # Both consumers read the token per request, so renewal reaches them.
        credential = TelemetryCredential(ep)
        self._telemetry_credential = credential
        handler = TelemetryLogHandler(stub, namespace=getattr(self, "namespace", "") or "", token=credential)
        handler.setLevel(_severity_to_level(ep.min_severity))
        logging.getLogger().addHandler(handler)
        self._telemetry_handler = handler
        self._metrics_stream = MetricsStreamClient(
            stub,
            # JWT subject. Not the jumpstarter.dev/name label (#1058).
            identity=self.exporter_name,
            token=credential,
        )
        logger.info("Telemetry log handler attached")

    async def _get_service_endpoints(self) -> jumpstarter_pb2.GetServiceEndpointsResponse:
        async with self._controller_stub() as controller:
            return await controller.GetServiceEndpoints(
                jumpstarter_pb2.GetServiceEndpointsRequest(),
                timeout=_RPC_TIMEOUT,
            )

    async def rotate_token(self) -> str:
        """Request a newly signed authentication token from the controller.

        Updates self.token and invokes the on_token_rotated callback if configured.

        Returns:
            The newly rotated token string.
        """
        async with self._controller_stub() as controller:
            response: jumpstarter_pb2.RotateTokenResponse = await controller.RotateToken(
                jumpstarter_pb2.RotateTokenRequest(),
                timeout=_RPC_TIMEOUT,
            )

        new_token = response.token
        self.token = new_token

        if self.on_token_rotated is not None:
            try:
                res = self.on_token_rotated(new_token)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("Error in on_token_rotated callback")

        return new_token

    async def _token_refresh_loop(self) -> None:
        """Monitor token expiration and request a new token when it is about to expire."""
        while True:
            # The server also verifies the internal signature, issuer and exporter UID.
            if not is_internal_exporter_token(self.token):
                logger.debug("Token is not an internal exporter credential; automatic refresh disabled")
                return
            sleep_duration = calculate_token_refresh_sleep(self.token)
            if sleep_duration is None:
                logger.debug("Token does not have an expiry claim; automatic refresh disabled")
                return

            if sleep_duration > 0:
                logger.debug("Token refresh scheduled in %.1f seconds", sleep_duration)
                await sleep(min(sleep_duration, _TOKEN_REFRESH_CHECK_INTERVAL))
                continue

            if not await self._rotate_token_with_retry():
                return

    async def _rotate_token_with_retry(self) -> bool:
        attempt = 0
        while True:
            # The controller rejects an expired token before it reaches rotation.
            if calculate_token_rotation_retry_sleep(self.token, _TOKEN_ROTATION_RETRY_INTERVAL) <= 0:
                logger.error("Exporter token expired; re-provision the exporter credential")
                return False
            try:
                logger.info("Token is about to expire; requesting new token from controller")
                await self.rotate_token()
                self._token_rotation_unsupported = False
                logger.info("Successfully refreshed exporter authentication token")
                return True
            except grpc.aio.AioRpcError as e:
                code = e.code()
                if code == grpc.StatusCode.UNAUTHENTICATED:
                    # The controller rejected the credential itself (expired by its clock,
                    # or from an issuer it does not trust), so renewal cannot succeed.
                    logger.error("Failed to rotate token (%s): %s", code, e.details())
                    return False
                if code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.PERMISSION_DENIED):
                    delay = calculate_token_rotation_retry_sleep(self.token, _TOKEN_ROTATION_RETRY_INTERVAL)
                    if delay <= 0:
                        continue  # reported as expired at the top of the loop
                    if code == grpc.StatusCode.UNIMPLEMENTED:
                        log = logger.debug if self._token_rotation_unsupported else logger.warning
                        log("Controller does not support token rotation (UNIMPLEMENTED); retrying in %.1fs", delay)
                        self._token_rotation_unsupported = True
                    else:
                        logger.warning("Token rotation denied (%s); retrying in %.1fs", e.details(), delay)
                    await sleep(delay)
                    return True
                failure = f"{code}: {e.details()}"
            except Exception as e:  # noqa: BLE001 - keep retrying after unexpected refresh failures
                failure = str(e)
            backoff = _rpc_backoff(attempt)
            attempt += 1
            logger.warning("Failed to rotate token (%s); retrying in %.1fs (attempt %d)", failure, backoff, attempt)
            await sleep(backoff)

    async def _retry_rpc(
        self,
        rpc_call: Callable,
        description: str,
        *,
        non_retryable_codes: frozenset[grpc.StatusCode] = frozenset(),
        lease_context: LeaseContext | None = None,
    ) -> tuple[bool, grpc.StatusCode | None]:
        """Retry a unary gRPC call with exponential backoff.

        Args:
            rpc_call: Async callable that takes a controller stub and performs the RPC
            description: Human-readable description for log messages
            non_retryable_codes: gRPC status codes that should cause immediate return
                without retry (e.g. UNIMPLEMENTED for unsupported RPCs)
            lease_context: For release RPCs, stop if this lease is replaced or ended.

        Returns:
            (True, None) on success.
            (False, status_code) on non-retryable error or retry exhaustion.
            (False, None) on non-gRPC exception or stale lease.
        """
        for attempt in range(_RPC_MAX_RETRIES + 1):
            try:
                async with self._controller_stub() as controller:
                    # Channel setup also awaits; check immediately before every send.
                    if lease_context is not None and (
                        self._lease_context is not lease_context or lease_context.lease_ended.is_set()
                    ):
                        logger.debug("Skipping %s for stale lease %s", description, lease_context.lease_name)
                        return False, None
                    await rpc_call(controller)
                return True, None
            except grpc.aio.AioRpcError as e:
                if e.code() in non_retryable_codes:
                    return False, e.code()
                if e.code() in _TRANSIENT_GRPC_CODES and attempt < _RPC_MAX_RETRIES:
                    backoff = _rpc_backoff(attempt)
                    logger.warning(
                        "Transient error %s (attempt %d/%d), retrying in %.1fs: %s",
                        description,
                        attempt + 1,
                        _RPC_MAX_RETRIES + 1,
                        backoff,
                        e,
                    )
                    await anyio.sleep(backoff)
                    continue
                logger.exception("Failed to %s", description)
                return False, e.code()
            except Exception as e:  # noqa: BLE001
                logger.error("Failed to %s: %s", description, e)
                return False, None
        return False, None

    async def _send_status_report(self, request: jumpstarter_pb2.ReportStatusRequest, timeout: float) -> None:
        """Send one status report.

        Returns once the controller has answered it: it applied the report, had
        applied it already, or refused it as stale. Raises one of _RESEND_ERRORS
        when it did not.
        """
        try:
            async with self._controller_stub() as controller:
                await controller.ReportStatus(request, timeout=timeout)
        except grpc.aio.AioRpcError as e:
            match e.code():
                case grpc.StatusCode.FAILED_PRECONDITION:
                    # Final: a later registration replaced this process's session.
                    # No lease it takes could work, so exit to be started again.
                    logger.warning(
                        "Controller refused status report %d (%s) of session epoch %d as stale: %s",
                        request.sequence,
                        ExporterStatus.from_proto(request.status),
                        request.session_epoch,
                        e.details(),
                    )
                    self.stop(exit_code=_TEMPORARY_STREAM_FAILURE_EXIT_CODE)
                case grpc.StatusCode.UNIMPLEMENTED:
                    # Legacy support: ReportStatus added Nov 2025 (commit b76f6c87).
                    # All production controllers support it; safe to remove in future versions.
                    logger.warning("ReportStatus not supported by controller, status updates will be skipped")
                case _:
                    raise
            return
        logger.info("Updated status to %s: %s", ExporterStatus.from_proto(request.status), request.message)

    async def _drain_status_reports(self, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED):
        """Background task that delivers status reports during serve(), so
        _report_status never blocks. Started once the reports made before it,
        such as at registration, are delivered."""
        await self._deliver_status_reports()
        task_status.started()
        while True:
            await self._status_rpc_event.wait()
            await self._deliver_status_reports()

    async def _deliver_status_reports(self):
        """Bring the controller's record of the status up to date; returns once no
        report is pending.

        The latest report is sent until the controller answers it, by applying it
        (now or before) or by refusing it as stale. After any other outcome, an
        error or no answer, it is sent again after a capped backoff; a newer report
        cuts the wait short and is sent instead. Sending a report again is safe:
        the controller applies each report once, and none older than the last one
        it applied. An error that ends the controller streams, such as refused
        credentials, ends serve() here too: no report would get through.
        """
        attempt = 0
        while (request := self._pending_status_request) is not None:
            newer = Event()  # set by _report_status once a newer report is pending
            self._status_rpc_event = newer
            try:
                await self._send_status_report(request, _RPC_TIMEOUT)
            except _RESEND_ERRORS as e:
                if isinstance(e, grpc.aio.AioRpcError) and e.code() in _FAIL_FAST_STREAM_CODES:
                    self._record_fatal_controller_error(e)
                    raise
                backoff = _rpc_backoff(attempt)
                attempt += 1
                logger.warning(
                    "Status report %d (%s) not delivered (attempt %d), sending it again in %.1fs: %s",
                    request.sequence,
                    ExporterStatus.from_proto(request.status),
                    attempt,
                    backoff,
                    e,
                )
                with move_on_after(backoff):
                    await newer.wait()
                continue
            attempt = 0
            if self._pending_status_request is request:
                self._pending_status_request = None

    async def _report_status(self, status: ExporterStatus, message: str = ""):
        """Report the exporter status to the session, and to the controller through the drain task."""
        self._exporter_status = status

        # Update status in lease context (handles session update internally)
        # This ensures status is stored even before session is created
        if self._lease_context:
            self._lease_context.update_status(status, message)

        if self._standalone:
            logger.debug("Updated status to %s: %s (standalone, no controller)", status, message)
            return

        # It replaces any report not delivered yet.
        self._pending_status_request = self._next_status_report(status, message)
        self._status_rpc_event.set()

    def _next_status_report(self, status: ExporterStatus, message: str) -> jumpstarter_pb2.ReportStatusRequest:
        """A status report of this process's session, numbered after the last one made."""
        self._report_sequence += 1
        return jumpstarter_pb2.ReportStatusRequest(
            status=status.to_proto(),
            message=message,
            session_epoch=self._session_epoch,
            sequence=self._report_sequence,
        )

    async def _request_lease_release(self, lease_scope: LeaseContext):
        """Request the controller to release lease_scope's lease.

        Called when a lifecycle hook fails with on_failure='endLease'.
        Ordinary hook completion, client disconnection, and exporter cleanup
        must not request release; the client or controller ends those leases.

        Each hook gets this callback bound to its own lease, so a delayed call
        cannot release, or report AVAILABLE over, a replacement lease.

        Uses the named ReleaseLease RPC, supported for exporters since controller
        v0.9.0, so retries cannot target a replacement lease.
        """
        if self._controller_stream_failed:
            logger.info("Skipping lease-release RPC after controller stream failure")
            return
        # The lease already ended (controller sent leased=false, or a previous
        # call released it), or a replacement took the slot: nothing to release.
        if self._lease_context is not lease_scope or lease_scope.lease_ended.is_set():
            logger.debug("Lease %s no longer active, skipping release request", lease_scope.lease_name)
            return

        if self._standalone:
            lease_scope.lease_ended.set()
            return

        ok, _ = await self._retry_rpc(
            lambda ctrl: ctrl.ReleaseLease(
                jumpstarter_pb2.ReleaseLeaseRequest(name=lease_scope.lease_name), timeout=_RPC_TIMEOUT
            ),
            "release lease",
            lease_context=lease_scope,
        )

        # The lease may have changed while the RPC was pending.
        if self._lease_context is not lease_scope:
            return
        if ok:
            logger.info("Released lease %s via ReleaseLease RPC", lease_scope.lease_name)
        elif not lease_scope.lease_ended.is_set():
            logger.warning("Failed to release lease %s, proceeding to AVAILABLE", lease_scope.lease_name)
        await self._report_status(ExporterStatus.AVAILABLE, "Exporter available after lease release")

        # Directly signal lease ended so handle_lease can exit.
        # The controller may not send another leased=False after our release request,
        # so we signal it ourselves as a fallback.
        lease_scope.lease_ended.set()

    async def _unregister_with_controller(self):
        """Unregister from the controller, which marks the exporter offline and
        ends its session, so nothing this process sent is applied after it.

        The drain task has stopped by now. The unregistration is sent again after
        any failure until the controller answers it or the shutdown budget runs
        out; each attempt carries the remaining budget as its gRPC deadline.
        """
        if not (self._registered and self._unregister):
            return

        logger.info("Unregistering exporter with controller")
        deadline = anyio.current_time() + _UNREGISTER_TIMEOUT
        if self._session_epoch == 0:
            # A controller that returns no session epoch may leave the status as
            # it is on Unregister (v0.9.0 does), so report Offline to it first.
            offline = self._next_status_report(ExporterStatus.OFFLINE, "Exporter shutting down")
            await self._send_before(deadline, "report status", partial(self._send_status_report, offline))
        await self._send_before(deadline, "unregister", self._send_unregister)

    async def _send_unregister(self, timeout: float) -> None:
        """Send one Unregister. Returns once the controller has answered it;
        raises one of _RESEND_ERRORS when it did not."""
        request = jumpstarter_pb2.UnregisterRequest(reason="Exporter shutdown", session_epoch=self._session_epoch)
        try:
            async with self._controller_stub() as controller:
                await controller.Unregister(request, timeout=timeout)
        except grpc.aio.AioRpcError as e:
            if e.code() != grpc.StatusCode.FAILED_PRECONDITION:
                raise
            # Final: a later registration replaced this process's session, and
            # the exporter is that process's to take offline.
            logger.warning(
                "Controller refused unregistration of session epoch %d: %s", self._session_epoch, e.details()
            )
            return
        logger.info("Controller unregistration completed successfully")

    async def _send_before(self, deadline: float, description: str, send: Callable[[float], Awaitable[None]]) -> None:
        """Call send(timeout) until it returns or deadline passes, backing off
        after each failure to get an answer."""
        attempt = 0
        while (remaining := deadline - anyio.current_time()) > 0:
            try:
                await send(remaining)
                return
            except _RESEND_ERRORS as e:
                logger.warning("Failed to %s at shutdown: %s", description, e)
                await sleep(min(_rpc_backoff(attempt), max(deadline - anyio.current_time(), 0)))
                attempt += 1
        logger.warning("Gave up trying to %s at shutdown", description)

    @asynccontextmanager
    async def __asynccontextmanager__(self) -> AsyncGenerator[Self]:
        try:
            yield self
        finally:
            try:
                await self._unregister_with_controller()
            except Exception:
                logger.exception("Error during exporter cleanup")
                # Don't re-raise to avoid masking the original exception

    async def _handle_client_conn(
        self, path: str, endpoint: str, token: str, tls_config: TLSConfigV1Alpha1, grpc_options: dict[str, Any] | None
    ) -> None:
        """Handle a single client connection by proxying between session and router.

        This method establishes a connection from the local session Unix socket to the
        router endpoint, creating a bidirectional proxy that allows the client to
        communicate with the device through the router infrastructure.

        Args:
            path: Unix socket path where the session is serving
            endpoint: Router endpoint URL to connect to
            token: Authentication token for the router connection
            tls_config: TLS configuration for secure router communication
            grpc_options: Optional gRPC channel options for the router connection

        Note:
            This is a private method spawned as a concurrent task by handle_lease_conn()
            for each incoming connection request. It runs until the client disconnects
            or an error occurs.
        """
        try:
            logger.debug("Connecting to session socket at %s", path)
            async with await connect_unix(path) as stream:
                logger.debug("Connected to session, bridging to router at %s", endpoint)
                async with connect_router_stream(endpoint, token, stream, tls_config, grpc_options):
                    logger.debug("Router stream established, forwarding traffic")
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to handle client connection: %s", e)

    async def _handle_end_session(self, lease_context: LeaseContext) -> None:
        """Handle EndSession requests from client.

        Waits for the end_session_requested event, runs the afterLease hook,
        and signals after_lease_hook_done when complete. This allows clients
        to receive afterLease hook logs before the connection is closed.

        Args:
            lease_context: The LeaseContext for the current lease.
        """
        logger.debug("_handle_end_session task started, waiting for end_session_requested or lease_ended event")
        # Wait for EndSession or lease end, whichever happens first
        async with create_task_group() as wait_tg:

            async def _wait_end_session():
                await lease_context.end_session_requested.wait()
                wait_tg.cancel_scope.cancel()

            async def _wait_lease_end():
                await lease_context.lease_ended.wait()
                wait_tg.cancel_scope.cancel()

            wait_tg.start_soon(_wait_end_session)
            wait_tg.start_soon(_wait_lease_end)

        # If lease ended without EndSession, exit cleanly (handle_lease finally block handles cleanup)
        if lease_context.lease_ended.is_set() and not lease_context.end_session_requested.is_set():
            logger.debug("Lease ended without EndSession; exiting EndSession handler")
            return

        logger.debug("end_session_requested event received")
        logger.info("EndSession requested, running afterLease hook")

        try:
            # Check if hook already started (via lease state transition)
            if lease_context.after_lease_hook_started.is_set():
                logger.debug("afterLease hook already started, waiting for completion")
                await lease_context.after_lease_hook_done.wait()
                return

            # Mark hook as started to prevent duplicate execution
            logger.debug("Marking afterLease hook as started")
            lease_context.after_lease_hook_started.set()

            if self.hook_executor and lease_context.has_client() and not lease_context.skip_after_lease_hook:
                logger.debug("Calling run_after_lease_hook")
                with CancelScope(shield=True):
                    await self.hook_executor.run_after_lease_hook(
                        lease_context,
                        self._report_status,
                        self.stop,
                        self._request_lease_release,
                    )
                logger.info("afterLease hook completed via EndSession")
            else:
                if lease_context.skip_after_lease_hook:
                    logger.info("Skipping afterLease hook: beforeLease hook failed")
                else:
                    logger.debug("No afterLease hook configured or no client, transitioning to AVAILABLE")
                await self._report_status(ExporterStatus.AVAILABLE, "Available for new lease")
        except Exception as e:  # noqa: BLE001
            logger.error("Error running afterLease hook via EndSession: %s", e)
        finally:
            # Signal that the hook is done (whether it ran or not)
            lease_context.after_lease_hook_done.set()

    @asynccontextmanager
    async def session(self):
        """Create and manage an exporter Session context for initial registration.

        Yields:
            tuple[Session, str]: A tuple of (session, socket_path) for use in lease handling.
        """
        with Session(
            uuid=self.uuid,
            labels=self.labels,
            exporter_name=self.exporter_name,
            root_device=self.device_factory(),
            motd=self.motd,
        ) as session:
            # Create a Unix socket
            async with session.serve_unix_async() as path:
                # Create a gRPC channel to the controller via the socket
                async with grpc.aio.secure_channel(
                    f"unix://{path}", grpc.local_channel_credentials(grpc.LocalConnectionType.UDS)
                ) as channel:
                    # Register the exporter with the controller
                    await self._register_with_controller(channel)
                # Yield both session and path for creating LeaseScope
                yield session, path

    @asynccontextmanager
    async def session_for_lease(self):
        """Create and manage an exporter Session context with separate hook socket.

        This creates two Unix sockets:
        - Main socket: For client gRPC connections (LogStream, driver calls, etc.)
        - Hook socket: For hook subprocess j commands (isolated to prevent SSL corruption)

        The separation prevents SSL frame corruption that occurs when multiple gRPC
        connections share the same socket simultaneously.

        Note: Registration with the controller is handled once during serve() via
        self.session(). Per-lease sessions do not re-register to avoid spurious
        status updates that can tear down the session prematurely.

        Yields:
            tuple[Session, str, str]: A tuple of (session, main_socket_path, hook_socket_path)
        """
        logger.info("Creating new session for lease")
        with Session(
            uuid=self.uuid,
            labels=self.labels,
            exporter_name=self.exporter_name,
            root_device=self.device_factory(),
            motd=self.motd,
        ) as session:
            # Create dual Unix sockets - one for clients, one for hooks
            async with session.serve_unix_with_hook_socket_async() as (main_path, hook_path):
                logger.info("Session serving on main=%s, hook=%s", main_path, hook_path)
                yield session, main_path, hook_path
        logger.info("Session closed")

    async def _cleanup_after_lease(self, lease_scope: LeaseContext) -> None:
        """Run afterLease hook cleanup when handle_lease exits.

        This handles the finally-block logic: shielding from cancellation,
        running the afterLease hook if appropriate, and transitioning to AVAILABLE.
        """
        with CancelScope(shield=True):
            # Wait for beforeLease hook to complete before running afterLease.
            # When a lease ends during hook execution, the hook must finish
            # (subject to its configured timeout) before cleanup proceeds.
            # Safety timeout: prevent permanent deadlock if before_lease_hook
            # was never set due to a race (e.g. conn_tg cancelled early).
            # Use the configured hook timeout (+ margin) when available so we
            # never interrupt a legitimately-running beforeLease hook.
            safety_timeout = 15  # generous default for no-hook / unknown cases
            if (
                self.hook_executor
                and self.hook_executor.config.before_lease
            ):
                safety_timeout = self.hook_executor.config.before_lease.timeout + 30
            with move_on_after(safety_timeout) as timeout_scope:
                await lease_scope.before_lease_hook.wait()
            if timeout_scope.cancelled_caught:
                logger.warning(
                    "Timed out waiting for before_lease_hook; forcing it set to avoid deadlock"
                )
                lease_scope.before_lease_hook.set()

            if not lease_scope.after_lease_hook_started.is_set():
                lease_scope.after_lease_hook_started.set()
                if (self.hook_executor
                        and (lease_scope.has_client() or self._standalone)
                        and not lease_scope.skip_after_lease_hook):
                    logger.info("Running afterLease hook on session close")
                    await self.hook_executor.run_after_lease_hook(
                        lease_scope,
                        self._report_status,
                        self.stop,
                        self._request_lease_release,
                    )
                else:
                    if lease_scope.skip_after_lease_hook:
                        if lease_scope.lease_ended.is_set():
                            logger.info("Skipping afterLease hook: lease ended before beforeLease hook ran")
                        else:
                            logger.info("Skipping afterLease hook: beforeLease hook failed")
                    if not self._stop_requested:
                        logger.debug(
                            "No afterLease hook or no client on session close,"
                            " transitioning to AVAILABLE"
                        )
                        await self._report_status(ExporterStatus.AVAILABLE, "Available for new lease")
                    else:
                        logger.debug("Exporter is shutting down, skipping AVAILABLE status report")
                if not lease_scope.after_lease_hook_done.is_set():
                    lease_scope.after_lease_hook_done.set()
            else:
                logger.debug("Waiting for afterLease hook to complete before closing session")
                await lease_scope.after_lease_hook_done.wait()
                logger.debug("afterLease hook completed, closing session")

    async def _skip_stale_lease(self, lease_name: str, lease_scope: LeaseContext, context: str) -> bool:
        """Handle early bail for a stale lease whose lease_ended is already set.

        Sets the events that serve() is waiting on and reports AVAILABLE.
        Returns True if the lease was stale and the caller should return.
        """
        if not lease_scope.lease_ended.is_set():
            return False
        logger.info("Lease %s already ended (%s), skipping", lease_name, context)
        lease_scope.skip_after_lease_hook = True
        lease_scope.before_lease_hook.set()
        if not self._stop_requested:
            await self._report_status(ExporterStatus.AVAILABLE, "Available for new lease")
        lease_scope.after_lease_hook_done.set()
        return True

    async def handle_lease(self, lease_name: str, tg: TaskGroup, lease_scope: LeaseContext) -> None:  # noqa: C901
        """Handle all incoming client connections for a lease.

        This method orchestrates the complete lifecycle of managing connections during
        a lease period. It listens for connection requests and spawns individual
        tasks to handle each client connection.

        The method performs the following steps:
        1. Creates a session for the lease duration
        2. Populates the lease_scope with session and socket path
        3. Sets up a stream to listen for incoming connection requests
        4. Waits for the before-lease hook to complete (if configured)
        5. Spawns a new task for each incoming connection request

        Args:
            lease_name: Name of the lease to handle connections for
            tg: TaskGroup for spawning concurrent connection handler tasks
            lease_scope: LeaseScope with before_lease_hook event (session/socket set here)

        Note:
            This method runs for the entire duration of the lease and is spawned by
            the serve() method when a lease is assigned. It terminates when the lease
            ends or the exporter stops.
        """
        try:
            # Yield to let serve() process any immediately-following leased=False
            # status that's already in the buffer. Without this, handle_lease runs
            # before serve() gets a chance to set lease_ended (anyio's receive()
            # always checkpoints, even when data is buffered). Inside the try so
            # cancellation here still runs fallback cleanup.
            await anyio.lowlevel.checkpoint()

            # Fast path: if the lease is already ended (stale lease from backlog
            # when the exporter couldn't keep up with lease churn), skip session
            # creation and all connection handling entirely.
            if await self._skip_stale_lease(lease_name, lease_scope, "before session creation"):
                return

            logger.info("Listening for incoming connection requests on lease %s", lease_name)

            # Buffer Listen responses to avoid blocking when responses arrive before
            # process_connections starts iterating. This prevents a race condition where
            # the client dials immediately after lease acquisition but before the session is ready.
            listen_tx, listen_rx = create_memory_object_stream[jumpstarter_pb2.ListenResponse](max_buffer_size=10)
            try:
                # Create session for the lease duration and populate lease_scope
                # Uses dual sockets: main socket for clients, hook socket for j commands
                async with self.session_for_lease() as (session, main_path, hook_path):
                    # Populate the lease scope with session and socket paths
                    lease_scope.session = session
                    lease_scope.socket_path = main_path
                    lease_scope.hook_socket_path = hook_path  # Isolated socket for hook j commands
                    # Link session to lease context for EndSession RPC
                    session.lease_context = lease_scope
                    # Sync status from LeaseContext to Session (status may have been updated
                    # before session was created, e.g., BEFORE_LEASE_HOOK when hooks are configured)
                    session.update_status(lease_scope.current_status, lease_scope.status_message)
                    logger.debug("Session sockets: main=%s, hook=%s", main_path, hook_path)

                    # Check if lease ended during session creation - serve() often
                    # processes the buffered leased=False while session_for_lease is
                    # setting up sockets and gRPC servers.  Bailing here avoids the
                    # Listen stream, conn_tg, and _cleanup_after_lease overhead.
                    # The session context manager handles teardown on return.
                    if await self._skip_stale_lease(lease_name, lease_scope, "during session setup"):
                        return

                    # Accept connections immediately - driver calls will be gated internally
                    # until the beforeLease hook completes. This allows LogStream to work
                    # during hook execution for real-time log streaming.
                    logger.info("Accepting connections (driver calls gated until beforeLease hook completes)")

                    # Note: Status is managed by _report_status() which updates both LeaseContext
                    # and Session. The sync above handles the case where status was updated before
                    # session creation (e.g., BEFORE_LEASE_HOOK when hooks are configured).

                    # Start task to handle EndSession requests (runs afterLease hook when client signals done)
                    tg.start_soon(self._handle_end_session, lease_scope)

                    # Process client connections until lease ends
                    # The lease can end via:
                    # 1. listen_rx stream closing (controller stops sending)
                    # 2. lease_ended event being set (serve() detected lease status change)
                    # Type: request is jumpstarter_pb2.ListenResponse with router_endpoint and router_token fields
                    try:
                        async with create_task_group() as conn_tg:
                            # Start listening for connection requests with retry logic
                            # This is inside conn_tg so it gets cancelled when the lease ends
                            # (including plain Listen errors that retry without a budget).
                            conn_tg.start_soon(
                                self._retry_stream,
                                "Listen",
                                self._listen_stream_factory(lease_name),
                                listen_tx,
                            )

                            async def wait_for_lease_end():
                                """Wait for lease_ended event and cancel the connection loop."""
                                await lease_scope.lease_ended.wait()
                                logger.info("Lease ended event received, stopping connection handling")
                                conn_tg.cancel_scope.cancel()

                            async def process_connections():
                                """Process incoming connection requests."""
                                # Wait for beforeLease hook to complete before routing connections.
                                # The Listen buffer holds early Dials; we process them after ready.
                                await lease_scope.before_lease_hook.wait()
                                logger.debug("Starting to process connection requests from Listen stream")
                                async for request in listen_rx:
                                    logger.info(
                                        "Handling new connection request on lease %s (router=%s)",
                                        lease_name,
                                        request.router_endpoint,
                                    )
                                    tg.start_soon(
                                        self._handle_client_conn,
                                        lease_scope.socket_path,
                                        request.router_endpoint,
                                        request.router_token,
                                        self.tls,
                                        self.grpc_options,
                                    )

                            conn_tg.start_soon(wait_for_lease_end)
                            conn_tg.start_soon(process_connections)

                            # Report LEASE_READY if no beforeLease hook is configured.
                            # This MUST happen after Listen stream is started so the
                            # controller can forward client Dial requests.
                            if not self.hook_executor:
                                await self._report_status(ExporterStatus.LEASE_READY, "Ready for commands")
                                lease_scope.before_lease_hook.set()
                    finally:
                        # Ensure before_lease_hook is set so _cleanup_after_lease never
                        # blocks forever.  When conn_tg is cancelled before the no-hook
                        # path reaches lease_scope.before_lease_hook.set(), this flag
                        # remains unset and _cleanup_after_lease (shielded) deadlocks.
                        # Only apply this fallback when NO hooks are configured - when
                        # hooks ARE configured, run_before_lease_hook's finally block
                        # sets the event after updating skip_after_lease_hook. Setting
                        # it here prematurely would race with that flag update.
                        if not self.hook_executor and not lease_scope.before_lease_hook.is_set():
                            lease_scope.before_lease_hook.set()
                        # Run afterLease hook before closing the session
                        # This ensures the socket is still available for driver calls within the hook
                        # Shield from cancellation so the hook can complete even during shutdown
                        await self._cleanup_after_lease(lease_scope)
            finally:
                with CancelScope(shield=True):
                    await listen_tx.aclose()
                    await listen_rx.aclose()
        finally:
            # Hand the slot back to the control-plane loop, the sole writer of
            # _lease_context. This task only sets events on its own LeaseContext
            # and posts one message; it never clears the slot or replays status
            # itself, so there is no second writer to race.
            with CancelScope(shield=True):  # noqa: ASYNC100
                if not lease_scope.before_lease_hook.is_set():
                    lease_scope.before_lease_hook.set()
                if not lease_scope.after_lease_hook_done.is_set():
                    lease_scope.after_lease_hook_done.set()
                # session_for_lease has fully exited by now (gRPC graceful stop
                # included), so LeaseFinished is the "transport is gone" signal
                # the loop waits for before releasing the slot. Sent on every
                # exit path: normal leased=false, reassignment, stale lease, and
                # cancellation — so the loop always gets its finalize trigger.
                # send_nowait, not send: this runs shielded during shutdown, and
                # a blocking send with the loop already gone would hang the task
                # group forever. The channel is unbounded, so this never blocks.
                if self._control_tx is not None:
                    try:
                        self._control_tx.send_nowait(LeaseFinished(lease_scope))
                    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                        logger.debug(
                            "Control channel closed, slot release for lease %s skipped",
                            lease_scope.lease_name,
                        )

    async def serve(self):
        """Serve the exporter, handling leases until stopped."""
        # Set exporter identity before anything else so every log line (including
        # registration and telemetry setup) carries the correct exporter name.
        set_log_context(exporter=self.exporter_name)
        async with self.session():
            pass
        # Unbounded on purpose. The control-plane loop is the sole receiver AND,
        # when it replays a stashed reassignment, a producer. With a bounded
        # buffer, anyio hands a freed slot straight to a blocked sender on
        # receive(), so a full buffer plus the loop's own send would deadlock the
        # consumer, and handle_lease's shielded LeaseFinished send could hang
        # shutdown. Producers are bounded (live leases + one RPC stream), so an
        # unbounded buffer costs nothing and removes both hangs. Sends use
        # send_nowait, which never blocks against math.inf.
        status_tx, status_rx = create_memory_object_stream[jumpstarter_pb2.StatusResponse | LeaseFinished](
            max_buffer_size=math.inf
        )
        try:
            await self._run_control_plane(status_tx, status_rx)
        finally:
            if self.exit_on_lease_end:
                # Ensure the runtime container exits whenever this exporter is
                # configured for ExitAndReplace (covers hook on_failure=exit and
                # other stop paths that skip the lease-end branch above).
                await to_thread.run_sync(shutdown_runtime_sidecar)
            self._tg = None
            clear_log_context()

        # Flush any remaining telemetry entries before the process exits.
        if self._telemetry_handler is not None:
            logging.getLogger().removeHandler(self._telemetry_handler)
            await self._telemetry_handler.close_async()
            self._telemetry_handler = None
        if self._telemetry_channel is not None:
            await self._telemetry_channel.close()
            self._telemetry_channel = None
        self._metrics_stream = None
        self._telemetry_credential = None

    async def _run_control_plane(
        self,
        status_tx: MemoryObjectSendStream[jumpstarter_pb2.StatusResponse | LeaseFinished],
        status_rx: MemoryObjectReceiveStream[jumpstarter_pb2.StatusResponse | LeaseFinished],
    ) -> None:
        """Start control-plane streams and process status updates."""
        async with create_task_group() as tg:
            self._tg = tg
            self._control_tx = status_tx
            # A stop requested while registering could not cancel this task group yet.
            if self._check_stop_requested():
                return
            self._start_telemetry_tasks(tg)
            tg.start_soon(self._token_refresh_loop)
            # Delivered before the Status stream opens, as controllers expect: when
            # the stream connects, the controller clears an Offline status (the
            # previous process's Unregister leaves one) from what it read
            # beforehand, which overwrites a report applied in between.
            await tg.start(self._drain_status_reports)
            tg.start_soon(partial(
                self._retry_stream,
                "Status",
                self._status_stream_factory(),
                status_tx,
                backoff=0.5,
                outage_budget=self.status_stream_retry_timeout,
            ))
            # One loop, one writer of _lease_context. Status ticks come from the
            # controller RPC; LeaseFinished comes from handle_lease when it has
            # torn a lease down. Both are handled here, sequentially.
            async for message in status_rx:
                if isinstance(message, LeaseFinished):
                    if await self._on_lease_finished(message.lease_ctx):
                        break
                    continue
                if await self._apply_status(message, tg):
                    break

    def _start_telemetry_tasks(self, tg: TaskGroup) -> None:
        """Start PushLogs flush, MetricsStream and token renewal next to the control-plane tasks."""
        if self._telemetry_handler is not None:
            tg.start_soon(self._telemetry_handler.flush_loop)
        if self._metrics_stream is not None:
            tg.start_soon(self._metrics_stream.run)
        if self._telemetry_credential is not None:
            tg.start_soon(self._telemetry_credential.renew, self._get_service_endpoints)

    async def _apply_status(
        self,
        status: jumpstarter_pb2.StatusResponse,
        tg: TaskGroup,
    ) -> bool:
        """Process a single status update. Returns True to stop the status loop."""
        previous_state = self._lease_state
        current_leased = status.leased

        if not current_leased:
            self._last_completed_lease = None

        if current_leased:
            if previous_state == LeaseState.IDLE and status.lease_name != "":
                if status.lease_name == self._last_completed_lease:
                    logger.debug("Ignoring trailing status for completed lease %s", status.lease_name)
                    return False
                self._on_lease_acquired(status, tg)
            elif (
                previous_state == LeaseState.LEASED
                and self._lease_context
                and self._lease_context.lease_name != status.lease_name
            ):
                # Controller reassigned the exporter to a different lease.
                # Stash the new status and signal the old lease to tear down.
                # The loop replays the stashed status from _on_lease_finished,
                # once LeaseFinished for the old lease has released the slot. The
                # controller won't re-send it because proto.Equal suppresses
                # duplicates.
                self._pending_lease_status = status
                if not self._lease_context.lease_ended.is_set():
                    logger.warning(
                        "Controller reassigned exporter from lease %s to %s; tearing down current lease",
                        self._lease_context.lease_name,
                        status.lease_name,
                    )
                    self._lease_context.lease_ended.set()
                    tg.start_soon(self._lease_finished_watchdog, self._lease_context)
                return False

            self._on_lease_update(status)
        else:
            await self._on_lease_released(previous_state, tg)
            if self._lease_context is not None:
                # A lease is tearing down. The slot is released, and the stop
                # decision made, when LeaseFinished arrives (_on_lease_finished),
                # so exit_on_lease_end keeps the runtime up until the hook is done.
                return False

        return self._check_stop_requested() if not current_leased else False

    def _lease_log_context(self, status: jumpstarter_pb2.StatusResponse) -> dict[str, str]:
        """Build the log context dict for a newly-assigned lease.

        Extracted so tests can verify context propagation without duplicating
        this logic separately from _on_lease_acquired.
        """
        log_ctx: dict[str, str] = {"lease_id": status.lease_name, "exporter": self.exporter_name}
        if status.context:
            log_ctx.update(status.context)
        return log_ctx

    def _on_lease_acquired(
        self,
        status: jumpstarter_pb2.StatusResponse,
        tg: TaskGroup,
    ) -> None:
        """Handle new lease assignment: create context and spawn lease handler."""
        self._started = True
        logger.info("Starting new lease: %s", status.lease_name)
        lease_scope = LeaseContext(
            lease_name=status.lease_name,
            before_lease_hook=Event(),
        )
        self._lease_context = lease_scope
        set_log_context(**self._lease_log_context(status))
        if self.hook_executor:
            tg.start_soon(
                self.hook_executor.run_before_lease_hook,
                lease_scope,
                self._report_status,
                self.stop,
                self._request_lease_release,
            )
        tg.start_soon(self.handle_lease, status.lease_name, tg, lease_scope)

    def _on_lease_update(self, status: jumpstarter_pb2.StatusResponse) -> None:
        """Update client info on every leased status tick."""
        if self._lease_context:
            self._lease_context.update_client(status.client_name)
            if status.client_name:
                set_log_context(client=status.client_name)
        logger.info("Currently leased by %s under %s", status.client_name, status.lease_name)

    async def _on_lease_finished(self, lease_ctx: LeaseContext) -> bool:
        """Release a finished lease's slot. Runs only in the control-plane loop.

        handle_lease posts LeaseFinished from its finally, after session_for_lease
        has exited (gRPC graceful stop included). Receiving it *is* the
        "transport is gone" happens-before edge, so there is no timing-based
        settle to guess at — the old 0.2s sleep it replaced never actually
        covered that teardown.

        No ownership re-check is needed: the loop is the sole writer of
        _lease_context, and it only acquires a replacement by replaying a stashed
        reassignment at the end of this handler. So when LeaseFinished arrives,
        the slot is still this lease.

        Returns True if the loop should stop (exit_on_lease_end / requested stop).
        """
        if self._lease_context is not lease_ctx:
            # Defensive: with the loop as sole writer, only reacquiring a
            # replacement after releasing the slot, this should not happen —
            # LeaseFinished for a lease that still owns the slot is the only
            # reachable case. Kept as a guard so a future second writer can't
            # silently wipe an unrelated lease.
            logger.debug("Lease %s not the current slot owner, ignoring LeaseFinished", lease_ctx.lease_name)
            return self._check_stop_requested()

        self._last_completed_lease = lease_ctx.lease_name
        self._lease_context = None
        if self.exit_on_lease_end:
            # _on_lease_released sets this on the leased=false tick; setting it
            # here too covers exit paths that never saw that tick (cancellation,
            # stale lease, handle_lease finishing first).
            self._stop_requested = True
        # structlog contextvars live in this (loop) task, so clearing here is
        # what actually drops the lease's log fields — a clear in handle_lease's
        # task would not reach the loop.
        clear_log_context()
        set_log_context(exporter=self.exporter_name)
        logger.debug("Ready for next lease")

        # Now that the slot is free, replay a stashed reassignment so the loop
        # acquires the new lease on the next iteration.
        pending = self._pending_lease_status
        if pending is not None:
            self._pending_lease_status = None
            if self._control_tx is not None:
                try:
                    # send_nowait, not send: this is the loop sending into the
                    # channel it is the sole receiver of. A blocking send here
                    # would deadlock — nothing else drains it. The channel is
                    # unbounded, so this always succeeds unless it is closed.
                    self._control_tx.send_nowait(pending)
                except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                    logger.debug("Control channel closed, skipping replay for %s", pending.lease_name)

        return self._check_stop_requested()

    async def _on_lease_released(self, previous_state: LeaseState, tg: TaskGroup) -> None:
        """Handle a not-leased status tick: signal the lease to tear down.

        This does not block or clear _lease_context. It only sets lease_ended,
        which handle_lease is waiting on to run the afterLease hook and tear the
        session down. handle_lease then posts LeaseFinished, and the loop
        releases the slot in _on_lease_finished. Keeping the slot set until then
        is what lets _report_status still reach the client session while the
        afterLease hook runs (it gates its session update on _lease_context).

        Not blocking here is the point: the loop stays responsive during Ending,
        and slot release happens on the LeaseFinished message, not inline.
        """
        logger.info("Currently not leased")

        if previous_state == LeaseState.LEASED and self._lease_context:
            lease_ctx = self._lease_context
            if self.exit_on_lease_end:
                # Refuse new leases immediately, but keep the runtime up until
                # afterLease finishes — shutdown SIGTERMs Exec children (QEMU)
                # that hooks may still be talking to. The loop breaks only once
                # LeaseFinished arrives (see _on_lease_finished), so the hook has
                # completed by the time serve()'s finally runs the shutdown.
                self._stop_requested = True

            if not lease_ctx.lease_ended.is_set():
                logger.info("Lease ended, signaling handle_lease to run afterLease hook")
                lease_ctx.lease_ended.set()
                # Diagnostic only: the loop waits for LeaseFinished with no
                # timeout, so a wedged handle_lease would park the exporter in
                # Ending forever (still reporting leased). Warn if that happens;
                # never release the slot on a timer.
                tg.start_soon(self._lease_finished_watchdog, lease_ctx)

    async def _lease_finished_watchdog(self, lease_ctx: LeaseContext) -> None:
        """Warn if a lease stays in Ending too long waiting for LeaseFinished.

        Spawned when lease_ended is set. The loop releases the slot only on
        LeaseFinished, with no timeout — the right behavior, since it is a real
        happens-before edge rather than a guess. But a handle_lease that never
        posts (e.g. wedged teardown) would leave the exporter reporting leased
        while serving nothing, invisible from outside. This logs once so the
        stall is diagnosable; it never touches _lease_context.
        """
        await anyio.sleep(_LEASE_FINISHED_WATCHDOG)
        if self._lease_context is lease_ctx:
            logger.warning(
                "Lease %s ended %ss ago but handle_lease has not posted LeaseFinished; "
                "exporter is stuck in Ending and still reporting leased",
                lease_ctx.lease_name,
                _LEASE_FINISHED_WATCHDOG,
            )

    def _check_stop_requested(self) -> bool:
        """Check if stop was requested and initiate shutdown. Returns True to break the status loop."""
        if self._stop_requested:
            self.stop(should_unregister=self._deferred_unregister)
            return True
        return False

    async def serve_standalone_tcp(
        self,
        host: str,
        port: int,
        *,
        tls_credentials: grpc.ServerCredentials | None = None,
        interceptors: list | None = None,
    ) -> None:
        """Serve the exporter on a TCP address without a controller (standalone mode).

        One session is created and served on host:port (and a temporary Unix socket
        for hook j commands). beforeLease hook runs once if configured; then status
        is set to LEASE_READY. Runs until stop() cancels the task group.
        """
        self._standalone = True
        lease_scope = LeaseContext(lease_name="standalone", before_lease_hook=Event())
        self._lease_context = lease_scope
        set_log_context(exporter=self.exporter_name, lease_id="standalone")

        with TemporarySocket() as hook_path:
            hook_path_str = str(hook_path)
            with Session(
                uuid=self.uuid,
                labels=self.labels,
                exporter_name=self.exporter_name,
                root_device=self.device_factory(),
                motd=self.motd,
            ) as session:
                session.lease_context = lease_scope
                lease_scope.session = session
                lease_scope.socket_path = hook_path_str
                lease_scope.hook_socket_path = hook_path_str

                async with session.serve_tcp_and_unix_async(
                    host, port, hook_path_str,
                    tls_credentials=tls_credentials,
                    interceptors=interceptors,
                ):
                    try:
                        async with create_task_group() as tg:
                            self._tg = tg
                            tg.start_soon(self._handle_end_session, lease_scope)

                            if self.hook_executor:
                                await self.hook_executor.run_before_lease_hook(
                                    lease_scope,
                                    self._report_status,
                                    self.stop,
                                    self._request_lease_release,
                                )
                            else:
                                await self._report_status(ExporterStatus.LEASE_READY, "Ready for commands")
                                lease_scope.before_lease_hook.set()

                            await _standalone_shutdown_waiter()
                    finally:
                        await self._cleanup_after_lease(lease_scope)

        self._lease_context = None
        self._tg = None
