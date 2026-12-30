import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
import pytest
from click.testing import CliRunner
from jumpstarter_driver_composite.driver import Composite

from .client import _finish_feed
from .common import AudioClip, AudioFormat, AudioStreamError, SampleFormat, StreamErrorCode, StreamReply
from .driver import MockInput, MockOutput
from jumpstarter.common.utils import serve

SPEECH = AudioFormat(sample_rate=16000)
MUSIC = AudioFormat(sample_rate=48000, channels=2, sample_format=SampleFormat.F32LE)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def test_input_capabilities_and_initial_status():
    driver = MockInput(sample_rates=[16000, 48000], channels=[1], sample_formats=[SampleFormat.S16LE])
    with serve(driver) as line_in:
        capabilities = line_in.capabilities()
        assert capabilities.default == SPEECH
        assert capabilities.supports(AudioFormat(sample_rate=48000))
        assert not capabilities.supports(MUSIC)
        status = line_in.get_status()
        assert (status.streaming, status.format, status.frames) == (False, None, 0)


@pytest.mark.parametrize("format", [SPEECH, MUSIC, AudioFormat(sample_rate=44100, channels=2, sample_format="s24le")])
def test_input_hears_a_clip_in_each_format(format):
    driver = MockInput()
    clip = AudioClip.sine(format, 1000, duration=0.3)
    with serve(driver) as line_in:
        line_in.play(clip)
        status = line_in.get_status()
        assert (status.streaming, status.format, status.frames) == (False, format, clip.frames)
    assert driver.heard == clip


def test_input_refuses_a_format_it_does_not_take():
    driver = MockInput(sample_rates=[48000])
    with serve(driver) as line_in:
        with pytest.raises(ValueError, match="unsupported audio format"):
            line_in.play(AudioClip.silence(SPEECH, 0.1), convert=False)
        # The exporter refuses it too, for a client that does not ask first.
        with line_in.stream("feed") as stream:
            stream.send(b'{"format": {"sample_rate": 16000}}\n' + b"\0" * 320)
            reply = line_in.portal.call(_finish_feed, stream.stream)
        assert "unsupported audio format" in reply.error
    assert driver.heard is None


def test_input_refuses_a_stream_without_a_format():
    with serve(MockInput()) as line_in, line_in.stream("feed") as stream:
        stream.send(b"{}\n")
        assert "must start with the format" in line_in.portal.call(_finish_feed, stream.stream).error


def test_input_takes_frames_split_between_writes():
    driver = MockInput()
    clip = AudioClip.sine(MUSIC, 440, duration=0.05)
    with serve(driver) as line_in, line_in.feeder(MUSIC) as feed:
        for offset in range(0, len(clip.data), 7):
            feed.write(clip.data[offset : offset + 7])
        feed.write(b"\x01\x02\x03")  # an incomplete frame at the end is dropped
    assert driver.heard == clip


def test_input_feed_is_held_to_the_pace_of_the_device():
    with serve(MockInput(realtime=True)) as line_in:
        start = time.monotonic()
        line_in.play(AudioClip.silence(SPEECH, 0.4))
        assert time.monotonic() - start >= 0.35


def test_input_stop_ends_the_feed():
    with serve(MockInput(realtime=True)) as line_in:
        # Stop once the feed is open, not after a fixed delay: on a slow machine a stop that comes before the
        # feed has started ends nothing, and the clip then plays for its whole 30 seconds.
        def stop_once_streaming():
            _wait_for(lambda: line_in.get_status().streaming)
            line_in.stop()

        threading.Thread(target=stop_once_streaming, daemon=True).start()
        start = time.monotonic()
        with pytest.raises(AudioStreamError, match="stopped"):
            line_in.play(AudioClip.silence(SPEECH, 30))
        assert time.monotonic() - start < 10
        assert not line_in.get_status().streaming


def test_a_newer_feed_replaces_an_older_one():
    driver = MockInput(realtime=True)
    newer = AudioClip.sine(SPEECH, 500, duration=0.1)
    with serve(driver) as line_in:
        with pytest.raises(AudioStreamError, match="replaced"), line_in.feeder(SPEECH) as older:
            older.write(AudioClip.silence(SPEECH, 0.05).data)
            _wait_for(lambda: line_in.get_status().streaming)
            line_in.play(newer)
            older.write(AudioClip.silence(SPEECH, 0.05).data)
        assert line_in.get_status().frames == newer.frames
    assert driver.heard == newer


def test_mock_input_keeps_the_end_of_a_long_feed():
    driver = MockInput(keep=0.1)
    with serve(driver) as line_in:
        line_in.play(AudioClip.sine(SPEECH, 1000, duration=0.5))
    assert driver.heard is not None and driver.heard.frames == 1600


def test_output_records_the_default_format():
    with serve(MockOutput(frequency=1000, level=-12, realtime=False)) as line_out:
        assert line_out.get_status().captures == 0
        clip = line_out.record(0.25)
        assert clip.format == line_out.capabilities().default == AudioFormat(sample_rate=48000)
        assert clip.frames == 12000
        assert clip.tone_dbfs(1000) == pytest.approx(-12, abs=0.1)
        assert clip.tone_dbfs(3000) < -60
        _wait_for(lambda: line_out.get_status().captures == 0)


@pytest.mark.parametrize("format", [SPEECH, MUSIC, AudioFormat(sample_rate=8000, sample_format="u8")])
def test_output_records_the_format_asked_for(format):
    with serve(MockOutput(frequency=500, realtime=False)) as line_out:
        clip = line_out.record(0.2, format)
        assert clip.format == format
        assert clip.duration == pytest.approx(0.2)
        for channel in range(format.channels):
            assert clip.tone_dbfs(500, channel) == pytest.approx(-6, abs=0.5)


def test_output_refuses_a_format_it_does_not_give():
    with serve(MockOutput(sample_rates=[48000])) as line_out:
        with pytest.raises(ValueError, match="unsupported audio format"):
            line_out.record(0.1, SPEECH, convert=False)
        assert line_out.get_status().captures == 0


def test_output_capture_is_continuous_and_in_time():
    with serve(MockOutput(frequency=1000)) as line_out, line_out.capture(SPEECH) as capture:
        assert line_out.get_status().captures == 1
        start = time.monotonic()
        first, second = capture.record(0.2), capture.record(0.2)
        assert time.monotonic() - start >= 0.3
        joined = AudioClip(SPEECH, first.data + second.data)
        assert joined.tone_dbfs(1000) == pytest.approx(-6, abs=0.1)  # no gap or jump between the two


def test_two_captures_are_independent():
    with serve(MockOutput(realtime=False)) as line_out, line_out.capture(SPEECH) as a, line_out.capture(MUSIC) as b:
        assert line_out.get_status().captures == 2
        assert a.record(0.1).format == SPEECH
        assert b.record(0.1).format == MUSIC


def test_record_file(tmp_path):
    with serve(MockOutput(realtime=False)) as line_out:
        clip = line_out.record_file(tmp_path / "out.wav", 0.1, MUSIC)
    assert AudioClip.from_wav(tmp_path / "out.wav") == clip


def test_a_device_with_several_inputs_and_outputs(tmp_path):
    front, rear = MockInput(), MockInput()
    device = Composite(
        children={
            "microphone_front": front,
            "microphone_rear": rear,
            "output": MockOutput(channels=[6], realtime=False),
        }
    )
    AudioClip.sine(SPEECH, 300, duration=0.1).to_wav(tmp_path / "front.wav")
    with serve(device) as client:
        played = client.microphone_front.play_file(tmp_path / "front.wav")
        client.microphone_rear.play(AudioClip.sine(MUSIC, 600, duration=0.1))
        assert client.output.record(0.1).format.channels == 6
    assert front.heard == played
    assert rear.heard is not None and rear.heard.format == MUSIC


def test_input_cli(tmp_path):
    # pytest live logging (log_cli) resumes its capture over CliRunner's stdout when a
    # driver call logs at INFO, so keep the driver quiet while the CLI line_out is read.
    driver = MockInput(log_level="WARNING")
    clip = AudioClip.sine(SPEECH, 1000, duration=0.2)
    clip.to_wav(tmp_path / "in.wav")
    (tmp_path / "in.pcm").write_bytes(clip.data)
    with serve(driver) as line_in:
        runner = CliRunner()
        cli = line_in.cli()

        result = runner.invoke(cli, ["info"])
        assert result.exit_code == 0, result.output
        assert '"sample_rate": 48000' in result.output

        result = runner.invoke(cli, ["play", str(tmp_path / "in.wav")])
        assert result.exit_code == 0, result.output
        assert "played 0.20 s (16000 Hz, 1 ch, s16le)" in result.output
        assert driver.heard == clip

        result = runner.invoke(cli, ["play", "--raw", "--rate", "16000", str(tmp_path / "in.pcm")])
        assert result.exit_code == 0, result.output
        assert driver.heard == clip

        result = runner.invoke(cli, ["tone", "440", "--duration", "0.1", "--channels", "2", "--format", "f32le"])
        assert result.exit_code == 0, result.output
        heard = driver.heard
        assert heard is not None and heard.format == AudioFormat(sample_rate=48000, channels=2, sample_format="f32le")
        assert heard.tone_dbfs(440, channel=1) == pytest.approx(-6, abs=0.5)

        AudioClip.sine(AudioFormat(sample_rate=22050, layout="stereo"), 1000, duration=0.2).to_wav(tmp_path / "cd.wav")
        result = runner.invoke(cli, ["play", str(tmp_path / "cd.wav")])
        assert result.exit_code == 0, result.output
        assert "played 0.20 s (44100 Hz, 2 ch (stereo), s16le, converted from 22050 Hz" in result.output
        result = runner.invoke(cli, ["play", "--no-convert", str(tmp_path / "cd.wav")])
        assert result.exit_code != 0
        assert "unsupported audio format" in result.output

        result = runner.invoke(cli, ["tone", "440", "--rate", "12345"])
        assert result.exit_code != 0
        assert "unsupported audio format" in result.output

        assert runner.invoke(cli, ["stop"]).exit_code == 0


def test_output_cli(tmp_path):
    with serve(MockOutput(frequency=1000, realtime=False, log_level="WARNING")) as line_out:
        runner = CliRunner()
        cli = line_out.cli()

        result = runner.invoke(cli, ["info"])
        assert result.exit_code == 0, result.output
        assert '"captures": 0' in result.output

        out = tmp_path / "out.wav"
        result = runner.invoke(cli, ["record", str(out), "--duration", "0.2", "--rate", "16000"])
        assert result.exit_code == 0, result.output
        clip = AudioClip.from_wav(out)
        assert (clip.format, clip.frames) == (SPEECH, 3200)
        assert clip.tone_dbfs(1000) == pytest.approx(-6, abs=0.1)

        raw = tmp_path / "out.pcm"
        result = runner.invoke(cli, ["record", str(raw), "--raw", "--duration", "0.1", "--channels", "2"])
        assert result.exit_code == 0, result.output
        assert len(raw.read_bytes()) == 4800 * 4

        # A WAVE file in a format the output does not give is converted; raw PCM is refused.
        result = runner.invoke(cli, ["record", str(out), "--duration", "0.1", "--rate", "12000", "--layout", "stereo"])
        assert result.exit_code == 0, result.output
        clip = AudioClip.from_wav(out)
        assert clip.format == AudioFormat(sample_rate=12000, layout="stereo")
        assert clip.tone_dbfs(1000, channel=1) == pytest.approx(-6, abs=0.2)

        result = runner.invoke(cli, ["record", str(raw), "--raw", "--duration", "0.1", "--rate", "12000"])
        assert result.exit_code != 0
        assert "unsupported audio format" in result.output


def test_input_converts_a_clip_it_does_not_take():
    driver = MockInput(sample_rates=[48000], channels=[2], sample_formats=[SampleFormat.S24_32LE])
    with serve(driver) as line_in:
        played = line_in.play(AudioClip.sine(SPEECH, 1000, duration=0.3))
    assert played.format == AudioFormat(sample_rate=48000, channels=2, sample_format=SampleFormat.S24_32LE)
    assert driver.heard == played
    assert played.frames == 14400
    for channel in (0, 1):
        assert played.tone_dbfs(1000, channel) == pytest.approx(-6, abs=0.1)


def test_input_with_a_layout():
    driver = MockInput(channels=[6], layouts=["5.1"])
    surround = AudioFormat(sample_rate=48000, layout="5.1")
    side = AudioFormat(sample_rate=48000, layout="5.1(side)")
    with serve(driver) as line_in:
        assert line_in.capabilities().default == surround
        # A clip that states no layout is taken as it is, and the device's layout is reported.
        line_in.play(AudioClip.silence(AudioFormat(sample_rate=48000, channels=6), 0.05))
        assert line_in.get_status().format == surround
        # A clip in another layout is refused, or converted where nothing is lost.
        with pytest.raises(ValueError, match=r"layouts \['5.1'\]"):
            line_in.play(AudioClip.silence(side, 0.05), convert=False)
        with pytest.raises(ValueError, match="without losing SL\\+SR"):
            line_in.play(AudioClip.silence(side, 0.05))
        front = AudioFormat(sample_rate=48000, layout="FR+FL")
        played = line_in.play(AudioClip.sine(front, 1000, duration=0.05))
        assert played.format == surround
        assert played.peak_dbfs(0) == played.peak_dbfs(1) == pytest.approx(-6, abs=0.1)
        assert played.peak_dbfs(2) == played.peak_dbfs(5) == float("-inf")


def test_output_records_in_a_format_it_does_not_give():
    with serve(MockOutput(sample_rates=[48000], channels=[2], layouts=["stereo"], frequency=1000)) as line_out:
        clip = line_out.record(0.2, AudioFormat(sample_rate=8000, sample_format=SampleFormat.MULAW))
        assert clip.format == AudioFormat(sample_rate=8000, sample_format=SampleFormat.MULAW)
        assert clip.frames == 1600
        assert clip.tone_dbfs(1000) == pytest.approx(-6, abs=0.2)
        # Where the format asked for states no layout, the recording has the output's.
        assert line_out.record(0.05, AudioFormat(sample_rate=48000, channels=2)).format.layout == ("FL", "FR")


@dataclass(kw_only=True)
class _FailingOutput(MockOutput):
    """An output whose device fails: at once, or after ``after`` chunks."""

    after: int | None = None
    error: Exception = field(default_factory=lambda: RuntimeError("the device is busy"))

    @asynccontextmanager
    async def source(self, format):
        if self.after is None:
            raise self.error
        async with super().source(format) as chunks:
            yield _first(chunks, self.after)


async def _first(chunks, count):
    async for pcm in chunks:
        if count == 0:
            raise RuntimeError("the device went away")
        count -= 1
        yield pcm


def test_output_says_why_a_capture_could_not_start():
    with (
        serve(_FailingOutput(realtime=False, log_level="CRITICAL")) as line_out,
        pytest.raises(AudioStreamError, match="the output failed: the device is busy") as raised,
    ):
        line_out.record(0.1)
    assert raised.value.code == StreamErrorCode.DEVICE


def test_record_fails_when_the_capture_ends_before_its_duration(tmp_path):
    with serve(_FailingOutput(after=2, realtime=False, log_level="CRITICAL")) as line_out:
        result = CliRunner().invoke(line_out.cli(), ["record", str(tmp_path / "out.wav"), "--duration", "1"])
        assert result.exit_code != 0
        assert "the capture ended after" in result.output


@pytest.mark.parametrize("raw", [False, True])
def test_record_without_a_duration_fails_when_the_device_goes_away(tmp_path, raw):
    out = tmp_path / "out"
    with serve(_FailingOutput(after=2, realtime=False, log_level="CRITICAL")) as line_out:
        result = CliRunner().invoke(line_out.cli(), ["record", str(out), *(["--raw"] if raw else [])])
    assert result.exit_code != 0
    assert "the capture ended after 1920 frames" in result.output
    # What was recorded before the device went away is kept.
    recorded = out.read_bytes() if raw else AudioClip.from_wav(out).data
    assert len(recorded) == 1920 * 2


def test_raw_record_does_not_keep_the_audio(tmp_path, monkeypatch):
    kept = []
    monkeypatch.setattr("jumpstarter_driver_audio.client.AudioClip", lambda format, data: kept.append(data))
    with serve(MockOutput(realtime=False, log_level="WARNING")) as line_out:
        result = CliRunner().invoke(line_out.cli(), ["record", str(tmp_path / "out.pcm"), "--raw", "--duration", "0.5"])
    assert result.exit_code == 0, result.output
    assert len((tmp_path / "out.pcm").read_bytes()) == 24000 * 2
    assert kept == []


@dataclass(kw_only=True)
class _BurstOutput(MockOutput):
    """A device that is silent, plays a tone, and is silent again, each for
    ``part`` seconds and then for ever."""

    part: float = 0.3

    async def _tone(self, format):
        frames = format.frames(self.part)
        silence = bytes(format.frames(self.chunk) * format.frame_size)
        sent = 0
        async for pcm in super()._tone(format):
            yield pcm if frames <= sent < 2 * frames else silence
            sent += len(pcm) // format.frame_size


def test_a_capture_keeps_the_silence_around_a_tone_and_its_place_in_time():
    with serve(_BurstOutput(frequency=1000)) as line_out:
        start = time.monotonic()
        clip = line_out.record(0.9)
        elapsed = time.monotonic() - start
    # The recording is as long as the time that passed: the silence at the start is in it, not waited out.
    assert clip.frames == 43200
    assert 0.85 < elapsed < 3
    samples = clip.samples()
    loud = [i for i, sample in enumerate(samples) if abs(sample) > 0.01]
    assert loud[0] == pytest.approx(14400, abs=2)  # the tone starts 0.3 s in
    assert loud[-1] == pytest.approx(28800, abs=2)  # and ends 0.6 s in
    assert AudioClip(clip.format, clip.data[14400 * 2 : 28800 * 2]).tone_dbfs(1000) == pytest.approx(-6, abs=0.1)


def test_an_open_feed_that_runs_dry_is_counted():
    driver = MockInput(realtime=True)
    tone = AudioClip.sine(SPEECH, 1000, duration=0.05)
    with serve(driver) as line_in:
        line_in.play(AudioClip.sine(SPEECH, 1000, duration=0.3))
        assert line_in.get_status().estimated_underruns == 0
        with line_in.feeder(SPEECH) as feed:
            feed.write(tone.data)
            time.sleep(0.4)  # the feed stays open with nothing to give
            feed.write(tone.data)
        status = line_in.get_status()
        assert (status.frames, status.estimated_underruns) == (2 * tone.frames, 1)
    # The driver gives the device what it was sent, and no more: the silence in between is the device's own.
    assert driver.heard == AudioClip(SPEECH, tone.data * 2)


def test_a_feed_that_is_refused_does_not_replace_the_open_one():
    driver = MockInput(realtime=True, sample_rates=[16000])
    clip = AudioClip.sine(SPEECH, 500, duration=0.4)
    with serve(driver) as line_in:

        def interfere():
            _wait_for(lambda: line_in.get_status().streaming)
            for first_line in (b"{}\n", b'{"format": {"sample_rate": 48000}}\n', b"not json\n"):
                with line_in.stream("feed") as stream:
                    stream.send(first_line)
                    assert line_in.portal.call(_finish_feed, stream.stream).error

        thread = threading.Thread(target=interfere, daemon=True)
        thread.start()
        line_in.play(clip)  # raises if it was replaced
        thread.join(5)
        assert not thread.is_alive()
    assert driver.heard == clip


@dataclass(kw_only=True)
class _ExclusiveInput(MockInput):
    """A device that takes one feed at a time and is slow to let go of it."""

    closing: float = 0.15
    busy: bool = field(default=False, init=False)

    @asynccontextmanager
    async def sink(self, format):
        if self.busy:
            raise RuntimeError("the device is busy")
        self.busy = True
        try:
            async with super().sink(format) as write:
                yield write
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.sleep(self.closing)
            self.busy = False


def test_a_newer_feed_waits_for_the_device_to_be_released():
    driver = _ExclusiveInput(realtime=True, log_level="CRITICAL")
    newer = AudioClip.sine(SPEECH, 500, duration=0.1)
    with serve(driver) as line_in:
        with pytest.raises(AudioStreamError, match="replaced"), line_in.feeder(SPEECH) as older:
            older.write(AudioClip.silence(SPEECH, 0.05).data)
            _wait_for(lambda: line_in.get_status().streaming)
            line_in.play(newer)  # raises "the device is busy" if the sink is opened too early
        assert line_in.get_status().frames == newer.frames
    assert driver.heard == newer


@dataclass(kw_only=True)
class _BusyInput(MockInput):
    """An input whose device cannot be opened."""

    error: Exception = field(default_factory=lambda: RuntimeError("the device is busy"))

    @asynccontextmanager
    async def sink(self, format):
        raise self.error
        yield


def test_a_feed_is_not_entered_when_the_device_does_not_open():
    with serve(_BusyInput(log_level="CRITICAL")) as line_in:
        entered = False
        with (
            pytest.raises(AudioStreamError, match="the input failed: the device is busy") as raised,
            line_in.feeder(SPEECH),
        ):
            entered = True
        assert not entered
        assert raised.value.code == StreamErrorCode.DEVICE


def test_a_combination_the_device_rejects_is_an_unsupported_format():
    rejected = ValueError("the device does not take 16000 Hz with 1 channel as s16le")
    with (
        serve(_BusyInput(error=rejected)) as line_in,
        pytest.raises(ValueError, match="does not take 16000 Hz"),
        line_in.feeder(SPEECH),
    ):
        pass
    with (
        serve(_FailingOutput(error=rejected, realtime=False)) as line_out,
        pytest.raises(ValueError, match="does not take 16000 Hz"),
    ):
        line_out.record(0.1)


def test_the_feed_stream_says_the_device_is_open_before_any_audio():
    with serve(MockInput(layouts=["stereo"], channels=[2])) as line_in, line_in.stream("feed") as stream:
        stream.send(b'{"format": {"sample_rate": 48000, "channels": 2}}\n')
        opened = StreamReply.model_validate_json(stream.receive())
        assert opened.format is not None and opened.format.layout is not None and opened.error is None
        stream.send(b"\0" * 4 * 480)
        assert line_in.portal.call(_finish_feed, stream.stream).frames == 480


def test_stopped_and_replaced_feeds_say_so_in_their_code():
    with serve(MockInput(realtime=True)) as line_in:
        with pytest.raises(AudioStreamError) as stopped, line_in.feeder(SPEECH) as feed:
            feed.write(AudioClip.silence(SPEECH, 0.05).data)
            line_in.stop()
        with pytest.raises(AudioStreamError) as replaced, line_in.feeder(SPEECH) as feed:
            feed.write(AudioClip.silence(SPEECH, 0.05).data)
            line_in.play(AudioClip.silence(SPEECH, 0.05))
    assert (stopped.value.code, replaced.value.code) == (StreamErrorCode.STOPPED, StreamErrorCode.REPLACED)


@dataclass(kw_only=True)
class _SlowInput(MockInput):
    """A device that is slow to take the first audio it is given."""

    @asynccontextmanager
    async def sink(self, format):
        first = True
        async with super().sink(format) as write:

            async def slow(pcm):
                nonlocal first
                if first:
                    first = False
                    await anyio.sleep(0.3)
                await write(pcm)

            yield slow


def test_audio_that_waited_for_a_slow_device_is_not_an_underrun():
    tone = AudioClip.sine(SPEECH, 1000, duration=0.05)
    with serve(_SlowInput()) as line_in:
        with line_in.feeder(SPEECH) as feed:
            feed.write(tone.data)
            feed.write(tone.data)  # here long before the device has taken the first
        status = line_in.get_status()
        assert (status.frames, status.estimated_underruns) == (2 * tone.frames, 0)


@dataclass(kw_only=True)
class _StalledOutput(MockOutput):
    """An output that keeps its capture open and gives no more audio after
    ``after`` chunks."""

    after: int = 2

    @asynccontextmanager
    async def source(self, format):
        async with super().source(format) as chunks:
            yield _stall(chunks, self.after)


async def _stall(chunks, count):
    async for pcm in chunks:
        if count == 0:
            await anyio.sleep_forever()
        count -= 1
        yield pcm


def test_record_gives_up_on_a_device_that_stops_giving_audio(tmp_path):
    with serve(_StalledOutput(realtime=False)) as line_out:
        with pytest.raises(TimeoutError, match="of 16000 frames in 0.3 s"):
            line_out.record(1, SPEECH, timeout=0.3)
        _wait_for(lambda: line_out.get_status().captures == 0)  # the capture was closed
        assert line_out.record(0.04, SPEECH, timeout=5).frames == 640
        result = CliRunner().invoke(
            line_out.cli(), ["record", str(tmp_path / "out.wav"), "--duration", "1", "--timeout", "0.3"]
        )
        assert result.exit_code != 0
        assert AudioClip.from_wav(tmp_path / "out.wav").frames > 0


@dataclass(kw_only=True)
class _SlowToOpenOutput(MockOutput):
    """An output whose device takes ``opening`` seconds to open, or never does."""

    opening: float | None = None

    @asynccontextmanager
    async def source(self, format):
        await (anyio.sleep_forever() if self.opening is None else anyio.sleep(self.opening))
        async with super().source(format) as chunks:
            yield chunks


@pytest.mark.parametrize("opening", [None, 0.5])
def test_the_record_timeout_covers_a_device_that_is_slow_to_open(opening):
    with serve(_SlowToOpenOutput(opening=opening)) as line_out:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="did not open in"):
            line_out.record(0.02, timeout=0.1)
        assert time.monotonic() - started < 0.4
        _wait_for(lambda: line_out.get_status().captures == 0)  # the capture was released
        with pytest.raises(TimeoutError), line_out.capture(timeout=0.1):
            pass
        _wait_for(lambda: line_out.get_status().captures == 0)


def test_a_read_that_timed_out_ends_the_capture():
    with serve(MockOutput(chunk=0.2)) as line_out:
        with line_out.capture() as capture:
            with pytest.raises(TimeoutError):
                capture.read(timeout=0.03)
            time.sleep(0.25)
            assert capture.read() == b""
            assert capture.read(timeout=0.03) == b""
            assert list(capture) == []
            with pytest.raises(AudioStreamError, match="ended after 0 of"):
                capture.record(0.02)
        assert line_out.record(0.2).frames == 9600  # a new capture works


def test_the_base_status_of_the_client_is_not_shadowed():
    with serve(MockInput()) as line_in, serve(MockOutput()) as line_out:
        assert not callable(line_in.status) and not callable(line_out.status)
