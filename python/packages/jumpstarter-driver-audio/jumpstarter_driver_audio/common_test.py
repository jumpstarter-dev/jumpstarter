import io
import math
import struct

import pytest
from pydantic import ValidationError

from .common import (
    LAYOUTS,
    AudioCapabilities,
    AudioClip,
    AudioFormat,
    ChannelPosition,
    SampleFormat,
    _alaw_decode,
    _alaw_encode,
    _decode,
    _encode,
    _mulaw_decode,
    _mulaw_encode,
)

SPEECH = AudioFormat(sample_rate=16000)
STUDIO = AudioFormat(sample_rate=48000)
COARSE = {SampleFormat.U8, SampleFormat.ALAW, SampleFormat.MULAW}


def test_format_sizes():
    surround = AudioFormat(sample_rate=48000, channels=6, sample_format=SampleFormat.S24LE)
    assert (surround.frame_size, surround.byte_rate) == (18, 864000)
    assert surround.frames(0.5) == 24000
    assert str(surround) == "48000 Hz, 6 ch, s24le"
    assert AudioFormat.model_validate_json(surround.model_dump_json()) == surround


@pytest.mark.parametrize("fields", [{"sample_rate": 0}, {"sample_rate": 16000, "channels": 0}, {"sample_rate": -1}])
def test_format_refuses_nonsense(fields):
    with pytest.raises(ValidationError):
        AudioFormat(**fields)


def test_capabilities():
    capabilities = AudioCapabilities.only(SPEECH)
    assert capabilities.supports(SPEECH)
    assert not capabilities.supports(AudioFormat(sample_rate=48000))
    with pytest.raises(ValueError, match=r"sample rates \[16000\]"):
        capabilities.check(AudioFormat(sample_rate=48000))
    with pytest.raises(ValidationError):  # a default that is not supported
        AudioCapabilities(sample_rates=[48000], channels=[1], sample_formats=["s16le"], default=SPEECH)


@pytest.mark.parametrize("sample_format", list(SampleFormat))
def test_levels_in_each_sample_format(sample_format):
    format = AudioFormat(sample_rate=48000, channels=2, sample_format=sample_format)
    clip = AudioClip.sine(format, 1000, duration=0.1, level=-6)
    tolerance = 0.5 if sample_format in COARSE else 0.05
    assert clip.frames == 4800
    assert len(clip.data) == 4800 * format.frame_size
    assert clip.peak_dbfs() == pytest.approx(-6, abs=tolerance)
    assert clip.rms_dbfs() == pytest.approx(-9.01, abs=tolerance)
    assert clip.tone_dbfs(1000, channel=1) == pytest.approx(-6, abs=tolerance)
    assert clip.tone_dbfs(5000) < -40


def test_silence_and_empty_clips():
    silence = AudioClip.silence(SPEECH, 0.1)
    assert silence.frames == 1600
    assert AudioClip.silence(AudioFormat(sample_rate=8000, sample_format="mulaw"), 0.1).data == b"\xff" * 800
    assert silence.rms_dbfs() == silence.peak_dbfs() == silence.tone_dbfs(1000) == -math.inf
    empty = AudioClip(SPEECH, b"")
    assert (empty.frames, empty.duration, empty.rms_dbfs(), empty.tone_dbfs(1000)) == (0, 0.0, -math.inf, -math.inf)


def test_a_clip_drops_an_incomplete_frame_and_clips_overload():
    stereo = AudioFormat(sample_rate=8000, channels=2)
    assert AudioClip(stereo, b"\x01\x00\x02\x00\x03").samples() == [1 / 32768, 2 / 32768]
    loud = AudioClip.sine(SPEECH, 1000, duration=0.01, level=6)
    assert loud.peak_dbfs() == pytest.approx(0, abs=0.01)


def test_samples_of_one_channel():
    stereo = AudioFormat(sample_rate=8000, channels=2)
    clip = AudioClip(stereo, struct.pack("<4h", 16384, -16384, 8192, -8192))
    assert clip.samples(0) == [0.5, 0.25]
    assert clip.samples(1) == [-0.5, -0.25]
    with pytest.raises(ValueError):
        clip.samples(2)


@pytest.mark.parametrize("sample_format", list(SampleFormat))
def test_wav_round_trip(tmp_path, sample_format):
    format = AudioFormat(sample_rate=44100, channels=2, sample_format=sample_format)
    clip = AudioClip.sine(format, 440, duration=0.05)
    # A WAVE file has no 24 bit in four bytes: it is written packed in three.
    stored = clip
    if sample_format == SampleFormat.S24_32LE:
        stored = clip.convert(format.model_copy(update={"sample_format": SampleFormat.S24LE}))
    clip.to_wav(tmp_path / "clip.wav")
    assert AudioClip.from_wav(tmp_path / "clip.wav") == stored
    buffer = io.BytesIO()
    clip.to_wav(buffer)
    assert AudioClip.from_wav(io.BytesIO(buffer.getvalue())) == stored


def test_wav_is_read_by_the_standard_library(tmp_path):
    import wave

    clip = AudioClip.sine(AudioFormat(sample_rate=16000, channels=2), 440, duration=0.05)
    clip.to_wav(tmp_path / "clip.wav")
    with wave.open(str(tmp_path / "clip.wav")) as f:
        assert (f.getframerate(), f.getnchannels(), f.getsampwidth(), f.getnframes()) == (16000, 2, 2, 800)
        assert f.readframes(800) == clip.data


def test_wav_with_other_chunks_an_extensible_format_and_a_piped_size():
    pcm = struct.pack("<4h", 1, 2, 3, 4)
    extensible = struct.pack("<HHIIHHHHIH", 0xFFFE, 2, 48000, 192000, 4, 16, 22, 16, 3, 1) + b"\0" * 14
    body = b"WAVE" + b"LIST" + struct.pack("<I", 3) + b"abc\0"
    body += b"fmt " + struct.pack("<I", len(extensible)) + extensible
    body += b"data" + struct.pack("<I", 0xFFFFFFFF) + pcm
    clip = AudioClip.from_wav(io.BytesIO(b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + body))
    assert clip == AudioClip(AudioFormat(sample_rate=48000, layout="stereo"), pcm)


@pytest.mark.parametrize(
    "content, message",
    [
        (b"not a wave file at all", "not a WAVE file"),
        (b"RIFF\0\0\0\0WAVE", "no audio"),
        (b"RIFF\0\0\0\0WAVEdata\x02\0\0\0\0\0", "before its format"),
        (b"RIFF\0\0\0\0WAVEfmt \x10\0\0\0" + struct.pack("<HHIIHH", 2, 1, 8000, 8000, 1, 8), "unsupported WAVE"),
    ],
)
def test_wav_errors(content, message):
    with pytest.raises(ValueError, match=message):
        AudioClip.from_wav(io.BytesIO(content))


def test_layouts():
    surround = AudioFormat(sample_rate=48000, layout="5.1")
    assert surround.channels == 6
    assert surround.layout == LAYOUTS["5.1"]
    assert surround.layout[3] == ChannelPosition.LFE
    assert str(surround) == "48000 Hz, 6 ch (5.1), s16le"
    assert AudioFormat.model_validate_json(surround.model_dump_json()) == surround
    swapped = AudioFormat(sample_rate=48000, layout="fr, fl")
    assert swapped.layout == ("FR", "FL")
    assert str(swapped) == "48000 Hz, 2 ch (FR+FL), s16le"
    assert AudioFormat(sample_rate=48000, channels=2, layout=["FL", "FR"]).layout == LAYOUTS["stereo"]
    assert surround != AudioFormat(sample_rate=48000, channels=6)  # stating no layout is not the same
    assert all(len(set(layout)) == len(layout) for layout in LAYOUTS.values())


@pytest.mark.parametrize(
    "fields",
    [
        {"channels": 2, "layout": "5.1"},  # does not fit
        {"layout": "FL+FL"},  # a position twice
        {"layout": "FL+XX"},  # not a position
    ],
)
def test_layouts_that_are_refused(fields):
    with pytest.raises(ValidationError):
        AudioFormat(sample_rate=48000, **fields)


def test_capabilities_with_layouts():
    capabilities = AudioCapabilities(
        sample_rates=[48000],
        channels=[2, 6],
        sample_formats=["s16le"],
        layouts=["5.1"],
        default=AudioFormat(sample_rate=48000, layout="5.1"),
    )
    assert capabilities.supports(AudioFormat(sample_rate=48000, channels=6))  # no layout stated
    assert not capabilities.supports(AudioFormat(sample_rate=48000, layout="5.1(side)"))
    assert capabilities.supports(AudioFormat(sample_rate=48000, layout="FR+FL"))  # none known for two channels
    assert capabilities.resolve(AudioFormat(sample_rate=48000, channels=6)).layout == LAYOUTS["5.1"]
    assert capabilities.resolve(AudioFormat(sample_rate=48000, channels=2)).layout is None
    with pytest.raises(ValueError, match=r"layouts \['5.1'\]"):
        capabilities.check(AudioFormat(sample_rate=48000, layout="5.1(side)"))


def test_closest_format():
    capabilities = AudioCapabilities(
        sample_rates=[16000, 48000],
        channels=[2],
        sample_formats=["s16le", "s24_32le"],
        layouts=["stereo"],
        default=AudioFormat(sample_rate=48000, layout="stereo"),
    )

    def closest(**fields):
        return str(capabilities.closest(AudioFormat(**fields)))

    assert closest(sample_rate=16000, layout="stereo") == "16000 Hz, 2 ch (stereo), s16le"  # supported as it is
    assert closest(sample_rate=8000) == "16000 Hz, 2 ch (stereo), s16le"  # the next larger of each
    assert closest(sample_rate=44100, sample_format="f32le") == "48000 Hz, 2 ch (stereo), s24_32le"
    assert closest(sample_rate=96000, layout="5.1", sample_format="alaw") == "48000 Hz, 2 ch (stereo), s16le"
    assert closest(sample_rate=48000, layout="FR+FL") == "48000 Hz, 2 ch (stereo), s16le"


def test_g711_follows_the_standard():
    assert (_mulaw_encode(0), _mulaw_decode(0xFF), _mulaw_decode(0x80), _mulaw_decode(0x00)) == (0xFF, 0, 32124, -32124)
    assert (_alaw_encode(0), _alaw_decode(0xD5), _alaw_decode(0xAA), _alaw_decode(0x2A)) == (0xD5, 8, 32256, -32256)
    assert all(_alaw_encode(_alaw_decode(code)) == code for code in range(256))
    assert all(_mulaw_encode(_mulaw_decode(code)) == code for code in range(256) if code != 0x7F)  # 0x7F is -0
    assert _mulaw_encode(32767) == _mulaw_encode(40000 - 7233) == 0x80
    assert _alaw_encode(-32768) == 0x2A


@pytest.mark.parametrize(
    "source, target", [(16000, 48000), (48000, 16000), (44100, 48000), (48000, 44100), (8000, 11025)]
)
def test_convert_sample_rate(source, target):
    clip = AudioClip.sine(AudioFormat(sample_rate=source), 1000, duration=0.5)
    converted = clip.convert(AudioFormat(sample_rate=target))
    assert converted.frames == target // 2
    assert converted.tone_dbfs(1000) == pytest.approx(-6, abs=0.05)
    for other in (500, 1500, 3000):  # nothing but the tone
        assert converted.tone_dbfs(other) < -60


def test_convert_does_not_alias_or_image():
    # 12 kHz cannot be carried at 16 kHz: it must be removed, not folded down to 4 kHz.
    high = AudioClip.sine(STUDIO, 12000, duration=0.5).convert(SPEECH)
    assert high.tone_dbfs(4000) < -80
    assert high.rms_dbfs() < -50
    # 1 kHz at 16 kHz must not appear again around 16 kHz when it is carried at 48 kHz.
    low = AudioClip.sine(SPEECH, 1000, duration=0.5).convert(STUDIO)
    assert max(low.tone_dbfs(15000), low.tone_dbfs(17000)) < -80
    # The top of the band is kept.
    assert AudioClip.sine(SPEECH, 6900, duration=0.5).convert(STUDIO).tone_dbfs(6900) == pytest.approx(-6, abs=0.2)


@pytest.mark.parametrize("sample_format", list(SampleFormat))
def test_convert_sample_format(sample_format):
    clip = AudioClip.sine(SPEECH, 1000, duration=0.1)
    converted = clip.convert(AudioFormat(sample_rate=16000, sample_format=sample_format))
    assert converted.frames == clip.frames
    assert converted.tone_dbfs(1000) == pytest.approx(-6, abs=0.5 if sample_format in COARSE else 0.01)
    if sample_format not in COARSE:
        assert converted.convert(SPEECH) == clip  # nothing was lost
    assert clip.convert(SPEECH) is clip


def test_convert_channels():
    def channels(*levels, layout=None):
        tones = [AudioClip.sine(STUDIO, 1000, duration=0.02, level=level).samples() for level in levels]
        format = AudioFormat(sample_rate=48000, channels=len(levels), sample_format="f32le", layout=layout)
        samples = [s for frame in zip(*tones, strict=True) for s in frame]
        return AudioClip(format, struct.pack(f"<{len(samples)}f", *samples))

    def levels(clip):
        peaks = [clip.peak_dbfs(c) for c in range(clip.format.channels)]
        return [peak if math.isinf(peak) else round(peak) for peak in peaks]

    def to(clip, **fields):
        return clip.convert(AudioFormat(sample_rate=48000, sample_format="f32le", **fields))

    assert levels(to(channels(-6), channels=3)) == [-6, -6, -6]  # one to all
    assert levels(to(channels(-6), layout="2.1")) == [-6, -6, -math.inf]  # but not to an LFE
    assert levels(to(channels(-6, -6), channels=1)) == [-6]  # all to one, averaged
    assert levels(to(channels(-12, -12, 0, layout="2.1"), channels=1)) == [-12]  # without the LFE
    assert levels(to(channels(-6, -20, layout="stereo"), layout="FR+FL")) == [-20, -6]  # by position
    assert levels(to(channels(-6, -20, layout="stereo"), layout="5.1")) == [-6, -20] + [-math.inf] * 4
    assert levels(to(channels(-6, -20), layout="stereo")) == [-6, -20]  # as it is, where one states no layout
    with pytest.raises(ValueError, match="without losing FC\\+LFE\\+BL\\+BR"):
        to(channels(0, 0, 0, 0, 0, 0, layout="5.1"), layout="stereo")
    with pytest.raises(ValueError, match="give both formats a layout"):
        to(channels(0, 0, 0, 0), channels=2)


def test_wav_states_a_layout_in_the_order_of_wave_files(tmp_path):
    surround = AudioClip.sine(AudioFormat(sample_rate=48000, layout="5.1(side)"), 440, duration=0.01)
    surround.to_wav(tmp_path / "surround.wav")
    assert AudioClip.from_wav(tmp_path / "surround.wav") == surround
    raw = (tmp_path / "surround.wav").read_bytes()
    assert struct.unpack_from("<H", raw, 20)[0] == 0xFFFE  # extensible
    assert struct.unpack_from("<I", raw, 40)[0] == 0x60F  # FL FR FC LFE SL SR

    for layout in ("FR+FL", "5.1.2"):  # not in that order, or with a position a WAVE file cannot name
        clip = AudioClip.sine(AudioFormat(sample_rate=48000, layout=layout), 440, duration=0.01)
        clip.to_wav(tmp_path / "plain.wav")
        read = AudioClip.from_wav(tmp_path / "plain.wav")
        assert read.format == clip.format.model_copy(update={"layout": None})
        assert read.data == clip.data


def test_s24_32le_ignores_the_padding_byte():
    # ALSA's S24_LE keeps the sample in the low three bytes; the fourth may hold anything.
    padded = SampleFormat.S24_32LE
    assert _decode(bytes.fromhex("00008000"), padded) == [-1.0]
    assert _decode(bytes.fromhex("000080ff"), padded) == [-1.0]
    assert _decode(bytes.fromhex("ffff7f00"), padded) == _decode(bytes.fromhex("ffff7fff"), padded)
    assert _decode(bytes.fromhex("ffff7f00"), padded)[0] == pytest.approx(1.0, abs=1e-6)
    assert _decode(_encode([-1.0, -0.5, 0.0, 0.5], padded), padded) == [-1.0, -0.5, 0.0, 0.5]


def test_capabilities_of_one_format_keep_its_layout():
    surround = AudioFormat(sample_rate=48000, layout="5.1")
    capabilities = AudioCapabilities.only(surround)
    assert capabilities.layouts == [surround.layout]
    assert not capabilities.supports(AudioFormat(sample_rate=48000, layout="5.1(side)"))
    # Six channels without a layout are the device's own six.
    assert capabilities.resolve(AudioFormat(sample_rate=48000, channels=6)) == surround
    assert AudioCapabilities.only(AudioFormat(sample_rate=16000)).layouts == []
