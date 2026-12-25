"""``QemuVncSource`` in H.264 against a fake VNC server: the codec line of the stream's own SPS, key pictures at the
start, on demand, by the interval and after a resize, an even picture of an odd display, and both codecs in turn."""

from __future__ import annotations

import threading
import time

import pytest
from jumpstarter_driver_hmi.hub.codecs import codec_string_of, scan_unit
from jumpstarter_driver_hmi.testing.conformance import wait_for

from . import h264
from .fakes import FakeVncServer
from .h264_test import decoded, near
from .source import QemuVncSource
from .source_test import SIZE, Sink, server, started  # noqa: F401 - the fixtures

pytestmark = pytest.mark.skipif(h264.encoder_name() is None, reason="PyAV with libx264 is not installed")


def keys(sink: Sink) -> list[bool]:
    return [bool(idr) for idr, _ in sink.flags]


def units(sink: Sink) -> list[bytes]:
    return [unit for _, unit in sink.pictures]


def test_h264_is_the_default_and_a_key_picture_is_cheap():
    source = QemuVncSource(path="/nonexistent")
    caps = source.capabilities()
    assert (caps.codecs, caps.keyframe_cost, caps.quality) == (("h264", "mjpeg"), "cheap", None)
    assert not source.request_keyframe(), "nothing is running"


def test_the_codec_line_comes_with_the_first_key_picture_and_names_its_sps(server, started):  # noqa: F811
    server.fill((200, 30, 30))
    source, sink = started(codec="h264")
    wait_for(lambda: sink.pictures, 5, "the first picture")
    (line,) = sink.lines
    unit = sink.pictures[0][1]
    scan = scan_unit(unit, "h264")
    assert scan.idr and scan.sps and scan.pps and sink.flags[0] == (True, True)
    assert line.codec == codec_string_of(unit, "h264") and line.codec.startswith("avc1.64")
    assert (line.width, line.height, line.fps, line.input, line.family) == (64, 48, 60, "stream", "h264")
    (image,) = decoded([unit])
    assert image.size == SIZE and near(image.getpixel((32, 24)), (200, 30, 30))
    described = source.describe()
    assert described["codec"] == "h264" and described["encoder"].startswith("libx264 (PyAV ")
    assert (described["pictures"], described["key_pictures"]) == (1, 1)
    assert source.capabilities().keyframe_cost == "cheap"


def test_a_change_is_a_picture_that_builds_on_the_last_and_a_still_screen_is_none(server, started):  # noqa: F811
    source, sink = started(codec="h264")
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    time.sleep(0.3)
    assert len(sink.pictures) == 1, "a still screen sends nothing"
    assert source.on_stall(20.0, 1) == "wait"
    server.fill((0, 0, 250), 16, 8, 32, 32)
    wait_for(lambda: len(sink.pictures) == 2, 5, "the changed picture")
    assert keys(sink) == [True, False] and len(sink.lines) == 1
    images = decoded(units(sink))
    assert near(images[1].getpixel((32, 24)), (0, 0, 250), 60) and near(images[1].getpixel((2, 44)), (0, 0, 0), 60)
    stamps = [ts for ts, _ in sink.pictures]
    assert stamps == sorted(stamps)


def test_a_key_picture_of_a_still_screen_is_made_at_once_when_asked(server, started):  # noqa: F811
    server.fill((30, 200, 30))
    source, sink = started(codec="h264", max_fps=2)
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    time.sleep(0.4)
    assert len(sink.pictures) == 1
    began = time.monotonic()
    assert source.request_keyframe() is True
    assert time.monotonic() - began < 0.05, "asking never blocks"
    wait_for(lambda: len(sink.pictures) == 2, 1, "the key picture that was asked for")
    assert time.monotonic() - began < 0.5, "at once, whatever max_fps is and though nothing changed"
    unit = sink.pictures[1][1]
    scan = scan_unit(unit, "h264")
    assert keys(sink) == [True, True] and scan.sps and scan.pps and len(sink.lines) == 1
    (image,) = decoded([unit])  # it needs nothing that came before it
    assert image.size == SIZE and near(image.getpixel((10, 10)), (30, 200, 30))
    time.sleep(0.3)
    assert len(sink.pictures) == 2, "one request, one key picture"
    assert server.requests == {"full": 1, "incremental": 1}, "no update was asked of the server for it"
    # and the stream goes on from it
    server.fill((200, 200, 30))
    wait_for(lambda: len(sink.pictures) == 3, 5, "the next change")
    assert keys(sink) == [True, True, False]
    assert near(decoded(units(sink)[1:])[-1].getpixel((10, 10)), (200, 200, 30))


def test_requests_faster_than_the_reader_takes_them_are_merged_and_none_blocks(server, started):  # noqa: F811
    source, sink = started(codec="h264")
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    began = time.monotonic()
    for _ in range(20_000):  # far more than the wake's socket holds: a wake that is not taken yet is enough
        assert source.request_keyframe()
    assert time.monotonic() - began < 2.0
    time.sleep(0.3)
    made = len(sink.pictures)
    assert 2 <= made < 5_000 and all(keys(sink)), "a request made while a key picture is encoded is that picture's"
    time.sleep(0.3)
    assert len(sink.pictures) == made, "and nothing is made once nothing is asked"


def test_key_pictures_come_by_the_interval_while_pictures_are_produced():
    with FakeVncServer(*SIZE, animate=True) as fake:
        source = QemuVncSource(path=fake.path, max_fps=30, idr_interval_s=0.3)
        sink = Sink()
        source.start(sink, None, 5.0, codec="h264")
        try:
            time.sleep(1.5)
        finally:
            source.stop(2.0)
        kinds = keys(sink)
        assert kinds[0] and 4 <= sum(kinds) <= 7 and len(kinds) > 20, kinds
        for (_, unit), key in zip(sink.pictures, kinds, strict=True):
            scan = scan_unit(unit, "h264")
            assert scan.idr is key and (not key or (scan.sps and scan.pps))
        assert len(decoded(units(sink))) == len(kinds)
        assert source.describe()["key_pictures"] == sum(kinds)


def test_a_new_size_is_a_new_encoder_a_new_codec_line_and_a_key_picture(server, started):  # noqa: F811
    source, sink = started(codec="h264")
    wait_for(lambda: len(sink.pictures) == 1, 5, "the first picture")
    server.resize(80, 60)
    server.fill((10, 220, 10))
    wait_for(lambda: len(sink.pictures) >= 2, 5, "the picture of the new size")
    assert [(line.width, line.height) for line in sink.lines] == [(64, 48), (80, 60)]
    assert keys(sink)[1] is True
    (image,) = decoded([sink.pictures[1][1]])
    assert image.size == (80, 60) and near(image.getpixel((70, 50)), (10, 220, 10))
    assert source.native_size() == (80, 60)


@pytest.mark.parametrize(("width", "height"), [(65, 48), (64, 49), (67, 51)])
def test_an_odd_display_is_a_picture_of_the_largest_even_size(width, height):
    with FakeVncServer(width, height) as fake:
        fake.fill((40, 40, 220))
        source = QemuVncSource(path=fake.path)
        sink = Sink()
        source.start(sink, None, 5.0, codec="h264")
        try:
            wait_for(lambda: sink.pictures, 5, "the first picture")
        finally:
            source.stop(2.0)
        even = (width & ~1, height & ~1)
        assert (sink.lines[0].width, sink.lines[0].height) == even
        (image,) = decoded(units(sink))
        assert image.size == even and near(image.getpixel((even[0] - 2, even[1] - 2)), (40, 40, 220))
        assert source.native_size() == (width, height), "the display is what it is"


def test_the_two_codecs_in_turn_on_one_source(server, started):  # noqa: F811
    server.fill((220, 220, 220))
    source, first = started(codec="h264")
    wait_for(lambda: first.pictures, 5, "an H.264 picture")
    for codec, cost in (("mjpeg", "none"), ("h264", "cheap"), ("mjpeg", "none")):
        source.stop(2.0)
        sink = Sink()
        source.start(sink, None, 5.0, codec=codec)
        wait_for(lambda sink=sink: sink.pictures, 5, f"a picture in {codec}")
        assert sink.lines[0].family == codec and source.describe()["codec"] == codec
        assert source.capabilities().keyframe_cost == cost
        unit = sink.pictures[0][1]
        image = sink.image(0) if codec == "mjpeg" else decoded([unit])[0]
        assert image.size == SIZE and near(image.getpixel((5, 5)), (220, 220, 220))
        assert source.request_keyframe() is (codec == "h264")


def test_stop_frees_the_encoder_and_the_reader(server, started):  # noqa: F811
    source, sink = started(codec="h264")
    wait_for(lambda: sink.pictures, 5, "the first picture")
    assert source.request_keyframe()
    source.stop(2.0)
    assert not source.alive and not source.request_keyframe() and sink.ends == []
    assert not [t for t in threading.enumerate() if t.name == "qemu-hmi-vnc" and t.is_alive()]
    made = len(sink.pictures)
    time.sleep(0.2)
    assert len(sink.pictures) == made


def test_when_qemu_exits_an_h264_capture_ends_and_says_why(server, started):  # noqa: F811
    source, sink = started(codec="h264")
    wait_for(lambda: sink.pictures, 5, "the first picture")
    server.close()
    wait_for(lambda: sink.ends, 5, "the end of the capture")
    assert sink.ends == ["QEMU closed its VNC server (the machine was powered off)"]
    wait_for(lambda: not source.alive, 5, "the reader to end")
    assert not source.request_keyframe()
