"""The exporter's own connection to a Cuttlefish device's WebRTC streamer, for input.

The streamer takes input on data channels of a client's peer connection: touches and keys on ``input-channel``, the
hard keys on ``device-control``. The HMI interface keeps input on its ``input()`` stream, where the exporter checks
every event, so the exporter is such a client itself: :class:`InputPeer` is a peer connection (``aiortc``) that
answers every media section of the device's offer as ``inactive`` (the streamer sends it no video and no audio) and
keeps only the data channels. :class:`CuttlefishInputSink` writes the interface's events to them in the streamer's
own messages (:mod:`~jumpstarter_driver_cuttlefish.hmi.keys`).

The peer connection lives on an event loop and a thread of its own (an ``anyio`` blocking portal: ``aiortc`` needs
the asyncio backend). What the sink is asked only schedules a write there and returns: a streamer that stops reading
never holds the exporter up.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import anyio
import anyio.from_thread
import anyio.to_thread
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import candidate_from_sdp
from jumpstarter_driver_hmi.common import InputError, PointerEvent
from jumpstarter_driver_hmi.source import InputSink
from jumpstarter_driver_hmi.webrtc import IceCandidate

from .keys import COMMANDS, LONG_PRESS_S, SHORT_PRESS_S, button_message, keyboard_message, touch_message
from .operator import CHANNELS, Connection, Operator, answer_payload, request_offer_payload

LOGGER = logging.getLogger(__name__)

#: Most messages that may wait for the peer connection's thread: more means the streamer is not taking them.
MAX_PENDING = 2000
#: How long the device's own ``device-control`` channel may take to open after the input channel has.
CONTROL_WAIT_S = 3.0


class InputPeer:
    """A peer connection to the streamer that carries no media: see the module documentation.

    ``on_ended(reason)`` is called once, from the peer's thread, if the connection fails or the device ends it.
    ``relay`` makes the peer use the operator's ICE servers (its TURN relay); without it the peer offers its host
    candidates only, which is all an exporter in the device's own network namespace needs.
    """

    def __init__(
        self,
        operator: Operator,
        device_id: str,
        on_ended: Callable[[str], None],
        *,
        relay: bool = False,
    ) -> None:
        self._operator, self._device_id, self._on_ended, self._relay = operator, device_id, on_ended, relay
        self._stack: contextlib.ExitStack | None = None
        self._portal: anyio.from_thread.BlockingPortal | None = None
        self._pc: RTCPeerConnection | None = None
        self._connection: Connection | None = None
        self._input: Any = None
        self._control: Any = None
        self._offer: str | None = None
        self._refusal: str | None = None
        self._offered: anyio.Event | None = None
        self._early: list[IceCandidate] = []
        self._answered = False
        self._closing = False
        self._ended = False
        self._pending = 0
        self._lock = threading.Lock()
        #: what the device registered with (its displays), once connected
        self.device_info: dict = {}

    # -- connecting ----------------------------------------------------------------------------------------------------

    def connect(self, timeout_s: float) -> dict:
        """Make the connection and wait until the input channel is open; returns the device's ``device_info``.

        Raises:
            RuntimeError: If it could not be made within ``timeout_s`` seconds (nothing is left running).
        """
        self._stack = contextlib.ExitStack()
        self._portal = self._stack.enter_context(anyio.from_thread.start_blocking_portal("asyncio"))
        future = self._portal.start_task_soon(self._connect)
        try:
            return future.result(timeout_s)
        except concurrent.futures.TimeoutError:
            future.cancel()
            self.close(2.0)
            raise RuntimeError("the device's streamer did not connect in time") from None
        except Exception as e:
            self.close(2.0)
            raise RuntimeError(f"the device's streamer could not be reached: {e}") from e

    async def _connect(self) -> dict:
        infra = await anyio.to_thread.run_sync(self._operator.infra_config)
        listed = infra.get("ice_servers")
        servers: list = listed if isinstance(listed, list) else []
        pc = RTCPeerConnection(RTCConfiguration(iceServers=_ice_servers(servers) if self._relay else []))
        self._pc = pc
        # the channels the stock client makes, before the offer is asked for; only one of them is written to
        channels = {label: pc.createDataChannel(label) for label in CHANNELS}
        self._input = channels["input-channel"]
        opened, controlled, self._offered = anyio.Event(), anyio.Event(), anyio.Event()
        self._input.on("open", opened.set)

        @pc.on("datachannel")
        def on_channel(channel: Any) -> None:
            if channel.label == "device-control":
                self._control = channel
                controlled.set()

        @pc.on("connectionstatechange")
        def on_state() -> None:
            if pc.connectionState in ("failed", "closed"):
                self._end(f"the connection to the device's streamer is {pc.connectionState}")

        self._connection = await anyio.to_thread.run_sync(
            Connection, self._operator, self._device_id, self._from_device, self._end
        )
        self.device_info = self._connection.device_info
        await anyio.to_thread.run_sync(self._connection.send, request_offer_payload(servers))
        await self._offered.wait()
        if self._offer is None:
            raise RuntimeError(f"the device refused the session: {self._refusal}")
        await pc.setRemoteDescription(RTCSessionDescription(self._offer, "offer"))
        for transceiver in pc.getTransceivers():
            transceiver.direction = "inactive"  # this peer is for input: the streamer encodes nothing for it
        await pc.setLocalDescription(await pc.createAnswer())
        await anyio.to_thread.run_sync(self._connection.send, answer_payload(pc.localDescription.sdp))
        self._answered = True
        for candidate in self._early:
            await self._add(candidate)
        self._early.clear()
        await opened.wait()
        with anyio.move_on_after(CONTROL_WAIT_S):  # a device without the channel has no hard keys
            await controlled.wait()
        return self.device_info

    def _from_device(self, kind: str, value: Any) -> None:
        """A message of the device (the poll thread): handed to the peer's loop."""
        portal = self._portal
        if portal is not None and not self._closing:
            with contextlib.suppress(RuntimeError):  # the portal has stopped: the peer is going away
                portal.start_task_soon(self._handle, kind, value)

    async def _handle(self, kind: str, value: Any) -> None:
        offered = self._offered
        if offered is None:
            return
        if kind == "offer" and not offered.is_set():
            self._offer = value
            offered.set()
        elif kind == "error" and not offered.is_set():
            self._refusal = value
            offered.set()
        elif kind == "candidate":
            if self._answered:
                await self._add(value)
            else:
                self._early.append(value)

    async def _add(self, candidate: IceCandidate) -> None:
        pc = self._pc
        if pc is None:
            return
        try:
            parsed = candidate_from_sdp(candidate.candidate.split(":", 1)[1])
            parsed.sdpMid, parsed.sdpMLineIndex = candidate.sdp_mid, candidate.sdp_mline_index
            await pc.addIceCandidate(parsed)
        except Exception:
            LOGGER.debug("cuttlefish hmi: a candidate of the device was not taken", exc_info=True)

    def _end(self, reason: str) -> None:
        """The connection is over by itself (any thread): say so, once."""
        with self._lock:
            if self._ended or self._closing:
                return
            self._ended = True
        self._on_ended(reason)

    # -- sending -------------------------------------------------------------------------------------------------------

    @property
    def alive(self) -> bool:
        """Whether the input channel is open."""
        channel = self._input
        return channel is not None and channel.readyState == "open" and not self._ended and not self._closing

    @property
    def connection_id(self) -> str | None:
        """The id of the polled connection the signaling went over."""
        connection = self._connection
        return connection.id if connection is not None else None

    @property
    def has_control(self) -> bool:
        """Whether the device opened its ``device-control`` channel (the hard keys go there)."""
        return self._control is not None

    def send_input(self, message: dict) -> None:
        """Write one message to ``input-channel`` (it is only scheduled: this never blocks).

        Raises:
            InputError: If the connection is not open, or the streamer is not taking what was written.
        """
        self._schedule(self._input, message, 0.0)

    def send_control(self, message: dict, after_s: float = 0.0) -> None:
        """Write one message to ``device-control``, ``after_s`` seconds from now (as :meth:`send_input`)."""
        if self._control is None:
            raise InputError("the device has no control channel: its hard keys cannot be pressed")
        self._schedule(self._control, message, after_s)

    def _schedule(self, channel: Any, message: dict, after_s: float) -> None:
        portal = self._portal
        if portal is None or not self.alive:
            raise InputError("the HMI is not running")
        with self._lock:
            if self._pending >= MAX_PENDING:
                raise InputError("the device is not taking input")
            self._pending += 1
        text = json.dumps(message, separators=(",", ":"))
        try:
            portal.start_task_soon(self._write, channel, text, after_s)
        except RuntimeError:
            with self._lock:
                self._pending -= 1
            raise InputError("the HMI is not running") from None

    async def _write(self, channel: Any, text: str, after_s: float) -> None:
        try:
            if after_s > 0:
                await anyio.sleep(after_s)
        finally:
            with self._lock:
                self._pending -= 1
        if channel.readyState == "open":
            channel.send(text)

    # -- the end -------------------------------------------------------------------------------------------------------

    def close(self, deadline_s: float) -> None:
        """Close the connection and end its thread, within ``deadline_s`` seconds. Idempotent; never raises."""
        self._closing = True
        portal, stack, connection = self._portal, self._stack, self._connection
        self._portal = self._stack = self._connection = None
        if connection is not None:
            threading.Thread(target=connection.close, name="cuttlefish-hmi-poll-close", daemon=True).start()
        if portal is None or stack is None:
            return
        pc = self._pc

        async def shut() -> None:
            if pc is not None:
                with anyio.move_on_after(max(deadline_s - 0.5, 0.5)), contextlib.suppress(Exception):
                    await pc.close()
            await portal.stop(cancel_remaining=True)

        with contextlib.suppress(Exception):
            portal.start_task_soon(shut).result(max(deadline_s, 0.5))
        # the portal's thread ends with it; a peer that would not close in time is left to end by itself
        threading.Thread(target=stack.close, name="cuttlefish-hmi-input-close", daemon=True).start()


def _ice_servers(servers: list) -> list[RTCIceServer]:
    """The operator's ICE servers as the peer connection takes them (a malformed one is left out)."""
    out: list[RTCIceServer] = []
    for server in servers:
        if not isinstance(server, dict):
            continue
        urls = server.get("urls")
        urls = [urls] if isinstance(urls, str) else urls
        if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls) or not urls:
            continue
        out.append(RTCIceServer(urls=urls, username=server.get("username"), credential=server.get("credential")))
    return out


class CuttlefishInputSink(InputSink):
    """The interface's input as the streamer's messages: touches (several contacts, on any display) and keyboard keys
    on ``input-channel``, hard keys on ``device-control``.
    """

    def __init__(self, peer: InputPeer, first_display: Callable[[], str]) -> None:
        """Write to ``peer``; ``first_display`` names the display of an event that names none."""
        self._peer = peer
        self._first_display = first_display

    def pointer(self, event: PointerEvent, size: tuple[int, int]) -> None:
        """A contact of a touch: down and moved (``down`` 1) or lifted (``down`` 0), in its display's own pixels."""
        if event.kind != "touch" or event.type not in ("down", "move", "up") or event.x is None or event.y is None:
            raise InputError("this HMI's pointer is a touch")
        display = event.display or self._first_display()
        self._peer.send_input(touch_message(display, event.id, round(event.x), round(event.y), event.type != "up"))

    def keyboard(self, code: str, down: bool) -> None:
        """A key of the keyboard, by its code: the streamer maps it."""
        self._peer.send_input(keyboard_message(code, down))

    def key(self, key: str, press: str) -> None:
        """A hard key: its button goes down and up (after a moment for ``short``, a longer one for ``long``), or does
        only the one for ``down`` and ``up``.
        """
        if key not in COMMANDS:
            raise InputError(f"this HMI has no key {key}")
        if press in ("down", "up"):
            self._peer.send_control(button_message(key, press == "down"))
            return
        self._peer.send_control(button_message(key, True))
        self._peer.send_control(button_message(key, False), LONG_PRESS_S if press == "long" else SHORT_PRESS_S)
