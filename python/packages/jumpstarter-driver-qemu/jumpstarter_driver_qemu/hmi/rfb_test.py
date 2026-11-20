"""The RFB client protocol against bytes: the handshake, what the client sends and what it reads."""

from __future__ import annotations

import struct

import pytest

from . import rfb


class Wire:
    """A server's bytes to read, and what the client wrote."""

    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.written = b""

    def read(self, count: int) -> bytes:
        if len(self.data) < count:
            raise EOFError
        taken, self.data = self.data[:count], self.data[count:]
        return taken

    def write(self, data: bytes) -> None:
        self.written += data


def server_init(width: int = 800, height: int = 600, name: bytes = b"QEMU (demo)") -> bytes:
    return struct.pack(">HH16xI", width, height, len(name)) + name


def rect(x: int, y: int, width: int, height: int, encoding: int, body: bytes = b"") -> bytes:
    return struct.pack(">HHHHi", x, y, width, height, encoding) + body


def update(*rects: bytes) -> bytes:
    return struct.pack(">BxH", 0, len(rects)) + b"".join(rects)


# -- the handshake -------------------------------------------------------------------------------------------------


def test_the_handshake_is_3_8_with_no_authentication_and_a_shared_session():
    wire = Wire(b"RFB 003.008\n" + b"\x02\x02\x01" + struct.pack(">I", 0) + server_init())
    assert rfb.handshake(wire.read, wire.write) == rfb.ServerInit(800, 600, "QEMU (demo)")
    assert wire.written == b"RFB 003.008\n" + b"\x01" + b"\x01"  # the version, security None, ClientInit shared
    assert wire.data == b""


def test_a_server_that_asks_for_a_password_is_refused_with_what_it_offered():
    wire = Wire(b"RFB 003.008\n" + b"\x02\x02\x13")
    with pytest.raises(rfb.RfbError, match=r"security types 2, 19.*without a password"):
        rfb.handshake(wire.read, wire.write)


def test_a_server_that_refuses_says_why():
    reason = b"too many authentication failures"
    wire = Wire(b"RFB 003.008\n" + b"\x00" + struct.pack(">I", len(reason)) + reason)
    with pytest.raises(rfb.RfbError, match="refused the connection: too many authentication failures"):
        rfb.handshake(wire.read, wire.write)
    wire = Wire(b"RFB 003.008\n" + b"\x01\x01" + struct.pack(">II", 1, 4) + b"nope")
    with pytest.raises(rfb.RfbError, match="refused the connection: nope"):
        rfb.handshake(wire.read, wire.write)


@pytest.mark.parametrize(
    ("banner", "message"),
    [(b"RFB 003.003\n", "speaks RFB 3.3, not 3.8"), (b"SSH-2.0-Open", "not a VNC server"), (b"RFB xxx.yyy\n", "not a")],
)
def test_what_is_not_an_rfb_3_8_server_is_refused(banner, message):
    wire = Wire(banner)
    with pytest.raises(rfb.RfbError, match=message):
        rfb.handshake(wire.read, wire.write)
    assert wire.written == b""


def test_a_display_that_cannot_be_one_is_refused():
    wire = Wire(b"RFB 003.008\n" + b"\x01\x01" + struct.pack(">I", 0) + server_init(0, 600))
    with pytest.raises(rfb.RfbError, match="display of 0x600"):
        rfb.handshake(wire.read, wire.write)


# -- what the client sends -----------------------------------------------------------------------------------------


def test_the_pixel_format_is_32_bit_little_endian_bgrx():
    message = rfb.set_pixel_format()
    assert len(message) == 20 and message[0] == 0
    bpp, depth, big_endian, true_colour, red, green, blue, rs, gs, bs = struct.unpack(">BBBBHHHBBB", message[4:17])
    assert (bpp, depth, big_endian, true_colour) == (32, 24, 0, 1)
    assert (red, green, blue, rs, gs, bs) == (255, 255, 255, 16, 8, 0)


def test_the_encodings_are_raw_and_the_three_pseudo_encodings():
    message = rfb.set_encodings()
    assert message[:4] == b"\x02\x00\x00\x04"
    assert struct.unpack(">4i", message[4:]) == (0, -223, -258, -261)


def test_the_messages_of_a_client():
    assert rfb.update_request(800, 600, incremental=False) == bytes.fromhex("03 00 0000 0000 0320 0258")
    assert rfb.update_request(800, 600, incremental=True)[1] == 1
    assert rfb.pointer_event(rfb.BUTTON_LEFT | rfb.BUTTON_RIGHT, 300, 200) == bytes.fromhex("05 05 012c 00c8")
    assert rfb.pointer_event(0, -5, 70000) == bytes.fromhex("05 00 0000 ffff")  # held to what the message can say
    assert rfb.key_event(0xFF0D, True) == bytes.fromhex("04 01 0000 0000ff0d")
    assert rfb.key_event(0x61, False) == bytes.fromhex("04 00 0000 00000061")
    assert rfb.ext_key_event(0, 0x9D, True) == bytes.fromhex("ff 00 0001 00000000 0000009d")
    assert rfb.ext_key_event(0xFFB7, 0x47, False) == bytes.fromhex("ff 00 0000 0000ffb7 00000047")


# -- what the server sends -----------------------------------------------------------------------------------------


def test_a_raw_rectangle_is_copied_into_the_framebuffer():
    fb = rfb.Framebuffer(4, 3)
    pixels = bytes(range(2 * 2 * 4))
    wire = Wire(update(rect(1, 1, 2, 2, rfb.ENCODING_RAW, pixels)))
    assert rfb.read_message(wire.read, fb) == rfb.Update(pixels=True)
    stride = 4 * 4
    assert fb.data[1 * stride + 4 : 1 * stride + 12] == pixels[:8]
    assert fb.data[2 * stride + 4 : 2 * stride + 12] == pixels[8:]
    assert fb.data[:stride] == bytes(stride) and fb.data[stride : stride + 4] == bytes(4)


def test_rows_that_span_the_display_are_copied_at_once():
    fb = rfb.Framebuffer(3, 3)
    pixels = bytes([7]) * (3 * 2 * 4)
    wire = Wire(update(rect(0, 1, 3, 2, rfb.ENCODING_RAW, pixels)))
    assert rfb.read_message(wire.read, fb).pixels
    assert fb.data == bytes(12) + pixels and len(fb.data) == 36


def test_a_desktop_size_resizes_the_framebuffer_to_black():
    fb = rfb.Framebuffer(2, 2)
    fb.data[:] = b"\xff" * 16
    wire = Wire(update(rect(0, 0, 5, 4, rfb.ENCODING_DESKTOP_SIZE)))
    assert rfb.read_message(wire.read, fb) == rfb.Update(resized=True)
    assert fb.size == (5, 4) and fb.data == bytes(5 * 4 * 4)


def test_the_extended_key_event_and_the_leds_are_announced_in_an_update():
    fb = rfb.Framebuffer(2, 2)
    wire = Wire(
        update(rect(0, 0, 0, 0, rfb.ENCODING_EXT_KEY_EVENT))
        + update(rect(0, 0, 1, 1, rfb.ENCODING_LED_STATE, bytes([rfb.LED_NUM_LOCK | rfb.LED_CAPS_LOCK])))
    )
    assert rfb.read_message(wire.read, fb) == rfb.Update(ext_key=True)
    assert rfb.read_message(wire.read, fb) == rfb.Update(leds=6)


def test_a_bell_a_clipboard_and_a_colour_map_are_skipped():
    fb = rfb.Framebuffer(2, 2)
    text = b"copied in the guest"
    wire = Wire(
        b"\x02"
        + struct.pack(">B3xI", 3, len(text))
        + text
        + struct.pack(">BxHH", 1, 0, 2)
        + bytes(12)
        + update(rect(0, 0, 1, 1, rfb.ENCODING_RAW, b"\x01\x02\x03\x00"))
    )
    assert [rfb.read_message(wire.read, fb) for _ in range(4)] == [rfb.Update()] * 3 + [rfb.Update(pixels=True)]
    assert wire.data == b"" and fb.data[:4] == b"\x01\x02\x03\x00"


def test_what_was_not_asked_for_ends_the_reading():
    fb = rfb.Framebuffer(2, 2)
    with pytest.raises(rfb.RfbError, match=r"message this client does not take \(type 150\)"):
        rfb.read_message(Wire(b"\x96").read, fb)
    with pytest.raises(rfb.RfbError, match=r"encoding this client did not ask for \(16\)"):
        rfb.read_message(Wire(update(rect(0, 0, 1, 1, 16))).read, fb)


def test_a_rectangle_outside_the_display_is_refused_before_its_pixels_are_read():
    fb = rfb.Framebuffer(2, 2)
    wire = Wire(update(rect(1, 1, 2, 2, rfb.ENCODING_RAW)))
    with pytest.raises(rfb.RfbError, match="outside the 2x2 display"):
        rfb.read_message(wire.read, fb)
    with pytest.raises(rfb.RfbError, match="outside"):
        fb.put_raw(0, 0, 3, 1, bytes(12))
    with pytest.raises(rfb.RfbError, match="not its size"):
        fb.put_raw(0, 0, 1, 1, bytes(3))


def test_a_framebuffer_has_a_size_a_display_can_have():
    with pytest.raises(rfb.RfbError):
        rfb.Framebuffer(0, 10)
    with pytest.raises(rfb.RfbError):
        rfb.Framebuffer(10, rfb.MAX_SIDE + 1)
