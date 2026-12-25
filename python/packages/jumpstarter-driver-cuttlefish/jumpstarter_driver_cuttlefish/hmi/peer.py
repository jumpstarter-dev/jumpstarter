"""One viewer's WebRTC session with a Cuttlefish device: the interface's :class:`WebRtcPeer` on a polled connection of
the operator.

The HMI driver has checked what it hands over (see :mod:`jumpstarter_driver_hmi.webrtc`); this turns it into the
operator's messages with the functions of :mod:`~jumpstarter_driver_cuttlefish.hmi.operator`, and the device's messages
into the interface's events.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from jumpstarter_driver_hmi.source import WebRtcEvents, WebRtcPeer
from jumpstarter_driver_hmi.webrtc import IceCandidate, SessionInfo

from .operator import Connection, Operator, answer_payload, candidate_payload, request_offer_payload, session_info


class CuttlefishPeer(WebRtcPeer):
    """A viewer's session: see the module documentation."""

    def __init__(
        self,
        operator: Operator,
        device_id: str,
        events: WebRtcEvents,
        on_device_info: Callable[[dict], None] | None = None,
        on_closed: Callable[[], None] | None = None,
    ) -> None:
        """Read the operator's ICE servers and open a polled connection to the device (two requests).

        ``on_device_info`` is given what the device registered with (its displays), before anything else happens;
        ``on_closed`` is called once, when the session has been closed.

        Raises:
            OperatorError: If the operator did not answer or gave no connection.
        """
        self._events = events
        self._on_closed_session = on_closed
        self._infra = operator.infra_config()
        self._info = session_info(self._infra)
        self._closed = threading.Event()
        self._connection = Connection(operator, device_id, self._on_message, self._on_closed)
        if on_device_info is not None:
            on_device_info(self._connection.device_info)

    @property
    def info(self) -> SessionInfo:
        """The ICE servers of the operator, its loopback TURN server as the relay, and the stock client's channels."""
        return self._info

    def _on_message(self, kind: str, value: Any) -> None:
        if kind == "offer":
            self._events.offer(value)
        elif kind == "candidate":
            self._events.candidate(value)
        elif kind == "error":
            self._on_closed(f"the device refused the session: {value}")

    def _on_closed(self, reason: str) -> None:
        if not self._closed.is_set():
            self._events.closed(reason)

    def request_offer(self) -> None:
        """Ask the device for its offer, with the operator's own ICE servers (the device's side of the relay)."""
        self._connection.expect_messages()
        servers = self._infra.get("ice_servers")
        self._connection.send(request_offer_payload(servers if isinstance(servers, list) else []))

    def answer(self, sdp: str) -> None:
        """Forward the viewer's answer."""
        self._connection.send(answer_payload(sdp))

    def candidate(self, candidate: IceCandidate) -> None:
        """Forward one candidate of the viewer, in the shape the streamer takes."""
        self._connection.send(candidate_payload(candidate))

    def close(self) -> None:
        """Stop polling: the operator drops the connection, and the streamer its peer connection with it."""
        first = not self._closed.is_set()
        self._closed.set()
        self._connection.close()
        if first and self._on_closed_session is not None:
            self._on_closed_session()
