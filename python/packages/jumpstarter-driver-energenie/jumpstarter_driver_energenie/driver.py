
import select
import socket
import struct
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from jumpstarter_driver_power.driver import PowerInterface, PowerReading

from jumpstarter.driver import Driver, export

SOCKET_COUNT = 4

SWITCH_ON = 0x01
SWITCH_OFF = 0x02
DONT_SWITCH = 0x04

STATE_ON = 0x11
STATE_ON_NO_VOLTAGE = 0x12
STATE_OFF = 0x22
STATE_OFF_VOLTAGE = 0x21

# Protocol v2.1
V21_STATE_ON = 0x41
V21_STATE_OFF = 0x82

STATES_ON = (STATE_ON, STATE_ON_NO_VOLTAGE, V21_STATE_ON)
STATES_OFF = (STATE_OFF, STATE_OFF_VOLTAGE, V21_STATE_OFF)


def _make_key(password: str) -> bytearray:
    return bytearray(password.encode("ascii").ljust(8, b"\x20")[:8])


def _compute_auth_response(task: bytes, key: bytearray) -> bytes:
    res_lo = (
        ((task[0] ^ key[2]) * key[0]) ^ (key[6] | (key[4] << 8)) ^ task[2]
    ) & 0xFFFF
    res_hi = (
        ((task[1] ^ key[3]) * key[1]) ^ (key[7] | (key[5] << 8)) ^ task[3]
    ) & 0xFFFF
    return struct.pack("<HH", res_lo, res_hi)


def _decrypt_status(statcryp: bytes, task: bytes, key: bytearray) -> list[int]:
    status = [0] * SOCKET_COUNT
    for i in range(SOCKET_COUNT):
        status[i] = (
            (((statcryp[3 - i] - key[1]) ^ key[0]) - task[3]) ^ task[2]
        ) & 0xFF
    return status


def _encrypt_controls(ctrl: list[int], task: bytes, key: bytearray) -> bytes:
    ctrlcryp = bytearray(SOCKET_COUNT)
    for i in range(SOCKET_COUNT):
        ctrlcryp[i] = (
            (((ctrl[3 - i] ^ task[2]) + task[3]) ^ key[0]) + key[1]
        ) & 0xFF
    return bytes(ctrlcryp)


def _state_str(state: int) -> str:
    if state in STATES_ON:
        return "on"
    if state in STATES_OFF:
        return "off"
    return "unknown"


@dataclass(kw_only=True)
class EnerGenie(PowerInterface, Driver):
    """
    Driver for the EnerGenie Programmable surge protector with LAN interface.

    Uses the native pms20 protocol (the same as egctl) instead of the web
    interface, which is more reliable.

    This driver was tested on EG-PMS2-LAN device only but should be easy to
    support other devices.
    """

    host: str | None = field(default=None)
    port: int = 5000
    password: str | None = field(default="1")
    slot: int = 1

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()
        if self.slot < 1 or self.slot > 4:
            raise ValueError("Slot must be between 1 and 4")
        if self.host is None:
            raise ValueError("Host must be specified")
        if self.password is None:
            raise ValueError("Password must be specified")
        # YAML may parse an unquoted password (e.g. `password: 1`) as an int.
        self.password = str(self.password)
        self.logger.debug(f"Using Host: {self.host}, Port: {self.port}, Slot: {self.slot}")
        try:
            self._key = _make_key(self.password)
        except UnicodeEncodeError as e:
            raise ValueError("Password must contain only ASCII characters") from e

    def _recv_exactly(self, sock: socket.socket, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise RuntimeError("Connection closed by device")
            data.extend(chunk)
        return bytes(data)

    def _execute(self, controls: list[int]) -> list[int]:
        """Execute a control command and return the final socket states."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect((self.host, self.port))

            # Handshake: send 0x11 and wait for device to respond
            for _attempt in range(4):
                sock.sendall(b"\x11")
                readable, _, _ = select.select([sock], [], [], 0.125)
                if readable:
                    break
            else:
                raise RuntimeError(f"Device {self.host}:{self.port} did not respond")

            # Read the 4-byte challenge. If more than one 0x11 was sent above,
            # the device may have queued a challenge per byte; it validates
            # against the most recent one, so drain any extras and keep the
            # last *complete* 4-byte challenge. A partially received trailing
            # frame is discarded rather than mixed into the task.
            buffered = bytearray(self._recv_exactly(sock, 4))
            while select.select([sock], [], [], 0.0)[0]:
                extra = sock.recv(64)
                if not extra:
                    break
                buffered.extend(extra)
            last_complete = (len(buffered) // 4) * 4
            task = bytes(buffered[last_complete - 4:last_complete])

            # Compute and send auth response
            response = _compute_auth_response(task, self._key)
            sock.sendall(response)

            # Wait for auth confirmation (4s timeout)
            readable, _, _ = select.select([sock], [], [], 4.0)
            if not readable:
                raise RuntimeError("Authorization failed — check password")

            # Read initial status. A wrong password still elicits 4 bytes
            # rather than silence, but they decrypt to garbage; if none of the
            # sockets report a recognized state, treat it as an auth failure
            # so the operator gets the real cause.
            statcryp = self._recv_exactly(sock, 4)
            initial_status = _decrypt_status(statcryp, task, self._key)
            if not any(s in STATES_ON or s in STATES_OFF for s in initial_status):
                raise RuntimeError("Authorization failed — check password")

            # Send controls
            ctrlcryp = _encrypt_controls(controls, task, self._key)
            sock.sendall(ctrlcryp)

            # Read final status
            statcryp = self._recv_exactly(sock, 4)
            final_status = _decrypt_status(statcryp, task, self._key)

            # Close session cleanly to avoid 4s device-side timeout
            sock.sendall(b"\x11")

            return final_status

    def _build_controls(self, action: int) -> list[int]:
        controls = [DONT_SWITCH] * SOCKET_COUNT
        controls[self.slot - 1] = action
        return controls

    @export
    def on(self) -> None:
        status = self._execute(self._build_controls(SWITCH_ON))
        state = status[self.slot - 1]
        if state not in STATES_ON:
            raise RuntimeError(
                f"Switch {self.slot} did not turn on (state: 0x{state:02x})"
            )
        self.logger.info(f"Switch {self.slot} turned on")

    @export
    def off(self) -> None:
        status = self._execute(self._build_controls(SWITCH_OFF))
        state = status[self.slot - 1]
        if state not in STATES_OFF:
            raise RuntimeError(
                f"Switch {self.slot} did not turn off (state: 0x{state:02x})"
            )
        self.logger.info(f"Switch {self.slot} turned off")

    @export
    def status(self) -> str:
        status = self._execute([DONT_SWITCH] * SOCKET_COUNT)
        return _state_str(status[self.slot - 1])

    @export
    def read(self) -> AsyncGenerator[PowerReading, None]:
        raise NotImplementedError
