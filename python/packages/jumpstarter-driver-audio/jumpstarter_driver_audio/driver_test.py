import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from click.testing import CliRunner
from jumpstarter_driver_composite.driver import Composite

from .client import _finish_feed
from .common import AudioClip, AudioFormat, AudioStreamError, SampleFormat
from .driver import MockMicrophone, MockSpeaker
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


def test_microphone_capabilities_and_initial_status():
    driver = MockMicrophone(sample_rates=[16000, 48000], channels=[1], sample_formats=[SampleFormat.S16LE])
    with serve(driver) as microphone:
        capabilities = microphone.capabilities()
        assert capabilities.default == SPEECH
        assert capabilities.supports(AudioFormat(sample_rate=48000))
        assert not capabilities.supports(MUSIC)
        status = microphone.status()
        assert (status.streaming, status.format, status.frames) == (False, None, 0)


@pytest.mark.parametrize("format", [SPEECH, MUSIC, AudioFormat(sample_rate=44100, channels=2, sample_format="s24le")])
def test_microphone_hears_a_clip_in_each_format(format):
    driver = MockMicrophone()
    clip = AudioClip.sine(format, 1000, duration=0.3)
    with serve(driver) as microphone:
        microphone.play(clip)
        status = microphone.status()
        assert (status.streaming, status.format, status.frames) == (False, format, clip.frames)
    assert driver.heard == clip


def test_microphone_refuses_a_format_it_does_not_take():
    driver = MockMicrophone(sample_rates=[48000])
    with serve(driver) as microphone:
        with pytest.raises(ValueError, match="unsupported audio format"):
            microphone.play(AudioClip.silence(SPEECH, 0.1), convert=False)
        # The exporter refuses it too, for a client that does not ask first.
        with microphone.stream("feed") as stream:
            stream.send(b'{"format": {"sample_rate": 16000}}\n' + b"\0" * 320)
            reply = microphone.portal.call(_finish_feed, stream.stream)
        assert "unsupported audio format" in reply.error
    assert driver.heard is None


def test_microphone_refuses_a_stream_without_a_format():
    with serve(MockMicrophone()) as microphone, microphone.stream("feed") as stream:
        stream.send(b"{}\n")
        assert "must start with the format" in microphone.portal.call(_finish_feed, stream.stream).error


def test_microphone_takes_frames_split_between_writes():
    driver = MockMicrophone()
    clip = AudioClip.sine(MUSIC, 440, duration=0.05)
    with serve(driver) as microphone, microphone.feeder(MUSIC) as feed:
        for offset in range(0, len(clip.data), 7):
            feed.write(clip.data[offset : offset + 7])
        feed.write(b"\x01\x02\x03")  # an incomplete frame at the end is dropped
    assert driver.heard == clip


def test_microphone_feed_is_held_to_the_pace_of_the_device():
    with serve(MockMicrophone(realtime=True)) as microphone:
        start = time.monotonic()
        microphone.play(AudioClip.silence(SPEECH, 0.4))
        assert time.monotonic() - start >= 0.35


def test_microphone_stop_ends_the_feed():
    with serve(MockMicrophone(realtime=True)) as microphone:
        # Stop once the feed is open, not after a fixed delay: on a slow machine a stop that comes before the
        # feed has started ends nothing, and the clip then plays for its whole 30 seconds.
        def stop_once_streaming():
            _wait_for(lambda: microphone.status().streaming)
            microphone.stop()

        threading.Thread(target=stop_once_streaming, daemon=True).start()
        start = time.monotonic()
        with pytest.raises(AudioStreamError, match="stopped"):
            microphone.play(AudioClip.silence(SPEECH, 30))
        assert time.monotonic() - start < 10
        assert not microphone.status().streaming


def test_a_newer_feed_replaces_an_older_one():
    driver = MockMicrophone(realtime=True)
    newer = AudioClip.sine(SPEECH, 500, duration=0.1)
    with serve(driver) as microphone:
        with pytest.raises(AudioStreamError, match="replaced"), microphone.feeder(SPEECH) as older:
            older.write(AudioClip.silence(SPEECH, 0.05).data)
            _wait_for(lambda: microphone.status().streaming)
            microphone.play(newer)
            older.write(AudioClip.silence(SPEECH, 0.05).data)
        assert microphone.status().frames == newer.frames
    assert driver.heard == newer


def test_mock_microphone_keeps_the_end_of_a_long_feed():
    driver = MockMicrophone(keep=0.1)
    with serve(driver) as microphone:
        microphone.play(AudioClip.sine(SPEECH, 1000, duration=0.5))
    assert driver.heard is not None and driver.heard.frames == 1600


def test_speaker_records_the_default_format():
    with serve(MockSpeaker(frequency=1000, level=-12, realtime=False)) as speaker:
        assert speaker.status().captures == 0
        clip = speaker.record(0.25)
        assert clip.format == speaker.capabilities().default == AudioFormat(sample_rate=48000)
        assert clip.frames == 12000
        assert clip.tone_dbfs(1000) == pytest.approx(-12, abs=0.1)
        assert clip.tone_dbfs(3000) < -60
        _wait_for(lambda: speaker.status().captures == 0)


@pytest.mark.parametrize("format", [SPEECH, MUSIC, AudioFormat(sample_rate=8000, sample_format="u8")])
def test_speaker_records_the_format_asked_for(format):
    with serve(MockSpeaker(frequency=500, realtime=False)) as speaker:
        clip = speaker.record(0.2, format)
        assert clip.format == format
        assert clip.duration == pytest.approx(0.2)
        for channel in range(format.channels):
            assert clip.tone_dbfs(500, channel) == pytest.approx(-6, abs=0.5)


def test_speaker_refuses_a_format_it_does_not_give():
    with serve(MockSpeaker(sample_rates=[48000])) as speaker:
        with pytest.raises(ValueError, match="unsupported audio format"):
            speaker.record(0.1, SPEECH, convert=False)
        assert speaker.status().captures == 0


def test_speaker_capture_is_continuous_and_in_time():
    with serve(MockSpeaker(frequency=1000)) as speaker, speaker.capture(SPEECH) as capture:
        assert speaker.status().captures == 1
        start = time.monotonic()
        first, second = capture.record(0.2), capture.record(0.2)
        assert time.monotonic() - start >= 0.3
        joined = AudioClip(SPEECH, first.data + second.data)
        assert joined.tone_dbfs(1000) == pytest.approx(-6, abs=0.1)  # no gap or jump between the two


def test_two_captures_are_independent():
    with serve(MockSpeaker(realtime=False)) as speaker, speaker.capture(SPEECH) as a, speaker.capture(MUSIC) as b:
        assert speaker.status().captures == 2
        assert a.record(0.1).format == SPEECH
        assert b.record(0.1).format == MUSIC


def test_record_file(tmp_path):
    with serve(MockSpeaker(realtime=False)) as speaker:
        clip = speaker.record_file(tmp_path / "out.wav", 0.1, MUSIC)
    assert AudioClip.from_wav(tmp_path / "out.wav") == clip


def test_a_device_with_several_microphones_and_speakers(tmp_path):
    front, rear = MockMicrophone(), MockMicrophone()
    device = Composite(
        children={
            "microphone_front": front,
            "microphone_rear": rear,
            "speaker": MockSpeaker(channels=[6], realtime=False),
        }
    )
    AudioClip.sine(SPEECH, 300, duration=0.1).to_wav(tmp_path / "front.wav")
    with serve(device) as client:
        played = client.microphone_front.play_file(tmp_path / "front.wav")
        client.microphone_rear.play(AudioClip.sine(MUSIC, 600, duration=0.1))
        assert client.speaker.record(0.1).format.channels == 6
    assert front.heard == played
    assert rear.heard is not None and rear.heard.format == MUSIC


def test_microphone_cli(tmp_path):
    # pytest live logging (log_cli) resumes its capture over CliRunner's stdout when a
    # driver call logs at INFO, so keep the driver quiet while the CLI output is read.
    driver = MockMicrophone(log_level="WARNING")
    clip = AudioClip.sine(SPEECH, 1000, duration=0.2)
    clip.to_wav(tmp_path / "in.wav")
    (tmp_path / "in.pcm").write_bytes(clip.data)
    with serve(driver) as microphone:
        runner = CliRunner()
        cli = microphone.cli()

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


def test_speaker_cli(tmp_path):
    with serve(MockSpeaker(frequency=1000, realtime=False, log_level="WARNING")) as speaker:
        runner = CliRunner()
        cli = speaker.cli()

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

        # A WAVE file in a format the speaker does not give is converted; raw PCM is refused.
        result = runner.invoke(cli, ["record", str(out), "--duration", "0.1", "--rate", "12000", "--layout", "stereo"])
        assert result.exit_code == 0, result.output
        clip = AudioClip.from_wav(out)
        assert clip.format == AudioFormat(sample_rate=12000, layout="stereo")
        assert clip.tone_dbfs(1000, channel=1) == pytest.approx(-6, abs=0.2)

        result = runner.invoke(cli, ["record", str(raw), "--raw", "--duration", "0.1", "--rate", "12000"])
        assert result.exit_code != 0
        assert "unsupported audio format" in result.output


def test_microphone_converts_a_clip_it_does_not_take():
    driver = MockMicrophone(sample_rates=[48000], channels=[2], sample_formats=[SampleFormat.S24_32LE])
    with serve(driver) as microphone:
        played = microphone.play(AudioClip.sine(SPEECH, 1000, duration=0.3))
    assert played.format == AudioFormat(sample_rate=48000, channels=2, sample_format=SampleFormat.S24_32LE)
    assert driver.heard == played
    assert played.frames == 14400
    for channel in (0, 1):
        assert played.tone_dbfs(1000, channel) == pytest.approx(-6, abs=0.1)


def test_microphone_with_a_layout():
    driver = MockMicrophone(channels=[6], layouts=["5.1"])
    surround = AudioFormat(sample_rate=48000, layout="5.1")
    side = AudioFormat(sample_rate=48000, layout="5.1(side)")
    with serve(driver) as microphone:
        assert microphone.capabilities().default == surround
        # A clip that states no layout is taken as it is, and the device's layout is reported.
        microphone.play(AudioClip.silence(AudioFormat(sample_rate=48000, channels=6), 0.05))
        assert microphone.status().format == surround
        # A clip in another layout is refused, or converted where nothing is lost.
        with pytest.raises(ValueError, match=r"layouts \['5.1'\]"):
            microphone.play(AudioClip.silence(side, 0.05), convert=False)
        with pytest.raises(ValueError, match="without losing SL\\+SR"):
            microphone.play(AudioClip.silence(side, 0.05))
        front = AudioFormat(sample_rate=48000, layout="FR+FL")
        played = microphone.play(AudioClip.sine(front, 1000, duration=0.05))
        assert played.format == surround
        assert played.peak_dbfs(0) == played.peak_dbfs(1) == pytest.approx(-6, abs=0.1)
        assert played.peak_dbfs(2) == played.peak_dbfs(5) == float("-inf")


def test_speaker_records_in_a_format_it_does_not_give():
    with serve(MockSpeaker(sample_rates=[48000], channels=[2], layouts=["stereo"], frequency=1000)) as speaker:
        clip = speaker.record(0.2, AudioFormat(sample_rate=8000, sample_format=SampleFormat.MULAW))
        assert clip.format == AudioFormat(sample_rate=8000, sample_format=SampleFormat.MULAW)
        assert clip.frames == 1600
        assert clip.tone_dbfs(1000) == pytest.approx(-6, abs=0.2)
        # Where the format asked for states no layout, the recording has the speaker's.
        assert speaker.record(0.05, AudioFormat(sample_rate=48000, channels=2)).format.layout == ("FL", "FR")


@dataclass(kw_only=True)
class _FailingSpeaker(MockSpeaker):
    """A speaker whose device fails: at once, or after ``after`` chunks."""

    after: int | None = None

    @asynccontextmanager
    async def source(self, format):
        if self.after is None:
            raise RuntimeError("the device is busy")
        async with super().source(format) as chunks:
            yield _first(chunks, self.after)


async def _first(chunks, count):
    async for pcm in chunks:
        if count == 0:
            raise RuntimeError("the device went away")
        count -= 1
        yield pcm


def test_speaker_says_why_a_capture_could_not_start():
    with (
        serve(_FailingSpeaker(realtime=False, log_level="CRITICAL")) as speaker,
        pytest.raises(ValueError, match="the speaker failed: the device is busy"),
    ):
        speaker.record(0.1)


def test_record_fails_when_the_capture_ends_before_its_duration(tmp_path):
    with serve(_FailingSpeaker(after=2, realtime=False, log_level="CRITICAL")) as speaker:
        result = CliRunner().invoke(speaker.cli(), ["record", str(tmp_path / "out.wav"), "--duration", "1"])
        assert result.exit_code != 0
        assert "the capture ended after" in result.output
