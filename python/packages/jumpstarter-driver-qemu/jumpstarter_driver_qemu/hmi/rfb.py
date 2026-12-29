"""The client side of RFB (the VNC protocol), as much of it as QEMU's VNC server needs: pure code, no socket.

Everything here works on two callables, ``read(n)`` (exactly ``n`` bytes, or an exception when the connection is
gone) and ``write(data)``, so the protocol can be tested against bytes.

**The handshake** (:func:`handshake`) is RFB 3.8 with security type None, the only one a QEMU started without a VNC
password offers; anything else is refused with what was offered. The client asks for a *shared* session, so the
lease's own VNC client can be connected to the same display at the same time.

**The picture.** The client asks for 32 bits a pixel, little-endian true color with red at bit 16, green at bit 8
and blue at bit 0 (the bytes of a pixel are blue, green, red and one unused: QEMU's own surface format, so it converts
nothing), and for these encodings:

* Raw (0): the only encoding of pixels asked for. The server and the client are on the same host, on a unix socket,
  so there is nothing to gain from compressing;
* DesktopSize (-223): the guest changed the size of its display;
* QEMU Extended Key Event (-258): the server takes key events by scancode, whatever its keyboard layout is;
* QEMU LED State (-261): the server says which of the guest keyboard's lock LEDs are lit.

:func:`read_message` reads one server message and applies it to a :class:`Framebuffer`. Bell, ServerCutText and
a color map (message type 1) are read and skipped; a message or an encoding that was not asked for is an
:class:`RfbError`, because nothing after it can be read.

**Input.** :func:`pointer_event`, :func:`key_event` (by X11 keysym) and :func:`ext_key_event` (QEMU's: by keysym and
scancode) are the messages a client sends.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass

#: The protocol version this client speaks.
VERSION = b"RFB 003.008\n"
#: The one security type taken: none (a unix socket of the exporter's own QEMU).
SECURITY_NONE = 1

ENCODING_RAW = 0
ENCODING_DESKTOP_SIZE = -223
ENCODING_EXT_KEY_EVENT = -258
ENCODING_LED_STATE = -261
#: What the client asks for, in order of preference.
ENCODINGS = (ENCODING_RAW, ENCODING_DESKTOP_SIZE, ENCODING_EXT_KEY_EVENT, ENCODING_LED_STATE)

#: The lock LEDs of ``Update.leds``.
LED_SCROLL_LOCK = 1
LED_NUM_LOCK = 2
LED_CAPS_LOCK = 4

#: The pointer buttons of a PointerEvent's mask.
BUTTON_LEFT = 1
BUTTON_MIDDLE = 2
BUTTON_RIGHT = 4
BUTTON_WHEEL_UP = 8
BUTTON_WHEEL_DOWN = 16
BUTTON_WHEEL_LEFT = 32
BUTTON_WHEEL_RIGHT = 64

#: Bytes of one pixel in the format the client asks for.
BYTES_PER_PIXEL = 4
#: The largest display taken (a guard against a corrupt size, and the largest picture a codec line may name).
MAX_SIDE = 16384
#: The longest text (a server's name, a refusal's reason, a clipboard) read into memory.
_MAX_TEXT = 1 << 20

_MSG_FRAMEBUFFER_UPDATE = 0
_MSG_SET_COLOR_MAP = 1
_MSG_BELL = 2
_MSG_SERVER_CUT_TEXT = 3

Read = Callable[[int], bytes]
Write = Callable[[bytes], None]


class RfbError(RuntimeError):
    """The server said something this client does not take, or refused the connection."""


@dataclass(frozen=True)
class ServerInit:
    """What the server says about its display when the handshake is done."""

    width: int
    height: int
    name: str


@dataclass(frozen=True)
class Update:
    """What one server message did.

    ``pixels``: pixels of the framebuffer changed. ``resized``: the display has a new size (the framebuffer is that
    size now, and black). ``ext_key``: the server announced that it takes extended key events. ``leds``: the lock LEDs
    the server reported (``None``: it did not).
    """

    pixels: bool = False
    resized: bool = False
    ext_key: bool = False
    leds: int | None = None


class Framebuffer:
    """The picture as the server last described it: ``width`` x ``height`` pixels of four bytes (blue, green, red and
    one unused), row by row.
    """

    def __init__(self, width: int, height: int) -> None:
        """A black picture of this size.

        Raises:
            RfbError: If the size cannot be a display's.
        """
        self.width = 0
        self.height = 0
        self.data = bytearray()
        self.resize(width, height)

    @property
    def size(self) -> tuple[int, int]:
        """``(width, height)``."""
        return self.width, self.height

    def resize(self, width: int, height: int) -> None:
        """Take a new size; the picture is black until the server sends it again.

        Raises:
            RfbError: If the size cannot be a display's.
        """
        if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
            raise RfbError(f"the VNC server names a display of {width}x{height}")
        self.width, self.height = width, height
        self.data = bytearray(width * height * BYTES_PER_PIXEL)

    def put_raw(self, x: int, y: int, width: int, height: int, pixels: bytes) -> None:
        """Copy a rectangle of raw pixels in.

        Raises:
            RfbError: If the rectangle is not inside the picture, or ``pixels`` is not its size.
        """
        if x < 0 or y < 0 or x + width > self.width or y + height > self.height:
            raise RfbError(f"a rectangle {width}x{height} at {x},{y} is outside the {self.width}x{self.height} display")
        if len(pixels) != width * height * BYTES_PER_PIXEL:
            raise RfbError("a rectangle's pixels are not its size")
        stride = self.width * BYTES_PER_PIXEL
        if x == 0 and width == self.width:
            self.data[y * stride : (y + height) * stride] = pixels
            return
        row = width * BYTES_PER_PIXEL
        view = memoryview(pixels)
        for line in range(height):
            start = (y + line) * stride + x * BYTES_PER_PIXEL
            self.data[start : start + row] = view[line * row : (line + 1) * row]


# -- the handshake -----------------------------------------------------------------------------------------------------


def _reason(read: Read) -> str:
    (length,) = struct.unpack(">I", read(4))
    if length > _MAX_TEXT:
        raise RfbError("the VNC server refused the connection")
    return read(length).decode("utf-8", "replace")


def handshake(read: Read, write: Write) -> ServerInit:
    """Run the RFB 3.8 handshake with security type None and a shared session; the server's display.

    Raises:
        RfbError: If the peer is not an RFB 3.8 server, offers no security type None, or refuses the connection.
    """
    banner = read(12)
    if not banner.startswith(b"RFB ") or banner[7:8] != b"." or not banner.endswith(b"\n"):
        raise RfbError("the socket is not a VNC server's")
    try:
        version = (int(banner[4:7]), int(banner[8:11]))
    except ValueError:
        raise RfbError("the socket is not a VNC server's") from None
    if version < (3, 8):
        raise RfbError(f"the VNC server speaks RFB {version[0]}.{version[1]}, not 3.8")
    write(VERSION)
    count = read(1)[0]
    if count == 0:
        raise RfbError(f"the VNC server refused the connection: {_reason(read)}")
    offered = read(count)
    if SECURITY_NONE not in offered:
        names = ", ".join(str(kind) for kind in offered)
        raise RfbError(
            f"the VNC server asks for authentication (security types {names}): "
            "the HMI connects only to a QEMU VNC server without a password"
        )
    write(bytes([SECURITY_NONE]))
    (result,) = struct.unpack(">I", read(4))
    if result != 0:
        raise RfbError(f"the VNC server refused the connection: {_reason(read)}")
    write(b"\x01")  # ClientInit: shared, so that another client of the same display is not disconnected
    width, height = struct.unpack(">HH", read(4))
    read(16)  # the server's own pixel format: replaced by SetPixelFormat
    (length,) = struct.unpack(">I", read(4))
    if length > _MAX_TEXT:
        raise RfbError("the VNC server's name is not one")
    name = read(length).decode("utf-8", "replace")
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        raise RfbError(f"the VNC server names a display of {width}x{height}")
    return ServerInit(width, height, name)


# -- what the client sends ---------------------------------------------------------------------------------------------


def set_pixel_format() -> bytes:
    """SetPixelFormat: 32 bits a pixel, depth 24, little-endian true color, red at bit 16, green at 8, blue at 0."""
    return struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)


def set_encodings(encodings: tuple[int, ...] = ENCODINGS) -> bytes:
    """SetEncodings: the encodings the client takes, the preferred first."""
    return struct.pack(f">BxH{len(encodings)}i", 2, len(encodings), *encodings)


def update_request(width: int, height: int, *, incremental: bool) -> bytes:
    """FramebufferUpdateRequest for the whole display: everything (``incremental`` false) or what changes next."""
    return struct.pack(">BBHHHH", 3, int(incremental), 0, 0, width, height)


def key_event(keysym: int, down: bool) -> bytes:
    """KeyEvent: a key by its X11 keysym; the server finds the key in its keyboard layout."""
    return struct.pack(">BBxxI", 4, int(down), keysym)


def ext_key_event(keysym: int, keycode: int, down: bool) -> bytes:
    """QEMU Extended Key Event: a key by its scancode (QEMU's key number), whatever the layout; the keysym is only
    what the server keeps the lock keys in step with.
    """
    return struct.pack(">BBHII", 255, 0, int(down), keysym, keycode)


def pointer_event(mask: int, x: int, y: int) -> bytes:
    """PointerEvent: the buttons that are down and the position, in pixels of the display."""
    return struct.pack(">BBHH", 5, mask & 0xFF, min(max(x, 0), 0xFFFF), min(max(y, 0), 0xFFFF))


# -- what the server sends ---------------------------------------------------------------------------------------------


def read_message(read: Read, framebuffer: Framebuffer) -> Update:
    """Read one server message and apply it to ``framebuffer``; what it did.

    Raises:
        RfbError: If the message, or an encoding in it, is not one the client asked for.
    """
    kind = read(1)[0]
    if kind == _MSG_FRAMEBUFFER_UPDATE:
        return _read_update(read, framebuffer)
    if kind == _MSG_SET_COLOR_MAP:
        _, count = struct.unpack(">xHH", read(5))
        read(count * 6)
    elif kind == _MSG_BELL:
        pass
    elif kind == _MSG_SERVER_CUT_TEXT:
        (length,) = struct.unpack(">3xI", read(7))
        while length > 0:
            length -= len(read(min(length, 1 << 16)))
    else:
        raise RfbError(f"the VNC server sent a message this client does not take (type {kind})")
    return Update()


def _read_update(read: Read, framebuffer: Framebuffer) -> Update:
    (count,) = struct.unpack(">xH", read(3))
    pixels = resized = ext_key = False
    leds: int | None = None
    for _ in range(count):
        x, y, width, height, encoding = struct.unpack(">HHHHi", read(12))
        if encoding == ENCODING_RAW:
            if x + width > framebuffer.width or y + height > framebuffer.height:
                raise RfbError(
                    f"a rectangle {width}x{height} at {x},{y} is outside the "
                    f"{framebuffer.width}x{framebuffer.height} display"
                )
            if width and height:
                framebuffer.put_raw(x, y, width, height, read(width * height * BYTES_PER_PIXEL))
                pixels = True
        elif encoding == ENCODING_DESKTOP_SIZE:
            framebuffer.resize(width, height)
            resized = True
        elif encoding == ENCODING_EXT_KEY_EVENT:
            ext_key = True
        elif encoding == ENCODING_LED_STATE:
            leds = read(1)[0]
        else:
            raise RfbError(f"the VNC server sent an encoding this client did not ask for ({encoding})")
    return Update(pixels=pixels, resized=resized, ext_key=ext_key, leds=leds)
