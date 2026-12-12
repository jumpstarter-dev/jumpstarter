from __future__ import annotations

import math
from abc import ABCMeta, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import ClassVar

import anyio
from anyio.abc import ObjectStream
from anyio.streams.stapled import StapledObjectStream

from .common import (
    AudioCapabilities,
    AudioClip,
    AudioFormat,
    Layout,
    MicrophoneStatus,
    SampleFormat,
    SpeakerStatus,
    StreamReply,
    StreamRequest,
    _encode,
)
from jumpstarter.driver import Driver, export, exportstream

HEADER_LIMIT = 4096
"""The longest first line a stream may start with, in bytes."""

AudioWriter = Callable[[bytes], Awaitable[None]]
"""Gives the device PCM, in whole frames. Returns once the device has taken it."""


class MicrophoneInterface(metaclass=ABCMeta):
    """A microphone of a device under test: make the device hear something.

    One interface for every way a device can be given audio input: a virtual
    sound card of an emulator or a virtual machine, a sound server, a signal
    generator wired to a board's microphone pins. The caller writes PCM in a
    format it declares, and the backend delivers it to the device in time.

    :meth:`feed` is a byte stream. The client writes one line of JSON, a
    :class:`~jumpstarter_driver_audio.common.StreamRequest` with the ``format``
    of the audio, and then the PCM. The exporter takes the audio only as fast as
    the device consumes it, plus a short buffer. When the client ends the stream,
    the exporter gives the device what is left, then answers with one line, a
    :class:`~jumpstarter_driver_audio.common.StreamReply`, and ends its side.

    The device hears silence while no feed is open. A newer feed replaces an
    older one, and :meth:`stop` ends the feed at once.

    A device with several microphones exports one of these for each, or one
    with several channels where the device captures them together.
    """

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_audio.client.MicrophoneClient"

    @abstractmethod
    async def capabilities(self) -> AudioCapabilities:
        """The formats this microphone takes."""

    @abstractmethod
    async def status(self) -> MicrophoneStatus:
        """If a feed is open, and how much the device was given."""

    @abstractmethod
    async def stop(self) -> None:
        """End the open feed now, without playing what it has left."""

    @abstractmethod
    def feed(self) -> AbstractAsyncContextManager:
        """A byte stream that takes a format line and then PCM."""


class SpeakerInterface(metaclass=ABCMeta):
    """A speaker of a device under test: hear what the device plays.

    One interface for every way a device's audio output can be captured: the
    virtual sound card of an emulator or a virtual machine, a sound server, a
    sound card wired to a board's line out.

    :meth:`capture` is a byte stream. The client writes one line of JSON, a
    :class:`~jumpstarter_driver_audio.common.StreamRequest` with the ``format``
    it wants or none for the backend's default. The exporter answers with one
    line, a :class:`~jumpstarter_driver_audio.common.StreamReply` with the
    ``format`` in use or an ``error``, and then sends PCM from that moment on,
    until the client closes the stream.

    Captures are independent: each one that is open gets the audio.

    A device with several outputs exports one of these for each, or one with
    several channels where the device plays them together.
    """

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_audio.client.SpeakerClient"

    @abstractmethod
    async def capabilities(self) -> AudioCapabilities:
        """The formats this speaker gives."""

    @abstractmethod
    async def status(self) -> SpeakerStatus:
        """How many captures are open."""

    @abstractmethod
    def capture(self) -> AbstractAsyncContextManager:
        """A byte stream that takes a request line and gives a reply line and PCM."""


def _pipe() -> tuple[ObjectStream[bytes], ObjectStream[bytes]]:
    """Two ends of an in-memory byte pipe with a short buffer, so that a slow
    reader holds the writer back."""
    a_send, a_receive = anyio.create_memory_object_stream[bytes](2)
    b_send, b_receive = anyio.create_memory_object_stream[bytes](2)
    return StapledObjectStream(a_send, b_receive), StapledObjectStream(b_send, a_receive)


@asynccontextmanager
async def _served_by(
    serve: Callable[[ObjectStream[bytes]], Awaitable[None]],
) -> AsyncGenerator[ObjectStream[bytes], None]:
    """A stream for the session to forward, with ``serve`` running on its other
    end for as long as the session holds it."""
    ours, theirs = _pipe()
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(serve, ours)
            try:
                async with theirs:
                    yield theirs
            finally:
                tg.cancel_scope.cancel()
    except BaseExceptionGroup as group:
        # The session's own error must leave as it came: gRPC knows what to make of
        # a call that was cancelled, but not of a group that holds one.
        if len(group.exceptions) == 1:
            raise group.exceptions[0] from None
        raise


@dataclass
class _Reader:
    """Reads the first line of a stream, then its PCM in whole frames."""

    stream: ObjectStream[bytes]
    buffer: bytes = b""

    async def request(self) -> StreamRequest:
        while b"\n" not in self.buffer:
            if len(self.buffer) > HEADER_LIMIT:
                raise ValueError("the stream must start with a line of JSON")
            try:
                self.buffer += await self.stream.receive()
            except anyio.EndOfStream:
                raise ValueError("the stream ended before its first line") from None
        line, self.buffer = self.buffer.split(b"\n", 1)
        return StreamRequest.model_validate_json(line)

    async def frames(self, frame_size: int) -> AsyncGenerator[bytes, None]:
        """What follows the first line, in chunks of whole frames. A last,
        incomplete frame is dropped."""
        with suppress(anyio.EndOfStream):
            while True:
                whole = len(self.buffer) - len(self.buffer) % frame_size
                if whole:
                    chunk, self.buffer = self.buffer[:whole], self.buffer[whole:]
                    yield chunk
                self.buffer += await self.stream.receive()


async def _reply(stream: ObjectStream[bytes], reply: StreamReply) -> None:
    await stream.send(reply.model_dump_json(exclude_none=True).encode() + b"\n")


async def _discard(stream: ObjectStream[bytes]) -> None:
    """Read a stream to its end, so that whoever writes to it is not held."""
    with suppress(anyio.EndOfStream):
        while True:
            await stream.receive()


@dataclass
class _Feed:
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    ended_by: str | None = None

    def end(self, reason: str) -> None:
        self.ended_by = self.ended_by or reason
        self.scope.cancel()


@dataclass(kw_only=True)
class MicrophoneDriver(MicrophoneInterface, Driver):
    """The microphone interface over a backend's :meth:`sink`.

    Subclass it and implement :meth:`describe` and :meth:`sink`. This class
    reads the stream, refuses formats the backend does not list, hands the
    backend whole frames, replaces an older feed with a newer one and answers
    the client.
    """

    driver_type: ClassVar[str] = "audio"

    _feed: _Feed | None = field(default=None, init=False)
    _format: AudioFormat | None = field(default=None, init=False)
    _frames: int = field(default=0, init=False)

    @abstractmethod
    def describe(self) -> AudioCapabilities:
        """The formats :meth:`sink` takes."""

    @abstractmethod
    def sink(self, format: AudioFormat) -> AbstractAsyncContextManager[AudioWriter]:
        """Open the device's input for one feed of ``format``, which is one that
        :meth:`describe` lists. It has a layout if the client gave one, or if
        the device has just one for as many channels.

        The context gives a function that takes PCM in whole frames. It must
        return only when the device has room for more, so that the client is
        held to the device's pace. When the feed ends in order the context is
        left normally, and must return once the device has heard everything;
        when the feed is stopped or replaced it is left by cancellation, and
        what is buffered should be dropped. Outside the context the device
        hears silence.
        """

    @export
    async def capabilities(self) -> AudioCapabilities:
        return self.describe()

    @export
    async def status(self) -> MicrophoneStatus:
        return MicrophoneStatus(streaming=self._feed is not None, format=self._format, frames=self._frames)

    @export
    async def stop(self) -> None:
        if self._feed is not None:
            self._feed.end("the feed was stopped")

    @exportstream
    @asynccontextmanager
    async def feed(self):
        async with _served_by(self._run_feed) as stream:
            yield stream

    async def _run_feed(self, stream: ObjectStream[bytes]) -> None:
        if self._feed is not None:
            self._feed.end("a newer feed replaced this one")
        feed = self._feed = _Feed()
        reply = StreamReply(error=None)
        frames = 0
        try:
            with feed.scope:
                reader = _Reader(stream)
                format = (await reader.request()).format
                if format is None:
                    raise ValueError("a feed must start with the format of its audio")
                capabilities = self.describe()
                capabilities.check(format)
                format = capabilities.resolve(format)
                self._format, self._frames = format, 0
                async with self.sink(format) as write:
                    async for pcm in reader.frames(format.frame_size):
                        await write(pcm)
                        frames += len(pcm) // format.frame_size
                        if self._feed is feed:
                            self._frames = frames
            reply = StreamReply(frames=frames, error=feed.ended_by)
        except ValueError as e:  # includes pydantic's ValidationError
            reply = StreamReply(error=str(e))
        except Exception as e:
            self.logger.exception("the microphone feed failed")
            reply = StreamReply(frames=frames, error=f"the microphone failed: {e}")
        finally:
            if self._feed is feed:
                self._feed = None
        with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
            await _reply(stream, reply)
            await _discard(stream)  # a client that is still writing must not be held
            await stream.aclose()


@dataclass(kw_only=True)
class SpeakerDriver(SpeakerInterface, Driver):
    """The speaker interface over a backend's :meth:`source`.

    Subclass it and implement :meth:`describe` and :meth:`source`. This class
    reads the request, refuses formats the backend does not list and sends the
    client the reply and the audio.
    """

    driver_type: ClassVar[str] = "audio"

    _captures: int = field(default=0, init=False)

    @abstractmethod
    def describe(self) -> AudioCapabilities:
        """The formats :meth:`source` gives."""

    @abstractmethod
    def source(self, format: AudioFormat) -> AbstractAsyncContextManager[AsyncIterator[bytes]]:
        """Open the device's output for one capture in ``format``.

        The context gives an iterator of PCM, as the device plays it: silence
        while the device plays nothing, not a pause. Chunks need not hold whole
        frames. The context is left by cancellation when the client closes the
        capture.
        """

    @export
    async def capabilities(self) -> AudioCapabilities:
        return self.describe()

    @export
    async def status(self) -> SpeakerStatus:
        return SpeakerStatus(captures=self._captures)

    @exportstream
    @asynccontextmanager
    async def capture(self):
        async with _served_by(self._run_capture) as stream:
            yield stream

    async def _run_capture(self, stream: ObjectStream[bytes]) -> None:
        with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
            async with stream:
                try:
                    capabilities = self.describe()
                    format = (await _Reader(stream).request()).format or capabilities.default
                    capabilities.check(format)
                    format = capabilities.resolve(format)
                except ValueError as e:
                    await _reply(stream, StreamReply(error=str(e)))
                    return
                async with anyio.create_task_group() as tg:
                    # A client closes a capture by ending its side of the stream.
                    tg.start_soon(self._cancel_when_ended, stream, tg.cancel_scope)
                    await self._send_capture(stream, format)
                    tg.cancel_scope.cancel()

    @staticmethod
    async def _cancel_when_ended(stream: ObjectStream[bytes], scope: anyio.CancelScope) -> None:
        await _discard(stream)
        scope.cancel()

    async def _send_capture(self, stream: ObjectStream[bytes], format: AudioFormat) -> None:
        self._captures += 1
        replied = False
        try:
            async with self.source(format) as chunks:
                await _reply(stream, StreamReply(format=format))
                replied = True
                async for pcm in chunks:
                    await stream.send(pcm)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            raise
        except Exception as e:
            self.logger.exception("the speaker capture failed")
            # Before the reply the client can be told why; after it, only by the end of the audio.
            if not replied:
                await _reply(stream, StreamReply(error=f"the speaker failed: {e}"))
        finally:
            self._captures -= 1


def _default_rates() -> list[int]:
    return [48000, 44100, 16000, 8000]


def _default_sample_formats() -> list[SampleFormat]:
    first = [SampleFormat.S16LE, SampleFormat.S24LE, SampleFormat.S24_32LE, SampleFormat.S32LE, SampleFormat.F32LE]
    return first + [f for f in SampleFormat if f not in first]


@dataclass(kw_only=True)
class _MockFormats:
    sample_rates: list[int] = field(default_factory=_default_rates)
    """Accepted sample rates in hertz. The first is the default."""
    channels: list[int] = field(default_factory=lambda: [1, 2])
    """Accepted channel counts. The first is the default."""
    sample_formats: list[SampleFormat] = field(default_factory=_default_sample_formats)
    """Accepted sample formats. The first is the default."""
    layouts: list[Layout | str] = field(default_factory=list)
    """The layouts of the device, such as ``5.1``. Without any, every layout is
    accepted."""

    def describe(self) -> AudioCapabilities:
        return AudioCapabilities(
            sample_rates=self.sample_rates,
            channels=self.channels,
            sample_formats=self.sample_formats,
            layouts=self.layouts,
            default=AudioFormat(
                sample_rate=self.sample_rates[0], channels=self.channels[0], sample_format=self.sample_formats[0]
            ),
            latency=0.0,
        )


@dataclass(kw_only=True)
class MockMicrophone(_MockFormats, MicrophoneDriver):
    """A microphone with no device behind it, for tests and examples.

    It takes audio in every format it is configured with and keeps the last
    ``keep`` seconds of the latest feed in ``heard``, where a test that
    holds the driver can read it.

    >>> from jumpstarter.common.utils import serve
    >>> from jumpstarter_driver_audio.common import AudioClip, AudioFormat
    >>> speech = AudioFormat(sample_rate=16000)
    >>> with serve(MockMicrophone()) as microphone:
    ...     played = microphone.play(AudioClip.sine(speech, 1000, duration=0.25))
    ...     microphone.status().frames
    4000
    """

    realtime: bool = False
    """Take audio at the pace a device would, not as fast as it arrives."""
    keep: float = 60.0
    """Seconds of the latest feed that ``heard`` holds."""

    _heard_format: AudioFormat | None = field(default=None, init=False)
    _heard: bytearray = field(default_factory=bytearray, init=False)

    @property
    def heard(self) -> AudioClip | None:
        """The audio of the latest feed, or its last ``keep`` seconds."""
        return None if self._heard_format is None else AudioClip(self._heard_format, bytes(self._heard))

    @asynccontextmanager
    async def sink(self, format: AudioFormat) -> AsyncGenerator[AudioWriter, None]:
        limit = format.frames(self.keep) * format.frame_size
        self._heard_format, self._heard = format, bytearray()
        start, taken = anyio.current_time(), 0

        async def write(pcm: bytes) -> None:
            nonlocal taken
            self._heard += pcm
            del self._heard[: max(0, len(self._heard) - limit)]
            taken += len(pcm)
            if self.realtime:
                await anyio.sleep_until(start + taken / format.byte_rate)

        yield write


@dataclass(kw_only=True)
class MockSpeaker(_MockFormats, SpeakerDriver):
    """A speaker with no device behind it, for tests and examples: it plays a
    sine wave, the same on every channel.

    >>> from jumpstarter.common.utils import serve
    >>> with serve(MockSpeaker(frequency=1000, level=-12)) as speaker:
    ...     clip = speaker.record(0.25)
    ...     clip.frames, round(clip.tone_dbfs(1000))
    (12000, -12)
    """

    frequency: float = 440.0
    """The frequency of the tone in hertz."""
    level: float = -6.0
    """The peak level of the tone in dBFS."""
    realtime: bool = True
    """Give audio at the pace a device would, not as fast as it is read."""
    chunk: float = 0.02
    """Seconds of audio in each chunk."""

    @asynccontextmanager
    async def source(self, format: AudioFormat) -> AsyncGenerator[AsyncIterator[bytes], None]:
        yield self._tone(format)

    async def _tone(self, format: AudioFormat) -> AsyncGenerator[bytes, None]:
        amplitude = 10 ** (self.level / 20)
        step = 2 * math.pi * self.frequency / format.sample_rate
        frames = max(1, format.frames(self.chunk))
        start, sent = anyio.current_time(), 0
        while True:
            samples = [
                amplitude * math.sin(step * n) for n in range(sent, sent + frames) for _ in range(format.channels)
            ]
            sent += frames
            if self.realtime:
                await anyio.sleep_until(start + sent / format.sample_rate)
            yield _encode(samples, format.sample_format)
