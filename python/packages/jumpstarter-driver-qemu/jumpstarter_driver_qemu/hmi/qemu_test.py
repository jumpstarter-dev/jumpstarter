"""``QemuVncSource`` against a real QEMU: SeaBIOS's screen as JPEGs, and a key that reaches the firmware.

The machine has no disk and nothing to boot: SeaBIOS draws its banner, offers its boot menu and waits. It is started
directly, with the input devices the ``hmi:`` option gives a machine (``hid: usb``), and is skipped where there is no
``qemu-system-x86_64``. No acceleration is asked for, so it runs anywhere QEMU does.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from jumpstarter_driver_hmi.testing.conformance import wait_for
from PIL import Image, ImageChops

from .driver import hid_devices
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
    """How many pixels of two pictures of one size differ by more than JPEG noise."""
    if a.size != b.size:
        return a.size[0] * a.size[1]
    return sum(ImageChops.difference(a, b).convert("L").point(lambda value: 255 if value > 64 else 0).histogram()[255:])


def settled(sink: Sink, quiet_s: float = 1.0, timeout: float = 15.0) -> Image.Image:
    """The picture once the screen has stopped changing by more than its cursor for ``quiet_s`` seconds."""
    deadline = time.monotonic() + timeout
    wait_for(lambda: sink.pictures, timeout, "a picture")
    reference, since = sink.image(), time.monotonic()
    while time.monotonic() - since < quiet_s:
        assert time.monotonic() < deadline, "the screen never settled"
        time.sleep(0.1)
        latest = sink.image()
        if differing(reference, latest) > A_LINE_OF_TEXT // 4:
            reference, since = latest, time.monotonic()
    return reference


def test_the_screen_of_seabios_is_a_jpeg_and_a_key_reaches_it(seabios):
    source = QemuVncSource(path=seabios, max_fps=15)
    sink = Sink()
    source.start(sink, None, 10.0, codec="mjpeg")
    try:
        before = settled(sink)
        # the picture: a codec line of the display's size, and a JPEG of it with SeaBIOS's text on it
        line = sink.lines[-1]
        assert (line.codec, line.width, line.height, line.fps) == ("mjpeg", *TEXT_MODE, 15)
        assert before.size == TEXT_MODE == source.native_size()
        assert io.BytesIO(sink.pictures[-1][1]).getvalue()[:2] == b"\xff\xd8"
        box = before.getbbox()
        assert box is not None and box[2] - box[0] > 100, "the banner and 'Press ESC for boot menu' are on the screen"
        assert differing(before, Image.new("RGB", TEXT_MODE)) > A_LINE_OF_TEXT
        assert source.alive and sink.ends == []
        # the keyboard: QEMU says it takes scancodes, and Escape opens the boot menu, which is more text
        assert source.describe()["extended_keys"] is True
        keyboard = source.input_sink()
        assert keyboard is not None
        keyboard.keyboard("Escape", True)
        keyboard.keyboard("Escape", False)
        wait_for(lambda: differing(before, sink.image()) > A_LINE_OF_TEXT, 10, "the boot menu to be drawn")
        assert sink.image().size == TEXT_MODE
    finally:
        source.stop(3.0)
    assert not source.alive and sink.ends == []
