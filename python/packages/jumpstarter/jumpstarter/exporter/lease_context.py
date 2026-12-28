"""LeaseScope: Context manager for lease-related resources.

This module provides a clean abstraction for managing the lifecycle of resources
associated with a lease, including the session, socket path, and synchronization events.
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import grpc
from anyio import Event

from jumpstarter.common import ExporterStatus
from jumpstarter.config.env import JMP_DRIVERS_ALLOW, JUMPSTARTER_HOST

if TYPE_CHECKING:
    from jumpstarter.exporter.session import Session

logger = logging.getLogger(__name__)


@dataclass
class LeaseContext:
    """Encapsulates all resources associated with an active lease.

    This class bundles together the session, socket path, synchronization event,
    and lease identity information that are needed throughout the lease lifecycle.
    By grouping these resources, we make their relationships and lifecycles explicit.

    Attributes:
        lease_name: Name of the current lease assigned by the controller
        session: The Session object managing the device and gRPC services (set in handle_lease)
        socket_path: Unix socket path where the session is serving (set in handle_lease)
        hook_socket_path: Separate Unix socket for hook j commands to avoid SSL frame corruption
        before_lease_hook: Event that signals when before-lease hook completes
        end_session_requested: Event that signals when client requests end session (to run afterLease hook)
        after_lease_hook_started: Event that signals when afterLease hook has started (prevents double execution)
        after_lease_hook_done: Event that signals when afterLease hook has completed
        lease_ended: Event that signals when the lease has ended (from controller status update)
        client_name: Name of the client currently holding the lease (empty if unleased)
        current_status: Current exporter status (stored here for access before session is created)
        status_message: Message describing the current status
    """

    lease_name: str
    before_lease_hook: Event
    end_session_requested: Event = field(default_factory=Event)
    after_lease_hook_started: Event = field(default_factory=Event)
    after_lease_hook_done: Event = field(default_factory=Event)
    lease_ended: Event = field(default_factory=Event)  # Signals lease has ended (from controller)
    session: "Session | None" = None
    socket_path: str = ""
    hook_socket_path: str = ""  # Separate socket for hook j commands to avoid SSL corruption
    client_name: str = field(default="")
    current_status: ExporterStatus = field(default=ExporterStatus.AVAILABLE)
    status_message: str = field(default="")
    skip_after_lease_hook: bool = False
    # Clients with access in the latest status, and the version of the lease it describes
    _with_access: Collection[str] = field(default=(), init=False, repr=False)
    _lease_version: int = field(default=0, init=False, repr=False)
    # Open client connections: the client each router call is for, and the lease version that gave it access
    _connections: dict[grpc.aio.StreamStreamCall, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self):
        """Validate that required resources are present."""
        assert self.before_lease_hook is not None, "LeaseScope requires a before_lease_hook event"
        assert self.lease_name, "LeaseScope requires a non-empty lease_name"

    def is_ready(self) -> bool:
        """Check if the lease scope has been fully initialized with session and socket.

        Note: This checks for resource initialization (session/socket), not lease activity.
        Use is_active() to check if the lease itself is active.
        """
        return self.session is not None and self.socket_path != ""

    def is_active(self) -> bool:
        """Check if this lease is active (has a non-empty lease name)."""
        return bool(self.lease_name)

    def has_client(self) -> bool:
        """Check if a client is currently holding the lease."""
        return bool(self.client_name)

    def update_client(self, client_name: str):
        """Update the client name for this lease."""
        self.client_name = client_name

    def clear_client(self):
        """Clear the client name when the lease is no longer held."""
        self.client_name = ""

    def update_access(self, clients_with_access: Collection[str], lease_version: int) -> None:
        """Take the clients with access at `lease_version`, and close the connections of those that lost it."""
        self._with_access = clients_with_access
        self._lease_version = lease_version
        self._close_connections_without_access()

    def add_client_connection(self, client_name: str, lease_version: int, call: grpc.aio.StreamStreamCall) -> None:
        """Track a client connection until its router call ends, closing it if the client has lost access."""
        self._connections[call] = (client_name, lease_version)
        call.add_done_callback(self._forget_connection)
        # The client may have lost access while the connection was being set up
        self._close_connections_without_access()

    def _forget_connection(self, call: grpc.aio.StreamStreamCall) -> None:
        del self._connections[call]

    def _close_connections_without_access(self) -> None:
        # Cancelling a call runs its done callback, which removes it from _connections
        for call, (client_name, lease_version) in list(self._connections.items()):
            # Access given after the latest status is not listed in it yet. Controllers
            # that predate client_name leave it empty, so whose access to check is unknown.
            if client_name and lease_version < self._lease_version and client_name not in self._with_access:
                logger.info("Closing a connection of %s, which lost access to lease %s", client_name, self.lease_name)
                call.cancel()

    def session_env(self) -> dict[str, str]:
        """Environment variables that let a local process use `j` against this lease's session.

        Uses the dedicated hook socket when there is one, falling back to the main socket.
        """
        return {
            JUMPSTARTER_HOST: str(self.hook_socket_path or self.socket_path),
            JMP_DRIVERS_ALLOW: "UNSAFE",  # Allow all drivers for local access
            "LEASE_NAME": self.lease_name,
            "CLIENT_NAME": self.client_name,
        }

    def update_status(self, status: ExporterStatus, message: str = ""):
        """Update the current status in the lease context.

        This stores the status in the LeaseContext so it's available even before
        the session is created, fixing the race condition where GetStatus is called
        before the session can be updated.
        """
        self.current_status = status
        self.status_message = message
        # Also update session if it exists
        if self.session:
            self.session.update_status(status, message)

    def drivers_ready(self) -> bool:
        """Check if drivers are ready for use (beforeLease hook completed).

        Returns True if the beforeLease hook has completed and drivers can be accessed.
        Used by Session to gate driver calls during hook execution.
        """
        return self.before_lease_hook.is_set()

    async def wait_for_drivers(self) -> None:
        """Wait for drivers to be ready (beforeLease hook to complete).

        This method blocks until the beforeLease hook completes, allowing
        clients to connect early but wait for driver access.
        """
        await self.before_lease_hook.wait()
