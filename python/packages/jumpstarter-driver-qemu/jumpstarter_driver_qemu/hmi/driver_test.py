"""``QemuHmi`` through Jumpstarter's own client and router, against a fake VNC server: the interface's conformance
suite, then what is the QEMU HMI's own."""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from jumpstarter_driver_hmi.client import HmiClient
from jumpstarter_driver_hmi.testing import HmiConformance
from jumpstarter_driver_hmi.testing.conformance import media, wait_for
from PIL import Image

from ..driver import Qemu
from .driver import QemuHmi
from .fakes import FakeVncServer, hmi_events
from .keys import KEYS
from jumpstarter.common.utils import serve


def machine_for(server: FakeVncServer, **options) -> Qemu:
    """A machine whose VNC socket is the fake's (as in sidecar mode, where the sockets are beside the launcher's)."""
    return Qemu(hmi=options, launcher_socket=str(Path(server.path).parent / "launcher.sock"))


def hmi_of(machine: Qemu) -> QemuHmi:
    child = machine.children["hmi"]
    assert isinstance(child, QemuHmi)
    return child


# -- the interface's conformance suite -----------------------------------------------------------------------------


class _Conformance(HmiConformance):
    """What every HMI must do, run against a fake VNC server whose screen is never still."""

    #: The fake records RFB pointer and key messages: mouse events and key events can be told from them. A text
    #: arrives as the key presses that type it, which is what is reported.
    reports = ("pointer", "keyboard")

    def options(self) -> dict:
        """The HMI's options for this kind of HMI."""
        return {"max_fps": 60}

    @pytest.fixture(autouse=True)
    def _fakes(self):
        self.servers: list[FakeVncServer] = []
        yield
        for server in self.servers:
            server.close()

    def make_driver(self):
        server = FakeVncServer(160, 120, animate=True)
        self.servers.append(server)
        return hmi_of(machine_for(server, **self.options()))

    def input_events(self, driver):
        return hmi_events(self.servers[-1])

    def change_picture(self, driver):
        self.servers[-1].resize(200, 100)
        return True


class TestQemuHmi(_Conformance):
    """The QEMU HMI is an HMI: it passes the suite every implementation passes."""


class TestQemuHmiViewOnly(_Conformance):
    """So is one of a machine with no input devices: the suite skips what a view-only HMI does not take."""

    def options(self):
        return {"max_fps": 60, "hid": "none"}


class TestQemuHmiDefaults(_Conformance):
    """And with every option left alone (15 pictures a second)."""

    def options(self):
        return {}


# -- the HMI of a machine ------------------------------------------------------------------------------------------


@pytest.fixture
def server():
    with FakeVncServer(160, 120) as fake:
        yield fake


def test_the_client_is_the_generic_hmi_client(server):
    driver = hmi_of(machine_for(server))
    assert QemuHmi.client() == "jumpstarter_driver_hmi.client.HmiClient" and driver.driver_type == "hmi"
    with serve(driver) as client:
        assert isinstance(client, HmiClient)


def test_what_it_declares(server):
    info = hmi_of(machine_for(server)).hmi_info()
    assert (info["codecs"], info["codec"], info["recording"]) == (["mjpeg"], "mjpeg", False)
    assert info["quality"] == {"adjustable": False, "auto": False, "levels": []}
    declared = info["input"]
    assert declared["pointer"] == {
        "kinds": ["mouse"],
        "absolute": True,
        "relative": False,
        "buttons": True,
        "wheel": True,
        "max_contacts": 1,
    }
    assert declared["keyboard"] == {"codes": list(KEYS), "text": True, "layout": "us"}
    assert (declared["keys"], declared["hard_keys"], declared["rotaries"]) == ([], [], [])


def test_nothing_is_connected_until_the_stream_starts(server):
    driver = hmi_of(machine_for(server))
    assert driver.status()["state"] == "stopped" and driver.hmi_info()["width"] is None
    assert server.connections == 0
    driver.close()


def test_video_is_the_machines_screen_as_jpegs(server):
    server.fill((20, 40, 220))
    with serve(hmi_of(machine_for(server))) as client, client.video(timeout=10) as video:
        header = video.header
        assert (header["codec"], header["format"], header["width"], header["height"]) == ("mjpeg", "jpeg", 160, 120)
        assert header["fps"] == 15 and header["input"] == "stream"
        image = Image.open(io.BytesIO(media(video)[0][8:])).convert("RGB")
        assert image.size == (160, 120)
        pixel = image.getpixel((80, 60))
        assert isinstance(pixel, tuple) and all(abs(a - b) < 12 for a, b in zip(pixel, (20, 40, 220), strict=True))
        status = client.status()
        assert status["state"] == "running" and status["stream"]["keyframe_cost"] == "none"
        assert status["device"]["settings"] == {"max_fps": 15, "jpeg_quality": 80, "control": True}
        assert client.hmi_info()["width"] == 160


def test_a_viewer_of_a_still_screen_gets_the_last_picture_at_once(server):
    with serve(hmi_of(machine_for(server))) as client, client.video(timeout=10) as first:
        media(first)
        time.sleep(0.5)  # nothing changes
        with client.video(timeout=10) as second:
            assert media(second, timeout=5)[0][8:10] == b"\xff\xd8"


def test_a_still_screen_is_not_a_stall(server):
    driver = hmi_of(machine_for(server, stall_s=0.3))
    with serve(driver) as client, client.video(timeout=10) as video:
        media(video)
        time.sleep(2.5)  # several stall periods, and the watchdog looks once a second
        assert client.status()["state"] == "running" and server.connections == 1
        server.fill((250, 250, 250))
        assert media(video, timeout=5)


def test_powering_the_machine_off_ends_the_stream_and_powering_it_on_starts_it_again():
    first = FakeVncServer(160, 120)
    machine = machine_for(first)
    with serve(hmi_of(machine)) as client:
        with client.video(timeout=10) as video:
            media(video)
            first.close()  # QEMU exits

            def ended() -> bool:
                try:
                    return video.read_frame(1.0) is None
                except TimeoutError:
                    return False

            wait_for(ended, 10, "the end of the stream")
        wait_for(lambda: client.status()["state"] != "running", 10, "the HMI to say it is not running")
        assert "powered off" in (client.status()["error"] or "")
        with pytest.raises(Exception, match="power it on first"):
            client.start()
        # the machine comes back with a new QEMU on the same socket path
        again = FakeVncServer(160, 120)
        machine.launcher_socket = str(Path(again.path).parent / "launcher.sock")
        try:
            with client.video(timeout=10) as video:
                assert media(video)
        finally:
            again.close()


def test_input_reaches_the_guest_as_rfb_events(server):
    with serve(hmi_of(machine_for(server))) as client, client.video(timeout=10) as video, client.input() as stream:
        media(video)
        stream.pointer("down", 40, 30, kind="mouse", buttons=1)
        stream.pointer("up", 40, 30, kind="mouse")
        stream.pointer("wheel", 40, 30, kind="mouse", dy=-120)
        stream.keyboard("ControlRight", True)
        stream.keyboard("ControlRight", False)
        stream.send({"text": "A"})
        wait_for(lambda: len(server.events) >= 10, 10, "the events")
        assert server.events[:6] == [
            ("pointer", 1, 40, 30),
            ("pointer", 0, 40, 30),
            ("pointer", 8, 40, 30),
            ("pointer", 0, 40, 30),
            ("ext_key", 0, 0x9D, True),
            ("ext_key", 0, 0x9D, False),
        ]
        assert [e[2:] for e in server.events[6:10]] == [(0x2A, True), (0x1E, True), (0x1E, False), (0x2A, False)]
        stream.send({"text": "naïve"})
        assert "US-layout ASCII" in stream.read_error(10)
