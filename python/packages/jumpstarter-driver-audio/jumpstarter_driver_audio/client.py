from __future__ import annotations

import sys
import time
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import click
from anyio.abc import AnyByteStream

from .common import (
    AudioCapabilities,
    AudioClip,
    AudioFormat,
    AudioStreamError,
    InputStatus,
    OutputStatus,
    SampleFormat,
    StreamReply,
    StreamRequest,
)
from jumpstarter.client import DriverClient
from jumpstarter.client.decorators import driver_click_group
from jumpstarter.streams.blocking import BlockingStream


def _request(format: AudioFormat | None) -> bytes:
    return StreamRequest(format=format).model_dump_json(exclude_none=True).encode() + b"\n"


@dataclass(kw_only=True)
class InputFeed:
    """The client end of a feed: what is written reaches the device in order."""

    stream: BlockingStream
    format: AudioFormat
    """The format of the feed, with the layout of the device where the one
    asked for had none."""

    def write(self, pcm: bytes) -> None:
        """Send PCM in the feed's format. A frame may be split between two
        writes.

        Returning means the audio is on its way, not that the device has heard
        it. The exporter takes audio only at the pace of the device and holds
        very little, but the connection between client and exporter buffers
        too, and that buffer is not bounded in seconds: a writer can be well
        ahead of the device (seconds of speech fit) before ``write`` starts to
        wait. Only leaving the :meth:`~InputClient.feeder` block waits until
        the device has heard everything. A producer that must stay close to
        real time paces itself by its own clock.
        """
        self.stream.send(pcm)


class InputClient(DriverClient):
    """Client for any input backend."""

    def capabilities(self) -> AudioCapabilities:
        """The formats the input takes."""
        return AudioCapabilities.model_validate(self.call("capabilities"))

    def get_status(self) -> InputStatus:
        """If a feed is open, and how much the device was given."""
        return InputStatus.model_validate(self.call("status"))

    def stop(self) -> None:
        """End the open feed now, without playing what it has left."""
        self.call("stop")

    @contextmanager
    def feeder(self, format: AudioFormat) -> Generator[InputFeed, None, None]:
        """Open a live feed of ``format``, for audio that is made as it is played.

        The block is entered once the exporter has opened the device, so a
        device that is busy or broken fails here, before anything is written.
        Leaving the block ends the feed and waits until the device has heard all
        of it.

        Raises ``ValueError`` if the input does not take ``format``, and
        :class:`~jumpstarter_driver_audio.common.AudioStreamError` if the
        device could not be opened or, on leaving, if it failed or the feed was
        stopped or replaced.
        """
        self.capabilities().check(format)
        with self.stream("feed") as stream:
            stream.send(_request(format))
            opened, rest = _first_reply(stream, "feed")
            yield InputFeed(stream=stream, format=opened.format or format)
            reply = self.portal.call(_finish_feed, stream.stream, rest)
        reply.raise_for_error()

    def play(self, clip: AudioClip, *, convert: bool = True) -> AudioClip:
        """Make the device hear ``clip``; returns once it has heard all of it.

        If the input does not take the format of the clip, the clip is
        first converted to the closest format that it takes (see
        :meth:`~jumpstarter_driver_audio.common.AudioCapabilities.closest` and
        :meth:`~jumpstarter_driver_audio.common.AudioClip.convert`). With
        ``convert=False`` such a clip is refused with ``ValueError``. Returns
        the clip as it was played.
        """
        if convert:
            clip = clip.convert(self.capabilities().closest(clip.format))
        format = clip.format
        step = max(format.frame_size, format.byte_rate // 10 // format.frame_size * format.frame_size)
        with self.feeder(format) as feed:
            for offset in range(0, len(clip.data), step):
                feed.write(clip.data[offset : offset + step])
        return clip

    def play_file(self, path: str | Path, *, convert: bool = True) -> AudioClip:
        """Make the device hear a WAVE file, converted if needed as :meth:`play`
        does. Returns the clip as it was played."""
        return self.play(AudioClip.from_wav(path), convert=convert)

    def cli(self):
        @driver_click_group(self)
        def base():
            """Audio input of the device"""

        @base.command()
        def info():
            """Show the formats the input takes and its state"""
            click.echo(self.capabilities().model_dump_json(indent=2, exclude_none=True))
            click.echo(self.get_status().model_dump_json(indent=2, exclude_none=True))

        @base.command()
        @click.argument("file", type=click.File("rb"))
        @click.option("--raw", is_flag=True, help="FILE is PCM with no header, in the format the options give")
        @click.option("--no-convert", is_flag=True, help="Refuse a file in a format the input does not take")
        @_format_options
        def play(file, raw, no_convert, **options):
            """Make the device hear a WAVE FILE ("-" for stdin)

            A WAVE file in a format the input does not take is converted to
            the closest one that it takes. Raw PCM is sent as it is.
            """
            if not raw:
                clip = _or_fail(AudioClip.from_wav, file)
                played = _or_fail(self.play, clip, convert=not no_convert)
                converted = "" if played.format == clip.format else f", converted from {clip.format}"
                click.echo(f"played {played.duration:.2f} s ({played.format}{converted})")
                return
            format = _or_fail(_format, self.capabilities().default, **options)
            _or_fail(_play_raw, self, file, format)

        @base.command()
        @click.argument("frequency", type=click.FloatRange(min=0, min_open=True))
        @click.option("--duration", type=click.FloatRange(min=0), default=1.0, show_default=True, help="Seconds")
        @click.option("--level", type=click.FloatRange(max=0), default=-6.0, show_default=True, help="Peak, in dBFS")
        @_format_options
        def tone(frequency, duration, level, **options):
            """Make the device hear a sine wave of FREQUENCY hertz"""
            format = _or_fail(_format, self.capabilities().default, **options)
            _or_fail(self.play, AudioClip.sine(format, frequency, duration=duration, level=level), convert=False)

        @base.command()
        def stop():
            """End the open feed now"""
            self.stop()

        return base


@dataclass(kw_only=True)
class OutputCapture:
    """The client end of a capture: the audio of the device from the moment the
    capture was opened."""

    stream: BlockingStream
    format: AudioFormat
    """The format of the audio, which is the one asked for, if one was."""
    _buffer: bytes = field(default=b"", repr=False)
    _ended: bool = field(default=False, repr=False)

    def read(self, timeout: float | None = None) -> bytes:
        """The next piece of PCM, waiting for it if needed, or ``b""`` once the
        capture has ended. A frame may be split between two reads.

        With ``timeout``, raises ``TimeoutError`` if nothing arrives within as
        many seconds: the capture is open but the device gives no audio. A
        read that times out ends the capture, because giving up on the
        connection closes it: every later read returns ``b""``, and a caller
        that wants more audio opens a new capture.
        """
        if self._buffer:
            pcm, self._buffer = self._buffer, b""
            return pcm
        if self._ended:
            return b""
        try:
            return self.stream.portal.call(_receive, self.stream.stream, timeout)
        except TimeoutError:
            self._ended = True
            raise
        except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
            self._ended = True
            return b""

    def __iter__(self) -> Iterator[bytes]:
        while pcm := self.read():
            yield pcm

    def record(self, duration: float, *, timeout: float | None = None) -> AudioClip:
        """The next ``duration`` seconds of audio.

        ``duration`` counts audio, not time: a device that stops giving audio
        while the capture stays open would be waited for without end. With
        ``timeout``, raises ``TimeoutError`` if the recording is not complete
        after as many seconds by the clock; that ends the capture, as it does
        for :meth:`read`. Raises
        :class:`~jumpstarter_driver_audio.common.AudioStreamError` if the
        capture ends first.
        """
        return self._record(duration, timeout, None if timeout is None else time.monotonic() + timeout)

    def _record(self, duration: float, timeout: float | None, deadline: float | None) -> AudioClip:
        size = self.format.frames(duration) * self.format.frame_size
        data = bytearray()
        while len(data) < size:
            try:
                pcm = self.read(_left(deadline))
            except TimeoutError:
                frames, of = len(data) // self.format.frame_size, size // self.format.frame_size
                raise TimeoutError(f"the capture gave {frames} of {of} frames in {timeout} s") from None
            if not pcm:
                frames = len(data) // self.format.frame_size
                raise AudioStreamError(f"the capture ended after {frames} of {size // self.format.frame_size} frames")
            data += pcm
        self._buffer = bytes(data[size:])
        return AudioClip(self.format, bytes(data[:size]))


class OutputClient(DriverClient):
    """Client for any output backend."""

    def capabilities(self) -> AudioCapabilities:
        """The formats the output gives."""
        return AudioCapabilities.model_validate(self.call("capabilities"))

    def get_status(self) -> OutputStatus:
        """How many captures are open."""
        return OutputStatus.model_validate(self.call("status"))

    @contextmanager
    def capture(
        self, format: AudioFormat | None = None, *, timeout: float | None = None
    ) -> Generator[OutputCapture, None, None]:
        """Capture what the device plays for as long as the block runs, in
        ``format`` or, without one, in the output's default format.

        Open it before the device is made to play, so that nothing is missed.
        Raises ``ValueError`` if the output does not give ``format``, and
        :class:`~jumpstarter_driver_audio.common.AudioStreamError` if the
        device could not be opened. With ``timeout``, raises ``TimeoutError``
        if the device is not open after as many seconds.
        """
        with self.stream("capture") as stream:
            stream.send(_request(format))
            reply, rest = _first_reply(stream, "capture", timeout)
            if reply.format is None:
                raise AudioStreamError("the output did not say its format")
            yield OutputCapture(stream=stream, format=reply.format, _buffer=rest)

    def record(
        self,
        duration: float,
        format: AudioFormat | None = None,
        *,
        convert: bool = True,
        timeout: float | None = None,
    ) -> AudioClip:
        """Record what the device plays in the next ``duration`` seconds, in
        ``format`` or, without one, in the output's default format.

        If the output does not give ``format``, the audio is recorded in the
        closest format that it gives and then converted. With ``convert=False``
        such a format is refused with ``ValueError``.

        ``duration`` counts audio, not time. With ``timeout``, the capture is
        closed and ``TimeoutError`` raised if the recording is not complete
        after as many seconds by the clock, counted from the call: it covers a
        device that is slow to open as well as one that keeps the capture open
        but gives no audio.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        native = format
        if convert and format is not None:
            native = self.capabilities().closest(format)
        with self.capture(native, timeout=_left(deadline)) as capture:
            clip = capture._record(duration, timeout, deadline)
        return clip if format is None else _as_asked(clip, format)

    def record_file(
        self,
        path: str | Path,
        duration: float,
        format: AudioFormat | None = None,
        *,
        convert: bool = True,
        timeout: float | None = None,
    ) -> AudioClip:
        """Record ``duration`` seconds into a WAVE file, as :meth:`record` does.
        Returns the clip."""
        clip = self.record(duration, format, convert=convert, timeout=timeout)
        clip.to_wav(path)
        return clip

    def cli(self):
        @driver_click_group(self)
        def base():
            """Audio output of the device"""

        @base.command()
        def info():
            """Show the formats the output gives and its state"""
            click.echo(self.capabilities().model_dump_json(indent=2, exclude_none=True))
            click.echo(self.get_status().model_dump_json(indent=2, exclude_none=True))

        @base.command()
        @click.argument("file", type=click.File("wb"))
        @click.option("--duration", type=click.FloatRange(min=0), help="Seconds [default: until interrupted]")
        @click.option("--raw", is_flag=True, help="Write PCM with no header, as it arrives")
        @click.option(
            "--timeout",
            type=click.FloatRange(min=0),
            help="Fail if the device does not open or gives no audio for this many seconds",
        )
        @_format_options
        def record(file, duration, raw, timeout, **options):
            """Record what the device plays into a WAVE FILE ("-" for stdout)

            A WAVE file in a format the output does not give is recorded in the
            closest one that it gives, and then converted. Raw PCM is not.
            """
            _record(self, file, duration, raw, timeout, options)

        return base


def _record(client: OutputClient, file, duration: float | None, raw: bool, timeout: float | None, options) -> None:
    """The ``record`` command."""
    capabilities = client.capabilities()
    wanted = _or_fail(_format, capabilities.default, **options)
    native = wanted if raw else capabilities.closest(wanted)
    _or_fail(capabilities.check, native)
    data = bytearray()  # a WAVE file is written at the end; raw PCM is written as it arrives and not kept
    taken, ended = 0, "by itself"
    with ExitStack() as stack:
        capture = _or_fail(stack.enter_context, client.capture(native, timeout=timeout))
        format = capture.format
        size = None if duration is None else format.frames(duration) * format.frame_size
        try:
            while pcm := capture.read(timeout):
                pcm = pcm if size is None else pcm[: size - taken]
                taken += len(pcm)
                if raw:
                    file.write(pcm)
                    file.flush()
                else:
                    data += pcm
                if size is not None and taken >= size:
                    ended = "complete"
                    break
        except KeyboardInterrupt:
            ended = "interrupted"
        except TimeoutError:
            ended = f"no audio arrived for {timeout} s"
    frames = taken // format.frame_size
    written = format
    if not raw:
        clip = _or_fail(_as_asked, AudioClip(format, bytes(data[: frames * format.frame_size])), wanted)
        clip.to_wav(file)
        written = clip.format
    click.echo(f"recorded {frames / format.sample_rate:.2f} s ({written})", file=sys.stderr)
    # A capture ends by itself only when the exporter ends it (the device failed, or the connection
    # broke). What was recorded is kept, but the command must not exit as if the recording were whole.
    if ended not in ("complete", "interrupted"):
        of = "" if size is None else f" of {size // format.frame_size}"
        why = "" if ended == "by itself" else f": {ended}"
        raise click.ClickException(f"the capture ended after {frames}{of} frames{why}")


def _as_asked(clip: AudioClip, format: AudioFormat) -> AudioClip:
    """A recording in the format that was asked for. Where that states no
    layout, the recording keeps the one the output stated."""
    if format.layout is None and clip.format.channels == format.channels:
        format = format.model_copy(update={"layout": clip.format.layout})
    return clip.convert(format)


def _format_options(command):
    for option in (
        click.option("--layout", help='Position of each channel: a name such as "5.1", or "FL+FR"'),
        click.option("--format", "sample_format", type=click.Choice([f.value for f in SampleFormat])),
        click.option("--channels", type=click.IntRange(min=1)),
        click.option("--rate", "sample_rate", type=click.IntRange(min=1), help="Sample rate in hertz"),
    ):
        command = option(command)
    return command


def _format(
    default: AudioFormat,
    *,
    sample_rate: int | None = None,
    channels: int | None = None,
    sample_format: str | None = None,
    layout: str | None = None,
) -> AudioFormat:
    """The default format, with the parts the options give replaced."""
    fields: dict = {
        "sample_rate": sample_rate or default.sample_rate,
        "sample_format": sample_format or default.sample_format,
        "channels": channels,
        "layout": layout,
    }
    if layout is None and channels in (None, default.channels):
        fields |= {"channels": default.channels, "layout": default.layout}
    return AudioFormat.model_validate(fields)


def _or_fail(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except (ValueError, AudioStreamError, TimeoutError) as e:
        raise click.ClickException(str(e)) from None


def _play_raw(client: InputClient, file, format: AudioFormat) -> None:
    with client.feeder(format) as feed:
        while pcm := file.read(format.byte_rate // 10 or format.frame_size):
            feed.write(pcm)


def _left(deadline: float | None) -> float | None:
    """Seconds until ``deadline``, by the clock that set it."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


async def _receive(stream: AnyByteStream, timeout: float | None) -> bytes:
    with anyio.fail_after(timeout):
        return await stream.receive()


def _first_reply(stream: BlockingStream, what: str, timeout: float | None = None) -> tuple[StreamReply, bytes]:
    """The exporter's first line, which says that the device is open, and what
    came after it. Raises what the line says if the device is not open, and
    ``TimeoutError`` if the line is not here after ``timeout`` seconds."""
    deadline = None if timeout is None else time.monotonic() + timeout
    line = b""
    while b"\n" not in line:
        try:
            line += stream.portal.call(_receive, stream.stream, _left(deadline))
        except TimeoutError:
            raise TimeoutError(f"the {what} did not open in {timeout} s") from None
        except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
            raise AudioStreamError(f"the {what} ended before it started") from None
    line, rest = line.split(b"\n", 1)
    reply = StreamReply.model_validate_json(line)
    reply.raise_for_error()
    return reply, rest


async def _finish_feed(stream: AnyByteStream, answer: bytes = b"") -> StreamReply:
    """End a feed in order: say we are done, then read the exporter's last
    line, which it sends once the device has heard everything. ``answer`` is
    what was already read of it."""
    with suppress(anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
        await stream.send_eof()
        while True:
            answer += await stream.receive()
    lines = answer.strip().splitlines()
    if not lines:
        return StreamReply(error="the feed ended without an answer from the exporter")
    return StreamReply.model_validate_json(lines[-1])
