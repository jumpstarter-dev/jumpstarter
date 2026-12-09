"""Cuttlefish's signaling, as the exporter speaks it: the operator's HTTP polling API, and the translation between the
operator's messages and the HMI interface's.

The operator (the ``webui`` port of a managed Pod, or a host's own operator) relays JSON messages between a client and
the device's WebRTC streamer::

    GET  /infra_config                        -> {"ice_servers": [{"urls": [...], "username": ..., "credential": ...}]}
    POST /polled_connections   {"device_id"}  -> {"connection_id": "...", "device_info": {...}}
    POST /polled_connections/<id>/:forward  {"payload": <message>}
    GET  /polled_connections/<id>/messages?start=N   -> [{"payload": <message>}, ...]   (from the Nth on)

To the device: ``{"type": "request-offer", "ice_servers": [...]}``, ``{"type": "answer", "sdp": ...}`` and
``{"type": "ice-candidate", "candidate": {"candidate": ..., "sdpMid": ..., "sdpMLineIndex": ...}}``. From it:
``{"type": "offer", "sdp": ...}``, ``{"type": "ice-candidate", "candidate": "<line>", "mid": ..., "mLineIndex": ...}``
and ``{"type": "error", "error": ...}``.

**The shape of a client's candidate matters.** The streamer reads ``candidate.candidate``, ``candidate.sdpMid`` and
``candidate.sdpMLineIndex`` of the message without checking that they are there: a candidate sent as a bare string
beside ``mid`` and ``mLineIndex`` (the shape the device itself sends) makes the streamer process abort, and the
virtual device stops with it. :func:`candidate_payload` is the only place such a message is made, from a candidate the
HMI driver has already checked and completed (it has both its mid and its index), and it refuses one that has not.
Nothing a viewer writes is ever forwarded as it is.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any

import requests
from jumpstarter_driver_hmi.webrtc import DISPLAY_ID, DisplayCaps, IceCandidate, IceServer, Relay, SessionInfo

#: The data channels the stock client makes on its peer connection before it asks for the offer; the streamer serves
#: each by its label. A viewer makes them all and writes to none.
CHANNELS = (
    "camera-data-channel",
    "input-channel",
    "sensors-channel",
    "adb-channel",
    "bluetooth-channel",
    "location-channel",
    "kml-locations-channel",
    "gpx-locations-channel",
    "lights-channel",
)
#: How long one request to the operator may take.
REQUEST_TIMEOUT_S = 5.0
#: How often a connection's messages are asked for: quickly while a session is being made, then at leisure (a device
#: says little once the media flows).
POLL_FAST_S = 0.1
POLL_SLOW_S = 1.0
POLL_FAST_FOR_S = 30.0
#: After this many polls in a row that failed, the connection is taken to be gone.
MAX_POLL_FAILURES = 5

_CONNECTION_ID = re.compile(r"[A-Za-z0-9._~-]{1,128}")
_RELAY_URL = re.compile(r"turns?:(127\.0\.0\.1|localhost|\[::1\]):(?P<port>[0-9]{1,5})(\?transport=tcp)?")


class OperatorError(RuntimeError):
    """The operator did not answer, or answered with something that cannot be right."""


# -- the messages ------------------------------------------------------------------------------------------------------


def request_offer_payload(ice_servers: list) -> dict[str, Any]:
    """What asks the device for its offer: with the ICE servers of the operator's own ``/infra_config``, as they are."""
    return {"type": "request-offer", "ice_servers": ice_servers}


def answer_payload(sdp: str) -> dict[str, Any]:
    """A client's answer."""
    if not isinstance(sdp, str) or not sdp.startswith("v=0"):
        raise ValueError("an answer is an SDP")
    return {"type": "answer", "sdp": sdp}


def candidate_payload(candidate: IceCandidate) -> dict[str, Any]:
    """A client's ICE candidate in the one shape the streamer survives: the candidate as an **object** with its
    ``candidate`` line, its ``sdpMid`` and its ``sdpMLineIndex``, all three (see the module documentation).

    Raises:
        ValueError: If the candidate lacks any of the three, or is the end-of-candidates marker (which is not sent).
    """
    line, mid, index = candidate.candidate, candidate.sdp_mid, candidate.sdp_mline_index
    if not isinstance(line, str) or not line.startswith("candidate:"):
        raise ValueError("a candidate for the device is a candidate line")
    if not isinstance(mid, str) or not mid:
        raise ValueError("a candidate for the device has its sdpMid")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("a candidate for the device has its sdpMLineIndex")
    return {"type": "ice-candidate", "candidate": {"candidate": line, "sdpMid": mid, "sdpMLineIndex": index}}


def device_message(payload: object) -> tuple[str, Any] | None:
    """What a message of the device is to the interface: ``("offer", sdp)``, ``("candidate", IceCandidate)`` or
    ``("error", text)``; ``None`` for anything else (a message the interface has no use for, or a malformed one).
    """
    if not isinstance(payload, dict):
        return None
    kind = payload.get("type")
    if kind == "offer" and isinstance(payload.get("sdp"), str):
        return "offer", payload["sdp"]
    if kind == "error":
        return "error", str(payload.get("error") or "the device reported an error")
    if kind == "ice-candidate":
        line, mid, index = payload.get("candidate"), payload.get("mid"), payload.get("mLineIndex")
        if isinstance(line, dict):  # a streamer that sends the object form
            line, mid, index = line.get("candidate"), line.get("sdpMid"), line.get("sdpMLineIndex")
        if not isinstance(line, str) or not line:
            return None
        mid = mid if isinstance(mid, str) and mid else None
        index = index if isinstance(index, int) and not isinstance(index, bool) and index >= 0 else None
        if mid is None and index is None:
            return None
        return "candidate", IceCandidate(line.removeprefix("a="), mid, index)
    return None


def session_info(infra_config: object) -> SessionInfo:
    """What a viewer is told, from the operator's ``/infra_config``: a TURN server on loopback is the Pod's relay,
    which a viewer reaches through the HMI's ``webrtc_relay()`` (its address there means nothing to the viewer);
    every other server is passed on as it is. A server the interface would not name is left out.
    """
    servers: list[IceServer] = []
    relay: Relay | None = None
    listed = infra_config.get("ice_servers") if isinstance(infra_config, dict) else None
    for server in listed if isinstance(listed, list) else []:
        if not isinstance(server, dict):
            continue
        urls = server.get("urls")
        urls = [urls] if isinstance(urls, str) else urls if isinstance(urls, list) else []
        username, credential = server.get("username"), server.get("credential")
        local = [_RELAY_URL.fullmatch(url) for url in urls if isinstance(url, str)]
        if urls and all(local):
            if relay is None and isinstance(username, str) and isinstance(credential, str):
                port = int(local[0]["port"])  # ty: ignore[not-subscriptable]
                if 1 <= port <= 65535:
                    relay = Relay(port, username, credential)
            continue
        try:
            servers.append(
                IceServer(
                    tuple(urls),
                    username if isinstance(username, str) else None,
                    credential if isinstance(credential, str) else None,
                )
            )
        except ValueError:
            continue
    return SessionInfo(tuple(servers), relay, CHANNELS)


def device_displays(device_info: object) -> tuple[DisplayCaps, ...]:
    """The displays a device registered with (``device_info["displays"]``: ``stream_id``, ``x_res``, ``y_res``), in its
    order. One without a usable id is left out, and one without a usable size has none.
    """
    listed = device_info.get("displays") if isinstance(device_info, dict) else None
    displays: list[DisplayCaps] = []
    for entry in listed if isinstance(listed, list) else []:
        name = entry.get("stream_id") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not DISPLAY_ID.fullmatch(name) or any(d.id == name for d in displays):
            continue
        width, height = entry.get("x_res"), entry.get("y_res")
        sized = all(isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 16384 for v in (width, height))
        displays.append(DisplayCaps(name, "", width, height) if sized else DisplayCaps(name))
    return tuple(displays)


class SessionGate:
    """Spaces out the connections made to one device's streamer.

    The streamer does not survive clients that come and go in quick succession: three sessions opened and closed
    within about three seconds were seen to abort it, and the virtual device stops with it. Nothing a client can do
    may cost the device, so the exporter lets a new connection begin only ``interval_s`` seconds after the last one
    began and after the last one ended. One that comes sooner waits its turn (they are taken in order), and one that
    would wait longer than it is allowed is refused.
    """

    def __init__(self, interval_s: float) -> None:
        """A gate that is open now. ``interval_s`` 0 spaces nothing out."""
        self.interval_s = max(float(interval_s), 0.0)
        self._lock = threading.Lock()
        self._open_at = 0.0
        #: how many connections had to wait, and how many were refused
        self.waited = 0
        self.refused = 0

    def enter(self, max_wait_s: float) -> float:
        """Take the next turn and wait for it; returns how long that was.

        Raises:
            OperatorError: If the turn is more than ``max_wait_s`` seconds away (nothing was taken).
        """
        with self._lock:
            now = time.monotonic()
            wait = max(self._open_at - now, 0.0)
            if wait > max_wait_s:
                self.refused += 1
                raise OperatorError(
                    f"the device's streamer is given {self.interval_s:g} s between connections, and others are "
                    f"waiting: try again in {wait:.0f} s"
                )
            self._open_at = now + wait + self.interval_s
            self.waited += wait > 0
        if wait > 0:
            time.sleep(wait)
        return wait

    def left(self) -> None:
        """A connection ended: the next one begins no sooner than ``interval_s`` from now."""
        with self._lock:
            self._open_at = max(self._open_at, time.monotonic() + self.interval_s)


_INVENTORY_SIZE = re.compile(r"\s*([0-9]{1,5})\s*[xX]\s*([0-9]{1,5})\b")


def inventory_displays(inventory: object) -> tuple[DisplayCaps, ...]:
    """The displays of a device as its inventory lists them (``get_cvd``: ``{"cvds": [{"displays": ["1080 x 600 (
    120 )", "400 x 600 ( 120 )"]}]}``), in the device's order: the Nth is ``display_N``, as the streamer names them.
    The inventory has them as soon as the device runs, before anything has connected to its streamer. The list ends
    at the first entry that is not a size.
    """
    cvds = inventory.get("cvds") if isinstance(inventory, dict) else None
    for cvd in cvds if isinstance(cvds, list) else []:
        listed = cvd.get("displays") if isinstance(cvd, dict) else None
        if not isinstance(listed, list) or not listed:
            continue
        displays: list[DisplayCaps] = []
        for entry in listed:
            match = _INVENTORY_SIZE.match(entry) if isinstance(entry, str) else None
            if match is None or not (1 <= int(match[1]) <= 16384 and 1 <= int(match[2]) <= 16384):
                break
            displays.append(DisplayCaps(f"display_{len(displays)}", "", int(match[1]), int(match[2])))
        return tuple(displays)
    return ()


def merge_displays(registered: tuple[DisplayCaps, ...], listed: tuple[DisplayCaps, ...]) -> tuple[DisplayCaps, ...]:
    """The displays the streamer registered, each with the size the inventory lists for it where it has none of its
    own; or, where the streamer has registered none (nothing has asked it yet), the inventory's.
    """
    if not registered:
        return listed
    sizes = {display.id: display for display in listed}
    return tuple(
        display if display.size is not None or display.id not in sizes else sizes[display.id] for display in registered
    )


# -- the polling API ---------------------------------------------------------------------------------------------------


class Operator:
    """The operator's HTTP API at ``base_url`` (``http://127.0.0.1:<webui_port>`` in a managed Pod).

    ``verify`` is requests' ``verify`` (a standalone host's operator has a self-signed certificate on 1443).
    """

    def __init__(self, base_url: str, *, verify: bool = True, timeout_s: float = REQUEST_TIMEOUT_S) -> None:
        self.base_url = base_url.rstrip("/")
        self.verify = verify
        self.timeout_s = timeout_s

    def _request(self, method: str, path: str, *, parse: bool = True, **kwargs: Any) -> Any:
        try:
            response = requests.request(
                method, f"{self.base_url}{path}", timeout=self.timeout_s, verify=self.verify, **kwargs
            )
            response.raise_for_status()
        except requests.RequestException as e:
            raise OperatorError(f"the Cuttlefish operator did not take {method} {path}: {e}") from e
        if not parse:
            return None
        try:
            return response.json()
        except ValueError as e:
            raise OperatorError(f"the Cuttlefish operator's answer to {method} {path} is not JSON") from e

    def infra_config(self) -> dict:
        """The ICE servers the operator tells its clients."""
        config = self._request("GET", "/infra_config")
        if not isinstance(config, dict):
            raise OperatorError("the Cuttlefish operator's infra_config is not an object")
        return config

    def connect(self, device_id: str) -> tuple[str, dict]:
        """A polled connection to the device: ``(connection id, device_info)``."""
        answer = self._request("POST", "/polled_connections", json={"device_id": device_id})
        connection = answer.get("connection_id") if isinstance(answer, dict) else None
        if isinstance(connection, int) and not isinstance(connection, bool):
            connection = str(connection)
        if not isinstance(connection, str) or not _CONNECTION_ID.fullmatch(connection):
            raise OperatorError(f"the Cuttlefish operator gave no connection to {device_id} (is the device running?)")
        info = answer.get("device_info")
        return connection, info if isinstance(info, dict) else {}

    def forward(self, connection: str, payload: dict) -> None:
        """Send one message to the device."""
        self._request("POST", f"/polled_connections/{connection}/:forward", parse=False, json={"payload": payload})

    def messages(self, connection: str, start: int) -> list:
        """The device's messages from the ``start``-th on."""
        answer = self._request("GET", f"/polled_connections/{connection}/messages", params={"start": start})
        if not isinstance(answer, list):
            raise OperatorError("the Cuttlefish operator's messages are not a list")
        return answer


class Connection:
    """One polled connection to the device: its messages, translated (:func:`device_message`), go to ``on_message``
    from a thread of its own, in order; ``on_closed(reason)`` is called once if the operator stops answering.

    :meth:`send` forwards one message, and takes only what the three ``*_payload`` functions make.
    """

    def __init__(
        self,
        operator: Operator,
        device_id: str,
        on_message: Callable[[str, Any], None],
        on_closed: Callable[[str], None],
    ) -> None:
        """Connect (one request) and start polling.

        Raises:
            OperatorError: If the operator gave no connection.
        """
        self.operator = operator
        self.id, self.device_info = operator.connect(device_id)
        self._on_message, self._on_closed = on_message, on_closed
        self._stop = threading.Event()
        self._received = 0
        self._began = time.monotonic()
        self._thread = threading.Thread(target=self._poll, name="cuttlefish-hmi-poll", daemon=True)
        self._thread.start()

    def send(self, payload: dict) -> None:
        """Forward one message to the device.

        Raises:
            OperatorError: If the operator did not take it, or the connection is closed.
        """
        if self._stop.is_set():
            raise OperatorError("the connection to the device is closed")
        self.operator.forward(self.id, payload)

    def expect_messages(self) -> None:
        """The device is about to say something (an offer was asked for): poll quickly again for a while."""
        self._began = time.monotonic()

    def _poll(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                batch = self.operator.messages(self.id, self._received)
            except OperatorError as e:
                failures += 1
                if failures >= MAX_POLL_FAILURES and not self._stop.is_set():
                    self._stop.set()
                    self._on_closed(f"the device's signaling is gone: {e}")
                    return
                self._stop.wait(POLL_SLOW_S)
                continue
            failures = 0
            self._received += len(batch)
            for entry in batch:
                message = device_message(entry.get("payload") if isinstance(entry, dict) else None)
                if message is not None and not self._stop.is_set():
                    self._on_message(*message)
            quick = bool(batch) or time.monotonic() - self._began < POLL_FAST_FOR_S
            self._stop.wait(POLL_FAST_S if quick else POLL_SLOW_S)

    def close(self) -> None:
        """Stop polling. Idempotent; never raises. (The operator forgets a connection nobody polls.)"""
        self._stop.set()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=self.operator.timeout_s + 1)
