from __future__ import annotations

import collections
import logging
import shutil
import sys
import sysconfig
import uuid
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import assert_never

import anyio
import anyio.abc
import anyio.from_thread
from anyio.from_thread import BlockingPortal
from jumpstarter_cli_common.oidc import TokenEvent, format_duration, monitor_client_token, take_newer_saved_tokens

from jumpstarter.client.client import client_from_path
from jumpstarter.config.client import ClientConfigV1Alpha1

logger = logging.getLogger(__name__)


@dataclass
class Connection:
    id: str
    lease_name: str
    exporter_name: str
    socket_path: str
    allow: list[str]
    unsafe: bool
    created_at: datetime
    client: object  # DriverClient

    @property
    def uptime_seconds(self) -> float:
        return (datetime.now(tz=UTC) - self.created_at).total_seconds()


def _unwrap_exception(exc: BaseException) -> BaseException:
    """Unwrap single-exception ExceptionGroups to find the root cause."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


class _StartedTracker:
    """Wraps a TaskStatus, remembering whether .started() was ever called."""

    def __init__(self, task_status: anyio.abc.TaskStatus) -> None:
        self._task_status = task_status
        self.called = False

    def started(self, value=None) -> None:
        self.called = True
        self._task_status.started(value)


def _check_lease_error(lease) -> None:
    """Raise a descriptive ConnectionError if the lease was transferred or expired."""
    if lease is None:
        return
    if lease.lease_transferred:
        raise ConnectionError(
            f"Lease {lease.name} has been transferred to another client. The session is no longer valid."
        ) from None
    if lease.lease_ended:
        raise ConnectionError(f"Lease {lease.name} has expired.") from None


def _log_token_event(client: Path | str, event: TokenEvent, remaining: float) -> None:
    match event:
        case TokenEvent.EXPIRING:
            logger.info("Token of client %s expires in %s, refreshing it", client, format_duration(remaining))
        case TokenEvent.REFRESH_FAILED:
            logger.warning(
                "Token of client %s expires in %s and could not be refreshed; run 'jmp login'",
                client,
                format_duration(remaining),
            )
        case TokenEvent.EXPIRED:
            logger.warning("Token of client %s expired and could not be refreshed; run 'jmp login'", client)
        case TokenEvent.REFRESHED:
            logger.info("Token of client %s refreshed", client)
        case _:
            assert_never(event)


class ConnectionManager:
    """Manages persistent background connections to exporters via unix sockets, and the client configs they use."""

    def __init__(self):
        self._client_configs: dict[Path | str, ClientConfigV1Alpha1] = {}
        self._connections: dict[str, Connection] = {}
        self._task_group: anyio.abc.TaskGroup | None = None
        self._token_monitors: anyio.abc.TaskGroup | None = None
        self._portals: dict[str, BlockingPortal] = {}
        self._stacks: dict[str, ExitStack] = {}
        self._cleanup_events: dict[str, anyio.Event] = {}
        self._events: collections.deque[dict] = collections.deque(maxlen=200)

    def _append_event(self, level: str, message: str, connection_id: str) -> None:
        """Record a lease or connection event for later polling by the client."""
        self._events.append(
            {
                "timestamp": datetime.now(tz=UTC).isoformat(),
                "level": level,
                "message": message,
                "connection_id": connection_id,
            }
        )

    def drain_events(self, max_count: int = 50) -> list[dict]:
        """Pop and return up to max_count events from the front of the queue."""
        batch = []
        for _ in range(min(max_count, len(self._events))):
            batch.append(self._events.popleft())
        return batch

    @property
    def connections(self) -> dict[str, Connection]:
        return self._connections

    async def client_config(self, loaded: ClientConfigV1Alpha1) -> ClientConfigV1Alpha1:
        """Return the long-lived config of the client that *loaded* was read for.

        Each client keeps one config object while the manager runs, keyed by its
        file, or by its alias when it comes from JMP_* variables. Connections
        opened for the client use that object, so newer tokens taken from its
        file here, and refreshes made in the background, reach them. The first
        use waits for the first token check, so a token that expired before the
        server started is refreshed before the caller uses it.
        """
        key = loaded.path if loaded.path is not None else loaded.alias
        config = self._client_configs.get(key)
        if config is not None:
            await take_newer_saved_tokens(config)
            return config
        if self._token_monitors is None:
            raise RuntimeError("ConnectionManager not started - use 'async with manager.running()'")
        self._client_configs[key] = loaded
        try:
            await self._token_monitors.start(monitor_client_token, loaded, partial(_log_token_event, key))
        except BaseException:
            # Load it again on the next use, which may find the file fixed by then
            del self._client_configs[key]
            raise
        return loaded

    async def _forward_lease_notifications(
        self,
        notify_recv: anyio.abc.ObjectReceiveStream,
        connection_id: str,
        event: anyio.Event,
    ) -> None:
        """Forward lease ending notifications from the sync callback to the event queue."""
        async for name, exporter, remaining in notify_recv:
            if remaining <= timedelta(0):
                self._append_event(
                    "error",
                    f"Lease {name} for {exporter} has expired. Connection {connection_id} is no longer valid.",
                    connection_id,
                )
                event.set()
            else:
                mins = max(1, int(remaining.total_seconds() // 60))
                self._append_event(
                    "warning",
                    f"Lease {name} for {exporter} will expire in ~{mins} minute(s).",
                    connection_id,
                )

    async def _watch_lease_transfer(
        self,
        lease,
        conn: Connection,
        connection_id: str,
        event: anyio.Event,
    ) -> None:
        """Poll for lease transfer and record an event when detected."""
        while not event.is_set():
            if lease.lease_transferred:
                self._append_event(
                    "error",
                    f"Lease {lease.name} for {conn.exporter_name} "
                    f"has been transferred to another client. "
                    f"Connection {connection_id} is no longer valid.",
                    connection_id,
                )
                event.set()
                return
            await anyio.sleep(5)

    async def connect(
        self,
        config: ClientConfigV1Alpha1,
        lease_name: str | None = None,
        selector: str | None = None,
        exporter_name: str | None = None,
        duration: timedelta = timedelta(minutes=30),
    ) -> Connection:
        """Create a new persistent connection to an exporter.

        Acquires a lease, starts serve_unix_async in the background,
        creates a client, and stores everything for later use.
        """
        connection_id = str(uuid.uuid4())[:8]
        logger.info(
            "Connecting %s (lease=%s, selector=%s, exporter=%s)",
            connection_id,
            lease_name,
            selector,
            exporter_name,
        )
        event = anyio.Event()

        async def _run_connection(task_status=anyio.TASK_STATUS_IGNORED):
            lease_ref = None
            tracker = _StartedTracker(task_status)
            try:
                async with anyio.from_thread.BlockingPortal() as portal:
                    self._portals[connection_id] = portal
                    async with config.lease_async(
                        selector=selector,
                        exporter_name=exporter_name,
                        lease_name=lease_name,
                        duration=duration,
                        portal=portal,
                    ) as lease:
                        lease_ref = lease
                        conn = await self._setup_connection(
                            config,
                            lease,
                            portal,
                            connection_id,
                            event,
                            tracker,
                        )
                        logger.info("Connection %s tearing down (%s)", connection_id, conn.exporter_name)
            except BaseException as exc:
                if isinstance(exc, anyio.get_cancelled_exc_class()):
                    # Never treat cancellation (e.g. shared task group shutdown)
                    # as a connection failure; let it propagate untouched so the
                    # task group can unwind normally.
                    raise
                if not tracker.called:
                    # Pre-startup: a lease-related error takes priority over the
                    # raw exception, then the original failure propagates to the
                    # connect() caller as usual.
                    _check_lease_error(lease_ref)
                    raise
                # Post-startup: isolate the failure to this connection; do not
                # cancel siblings sharing the task group.
                unwrapped = _unwrap_exception(exc)
                logger.exception("Connection %s failed", connection_id)
                self._append_event("error", f"Connection {connection_id} failed: {unwrapped}", connection_id)
                return
            finally:
                self._connections.pop(connection_id, None)
                self._portals.pop(connection_id, None)
                self._stacks.pop(connection_id, None)
                self._cleanup_events.pop(connection_id, None)

        self._cleanup_events[connection_id] = event

        if self._task_group is None:
            raise RuntimeError("ConnectionManager not started - use 'async with manager.running()'")

        try:
            conn = await self._task_group.start(_run_connection)
        except BaseException as exc:  # noqa: BLE001
            self._cleanup_events.pop(connection_id, None)
            unwrapped = _unwrap_exception(exc)
            if isinstance(unwrapped, ConnectionError):
                raise unwrapped from None
            raise ConnectionError(f"Failed to connect: {unwrapped}") from unwrapped
        return conn

    async def _setup_connection(
        self,
        config: ClientConfigV1Alpha1,
        lease,
        portal: BlockingPortal,
        connection_id: str,
        event: anyio.Event,
        task_status,
    ) -> Connection:
        """Wire up the Unix socket, client, and notification watchers for a lease."""
        notify_send, notify_recv = anyio.create_memory_object_stream[tuple[str, str, timedelta]](16)

        def _on_lease_ending(lease_obj, remaining):
            try:
                notify_send.send_nowait(
                    (
                        lease_obj.name,
                        getattr(lease_obj, "exporter_name", "unknown"),
                        remaining,
                    )
                )
            except (anyio.WouldBlock, anyio.ClosedResourceError):
                pass

        lease.lease_ending_callback = _on_lease_ending

        async with lease.serve_unix_async() as path, lease.monitor_async():
            with ExitStack() as stack:
                self._stacks[connection_id] = stack
                async with client_from_path(
                    path,
                    portal,
                    stack,
                    allow=lease.allow,
                    unsafe=lease.unsafe,
                ) as client:
                    conn = Connection(
                        id=connection_id,
                        lease_name=lease.name,
                        exporter_name=lease.exporter_name,
                        socket_path=str(path),
                        allow=lease.allow,
                        unsafe=lease.unsafe,
                        created_at=datetime.now(tz=UTC),
                        client=client,
                    )
                    self._connections[connection_id] = conn
                    logger.info(
                        "Connected %s to exporter %s (socket=%s)",
                        connection_id,
                        lease.exporter_name,
                        path,
                    )

                    async with anyio.create_task_group() as notify_tg:
                        notify_tg.start_soon(
                            self._forward_lease_notifications,
                            notify_recv,
                            connection_id,
                            event,
                        )
                        notify_tg.start_soon(
                            self._watch_lease_transfer,
                            lease,
                            conn,
                            connection_id,
                            event,
                        )
                        task_status.started(conn)
                        await event.wait()
                        notify_tg.cancel_scope.cancel()

                    await notify_send.aclose()
        return conn

    async def disconnect(self, connection_id: str) -> None:
        """Tear down a connection and clean up resources."""
        if connection_id not in self._connections:
            raise KeyError(f"No connection with id {connection_id}")
        logger.info("Disconnecting %s", connection_id)

        event = self._cleanup_events.pop(connection_id, None)
        if event:
            event.set()

        self._connections.pop(connection_id, None)
        self._portals.pop(connection_id, None)
        self._stacks.pop(connection_id, None)

    def list_connections(self) -> list[dict]:
        """Return a structured list of active connections."""
        return [
            {
                "connection_id": conn.id,
                "lease_name": conn.lease_name,
                "exporter_name": conn.exporter_name,
                "socket_path": conn.socket_path,
                "uptime_seconds": conn.uptime_seconds,
                "created_at": conn.created_at.isoformat(),
            }
            for conn in self._connections.values()
        ]

    def get_connection(self, connection_id: str) -> Connection:
        """Get a connection by ID."""
        if connection_id not in self._connections:
            raise KeyError(f"No connection with id {connection_id}")
        return self._connections[connection_id]

    def get_env(self, connection_id: str) -> dict:
        """Return environment info for direct shell/Python interaction."""
        conn = self.get_connection(connection_id)
        python_path = sys.executable
        j_path = shutil.which("j")
        venv_path = sys.prefix
        site_pkgs = sysconfig.get_paths()["purelib"]

        env_vars = {
            "JUMPSTARTER_HOST": conn.socket_path,
            "JMP_DRIVERS_ALLOW": "UNSAFE" if conn.unsafe else ",".join(conn.allow),
            "_JMP_SUPPRESS_DRIVER_WARNINGS": "1",
        }

        python_example = (
            "from jumpstarter.utils.env import env\n"
            "\n"
            "with env() as client:\n"
            "    client.power.on()\n"
            "    client.power.off()\n"
        )

        return {
            "connection_id": conn.id,
            "lease_name": conn.lease_name,
            "exporter_name": conn.exporter_name,
            "env": env_vars,
            "python_path": python_path,
            "j_path": j_path,
            "venv_path": venv_path,
            "site_packages": site_pkgs,
            "shell_example": f"JUMPSTARTER_HOST={conn.socket_path} {j_path} power on",
            "python_example": python_example,
            "note": (
                "Run shell commands or Python scripts with the env vars set "
                "(e.g. via jmp_run or the shell). The env() helper reads "
                "JUMPSTARTER_HOST from the environment automatically."
            ),
        }

    @asynccontextmanager
    async def running(self):
        """Context manager that keeps the connection manager's task group alive.

        The clients' token monitors stop first, then the connections tear down.
        """
        async with anyio.create_task_group() as tg:
            self._task_group = tg
            try:
                async with anyio.create_task_group() as token_monitors:
                    self._token_monitors = token_monitors
                    yield self
                    token_monitors.cancel_scope.cancel()
            finally:
                for event in self._cleanup_events.values():
                    event.set()
                self._cleanup_events.clear()
                self._client_configs.clear()
                self._connections.clear()
                self._portals.clear()
                self._stacks.clear()
                self._token_monitors = None
                self._task_group = None
