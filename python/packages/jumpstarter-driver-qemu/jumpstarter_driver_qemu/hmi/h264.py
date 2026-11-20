"""An H.264 encoder for a framebuffer: libx264, through PyAV, one access unit out for every picture in.

QEMU has no video encoder, so the exporter encodes the display itself. :class:`H264Encoder` takes the framebuffer as
the RFB client keeps it (four bytes a pixel: blue, green, red and one unused) and returns one Annex-B access unit for
each picture, at once: libx264 is set up with ``tune=zerolatency`` (no B-frames, no lookahead, no frames held back), so
what goes in comes out before the next picture, and with its parameter sets (SPS and PPS) in front of every key picture,
which is what the HMI's stream asks of a source. The quality is constant (``crf``), not the bit rate: a still screen
costs nearly nothing and a busy one what it needs.

**Key pictures are the caller's.** The encoder never makes one by its interval (the group of pictures is unbounded):
the caller asks for one with ``key=True``, at the start, when a viewer needs one and every few seconds while pictures
are produced.

**Even sizes.** H.264 with 4:2:0 chroma has even dimensions. A display with an odd width or height is encoded without
its last column or row: :attr:`H264Encoder.size` is the size of the picture that is encoded.

PyAV is imported only when an encoder is probed for or made (:func:`encoder_name`), never when this module is: an
exporter without it, or whose PyAV has no libx264, has no H.264 and says so.
"""

from __future__ import annotations

import functools
import logging
from fractions import Fraction
from typing import Any

log = logging.getLogger(__name__)

#: The one encoder used. PyAV's wheels carry it; other H.264 encoders an FFmpeg may have (VideoToolbox, OpenH264) take
#: other options and give other streams, and are not tried.
ENCODER = "libx264"
#: Fast enough to be far below a picture's interval, and about a third of the bytes of ``ultrafast``. It gives the
#: High profile, which is why no profile is asked for (some PyAV builds refuse the option).
PRESET = "veryfast"
#: Bytes of one pixel of the framebuffer.
_BYTES_PER_PIXEL = 4
#: The smallest picture libx264 is asked for.
_MIN_SIDE = 16


@functools.cache
def encoder_name() -> str | None:
    """The H.264 encoder this exporter has (``libx264``), or ``None``: PyAV is not installed, or has no libx264.

    Asked once; importing PyAV is what it costs.
    """
    try:
        import av

        av.Codec(ENCODER, "w")
    except Exception as e:  # noqa: BLE001 - PyAV missing, broken or built without libx264 all mean no H.264
        log.info("qemu hmi: no H.264 encoder (%s: %s): the stream is MJPEG", type(e).__name__, e)
        return None
    return ENCODER


def describe() -> str | None:
    """The encoder and the PyAV it comes from, for ``status()``; ``None`` when there is none."""
    if encoder_name() is None:
        return None
    import av

    return f"{ENCODER} (PyAV {av.__version__})"


def even_size(width: int, height: int) -> tuple[int, int]:
    """The largest even size inside ``width`` x ``height``: the picture H.264 can carry."""
    return width & ~1, height & ~1


class H264Encoder:
    """libx264 for pictures of one size. See the module documentation."""

    def __init__(self, width: int, height: int, *, fps: int = 15, crf: int = 23) -> None:
        """Open the encoder for a display of ``width`` x ``height``.

        Args:
            width: The display's width; the picture's is the even number at or below it.
            height: The display's height, likewise.
            fps: The most pictures a second, which the stream's level is chosen for.
            crf: libx264's constant rate factor, 0 (lossless) to 51 (worst).

        Raises:
            RuntimeError: If there is no H.264 encoder, or the display is too small for one.
        """
        if encoder_name() is None:
            raise RuntimeError("this exporter has no H.264 encoder (PyAV with libx264)")
        import av

        self._av: Any = av
        self.source_size = (width, height)
        self.size = even_size(width, height)
        if min(self.size) < _MIN_SIDE:
            raise RuntimeError(f"a display of {width}x{height} is too small for H.264")
        context: Any = av.CodecContext.create(ENCODER, "w")
        context.width, context.height = self.size
        context.pix_fmt = "yuv420p"
        context.time_base = Fraction(1, 1_000_000)
        context.framerate = Fraction(max(fps, 1), 1)
        # key pictures are forced by the caller: without this libx264 would add one every 250 pictures
        context.gop_size = 1 << 30
        context.options = {
            "preset": PRESET,
            "tune": "zerolatency",
            "crf": str(crf),
            "bf": "0",
            # say which matrix and range the conversion from RGB used: a decoder would otherwise guess by the size
            "x264-params": "colormatrix=smpte170m:fullrange=off",
        }
        # no global-header flag: the parameter sets are then in the stream, in front of every key picture
        self._context: Any = context
        self._last_pts = -1
        self.pictures = 0
        self.keys = 0

    def _frame(self, pixels: bytes | bytearray | memoryview) -> Any:
        """The framebuffer's top-left even-sized part as a frame of the encoder's pixel format."""
        width, height = self.size
        source_width, source_height = self.source_size
        if len(pixels) != source_width * source_height * _BYTES_PER_PIXEL:
            raise ValueError("the framebuffer is not the size the encoder was opened for")
        frame = self._av.VideoFrame(width, height, "bgr0")
        plane = frame.planes[0]
        stride = source_width * _BYTES_PER_PIXEL
        view = memoryview(pixels)
        if plane.line_size == stride:
            plane.update(view[: height * stride])
        else:  # an odd width, or a line the frame pads: row by row
            row = width * _BYTES_PER_PIXEL
            padding = bytes(plane.line_size - row)
            plane.update(b"".join(bytes(view[y * stride : y * stride + row]) + padding for y in range(height)))
        return frame.reformat(format="yuv420p")

    def encode(self, pixels: bytes | bytearray | memoryview, ts_us: int, *, key: bool = False) -> tuple[bytes, bool]:
        """Encode one picture of the display; ``(access unit, whether it is a key picture)``.

        Args:
            pixels: The framebuffer: ``source_size`` pixels of four bytes (blue, green, red, unused), row by row.
            ts_us: The picture's time in microseconds (one that is not after the last is moved past it).
            key: Make it a key picture (an IDR with its parameter sets in front).

        Raises:
            RuntimeError: If the encoder is closed, or gave no picture.
            ValueError: If ``pixels`` is not the size the encoder was opened for.
        """
        context = self._context
        if context is None:
            raise RuntimeError("the H.264 encoder is closed")
        frame = self._frame(pixels)
        self._last_pts = max(ts_us, self._last_pts + 1)
        frame.pts = self._last_pts
        frame.time_base = context.time_base
        if key:
            frame.pict_type = self._av.video.frame.PictureType.I
        packets = context.encode(frame)
        if not packets:
            raise RuntimeError("the H.264 encoder held a picture back")
        self.pictures += 1
        is_key = any(packet.is_keyframe for packet in packets)
        self.keys += is_key
        return b"".join(bytes(packet) for packet in packets), is_key

    def close(self) -> None:
        """Free the encoder. Idempotent."""
        self._context = None
