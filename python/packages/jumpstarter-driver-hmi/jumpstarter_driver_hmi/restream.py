"""A WebRTC HMI's picture as the framed ``video`` stream, made on the client's side.

An HMI whose device has a WebRTC streamer of its own (``transports`` is ``["webrtc"]``) is played by a viewer that has
a WebRTC stack **and** a socket to the streamer, or to its relay through ``webrtc_relay()``. A browser has the stack
but not always the socket: a page served from somewhere else than the machine the browser runs on (an IDE in the
browser, a hosted portal) reaches its server over HTTP and nothing else, and a TURN relay is not HTTP.

This is the viewer for that case, on the client's side of the lease: it joins the HMI's WebRTC session itself (with
`aiortc <https://github.com/aiortc/aiortc>`_), through the relay on a loopback port of its own, and gives what it
receives as the interface's framed stream. :class:`~jumpstarter_driver_hmi.client.HmiClient` offers it as the HMI's
``video`` stream, and says so in ``hmi_info()["transports"]``, when the exporter's HMI has no framed stream of its own.

The stream is one of two, and the reader says which it can show:

``mjpeg``
    A codec line and one JPEG picture per frame, which every viewer of the framed transport plays. It costs the
    client's machine a video decode and a JPEG encode per frame, so the frames are limited to :data:`MAX_FPS`, and it
    is some ten times the bytes of what the streamer sent. It is what a reader that says nothing is given.
``vp8``
    The streamer's own VP8 frames, as they arrived: nothing is decoded and nothing encoded again. A reader that
    writes ``{"decodes": ["vp8", ...]}`` on the stream is given it, from the next key picture on.

A picture the reader has not taken yet is dropped, not queued, so the stream stays at the present; in ``vp8`` the
pictures after a dropped one cannot be shown without it, so the streamer is asked for a key picture and the stream
goes on from that. ``{"resync": true}`` asks for one too. A reader of ``vp8`` that is behind (pictures wait here for
it, or it says so itself with ``{"lag": seconds}``) has the streamer told to send less, as a path that queues does:
see :class:`PathEstimate`. Only the shown display is asked of the streamer: another display's picture and the sound
are not sent at all. Nothing is recorded. Input does not pass through here: it is the HMI's ``input()`` stream, as
for every transport.

``aiortc`` is an optional dependency (the ``restream`` extra): without it :func:`available` is false and the HMI is
as the exporter declares it.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import queue
import re
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from fractions import Fraction
from typing import Any

import anyio
from anyio import to_thread
from anyio.abc import TaskGroup

from .common import CodecLine, pack_media
from .webrtc import MAX_SIGNAL_LINE_BYTES
from jumpstarter.common import TemporaryTcpListener
from jumpstarter.streams.common import forward_stream

logger = logging.getLogger(__name__)

#: Most pictures a second that are passed on: each is decoded and encoded again on the client's machine.
MAX_FPS = 60
#: The bit rate the JPEG encoder aims at, in bits per second (a 720p picture at ``MAX_FPS`` is sharp at this).
BIT_RATE = 16_000_000
#: How long the device's offer, and then its first picture, may take.
START_TIMEOUT_S = 30.0
#: JPEG pictures that wait for the reader: with these waiting, a new one is not sent.
QUEUE_FRAMES = 2
#: VP8 frames that wait for the reader (about half a second of them, and a hundredth of the bytes of as many JPEGs):
#: they arrive in bursts, and each needs the one before it. More than these and the stream starts again at a key
#: picture.
VP8_QUEUE_FRAMES = 30


def available() -> bool:
    """Whether this machine can join a WebRTC session itself: ``aiortc`` and ``av`` are installed."""
    return importlib.util.find_spec("aiortc") is not None and importlib.util.find_spec("av") is not None


#: The most this viewer tells the streamer it can take, in bits per second: see :class:`PathEstimate`.
RECEIVE_BIT_RATE = 8_000_000
#: The least it tells it: a picture that is still read, on a path that carries next to nothing.
MIN_RECEIVE_BIT_RATE = 150_000
#: How often the streamer is told, in seconds.
ESTIMATE_INTERVAL_S = 0.5
#: The packets wait this long on the way (milliseconds, more than they do at best) before the rate is lowered...
QUEUE_HIGH_MS = 250
#: ...and less than this before it is raised again.
QUEUE_LOW_MS = 80
#: How much of the rate is kept when it is lowered, and how much is added when it is raised.
LOWER_BY, RAISE_BY = 0.7, 1.08
#: How much is added near the rate at which the path last queued (from 0.8 to 1.2 times that rate): what the path
#: carries is found again without a long queue every time.
RAISE_NEAR_BY, NEAR = 1.01, (0.8, 1.2)
#: For how many intervals a lowered rate is left alone: the queue is still there until the streamer has followed.
HOLD_INTERVALS = 3
#: A rate that was lowered is not raised past this many times what arrives: a streamer with little to send (a
#: picture that is still) proves nothing about a path, and the rate follows what it sends when it has more.
PROVEN_BY = 1.5
#: For how many intervals the least a packet has waited is remembered: what the path does at best.
BASELINE_INTERVALS = 120
#: A reader's own word of how far behind it is (``lag``) counts for this long, in seconds.
LAG_LASTS_S = 3.0
#: ``abs-send-time`` is 24 bits of seconds with 18 bits of fraction: it starts again every 64 seconds.
_SEND_TIME_WRAP_MS = 64_000.0


class PathEstimate:
    """What this viewer tells the streamer it can receive (REMB), from how long the packets wait on the way.

    A WebRTC receiver estimates the path from how evenly the packets arrive, and the sender follows it. Here the
    packets come through the lease, a TCP stream by way of the relay: they arrive in bursts whatever the path can
    carry, and nothing is ever lost. An estimate made from that says a few hundred kilobits a second on a path that
    carries a hundred times as much, and a streamer that believes it leaves pictures out and blurs the ones it sends
    as soon as the picture moves.

    What a TCP path does when it is asked for more than it carries is queue: every packet arrives later than the one
    before it. Each packet says when it was sent (``abs-send-time``), so how long it was on the way is known up to a
    constant, and the least any packet took lately is what the path does when nothing waits. The time on the way
    above that least is the queue. The rate starts at :data:`RECEIVE_BIT_RATE`, which a good path carries easily; it
    is lowered, to less than what arrives, when the queue is long (:data:`QUEUE_HIGH_MS`) and still growing, and
    raised again while it is short (:data:`QUEUE_LOW_MS`): quickly at first, and slowly near the rate at which the
    path queued, and never far past what arrives. The bursts do not count: of every interval, the packet that waited
    least is the one that is looked at.

    One estimate is for one path: the receivers of a session's displays share it, and the rate is the session's.

    The path does not end at this viewer when it passes the streamer's own frames on (``vp8``): what reads them may
    be slower than what brought them here, and nothing between the two makes the pictures smaller. ``reader`` says
    how far behind the reader is, in milliseconds, and what part of the bytes it was offered it took; a reader that
    is behind counts as a queue does, and the rate is lowered to what it took.

    It stands where ``aiortc``'s ``RemoteBitrateEstimator`` does in a receiver, and is asked the same way.
    """

    def __init__(
        self,
        ceiling: int = RECEIVE_BIT_RATE,
        floor: int = MIN_RECEIVE_BIT_RATE,
        interval_s: float = ESTIMATE_INTERVAL_S,
        reader: Any = None,
    ) -> None:
        self._ceiling, self._floor = ceiling, floor
        self._reader = reader
        #: How far behind the reader of the frames was at the last interval (milliseconds).
        self.reader_ms = 0.0
        self._interval_ms = interval_s * 1000
        #: The rate the streamer was last told, in bits per second.
        self.bit_rate = ceiling
        #: How long the packets waited in the last interval, above the least they have lately (milliseconds).
        self.queue_ms = 0.0
        #: The bytes that arrived in the last interval, as bits per second.
        self.received_bit_rate = 0
        self._next_ms: float | None = None
        self._last_send_ms: float | None = None
        self._turns = 0  # how often the send time has started again
        self._least: float | None = None  # of this interval
        self._bytes = 0
        self._baseline: deque[float] = deque(maxlen=BASELINE_INTERVALS)
        self._queued_at: float | None = None  # the rate at which the path last queued
        self._hold = 0  # intervals for which a lowered rate is left alone
        self._lowered = False  # whether the path has ever queued: until then the most is what is told
        self._sources: list[int] = []

    def _on_the_way(self, abs_send_time: int, arrival_time_ms: int) -> float:
        """How long a packet was on the way, up to a constant (the two clocks are not the same)."""
        send_ms = abs_send_time * 1000 / (1 << 18)
        if self._last_send_ms is not None:
            # packets are a little out of order at most: a step back of half a turn is a new turn, not an old packet
            if send_ms < self._last_send_ms - _SEND_TIME_WRAP_MS / 2:
                self._turns += 1
            elif send_ms > self._last_send_ms + _SEND_TIME_WRAP_MS / 2:
                self._turns -= 1
        self._last_send_ms = send_ms
        return arrival_time_ms - (send_ms + self._turns * _SEND_TIME_WRAP_MS)

    def _lower(self, carried: int) -> None:
        """Lower the rate to less than what was ``carried``, unless it was lowered a moment ago."""
        if self._hold:
            return
        # no more than what arrives: the streamer may be sending less than it was told it could
        self._queued_at = min(self.bit_rate, max(carried, self._floor))
        self.bit_rate = max(self._floor, int(self._queued_at * LOWER_BY))
        self._hold, self._lowered = HOLD_INTERVALS, True

    def _raise(self) -> None:
        """Raise the rate: slowly near where the path last queued, and not far past what arrives."""
        near = self._queued_at is not None and self.bit_rate >= self._queued_at * NEAR[0]
        if near and self.bit_rate > self._queued_at * NEAR[1]:
            near, self._queued_at = False, None  # the path carries more than it did
        raised = min(self._ceiling, int(self.bit_rate * (RAISE_NEAR_BY if near else RAISE_BY)) + 1)
        if not self._lowered or raised <= self.received_bit_rate * PROVEN_BY:
            self.bit_rate = raised

    def add(
        self, *, abs_send_time: int, arrival_time_ms: int, payload_size: int, ssrc: int
    ) -> tuple[int, list[int]] | None:
        """Take one packet; ``(bit rate, sources)`` when it is time to tell the streamer again, ``None`` otherwise."""
        if ssrc not in self._sources:
            self._sources.append(ssrc)
        took = self._on_the_way(abs_send_time, arrival_time_ms)
        self._least = took if self._least is None else min(self._least, took)
        self._bytes += payload_size
        if self._next_ms is None:  # the first packet: the streamer is told at once
            self._next_ms = arrival_time_ms + self._interval_ms
            return self.bit_rate, list(self._sources)
        if arrival_time_ms < self._next_ms:
            return None
        elapsed_ms = self._interval_ms + (arrival_time_ms - self._next_ms)
        self.received_bit_rate = int(self._bytes * 8000 / elapsed_ms)
        self._baseline.append(self._least)
        before, self.queue_ms = self.queue_ms, self._least - min(self._baseline)
        behind, took = self._reader() if self._reader is not None else (0.0, 1.0)
        behind_before, self.reader_ms = self.reader_ms, behind
        self._hold = max(0, self._hold - 1)
        if behind > QUEUE_HIGH_MS:
            # a reader's queue is short and does not grow for long: it is lowered for while it is not emptying
            if behind > behind_before * 0.8:
                self._lower(int(self.received_bit_rate * min(1.0, max(0.0, took))))
        elif self.queue_ms > QUEUE_HIGH_MS:
            if self.queue_ms > before:
                self._lower(self.received_bit_rate)
        elif self.queue_ms < QUEUE_LOW_MS and behind < QUEUE_LOW_MS:
            self._raise()
        self._least, self._bytes = None, 0
        self._next_ms = arrival_time_ms + self._interval_ms
        return self.bit_rate, list(self._sources)


#: Where a receiver of ``aiortc`` keeps its estimator (a private name: there is no other way to it).
_ESTIMATOR = "_RTCRtpReceiver__remote_bitrate_estimator"


def follow_the_path(receiver: Any, estimate: PathEstimate) -> bool:
    """Have ``receiver`` tell the streamer what the path carries (``estimate``, which the receivers of one session
    share). False, and nothing changed, for a receiver that makes no estimate (sound) or an ``aiortc`` that keeps it
    somewhere else."""
    if getattr(receiver, _ESTIMATOR, None) is None:
        return False
    setattr(receiver, _ESTIMATOR, estimate)
    return True


#: Where a receiver of ``aiortc`` keeps the frames its decoder is to take, and the sources it hears from.
_DECODER_QUEUE = "_RTCRtpReceiver__decoder_queue"
_ACTIVE_SOURCES = "_RTCRtpReceiver__active_ssrc"
#: The least time between two key pictures asked of the streamer, in seconds.
KEY_PICTURE_INTERVAL_S = 0.5


def vp8_key_size(frame: bytes) -> tuple[int, int] | None:
    """``(width, height)`` of a VP8 key frame, or ``None`` for a frame that is not one (RFC 6386, section 9.1)."""
    if len(frame) < 10 or frame[0] & 1 or frame[3:6] != b"\x9d\x01\x2a":
        return None
    return int.from_bytes(frame[6:8], "little") & 0x3FFF, int.from_bytes(frame[8:10], "little") & 0x3FFF


class FrameTap(queue.Queue):
    """Stands where a receiver of ``aiortc`` keeps the frames for its decoder: every frame the receiver has put
    together from its packets passes here, still encoded.

    ``taken(codec name, frame, RTP timestamp)`` is called for each, in the event loop. The frame goes on to the
    decoder only while ``decoding`` is set: a frame that nobody will look at decoded is not decoded.
    """

    def __init__(self, taken: Any = None, decoding: bool = True) -> None:
        super().__init__()
        self.taken = taken
        self.decoding = decoding

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
        if item is None:  # the receiver has stopped: its decoder is told
            super().put(item, block, timeout)
            return
        if self.taken is not None:
            try:
                codec, encoded = item
                self.taken(str(codec.name).lower(), bytes(encoded.data), int(encoded.timestamp))
            except Exception:  # what aiortc puts here is its own business: the decoder still has it
                logger.debug("an encoded frame was not understood", exc_info=True)
        if self.decoding:
            super().put(item, block, timeout)


def tap(receiver: Any, taken: Any = None, decoding: bool = True) -> FrameTap | None:
    """Put a :class:`FrameTap` in ``receiver``. ``None``, and nothing changed, for an ``aiortc`` that keeps its
    frames somewhere else, or a receiver that has frames waiting already."""
    kept = getattr(receiver, _DECODER_QUEUE, None)
    if not isinstance(kept, queue.Queue) or isinstance(kept, FrameTap) or not kept.empty():
        return None
    made = FrameTap(taken, decoding)
    setattr(receiver, _DECODER_QUEUE, made)
    return made


_VP8_LINE = re.compile(r"^a=rtpmap:(\d+) VP8/90000\s*$", re.MULTILINE)


def most_bit_rate(sdp: str, kbit: int) -> str:
    """``sdp`` (an answer) with the most the streamer may spend on a VP8 picture set to ``kbit`` kilobits a second.

    A WebRTC sender has a most of its own for a picture of each size, about 2.5 Mbit/s for the pictures an HMI has:
    enough for a face, and not for a screen of small text that scrolls, which it then blurs however much the path
    carries. It takes another most from the answer (``x-google-max-bitrate``, of libwebrtc, which the streamer is
    made of), and what the path carries is still what :class:`PathEstimate` tells it.
    """
    for payload in dict.fromkeys(_VP8_LINE.findall(sdp)):
        asked = f"x-google-max-bitrate={kbit}"
        had = re.search(rf"^a=fmtp:{payload} (.*?)\s*$", sdp, re.MULTILINE)
        if had is not None:
            if "x-google-max-bitrate" not in had.group(1):
                sdp = sdp[: had.end(1)] + ";" + asked + sdp[had.end(1) :]
        else:
            sdp = re.sub(
                rf"^(a=rtpmap:{payload} VP8/90000)(\s*)$", rf"\1\r\na=fmtp:{payload} {asked}\2", sdp, flags=re.MULTILINE
            )
    return sdp


class RestreamError(RuntimeError):
    """The device's WebRTC session could not be joined, or ended."""


class Pacer:
    """Says which pictures are passed on so that there are at most ``fps`` a second."""

    def __init__(self, fps: float = MAX_FPS) -> None:
        self._interval = 1.0 / fps
        self._next = 0.0

    def take(self, now: float) -> bool:
        """Whether the picture that arrived at ``now`` (seconds, any clock) is passed on."""
        if now < self._next:
            return False
        # a picture that is late does not make the ones after it early
        self._next = max(self._next + self._interval, now + self._interval / 2)
        return True


class JpegEncoder:
    """Decoded pictures as JPEGs. One encoder for one picture size: a new size makes a new one."""

    def __init__(self) -> None:
        self._context: Any = None
        self._size: tuple[int, int] | None = None
        self._count = 0

    def encode(self, frame: Any) -> bytes:
        """One ``av.VideoFrame`` as a complete JPEG picture."""
        import av  # ty: ignore[import-not-found]

        size = (frame.width, frame.height)
        if self._context is None or size != self._size:
            context = av.CodecContext.create("mjpeg", "w")
            context.width, context.height = size
            context.pix_fmt = "yuvj420p"
            context.time_base = Fraction(1, MAX_FPS)
            context.bit_rate = BIT_RATE
            self._context, self._size = context, size
        picture = frame.reformat(format="yuvj420p")
        # the encoder's own clock: the pictures that are passed on, counted (the source's times have gaps where
        # pictures were left out, and its time base is not the encoder's)
        picture.pts = self._count
        picture.time_base = self._context.time_base
        self._count += 1
        return b"".join(bytes(packet) for packet in self._context.encode(picture))


class FramedStream:
    """What :func:`restream` gives: the framed stream of one viewer, as a driver's byte stream is read.

    ``receive()`` is the next frame (a config frame first, and again when the picture's size or codec changes);
    ``send()`` takes the viewer's lines: ``decodes`` (what it can show), ``resync`` and ``lag`` (how far behind it is);
    ``aclose()`` ends the session.
    """

    def __init__(self, receive: Any, close: Any, said: Any = None) -> None:
        self._receive = receive
        self._close = close
        self._said = said
        self._lines = b""

    async def receive(self, max_bytes: int = 65536) -> bytes:
        try:
            return await self._receive()
        except anyio.ClosedResourceError as e:
            raise anyio.EndOfStream from e

    async def send(self, item: bytes) -> None:
        if self._said is None:
            return
        self._lines += bytes(item)
        if len(self._lines) > MAX_SIGNAL_LINE_BYTES and b"\n" not in self._lines:
            self._lines = b""  # not a line of a viewer's: nothing is kept of it
            return
        *lines, self._lines = self._lines.split(b"\n")
        for line in lines:
            with suppress(ValueError):
                said = json.loads(line)
                if isinstance(said, dict):
                    self._said(said)

    async def send_eof(self) -> None:
        return None

    async def aclose(self) -> None:
        await self._close()


async def _lines(stream: Any) -> AsyncGenerator[dict]:
    """The exporter's signaling messages, one JSON object per line."""
    buffer = b""
    while True:
        try:
            chunk = await stream.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError):
            return
        buffer += chunk
        if len(buffer) > MAX_SIGNAL_LINE_BYTES and b"\n" not in buffer:
            raise RestreamError("the HMI's signaling sent a line that is too long")
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            with suppress(ValueError):
                message = json.loads(line)
                if isinstance(message, dict):
                    yield message


async def _say(stream: Any, message: dict) -> None:
    await stream.send(json.dumps(message, separators=(",", ":")).encode() + b"\n")


class _Viewer:
    """One session with the HMI's streamer: its peer connection, and what it passes on."""

    def __init__(self, client: Any, signal: Any, tasks: TaskGroup, display: str | None) -> None:
        self.client = client
        self.signal = signal
        self.tasks = tasks
        self.display = display
        self.mid: str | None = None  # the media section of the shown display, once the offer has said
        self.pumping = False
        self.peer: Any = None
        # of the path to the streamer, for every display's receiver, and of the reader after it
        self.estimate = PathEstimate(reader=self.behind)
        self.codec = "mjpeg"  # what the reader is given: "vp8" once it has said it shows that
        self.decodes: tuple[str, ...] = ()  # what the reader has said it shows
        self.receiver: Any = None  # of the shown display
        self.frames: FrameTap | None = None  # its encoded frames
        self.line: CodecLine | None = None  # the codec line the reader was last sent
        self.need_key = True  # vp8: nothing is passed on until a key picture
        self.asked_at = 0.0  # when the streamer was last asked for one
        self.dropped = 0  # pictures the reader did not take
        self.send, self.taken = anyio.create_memory_object_stream[bytes](VP8_QUEUE_FRAMES)
        # when each frame the reader has yet to take was put, and its size
        self.waiting: deque[tuple[float, int]] = deque()
        self.offered = self.took = 0  # bytes of vp8 the reader was offered and took, since the estimate last asked
        self.lag_s, self.lag_at = 0.0, 0.0  # what the reader last said of itself, and when

    def put(self, frame: bytes) -> None:
        """One frame for the reader, if there is room for it (``anyio.WouldBlock`` if not)."""
        self.send.send_nowait(frame)
        self.waiting.append((time.monotonic(), len(frame)))

    async def receive(self) -> bytes:
        """The next frame, for the reader."""
        frame = await self.taken.receive()
        if self.waiting:
            self.took += self.waiting.popleft()[1]
        return frame

    def behind(self) -> tuple[float, float]:
        """How far behind the reader of the streamer's own frames is (milliseconds), and what part of the bytes it
        was offered it took since this was last asked. A reader of JPEG pictures is never behind: a picture it has
        not taken is not sent, and the streamer has nothing to do with their size."""
        offered, took, self.offered, self.took = self.offered, self.took, 0, 0
        if self.codec != "vp8":
            return 0.0, 1.0
        now = time.monotonic()
        waited = (now - self.waiting[0][0]) * 1000 if self.waiting else 0.0
        said = self.lag_s * 1000 if now - self.lag_at < LAG_LASTS_S else 0.0
        return max(waited, said), (min(1.0, took / offered) if offered else 1.0)

    async def relay_server(self, stack: AsyncExitStack, relay: dict) -> Any:
        """The relay of the exporter's side behind a loopback port of this machine, as an ICE server."""
        from aiortc import RTCIceServer  # ty: ignore[import-not-found]

        client = self.client

        async def handle(connection: Any) -> None:
            async with connection, client.stream_async("webrtc_relay") as stream, forward_stream(connection, stream):
                pass

        # on the relay's own port when it is free here: the address is then the one the device knows it by
        port = relay.get("port") if isinstance(relay.get("port"), int) else 0
        try:
            listener = TemporaryTcpListener(handle, local_host="127.0.0.1", local_port=port, reuse_port=False)
            address = await stack.enter_async_context(listener)
        except OSError:
            listener = TemporaryTcpListener(handle, local_host="127.0.0.1", local_port=0, reuse_port=False)
            address = await stack.enter_async_context(listener)
        logger.debug("relay on %s:%s", address[0], address[1])
        return RTCIceServer(
            urls=f"turn:{address[0]}:{address[1]}?transport=tcp",
            username=relay.get("username"),
            credential=relay.get("credential"),
        )

    async def pump(self, track: Any) -> None:
        """The pictures of the shown display, as frames of the stream."""
        from aiortc.mediastreams import MediaStreamError  # ty: ignore[import-not-found]

        pacer, encoder = Pacer(), JpegEncoder()
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError:  # the track ended
                self.send.close()
                return
            if self.codec != "mjpeg" or not pacer.take(time.monotonic()):
                continue
            try:
                jpeg = await to_thread.run_sync(encoder.encode, frame)
            except (ValueError, OSError):  # PyAV's errors are one or the other
                logger.debug("a picture could not be encoded", exc_info=True)
                continue
            if not jpeg:
                continue
            if self.codec != "mjpeg":  # the reader was given the streamer's own frames while this one was encoded
                continue
            line = self.line
            if line is None or (line.codec, line.width, line.height) != ("mjpeg", frame.width, frame.height):
                line = self.line = CodecLine(codec="mjpeg", width=frame.width, height=frame.height, fps=MAX_FPS)
                with suppress(anyio.WouldBlock, anyio.ClosedResourceError, anyio.BrokenResourceError):
                    self.put(line.frame())
            if self.send.statistics().current_buffer_used >= QUEUE_FRAMES:
                continue  # the reader has not taken the ones before it
            with suppress(anyio.WouldBlock, anyio.ClosedResourceError, anyio.BrokenResourceError):
                self.put(pack_media(time.time_ns() // 1000, jpeg))

    def encoded(self, codec: str, frame: bytes, timestamp: int) -> None:
        """One frame of the shown display as the streamer encoded it: passed on as it is, to a reader of ``vp8``."""
        if self.codec != "vp8" or codec != "vp8":
            return
        size = vp8_key_size(frame)
        self.offered += len(frame)
        if self.need_key and size is None:
            self.ask_for_key()
            return
        try:
            if size is not None:
                line = self.line
                if line is None or (line.codec, line.width, line.height) != ("vp8", *size):
                    line = self.line = CodecLine(codec="vp8", width=size[0], height=size[1], fps=MAX_FPS)
                    self.put(line.frame())
            self.put(pack_media(time.time_ns() // 1000, frame))
            self.need_key = False
        except anyio.WouldBlock:
            # the reader is behind: the pictures after this one cannot be shown without it
            self.dropped += 1
            self.need_key = True
            self.ask_for_key()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass

    def ask_for_key(self) -> None:
        """Ask the streamer for a key picture of the shown display, and not too often."""
        now = time.monotonic()
        if self.receiver is None or now - self.asked_at < KEY_PICTURE_INTERVAL_S:
            return
        self.asked_at = now
        self.tasks.start_soon(self._ask_for_key, self.receiver)

    async def _ask_for_key(self, receiver: Any) -> None:
        ask = getattr(receiver, "_send_rtcp_pli", None)
        for source in list(getattr(receiver, _ACTIVE_SOURCES, None) or ()):
            if ask is not None:
                with suppress(Exception):  # a receiver that has stopped
                    await ask(source)

    def choose(self) -> None:
        """Give the reader what it has said it shows: the streamer's own frames where it shows them and they can be
        had, JPEG pictures otherwise. A change takes hold at the next key picture."""
        codec = "vp8" if "vp8" in self.decodes and self.frames is not None else "mjpeg"
        if codec == self.codec:
            return
        logger.debug("the reader is given %s", codec)
        self.codec = codec
        self.need_key = True
        if self.frames is not None:
            self.frames.decoding = codec == "mjpeg"
        self.ask_for_key()  # the decoder, or the reader, starts at a key picture

    def said(self, line: dict) -> None:
        """A line the reader wrote on the stream."""
        decodes = line.get("decodes")
        if isinstance(decodes, list):
            self.decodes = tuple(str(name).lower() for name in decodes if isinstance(name, str))
            self.choose()
        lag = line.get("lag")
        if isinstance(lag, (int, float)) and not isinstance(lag, bool) and lag >= 0:
            self.lag_s, self.lag_at = float(lag), time.monotonic()
        if line.get("resync") and self.codec == "vp8":
            self.need_key = True
            self.ask_for_key()

    async def drain(self, track: Any) -> None:
        """A track that is not shown is read all the same, or its packets pile up."""
        from aiortc.mediastreams import MediaStreamError  # ty: ignore[import-not-found]

        with suppress(MediaStreamError):
            while True:
                await track.recv()

    def on_track(self, track: Any) -> None:
        transceiver = next((t for t in self.peer.getTransceivers() if t.receiver.track is track), None)
        mid = transceiver.mid if transceiver is not None else None
        # the display that was asked for, where the section of the track is known; else the first picture
        other = self.mid is not None and mid is not None and mid != self.mid
        shown = track.kind == "video" and not self.pumping and not other
        logger.debug("track %s (mid %s): %s", track.kind, mid, "shown" if shown else "read and dropped")
        video = transceiver is not None and track.kind == "video"
        if video and not follow_the_path(transceiver.receiver, self.estimate):
            logger.debug("the receiver of track %s keeps its own estimate of the path", mid)
        if shown:
            self.pumping = True
        if transceiver is not None and track.kind == "video":
            # the shown display's frames are had as they come; another display's are not decoded at all
            made = tap(transceiver.receiver, self.encoded if shown else None, decoding=shown)
            if shown:
                self.receiver, self.frames = transceiver.receiver, made
                self.choose()
        self.tasks.start_soon(self.pump if shown else self.drain, track)

    def on_state(self) -> None:
        logger.debug("peer connection: %s", self.peer.connectionState)
        if self.peer.connectionState in ("failed", "closed"):
            self.send.close()

    async def answer(self, offer: dict) -> None:
        """Take the device's offer and answer it."""
        from aiortc import RTCSessionDescription  # ty: ignore[import-not-found]

        tracks = [t for t in offer.get("tracks") or [] if isinstance(t, dict) and t.get("kind") == "video"]
        chosen = next((t for t in tracks if t.get("display") == self.display), tracks[0] if tracks else None)
        self.mid = chosen.get("mid") if chosen else None
        await self.peer.setRemoteDescription(RTCSessionDescription(offer["sdp"], "offer"))
        if self.mid is not None:
            # what is not shown is not asked for: another display's picture and the sound would share the path
            for transceiver in self.peer.getTransceivers():
                if transceiver.mid != self.mid:
                    transceiver.direction = "inactive"
        await self.peer.setLocalDescription(await self.peer.createAnswer())
        # the answer has this peer's candidates in it: aiortc gathers them before it answers
        sdp = most_bit_rate(self.peer.localDescription.sdp, RECEIVE_BIT_RATE // 1000)
        await _say(self.signal, {"type": "answer", "sdp": sdp})

    async def candidate(self, message: dict) -> None:
        """Take one candidate of the device."""
        from aiortc.sdp import candidate_from_sdp  # ty: ignore[import-not-found]

        try:
            candidate = candidate_from_sdp(str(message["candidate"]).split(":", 1)[1])
        except (ValueError, IndexError, AssertionError):
            logger.debug("a candidate of the device was not understood", exc_info=True)
            return
        candidate.sdpMid = message.get("sdpMid")
        candidate.sdpMLineIndex = message.get("sdpMLineIndex")
        await self.peer.addIceCandidate(candidate)

    async def signaling(self, messages: AsyncGenerator[dict]) -> None:
        """The offer, the answer and the device's candidates, for as long as the session lasts."""
        async for message in messages:
            kind = message.get("type")
            if kind == "offer" and isinstance(message.get("sdp"), str):
                await self.answer(message)
            elif kind == "candidate" and message.get("candidate"):
                await self.candidate(message)
            elif kind == "closed":
                break
        self.send.close()  # the session is over: the reader's stream ends


async def _session_line(messages: AsyncGenerator[dict]) -> dict:
    """The HMI's ``session`` line, which is its first."""
    with anyio.fail_after(START_TIMEOUT_S):
        async for message in messages:
            if message.get("type") == "session":
                return message
            if message.get("type") == "closed":
                raise RestreamError(f"the HMI closed the session: {message.get('reason', '')}")
    raise RestreamError("the HMI's signaling ended before its session line")


@asynccontextmanager
async def restream(client: Any, display: str | None = None) -> AsyncGenerator[FramedStream]:
    """Join the WebRTC session of the HMI ``client`` and give its picture as the framed stream.

    ``display`` is the display to show of an HMI that has several (its first when not given). Runs in the client's
    event loop. Leaving the context ends the session, the relay's local port and everything else it made.

    Raises:
        RestreamError: If ``aiortc`` is not installed, or the HMI gave no session.
    """
    if not available():
        raise RestreamError("this needs aiortc: install jumpstarter-driver-hmi[restream]")
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection  # ty: ignore[import-not-found]

    async with AsyncExitStack() as stack:
        tasks: TaskGroup = await stack.enter_async_context(anyio.create_task_group())
        stack.callback(tasks.cancel_scope.cancel)
        signal = await stack.enter_async_context(client.stream_async("webrtc"))
        viewer = _Viewer(client, signal, tasks, display)
        stack.callback(viewer.send.close)
        messages = _lines(signal)
        session = await _session_line(messages)

        servers = [
            RTCIceServer(urls=s["urls"], username=s.get("username"), credential=s.get("credential"))
            for s in session.get("ice_servers") or []
            if isinstance(s, dict) and s.get("urls")
        ]
        relay = session.get("relay")
        if isinstance(relay, dict):
            servers.append(await viewer.relay_server(stack, relay))

        peer = viewer.peer = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        for label in session.get("channels") or []:
            peer.createDataChannel(label)  # the streamer expects the channels its own client makes
        peer.on("track", viewer.on_track)
        peer.on("connectionstatechange", viewer.on_state)

        await _say(signal, {"type": "ready"})
        tasks.start_soon(viewer.signaling, messages)

        async def close() -> None:
            viewer.taken.close()
            tasks.cancel_scope.cancel()

        try:
            yield FramedStream(viewer.receive, close, viewer.said)
        finally:
            with anyio.CancelScope(shield=True), anyio.move_on_after(5):
                await peer.close()
