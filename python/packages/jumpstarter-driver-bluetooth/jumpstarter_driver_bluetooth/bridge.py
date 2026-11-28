from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
from anyio import create_memory_object_stream
from anyio.abc import TaskGroup
from anyio.streams.stapled import StapledObjectStream
from bumble.transport import open_transport

from .bridge_half import CONTROLLER, MAX_QUEUED, PROTOCOL, BridgeHalf, record
from .common import BluetoothIdentity
from .identity import AdbIdentity, source_from_config
from .interface import BluetoothDriver, hci_transport, only_port, tcp_address
from jumpstarter.driver import Port, PortDirection, export

STOP_TIMEOUT = 15.0
# What a far end that is no half says first, and is told back: see the records of `bridge_half`.
_ASKS = record(CONTROLLER)


@dataclass(kw_only=True)
class BluetoothBridge(BluetoothDriver):
    """A Bluetooth radio that is reached through its HCI port, as one half of a bridge to another radio.

    The radio is a virtual one (rootcanal, behind Cuttlefish or the Android emulator's netsim: ``--hci_port``,
    7300 for the first instance) or a real controller beside a physical device (the HCI port an edge gateway
    offers, or the controller itself: ``transport: hci-socket:0``). Which it is, is configuration: where the
    HCI port is (``transport``) and where the device's identity comes from (``identity_from``, ``learn_name``).

    The driver is a Bluetooth host (bumble) on the radio's HCI port. Its port, ``bluetooth``, is ``connects``:
    a forward between the ``bluetooth`` ports of two radios is a path between two halves of one bridge. In this
    radio the half is a device with the *far* device's name and class; what the device of this radio says to
    it is said to the far device by the far half, and the other way round. Pairing is per radio: each device
    pairs with the half in its own radio, which accepts.

    ``name``, ``address`` and ``class_of_device`` say what the device of *this* radio is on the air. They are
    sent to the far half, which carries them; the address is also where this half calls the device.

    The far end of the path need not be a half. A device that has no radio of its own (a QEMU guest, a
    Cuttlefish device made without a simulator: `BluetoothRemoteController`) asks on the same port for this
    radio's controller, and is given it: it becomes one more host of the simulator, in the same room as the
    device here, and the two pair with each other as they are. So a device with a simulated radio has this one
    port, whatever it is leased with. Only a controller that takes more than one host can be lent: a
    simulator's HCI port over TCP (``lend_controller``).
    """

    # What the device of this radio is on the air. A test can set these once it has asked the device
    # (``set_identity``); the address is learned by itself if the device is the one that calls.
    name: str = "Jumpstarter device"
    address: str = ""
    class_of_device: int = 0x001F00
    # The radio's HCI port, as a bumble transport: ``tcp-client:127.0.0.1:7300`` (H4 over TCP: a virtual
    # radio's HCI port, or a gateway's), ``hci-socket:0``, ``usb:0``, ``serial:/dev/ttyUSB0``. `host` and `port`
    # are short for the first kind, and are what is used without `transport`.
    transport: str | None = None
    host: str = "127.0.0.1"
    port: int = 7300
    # Seconds before a radio that is not there, or went away, is looked for again. (Closing a gateway's port
    # resets a real controller: give it 5 or so.)
    retry: float = 2.0
    # Where to ask the device itself who it is, and go on asking: ``{adb: "127.0.0.1:6520"}`` for an Android
    # device the exporter reaches over ADB (with ``server_port``, ``adb_path``, ``interval`` if they are not the
    # usual). What it says replaces `name`, `address` and `class_of_device` above, which are what is said until
    # it answers. None: only those, and what a test says with `set_identity`.
    identity_from: dict | None = None
    # Ask a device that has linked for its name over the radio, when there is nothing else to ask: a physical
    # device beside a real controller. The far half then carries that instead of the configured one.
    learn_name: bool = False
    # Seconds a call to the device may take, and seconds the device that started a pairing is kept waiting
    # for the other to agree to its own.
    call_timeout: float = 8.0
    pair_timeout: float = 25.0
    # Start with the exporter's session for a lease, so that a forward that is there finds the radio's end
    # running, and no test has to start it. False: only `start` does.
    autostart: bool = True
    # Give this radio's controller to a far end that asks for it in place of a bridge. None: where the HCI
    # port is one that takes more than one host (H4 over TCP: a simulator's). A real controller has one host.
    lend_controller: bool | None = None

    _hosts: int = field(init=False, default=0, repr=False)
    _lent: int = field(init=False, default=0, repr=False)
    _half: BridgeHalf = field(init=False, repr=False)
    _tasks: TaskGroup | None = field(init=False, default=None, repr=False)
    _scope: anyio.CancelScope | None = field(init=False, default=None, repr=False)
    _stopped: anyio.Event | None = field(init=False, default=None, repr=False)
    _source: AdbIdentity | None = field(init=False, default=None, repr=False)
    _source_state: dict = field(init=False, default_factory=dict, repr=False)
    _ask_now: anyio.Event | None = field(init=False, default=None, repr=False)

    CAPABILITIES = ("link", "identity", "pairing")

    def __post_init__(self):
        if not self.ports:
            self.ports = [Port(name="bluetooth", direction=PortDirection.CONNECTS, protocol=PROTOCOL)]
        super().__post_init__()
        only_port(self, bridged=True)
        if self.lend_controller is None:
            self.lend_controller = self._transport().startswith("tcp-client:")
        elif self.lend_controller:
            tcp_address(self._transport())  # (raises for a controller that is not one TCP stream)
        identity = BluetoothIdentity(name=self.name, address=self.address, class_of_device=self.class_of_device)
        self._half = BridgeHalf(
            open_radio=self._open_radio,
            identity=identity,
            logger=self.logger,
            retry=self.retry,
            call_timeout=self.call_timeout,
            pair_timeout=self.pair_timeout,
            learn_name=self.learn_name,
        )
        self._source = source_from_config(self.identity_from)
        self._source_state = {"kind": self._source.kind if self._source else "", "ok": False, "error": ""}
        self._half.on_trouble = self._ask_again

    def _transport(self) -> str:
        return hci_transport(self.transport, self.host, self.port)

    async def _open_radio(self):
        return await open_transport(self._transport())

    @asynccontextmanager
    async def connect_port(self, port: Port):
        """The local side of the path: this radio's half of the bridge, not a socket. Or, for a far end that
        asks for it, this radio's controller."""
        far_writes, from_far = create_memory_object_stream[bytes](32)
        to_far, far_reads = create_memory_object_stream[bytes](MAX_QUEUED)
        async with far_writes, from_far, to_far, far_reads, anyio.create_task_group() as tasks:
            tasks.start_soon(self._path, from_far, to_far)
            try:
                yield StapledObjectStream(far_writes, far_reads)
            finally:
                tasks.cancel_scope.cancel()

    async def _path(self, from_far, to_far) -> None:
        """One forwarded connection. The half takes it, and says who the device here is; what the far end says
        first tells what it is. A half's records go to the half. A far end that asks for the controller gets
        the controller in the half's place."""
        asked = False
        head = bytearray()
        try:
            async with self._half.path() as half, anyio.create_task_group() as pump:

                async def said_here() -> None:
                    async for data in half:
                        await to_far.send(data)
                    pump.cancel_scope.cancel()  # (the half closed the path: it is opened again)

                pump.start_soon(said_here)
                known = False
                async for chunk in from_far:
                    if not known:
                        head += chunk
                        if len(head) < len(_ASKS):
                            continue
                        known = True
                        if self.lend_controller and bytes(head[: len(_ASKS)]) == _ASKS:
                            asked = True
                            del head[: len(_ASKS)]
                            break
                        chunk = bytes(head)
                    await half.send(chunk)
                pump.cancel_scope.cancel()
            if asked:
                await self._lend(from_far, to_far, bytes(head))
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream):
            pass
        finally:
            to_far.close()

    async def _lend(self, from_far, to_far, first: bytes) -> None:
        """The far end is one more host of this radio's controller, until either goes away."""
        host, port = tcp_address(self._transport())
        try:
            controller = await anyio.connect_tcp(host, port)
        except OSError as error:
            # (the device is not powered on yet: the path is closed, and whoever asked asks again)
            self.logger.info("Bluetooth bridge: no controller to lend: %s", error)
            return
        async with controller, anyio.create_task_group() as tasks:

            async def said_here() -> None:
                try:
                    while True:
                        await to_far.send(await controller.receive())
                except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
                    pass
                tasks.cancel_scope.cancel()

            await to_far.send(_ASKS)  # (said back: from here the path is HCI)
            self._hosts += 1
            self._lent += 1
            self.logger.info("Bluetooth bridge: the far device is a host of this radio's controller")
            try:
                tasks.start_soon(said_here)
                if first:
                    await controller.send(first)
                async for chunk in from_far:
                    await controller.send(chunk)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
                pass
            finally:
                self._hosts -= 1
                tasks.cancel_scope.cancel()

    @asynccontextmanager
    async def serving(self):
        async with super().serving(), anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                if self._source is not None:
                    tasks.start_soon(self._watch_device, self._source)
                if self.autostart:
                    await self.start()
                yield
            finally:
                # The session is over: the half is stopped with it. (This runs cancelled: the half's own
                # teardown is shielded and bounded.)
                self._tasks = self._scope = self._stopped = None
                tasks.cancel_scope.cancel()

    def _ask_again(self) -> None:
        if self._ask_now is not None:
            self._ask_now.set()

    async def _watch_device(self, source: AdbIdentity) -> None:
        """Ask the device who it is, from the start of the session (before the device is even powered on) to
        its end: what it says is what the far half carries, and whether its Bluetooth is on decides whether it
        is called."""
        interval = float((self.identity_from or {}).get("interval", 10.0))
        half, state = self._half, self._source_state
        while True:
            self._ask_now = anyio.Event()
            try:
                reading = await source.read()
            except Exception as error:  # noqa: BLE001 - the device is off, booting, or not there yet
                if state["ok"] or not state["error"]:
                    self.logger.info("Bluetooth: the device does not say who it is yet: %s", error)
                state.update(ok=False, error=str(error) or type(error).__name__)
                half.device_up = (
                    None  # (not known: a source that does not answer does not keep the device from being called)
                )
            else:
                if not state["ok"]:
                    self.logger.info("Bluetooth: the device says it is %r (%s)", reading.name, reading.address)
                state.update(ok=True, error="")
                if reading.on is not False and half.device_up is False:
                    half.device_came_up()  # (it may be called again at once)
                half.device_up = reading.on is not False
                half.learn(name=reading.name, address=reading.address, class_of_device=reading.class_of_device)
            with anyio.move_on_after(interval if state["ok"] else min(interval, 3.0)):
                await self._ask_now.wait()
                await anyio.sleep(1.0)  # (something went wrong with the device: give it a moment, then ask)

    async def _run(self, scope: anyio.CancelScope, stopped: anyio.Event) -> None:
        try:
            with scope:
                await self._half.run()
        finally:
            stopped.set()

    @export
    async def start(self) -> None:
        """Take the radio's HCI port and stand in it. The port is looked for until it is there; starting twice
        does nothing. The half is on the air once the far half has said whose name to carry."""
        if self._scope is not None:
            return
        if self._tasks is None:
            raise RuntimeError("the driver is not being served")
        self._scope, self._stopped = anyio.CancelScope(), anyio.Event()
        self._tasks.start_soon(self._run, self._scope, self._stopped)

    @export
    async def stop(self) -> None:
        """Leave the radio: the link is hung up and the HCI port released. The devices' bonds stay."""
        scope, stopped = self._scope, self._stopped
        self._scope = self._stopped = None
        if scope is None or stopped is None:
            return
        scope.cancel()
        with anyio.move_on_after(STOP_TIMEOUT):
            await stopped.wait()

    @export
    async def status(self) -> dict:
        """``attached``: the HCI port is open. ``peer``: the far half is on the path. ``on_air``: this half is
        in the radio under the far device's name. ``state``: ``off``, ``idle``, ``calling``, ``linked``,
        ``pairing`` or ``secure``, with ``linked``, ``calling``, ``pairing`` and ``encrypted`` as flags and
        ``opened_by`` (``device`` or ``bridge``). ``bonded``: a key is kept for the device. ``paired``: both
        devices have a secure link to the bridge. ``far``: what the far half says of its own link.
        ``last_error``: why the last call or pairing failed. ``heard`` counts what the device said and was
        passed on, ``sent`` what it was told. ``identity_source``: whether the device answers who it is.
        ``hosts``: a far device that has no radio is a host of this radio's controller now (it then is the
        ``peer``); ``lent``: how often one has been."""
        status = self._half.status()
        return {
            **status,
            "peer": bool(status.get("peer")) or self._hosts > 0,
            "hosts": self._hosts,
            "lent": self._lent,
            "identity_source": dict(self._source_state),
        }

    def _known(self) -> dict:
        """What the half knows of its device: who it is, whether its Bluetooth is on (if it was asked), and
        the one link and the one bond it can have here, which are with the far device as the half carries it."""
        half = self._half
        far = half.persona.model_dump() if half.persona is not None else {}
        return {
            "adapter": {**half.identity.model_dump(), "enabled": half.device_up},
            "connections": [{**far, "encrypted": half.secure(), "opened_by": half.opened_by or ""}]
            if half.link is not None
            else [],
            "bonds": [far] if half.bonded() else [],
        }

    @export
    async def identity(self) -> dict:
        """What the device of this radio is on the air, as the far half is told."""
        return self._half.identity.model_dump()

    @export
    async def set_identity(self, name: str = "", address: str = "", class_of_device: int = -1) -> dict:
        """Say what the device of this radio is on the air. What is left out stays as it is; what is said
        stays said, whatever the device itself is found to say later."""
        changes: dict = {}
        if name:
            changes["name"] = name
        if address:
            changes["address"] = address
        if class_of_device >= 0:
            changes["class_of_device"] = class_of_device
        identity = BluetoothIdentity.model_validate({**self._half.identity.model_dump(), **changes})
        self._half.set_identity(identity, pinned=set(changes))
        return identity.model_dump()

    @export
    async def peer(self) -> dict:
        """The far device, whose name this half carries: empty until the far half has said."""
        return self._half.persona.model_dump() if self._half.persona is not None else {}
