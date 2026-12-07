"""Lease-local identity and session references; resource lifetime belongs to its owner."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jumpstarter.config.env import JMP_DRIVERS_ALLOW, JUMPSTARTER_HOST
from jumpstarter.exporter.fsm.input import LeaseKey

if TYPE_CHECKING:
    from jumpstarter.exporter.session import Session


@dataclass
class LeaseContext:
    """Live lease references, without lifecycle request flags."""

    key: LeaseKey
    """The admitted assignment's identity, shared by its states and resource bookkeeping."""
    session: "Session | None" = None
    socket_path: str = ""
    hook_socket_path: str = ""  # Separate socket for hook j commands to avoid SSL corruption
    client_name: str = ""

    def session_env(self) -> dict[str, str]:
        """Environment variables that let a local process use `j` against this lease's session.

        Uses the dedicated hook socket when there is one, falling back to the main socket.
        """
        return {
            JUMPSTARTER_HOST: str(self.hook_socket_path or self.socket_path),
            JMP_DRIVERS_ALLOW: "UNSAFE",  # Allow all drivers for local access
            "LEASE_NAME": self.key.name,
            "CLIENT_NAME": self.client_name,
        }
