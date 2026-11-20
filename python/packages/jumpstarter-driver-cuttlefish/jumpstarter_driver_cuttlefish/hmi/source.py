"""``CuttlefishSource``: a Cuttlefish device as an :class:`~jumpstarter_driver_hmi.source.HmiSource`.

It has the ``webrtc`` transport and no framed codec. *Starting* it makes the exporter's input connection
(:class:`~jumpstarter_driver_cuttlefish.hmi.input.InputPeer`), unless the HMI is view-only; a viewer's session is a
:class:`~jumpstarter_driver_cuttlefish.hmi.peer.CuttlefishPeer`. Both go through the operator, and both learn the
device's displays from what it registered with.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from jumpstarter_driver_hmi.common import DEFAULT_CODEC, Capabilities, KeyboardCaps, PointerCaps
from jumpstarter_driver_hmi.hub.quality import Rung
from jumpstarter_driver_hmi.source import HmiSource, HubSink, InputSink, WebRtcEvents, WebRtcPeer
from jumpstarter_driver_hmi.webrtc import DisplayCaps, WebRtcCaps

from .keys import HARD_KEYS, KEY_CODES, KEYS, OPTIONAL_KEYS
from .operator import Operator, OperatorError, device_displays
from .peer import CuttlefishPeer

#: The contacts the streamer's virtual touch screens follow at once.
MAX_CONTACTS = 10
#: The display an event is on when the device registered none (its first display's stream is always called this).
DEFAULT_DISPLAY = "display_0"


class CuttlefishSource(HmiSource):
    """See the module documentation.

    ``operator`` is the device's operator, ``device_id`` says which device (asked for at every start and session:
    the id is the one the device registered under, known once it runs), ``relay`` is where the Pod's TURN relay
    listens (``None``: there is none, and a viewer needs its own way to the streamer), ``displays`` replaces what
    the device says of its displays, and ``input_relay`` makes the exporter's own connection use the relay too.
    """

    def __init__(
        self,
        *,
        operator: Operator,
        device_id: Callable[[], str],
        relay: tuple[str, int] | None = None,
        control: bool = True,
        displays: tuple[DisplayCaps, ...] = (),
        input_relay: bool = False,
    ) -> None:
        self._operator, self._device_id, self._relay = operator, device_id, relay
        self._control, self._configured, self._input_relay = control, tuple(displays), input_relay
        self._displays: tuple[DisplayCaps, ...] = tuple(displays)
        self._lock = threading.Lock()
        self._peer = None  # the InputPeer (imported with aiortc, only when there is input)
        self._sink_input: InputSink | None = None
        self._sink: HubSink | None = None
        self._running = False
        self._error: str | None = None
        self.sessions = 0

    # -- what it is ----------------------------------------------------------------------------------------------------

    def capabilities(self) -> Capabilities:
        """Displays over WebRTC (VP8, with the device's sound) and, unless view-only, a touch screen of several
        contacts on each, the keyboard keys the streamer maps and the control panel's buttons as hard keys.
        """
        webrtc = WebRtcCaps(video=("vp8",), audio=True, relay=self._relay is not None)
        if not self._control:
            return Capabilities(codecs=(), webrtc=webrtc, displays=self._displays)
        return Capabilities(
            codecs=(),
            webrtc=webrtc,
            displays=self._displays,
            pointer=PointerCaps.touch(MAX_CONTACTS),
            keyboard=KeyboardCaps(codes=KEY_CODES, layout="us"),
            keys=KEYS,
            optional_keys=OPTIONAL_KEYS,
            hard_keys=HARD_KEYS,
        )

    def _learn(self, device_info: dict) -> None:
        """What the device registered with: its displays, unless the exporter said what they are."""
        if self._configured:
            return
        found = device_displays(device_info)
        if found:
            self._displays = found

    def _first_display(self) -> str:
        return self._displays[0].id if self._displays else DEFAULT_DISPLAY

    # -- the source's contract -----------------------------------------------------------------------------------------

    def start(self, sink: HubSink, rung: Rung | None, timeout_s: float, *, codec: str = DEFAULT_CODEC) -> None:
        """Connect the exporter's input connection (nothing to do for a view-only HMI: a viewer's session is all there
        is). There is no framed stream: ``sink`` is only told if the connection ends.
        """
        with self._lock:
            self._sink, self._error = sink, None
            if not self._control:
                self._running = True
                return
            from .input import CuttlefishInputSink, InputPeer

            try:
                device = self._device_id()
            except Exception as e:
                raise RuntimeError(f"the Cuttlefish device is not running: {e}") from e
            peer = InputPeer(self._operator, device, self._ended, relay=self._input_relay)
            self._learn(peer.connect(timeout_s))
            if not self._displays:
                self._displays = (DisplayCaps(DEFAULT_DISPLAY),)
            self._peer = peer
            self._sink_input = CuttlefishInputSink(peer, self._first_display)
            self._running = True

    def _ended(self, reason: str) -> None:
        """The input connection ended by itself (the device was stopped, or its streamer restarted)."""
        self._error = reason
        self._running = False
        sink = self._sink
        if sink is not None:
            sink.ended(reason)

    def stop(self, deadline_s: float) -> None:
        """Close the input connection, within the deadline."""
        with self._lock:
            peer, self._peer, self._sink_input = self._peer, None, None
            self._running = False
        if peer is not None:
            peer.close(deadline_s)

    @property
    def alive(self) -> bool:
        """Whether it is started and, where there is input, its connection is open."""
        peer = self._peer
        return self._running and (peer is None or peer.alive)

    @property
    def error(self) -> str | None:
        """Why the input connection ended, once it has."""
        return self._error

    @property
    def input_connection(self) -> str | None:
        """The id of the polled connection the exporter's own input connection was made on, while it is open."""
        peer = self._peer
        return peer.connection_id if peer is not None else None

    def input_sink(self) -> InputSink | None:
        """The sink of the running input connection (``None`` for a view-only HMI)."""
        return self._sink_input if self._control else None

    def on_stall(self, silent_s: float, attempt: int) -> str:
        """There is no framed stream to stall."""
        return "wait"

    def describe(self) -> dict:
        """What ``status()["device"]`` says."""
        peer = self._peer
        return {
            "streamer": "cuttlefish-webrtc",
            "operator": self._operator.base_url,
            "input": "connected" if peer is not None and peer.alive else "none" if not self._control else "closed",
            "hard_keys": bool(peer is not None and peer.has_control),
            "sessions": self.sessions,
        }

    # -- WebRTC --------------------------------------------------------------------------------------------------------

    def webrtc_open(self, events: WebRtcEvents) -> WebRtcPeer:
        """A viewer's session on a polled connection of the operator.

        Raises:
            RuntimeError: If the device is not running, or the operator gave no connection.
        """
        try:
            device = self._device_id()
        except Exception as e:
            raise RuntimeError(f"the Cuttlefish device is not running: {e}") from e
        try:
            peer = CuttlefishPeer(self._operator, device, events, self._learn)
        except OperatorError as e:
            raise RuntimeError(str(e)) from e
        self.sessions += 1
        return peer

    def webrtc_relay(self) -> tuple[str, int] | None:
        """Where the Pod's TURN relay listens."""
        return self._relay
