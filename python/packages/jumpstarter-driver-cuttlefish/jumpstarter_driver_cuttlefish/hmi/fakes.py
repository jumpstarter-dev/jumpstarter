"""A fake Cuttlefish operator and streamer, for the tests of the HMI (and for trying a viewer without a device).

:class:`FakeOperator` is the operator's HTTP polling API on a loopback port, for one device. It records every message
a client forwards, and it is as strict as the real streamer where that matters: a client's ``ice-candidate`` that is
not an object with its ``candidate``, ``sdpMid`` and ``sdpMLineIndex`` *aborts* the fake device (:attr:`aborted` says
why, and every later request fails), which is what the real one does. It also refuses what the Pod's display vhost
refuses: a request with a foreign ``Host``, or an ``Origin``.

:class:`FakeStreamer` (optional: it needs ``aiortc``) stands behind the operator as the device's WebRTC streamer: a
real peer connection per client, with a video track per display whose media stream is named after the display, an
audio track, the ``device-control`` data channel, and a record of what arrives on ``input-channel`` and
``device-control``. Its pictures are a moving test pattern, so a browser that connects shows something that changes.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
import anyio.from_thread

DEVICE_ID = "cvd_1-1-1"
#: The displays of the stock automotive build.
DISPLAYS = (("display_0", 1080, 600), ("display_1", 400, 600))


def _handler(operator: FakeOperator) -> type[BaseHTTPRequestHandler]:  # noqa: C901 (one class of short methods)
    """The request handler of ``operator``'s server."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            """Say nothing."""

        def _answer(self, status: int, body: Any) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            why = None
            if host not in ("127.0.0.1", "localhost"):
                why = f"Host {host}"
            elif self.headers.get("Origin") is not None:
                why = "an Origin"
            elif self.headers.get("Sec-Fetch-Site") in ("same-site", "cross-site"):
                why = "a cross-site request"
            if why is not None:
                operator.refused.append((self.path, why))
                self._answer(403, {"error": why})
                return False
            if operator.aborted is not None:
                self._answer(502, {"error": "the device is gone"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._allowed():
                return
            url = urlsplit(self.path)
            parts = url.path.strip("/").split("/")
            if url.path == "/infra_config":
                self._answer(200, operator.infra_config())
            elif len(parts) == 3 and parts[0] == "polled_connections" and parts[2] == "messages":
                start = int(parse_qs(url.query).get("start", ["0"])[0])
                with operator._lock:
                    known = parts[1] in operator._messages
                    batch = list(operator._messages.get(parts[1], [])[start:])
                self._answer(200 if known else 404, batch if known else {"error": "no such connection"})
            else:
                self._answer(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._allowed():
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError:
                self._answer(400, {"error": "not JSON"})
                return
            parts = self.path.strip("/").split("/")
            if self.path == "/polled_connections":
                if not isinstance(body, dict) or body.get("device_id") != operator.device_id:
                    self._answer(404, {"error": "no such device"})
                    return
                self._answer(200, {"connection_id": operator.connect(), "device_info": operator.device_info()})
            elif len(parts) == 3 and parts[0] == "polled_connections" and parts[2] == ":forward":
                if parts[1] not in operator._messages or not isinstance(body, dict) or "payload" not in body:
                    self._answer(404, {"error": "no such connection"})
                    return
                operator.forward(parts[1], body["payload"])
                self._answer(200, {})
            else:
                self._answer(404, {"error": "not found"})

    return Handler


class FakeOperator:
    """See the module documentation. ``turn_port`` is the loopback TURN server its ``/infra_config`` names (0: none);
    ``streamer`` puts a :class:`FakeStreamer` behind it.
    """

    def __init__(
        self,
        *,
        displays: tuple[tuple[str, int, int], ...] = DISPLAYS,
        turn_port: int = 3478,
        streamer: bool = False,
        device_id: str = DEVICE_ID,
    ) -> None:
        self.device_id = device_id
        self.displays = displays
        #: whether the streamer says its displays' sizes when it registers (a test may make it say none)
        self.registers_sizes = True
        self.turn_port = turn_port
        #: every message a client forwarded, in order: ``(connection id, payload)``
        self.forwarded: list[tuple[str, Any]] = []
        #: why the fake device aborted (``None``: it is running)
        self.aborted: str | None = None
        #: every request that was refused before it reached the API: ``(path, why)``
        self.refused: list[tuple[str, str]] = []
        self._messages: dict[str, list[dict]] = {}
        self._lock = threading.Lock()
        self._next = 0
        self.streamer: FakeStreamer | None = FakeStreamer(self) if streamer else None
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, name="fake-cuttlefish-operator", daemon=True).start()

    # -- what the operator answers -------------------------------------------------------------------------------------

    def infra_config(self) -> dict:
        """The ICE servers: the Pod's TURN relay on loopback, as the display vhost rewrites them."""
        if not self.turn_port:
            return {"ice_servers": [{"urls": ["stun:stun.l.google.com:19302"]}]}
        url = f"turn:127.0.0.1:{self.turn_port}?transport=tcp"
        return {"ice_servers": [{"urls": [url], "username": "cvd", "credential": "cuttlefish"}]}

    def device_info(self) -> dict:
        """What the streamer registers with."""
        displays: list[dict] = [
            {"stream_id": name, "x_res": width, "y_res": height, "dpi": 160, "is_touch": True}
            for name, width, height in self.displays
        ]
        if not self.registers_sizes:
            displays = [{"stream_id": display["stream_id"]} for display in displays]
        return {"displays": displays, "audio_streams": [{"stream_id": "audio"}], "hardware": {}}

    def inventory(self) -> dict:
        """The device as its inventory lists it (``get_cvd``): its displays as the sizes ``cvd`` prints."""
        sizes = [f"{width} x {height} ( 120 )" for _, width, height in self.displays]
        cvd = {"group": "cvd_1", "name": "1", "status": "Running", "displays": sizes}
        return {"cvds": [{**cvd, "webrtc_device_id": self.device_id}]}

    def connect(self) -> str:
        """A new polled connection's id."""
        with self._lock:
            self._next += 1
            connection = f"conn-{self._next}"
            self._messages[connection] = []
        return connection

    def push(self, connection: str, payload: Any) -> None:
        """A message of the device to a client."""
        with self._lock:
            self._messages[connection].append({"payload": payload})

    def forward(self, connection: str, payload: Any) -> None:
        """A message of a client: recorded, checked as the streamer reads it, and handed to the fake streamer."""
        with self._lock:
            self.forwarded.append((connection, payload))
        if isinstance(payload, dict) and payload.get("type") == "ice-candidate":
            inner = payload.get("candidate")
            whole = (
                isinstance(inner, dict)
                and isinstance(inner.get("candidate"), str)
                and isinstance(inner.get("sdpMid"), str)
                and isinstance(inner.get("sdpMLineIndex"), int)
            )
            if not whole:
                self.aborted = f"the streamer aborted on the candidate {payload!r}"
                return
        if self.streamer is not None:
            self.streamer.from_client(connection, payload)

    # -- what a test asks ----------------------------------------------------------------------------------------------

    def sent(self, kind: str | None = None) -> list[Any]:
        """The payloads clients forwarded (of one ``type``), in order."""
        with self._lock:
            payloads = [payload for _, payload in self.forwarded]
        return [p for p in payloads if kind is None or (isinstance(p, dict) and p.get("type") == kind)]

    def connections(self) -> list[str]:
        """The ids of the polled connections made so far."""
        with self._lock:
            return list(self._messages)

    def close(self) -> None:
        """Stop the server and the streamer."""
        if self.streamer is not None:
            self.streamer.close()
        self._server.shutdown()
        self._server.server_close()


def _pattern_track(width: int, height: int, hue: int) -> Any:
    """A video track of a moving test pattern (a bright band that crosses a gradient), 15 pictures a second."""
    from aiortc.mediastreams import VideoStreamTrack
    from av import VideoFrame

    gradient = bytes(40 + (x * 120) // width for x in range(width))
    band = bytes(235 for _ in range(width))
    chroma = (bytes([hue]) * ((width // 2) * (height // 2)), bytes([255 - hue]) * ((width // 2) * (height // 2)))

    class Pattern(VideoStreamTrack):
        def __init__(self) -> None:
            super().__init__()
            self.count = 0

        async def recv(self) -> Any:
            pts, time_base = await self.next_timestamp()
            self.count += 1
            at = (self.count * 6) % height
            rows = [band if at <= y < at + 24 else gradient for y in range(height)]
            frame = VideoFrame(width, height, "yuv420p")
            _fill(frame.planes[0], rows, width)
            for plane, data in zip(frame.planes[1:], chroma, strict=True):
                _fill(plane, [data[i : i + width // 2] for i in range(0, len(data), width // 2)], width // 2)
            frame.pts, frame.time_base = pts, time_base
            return frame

    return Pattern()


def _fill(plane: Any, rows: list[bytes], width: int) -> None:
    """Write ``rows`` into a picture's plane, whatever its line size is."""
    padding = bytes(plane.line_size - width)
    plane.update(b"".join(row + padding for row in rows) if padding else b"".join(rows))


class FakeStreamer:
    """The device's WebRTC streamer behind a :class:`FakeOperator`: see the module documentation.

    :attr:`inputs` is what arrived on ``input-channel`` and :attr:`controls` on ``device-control``, as the parsed
    JSON with the time it arrived under ``"at"``; :attr:`errors` is what the streamer could not take.
    """

    def __init__(self, operator: FakeOperator) -> None:
        self.operator = operator
        self.inputs: list[dict] = []
        self.controls: list[dict] = []
        self.errors: list[str] = []
        self.answers: list[str] = []
        self._peers: dict[str, Any] = {}
        self._stack = contextlib.ExitStack()
        self._portal = self._stack.enter_context(anyio.from_thread.start_blocking_portal("asyncio"))

    def from_client(self, connection: str, payload: Any) -> None:
        """A client's message (any thread)."""
        with contextlib.suppress(RuntimeError):  # the streamer is closed
            self._portal.start_task_soon(self._handle, connection, payload)

    async def _handle(self, connection: str, payload: Any) -> None:
        try:
            kind = payload.get("type") if isinstance(payload, dict) else None
            if kind == "request-offer":
                await self._offer(connection)
            elif kind == "answer":
                await self._answer(connection, payload["sdp"])
            elif kind == "ice-candidate":
                await self._candidate(connection, payload["candidate"])
            else:
                self.errors.append(f"an unknown message: {payload!r}")
        except Exception as e:  # noqa: BLE001 (a fake that says what it could not take)
            self.errors.append(f"{type(e).__name__}: {e}")

    async def _offer(self, connection: str) -> None:
        from aiortc import RTCConfiguration, RTCPeerConnection

        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))  # host candidates: no STUN server is asked
        self._peers[connection] = pc
        for index, (name, width, height) in enumerate(self.operator.displays):
            sender = pc.addTrack(_pattern_track(width, height, 90 + 70 * index))
            sender._stream_id = name  # the streamer names a display's media stream after the display
        from aiortc.mediastreams import AudioStreamTrack

        pc.addTrack(AudioStreamTrack())._stream_id = "audio"  # the device's sound (silence here)
        control = pc.createDataChannel("device-control")
        control.on("message", lambda message: self._record(self.controls, message))

        @pc.on("datachannel")
        def on_channel(channel: Any) -> None:
            if channel.label == "input-channel":
                channel.on("message", lambda message: self._record(self.inputs, message))

        await pc.setLocalDescription(await pc.createOffer())
        sdp = pc.localDescription.sdp
        self.operator.push(connection, {"type": "offer", "sdp": sdp})
        # one candidate again on its own, in the shape the device sends them
        line = next((line[2:] for line in sdp.splitlines() if line.startswith("a=candidate:")), None)
        if line is not None:
            self.operator.push(connection, {"type": "ice-candidate", "candidate": line, "mid": "0", "mLineIndex": 0})

    async def _answer(self, connection: str, sdp: str) -> None:
        from aiortc import RTCSessionDescription

        self.answers.append(sdp)
        await self._peers[connection].setRemoteDescription(RTCSessionDescription(sdp, "answer"))

    async def _candidate(self, connection: str, candidate: dict) -> None:
        from aiortc.sdp import candidate_from_sdp

        parsed = candidate_from_sdp(candidate["candidate"].split(":", 1)[1])
        parsed.sdpMid, parsed.sdpMLineIndex = candidate["sdpMid"], candidate["sdpMLineIndex"]
        await self._peers[connection].addIceCandidate(parsed)

    def _record(self, into: list[dict], message: Any) -> None:
        try:
            parsed = json.loads(message)
        except (TypeError, ValueError):
            self.errors.append(f"not JSON on a data channel: {message!r}")
            return
        into.append({**parsed, "at": time.monotonic()})

    def close(self) -> None:
        """Close every peer connection and end the thread."""

        async def shut() -> None:
            for pc in list(self._peers.values()):
                with anyio.move_on_after(2), contextlib.suppress(Exception):
                    await pc.close()
            await self._portal.stop(cancel_remaining=True)

        with contextlib.suppress(Exception):
            self._portal.start_task_soon(shut).result(10)
        threading.Thread(target=self._stack.close, daemon=True).start()


def hmi_events(streamer: FakeStreamer) -> list[tuple]:
    """What the fake streamer received on ``input-channel``, in the conformance suite's shapes: ``("pointer", type,
    "touch", x, y, id, buttons, 0.0, 0.0, None, display)`` for every contact of a ``multi-touch`` message (``down``
    the first time a contact is down, ``move`` after, ``up`` when it is lifted) and ``("keyboard", code, down)``.
    """
    events: list[tuple] = []
    down: set[tuple[str, int]] = set()
    for message in list(streamer.inputs):
        if message.get("type") == "multi-touch":
            display = message["device_label"]
            for slot, x, y in zip(message["id"], message["x"], message["y"], strict=True):
                key = (display, slot)
                if message["down"]:
                    kind = "move" if key in down else "down"
                    down.add(key)
                else:
                    kind = "up"
                    down.discard(key)
                buttons = 1 if message["down"] else 0
                events.append(("pointer", kind, "touch", x, y, slot, buttons, 0.0, 0.0, None, display))
        elif message.get("type") == "keyboard":
            events.append(("keyboard", message["keycode"], message["event_type"] == "keydown"))
    return events
