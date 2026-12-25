"""The H.264 encoder: one decodable access unit a picture, key pictures on demand with their parameter sets, and an
even size for an odd display."""

from __future__ import annotations

import pytest
from jumpstarter_driver_hmi.hub.codecs import NAL_IDR, codec_string_of, nal_types, scan_unit

from . import h264
from .h264 import H264Encoder, even_size

pytestmark = pytest.mark.skipif(h264.encoder_name() is None, reason="PyAV with libx264 is not installed")

RED, GREEN, BLUE, WHITE = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)


def screen(width: int, height: int, quadrants=(RED, GREEN, BLUE, WHITE)) -> bytearray:
    """A framebuffer (blue, green, red, unused) with one color in each quarter."""
    pixels = bytearray(width * height * 4)
    for y in range(height):
        for x in range(width):
            red, green, blue = quadrants[(y >= height // 2) * 2 + (x >= width // 2)]
            pixels[(y * width + x) * 4 : (y * width + x) * 4 + 4] = bytes((blue, green, red, 0))
    return pixels


def decoded(units: list[bytes]) -> list:
    """The pictures a decoder makes of the units, as RGB images."""
    import av

    decoder = av.CodecContext.create("h264", "r")
    frames = [frame for unit in units for frame in decoder.decode(av.Packet(unit))]
    frames += decoder.decode(None)
    return [frame.to_image().convert("RGB") for frame in frames]


def near(pixel, rgb, by: int = 40) -> bool:
    return all(abs(a - b) <= by for a, b in zip(pixel, rgb, strict=True))


def test_the_encoder_is_libx264():
    assert h264.encoder_name() == "libx264"
    described = h264.describe()
    assert described is not None and described.startswith("libx264 (PyAV ")


def test_the_largest_even_size():
    assert even_size(720, 400) == (720, 400)
    assert even_size(721, 401) == (720, 400)
    assert even_size(161, 120) == (160, 120) and even_size(160, 119) == (160, 118)


def test_every_picture_in_is_one_unit_out_and_the_first_is_a_key_picture_with_its_parameter_sets():
    encoder = H264Encoder(160, 120, fps=15)
    pixels = screen(160, 120)
    units = []
    for index in range(6):
        pixels[index * 4 : index * 4 + 3] = b"\x80\x80\x80"  # something changes
        units.append(encoder.encode(pixels, index * 66_000))
    assert [key for _, key in units] == [True, False, False, False, False, False]
    first = scan_unit(units[0][0], "h264")
    assert first.idr and first.sps and first.pps and first.reference
    assert units[0][0][:4] == b"\x00\x00\x00\x01", "Annex-B: a start code first"
    assert nal_types(units[0][0])[:2] == [7, 8], "SPS and PPS are in front of the key picture"
    assert (codec_string_of(units[0][0], "h264") or "").startswith("avc1.6400")  # high profile, no constraints
    for unit, _ in units[1:]:
        scan = scan_unit(unit, "h264")
        assert scan.picture and not scan.idr and NAL_IDR not in nal_types(unit)
    assert (encoder.pictures, encoder.keys) == (6, 1)
    encoder.close()


def test_a_key_picture_is_made_when_asked_even_of_a_picture_that_did_not_change():
    encoder = H264Encoder(160, 120)
    pixels = screen(160, 120)
    kinds = [encoder.encode(pixels, index * 66_000, key=index in (0, 3, 4)) for index in range(7)]
    assert [key for _, key in kinds] == [True, False, False, True, True, False, False]
    for unit, key in kinds:
        scan = scan_unit(unit, "h264")
        assert scan.idr is key
        if key:
            assert scan.sps and scan.pps and nal_types(unit)[:2] == [7, 8], "every key picture has its parameter sets"
    # a decoder that starts at the later key picture needs nothing that came before it
    assert len(decoded([unit for unit, _ in kinds[3:]])) == 4


def test_what_it_encodes_is_the_screen():
    encoder = H264Encoder(160, 120, crf=18)
    first, _ = encoder.encode(screen(160, 120), 0)
    second, _ = encoder.encode(screen(160, 120, (WHITE, BLUE, GREEN, RED)), 66_000)
    before, after = decoded([first, second])
    assert before.size == after.size == (160, 120)
    for image, colors in ((before, (RED, GREEN, BLUE, WHITE)), (after, (WHITE, BLUE, GREEN, RED))):
        for (x, y), color in zip(((40, 30), (120, 30), (40, 90), (120, 90)), colors, strict=True):
            assert near(image.getpixel((x, y)), color), (x, y, image.getpixel((x, y)), color)


@pytest.mark.parametrize(("width", "height"), [(161, 120), (160, 119), (163, 121), (100, 75)])
def test_an_odd_display_is_encoded_without_its_last_column_or_row(width, height):
    encoder = H264Encoder(width, height)
    assert encoder.source_size == (width, height) and encoder.size == (width & ~1, height & ~1)
    unit, key = encoder.encode(screen(width, height), 0, key=True)
    (image,) = decoded([unit])
    assert key and image.size == encoder.size
    # the picture is the display's top left, not the display scaled: the quarters are where they were
    assert near(image.getpixel((10, 10)), RED) and near(image.getpixel((image.size[0] - 10, 10)), GREEN)
    assert near(image.getpixel((10, image.size[1] - 10)), BLUE)
    assert near(image.getpixel((image.size[0] - 10, image.size[1] - 10)), WHITE)


def test_the_stream_says_how_its_colors_were_made():
    """The conversion from RGB is BT.601, limited range, whatever the size: the stream says so, as a decoder would
    otherwise take a large picture for BT.709."""
    import av

    unit, _ = H264Encoder(1920, 1080).encode(bytes((30, 200, 240, 0)) * (1920 * 1080), 0)
    decoder = av.CodecContext.create("h264", "r")
    (frame,) = [*decoder.decode(av.Packet(unit)), *decoder.decode(None)]
    assert (int(frame.colorspace), int(frame.color_range)) == (6, 1)  # SMPTE 170M; MPEG (limited) range
    assert near(frame.to_image().convert("RGB").getpixel((960, 540)), (240, 200, 30), 12)


def test_a_lower_crf_is_a_bigger_and_better_picture():
    import os

    noise = bytearray(os.urandom(160 * 120 * 4))
    sizes = [len(H264Encoder(160, 120, crf=crf).encode(noise, 0)[0]) for crf in (10, 40)]
    assert sizes[0] > 2 * sizes[1]


def test_times_that_do_not_advance_are_moved_on():
    encoder = H264Encoder(160, 120)
    pixels = screen(160, 120)
    units = [encoder.encode(pixels, ts)[0] for ts in (1000, 1000, 500, 2000)]
    assert len(decoded(units)) == 4


def test_what_cannot_be_encoded_is_refused():
    with pytest.raises(RuntimeError, match="too small"):
        H264Encoder(8, 300)
    encoder = H264Encoder(160, 120)
    with pytest.raises(ValueError, match="not the size"):
        encoder.encode(bytes(160 * 100 * 4), 0)
    encoder.close()
    encoder.close()
    with pytest.raises(RuntimeError, match="closed"):
        encoder.encode(screen(160, 120), 0)


def test_without_pyav_there_is_no_encoder(monkeypatch):
    import sys

    h264.encoder_name.cache_clear()
    monkeypatch.setitem(sys.modules, "av", None)
    try:
        assert h264.encoder_name() is None and h264.describe() is None
        with pytest.raises(RuntimeError, match="no H.264 encoder"):
            H264Encoder(160, 120)
    finally:
        h264.encoder_name.cache_clear()
