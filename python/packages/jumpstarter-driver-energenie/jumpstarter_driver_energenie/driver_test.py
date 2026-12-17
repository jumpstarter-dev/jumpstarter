import socket
import threading

import pytest

from .driver import (
    SOCKET_COUNT,
    STATE_OFF,
    STATE_ON,
    SWITCH_OFF,
    SWITCH_ON,
    V21_STATE_OFF,
    V21_STATE_ON,
    EnerGenie,
    _compute_auth_response,
    _decrypt_status,
    _encrypt_controls,
    _make_key,
)
from jumpstarter.common.utils import serve

TASK = bytes([0x01, 0x02, 0x03, 0x04])
PASSWORD = "1"
KEY = _make_key(PASSWORD)


def _encrypt_status(states: list[int], task: bytes, key: bytearray) -> bytes:
    """Encrypt status bytes the same way the device would (inverse of _decrypt_status)."""
    return _encrypt_controls(states, task, key)


def test_compute_auth_response_known_answer():
    """Lock the auth algorithm against a value computed by hand from the pms20
    spec, so a refactor of the crypto cannot silently change the wire format.
    The protocol round-trip tests below reuse the driver's own crypto on both
    ends, so they cannot catch such a regression on their own.
    """
    assert _compute_auth_response(TASK, KEY) == bytes([0x72, 0x26, 0x64, 0x24])


def test_decrypt_status_hardware_known_answer():
    """Decrypt a frame captured from a real EG-PMS2-LAN (v2.1, password "1"):
    slot 1 ON, slots 2-4 OFF. Unlike the round-trip tests, this (task, statcryp)
    pair comes from hardware, so it independently confirms the decrypt math,
    the byte ordering, and that V21_STATE_ON/OFF are the real wire values.
    """
    task = bytes.fromhex("2150902e")
    statcryp = bytes.fromhex("919191ee")
    key = _make_key("1")
    assert _decrypt_status(statcryp, task, key) == [
        V21_STATE_ON,
        V21_STATE_OFF,
        V21_STATE_OFF,
        V21_STATE_OFF,
    ]


class MockEnerGenieDevice:
    """A mock EnerGenie PMS device that speaks the native pms20 protocol."""

    def __init__(self, state_on=STATE_ON, state_off=STATE_OFF, initial_status=None):
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(4)
        self.host, self.port = self._server.getsockname()
        self._state_on = state_on
        self._state_off = state_off
        # Override the initial status the device reports (e.g. unrecognized
        # state bytes, as seen when the client decrypts with a wrong key).
        self._states = list(initial_status) if initial_status else [state_off] * SOCKET_COUNT
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self):
        self._server.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            # Read handshake byte
            data = conn.recv(1)
            if data != b"\x11":
                return

            # Send challenge
            conn.sendall(TASK)

            # Read and verify auth response
            auth = conn.recv(4)
            expected = _compute_auth_response(TASK, KEY)
            if auth != expected:
                return

            # Send initial status
            conn.sendall(_encrypt_status(self._states, TASK, KEY))

            # Read controls and apply them (client may disconnect early)
            ctrlcryp = conn.recv(4)
            if len(ctrlcryp) < 4:
                return
            controls = _decrypt_status(ctrlcryp, TASK, KEY)
            for i in range(SOCKET_COUNT):
                if controls[i] == SWITCH_ON:
                    self._states[i] = self._state_on
                elif controls[i] == SWITCH_OFF:
                    self._states[i] = self._state_off

            # Send final status
            conn.sendall(_encrypt_status(self._states, TASK, KEY))

            # Read close byte
            conn.recv(1)
        finally:
            conn.close()


# NOTE: the mock is seeded with the same V21_STATE_* constants the driver
# checks against, so this only proves the driver handles those values
# consistently. That 0x41/0x82 are the real v2.1 wire values is pinned
# separately by test_decrypt_status_hardware_known_answer (captured from a
# real EG-PMS2-LAN).
@pytest.mark.parametrize(
    "state_on,state_off",
    [
        (STATE_ON, STATE_OFF),
        (V21_STATE_ON, V21_STATE_OFF),
    ],
    ids=["pms20", "pms21"],
)
def test_drivers_energenie(state_on, state_off):
    device = MockEnerGenieDevice(state_on=state_on, state_off=state_off)
    device.start()
    try:
        instance = EnerGenie(host=device.host, port=device.port)

        with serve(instance) as client:
            client.on()
            assert client.status() == "on"
            client.off()
            assert client.status() == "off"
    finally:
        device.stop()


def test_drivers_energenie_unrecognized_status():
    # A wrong password makes the status decrypt to unrecognized bytes rather
    # than the device going silent. The driver should surface this as an auth
    # failure, not a misleading "did not turn on/off" error. Modelled here as
    # the device reporting all-zero (invalid) states.
    device = MockEnerGenieDevice(initial_status=[0x00] * SOCKET_COUNT)
    device.start()
    try:
        instance = EnerGenie(host=device.host, port=device.port)

        with serve(instance) as client, pytest.raises(Exception, match="[Aa]uthorization failed"):
            client.on()
    finally:
        device.stop()
