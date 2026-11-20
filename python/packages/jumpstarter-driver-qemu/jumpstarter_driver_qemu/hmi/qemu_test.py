"""``QemuVncSource`` against a real QEMU: SeaBIOS's screen in H.264 and as JPEGs, and a key that reaches the firmware.

The machine has no disk and nothing to boot: SeaBIOS draws its banner, offers its boot menu and waits. It is started
directly, with the input devices the ``hmi:`` option gives a machine (``hid: usb``), and is skipped where there is no
``qemu-system-x86_64``. No acceleration is asked for, so it runs anywhere QEMU does.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from jumpstarter_driver_hmi.hub.codecs import codec_string_of, scan_unit
from jumpstarter_driver_hmi.testing.conformance import wait_for
from PIL import Image, ImageChops

from . import h264
from .driver import hid_devices
from .h264_test import decoded
from .source import QemuVncSource
from .source_test import Sink

QEMU = shutil.which("qemu-system-x86_64")
#: SeaBIOS's text screen on the standard VGA card.
TEXT_MODE = (720, 400)
#: Pixels that differ between two pictures of a text screen when a line of text was written; the blinking cursor is a
#: few dozen.
A_LINE_OF_TEXT = 400

pytestmark = pytest.mark.skipif(QEMU is None, reason="qemu-system-x86_64 is not installed")


@pytest.fixture
def seabios():
    """The VNC socket of a QEMU that sits in SeaBIOS, waiting 30 seconds for Escape before it gives up on booting."""
    assert QEMU is not None
    with tempfile.TemporaryDirectory(prefix="jq", dir="/tmp") as directory:  # a unix socket's path is short
        path = Path(directory) / "vnc"
        command = [QEMU, "-nodefaults", "-display", "none", "-vga", "std", "-vnc", f"unix:{path}"]
        for device in hid_devices("usb"):
            command += ["-device", device]
        command += ["-boot", "menu=on,splash-time=30000"]
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not path.exists():
                if process.poll() is not None:
                    assert process.stderr is not None
                    said = process.stderr.read().decode(errors="replace")
                    pytest.fail(f"QEMU did not start: {said}")  # ty: ignore[invalid-argument-type]
                assert time.monotonic() < deadline, "QEMU made no VNC socket"
                time.sleep(0.05)
            yield str(path)
        finally:
            process.kill()
            process.wait(10)
            assert process.stderr is not None
            process.stderr.close()


def differing(a: Image.Image, b: Image.Image) -> int:
    """How many pixels of two pictures of one size differ by more than a codec's noise."""
    if a.size != b.size:
        return a.size[0] * a.size[1]
    return sum(ImageChops.difference(a, b).convert("L").point(lambda value: 255 if value > 64 else 0).histogram()[255:])


class Screen:
    """The picture a sink's stream shows now: the last JPEG, or every H.264 unit so far decoded in order."""

    def __init__(self, sink: Sink, codec: str) -> None:
        self._sink = sink
        self._codec = codec
        self._decoder = None
        self._fed = 0
        self._image: Image.Image | None = None

    def image(self) -> Image.Image:
        if self._codec == "mjpeg":
            return self._sink.image()
        import av

        pictures = list(self._sink.pictures)
        for index in range(self._fed, len(pictures)):
            unit = pictures[index][1]
            if self._decoder is None or (self._sink.flags[index][0] and scan_unit(unit, "h264").sps):
                # a key picture may be of a new size: a decoder of its own, as a viewer's is after a new codec line
                self._decoder = av.CodecContext.create("h264", "r")
            for frame in self._decoder.decode(av.Packet(unit)):
                self._image = frame.to_image().convert("RGB")
        self._fed = len(pictures)
        assert self._image is not None
        return self._image


def settled(sink: Sink, screen: Screen, quiet_s: float = 1.0, timeout: float = 15.0) -> Image.Image:
    """The picture once the screen has stopped changing by more than its cursor for ``quiet_s`` seconds."""
    deadline = time.monotonic() + timeout
    wait_for(lambda: sink.pictures, timeout, "a picture")
    reference, since = screen.image(), time.monotonic()
    while time.monotonic() - since < quiet_s:
        assert time.monotonic() < deadline, "the screen never settled"
        time.sleep(0.1)
        latest = screen.image()
        if differing(reference, latest) > A_LINE_OF_TEXT // 4:
            reference, since = latest, time.monotonic()
    return reference


@pytest.mark.parametrize(
    "codec",
    [
        pytest.param(
            "h264",
            marks=pytest.mark.skipif(h264.encoder_name() is None, reason="PyAV with libx264 is not installed"),
        ),
        "mjpeg",
    ],
)
def test_the_screen_of_seabios_is_a_picture_and_a_key_reaches_it(seabios, codec):
    source = QemuVncSource(path=seabios, max_fps=15)
    sink = Sink()
    screen = Screen(sink, codec)
    source.start(sink, None, 10.0, codec=codec)
    try:
        before = settled(sink, screen)
        # the picture: a codec line of the display's size, and a picture of it with SeaBIOS's text on it
        line = sink.lines[-1]
        assert (line.family, line.width, line.height, line.fps) == (codec, *TEXT_MODE, 15)
        assert before.size == TEXT_MODE == source.native_size()
        if codec == "mjpeg":
            assert sink.pictures[-1][1][:2] == b"\xff\xd8"
        else:
            # the first unit of the display's final size is a key picture that decodes by itself to that size
            first = next(u for (_, u), (idr, _) in zip(sink.pictures, sink.flags, strict=True) if idr)
            scan = scan_unit(first, "h264")
            assert scan.idr and scan.sps and scan.pps
            assert codec_string_of(first, "h264") == sink.lines[0].codec
            assert decoded([first])[0].size == (sink.lines[0].width, sink.lines[0].height)
            latest_key = [u for (_, u), (idr, _) in zip(sink.pictures, sink.flags, strict=True) if idr][-1]
            assert codec_string_of(latest_key, "h264") == line.codec and line.codec.startswith("avc1.64")
        box = before.getbbox()
        assert box is not None and box[2] - box[0] > 100, "the banner and 'Press ESC for boot menu' are on the screen"
        assert differing(before, Image.new("RGB", TEXT_MODE)) > A_LINE_OF_TEXT
        assert source.alive and sink.ends == []
        if codec == "h264":
            # a key picture of the screen as it stands, on demand: it decodes by itself to what the stream shows
            made = len(sink.pictures)
            assert source.request_keyframe()
            wait_for(lambda: len(sink.pictures) > made and sink.flags[made][0], 2, "the key picture asked for")
            (alone,) = decoded([sink.pictures[made][1]])
            assert alone.size == TEXT_MODE and differing(before, alone) < A_LINE_OF_TEXT // 4
        # the keyboard: QEMU says it takes scancodes, and Escape opens the boot menu, which is more text
        assert source.describe()["extended_keys"] is True
        keyboard = source.input_sink()
        assert keyboard is not None
        keyboard.keyboard("Escape", True)
        keyboard.keyboard("Escape", False)
        wait_for(lambda: differing(before, screen.image()) > A_LINE_OF_TEXT, 10, "the boot menu to be drawn")
        assert screen.image().size == TEXT_MODE
    finally:
        source.stop(3.0)
    assert not source.alive and sink.ends == []
