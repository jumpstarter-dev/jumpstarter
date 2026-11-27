"""A WebRTC HMI's picture as the framed ``video`` stream, made on the client's side.

An HMI whose device has a WebRTC streamer of its own (``transports`` is ``["webrtc"]``) is played by a viewer that has
a WebRTC stack **and** a socket to the streamer, or to its relay through ``webrtc_relay()``. A browser has the stack
but not always the socket: a page served from somewhere else than the machine the browser runs on (an IDE in the
browser, a hosted portal) reaches its server over HTTP and nothing else, and a TURN relay is not HTTP.

This is the viewer for that case, on the client's side of the lease: it joins the HMI's WebRTC session itself (with
`aiortc <https://github.com/aiortc/aiortc>`_), through the relay on a loopback port of its own, and gives what it
receives as the interface's framed stream: a codec line and one JPEG picture per frame (``mjpeg``), which every viewer
of the framed transport already plays. :class:`~jumpstarter_driver_hmi.client.HmiClient` offers it as the HMI's
``video`` stream, and says so in ``hmi_info()["transports"]``, when the exporter's HMI has no framed stream of its own.

It costs the client's machine a video decode and a JPEG encode per frame, so the frames are limited to
:data:`MAX_FPS`; a picture the reader has not taken yet is dropped, not queued, so the stream stays at the present.
Sound is not passed on, and nothing is recorded. Input does not pass through here: it is the HMI's ``input()``
stream, as for every transport.

``aiortc`` is an optional dependency (the ``restream`` extra): without it :func:`available` is false and the HMI is
as the exporter declares it.
"""

from __future__ import annotations

import importlib.util
import json
import logging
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
#: Pictures that wait for the reader: more than these and the oldest is not sent.
QUEUE_FRAMES = 2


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

    It stands where ``aiortc``'s ``RemoteBitrateEstimator`` does in a receiver, and is asked the same way.
    """

    def __init__(
        self,
        ceiling: int = RECEIVE_BIT_RATE,
        floor: int = MIN_RECEIVE_BIT_RATE,
        interval_s: float = ESTIMATE_INTERVAL_S,
    ) -> None:
        self._ceiling, self._floor = ceiling, floor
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
        self._hold = max(0, self._hold - 1)
        if self.queue_ms > QUEUE_HIGH_MS:
            if not self._hold and self.queue_ms > before:
                # no more than what arrives: the streamer may be sending less than it was told it could
                self._queued_at = min(self.bit_rate, max(self.received_bit_rate, self._floor))
                self.bit_rate = max(self._floor, int(self._queued_at * LOWER_BY))
                self._hold, self._lowered = HOLD_INTERVALS, True
        elif self.queue_ms < QUEUE_LOW_MS:
            near = self._queued_at is not None and self.bit_rate >= self._queued_at * NEAR[0]
            if near and self.bit_rate > self._queued_at * NEAR[1]:
                near, self._queued_at = False, None  # the path carries more than it did
            raised = min(self._ceiling, int(self.bit_rate * (RAISE_NEAR_BY if near else RAISE_BY)) + 1)
            if not self._lowered or raised <= self.received_bit_rate * PROVEN_BY:
                self.bit_rate = raised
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
        import av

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

    ``receive()`` is the next frame (a config frame first, and again when the picture's size changes); ``send()``
    takes the viewer's lines (``resync``, ``lag``) and has nothing to do with them, since every picture is a key
    picture and none is queued; ``aclose()`` ends the session.
    """

    def __init__(self, receive: Any, close: Any) -> None:
        self._receive = receive
        self._close = close

    async def receive(self, max_bytes: int = 65536) -> bytes:
        try:
            return await self._receive.receive()
        except anyio.ClosedResourceError as e:
            raise anyio.EndOfStream from e

    async def send(self, item: bytes) -> None:
        return None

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
        self.estimate = PathEstimate()  # of the path to the streamer, for every display's receiver
        self.send, self.receive = anyio.create_memory_object_stream[bytes](QUEUE_FRAMES)

    async def relay_server(self, stack: AsyncExitStack, relay: dict) -> Any:
        """The relay of the exporter's side behind a loopback port of this machine, as an ICE server."""
        from aiortc import RTCIceServer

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
        from aiortc.mediastreams import MediaStreamError

        pacer, encoder, line = Pacer(), JpegEncoder(), None
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError:  # the track ended
                self.send.close()
                return
            if not pacer.take(time.monotonic()):
                continue
            try:
                jpeg = await to_thread.run_sync(encoder.encode, frame)
            except (ValueError, OSError):  # PyAV's errors are one or the other
                logger.debug("a picture could not be encoded", exc_info=True)
                continue
            if not jpeg:
                continue
            if line is None or (line.width, line.height) != (frame.width, frame.height):
                line = CodecLine(codec="mjpeg", width=frame.width, height=frame.height, fps=MAX_FPS)
                with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                    await self.send.send(line.frame())
            with suppress(anyio.WouldBlock, anyio.ClosedResourceError, anyio.BrokenResourceError):
                self.send.send_nowait(pack_media(time.time_ns() // 1000, jpeg))

    async def drain(self, track: Any) -> None:
        """A track that is not shown is read all the same, or its packets pile up."""
        from aiortc.mediastreams import MediaStreamError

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
        self.tasks.start_soon(self.pump if shown else self.drain, track)

    def on_state(self) -> None:
        logger.debug("peer connection: %s", self.peer.connectionState)
        if self.peer.connectionState in ("failed", "closed"):
            self.send.close()

    async def answer(self, offer: dict) -> None:
        """Take the device's offer and answer it."""
        from aiortc import RTCSessionDescription

        tracks = [t for t in offer.get("tracks") or [] if isinstance(t, dict) and t.get("kind") == "video"]
        chosen = next((t for t in tracks if t.get("display") == self.display), tracks[0] if tracks else None)
        self.mid = chosen.get("mid") if chosen else None
        await self.peer.setRemoteDescription(RTCSessionDescription(offer["sdp"], "offer"))
        await self.peer.setLocalDescription(await self.peer.createAnswer())
        # the answer has this peer's candidates in it: aiortc gathers them before it answers
        await _say(self.signal, {"type": "answer", "sdp": self.peer.localDescription.sdp})

    async def candidate(self, message: dict) -> None:
        """Take one candidate of the device."""
        from aiortc.sdp import candidate_from_sdp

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
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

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
            viewer.receive.close()
            tasks.cancel_scope.cancel()

        try:
            yield FramedStream(viewer.receive, close)
        finally:
            with anyio.CancelScope(shield=True), anyio.move_on_after(5):
                await peer.close()
