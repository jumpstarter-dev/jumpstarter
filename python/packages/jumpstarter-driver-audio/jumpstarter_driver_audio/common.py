"""The data model of the audio interfaces.

Every audio backend, whatever the device speaks natively (ALSA, PulseAudio or
PipeWire in a virtual machine, an emulator's audio socket, a WebRTC track, a
sound card wired to a board), carries the same thing: uncompressed linear PCM,
described by an :class:`AudioFormat`.

Conventions, for every model in this module:

* Audio is linear PCM, little-endian, with the channels of one frame
  interleaved. A *frame* is one sample for each channel.
* Sample formats have the names that FFmpeg uses, which are mostly those of
  PulseAudio too: see :class:`SampleFormat`. ``s24le`` is packed in three
  bytes, which ALSA calls ``S24_3LE``. What ALSA calls ``S24_LE`` is 24 bits in
  four bytes: that is ``s24_32le`` here.
* Sample rates are in hertz, durations in seconds, sizes in bytes or frames.
* A format can name the position of each channel with a ``layout``, such as
  ``5.1``. Without one, the channels are in the order of WAVE files (front
  left, front right, front center, LFE, back left, back right, side left, side
  right), and for a microphone array, channel *n* is microphone *n*.
* Levels are in dBFS: decibels relative to full scale, where a sample of 1.0 is
  0 dBFS. Silence is ``-inf``.
"""

from __future__ import annotations

import math
import struct
import sys
from array import array
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from operator import mul
from pathlib import Path
from typing import Annotated, Any, BinaryIO

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_ALAW = 6
_WAVE_FORMAT_MULAW = 7
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_WAVE_SUBFORMAT = bytes.fromhex("000000001000800000aa00389b71")
"""What follows the format tag in the sub-format GUID of an extensible WAVE file."""

_RESAMPLER_ZEROS = 32
"""Zero crossings on each side of the resampling filter. With 32, a conversion
is flat to 0.44 of the lower sample rate and rejects what would alias."""


class StreamErrorCode(StrEnum):
    """Why the exporter refused a stream or ended it early."""

    REQUEST = "request"
    """The first line was not valid, or asked for a format the backend or its
    device does not support. The client raises ``ValueError``."""
    DEVICE = "device"
    """The device could not be opened, or failed while the stream was open."""
    STOPPED = "stopped"
    """``stop`` ended the feed."""
    REPLACED = "replaced"
    """A newer feed replaced this one."""


class AudioStreamError(RuntimeError):
    """A feed or a capture could not start, or ended before its time: the
    device failed, or the feed was stopped or replaced."""

    def __init__(self, message: str, code: StreamErrorCode | None = None) -> None:
        super().__init__(message)
        self.code = code
        """Why, as the exporter stated it; ``None`` if the stream broke with
        no answer from the exporter."""


class SampleFormat(StrEnum):
    """How one sample is stored. All formats are little-endian."""

    U8 = "u8"
    """Unsigned 8 bit, silence at 128."""
    S16LE = "s16le"
    """Signed 16 bit. The format of most speech pipelines."""
    S24LE = "s24le"
    """Signed 24 bit, packed in three bytes."""
    S24_32LE = "s24_32le"
    """Signed 24 bit in the low three bytes of four. What ALSA calls ``S24_LE``
    and PulseAudio ``s24-32le``: the format of many sound cards and codecs."""
    S32LE = "s32le"
    """Signed 32 bit."""
    F32LE = "f32le"
    """32 bit IEEE float, full scale at 1.0."""
    ALAW = "alaw"
    """G.711 A-law, 8 bit: telephony in Europe."""
    MULAW = "mulaw"
    """G.711 mu-law, 8 bit: telephony in North America and Japan. PulseAudio
    calls it ``ulaw``."""

    @property
    def sample_size(self) -> int:
        """Bytes in one sample."""
        return _SAMPLE_SIZES[self]


_SAMPLE_SIZES = {
    SampleFormat.U8: 1,
    SampleFormat.S16LE: 2,
    SampleFormat.S24LE: 3,
    SampleFormat.S24_32LE: 4,
    SampleFormat.S32LE: 4,
    SampleFormat.F32LE: 4,
    SampleFormat.ALAW: 1,
    SampleFormat.MULAW: 1,
}


class ChannelPosition(StrEnum):
    """Where the loudspeaker of a channel stands, or where a microphone points.
    The names are those of ALSA channel maps. The first eighteen are in the
    order, and have the meaning, of the channel mask of a WAVE file."""

    FL = "FL"
    """Front left."""
    FR = "FR"
    """Front right."""
    FC = "FC"
    """Front center. The position of a mono channel."""
    LFE = "LFE"
    """Low-frequency effects."""
    BL = "BL"
    """Back left."""
    BR = "BR"
    """Back right."""
    FLC = "FLC"
    """Front left of center."""
    FRC = "FRC"
    """Front right of center."""
    BC = "BC"
    """Back center."""
    SL = "SL"
    """Side left."""
    SR = "SR"
    """Side right."""
    TC = "TC"
    """Top center."""
    TFL = "TFL"
    """Top front left."""
    TFC = "TFC"
    """Top front center."""
    TFR = "TFR"
    """Top front right."""
    TBL = "TBL"
    """Top back left."""
    TBC = "TBC"
    """Top back center."""
    TBR = "TBR"
    """Top back right."""
    LFE2 = "LFE2"
    """A second low-frequency channel. This and the positions after it have no
    bit in the channel mask of a WAVE file."""
    FLW = "FLW"
    """Front left wide."""
    FRW = "FRW"
    """Front right wide."""
    TSL = "TSL"
    """Top side left."""
    TSR = "TSR"
    """Top side right."""


_MASK_ORDER = list(ChannelPosition)[:18]
_P = ChannelPosition

LAYOUTS: dict[str, tuple[ChannelPosition, ...]] = {
    "mono": (_P.FC,),
    "stereo": (_P.FL, _P.FR),
    "2.1": (_P.FL, _P.FR, _P.LFE),
    "3.0": (_P.FL, _P.FR, _P.FC),
    "quad": (_P.FL, _P.FR, _P.BL, _P.BR),
    "5.0": (_P.FL, _P.FR, _P.FC, _P.BL, _P.BR),
    "5.1": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR),
    "5.1(side)": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.SL, _P.SR),
    "7.1": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR, _P.SL, _P.SR),
    "5.1.2": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR, _P.TSL, _P.TSR),
    "5.1.4": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR, _P.TFL, _P.TFR, _P.TBL, _P.TBR),
    "7.1.2": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR, _P.SL, _P.SR, _P.TSL, _P.TSR),
    "7.1.4": (_P.FL, _P.FR, _P.FC, _P.LFE, _P.BL, _P.BR, _P.SL, _P.SR, _P.TFL, _P.TFR, _P.TBL, _P.TBR),
}
"""The layouts that have a name, in the order of WAVE files, which is also the
order of Android and of PulseAudio's and PipeWire's default maps."""


def _parse_layout(value: Any) -> Any:
    """A layout from its name (``"5.1"``) or its positions (``"FL+FR"``)."""
    if isinstance(value, str):
        return LAYOUTS.get(value.lower()) or [part.strip().upper() for part in value.replace(",", "+").split("+")]
    return value


def _layout_name(layout: tuple[ChannelPosition, ...]) -> str:
    return next((name for name, known in LAYOUTS.items() if known == layout), "+".join(layout))


Layout = Annotated[tuple[ChannelPosition, ...], BeforeValidator(_parse_layout)]
"""The position of each channel of a frame, in order. Written as a name of
:data:`LAYOUTS`, as positions joined by ``+``, or as a list of positions."""


_SAMPLE_PRECISION = {
    SampleFormat.U8: 8,
    SampleFormat.ALAW: 13,
    SampleFormat.MULAW: 14,
    SampleFormat.S16LE: 16,
    SampleFormat.S24LE: 24,
    SampleFormat.S24_32LE: 24,
    SampleFormat.F32LE: 25,  # a 24 bit mantissa, and no clipping
    SampleFormat.S32LE: 32,
}


class AudioFormat(BaseModel):
    """The format of a PCM stream: a value, compared and hashed by its fields.

    >>> speech = AudioFormat(sample_rate=16000, channels=1)
    >>> speech.frame_size, speech.byte_rate
    (2, 32000)
    >>> str(AudioFormat(sample_rate=48000, channels=2, sample_format="f32le"))
    '48000 Hz, 2 ch, f32le'
    >>> surround = AudioFormat(sample_rate=48000, layout="5.1")
    >>> surround.channels, surround.layout[3].value, str(surround)
    (6, 'LFE', '48000 Hz, 6 ch (5.1), s16le')
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sample_rate: int = Field(gt=0, le=768_000)
    """Frames per second, in hertz."""
    channels: int = Field(default=1, ge=1, le=64)
    """Samples in one frame."""
    sample_format: SampleFormat = SampleFormat.S16LE
    layout: Layout | None = None
    """The position of each channel. Left out, the positions are not stated: the
    stream is taken as it is. With a layout, ``channels`` can be left out."""

    @model_validator(mode="before")
    @classmethod
    def _channels_of_layout(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("layout") is not None and data.get("channels") is None:
            layout = _parse_layout(data["layout"])
            return {**data, "layout": layout, "channels": len(layout)}
        return data

    @model_validator(mode="after")
    def _layout_fits(self) -> AudioFormat:
        if self.layout is not None:
            if len(self.layout) != self.channels:
                raise ValueError(f"a layout of {len(self.layout)} positions does not fit {self.channels} channels")
            if len(set(self.layout)) != len(self.layout):
                raise ValueError("a layout cannot have a position twice")
        return self

    @property
    def frame_size(self) -> int:
        """Bytes in one frame."""
        return self.channels * self.sample_format.sample_size

    @property
    def byte_rate(self) -> int:
        """Bytes in one second."""
        return self.sample_rate * self.frame_size

    def frames(self, seconds: float) -> int:
        """The number of whole frames in ``seconds``."""
        return round(seconds * self.sample_rate)

    def __str__(self) -> str:
        layout = "" if self.layout is None else f" ({_layout_name(self.layout)})"
        return f"{self.sample_rate} Hz, {self.channels} ch{layout}, {self.sample_format.value}"


class AudioCapabilities(BaseModel):
    """The formats a backend takes (an input) or gives (an output).

    A format is supported when its sample rate, its channel count and its sample
    format are each listed. A backend in front of a fixed device lists one of
    each; a backend whose device resamples, such as a sound server, lists more.

    The lists are independent, so they can promise more than the device does:
    a sound card may take eight channels at 48 kHz and only two at 96 kHz, and
    list all four values. :meth:`supports` is therefore a first check and
    :meth:`closest` picks a candidate. The device has the last word when the
    stream is opened, and a combination that it rejects is refused then, with
    ``ValueError``, like any other unsupported format.
    """

    sample_rates: list[int] = Field(min_length=1)
    channels: list[int] = Field(min_length=1)
    sample_formats: list[SampleFormat] = Field(min_length=1)
    layouts: list[Layout] = Field(default_factory=list)
    """The layouts of the device, where the backend knows them. A format that
    has a layout is refused if the device has layouts for as many channels and
    this is not one of them. A format without a layout is always taken."""
    default: AudioFormat
    """The format the device itself runs at, and what an output gives when the
    caller asks for none."""
    latency: float | None = Field(default=None, ge=0)
    """Typical seconds between the exporter and the device, where known."""

    @classmethod
    def only(cls, format: AudioFormat, *, latency: float | None = None) -> AudioCapabilities:
        """The capabilities of a backend with exactly one format."""
        return cls(
            sample_rates=[format.sample_rate],
            channels=[format.channels],
            sample_formats=[format.sample_format],
            layouts=[] if format.layout is None else [format.layout],
            default=format,
            latency=latency,
        )

    @model_validator(mode="after")
    def _default_is_supported(self) -> AudioCapabilities:
        self.check(self.default)
        self.default = self.resolve(self.default)
        return self

    def _layouts_of(self, channels: int) -> list[tuple[ChannelPosition, ...]]:
        return [layout for layout in self.layouts if len(layout) == channels]

    def supports(self, format: AudioFormat) -> bool:
        """If each part of ``format`` is listed. The device can still reject
        the combination when the stream is opened."""
        known = self._layouts_of(format.channels)
        return (
            format.sample_rate in self.sample_rates
            and format.channels in self.channels
            and format.sample_format in self.sample_formats
            and (format.layout is None or not known or format.layout in known)
        )

    def resolve(self, format: AudioFormat) -> AudioFormat:
        """``format`` with the layout of the device, if it has none and the
        device has exactly one for as many channels."""
        known = self._layouts_of(format.channels)
        if format.layout is None and len(known) == 1:
            return format.model_copy(update={"layout": known[0]})
        return format

    def closest(self, format: AudioFormat) -> AudioFormat:
        """The supported format that loses the least of ``format``: itself if it
        is supported. Otherwise each part that is not supported is replaced by
        the next larger one that is, or by the largest. Each part is chosen
        on its own, so the device can still reject the combination."""
        if self.supports(format):
            return format

        def at_least[T](wanted: T, supported: list[T], size) -> T:
            if wanted in supported:
                return wanted
            larger = [value for value in supported if size(value) >= size(wanted)]
            return min(larger, key=size) if larger else max(supported, key=size)

        channels = at_least(format.channels, self.channels, int)
        known = self._layouts_of(channels)
        layout = format.layout if channels == format.channels and (not known or format.layout in known) else None
        return self.resolve(
            AudioFormat(
                sample_rate=at_least(format.sample_rate, self.sample_rates, int),
                channels=channels,
                sample_format=at_least(format.sample_format, self.sample_formats, _SAMPLE_PRECISION.__getitem__),
                layout=layout,
            )
        )

    def check(self, format: AudioFormat) -> None:
        """Raise ``ValueError``, naming what is supported, unless ``format`` is."""
        if not self.supports(format):
            raise ValueError(
                f"unsupported audio format ({format}): supported are "
                f"sample rates {self.sample_rates}, channels {self.channels}, "
                f"sample formats {[f.value for f in self.sample_formats]}"
                + (f", layouts {[_layout_name(layout) for layout in self.layouts]}" if self.layouts else "")
            )


class InputStatus(BaseModel):
    streaming: bool
    """True while a feed is open; the device hears silence otherwise."""
    format: AudioFormat | None = None
    """The format of the current feed, or of the last one."""
    frames: int = 0
    """Frames the current feed, or the last one, has given the device."""
    estimated_underruns: int = 0
    """An estimate of how often the current feed, or the last one, ran dry
    while it was open: the exporter waited for more audio for longer than the
    audio it had already taken lasts. It is counted by the exporter's clock
    when the next audio arrives, with a short grace period, and knows nothing
    of the device's own buffer. A count above zero points at the client or
    the network; zero does not prove that the device heard no gap, and a feed
    that goes quiet and is then closed is not counted."""


class OutputStatus(BaseModel):
    captures: int
    """Captures that are open now."""


class StreamRequest(BaseModel):
    """The first line a client writes on a ``feed`` or ``capture`` stream."""

    format: AudioFormat | None = None
    """The format of the PCM that follows (``feed``, required) or that the client
    asks for (``capture``; the backend's default when left out)."""


class StreamReply(BaseModel):
    """A line the exporter writes on a ``feed`` or ``capture`` stream.

    The first line of either stream says that the device is open, with the
    ``format`` in use, or why it is not, with an ``error``. A ``feed`` ends
    with a second line, once the device has heard everything."""

    format: AudioFormat | None = None
    """First line: the format of the PCM, with the layout of the device where
    the request had none."""
    frames: int | None = None
    """Last line of a ``feed``: the frames the device was given."""
    error: str | None = None
    """Why the stream was refused or ended early, for a person to read."""
    code: StreamErrorCode | None = None
    """Why, for a program: set whenever ``error`` is."""

    def raise_for_error(self) -> None:
        """Raise what ``error`` stands for: ``ValueError`` for a request the
        exporter refused, :class:`AudioStreamError` for everything else."""
        if self.error is None:
            return
        if self.code == StreamErrorCode.REQUEST:
            raise ValueError(self.error)
        raise AudioStreamError(self.error, self.code)


def _mulaw_decode(code: int) -> int:
    code = ~code & 0xFF
    magnitude = (((code & 0x0F) << 3) + 0x84 << (code >> 4 & 7)) - 0x84
    return -magnitude if code & 0x80 else magnitude


def _mulaw_encode(sample: int) -> int:
    sign, magnitude = (0x80, -sample) if sample < 0 else (0, sample)
    magnitude = min(magnitude, 32635) + 0x84
    exponent = magnitude.bit_length() - 8
    return ~(sign | exponent << 4 | magnitude >> exponent + 3 & 0x0F) & 0xFF


def _alaw_decode(code: int) -> int:
    code ^= 0x55
    exponent, magnitude = code >> 4 & 7, ((code & 0x0F) << 4) + 8
    if exponent:
        magnitude = magnitude + 0x100 << exponent - 1
    return magnitude if code & 0x80 else -magnitude


def _alaw_encode(sample: int) -> int:
    sign, magnitude = (0, -sample - 1) if sample < 0 else (0x80, sample)
    exponent = max(0, magnitude.bit_length() - 8)
    mantissa = magnitude >> exponent + 3 if exponent else magnitude >> 4
    return (sign | exponent << 4 | mantissa & 0x0F) ^ 0x55


_G711_DECODE = {
    SampleFormat.ALAW: [_alaw_decode(code) / 0x8000 for code in range(256)],
    SampleFormat.MULAW: [_mulaw_decode(code) / 0x8000 for code in range(256)],
}
_G711_ENCODE = {SampleFormat.ALAW: _alaw_encode, SampleFormat.MULAW: _mulaw_encode}


def _decode(data: bytes, sample_format: SampleFormat) -> list[float]:
    """Interleaved samples as floats in ``[-1, 1]``."""
    match sample_format:
        case SampleFormat.U8:
            return [(b - 128) / 128 for b in data]
        case SampleFormat.ALAW | SampleFormat.MULAW:
            return list(map(_G711_DECODE[sample_format].__getitem__, data))
        case SampleFormat.S24_32LE:
            # The sample is the low three bytes; the fourth is padding and may hold anything.
            words = array("i")
            words.frombytes(data)
            if sys.byteorder == "big":
                words.byteswap()
            return [(((w & 0xFFFFFF) ^ 0x800000) - 0x800000) / 0x800000 for w in words]
        case SampleFormat.S24LE:
            return [int.from_bytes(data[i : i + 3], "little", signed=True) / 0x800000 for i in range(0, len(data), 3)]
        case SampleFormat.S16LE:
            code, scale = "h", 0x8000
        case SampleFormat.S32LE:
            code, scale = "i", 0x80000000
        case SampleFormat.F32LE:
            code, scale = "f", 1
    values = array(code)
    values.frombytes(data)
    if sys.byteorder == "big":
        values.byteswap()
    return [v / scale for v in values]


def _encode(samples: Iterable[float], sample_format: SampleFormat) -> bytes:
    """The opposite of :func:`_decode`; samples beyond full scale are clipped."""

    def integers(scale: int) -> list[int]:
        return [max(-scale, min(scale - 1, round(s * scale))) for s in samples]

    match sample_format:
        case SampleFormat.U8:
            return bytes(v + 128 for v in integers(128))
        case SampleFormat.ALAW | SampleFormat.MULAW:
            return bytes(map(_G711_ENCODE[sample_format], integers(0x8000)))
        case SampleFormat.S24_32LE:
            values = array("i", integers(0x800000))
        case SampleFormat.S24LE:
            return b"".join(v.to_bytes(3, "little", signed=True) for v in integers(0x800000))
        case SampleFormat.S16LE:
            values = array("h", integers(0x8000))
        case SampleFormat.S32LE:
            values = array("i", integers(0x80000000))
        case SampleFormat.F32LE:
            values = array("f", samples)
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()


def _dbfs(amplitude: float) -> float:
    return 20 * math.log10(amplitude) if amplitude > 0 else -math.inf


_WAVE_TAGS = {
    SampleFormat.F32LE: _WAVE_FORMAT_IEEE_FLOAT,
    SampleFormat.ALAW: _WAVE_FORMAT_ALAW,
    SampleFormat.MULAW: _WAVE_FORMAT_MULAW,
}


def _remix(channels: list[list[float]], source: AudioFormat, target: AudioFormat) -> list[list[float]]:
    """The channels of ``source`` as the channels of ``target``."""
    if source.channels == target.channels and (
        source.layout is None or target.layout is None or source.layout == target.layout
    ):
        return channels
    if target.channels == 1:
        mixed = [c for c, p in zip(channels, source.layout or (), strict=False) if p != _P.LFE] or channels
        return [[sum(frame) / len(mixed) for frame in zip(*mixed, strict=True)]]
    silent = [0.0] * len(channels[0])
    if source.channels == 1:
        return [silent if p == _P.LFE else channels[0] for p in target.layout or [None] * target.channels]
    if source.layout is None or target.layout is None:
        raise ValueError(
            f"cannot turn {source.channels} channels into {target.channels}: "
            "give both formats a layout, or mix the channels first"
        )
    dropped = [p.value for p in source.layout if p not in target.layout]
    if dropped:
        raise ValueError(
            f"cannot turn {_layout_name(source.layout)} into {_layout_name(target.layout)} "
            f"without losing {'+'.join(dropped)}: mix the channels first"
        )
    return [channels[source.layout.index(p)] if p in source.layout else silent for p in target.layout]


def _resample(samples: list[float], source_rate: int, target_rate: int) -> list[float]:
    """One channel at another sample rate, through a windowed-sinc low-pass
    filter at the lower of the two rates (a polyphase filter bank)."""
    divisor = math.gcd(source_rate, target_rate)
    up, down = target_rate // divisor, source_rate // divisor
    half = _RESAMPLER_ZEROS * max(up, down)  # half the filter, in steps of 1/up of an input sample
    cutoff = (0.5 - 1 / _RESAMPLER_ZEROS) / max(up, down)

    def tap(offset: int) -> float:
        x = math.pi * 2 * cutoff * offset
        w = math.pi * offset / half  # a Blackman-Harris window
        window = 0.35875 + 0.48829 * math.cos(w) + 0.14128 * math.cos(2 * w) + 0.01168 * math.cos(3 * w)
        return window * (math.sin(x) / x if offset else 1.0)

    reach = half // up + 1
    padded = [0.0] * reach + samples + [0.0] * reach
    phases: dict[int, tuple[list[float], int]] = {}
    output = []
    for n in range(len(samples) * up // down):
        position, phase = divmod(n * down, up)
        if phase not in phases:
            first, last = (half - phase) // up, -((half + phase) // up)
            taps = [tap(phase + k * up) for k in range(first, last - 1, -1)]
            gain = sum(taps)
            phases[phase] = ([t / gain for t in taps], first)
        taps, first = phases[phase]
        start = position - first + reach
        output.append(sum(map(mul, taps, padded[start : start + len(taps)])))
    return output


@dataclass(frozen=True)
class AudioClip:
    """A piece of PCM audio held in memory, with its format.

    What is recorded from an output, and what is played into an input. It reads and writes
    WAVE files and measures levels, which is what a test of a device's audio
    path asserts on:

    >>> tone = AudioClip.sine(AudioFormat(sample_rate=16000), 1000, duration=0.5, level=-6)
    >>> tone.frames, tone.duration
    (8000, 0.5)
    >>> round(tone.tone_dbfs(1000)), round(tone.rms_dbfs())
    (-6, -9)
    >>> tone.tone_dbfs(3000) < -60
    True
    """

    format: AudioFormat
    data: bytes
    """Interleaved PCM. A last, incomplete frame is dropped."""

    def __post_init__(self) -> None:
        whole = len(self.data) - len(self.data) % self.format.frame_size
        object.__setattr__(self, "data", bytes(self.data[:whole]))

    @property
    def frames(self) -> int:
        return len(self.data) // self.format.frame_size

    @property
    def duration(self) -> float:
        """Seconds."""
        return self.frames / self.format.sample_rate

    @classmethod
    def silence(cls, format: AudioFormat, duration: float) -> AudioClip:
        return cls(format, _encode([0.0] * (format.frames(duration) * format.channels), format.sample_format))

    @classmethod
    def sine(cls, format: AudioFormat, frequency: float, *, duration: float, level: float = -6.0) -> AudioClip:
        """A sine wave of ``frequency`` hertz on every channel, with its peak at
        ``level`` dBFS."""
        amplitude = 10 ** (level / 20)
        step = 2 * math.pi * frequency / format.sample_rate
        samples = [
            amplitude * math.sin(step * n) for n in range(format.frames(duration)) for _ in range(format.channels)
        ]
        return cls(format, _encode(samples, format.sample_format))

    def samples(self, channel: int | None = None) -> list[float]:
        """The samples of one channel (numbered from 0) as floats in ``[-1, 1]``,
        or of all channels, interleaved, when ``channel`` is left out."""
        if channel is not None and not 0 <= channel < self.format.channels:
            raise ValueError(f"no channel {channel} in a clip of {self.format.channels}")
        samples = _decode(self.data, self.format.sample_format)
        return samples if channel is None else samples[channel :: self.format.channels]

    def convert(self, format: AudioFormat) -> AudioClip:
        """This clip in another format: another sample rate, sample format,
        number or order of channels.

        One channel is copied to every channel that is asked for (but not to an
        LFE), and several are averaged into one (leaving out an LFE where the
        source has a layout). Between two layouts, each channel goes to its
        position and positions that are new are silent. Raises ``ValueError``
        where that would lose a channel, or where neither format has one channel,
        the number of channels differs and a layout is missing.

        >>> speech = AudioClip.sine(AudioFormat(sample_rate=16000), 1000, duration=0.5)
        >>> studio = speech.convert(AudioFormat(sample_rate=48000, layout="stereo", sample_format="f32le"))
        >>> studio.frames, round(studio.tone_dbfs(1000, channel=1))
        (24000, -6)
        """
        source = self.format
        if format == source:
            return self
        samples = _decode(self.data, source.sample_format)
        channels = _remix([samples[c :: source.channels] for c in range(source.channels)], source, format)
        if format.sample_rate != source.sample_rate:
            resampled: dict[int, list[float]] = {}  # a channel that was copied is converted once
            channels = [
                resampled.setdefault(id(c), _resample(c, source.sample_rate, format.sample_rate))
                if id(c) not in resampled
                else resampled[id(c)]
                for c in channels
            ]
        interleaved = [sample for frame in zip(*channels, strict=True) for sample in frame]
        return AudioClip(format, _encode(interleaved, format.sample_format))

    def rms_dbfs(self, channel: int | None = None) -> float:
        """The RMS level in dBFS, of one channel or of all. A full-scale sine
        reads -3 dBFS; silence reads ``-inf``."""
        samples = self.samples(channel)
        if not samples:
            return -math.inf
        return _dbfs(math.sqrt(sum(s * s for s in samples) / len(samples)))

    def peak_dbfs(self, channel: int | None = None) -> float:
        """The level of the largest sample in dBFS, of one channel or of all."""
        return _dbfs(max((abs(s) for s in self.samples(channel)), default=0.0))

    def tone_dbfs(self, frequency: float, channel: int = 0) -> float:
        """The peak level, in dBFS, of the ``frequency`` hertz component of one
        channel: how loud a tone the device played, whatever else it played."""
        samples = self.samples(channel)
        if not samples:
            return -math.inf
        # The Goertzel algorithm: one bin of a Fourier transform.
        coefficient = 2 * math.cos(2 * math.pi * frequency / self.format.sample_rate)
        s1 = s2 = 0.0
        for sample in samples:
            s1, s2 = sample + coefficient * s1 - s2, s1
        power = s1 * s1 + s2 * s2 - coefficient * s1 * s2
        return _dbfs(2 * math.sqrt(max(power, 0.0)) / len(samples))

    @classmethod
    def from_wav(cls, source: str | Path | BinaryIO) -> AudioClip:
        """Read a WAVE file (PCM, IEEE float or G.711) from a path or a binary file."""
        raw = Path(source).read_bytes() if isinstance(source, str | Path) else source.read()
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
            raise ValueError("not a WAVE file")
        format: AudioFormat | None = None
        offset = 12
        while offset + 8 <= len(raw):
            chunk, size = raw[offset : offset + 4], struct.unpack_from("<I", raw, offset + 4)[0]
            body = raw[offset + 8 : offset + 8 + size]
            if chunk == b"fmt " and len(body) >= 16:
                format = _wav_format(body)
            elif chunk == b"data":
                if format is None:
                    raise ValueError("WAVE file has audio before its format")
                return cls(format, body)  # a piped file gives a wrong size: the body is what is left
            offset += 8 + size + (size & 1)
        raise ValueError("WAVE file has no audio")

    def to_wav(self, target: str | Path | BinaryIO) -> None:
        """Write a WAVE file to a path or a binary file. The file states the
        layout of the clip if it is in the order of WAVE files, as the named
        layouts are."""
        fmt = self.format
        if fmt.sample_format == SampleFormat.S24_32LE:  # a WAVE file packs 24 bits in three bytes
            return self.convert(fmt.model_copy(update={"sample_format": SampleFormat.S24LE})).to_wav(target)
        tag = _WAVE_TAGS.get(fmt.sample_format, _WAVE_FORMAT_PCM)
        bits = fmt.sample_format.sample_size * 8
        padding = b"\0" * (len(self.data) & 1)
        bit_numbers = [_MASK_ORDER.index(p) for p in fmt.layout or () if p in _MASK_ORDER]
        # A WAVE file can state a layout only if it is in the order of the channel mask.
        extensible = len(bit_numbers) == fmt.channels and bit_numbers == sorted(bit_numbers)
        description = struct.pack(
            "<HHIIHH",
            _WAVE_FORMAT_EXTENSIBLE if extensible else tag,
            fmt.channels,
            fmt.sample_rate,
            fmt.byte_rate,
            fmt.frame_size,
            bits,
        )
        if extensible:
            mask = sum(1 << bit for bit in bit_numbers)
            description += struct.pack("<HHIH", 22, bits, mask, tag) + _WAVE_SUBFORMAT
        header = b"RIFF" + struct.pack("<I", 20 + len(description) + len(self.data) + len(padding)) + b"WAVE"
        header += b"fmt " + struct.pack("<I", len(description)) + description
        header += b"data" + struct.pack("<I", len(self.data))
        content = header + self.data + padding
        if isinstance(target, str | Path):
            Path(target).write_bytes(content)
        else:
            target.write(content)


def _wav_format(body: bytes) -> AudioFormat:
    tag, channels, sample_rate, _, _, bits = struct.unpack_from("<HHIIHH", body)
    layout = None
    if tag == _WAVE_FORMAT_EXTENSIBLE and len(body) >= 26:
        mask, tag = struct.unpack_from("<IH", body, 20)  # the tag is the first field of the sub-format GUID
        positions = [p for bit, p in enumerate(_MASK_ORDER) if mask >> bit & 1]
        if len(positions) == channels and not mask >> len(_MASK_ORDER):
            layout = tuple(positions)
    sample_format = {
        (_WAVE_FORMAT_PCM, 8): SampleFormat.U8,
        (_WAVE_FORMAT_PCM, 16): SampleFormat.S16LE,
        (_WAVE_FORMAT_PCM, 24): SampleFormat.S24LE,
        (_WAVE_FORMAT_PCM, 32): SampleFormat.S32LE,
        (_WAVE_FORMAT_IEEE_FLOAT, 32): SampleFormat.F32LE,
        (_WAVE_FORMAT_ALAW, 8): SampleFormat.ALAW,
        (_WAVE_FORMAT_MULAW, 8): SampleFormat.MULAW,
    }.get((tag, bits))
    if sample_format is None:
        raise ValueError(f"unsupported WAVE encoding (format tag {tag}, {bits} bit): only PCM, 32 bit float and G.711")
    return AudioFormat(sample_rate=sample_rate, channels=channels, sample_format=sample_format, layout=layout)
