"""``QemuVncSource`` against a fake VNC server: the picture it publishes (here as MJPEG: the H.264 stream has its own
tests), the input it sends, and how it ends."""

from __future__ import annotations

import io
import struct
import threading
import time

import pytest
from jumpstarter_driver_hmi.common import CodecLine, InputError, PointerEvent
from jumpstarter_driver_hmi.testing.conformance import wait_for
from PIL import Image

from . import rfb
from .fakes import FakeVncServer, hmi_events
from .keys import KEYS
from .source import MAX_WHEEL_CLICKS, QemuInputSink, QemuVncSource, rfb_buttons

SIZE = (64, 48)


class Sink:
    """What a source published."""

    def __init__(self) -> None:
        self.lines: list[CodecLine] = []
        self.pictures: list[tuple[int, bytes]] = []
        self.flags: list[tuple[bool | None, bool | None]] = []
        self.ends: list[str | None] = []

    def config(self, line: CodecLine) -> None:
        self.lines.append(line)

    def media(self, ts_us: int, access_unit: bytes, *, idr: bool | None = None, reference: bool | None = None) -> None:
        self.pictures.append((ts_us, access_unit))
        self.flags.append((idr, reference))

    def discontinuity(self) -> None:
        raise AssertionError("an MJPEG source loses no picture")

    def ended(self, error: str | None = None) -> None:
        self.ends.append(error)

    def image(self, index: int = -1) -> Image.Image:
        return Image.open(io.BytesIO(self.pictures[index][1])).convert("RGB")


@pytest.fixture
def server():
    with FakeVncServer(*SIZE) as fake:
        yield fake


@pytest.fixture
def started(server):
    """``started(**options)`` is ``(source, sink)``, running against the fake; stopped at the end."""
    sources: list[QemuVncSource] = []

    def start(
        max_fps: int = 60,
        jpeg_quality: int = 80,
        control: bool = True,
        codec: str = "mjpeg",
        h264_crf: int = 23,
        idr_interval_s: float = 2.0,
    ):
        source = QemuVncSource(
            path=server.path,
            max_fps=max_fps,
            jpeg_quality=jpeg_quality,
            control=control,
            h264_crf=h264_crf,
            idr_interval_s=idr_interval_s,
        )
        sources.append(source)
        sink = Sink()
        source.start(sink, None, 5.0, codec=codec)
        return source, sink

    yield start
    for source in sources:
        source.stop(2.0)


def the_input(source: QemuVncSource) -> QemuInputSink:
    sink = source.input_sink()
    assert isinstance(sink, QemuInputSink)
    return sink


def the_connection(source: QemuVncSource):
    connection = source._connection
    assert connection is not None
    return connection


def near(pixel, rgb, by: int = 12) -> bool:
    return all(abs(a - b) <= by for a, b in zip(pixel, rgb, strict=True))


def recorded(server, count: int) -> list[tuple]:
    wait_for(lambda: len(server.events) >= count, 5, f"{count} input messages")
    time.sleep(0.05)
    return list(server.events)


# -- the picture ---------------------------------------------------------------------------------------------------


def test_start_says_what_the_picture_is_and_the_first_picture_follows(server, started):
    server.fill((200, 30, 30))
    source, sink = started()
    assert sink.lines == [CodecLine(codec="mjpeg", width=64, height=48, fps=60, input="stream")]
    wait_for(lambda: sink.pictures, 5, "the first picture")
    jpeg = sink.pictures[0][1]
    assert jpeg[:2] == b"\xff\xd8" and jpeg[-2:] == b"\xff\xd9" and sink.flags[0] == (True, True)
    image = sink.image(0)
    assert image.size == SIZE and near(image.getpixel((32, 24)), (200, 30, 30))
    assert source.alive and source.error is None and source.native_size() == SIZE
    assert server.shared == [1], "the session is shared: the lease's own VNC client is not disconnected"


def test_a_change_of_the_screen_is_a_new_picture_and_a_still_screen_is_none(server, started):
    source, sink = started()
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    time.sleep(0.3)
    assert len(sink.pictures) == 1, "a still screen sends nothing"
    assert source.on_stall(20.0, 1) == source.on_stall(40.0, 2) == "wait"
    server.fill((0, 0, 250), 16, 8, 32, 32)
    wait_for(lambda: len(sink.pictures) == 2, 5, "the changed picture")
    image = sink.image()
    assert near(image.getpixel((32, 24)), (0, 0, 250), 40) and near(image.getpixel((2, 44)), (0, 0, 0), 40)
    stamps = [ts for ts, _ in sink.pictures]
    assert stamps == sorted(stamps) and abs(stamps[-1] - time.monotonic_ns() // 1000) < 5_000_000


def test_pictures_are_made_no_faster_than_max_fps_and_the_last_change_is_shown():
    with FakeVncServer(*SIZE, animate=True) as server:
        source = QemuVncSource(path=server.path, max_fps=10)
        sink = Sink()
        source.start(sink, None, 5.0, codec="mjpeg")
        try:
            wait_for(lambda: sink.pictures, 5, "the first picture")
            began, already = time.monotonic(), len(sink.pictures)
            time.sleep(1.0)
            made = len(sink.pictures) - already
            elapsed = time.monotonic() - began
            # nearly as many as may be made, and no more
            assert 8 <= made <= 10 * elapsed + 1, f"{made} pictures in {elapsed:.2f} s at 10 a second"
            assert server.requests["full"] == 1, "one whole picture, then only what changed"
            assert server.requests["incremental"] <= len(sink.pictures) + 1, "one request for each picture made"
        finally:
            source.stop(2.0)


def test_a_change_between_two_pictures_is_published_when_its_turn_comes(server, started):
    _, sink = started(max_fps=4)
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    server.fill((250, 250, 250))
    wait_for(lambda: len(sink.pictures) == 2, 5, "the picture of the change, a quarter of a second later")
    assert near(sink.image().getpixel((5, 5)), (250, 250, 250))


def test_a_new_size_is_a_new_codec_line_and_a_whole_picture(server, started):
    source, sink = started()
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    server.resize(80, 60)
    server.fill((10, 220, 10))
    wait_for(lambda: len(sink.pictures) >= 2, 5, "the picture of the new size")
    assert [(line.width, line.height) for line in sink.lines] == [(64, 48), (80, 60)]
    assert sink.image().size == (80, 60) and near(sink.image().getpixel((70, 50)), (10, 220, 10))
    assert source.native_size() == (80, 60) and server.requests["full"] == 2


def test_the_source_describes_itself(server, started):
    source, sink = started(jpeg_quality=50)
    wait_for(lambda: sink.pictures, 5, "the first picture")
    described = source.describe()
    assert described["vnc"] == server.path and described["name"] == "QEMU (fake)" and described["size"] == [64, 48]
    assert described["settings"] == {
        "max_fps": 60,
        "jpeg_quality": 50,
        "h264_crf": 23,
        "idr_interval_s": 2.0,
        "control": True,
    }
    assert (described["codec"], described["encoder"]) == ("mjpeg", "Pillow (JPEG)")
    wait_for(lambda: source.describe()["extended_keys"] is True, 5, "the extended key event to be announced")
    assert source.describe()["pictures"] >= 1 and source.describe()["input"]["sent"] == 0


def test_a_lower_jpeg_quality_is_a_smaller_picture(server):
    sizes = []
    for quality in (95, 20):
        for row in range(48):  # something a JPEG has to work for
            server.fill((row * 5, 255 - row * 5, (row * 37) % 256), (row * 7) % 32, row, 32, 1)
        source = QemuVncSource(path=server.path, jpeg_quality=quality)
        sink = Sink()
        source.start(sink, None, 5.0, codec="mjpeg")
        wait_for(lambda sink=sink: sink.pictures, 5, "the first picture")
        source.stop(2.0)
        sizes.append(len(sink.pictures[0][1]))
    assert sizes[1] < sizes[0]


# -- starting and ending -------------------------------------------------------------------------------------------


def test_a_machine_that_is_not_running_says_so(server):
    source = QemuVncSource(path=server.path + "-of-a-machine-that-is-off")
    with pytest.raises(RuntimeError, match="the QEMU machine is not running: power it on first"):
        source.start(Sink(), None, 2.0, codec="mjpeg")
    assert not source.alive and source.input_sink() is None
    assert source.on_stall(20.0, 1) == "end"
    source.stop(1.0)


def test_the_path_is_asked_at_every_start(server):
    paths = ["/nonexistent/vnc", server.path]
    source = QemuVncSource(path=lambda: paths[0])
    with pytest.raises(RuntimeError, match="not running"):
        source.start(Sink(), None, 2.0, codec="mjpeg")
    paths.pop(0)
    source.start(Sink(), None, 2.0, codec="mjpeg")
    assert source.alive
    source.stop(2.0)


def test_a_codec_it_does_not_make_is_refused_before_anything_is_connected(server):
    source = QemuVncSource(path=server.path)
    assert source.capabilities().codecs[-1] == "mjpeg"
    with pytest.raises(RuntimeError, match="makes .*mjpeg, not hevc"):
        source.start(Sink(), None, 2.0, codec="hevc")
    assert server.connections == 0 and source.describe()["codec"] is None


def test_an_exporter_without_the_encoder_makes_mjpeg_only(server, monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_qemu.hmi.h264.encoder_name", lambda: None)
    source = QemuVncSource(path=server.path)
    caps = source.capabilities()
    assert (caps.codecs, caps.keyframe_cost) == (("mjpeg",), "none")
    with pytest.raises(RuntimeError, match="makes mjpeg, not h264"):
        source.start(Sink(), None, 2.0)  # H.264 is the interface's default
    assert server.connections == 0 and not source.request_keyframe()


def test_a_vnc_server_with_a_password_is_refused():
    with FakeVncServer(*SIZE, security=(2,)) as server:
        source = QemuVncSource(path=server.path)
        with pytest.raises(RuntimeError, match="without a password"):
            source.start(Sink(), None, 2.0, codec="mjpeg")
        assert not source.alive


def test_what_is_not_a_vnc_server_is_refused():
    with FakeVncServer(*SIZE, banner=b"HTTP/1.1 400\n") as server:
        source = QemuVncSource(path=server.path)
        with pytest.raises(RuntimeError, match="not a VNC server"):
            source.start(Sink(), None, 2.0, codec="mjpeg")


def test_a_server_that_says_nothing_is_given_up_on_within_the_timeout():
    import socket
    import tempfile

    with tempfile.TemporaryDirectory(prefix="jq", dir="/tmp") as directory:
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(f"{directory}/vnc")
        listener.listen(1)
        source = QemuVncSource(path=f"{directory}/vnc")
        began = time.monotonic()
        with pytest.raises(RuntimeError, match="could not connect to QEMU's VNC server"):
            source.start(Sink(), None, 0.3, codec="mjpeg")
        assert time.monotonic() - began < 3
        listener.close()


def test_when_qemu_exits_the_capture_ends_and_says_why(server, started):
    source, sink = started()
    wait_for(lambda: sink.pictures, 5, "the first picture")
    server.close()
    wait_for(lambda: sink.ends, 5, "the end of the capture")
    assert sink.ends == ["QEMU closed its VNC server (the machine was powered off)"]
    wait_for(lambda: not source.alive, 5, "the reader to end")
    assert source.error == sink.ends[0] and source.on_stall(20.0, 1) == "end"
    with pytest.raises(InputError):
        the_input(source).keyboard("KeyA", True)
    with pytest.raises(RuntimeError, match="not running"):
        source.start(Sink(), None, 2.0, codec="mjpeg")


def test_a_message_the_client_does_not_take_ends_the_capture_with_an_error(server, started):
    source, sink = started()
    wait_for(lambda: sink.pictures, 5, "the first picture")
    server.send(b"\x96")
    wait_for(lambda: sink.ends, 5, "the end of the capture")
    assert "does not take (type 150)" in sink.ends[0] and not source.alive


def test_stop_is_bounded_idempotent_and_is_not_an_end_by_itself(server, started):
    source, sink = started()
    wait_for(lambda: sink.pictures, 5, "the first picture")
    began = time.monotonic()
    source.stop(2.0)
    assert time.monotonic() - began < 2.0 and not source.alive and source.input_sink() is None
    source.stop(2.0)
    source.stop(0.0)
    assert sink.ends == [] and source.error is None
    wait_for(lambda: server.clients == 0, 5, "the connection to be closed")
    assert not [t for t in threading.enumerate() if t.name == "qemu-hmi-vnc" and t.is_alive()]


def test_it_starts_again_after_a_stop_and_after_qemu_came_back(server, started):
    source, sink = started()
    wait_for(lambda: sink.pictures, 5, "the first picture")
    source.stop(2.0)
    again = Sink()
    source.start(again, None, 5.0, codec="mjpeg")
    wait_for(lambda: again.pictures, 5, "the first picture of the second capture")
    assert server.connections == 2 and source.alive and len(sink.pictures) == 1


# -- what it declares ----------------------------------------------------------------------------------------------


def test_it_declares_a_mouse_a_pc_keyboard_and_text_and_nothing_else():
    caps = QemuVncSource(path="/nonexistent").capabilities()
    assert caps.pointer.info() == {
        "kinds": ["mouse"],
        "absolute": True,
        "relative": False,
        "buttons": True,
        "wheel": True,
        "max_contacts": 1,
    }
    assert caps.keyboard.codes == tuple(KEYS) and caps.keyboard.text and caps.keyboard.layout == "us"
    assert (caps.keys, caps.hard_keys, caps.rotaries, caps.quality) == ((), (), (), None)


def test_a_jpeg_is_never_asked_for(server, started):
    source, sink = started()
    wait_for(lambda: sink.pictures, 5, "the first picture")
    assert source.capabilities().keyframe_cost == "none" and not source.request_keyframe()
    time.sleep(0.3)
    assert len(sink.pictures) == 1


def test_without_control_it_declares_no_input_and_has_no_sink(server, started):
    source, sink = started(control=False)
    assert not source.capabilities().has_input and source.input_sink() is None
    assert sink.lines[0].input is None
    wait_for(lambda: sink.pictures, 5, "the picture all the same")


# -- input ---------------------------------------------------------------------------------------------------------


def mouse(kind: str, x: float, y: float, buttons: int | None = None, dx: float = 0.0, dy: float = 0.0):
    return PointerEvent(kind, "mouse", x, y, 0, buttons, dx, dy)


def test_the_buttons_of_a_pointer_event_are_rfbs():
    assert [rfb_buttons(b) for b in (0, 1, 2, 4, 7)] == [0, rfb.BUTTON_LEFT, rfb.BUTTON_RIGHT, rfb.BUTTON_MIDDLE, 7]
    assert rfb_buttons(8 | 16 | 32) == 0 and rfb_buttons(1 | 8) == rfb.BUTTON_LEFT  # back and forward have none


def test_a_press_a_drag_and_a_release_are_pointer_events_with_the_buttons_held(server, started):
    source, _ = started()
    sink = the_input(source)
    sink.pointer(mouse("move", 10, 12, 0), SIZE)
    sink.pointer(mouse("down", 10, 12, 1), SIZE)
    sink.pointer(mouse("move", 20, 22, 1 | 2), SIZE)  # the secondary button goes down too
    sink.pointer(mouse("move", 20, 22, 2), SIZE)
    sink.pointer(mouse("up", 21, 23, 0), SIZE)
    assert recorded(server, 5) == [
        ("pointer", 0, 10, 12),
        ("pointer", rfb.BUTTON_LEFT, 10, 12),
        ("pointer", rfb.BUTTON_LEFT | rfb.BUTTON_RIGHT, 20, 22),
        ("pointer", rfb.BUTTON_RIGHT, 20, 22),
        ("pointer", 0, 21, 23),
    ]
    assert [e[1] for e in hmi_events(server)] == ["move", "down", "move", "move", "up"]


def test_the_wheel_is_a_click_for_every_120_pixels_and_keeps_what_is_left(server, started):
    source, _ = started()
    sink = the_input(source)
    sink.pointer(mouse("wheel", 5, 6, 0, dy=100), SIZE)  # not a click yet
    sink.pointer(mouse("wheel", 5, 6, 0, dy=100), SIZE)  # 200: one click down, 80 left
    sink.pointer(mouse("wheel", 5, 6, 0, dy=-320), SIZE)  # -240: two clicks up
    sink.pointer(mouse("wheel", 5, 6, 0, dx=120), SIZE)
    sink.pointer(mouse("wheel", 5, 6, 0, dx=-125), SIZE)
    down, up, left, right = (rfb.BUTTON_WHEEL_DOWN, rfb.BUTTON_WHEEL_UP, rfb.BUTTON_WHEEL_LEFT, rfb.BUTTON_WHEEL_RIGHT)
    assert [e[1] for e in recorded(server, 10)] == [down, 0, up, 0, up, 0, right, 0, left, 0]
    assert all(e[2:] == (5, 6) for e in server.events)


def test_the_wheel_turns_with_the_buttons_that_are_held_and_at_most_20_clicks(server, started):
    source, _ = started()
    sink = the_input(source)
    sink.pointer(mouse("down", 5, 6, 1), SIZE)
    sink.pointer(mouse("wheel", 5, 6, 1, dy=120 * 500), SIZE)
    events = recorded(server, 1 + 2 * MAX_WHEEL_CLICKS)
    assert len(events) == 1 + 2 * MAX_WHEEL_CLICKS
    assert events[1][1] == rfb.BUTTON_LEFT | rfb.BUTTON_WHEEL_DOWN and events[2][1] == rfb.BUTTON_LEFT
    sink.pointer(mouse("wheel", 5, 6, 1, dy=119), SIZE)  # what was beyond the limit is not kept
    time.sleep(0.2)
    assert len(server.events) == 1 + 2 * MAX_WHEEL_CLICKS


def test_keys_go_by_scancode_once_the_server_takes_them(server, started):
    source, _ = started()
    wait_for(lambda: source.describe()["extended_keys"], 5, "the announcement")
    sink = the_input(source)
    for code in ("ControlRight", "KeyA", "ArrowUp", "Numpad7"):
        sink.keyboard(code, True)
        sink.keyboard(code, False)
    assert recorded(server, 8) == [
        ("ext_key", 0, qnum, down) for qnum in (0x9D, 0x1E, 0xC8, 0x47) for down in (True, False)
    ]


def test_a_digit_of_the_keypad_says_num_lock_while_the_guests_led_is_lit(started):
    with FakeVncServer(*SIZE, leds=rfb.LED_NUM_LOCK) as server:
        source = QemuVncSource(path=server.path)
        source.start(Sink(), None, 5.0, codec="mjpeg")
        try:
            connection = the_connection(source)
            wait_for(lambda: connection.leds == rfb.LED_NUM_LOCK and connection.ext_key, 5, "the LEDs")
            sink = the_input(source)
            sink.keyboard("Numpad7", True)
            sink.keyboard("NumpadEnter", True)
            server.set_leds(0)
            wait_for(lambda: the_connection(source).leds == 0, 5, "the LEDs to go out")
            sink.keyboard("Numpad7", False)
            assert recorded(server, 3) == [
                ("ext_key", 0xFFB7, 0x47, True),
                ("ext_key", 0, 0x9C, True),
                ("ext_key", 0, 0x47, False),
            ]
        finally:
            source.stop(2.0)


def test_keys_go_by_keysym_to_a_server_that_does_not_take_scancodes():
    with FakeVncServer(*SIZE, ext_key=False, leds=None) as server:
        source = QemuVncSource(path=server.path)
        sink_ = Sink()
        source.start(sink_, None, 5.0, codec="mjpeg")
        try:
            wait_for(lambda: sink_.pictures, 5, "the first picture")
            sink = the_input(source)
            sink.keyboard("KeyA", True)
            sink.keyboard("KeyA", False)
            sink.keyboard("ShiftLeft", True)
            sink.keyboard("KeyA", True)  # with Shift held the key gives the capital
            sink.keyboard("Digit1", True)
            sink.keyboard("Enter", True)
            assert recorded(server, 6) == [
                ("key", ord("a"), True),
                ("key", ord("a"), False),
                ("key", 0xFFE1, True),
                ("key", ord("A"), True),
                ("key", ord("!"), True),
                ("key", 0xFF0D, True),
            ]
            assert hmi_events(server)[3:5] == [("keyboard", "KeyA", True), ("keyboard", "Digit1", True)]
            assert source.describe()["extended_keys"] is False
        finally:
            source.stop(2.0)


def test_text_is_typed_as_key_presses_in_the_us_layout(server, started):
    source, _ = started()
    wait_for(lambda: source.describe()["extended_keys"], 5, "the announcement")
    the_input(source).text("aB?\n")
    shift, a, b, slash, enter = (KEYS[c].qnum for c in ("ShiftLeft", "KeyA", "KeyB", "Slash", "Enter"))
    presses = [(a, True), (a, False)]
    presses += [(shift, True), (b, True), (b, False), (shift, False)]
    presses += [(shift, True), (slash, True), (slash, False), (shift, False)]
    presses += [(enter, True), (enter, False)]
    assert [e[2:] for e in recorded(server, len(presses))] == presses


def test_with_caps_lock_lit_shift_is_what_makes_a_letter_small():
    with FakeVncServer(*SIZE, leds=rfb.LED_CAPS_LOCK) as server:
        source = QemuVncSource(path=server.path)
        source.start(Sink(), None, 5.0, codec="mjpeg")
        try:
            wait_for(lambda: the_connection(source).leds and the_connection(source).ext_key, 5, "the LEDs")
            the_input(source).text("aA1")
            shift, a, one = (KEYS[c].qnum for c in ("ShiftLeft", "KeyA", "Digit1"))
            wanted = [(shift, True), (a, True), (a, False), (shift, False), (a, True), (a, False), (one, True)]
            assert [e[2:] for e in recorded(server, 8)][:7] == wanted
        finally:
            source.stop(2.0)


def test_text_that_cannot_be_typed_is_refused_before_anything_is(server, started):
    source, _ = started()
    with pytest.raises(InputError, match="US-layout ASCII.*'é'"):
        the_input(source).text("café")
    the_input(source).text("")
    time.sleep(0.2)
    assert server.events == []


def test_a_key_that_is_not_in_the_table_is_refused(server, started):
    source, _ = started()
    with pytest.raises(InputError, match="does not take the key F13"):
        the_input(source).keyboard("F13", True)


def test_release_lifts_the_keys_and_the_buttons_that_are_held(server, started):
    source, _ = started()
    wait_for(lambda: source.describe()["extended_keys"], 5, "the announcement")
    sink = the_input(source)
    sink.keyboard("ShiftLeft", True)
    sink.keyboard("KeyA", True)
    sink.keyboard("KeyB", True)
    sink.keyboard("KeyB", False)
    sink.pointer(mouse("down", 9, 9, 1), SIZE)
    sink.release()
    sink.release()  # nothing is held any more
    events = recorded(server, 8)
    assert events[5:] == [
        ("ext_key", 0, KEYS["KeyA"].qnum, False),
        ("ext_key", 0, KEYS["ShiftLeft"].qnum, False),
        ("pointer", 0, 9, 9),
    ]


def test_input_is_refused_once_the_capture_is_stopped(server, started):
    source, _ = started()
    sink = the_input(source)
    source.stop(2.0)
    with pytest.raises(InputError):
        sink.pointer(mouse("down", 1, 1, 1), SIZE)
    with pytest.raises(InputError):
        sink.text("a")
    sink.release()  # never raises


def test_only_a_mouse_at_a_position_is_taken(server, started):
    sink = the_input(started()[0])
    with pytest.raises(InputError):
        sink.pointer(PointerEvent("down", "touch", 1.0, 1.0), SIZE)
    with pytest.raises(InputError):
        sink.pointer(PointerEvent("move", "mouse", None, None, dx=3.0), SIZE)
    with pytest.raises(InputError):
        sink.key("HOME", "short")


class Stuck:
    """A connection whose first write does not return until it is let go: QEMU is not reading."""

    def __init__(self) -> None:
        self.ext_key = True
        self.leds = 0
        self.written: list[bytes] = []
        self.entered = threading.Event()
        self.let_go = threading.Event()
        self.failed: list[str] = []

    def send(self, data: bytes) -> None:
        self.entered.set()
        if not self.let_go.wait(10):
            raise OSError("timed out")
        self.written.append(data)

    def wait(self, seconds: float) -> bool:
        return False

    def fail(self, reason: str) -> None:
        self.failed.append(reason)


def test_while_qemu_is_behind_a_move_is_replaced_by_a_later_one_and_nothing_else_is_lost():
    stuck = Stuck()
    sink = QemuInputSink(stuck)  # ty: ignore[invalid-argument-type]
    sink.pointer(mouse("down", 1, 1, 1), SIZE)
    assert stuck.entered.wait(5)
    began = time.monotonic()
    for step in range(2, 50):
        sink.pointer(mouse("move", step, step, 1), SIZE)
    sink.keyboard("KeyA", True)
    sink.pointer(mouse("move", 60, 40, 1), SIZE)
    sink.pointer(mouse("up", 60, 40, 0), SIZE)
    sink.pointer(mouse("move", 3, 3, 0), SIZE)
    assert time.monotonic() - began < 1.0, "no call waits for QEMU"
    assert sink.stats()["queued"] == 5 and sink.stats()["coalesced"] == 48
    stuck.let_go.set()
    wait_for(lambda: len(stuck.written) == 5, 5, "the queue to drain")
    left = rfb.BUTTON_LEFT
    assert stuck.written == [
        rfb.pointer_event(left, 1, 1),
        rfb.ext_key_event(0, KEYS["KeyA"].qnum, True),
        rfb.pointer_event(left, 60, 40),  # the newest of the drag, never ahead of the key that was sent before it
        rfb.pointer_event(0, 60, 40),
        rfb.pointer_event(0, 3, 3),  # a move after the release is not one of the drag: it replaced nothing
    ]
    sink.close(1.0)


def test_a_write_that_fails_gives_the_connection_up():
    stuck = Stuck()
    sink = QemuInputSink(stuck)  # ty: ignore[invalid-argument-type]
    stuck.send = lambda data: (_ for _ in ()).throw(OSError("broken pipe"))  # ty: ignore[invalid-assignment]
    sink.keyboard("KeyA", True)
    wait_for(lambda: stuck.failed, 5, "the failure")
    assert stuck.failed == ["QEMU stopped reading its VNC connection"]
    with pytest.raises(InputError):
        sink.keyboard("KeyA", False)


def test_a_text_is_written_a_character_at_a_time():
    stuck = Stuck()
    stuck.let_go.set()
    waits: list[float] = []
    stuck.wait = lambda seconds: bool(waits.append(seconds))  # ty: ignore[invalid-assignment]
    sink = QemuInputSink(stuck)  # ty: ignore[invalid-argument-type]
    sink.text("aB")
    wait_for(lambda: len(stuck.written) == 2, 5, "both characters")
    assert len(stuck.written[0]) == 2 * 12 and len(stuck.written[1]) == 4 * 12
    assert struct.unpack(">BBHII", stuck.written[0][:12]) == (255, 0, 1, 0, KEYS["KeyA"].qnum)
    assert waits == pytest.approx([2 * 0.012, 4 * 0.012])
    sink.close(1.0)


def test_a_key_and_a_button_still_down_when_the_capture_stops_are_let_go_of_first(server, started):
    """The machine runs on after the capture: a key nobody released would stay down in it, and repeat."""
    source, _ = started()
    wait_for(lambda: source.describe()["extended_keys"], 5, "the announcement")
    sink = the_input(source)
    sink.keyboard("ShiftLeft", True)
    sink.keyboard("KeyA", True)
    sink.pointer(mouse("down", 10, 20, buttons=1), SIZE)
    assert len(recorded(server, 3)) == 3
    source.stop(2.0)
    assert recorded(server, 6)[3:] == [
        ("ext_key", 0, 0x1E, False),
        ("ext_key", 0, 0x2A, False),
        ("pointer", 0, 10, 20),
    ]
