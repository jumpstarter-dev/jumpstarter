"""``QemuVncSource``: a QEMU machine's display and input as an HMI source, through QEMU's own VNC server.

**The picture.** The source is an RFB client (:mod:`~jumpstarter_driver_qemu.hmi.rfb`) of the unix socket QEMU's VNC
server listens on, the same display the machine's ``vnc`` child exports. The server sends what changed when it
changed, so nothing is polled, and nothing is written to a file that both the exporter and QEMU would have to see.
QEMU has no encoder, so the exporter encodes: the source keeps the framebuffer, and after a change it makes one JPEG
of it (Pillow) and publishes it as the HMI's **MJPEG** codec, at most ``max_fps`` times a second. The next update is
asked for only once a picture is published, so the server sends no more than is shown. A still screen sends nothing.

**Input.** Pointer and key events go back on the same connection, and QEMU hands them to the guest's input devices
(which the machine must have: see ``hid`` of :class:`~jumpstarter_driver_qemu.hmi.driver.QemuHmi`).
:class:`QemuInputSink` takes a mouse (absolute, three buttons, a wheel), the keys of
:data:`~jumpstarter_driver_qemu.hmi.keys.KEYS` and text in the US layout. Keys are sent by scancode (the QEMU
Extended Key Event) once the server has announced that it takes them, and by keysym until then. Every method only
enqueues on a :class:`~jumpstarter_driver_hmi.proc.writer.CommandWriter`.

**One connection, one capture.** ``start`` connects and ``stop`` closes; when QEMU exits (the machine is powered
off), the reader ends the capture and says why. Each capture has its own input sink.
"""

from __future__ import annotations

import contextlib
import io
import logging
import select
import socket
import struct
import threading
import time
from collections.abc import Callable
from typing import Any

from jumpstarter_driver_hmi.common import (
    BUTTON_AUXILIARY,
    BUTTON_PRIMARY,
    BUTTON_SECONDARY,
    DEFAULT_CODEC,
    Capabilities,
    CodecLine,
    InputError,
    KeyboardCaps,
    PointerCaps,
    PointerEvent,
)
from jumpstarter_driver_hmi.hub.quality import Rung
from jumpstarter_driver_hmi.proc.writer import CommandWriter
from jumpstarter_driver_hmi.source import HmiSource, HubSink, InputSink
from PIL import Image

from . import rfb
from .keys import CODES, KEYPAD_NUMERIC, KEYS, TEXT

log = logging.getLogger(__name__)

#: The one codec: QEMU has no encoder, and a JPEG needs none that is not already in Pillow.
CODECS = ("mjpeg",)
#: Pixels of ``deltaY`` (or ``deltaX``) to one click of the wheel: what a browser reports for one notch of a mouse.
WHEEL_STEP_PX = 120.0
#: Most clicks one wheel event may make.
MAX_WHEEL_CLICKS = 20
#: Seconds given to QEMU for each key event of a text. QEMU spaces the key events of a VNC client 10 ms apart
#: (``key-delay-ms``) from a queue that drops what does not fit, so a long text is sent no faster than it is typed.
KEY_PACE_S = 0.012
#: The longest a write to the socket waits while QEMU does not read.
_SEND_TIMEOUT_S = 5.0

_POINTER = PointerCaps.mouse(buttons=True, wheel=True, relative=False)
_KEYBOARD = KeyboardCaps(codes=CODES, text=True, layout="us")
_SHIFTS = ("ShiftLeft", "ShiftRight")
#: The two kinds of command on the input queue: bytes to write as they are, and a text (the characters' key events,
#: each with its length in front) to write at the pace QEMU types.
_PLAIN = b"P"
_PACED = b"T"


def rfb_buttons(buttons: int) -> int:
    """The RFB button mask of a ``PointerEvent.buttons``: primary, auxiliary and secondary are left, middle and right;
    back, forward and the eraser have no button in RFB and are left out.
    """
    mask = 0
    if buttons & BUTTON_PRIMARY:
        mask |= rfb.BUTTON_LEFT
    if buttons & BUTTON_AUXILIARY:
        mask |= rfb.BUTTON_MIDDLE
    if buttons & BUTTON_SECONDARY:
        mask |= rfb.BUTTON_RIGHT
    return mask


class _Connection:
    """One connection to the VNC server: the socket, and a lock so that the reader's update requests and the input
    writer's events are never interleaved.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        #: the server announced that it takes extended key events
        self.ext_key = False
        #: the lock LEDs of the guest's keyboard, as the server last said
        self.leds = 0
        #: why the connection was given up, when it was not closed by ``stop``
        self.failure: str | None = None

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` was called."""
        return self._closed.is_set()

    def read(self, count: int) -> bytes:
        """Exactly ``count`` bytes (``EOFError`` when the server closed, ``OSError`` when the socket is gone)."""
        data = bytearray(count)
        view = memoryview(data)
        got = 0
        while got < count:
            received = self.sock.recv_into(view[got:], count - got)
            if not received:
                raise EOFError("the VNC server closed the connection")
            got += received
        return bytes(data)

    def send(self, data: bytes) -> None:
        """Write all of ``data`` (``OSError`` when the socket is gone or QEMU does not read for too long)."""
        with self._send_lock:
            self.sock.sendall(data)

    def wait(self, seconds: float) -> bool:
        """Sleep, unless the connection is closed first (``True``)."""
        return self._closed.wait(seconds)

    def fail(self, reason: str) -> None:
        """Give the connection up for ``reason``: the reader ends the capture with it."""
        if not self._closed.is_set():
            self.failure = reason
        self.close()

    def close(self) -> None:
        """Shut the socket down, which wakes whoever reads or writes it, and close it. Idempotent."""
        if self._closed.is_set():
            return
        self._closed.set()
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self.sock.close()


class QemuInputSink(InputSink):
    """Mouse, keyboard and text into a QEMU machine, as RFB events on the capture's connection.

    The sink is one capture's: when the capture ends its writer is closed, and every method refuses.
    """

    def __init__(self, connection: _Connection) -> None:
        """Start the writer thread of ``connection``."""
        self._connection = connection
        self._writer = CommandWriter(
            self._write,
            name="qemu-hmi-input",
            # a write that failed may have stopped inside a message: nothing after it can be understood
            on_failure=lambda _: connection.fail("QEMU stopped reading its VNC connection"),
        )
        self._mask = 0
        self._at = (0, 0)
        self._gesture = 0
        self._wheel = [0.0, 0.0]
        #: the keys that are down, in the order they went down
        self._keys: dict[str, None] = {}

    # -- the writer thread ---------------------------------------------------------------------------------------------

    def _write(self, command: bytes) -> None:
        kind, body = command[:1], command[1:]
        if kind == _PLAIN:
            self._connection.send(body)
            return
        offset = 0
        while offset < len(body):  # one character of a text at a time, no faster than QEMU types
            events, length = struct.unpack_from(">BH", body, offset)
            offset += 3
            self._connection.send(body[offset : offset + length])
            offset += length
            if self._connection.wait(events * KEY_PACE_S):
                raise OSError("the connection was closed")

    def close(self, deadline_s: float) -> None:
        """Stop taking input and give the writer ``deadline_s`` seconds to write what is queued."""
        self._writer.close(deadline_s)

    def stats(self) -> dict[str, int]:
        """What the input queue did (see ``CommandWriter.stats``)."""
        return self._writer.stats()

    # -- the pointer ---------------------------------------------------------------------------------------------------

    def pointer(self, event: PointerEvent, size: tuple[int, int]) -> None:
        """A mouse event: a position with the buttons that are down, or a turn of the wheel."""
        if event.kind != "mouse" or event.x is None or event.y is None:
            raise InputError("this HMI takes a mouse at a position")
        x, y = round(event.x), round(event.y)
        if event.type == "wheel":
            self._turn(event, x, y)
            return
        mask = 0 if event.type == "up" else rfb_buttons(event.buttons or 0)
        moved_only = event.type == "move" and mask == self._mask
        if not moved_only:
            self._gesture += 1  # a move is only made redundant by a later move of the same press
        self._writer.send(
            _PLAIN + rfb.pointer_event(mask, x, y), coalesce=f"move:{self._gesture}" if moved_only else None
        )
        self._mask, self._at = mask, (x, y)

    def _turn(self, event: PointerEvent, x: int, y: int) -> None:
        """The wheel: one press and release of a wheel button for each ``WHEEL_STEP_PX`` turned; what is left over is
        kept for the next event.
        """
        clicks = b""
        for axis, delta, negative, positive in (
            (0, event.dx, rfb.BUTTON_WHEEL_LEFT, rfb.BUTTON_WHEEL_RIGHT),
            (1, event.dy, rfb.BUTTON_WHEEL_UP, rfb.BUTTON_WHEEL_DOWN),
        ):
            total = self._wheel[axis] + delta
            count = int(total / WHEEL_STEP_PX)
            self._wheel[axis] = total - count * WHEEL_STEP_PX
            button = positive if count > 0 else negative
            for _ in range(min(abs(count), MAX_WHEEL_CLICKS)):
                clicks += rfb.pointer_event(self._mask | button, x, y) + rfb.pointer_event(self._mask, x, y)
        if clicks:
            self._gesture += 1
            self._writer.send(_PLAIN + clicks)
            self._at = (x, y)

    # -- the keyboard --------------------------------------------------------------------------------------------------

    def _key_event(self, code: str, down: bool, shift: bool) -> bytes:
        """The message for one key. By scancode when the server takes it: the keysym is then only what QEMU keeps the
        lock keys in step with, so it is left out, except for a digit of the keypad while Num Lock is lit. By keysym
        otherwise: the one the key gives with the Shift and Caps Lock the guest has now.
        """
        key = KEYS[code]
        connection = self._connection
        if connection.ext_key:
            numeric = code in KEYPAD_NUMERIC and bool(connection.leds & rfb.LED_NUM_LOCK)
            return rfb.ext_key_event(key.keysym if numeric else 0, key.qnum, down)
        if code.startswith("Key"):  # Caps Lock turns a letter's case around, and nothing else
            shift ^= bool(connection.leds & rfb.LED_CAPS_LOCK)
        return rfb.key_event(key.sym(shift), down)

    def keyboard(self, code: str, down: bool) -> None:
        """One key going down or up."""
        if code not in KEYS:
            raise InputError(f"this HMI does not take the key {code}")
        shift = any(name in self._keys for name in _SHIFTS)
        self._writer.send(_PLAIN + self._key_event(code, down, shift))
        if down:
            self._keys[code] = None
        else:
            self._keys.pop(code, None)

    def text(self, text: str) -> None:
        """Type ``text`` as key presses in the US layout: nothing is typed if a character of it cannot be."""
        unknown = sorted({char for char in text if char not in TEXT})
        if unknown:
            shown = ", ".join(repr(char) for char in unknown[:8])
            raise InputError(f"this HMI types US-layout ASCII, a new line and a tab, not {shown}")
        caps = bool(self._connection.leds & rfb.LED_CAPS_LOCK)
        body = bytearray()
        for char in text:
            code, shift = TEXT[char]
            if caps and code.startswith("Key"):
                shift = not shift  # with Caps Lock lit, Shift is what makes a letter small
            events = self._key_event(code, True, shift) + self._key_event(code, False, shift)
            if shift:
                events = self._key_event("ShiftLeft", True, True) + events + self._key_event("ShiftLeft", False, False)
            body += struct.pack(">BH", 4 if shift else 2, len(events)) + events
        if body:
            self._writer.send(_PACED + bytes(body))

    def release(self) -> None:
        """Let go of the keys and buttons that are still down (the newest key first)."""
        events = b"".join(self._key_event(code, False, False) for code in reversed(self._keys))
        if self._mask:
            events += rfb.pointer_event(0, *self._at)
        self._keys.clear()
        self._mask = 0
        if events:
            with contextlib.suppress(InputError):
                self._writer.send(_PLAIN + events)


class QemuVncSource(HmiSource):
    """The display of a QEMU machine as MJPEG, and its keyboard and pointer. See the module documentation."""

    def __init__(
        self,
        *,
        path: Callable[[], str] | str,
        max_fps: int = 15,
        jpeg_quality: int = 80,
        control: bool = True,
    ) -> None:
        """Nothing is connected until :meth:`start`.

        Args:
            path: The unix socket of QEMU's VNC server (or what returns it: it is asked at every start).
            max_fps: Most pictures encoded a second.
            jpeg_quality: The JPEG quality of a picture, 1 to 95.
            control: ``False``: a view-only source, which declares no input and has no input sink.
        """
        self._path = path
        self._max_fps = max_fps
        self._jpeg_quality = jpeg_quality
        self._control = control
        self._lock = threading.Lock()
        self._connection: _Connection | None = None
        self._thread: threading.Thread | None = None
        self._input: QemuInputSink | None = None
        self._error: str | None = None
        self._name: str | None = None
        self._size: tuple[int, int] | None = None
        self._pictures = 0

    # -- what it is ----------------------------------------------------------------------------------------------------

    def capabilities(self) -> Capabilities:
        """MJPEG; with control, a mouse (absolute, buttons, wheel), the keys of a PC keyboard and text; no hard keys."""
        return Capabilities(
            codecs=CODECS,
            pointer=_POINTER if self._control else PointerCaps(),
            keyboard=_KEYBOARD if self._control else KeyboardCaps(),
            quality=None,
            keyframe_cost="none",
        )

    def socket_path(self) -> str:
        """The unix socket of the VNC server, as it is now."""
        path = self._path
        return path if isinstance(path, str) else path()

    # -- starting and stopping -----------------------------------------------------------------------------------------

    def start(self, sink: HubSink, rung: Rung | None, timeout_s: float, *, codec: str = DEFAULT_CODEC) -> None:
        """Connect to the VNC server and say what the picture is; the pictures follow from the reader thread.

        Raises:
            RuntimeError: If ``codec`` is not ``mjpeg``, the machine is not running, or the socket is not a VNC server
                this client can use.
        """
        if codec not in CODECS:
            raise RuntimeError(f"a QEMU HMI makes {', '.join(CODECS)}, not {codec}")
        self.stop(1.0)  # a capture that ended by itself, or one that was never stopped
        path = self.socket_path()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(max(min(timeout_s, 10.0), 0.1))
        connection = _Connection(sock)
        try:
            try:
                sock.connect(path)
            except (FileNotFoundError, ConnectionRefusedError) as e:
                raise RuntimeError("the QEMU machine is not running: power it on first") from e
            init = rfb.handshake(connection.read, connection.send)
            framebuffer = rfb.Framebuffer(init.width, init.height)
            connection.send(
                rfb.set_pixel_format()
                + rfb.set_encodings()
                + rfb.update_request(init.width, init.height, incremental=False)
            )
        except (OSError, EOFError, struct.error) as e:
            connection.close()
            raise RuntimeError(f"could not connect to QEMU's VNC server at {path}: {e or type(e).__name__}") from e
        except RuntimeError:
            connection.close()
            raise
        # reads block from here on (the reader waits in select); a write still gives up on a QEMU that reads nothing
        sock.settimeout(None)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", int(_SEND_TIMEOUT_S), 0))
        thread = threading.Thread(
            target=self._run, args=(connection, framebuffer, sink), name="qemu-hmi-vnc", daemon=True
        )
        with self._lock:
            self._error = None
            self._name = init.name
            self._size = framebuffer.size
            self._pictures = 0
            self._connection = connection
            self._input = QemuInputSink(connection) if self._control else None
            self._thread = thread
        sink.config(self._line(framebuffer))
        thread.start()

    def stop(self, deadline_s: float) -> None:
        """Close the connection and wait for the reader, within ``deadline_s``. Idempotent; never raises."""
        with self._lock:
            connection, self._connection = self._connection, None
            thread, self._thread = self._thread, None
            sink, self._input = self._input, None
        began = time.monotonic()
        with contextlib.suppress(Exception):
            if sink is not None:
                sink.close(min(0.2, deadline_s / 4))
            if connection is not None:
                connection.close()
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(deadline_s - (time.monotonic() - began), 0.0))

    @property
    def alive(self) -> bool:
        """Whether the connection is up and being read."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def error(self) -> str | None:
        """Why the capture ended by itself, once it has."""
        return self._error

    def input_sink(self) -> InputSink | None:
        """The running capture's input, or ``None`` when there is none (view only, or not running)."""
        return self._input

    def native_size(self) -> tuple[int, int] | None:
        """The display's size as the VNC server last said (``None`` before the first start)."""
        return self._size

    def describe(self) -> dict[str, Any]:
        """The VNC connection, for ``status()["device"]``."""
        connection = self._connection
        sink = self._input
        return {
            "vnc": self.socket_path(),
            "name": self._name,
            "size": list(self._size) if self._size else None,
            "extended_keys": connection.ext_key if connection is not None else None,
            "pictures": self._pictures,
            "settings": {"max_fps": self._max_fps, "jpeg_quality": self._jpeg_quality, "control": self._control},
            "input": sink.stats() if sink is not None else None,
        }

    def on_stall(self, silent_s: float, attempt: int) -> str:
        """A still screen sends nothing: wait while the connection is up, end the stream when it is gone."""
        return "wait" if self.alive else "end"

    # -- the reader thread ---------------------------------------------------------------------------------------------

    def _line(self, framebuffer: rfb.Framebuffer) -> CodecLine:
        return CodecLine(
            codec="mjpeg",
            width=framebuffer.width,
            height=framebuffer.height,
            fps=self._max_fps,
            input="stream" if self._control else None,
        )

    def _encode(self, framebuffer: rfb.Framebuffer) -> bytes:
        image = Image.frombuffer("RGB", framebuffer.size, bytes(framebuffer.data), "raw", "BGRX", 0, 1)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=self._jpeg_quality)
        return out.getvalue()

    def _run(self, connection: _Connection, framebuffer: rfb.Framebuffer, sink: HubSink) -> None:
        error: str | None = None
        try:
            self._read(connection, framebuffer, sink)
        except (OSError, EOFError, ValueError, struct.error) as e:
            if connection.failure is not None:
                error = connection.failure
            elif not connection.closed:
                error = (
                    "QEMU closed its VNC server (the machine was powered off)"
                    if isinstance(e, EOFError | ConnectionError)
                    else f"the VNC connection failed: {e or type(e).__name__}"
                )
        except Exception as e:  # whatever ends the reader ends the capture, with the reason
            log.exception("qemu hmi: the VNC reader failed")
            error = f"the VNC reader failed: {e or type(e).__name__}"
        finally:
            closed_by_stop = connection.closed and connection.failure is None
            connection.close()
            if self._input is not None and self._connection is connection:
                self._input.close(0.0)
            if not closed_by_stop:
                self._error = error
                sink.ended(error)

    def _read(self, connection: _Connection, framebuffer: rfb.Framebuffer, sink: HubSink) -> None:
        """Apply the server's updates and publish a picture of what changed, at most ``max_fps`` times a second. One
        update request is outstanding at a time: the next is sent when the picture of the last is published.
        """
        interval = 1.0 / self._max_fps
        due = 0.0  # when the next picture may be made
        dirty = False
        while True:
            wait = max(due - time.monotonic(), 0.0) if dirty else None
            readable, _, _ = select.select([connection.sock], [], [], wait)
            if readable:
                update = rfb.read_message(connection.read, framebuffer)
                if update.ext_key:
                    connection.ext_key = True
                if update.leds is not None:
                    connection.leds = update.leds
                if update.resized:
                    self._size = framebuffer.size
                    sink.config(self._line(framebuffer))
                    dirty = False  # the picture is black until the server sends the new one
                    connection.send(rfb.update_request(*framebuffer.size, incremental=False))
                elif update.pixels:
                    dirty = True
                elif not dirty and not update.ext_key and update.leds is None:
                    # nothing in it: whatever it was, it must not be what leaves no request outstanding
                    connection.send(rfb.update_request(*framebuffer.size, incremental=True))
            if dirty and time.monotonic() >= due:
                sink.media(time.monotonic_ns() // 1000, self._encode(framebuffer), idr=True, reference=True)
                self._pictures += 1
                dirty = False
                due = time.monotonic() + interval
                connection.send(rfb.update_request(*framebuffer.size, incremental=True))
