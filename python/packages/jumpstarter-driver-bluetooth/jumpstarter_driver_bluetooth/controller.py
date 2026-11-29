"""Two virtual devices on one Bluetooth controller simulator, with no bridge between them.

rootcanal, the simulator behind a Cuttlefish device's Bluetooth, takes any number of hosts on its HCI port and
gives each a controller of its own, all on one simulated air. A second virtual device that is started without
a simulator (Cuttlefish: ``rootcanal_instance_num``) and whose HCI goes to the first device's simulator is
then simply a second phone in the same room: its own Android stack pairs with the other's, once, with the
names and the code each really shows.

The HCI of the second device is one TCP stream (H4), which a forward of the lease carries:

- `BluetoothRemoteController`, beside the device that has none: a small stand-in between the device and the
  forward, because the device does not survive a stream that goes away (see the class). Its port is joined
  to the ``bluetooth`` port the far device always has, a bridge's, where it asks for the controller.
- `BluetoothControllerPort`, beside the device that has the simulator: a ``provides`` port to its HCI port and
  nothing else, for several far devices at once (each then a ``requires`` port).
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

import anyio
from anyio.abc import ByteStream, TaskGroup

from .bridge_half import CONTROLLER, record, records
from .bridge_half import PROTOCOL as BRIDGE_PROTOCOL
from .interface import BluetoothDriver, hci_transport, only_port, tcp_address
from jumpstarter.common.ports import parse_port_address
from jumpstarter.driver import Port, PortDirection, export

PROTOCOL = "hci-h4"

# An H4 packet is a type, a header, and as many bytes as the header says. By type: the size of the header,
# where in it the length is, and how many bytes the length has (little endian).
_HEADERS = {
    0x01: (3, 2, 1),  # command: opcode, length
    0x02: (4, 2, 2),  # ACL data: handle, length
    0x03: (3, 2, 1),  # SCO data: handle, length
    0x04: (2, 1, 1),  # event: code, length
    0x05: (4, 2, 2),  # ISO data: handle, length (14 bits)
}
# What a path is asked first, to know that a controller is at its far end: Reset, then Read BD_ADDR.
_RESET = bytes.fromhex("01030c00")
_READ_ADDRESS = bytes.fromhex("01091000")
# What a controller says of itself when it has lost what it was told: the Hardware Error event.
_HARDWARE_ERROR = bytes.fromhex("04100100")
# Write Authenticated Payload Timeout. rootcanal says it has the command and stops at it ("Unimplemented
# command"), and a Cuttlefish device stops with its simulator. Android never sends it; Linux does, on every
# link it has encrypted with AES-CCM.
WRITE_AUTHENTICATED_PAYLOAD_TIMEOUT = 0x0C7C
# How many bytes of a command's parameters its Command Complete gives back after the status (a connection
# handle), for the commands this driver may answer itself.
_ANSWER_ECHOES = {WRITE_AUTHENTICATED_PAYLOAD_TIMEOUT: 2}
_GONE = (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError)


class NotH4(ValueError):
    """What came is not an H4 packet: the stream is not HCI, or lost its place."""


async def read_packet(stream: ByteStream, buffer: bytearray) -> bytes:
    """The next whole H4 packet of a stream. ``buffer`` holds what was read beyond it, for the next call."""
    while True:
        if buffer:
            header = _HEADERS.get(buffer[0])
            if header is None:
                raise NotH4(f"0x{buffer[0]:02x} is not an H4 packet type")
            size, at, width = header
            if len(buffer) > size:
                length = int.from_bytes(buffer[1 + at : 1 + at + width], "little")
                if buffer[0] == 0x05:
                    length &= 0x3FFF
                total = 1 + size + length
                if len(buffer) >= total:
                    packet = bytes(buffer[:total])
                    del buffer[:total]
                    return packet
        buffer += await stream.receive()


def answer(command: bytes) -> bytes:
    """The Command Complete event of a command that was done (status 0), as a controller would send it."""
    opcode = int.from_bytes(command[1:3], "little")
    returned = b"\x00" + command[4 : 4 + _ANSWER_ECHOES.get(opcode, 0)]
    return bytes([0x04, 0x0E, 3 + len(returned), 0x01]) + command[1:3] + returned


async def _ask(stream: ByteStream, buffer: bytearray, command: bytes) -> bytes:
    """Send a command and give back its Command Complete event."""
    await stream.send(command)
    while True:
        packet = await read_packet(stream, buffer)
        if packet[:2] == b"\x04\x0e" and packet[4:6] == command[1:3]:
            return packet


async def _ask_for_controller(stream: ByteStream, buffer: bytearray) -> None:
    """The far end is a bridge's port: say that there is no radio here and ask for its controller. A half says
    who it is first, in records, which are not for this side; after the record that answers, the stream is
    HCI. ``buffer`` gets what was read beyond it."""
    await stream.send(record(CONTROLLER))
    held = bytearray()
    while True:
        held += await stream.receive()
        try:
            for kind, _ in records(held):
                if kind == CONTROLLER:
                    buffer += held
                    return
        except ValueError as error:
            raise NotH4(f"the far port is not a bridge's: {error}") from None


@dataclass(kw_only=True)
class BluetoothControllerPort(BluetoothDriver):
    """The HCI port of a controller that takes more than one host, offered to another device of the lease: a
    virtual device's controller simulator (rootcanal: ``--hci_port``, 7300 for the first Cuttlefish instance).

    Port ``bluetooth`` (``provides``, ``hci-h4``): each connection that a forward brings is one more host of
    the simulator, with a controller and an address of its own, on the same air as the device beside it.
    There is nothing to start: the port is there while the device is powered on.
    """

    # The controller's HCI port, H4 over TCP: ``tcp-client:<host>:<port>``, or `host` and `port` for short.
    # (A forward carries one TCP stream: no other transport can be offered.)
    transport: str | None = None
    host: str = "127.0.0.1"
    port: int = 7300

    _hosts: int = field(init=False, default=0, repr=False)
    _served: int = field(init=False, default=0, repr=False)
    _error: str = field(init=False, default="", repr=False)

    CAPABILITIES = ("link",)

    def __post_init__(self):
        self.host, self.port = tcp_address(hci_transport(self.transport, self.host, self.port))
        if not self.ports:
            self.ports = [Port(name="bluetooth", direction=PortDirection.PROVIDES, protocol=PROTOCOL)]
        super().__post_init__()
        if only_port(self).direction != PortDirection.PROVIDES:
            raise ValueError("BluetoothControllerPort: the port of a controller is 'provides'")

    def port_address(self, port: Port) -> tuple[str, int] | None:
        return self.host, self.port

    @asynccontextmanager
    async def connect_port(self, port: Port):
        try:
            stream = await anyio.connect_tcp(self.host, self.port)
        except OSError as error:
            # (the device is not powered on yet: whoever asked asks again)
            self._error = str(error) or type(error).__name__
            raise
        async with stream:
            self._hosts += 1
            self._served += 1
            self._error = ""
            try:
                yield stream
            finally:
                self._hosts -= 1

    @export
    async def start(self) -> None:
        """Nothing to start: the simulator is the device's own."""

    @export
    async def stop(self) -> None:
        """Nothing to stop."""

    @export
    async def status(self) -> dict:
        """``peer``: a far device is a host of the simulator now. ``hosts``: how many are; ``served``: how
        many there have been. ``last_error``: why the last one could not be connected (the device is off)."""
        return {
            "running": True,
            "attached": not self._error,
            "peer": self._hosts > 0,
            "hosts": self._hosts,
            "served": self._served,
            "last_error": self._error,
        }


@dataclass(kw_only=True)
class BluetoothRemoteController(BluetoothDriver):
    """The Bluetooth of a virtual device that has no controller simulator: it uses the one of another device
    of the lease, as one more of its hosts.

    Port ``bluetooth`` (``connects``, the protocol of the bridge): the device's HCI, to the ``bluetooth`` port
    of a device that has a simulator (`BluetoothBridge`). That port is a bridge's, for a device with a radio of
    its own; this driver says first that it has none and asks for the controller (the bridge's record
    CONTROLLER), and from the answer on the path is HCI. So the device with the simulator has one port,
    whatever it is leased with, and a lease template joins ``bluetooth`` to ``bluetooth``.

    With a port that is ``requires`` and ``hci-h4`` (``ports`` in the configuration) it is the client of a
    `BluetoothControllerPort` instead, and asks nothing: that port is HCI from its first byte.

    The device's connector (Cuttlefish's ``tcp_connector``, which dials ``127.0.0.1:7301`` when the device is
    made with ``rootcanal_instance_num`` 2) is not given the forward itself. It looks for its port once a
    second until it is there, which is fine; but when its stream goes away it is killed by its next write,
    and Cuttlefish stops the whole device with it. So this driver listens where the connector dials
    (``guest``), keeps that connection for as long as the device runs, and is itself the client of the forward
    (``listen``, where the exporter listens for it). Between the two it passes whole H4 packets only: a path
    that is cut in the middle of a packet leaves neither side out of step. A connection to the forward is a
    path once the controller at its far end has answered (it is asked its address); what the device says
    before that is said to nobody.

    A path that comes back is a new controller, which knows nothing of what the device's Bluetooth stack had
    set up in the old one. With ``adb`` set, the device's Bluetooth is then switched off and on, which is
    what a stack does to start with a controller. Bonds are the stack's own and stay.

    The far device must be powered on first: Android does not finish booting without a controller.

    A QEMU guest is such a device too, with its HCI on a serial port whose other end is a socket beside QEMU
    (the ``serial_ports`` of ``jumpstarter_driver_qemu``): in a Linux guest ``btattach -B /dev/hvc0 -P h4``
    makes that port the kernel's ``hci0``. A serial port that dials is a connector like Cuttlefish's. One
    that listens is dialed by this driver (``guest_listens``), and dialed again when QEMU went away. Such a
    guest has no ADB: it is told of a new controller in its own HCI (``new_controller: hardware-error``).
    """

    # Where the device's connector dials: 7300 + rootcanal_instance_num - 1.
    guest: str = "127.0.0.1:7301"
    # Who dials. False: the device's connector dials `guest`, where this driver listens. True: the device's
    # end listens at `guest` (a QEMU serial port with `listen`), and this driver dials it.
    guest_listens: bool = False
    # Where the exporter listens for this driver's connections to the far controller (the port's `listen`).
    listen: str = "127.0.0.1:7311"
    # Seconds before a path that is not there, or went away, is looked for again.
    retry: float = 1.0
    # The device as the ADB server of this exporter knows it (`127.0.0.1:6520`), to switch its Bluetooth off
    # and on when the controller is a new one. None: nothing is done, and a test has to.
    adb: str | None = None
    adb_server_port: int = 15037
    adb_path: str = "adb"
    adb_timeout: float = 30.0
    # How the device's stack is told that its controller is a new one. "adb": an Android device's Bluetooth
    # is switched off and on. "hardware-error": the device is sent the HCI Hardware Error event, as a
    # controller that lost its state would say; a Linux host then closes its controller and sets it up
    # again. "none": nothing, and a test has to. None: "adb" where `adb` is set, else "none".
    new_controller: Literal["adb", "hardware-error", "none"] | None = None
    # Commands (opcodes) the far controller is not given: this driver answers them itself, as done. For what
    # a simulator says it has and stops at. Android sends none of the default; a Linux host does.
    answers: list[int] = field(default_factory=lambda: [WRITE_AUTHENTICATED_PAYLOAD_TIMEOUT])
    # Look for the path from the start of the lease. False: only `start` does.
    autostart: bool = True

    _tasks: TaskGroup | None = field(init=False, default=None, repr=False)
    _dialing: anyio.CancelScope | None = field(init=False, default=None, repr=False)
    _device: ByteStream | None = field(init=False, default=None, repr=False)
    _far: ByteStream | None = field(init=False, default=None, repr=False)
    _joined: bool = field(init=False, default=False, repr=False)
    _listening: bool = field(init=False, default=False, repr=False)
    # What the device's stack knows of controllers so far: it has talked to one (`_carried`), or only to
    # nobody (`_dropped`).
    _carried: int = field(init=False, default=0, repr=False)
    _dropped: int = field(init=False, default=0, repr=False)
    _controller: str = field(init=False, default="", repr=False)
    _heard: int = field(init=False, default=0, repr=False)
    _sent: int = field(init=False, default=0, repr=False)
    _paths: int = field(init=False, default=0, repr=False)
    _restarts: int = field(init=False, default=0, repr=False)
    _answered: int = field(init=False, default=0, repr=False)
    # (the device is told things by the path, by this driver's own answers and of a new controller)
    _telling: anyio.Lock | None = field(init=False, default=None, repr=False)
    _error: str = field(init=False, default="", repr=False)

    CAPABILITIES = ("link",)

    def __post_init__(self):
        if not self.ports:
            self.ports = [
                Port(
                    name="bluetooth",
                    direction=PortDirection.CONNECTS,
                    protocol=BRIDGE_PROTOCOL,
                    listen=self.listen,
                )
            ]
        super().__post_init__()
        port = only_port(self)
        if port.direction == PortDirection.PROVIDES or port.listen is None:
            raise ValueError("BluetoothRemoteController: its port is 'connects' or 'requires', with 'listen'")
        if parse_port_address(self.guest) == port.listen_address:
            raise ValueError("BluetoothRemoteController: 'guest' and 'listen' are two addresses")
        if self.new_controller is None:
            self.new_controller = "adb" if self.adb is not None else "none"
        elif self.new_controller == "adb" and self.adb is None:
            raise ValueError("BluetoothRemoteController: 'new_controller: adb' needs 'adb'")

    # The device's side: kept for as long as the device has it.

    async def _tell(self, device: ByteStream, packet: bytes) -> None:
        if self._telling is None:
            self._telling = anyio.Lock()
        async with self._telling:
            await device.send(packet)

    async def _serve_device(self, *, task_status=anyio.TASK_STATUS_IGNORED) -> None:
        host, port = parse_port_address(self.guest)
        if self.guest_listens:
            task_status.started()
            while True:  # (the device is not powered on yet, or was powered off: it is looked for again)
                try:
                    stream = await anyio.connect_tcp(host, port)
                except OSError:
                    stream = None
                if stream is not None:
                    await self._device_connected(stream)
                await anyio.sleep(self.retry)
        async with await anyio.create_tcp_listener(local_host=host, local_port=port) as listener:
            self._listening = True
            task_status.started()
            try:
                await listener.serve(self._device_connected)
            finally:
                self._listening = False

    async def _device_connected(self, stream: ByteStream) -> None:
        async with stream:
            if self._device is not None:
                # One device, one connector: a second connection is the device made anew.
                await self._device.aclose()
            self._device = stream
            self._carried = self._dropped = 0
            self.logger.info("Bluetooth: the device's connector is here")
            buffer = bytearray()
            try:
                while True:
                    packet = await read_packet(stream, buffer)
                    self._heard += 1
                    if packet[0] == 0x01 and int.from_bytes(packet[1:3], "little") in self.answers:
                        self._answered += 1
                        await self._tell(stream, answer(packet))
                        continue
                    far = self._far
                    if far is None:
                        self._dropped += 1  # (said to nobody: the stack asks again, or gives up and is restarted)
                        continue
                    try:
                        await far.send(packet)
                        self._carried += 1
                    except _GONE:
                        self._dropped += 1
            except _GONE:
                pass
            except NotH4 as error:
                self._error = str(error)
                self.logger.warning("Bluetooth: the device's connector: %s", error)
            finally:
                if self._device is stream:
                    self._device = None
                    self.logger.info("Bluetooth: the device's connector went away")

    # The far side: looked for again whenever it is not there.

    async def _dial(self, scope: anyio.CancelScope) -> None:
        host, port = only_port(self).listen_address  # ty: ignore[not-iterable]
        with scope:
            while True:
                try:
                    async with await anyio.connect_tcp(host, port) as far, anyio.create_task_group() as path:
                        try:
                            await self._path(far, path)
                        except _GONE as error:
                            self._error = str(error) or type(error).__name__
                        except NotH4 as error:
                            self._error = str(error)
                            self.logger.warning("Bluetooth: the far controller: %s", error)
                        finally:
                            self._far = None
                            if self._joined:
                                self._joined = False
                                self.logger.info("Bluetooth: the path to the far controller went away")
                            path.cancel_scope.cancel()
                except _GONE as error:  # (no connection, or one that could not be closed)
                    self._error = str(error) or type(error).__name__
                await anyio.sleep(self.retry)

    async def _path(self, far: ByteStream, tasks: TaskGroup) -> None:
        """One connection to the forward. The exporter takes it before it knows whether the far end can be
        reached, so the controller is reset and asked its address first: a path is one when it has answered. Until
        then the device is not on it."""
        buffer = bytearray()
        if only_port(self).direction == PortDirection.CONNECTS:
            await _ask_for_controller(far, buffer)
        await _ask(far, buffer, _RESET)  # (rootcanal answers nothing else before a reset)
        answer = await _ask(far, buffer, _READ_ADDRESS)
        self._controller = ":".join(f"{byte:02X}" for byte in reversed(answer[7:13]))
        # What the stack had said before this path is what tells whether it has to start again.
        carried, dropped = self._carried, self._dropped
        self._far = far
        self._joined = True
        self._paths += 1
        self._error = ""
        self.logger.info("Bluetooth: the path to the far controller is open")
        if self.new_controller != "none" and (carried or dropped):
            tasks.start_soon(self._new_controller, carried > 0)
        # (a device that has said nothing yet finds its controller by itself)
        while True:
            packet = await read_packet(far, buffer)
            device = self._device
            if device is None:
                continue
            try:
                await self._tell(device, packet)
                self._sent += 1
            except _GONE:
                pass

    async def _new_controller(self, was_set_up: bool) -> None:
        try:
            if self.new_controller == "hardware-error":
                # (a host that is down does not hear it: one that only ever talked to nobody may have given
                # up, and is then switched on by whoever uses the device)
                device = self._device
                if device is None:
                    return
                self.logger.info("Bluetooth: a new controller: the device is told of a hardware error")
                await self._tell(device, _HARDWARE_ERROR)
            else:
                await self._restart_bluetooth(was_set_up=was_set_up)
            self._restarts += 1
        except Exception as error:  # noqa: BLE001 - the device is off or booting: its stack starts by itself
            self.logger.info("Bluetooth: the device's Bluetooth was not restarted: %s", error)

    async def _adb(self, *arguments: str) -> str:
        environment = {**os.environ, "ANDROID_ADB_SERVER_PORT": str(self.adb_server_port)}
        command = [self.adb_path, "-s", str(self.adb), *arguments]
        with anyio.fail_after(self.adb_timeout):
            done = await anyio.run_process(command, env=environment, check=False)
        if done.returncode != 0:
            said = (done.stderr or done.stdout or b"").decode(errors="replace").strip().splitlines()
            raise RuntimeError(said[-1] if said else f"adb exited with {done.returncode}")
        return done.stdout.decode(errors="replace")

    async def _restart_bluetooth(self, *, was_set_up: bool) -> None:
        """The controller is a new one. A stack that had set the old one up is switched off and on; one that
        only ever talked to nobody is switched on, in case it gave up."""
        manager = "cmd bluetooth_manager"
        if was_set_up:
            self.logger.info("Bluetooth: a new controller: the device's Bluetooth is switched off and on")
            await self._adb("shell", f"{manager} disable; {manager} wait-for-state:STATE_OFF; {manager} enable")
        else:
            await self._adb("shell", f"{manager} enable")

    @asynccontextmanager
    async def serving(self):
        async with super().serving(), anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                await tasks.start(self._serve_device)
                if self.autostart:
                    await self.start()
                yield
            finally:
                self._tasks = self._dialing = None
                tasks.cancel_scope.cancel()

    @export
    async def start(self) -> None:
        """Look for the path to the far controller, and again whenever it goes away. Twice does nothing."""
        if self._dialing is not None:
            return
        if self._tasks is None:
            raise RuntimeError("the driver is not being served")
        self._dialing = anyio.CancelScope()
        self._tasks.start_soon(self._dial, self._dialing)

    @export
    async def stop(self) -> None:
        """Leave the far controller: the device stays up, with a Bluetooth that hears nothing, until `start`."""
        scope, self._dialing = self._dialing, None
        if scope is not None:
            scope.cancel()

    @export
    async def status(self) -> dict:
        """``attached``: the device's end is here (the device is powered on); ``listening``: this driver
        listens for it (false with ``guest_listens``, where it dials). ``peer``: the path to the
        far controller is open, and ``controller`` is the address it has there. ``paths``: how many there
        have been; ``restarts``: how often the device's Bluetooth was switched off and on for a new one.
        ``heard`` counts the packets the device said, ``carried`` those of them a controller was given,
        ``dropped`` those said to nobody, ``answered`` those this driver answered itself (``answers``),
        ``sent`` what the device was told by a controller. ``last_error``: why there is no path."""
        return {
            "running": self._dialing is not None,
            "listening": self._listening,
            "attached": self._device is not None,
            "peer": self._joined,
            "controller": self._controller if self._joined else "",
            "paths": self._paths,
            "restarts": self._restarts,
            "heard": self._heard,
            "carried": self._carried,
            "dropped": self._dropped,
            "answered": self._answered,
            "sent": self._sent,
            "last_error": self._error,
        }

    def _known(self) -> dict:
        # All this side knows of the device's adapter is the address it has in the far controller.
        return {"adapter": {"address": self._controller} if self._joined else None}
