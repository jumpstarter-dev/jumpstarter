import logging
import os
import sys
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import (
    ExitStack,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Self

import grpc
from anyio import (
    AsyncContextManagerMixin,
    CancelScope,
    ContextManagerMixin,
    create_task_group,
    fail_after,
    sleep,
)
from anyio.from_thread import BlockingPortal
from grpc.aio import AioRpcError, Channel
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc
from rich.console import Console
from tenacity import retry, retry_if_exception_type, wait_exponential_jitter

from .exceptions import LeaseError
from jumpstarter.client import client_from_path
from jumpstarter.client.grpc import ClientService
from jumpstarter.common import TemporaryUnixListener
from jumpstarter.common.condition import condition_false, condition_message, condition_present_and_equal, condition_true
from jumpstarter.common.exceptions import ConnectionError, ExporterUnreachableError
from jumpstarter.common.grpc import is_controller_unavailable, translate_grpc_exceptions
from jumpstarter.common.streams import connect_router_stream
from jumpstarter.config.tls import TLSConfigV1Alpha1

logger = logging.getLogger(__name__)

# Allow the controller's 30-second exporter readiness wait to finish.
_DIAL_ATTEMPT_TIMEOUT = 35.0
# Per call, so releasing a lease takes at most twice this.
_RELEASE_RPC_TIMEOUT_SECONDS = 15.0
_OUTCOME_CHECK_TIMEOUT_SECONDS = 5.0
# How often a monitored lease is read. The controller refuses new connections
# from a client that lost access but leaves open ones alone, so such a client
# keeps using them until a read notices.
_MONITOR_INTERVAL_SECONDS = 15


def _deadline_exceeded(exc: BaseException) -> bool:
    """Whether *exc* is a gRPC call that ran out of its deadline, as translated by translate_grpc_exceptions."""
    cause = exc.__cause__
    return isinstance(cause, AioRpcError) and cause.code() == grpc.StatusCode.DEADLINE_EXCEEDED


@dataclass(frozen=True)
class LeaseEnded:
    """The lease ended: it expired or was released, or its end time passed."""

    @property
    def reason(self) -> str:
        return "has ended"


@dataclass(frozen=True)
class LeaseTransferred:
    """Another client owns the lease now."""

    owner: str

    @property
    def reason(self) -> str:
        return f"has been transferred to {self.owner}"


@dataclass(frozen=True)
class AccessRevoked:
    """The lease's owner no longer shares it with this client."""

    @property
    def reason(self) -> str:
        return "is no longer shared with this client"


# Why this client can no longer use a lease
LeaseOutcome = LeaseEnded | LeaseTransferred | AccessRevoked


@dataclass(frozen=True)
class LeaseEndingSoon:
    """The lease ends in *remaining* unless it is extended."""

    remaining: timedelta


# What a lease's ending callback is told: a warning, or why the lease was lost
LeaseEndingEvent = LeaseEndingSoon | LeaseOutcome


@dataclass(kw_only=True)
class DirectLease:
    """Lease-like object for direct connection to an exporter (no controller).

    Used when connecting via jmp shell --tls-grpc host:port. Yields the address
    from serve_unix_async() so the client can connect directly; no Dial, no listener.
    """

    address: str  # host:port
    portal: BlockingPortal
    allow: list[str]
    unsafe: bool
    tls_config: TLSConfigV1Alpha1 = field(default_factory=TLSConfigV1Alpha1)
    grpc_options: dict[str, Any] = field(default_factory=dict)
    insecure: bool = False
    passphrase: str | None = None

    name: str = field(default="direct", init=False)
    exporter_name: str = field(default="direct", init=False)
    exporter_labels: dict[str, str] = field(default_factory=dict, init=False)
    release: bool = field(default=False, init=False)
    outcome: LeaseOutcome | None = field(default=None, init=False)  # never set: there is no lease to lose

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    @asynccontextmanager
    async def serve_unix_async(self):
        """Yield the TCP address (no listener); client connects directly."""
        yield self.address

    @asynccontextmanager
    async def monitor_async(self, threshold: timedelta = timedelta(minutes=5)):
        """No-op monitor for direct connection (no lease to monitor)."""
        yield


@dataclass(kw_only=True)
class Lease(ContextManagerMixin, AsyncContextManagerMixin):
    channel: Channel
    duration: timedelta
    selector: str | None
    requested_exporter_name: str | None = None
    portal: BlockingPortal
    namespace: str
    name: str | None = field(default=None)
    tags: dict[str, str] = field(default_factory=dict)
    allow: list[str]
    unsafe: bool
    release: bool = True  # release on contexts exit
    controller: jumpstarter_pb2_grpc.ControllerServiceStub = field(init=False)
    tls_config: TLSConfigV1Alpha1 = field(default_factory=TLSConfigV1Alpha1)
    grpc_options: dict[str, Any] = field(default_factory=dict)
    client_name: str | None = None  # Name of the current client, used for ownership validation
    allow_disabled: bool = False  # Allow leasing a disabled exporter (works with exporter_name and selector)
    acquisition_timeout: int = field(default=7200)  # Timeout in seconds for lease acquisition, polled in 5s intervals
    dial_timeout: float = field(default=60.0)  # Timeout in seconds for Dial retry loop when exporter not ready
    retry_timeout: float = field(default=300.0)  # Retry timeout for unreachable exporter (0 to disable)
    exporter_name: str = field(default="remote", init=False)  # Populated during acquisition
    exporter_labels: dict[str, str] = field(default_factory=dict, init=False)  # Populated during acquisition
    # Called as the lease nears its end, and with timedelta(0) once outcome is set
    lease_ending_callback: Callable[[Self, LeaseEndingEvent], None] | None = field(default=None, init=False)
    outcome: LeaseOutcome | None = field(default=None, init=False)  # Set once this client can no longer use the lease
    owner: str | None = field(default=None, init=False)  # The lease's owner when it was acquired

    def __post_init__(self):
        self.controller = jumpstarter_pb2_grpc.ControllerServiceStub(self.channel)
        self.svc = ClientService(channel=self.channel, namespace=self.namespace)

    async def _create(self):
        logger.debug("Creating lease request for selector %s for duration %s", self.selector, self.duration)
        with translate_grpc_exceptions():
            lease = await self.svc.CreateLease(
                selector=self.selector,
                exporter_name=self.requested_exporter_name,
                duration=self.duration,
                lease_id=self.name,
                tags=self.tags or None,
                allow_disabled=self.allow_disabled,
            )
            self.name = lease.name
            for label_key, message in lease.deprecated_labels.items():
                warning = f"selector label '{label_key}' is deprecated"
                if message:
                    warning += f": {message}"
                logger.warning(warning)
        logger.info("Acquiring lease %s for selector %s for duration %s", self.name, self.selector, self.duration)

    async def get(self, *, timeout: float | None = None):
        """Fetch the lease from the controller.

        timeout is a gRPC deadline. Prefer it to an anyio timeout around the
        call: a cancelled grpc.aio call can raise a CancelledError that anyio
        does not recognize as its own, which cancels the caller's task group
        instead of timing out.
        """
        with translate_grpc_exceptions():
            svc = ClientService(channel=self.channel, namespace=self.namespace)
            assert self.name is not None  # pragma: no cover
            return await svc.GetLease(name=self.name, timeout=timeout)

    @retry(
        wait=wait_exponential_jitter(initial=1, max=120, jitter=1),
        retry=retry_if_exception_type(ConnectionError),
        reraise=True,
    )
    async def _get_with_retry(self):
        """Get lease with exponential backoff retry on ConnectionError.

        Retries with exponential backoff and jitter indefinitely when ConnectionError occurs.
        The wait time between retries is capped at 2 minutes (120 seconds).
        Jitter helps prevent thundering herd problems when multiple clients retry simultaneously.
        """
        try:
            return await self.get()
        except ConnectionError as e:
            logger.error("Error while getting lease %s: %s", self.name, e)
            raise

    def request(self):
        """Request a lease, or verifies a lease which was already created.

        :return: lease
        :rtype: Lease
        :raises LeaseError: if lease is unsatisfiable
        :raises LeaseError: if lease is not pending
        :raises TimeoutError: if lease is not ready after timeout
        """
        return self.portal.call(self.request_async)

    async def request_async(self):
        """Request a lease, or verifies a lease which was already created.

        :return: lease
        :rtype: Lease
        :raises LeaseError: if lease is unsatisfiable
        :raises LeaseError: if lease is not pending
        :raises TimeoutError: if lease is not ready after timeout
        """
        if self.name:
            logger.debug("using existing lease via env or flag %s", self.name)
            existing_lease = await self.get()
            if existing_lease.effective_end_time:
                raise LeaseError(f"lease {self.name} has already ended")
            if (
                self.client_name
                and existing_lease.client != self.client_name
                and not existing_lease.is_accessible_by(self.client_name)
            ):
                raise LeaseError(
                    f"lease {self.name} belongs to client '{existing_lease.client}', "
                    f"not the current client '{self.client_name}'"
                )
            if self.selector is not None and existing_lease.selector != self.selector:
                logger.warning(
                    "Existing lease from env or flag %s has selector '%s' but requested selector is '%s'. "
                    "Creating a new lease instead",
                    self.name,
                    existing_lease.selector,
                    self.selector,
                )
                self.name = None
                await self._create()
        else:
            await self._create()

        return await self._acquire()

    async def _fetch_exporter_labels(self):
        """Fetch the exporter's labels after lease acquisition."""
        try:
            exporter = await self.svc.GetExporter(name=self.exporter_name)
            self.exporter_labels = exporter.labels
        except Exception as e:  # noqa: BLE001
            self.exporter_labels = {}
            logger.warning("Could not fetch labels for exporter %s: %s", self.exporter_name, e)

    def _update_spinner_status(self, spinner, result):
        """Update spinner with appropriate status message based on lease conditions."""
        if condition_true(result.conditions, "Pending"):
            pending_message = condition_message(result.conditions, "Pending")
            if pending_message:
                spinner.update_status(f"Waiting for lease: {pending_message}")
            else:
                spinner.update_status("Waiting for lease to be ready...")
        else:
            spinner.update_status("Waiting for server to provide status updates...")

    async def _handle_no_exporter_retry(self, spinner, message):
        """Handle transient NoExporter condition by retrying with a new lease.

        Old controllers (pre-918d6341) mark offline-but-matching exporters as
        Unsatisfiable with reason "NoExporter". This is transient, so we update
        the spinner, wait briefly, and create a new lease.
        """
        spinner.update_status(f"Waiting for lease: {message}")
        for _ in range(5):
            await sleep(1)
            spinner.tick()
        await self._create()

    async def _acquire(self):
        """Acquire a lease.

        Makes sure the lease is ready, and returns the lease object.
        """
        try:
            with fail_after(self.acquisition_timeout):
                with LeaseAcquisitionSpinner(self.name) as spinner:
                    while True:
                        logger.debug("Polling Lease %s", self.name)
                        result = await self._get_with_retry()
                        # lease ready
                        if condition_true(result.conditions, "Ready"):
                            logger.debug("Lease %s acquired", self.name)
                            spinner.update_status(f"Lease {self.name} acquired successfully!", force=True)
                            self.exporter_name = result.exporter
                            self.owner = result.client
                            await self._fetch_exporter_labels()
                            break

                        # lease unsatisfiable
                        if condition_true(result.conditions, "Unsatisfiable"):
                            message = condition_message(result.conditions, "Unsatisfiable")
                            # Old controllers (pre-918d6341) mark offline-but-matching
                            # exporters as Unsatisfiable with reason "NoExporter".
                            # This is transient - retry with a new lease.
                            if condition_present_and_equal(result.conditions, "Unsatisfiable", "True", "NoExporter"):
                                await self._handle_no_exporter_retry(spinner, message)
                                continue
                            logger.debug("Lease %s cannot be satisfied: %s", self.name, message)
                            raise LeaseError(f"the lease cannot be satisfied: {message}")

                        # lease invalid
                        if condition_true(result.conditions, "Invalid"):
                            message = condition_message(result.conditions, "Invalid")
                            logger.debug("Lease %s is invalid: %s", self.name, message)
                            raise LeaseError(f"the lease is invalid: {message}")

                        # lease not pending
                        if condition_false(result.conditions, "Pending"):
                            raise LeaseError(
                                f"Lease {self.name} is not in pending, but it isn't in Ready or "
                                f"Unsatisfiable state either"
                            )

                        if condition_false(result.conditions, "Ready"):
                            message = condition_message(result.conditions, "Ready") or "lease is no longer active"
                            raise LeaseError(f"lease {self.name}: {message}")

                        # Update spinner with appropriate status message
                        self._update_spinner_status(spinner, result)

                        # Wait in 1-second increments with tick updates for better UX
                        for _ in range(5):
                            await sleep(1)
                            spinner.tick()
            return self

        except TimeoutError:
            logger.debug(f"Lease {self.name} acquisition timed out after {self.acquisition_timeout} seconds")
            raise LeaseError(
                f"lease {self.name} acquisition timed out after {self.acquisition_timeout} seconds"
            ) from None

    @asynccontextmanager
    async def __asynccontextmanager__(self) -> AsyncGenerator[Self]:
        try:
            value = await self.request_async()
            yield value
        finally:
            if self.release and self.name:
                # Shield cleanup from cancellation to ensure it completes. Each
                # call is bounded by a gRPC deadline; see get() for why not fail_after.
                with CancelScope(shield=True):
                    try:
                        # skip the message if the lease is already expired
                        lease = await self.get(timeout=_RELEASE_RPC_TIMEOUT_SECONDS)
                        if not lease.effective_end_time:
                            logger.info("Releasing Lease %s", self.name)
                        await self.svc.DeleteLease(name=self.name, timeout=_RELEASE_RPC_TIMEOUT_SECONDS)
                    except Exception as e:  # noqa: BLE001
                        if _deadline_exceeded(e):
                            logger.warning("Timeout while deleting lease %s during cleanup", self.name)
                        else:
                            logger.debug("Error during lease cleanup for %s (likely already expired)", self.name)

    @contextmanager
    def __contextmanager__(self) -> Generator[Self]:
        with self.portal.wrap_async_context_manager(self) as value:
            yield value

    async def _dial_with_retry(self):
        """Dial the controller with exponential backoff, waiting for the exporter to be ready.

        Returns DialResponse on success.
        Raises ExporterUnreachableError on timeout, on an unrecoverable error,
        or if the lease has ended.
        """
        logger.debug("Dialing controller for lease %s", self.name)
        delay = 0.3
        deadline = time.monotonic() + self.dial_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExporterUnreachableError(
                    f"Exporter {self.exporter_name} unreachable after {self.dial_timeout:.0f}s"
                )
            try:
                # Unary grpc.aio calls need timeout=; AnyIO timeouts can leak CancelledError.
                assert self.name is not None
                return await self.controller.Dial(
                    jumpstarter_pb2.DialRequest(lease_name=self.name),
                    timeout=min(_DIAL_ATTEMPT_TIMEOUT, remaining),
                )
            except AioRpcError as e:
                # A Dial on a lease this client can no longer use can look retryable, so check that first
                if (outcome := await self.check_outcome()) is not None:
                    raise ExporterUnreachableError(f"Lease {self.name} {outcome.reason}") from None
                details = e.details() or ""
                # These readiness responses come from
                # controller/internal/service/controller_service.go.
                # An initial "exporter is offline" Dial must fail so the shell
                # can release this lease and re-acquire another.
                exporter_recovering = e.code() == grpc.StatusCode.FAILED_PRECONDITION and "not ready" in details
                controller_unavailable = is_controller_unavailable(e)
                if not (controller_unavailable or exporter_recovering):
                    raise ExporterUnreachableError(
                        f"Connection to exporter {self.exporter_name} lost: {details}"
                    ) from e
                retry_reason = details
            remaining = deadline - time.monotonic()
            if remaining > 0:
                logger.log(
                    logging.WARNING if controller_unavailable else logging.DEBUG,
                    "%s, retrying Dial (%.1fs remaining)",
                    retry_reason,
                    remaining,
                )
                await sleep(min(delay, remaining))
                delay = min(delay * 2, 2.0)

    @asynccontextmanager
    async def serve_unix_async(self):
        # Wait for exporter readiness before accepting connections.
        # The response is intentionally discarded — each connection needs
        # its own Dial to get a unique router tunnel.
        await self._dial_with_retry()

        async def _tunnel_handler(stream):
            # A failed command tunnel closes only this socket. The listener
            # must stay up so other and later commands can keep working.
            try:
                response = await self._dial_with_retry()
                async with connect_router_stream(
                    response.router_endpoint,
                    response.router_token,
                    stream,
                    self.tls_config,
                    self.grpc_options,
                ):
                    pass
            except Exception as e:  # noqa: BLE001
                logger.warning("Closing connection after tunnel failure: %s", e)
                await stream.aclose()

        async with TemporaryUnixListener(_tunnel_handler) as path:
            logger.debug("Serving Unix socket at %s", path)
            yield path

    async def check_outcome(self) -> LeaseOutcome | None:
        """Why this client can no longer use the lease, asking the controller unless that is already known.

        None while it still can. A failed Dial looks the same whether the exporter
        is away, the lease has ended, or this client lost access to it, and none of
        those last two is ever undone, so a read after the failure tells them
        apart. If the controller cannot be reached, the failure keeps its usual meaning.
        """
        if self.outcome is not None:
            return self.outcome
        try:
            fresh = await self.get(timeout=_OUTCOME_CHECK_TIMEOUT_SECONDS)
        except ConnectionError:
            logger.debug("Could not check whether lease %s is still usable", self.name, exc_info=True)
            return None
        outcome = self._outcome_of(fresh)
        if outcome is not None:
            logger.info("Lease %s %s", self.name, outcome.reason)
            self._finish(outcome)
        return self.outcome

    def _outcome_of(self, fresh) -> LeaseOutcome | None:
        """What the controller's view of the lease means for this client.

        The end comes first: the controller clears a lease's share list when it
        ends, so an ended lease would otherwise look like revoked access.
        """
        if fresh.effective_end_time is not None:
            return LeaseEnded()
        if not self.client_name or fresh.is_accessible_by(self.client_name):
            return None
        # The owner is recorded at acquisition, so a transfer before any check still reads as one
        if fresh.client != self.owner:
            return LeaseTransferred(owner=fresh.client)
        return AccessRevoked()

    def _finish(self, outcome: LeaseOutcome) -> None:
        """Record why this client can no longer use the lease, and report it once, whoever sees it first."""
        if self.outcome is not None:
            return
        self.outcome = outcome
        if self.lease_ending_callback is not None:
            self.lease_ending_callback(self, outcome)

    def _get_lease_end_time(self, lease) -> datetime | None:
        """Extract the end time from a lease response, or None if not available."""
        if lease.effective_end_time:
            return lease.effective_end_time
        if not (lease.effective_begin_time and lease.duration):
            return None
        return lease.effective_begin_time + lease.duration

    @asynccontextmanager
    async def monitor_async(self, threshold: timedelta = timedelta(minutes=5)):  # noqa: C901
        async def _monitor():
            last_known_end_time = None
            previous_remain = timedelta.max
            while True:
                try:
                    # A read the controller never answered would stop the monitor
                    lease = await self.get(timeout=_OUTCOME_CHECK_TIMEOUT_SECONDS)
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to check lease %s status: %s", self.name, e)
                    # If we know when the lease should end, use it to bound the sleep
                    if last_known_end_time is not None:
                        remain = (last_known_end_time - datetime.now(tz=UTC).astimezone()).total_seconds()
                        if remain <= 0:
                            logger.info(
                                "Lease %s estimated to have ended at %s (unable to confirm with server)",
                                self.name,
                                last_known_end_time,
                            )
                            self._finish(LeaseEnded())
                            break
                        await sleep(min(_MONITOR_INTERVAL_SECONDS, remain))
                    else:
                        await sleep(_MONITOR_INTERVAL_SECONDS)
                    continue

                if (outcome := self._outcome_of(lease)) is not None:
                    logger.info("Lease %s %s", self.name, outcome.reason)
                    self._finish(outcome)
                    break

                end_time = self._get_lease_end_time(lease)
                if end_time is None:
                    await sleep(1)
                    continue

                last_known_end_time = end_time
                remain = end_time - datetime.now(tz=UTC).astimezone()
                if remain < timedelta(0):
                    logger.info(f"Lease {self.name} ended at {end_time}")
                    self._finish(LeaseEnded())
                    break

                # Warn once, on the first read past the threshold
                if remain < threshold <= previous_remain:
                    logger.info(
                        f"Lease {self.name} ending in {int((remain.total_seconds() + 30) // 60)} minutes at {end_time}"
                    )
                    if self.lease_ending_callback is not None:
                        self.lease_ending_callback(self, LeaseEndingSoon(remain))
                previous_remain = remain
                await sleep(min(remain.total_seconds(), _MONITOR_INTERVAL_SECONDS))

        async with create_task_group() as tg:
            tg.start_soon(_monitor)
            try:
                yield
            finally:
                tg.cancel_scope.cancel()

    @asynccontextmanager
    async def connect_async(self, stack):
        async with (
            self.serve_unix_async() as path,
            client_from_path(path, self.portal, stack, allow=self.allow, unsafe=self.unsafe) as client,
        ):
            yield client

    @contextmanager
    def connect(self):
        with ExitStack() as stack, self.portal.wrap_async_context_manager(self.connect_async(stack)) as client:
            yield client

    @contextmanager
    def serve_unix(self):
        with self.portal.wrap_async_context_manager(self.serve_unix_async()) as path:
            yield path

    @contextmanager
    def monitor(self, threshold: timedelta = timedelta(minutes=5)):
        with self.portal.wrap_async_context_manager(self.monitor_async(threshold)):
            yield


class LeaseAcquisitionSpinner:
    """Context manager for displaying a spinner during lease acquisition."""

    def __init__(self, lease_name: str | None = None):
        self.lease_name = lease_name
        self.console = Console()
        self.spinner = None
        self.start_time = None
        self._should_show_spinner = self._is_terminal_available() and not self._is_non_interactive()
        self._current_message = None
        self._last_log_time = None
        self._log_throttle_interval = timedelta(minutes=5)

    def _is_non_interactive(self) -> bool:
        """Check if the user desires a NONINTERACTIVE environment."""
        return os.environ.get("NONINTERACTIVE", "false").lower() in ["true", "1"]

    def _is_terminal_available(self) -> bool:
        """Check if we're running in a terminal/TTY."""
        return (
            hasattr(sys.stdout, "isatty")
            and sys.stdout.isatty()
            and hasattr(sys.stderr, "isatty")
            and sys.stderr.isatty()
        )

    def __enter__(self):
        self.start_time = datetime.now(tz=UTC)
        if self._should_show_spinner:
            self.spinner = self.console.status(
                f"Acquiring lease {self.lease_name or '...'}...", spinner="dots", spinner_style="blue"
            )
            self.spinner.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.spinner:
            self.spinner.stop()

    def update_status(self, message: str, force: bool = False):
        """Update the spinner status message.

        :param message: The status message to display
        :param force: If True, always log the message even when throttling (default: False)
        """
        if self.spinner and self._should_show_spinner:
            self._current_message = f"[blue]{message}[/blue]"
            assert self.start_time is not None
            elapsed = datetime.now(tz=UTC) - self.start_time
            elapsed_str = str(elapsed).split(".")[0]  # Remove microseconds
            self.spinner.update(f"{self._current_message} [dim]({elapsed_str})[/dim]")
        else:
            # Log info message when no console is available
            # Throttle updates to at most every 5 minutes unless forced
            now = datetime.now(tz=UTC)
            should_log = (
                force or self._last_log_time is None or (now - self._last_log_time) >= self._log_throttle_interval
            )

            if should_log:
                assert self.start_time is not None
                elapsed = now - self.start_time
                elapsed_str = str(elapsed).split(".")[0]  # Remove microseconds
                logger.info(f"{message} ({elapsed_str})")
                self._last_log_time = now

    def tick(self):
        """Update the spinner with current elapsed time without changing the message."""
        if self.spinner and self._should_show_spinner and self._current_message:
            assert self.start_time is not None
            elapsed = datetime.now(tz=UTC) - self.start_time
            elapsed_str = str(elapsed).split(".")[0]  # Remove microseconds
            # Use the stored current message and update with new elapsed time
            self.spinner.update(f"{self._current_message} [dim]({elapsed_str})[/dim]")
