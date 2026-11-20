"""``QemuHmi`` through Jumpstarter's own client and router, against a fake VNC server: the interface's conformance
suite, then what is the QEMU HMI's own."""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from jumpstarter_driver_hmi.client import HmiClient
from jumpstarter_driver_hmi.hub.codecs import scan_unit
from jumpstarter_driver_hmi.testing import HmiConformance
from jumpstarter_driver_hmi.testing.conformance import media, wait_for
from PIL import Image

from ..driver import Qemu
from . import h264
from .driver import QemuHmi
from .fakes import FakeVncServer, hmi_events
from .h264_test import decoded, near
from .keys import KEYS
from jumpstarter.common.utils import serve


def machine_for(server: FakeVncServer, **options) -> Qemu:
    """A machine whose VNC socket is the fake's (as in sidecar mode, where the sockets are beside the launcher's)."""
    return Qemu(hmi=options, launcher_socket=str(Path(server.path).parent / "launcher.sock"))


needs_h264 = pytest.mark.skipif(h264.encoder_name() is None, reason="PyAV with libx264 is not installed")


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
    #: The fake display's size.
    display = (160, 120)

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
        server = FakeVncServer(*self.display, animate=True)
        self.servers.append(server)
        return hmi_of(machine_for(server, **self.options()))

    def input_events(self, driver):
        return hmi_events(self.servers[-1])

    def change_picture(self, driver):
        self.servers[-1].resize(200, 100)
        return True


class TestQemuHmi(_Conformance):
    """The QEMU HMI is an HMI: it passes the suite every implementation passes, in H.264 where the exporter has the
    encoder (its default) and in MJPEG where it has not."""


class TestQemuHmiMjpeg(_Conformance):
    """So is one that is told to make MJPEG."""

    def options(self):
        return {"max_fps": 60, "codec": "mjpeg"}


class TestQemuHmiOddDisplay(_Conformance):
    """And one of a display with an odd width and height, whose H.264 picture is a pixel smaller each way."""

    display = (161, 121)


class TestQemuHmiViewOnly(_Conformance):
    """And one of a machine with no input devices: the suite skips what a view-only HMI does not take."""

    def options(self):
        return {"max_fps": 60, "hid": "none"}


class TestQemuHmiDefaults(_Conformance):
    """And with every option left alone (15 pictures a second)."""

    def options(self):
        return {}


class TestQemuHmiWithoutTheEncoder(_Conformance):
    """And on an exporter whose PyAV is missing or has no libx264: MJPEG is all it declares."""

    @pytest.fixture(autouse=True)
    def _no_encoder(self, monkeypatch):
        monkeypatch.setattr("jumpstarter_driver_qemu.hmi.h264.encoder_name", lambda: None)

    def test_it_declares_mjpeg_only(self, hmi):
        info = hmi.hmi_info()
        assert (info["codecs"], info["codec"], info["recording"]) == (["mjpeg"], "mjpeg", False)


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


@needs_h264
def test_what_it_declares(server):
    info = hmi_of(machine_for(server)).hmi_info()
    assert (info["codecs"], info["codec"], info["recording"]) == (["h264", "mjpeg"], "h264", True)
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
    mjpeg = hmi_of(machine_for(server, codec="mjpeg")).hmi_info()
    assert (mjpeg["codecs"], mjpeg["codec"], mjpeg["recording"]) == (["h264", "mjpeg"], "mjpeg", False)


def test_without_the_encoder_it_declares_mjpeg_and_h264_cannot_be_asked_for(server, monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_qemu.hmi.h264.encoder_name", lambda: None)
    info = hmi_of(machine_for(server)).hmi_info()
    assert (info["codecs"], info["codec"], info["recording"]) == (["mjpeg"], "mjpeg", False)
    with serve(hmi_of(machine_for(server))) as client, client.video(timeout=10) as video:
        assert video.header["codec"] == "mjpeg" and client.status()["device"]["encoder"] == "Pillow (JPEG)"
        with pytest.raises(ValueError, match="produces mjpeg, not"):
            client.start(codec="h264")
    configured = hmi_of(machine_for(server, codec="h264"))  # accepted when configured: the encoder is asked for later
    with pytest.raises(Exception, match="produces mjpeg, not"):
        configured.start()


def test_nothing_is_connected_until_the_stream_starts(server):
    driver = hmi_of(machine_for(server))
    assert driver.status()["state"] == "stopped" and driver.hmi_info()["width"] is None
    assert server.connections == 0
    driver.close()


def test_video_is_the_machines_screen_as_jpegs_when_asked(server):
    server.fill((20, 40, 220))
    with serve(hmi_of(machine_for(server, codec="mjpeg"))) as client, client.video(timeout=10) as video:
        header = video.header
        assert (header["codec"], header["format"], header["width"], header["height"]) == ("mjpeg", "jpeg", 160, 120)
        assert header["fps"] == 15 and header["input"] == "stream"
        image = Image.open(io.BytesIO(media(video)[0][8:])).convert("RGB")
        assert image.size == (160, 120)
        pixel = image.getpixel((80, 60))
        assert isinstance(pixel, tuple) and all(abs(a - b) < 12 for a, b in zip(pixel, (20, 40, 220), strict=True))
        status = client.status()
        assert status["state"] == "running" and status["stream"]["keyframe_cost"] == "none"
        assert status["device"]["encoder"] == "Pillow (JPEG)"
        assert client.hmi_info()["width"] == 160


@needs_h264
def test_video_is_the_machines_screen_in_h264_by_default(server):
    server.fill((20, 40, 220))
    with serve(hmi_of(machine_for(server))) as client, client.video(timeout=10) as video:
        header = video.header
        assert header["codec"].startswith("avc1.64") and header["format"] == "annexb"
        assert (header["width"], header["height"], header["fps"], header["input"]) == (160, 120, 15, "stream")
        unit = media(video)[0][8:]
        scan = scan_unit(unit, "h264")
        assert scan.idr and scan.sps and scan.pps
        (image,) = decoded([unit])
        assert image.size == (160, 120)
        assert all(abs(a - b) < 40 for a, b in zip(image.getpixel((80, 60)), (20, 40, 220), strict=True))
        status = client.status()
        assert status["state"] == "running" and status["stream"]["keyframe_cost"] == "cheap"
        assert status["device"]["encoder"].startswith("libx264") and status["device"]["codec"] == "h264"
        assert status["device"]["settings"] == {
            "max_fps": 15,
            "jpeg_quality": 80,
            "h264_crf": 23,
            "idr_interval_s": 2.0,
            "control": True,
        }
        info = client.hmi_info()
        assert (info["width"], info["height"], info["codec"], info["recording"]) == (160, 120, "h264", True)


@needs_h264
def test_a_viewer_that_joins_a_still_h264_display_is_given_a_key_picture_at_once(server):
    """Nothing changes on the screen, so nothing is encoded: the key picture a late viewer starts at is asked of the
    source, which makes it of the framebuffer as it is."""
    server.fill((200, 120, 20))
    driver = hmi_of(machine_for(server))
    with serve(driver) as client, client.video(timeout=10) as first:
        media(first)
        time.sleep(2.6)  # longer than a key picture stays fresh, and than the interval between key pictures
        assert driver.status()["device"]["pictures"] == 1, "a still display produced nothing more"
        began = time.monotonic()
        with client.video(timeout=10) as second:
            unit = media(second, timeout=5)[0][8:]
            waited = time.monotonic() - began
            scan = scan_unit(unit, "h264")
            assert scan.idr and scan.sps and scan.pps
            (image,) = decoded([unit])
            assert image.size == (160, 120)
            assert all(abs(a - b) < 40 for a, b in zip(image.getpixel((80, 60)), (200, 120, 20), strict=True))
            assert waited < 1.5, f"the joiner waited {waited:.2f} s for its first picture"
        device = driver.status()["device"]
        assert (device["pictures"], device["key_pictures"]) == (2, 2), "the one key picture that was asked for"
        # the viewer that was there is sent it too, and its stream goes on
        assert scan_unit(media(first, timeout=5)[0][8:], "h264").idr


@needs_h264
def test_a_resync_on_a_still_h264_display_is_answered_with_a_key_picture(server):
    driver = hmi_of(machine_for(server))
    with serve(driver) as client, client.video(timeout=10) as video:
        media(video)
        time.sleep(2.6)
        began = time.monotonic()
        video.request_resync()
        unit = media(video, timeout=5)[0][8:]
        assert time.monotonic() - began < 1.5 and scan_unit(unit, "h264").idr
        assert len(decoded([unit])) == 1


@needs_h264
def test_the_codec_is_switched_both_ways_on_a_running_still_stream(server):
    server.fill((90, 160, 230))
    driver = hmi_of(machine_for(server))
    with serve(driver) as client, client.video(timeout=10) as video:
        assert video.header["codec"].startswith("avc1.") and scan_unit(media(video)[0][8:], "h264").idr
        for codec in ("mjpeg", "h264", "mjpeg", "h264"):
            client.start(codec=codec)
            unit = b""
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:  # the new codec line, then its first picture
                frame = video.read_frame(5.0)
                assert frame is not None
                if isinstance(frame, bytes) and video.header["format"] == ("jpeg" if codec == "mjpeg" else "annexb"):
                    unit = frame[8:]
                    break
            info, status = client.hmi_info(), client.status()
            assert (info["codec"], info["recording"]) == (codec, codec == "h264")
            assert status["device"]["codec"] == codec
            assert status["stream"]["keyframe_cost"] == ("cheap" if codec == "h264" else "none")
            image = Image.open(io.BytesIO(unit)).convert("RGB") if codec == "mjpeg" else decoded([unit])[0]
            assert image.size == (160, 120)
            assert near(image.getpixel((80, 60)), (90, 160, 230))
        assert server.connections == 5, "one connection a capture"


@needs_h264
def test_an_h264_stream_is_recorded():
    with (
        FakeVncServer(160, 120, animate=True) as moving,
        serve(hmi_of(machine_for(moving, max_fps=60))) as client,
        client.video(timeout=10) as video,
    ):
        media(video)
        assert client.start_recording(max_seconds=30)["active"]
        wait_for(lambda: client.recording_status()["frames"] >= 20, 10, "recorded frames")
        result = client.stop_recording()
        assert result["delivered"] and (result["width"], result["height"]) == (160, 120)
        assert b"avc1" in result["data"] and result["data"][4:8] == b"ftyp"


def test_a_viewer_of_a_still_mjpeg_screen_gets_the_last_picture_at_once(server):
    with serve(hmi_of(machine_for(server, codec="mjpeg"))) as client, client.video(timeout=10) as first:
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
