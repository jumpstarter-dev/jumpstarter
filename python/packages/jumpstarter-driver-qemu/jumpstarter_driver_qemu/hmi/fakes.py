"""A fake of QEMU's VNC server, for the tests: an RFB 3.8 server on a unix socket, in threads.

:class:`FakeVncServer` does what QEMU's does for one display, as far as the HMI uses it: the handshake (security type
None unless told otherwise), a framebuffer of a given size that is sent whole to a full update request and, to an
incremental one, as the rectangle that changed since the last update, once something has; DesktopSize when the test
resizes it; the QEMU Extended Key Event and LED State announcements (or not). It records every pointer and key message
its clients send, takes any number of clients, one after the other or at once, and can be closed, which is QEMU
exiting.

:func:`hmi_events` turns what was recorded back into the events of the HMI interface, in the shape the conformance
suite reads.
"""

from __future__ import annotations

import contextlib
import shutil
import socket
import struct
import tempfile
import threading
from pathlib import Path
from typing import Self

from jumpstarter_driver_hmi.common import BUTTON_AUXILIARY, BUTTON_PRIMARY, BUTTON_SECONDARY

from . import rfb
from .keys import KEYS
from .source import WHEEL_STEP_PX

_WHEEL = rfb.BUTTON_WHEEL_UP | rfb.BUTTON_WHEEL_DOWN | rfb.BUTTON_WHEEL_LEFT | rfb.BUTTON_WHEEL_RIGHT
_BUTTONS = rfb.BUTTON_LEFT | rfb.BUTTON_MIDDLE | rfb.BUTTON_RIGHT


class _Client:
    """One connection: whether an update request is waiting, and what changed since the last update it was sent."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.requested = False
        self.dirty: tuple[int, int, int, int] | None = None  # x0, y0, x1, y1
        self.resized = False
        self.encodings: tuple[int, ...] = ()

    def read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data


class FakeVncServer:
    """A VNC server with one display. See the module documentation."""

    def __init__(
        self,
        width: int = 64,
        height: int = 48,
        *,
        ext_key: bool = True,
        leds: int | None = 0,
        animate: bool = False,
        security: tuple[int, ...] = (rfb.SECURITY_NONE,),
        banner: bytes = rfb.VERSION,
        name: str = "QEMU (fake)",
    ) -> None:
        """Listen on a unix socket in a short temporary directory.

        Args:
            width: The display's width.
            height: The display's height.
            ext_key: Announce the QEMU Extended Key Event to a client that asks for it.
            leds: The LED state to announce to a client that asks for it (``None``: never announced).
            animate: Change a pixel every few milliseconds, as a guest whose screen is never still.
            security: The security types offered (none at all: the connection is refused with a reason).
            banner: The protocol version the server says.
            name: The desktop's name.
        """
        self.width, self.height = width, height
        self.ext_key = ext_key
        self.leds = leds
        self.security = security
        self.banner = banner
        self.name = name
        #: what the clients sent, in order: ``("pointer", mask, x, y)``, ``("key", keysym, down)`` and
        #: ``("ext_key", keysym, keycode, down)``
        self.events: list[tuple] = []
        #: the ``shared`` flag of every ClientInit, and how many update requests were full and incremental
        self.shared: list[int] = []
        self.requests = {"full": 0, "incremental": 0}
        self.connections = 0
        self._pixels = bytearray(width * height * rfb.BYTES_PER_PIXEL)
        self._lock = threading.RLock()
        self._clients: list[_Client] = []
        self._closed = threading.Event()
        # a unix socket's path is short (104 bytes on macOS): pytest's tmp_path is often too long for one
        self._dir = tempfile.mkdtemp(prefix="jq", dir="/tmp")
        self.path = str(Path(self._dir) / "vnc")
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(self.path)
        self._listener.listen(8)
        threading.Thread(target=self._accept, name="fake-vnc-accept", daemon=True).start()
        if animate:
            threading.Thread(target=self._animate, name="fake-vnc-animate", daemon=True).start()

    def __enter__(self) -> Self:
        """The server, listening."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close it."""
        self.close()

    # -- what a test does to it ----------------------------------------------------------------------------------------

    @property
    def size(self) -> tuple[int, int]:
        """``(width, height)`` of the display."""
        return self.width, self.height

    @property
    def clients(self) -> int:
        """How many clients are connected."""
        with self._lock:
            return len(self._clients)

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        """The ``(red, green, blue)`` of one pixel."""
        with self._lock:
            at = (y * self.width + x) * rfb.BYTES_PER_PIXEL
            blue, green, red = self._pixels[at : at + 3]
            return red, green, blue

    def fill(
        self, rgb: tuple[int, int, int], x: int = 0, y: int = 0, w: int | None = None, h: int | None = None
    ) -> None:
        """Paint a rectangle (the whole display by default) and send it to the clients that asked for updates."""
        with self._lock:
            w = self.width - x if w is None else w
            h = self.height - y if h is None else h
            pixel = bytes((rgb[2], rgb[1], rgb[0], 0))
            for row in range(y, y + h):
                at = (row * self.width + x) * rfb.BYTES_PER_PIXEL
                self._pixels[at : at + w * rfb.BYTES_PER_PIXEL] = pixel * w
            for client in list(self._clients):
                x0, y0, x1, y1 = client.dirty or (x, y, x + w, y + h)
                client.dirty = (min(x0, x), min(y0, y), max(x1, x + w), max(y1, y + h))
                self._flush(client)

    def resize(self, width: int, height: int) -> None:
        """Give the display a new size: every client is told (DesktopSize) and is owed the whole picture."""
        with self._lock:
            self.width, self.height = width, height
            self._pixels = bytearray(width * height * rfb.BYTES_PER_PIXEL)
            for client in list(self._clients):
                client.resized = True
                client.dirty = (0, 0, width, height)
                self._send(client, struct.pack(">BxHHHHHi", 0, 1, 0, 0, width, height, rfb.ENCODING_DESKTOP_SIZE))

    def set_leds(self, leds: int) -> None:
        """Change the guest's lock LEDs and tell the clients that asked."""
        with self._lock:
            self.leds = leds
            for client in list(self._clients):
                self._send_leds(client)

    def send(self, data: bytes) -> None:
        """Send raw bytes to every client (a message the tests make by hand)."""
        with self._lock:
            for client in list(self._clients):
                self._send(client, data)

    def close(self) -> None:
        """QEMU exits: every connection is closed and the socket is gone. Idempotent."""
        if self._closed.is_set():
            return
        self._closed.set()
        with contextlib.suppress(OSError):
            self._listener.close()
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            with contextlib.suppress(OSError):
                client.sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                client.sock.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    # -- the server ----------------------------------------------------------------------------------------------------

    def _animate(self) -> None:
        tick = 0
        while not self._closed.wait(0.004):
            tick += 1
            with self._lock:
                self.fill((tick % 256, (tick // 256) % 256, 128), tick % self.width, 0, 1, 1)

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(sock,), name="fake-vnc-client", daemon=True).start()

    def _send(self, client: _Client, data: bytes) -> None:
        try:
            client.sock.sendall(data)
        except OSError:
            if client in self._clients:
                self._clients.remove(client)

    def _send_leds(self, client: _Client) -> None:
        if self.leds is not None and rfb.ENCODING_LED_STATE in client.encodings:
            self._send(client, struct.pack(">BxHHHHHiB", 0, 1, 0, 0, 1, 1, rfb.ENCODING_LED_STATE, self.leds))

    def _flush(self, client: _Client) -> None:
        """Send ``client`` what changed, if it asked for an update and something did (lock held)."""
        if not client.requested or client.dirty is None or client.resized:
            return
        x0, y0, x1, y1 = client.dirty
        x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, self.width), min(y1, self.height)
        client.requested, client.dirty = False, None
        row = (x1 - x0) * rfb.BYTES_PER_PIXEL
        starts = ((y * self.width + x0) * rfb.BYTES_PER_PIXEL for y in range(y0, y1))
        pixels = b"".join(bytes(self._pixels[start : start + row]) for start in starts)
        header = struct.pack(">BxHHHHHi", 0, 1, x0, y0, x1 - x0, y1 - y0, rfb.ENCODING_RAW)
        self._send(client, header + pixels)

    def _handshake(self, client: _Client) -> bool:
        sock = client.sock
        sock.sendall(self.banner)
        client.read(12)
        if not self.security:
            reason = b"too many authentication failures"
            sock.sendall(b"\x00" + struct.pack(">I", len(reason)) + reason)
            return False
        sock.sendall(bytes([len(self.security), *self.security]))
        if client.read(1)[0] != rfb.SECURITY_NONE:
            return False
        sock.sendall(struct.pack(">I", 0))
        self.shared.append(client.read(1)[0])
        name = self.name.encode()
        with self._lock:
            init = struct.pack(">HH", self.width, self.height)
        # the server's own format: 32 bits, depth 24, little-endian true colour, red 16, green 8, blue 0
        init += struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        sock.sendall(init + struct.pack(">I", len(name)) + name)
        return True

    def _serve(self, sock: socket.socket) -> None:
        client = _Client(sock)
        try:
            if not self._handshake(client):
                return
            with self._lock:
                self._clients.append(client)
            while True:
                self._message(client)
        except (OSError, EOFError, struct.error):
            pass
        finally:
            with self._lock:
                if client in self._clients:
                    self._clients.remove(client)
            with contextlib.suppress(OSError):
                sock.close()

    def _message(self, client: _Client) -> None:
        kind = client.read(1)[0]
        if kind == 0:  # SetPixelFormat
            client.read(19)
        elif kind == 2:  # SetEncodings
            (count,) = struct.unpack(">xH", client.read(3))
            client.encodings = struct.unpack(f">{count}i", client.read(4 * count))
            with self._lock:
                if self.ext_key and rfb.ENCODING_EXT_KEY_EVENT in client.encodings:
                    self._send(client, struct.pack(">BxHHHHHi", 0, 1, 0, 0, 0, 0, rfb.ENCODING_EXT_KEY_EVENT))
                self._send_leds(client)
        elif kind == 3:  # FramebufferUpdateRequest
            incremental, *_ = struct.unpack(">BHHHH", client.read(9))
            with self._lock:
                self.requests["incremental" if incremental else "full"] += 1
                client.requested = True
                if not incremental:
                    client.resized = False
                    client.dirty = (0, 0, self.width, self.height)
                self._flush(client)
        elif kind == 4:  # KeyEvent
            down, keysym = struct.unpack(">BxxI", client.read(7))
            with self._lock:
                self.events.append(("key", keysym, bool(down)))
        elif kind == 5:  # PointerEvent
            with self._lock:
                self.events.append(("pointer", *struct.unpack(">BHH", client.read(5))))
        elif kind == 6:  # ClientCutText
            (length,) = struct.unpack(">3xI", client.read(7))
            client.read(length)
        elif kind == 255:  # QEMU Extended Key Event
            _, down, keysym, keycode = struct.unpack(">BHII", client.read(11))
            with self._lock:
                self.events.append(("ext_key", keysym, keycode, bool(down)))
        else:
            raise EOFError


_CODE_OF_QNUM = {key.qnum: code for code, key in KEYS.items()}
# the 105th key gives < and > in QEMU's en-us layout, as Shift with , and . do: those keysyms are read as the US keys
_CODE_OF_KEYSYM = {
    **{key.keysym: code for code, key in KEYS.items()},
    **{key.shifted: code for code, key in KEYS.items() if key.shifted is not None and code != "IntlBackslash"},
}


def hmi_events(server: FakeVncServer) -> list[tuple]:
    """What the server's clients sent, as events of the HMI interface in the conformance suite's shape:
    ``("pointer", type, "mouse", x, y, 0, buttons, dx, dy, size)`` (``down`` when the first button goes down, ``up``
    when the last is let go, ``move`` otherwise, ``wheel`` for a click of a wheel button) and
    ``("keyboard", code, down)``.
    """
    events: list[tuple] = []
    held = 0
    size = server.size
    for event in list(server.events):
        if event[0] == "ext_key":
            events.append(("keyboard", _CODE_OF_QNUM[event[2]], event[3]))
        elif event[0] == "key":
            events.append(("keyboard", _CODE_OF_KEYSYM[event[1]], event[2]))
        else:
            _, mask, x, y = event
            pressed = mask & _BUTTONS
            buttons = (
                (BUTTON_PRIMARY if pressed & rfb.BUTTON_LEFT else 0)
                | (BUTTON_AUXILIARY if pressed & rfb.BUTTON_MIDDLE else 0)
                | (BUTTON_SECONDARY if pressed & rfb.BUTTON_RIGHT else 0)
            )
            if mask & _WHEEL:
                dx = WHEEL_STEP_PX * (bool(mask & rfb.BUTTON_WHEEL_RIGHT) - bool(mask & rfb.BUTTON_WHEEL_LEFT))
                dy = WHEEL_STEP_PX * (bool(mask & rfb.BUTTON_WHEEL_DOWN) - bool(mask & rfb.BUTTON_WHEEL_UP))
                events.append(("pointer", "wheel", "mouse", x, y, 0, buttons, dx, dy, size))
                continue
            kind = "down" if pressed and not held else "up" if held and not pressed else "move"
            events.append(("pointer", kind, "mouse", x, y, 0, buttons, 0.0, 0.0, size))
            held = pressed
    return events
