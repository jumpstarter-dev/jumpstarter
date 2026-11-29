"""The direct path: a device's HCI to another device's controller simulator. The device's connector and the
simulator are stood in for by sockets; the forward is a relay that can be cut."""

import socket

import anyio
import pytest

from .bridge_half import HELLO, record
from .bridge_half import PROTOCOL as BRIDGE_PROTOCOL
from .controller import (
    PROTOCOL,
    BluetoothControllerPort,
    BluetoothRemoteController,
    NotH4,
    _ask_for_controller,
    read_packet,
)
from .interface import port_reports
from jumpstarter.driver import Port, PortDirection

ASKS = bytes.fromhex("0000000107")  # the bridge's record CONTROLLER: a length of 1, and its kind

RESET = bytes.fromhex("01030c00")  # HCI Reset
RESET_DONE = bytes.fromhex("040e0401030c00")  # Command Complete (Reset)
READ_ADDRESS = bytes.fromhex("01091000")
ADDRESS = bytes.fromhex("040e0a010910000117de104cda")  # Command Complete: DA:4C:10:DE:17:01
ACL = bytes.fromhex("02012005000100040041")  # handle 0x2001, 5 bytes


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Chunks:
    """A stream that gives what it was told to give, a piece at a time."""

    def __init__(self, *pieces: bytes) -> None:
        self.pieces = list(pieces)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if not self.pieces:
            raise anyio.EndOfStream
        return self.pieces.pop(0)


@pytest.mark.anyio
async def test_packets_are_cut_where_their_headers_say():
    buffer = bytearray()
    stream = Chunks(RESET[:2], RESET[2:] + ACL[:3], ACL[3:] + RESET_DONE)
    assert [await read_packet(stream, buffer) for _ in range(3)] == [RESET, ACL, RESET_DONE]  # ty: ignore[invalid-argument-type]
    with pytest.raises(anyio.EndOfStream):
        await read_packet(stream, buffer)  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_what_is_not_h4_is_said_to_be_so():
    with pytest.raises(NotH4, match="0x47"):
        await read_packet(Chunks(b"GET / HTTP/1.1"), bytearray())  # ty: ignore[invalid-argument-type]


def test_the_two_ends_declare_ports_that_a_forward_joins():
    (provides,) = BluetoothControllerPort().ports
    assert (provides.name, provides.direction, provides.protocol) == ("bluetooth", "provides", PROTOCOL)
    assert BluetoothControllerPort(port=7302).port_address(provides) == ("127.0.0.1", 7302)
    # The same said as a transport; one that is not a TCP stream cannot be offered to a forward.
    assert BluetoothControllerPort(transport="tcp-client:10.0.0.7:7300").port_address(provides) == ("10.0.0.7", 7300)
    with pytest.raises(ValueError, match="not a TCP HCI port"):
        BluetoothControllerPort(transport="hci-socket:0")
    # A device without a radio joins the port of a bridge: the one port a device with a simulator has.
    (connects,) = BluetoothRemoteController().ports
    assert (connects.name, connects.direction, connects.protocol) == ("bluetooth", "connects", BRIDGE_PROTOCOL)
    assert connects.listen == "127.0.0.1:7311"
    # as they are reported: without the local addresses
    assert port_reports(BluetoothRemoteController()) == [
        {
            "name": "bluetooth",
            "direction": "connects",
            "protocol": BRIDGE_PROTOCOL,
            "attachment": "socket",
            "transport": "stream",
        }
    ]
    # Told so, it is the client of a controller's own port instead.
    requires = Port(name="bluetooth", direction=PortDirection.REQUIRES, protocol=PROTOCOL, listen="127.0.0.1:7311")
    assert BluetoothRemoteController(ports=[requires]).ports == [requires]
    with pytest.raises(ValueError, match="provides"):
        BluetoothRemoteController(ports=[Port(name="bluetooth", direction=PortDirection.PROVIDES)])
    with pytest.raises(ValueError, match="two addresses"):
        BluetoothRemoteController(guest="127.0.0.1:7301", listen="127.0.0.1:7301")


@pytest.mark.anyio
async def test_a_controller_simulator_counts_its_hosts():
    port = free_port()
    radio = BluetoothControllerPort(port=port)
    with pytest.raises(OSError):
        async with radio.connect_port(radio.ports[0]):
            pass
    status = await radio.status()
    assert not status["attached"] and status["last_error"]

    async def simulator(stream):
        async with stream:
            await stream.send(await stream.receive())

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=port)
    async with listener, anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, simulator)
        async with radio.connect_port(radio.ports[0]) as stream:
            await stream.send(RESET)
            assert await stream.receive() == RESET
            status = await radio.status()
            assert status["attached"] and status["peer"] and status["hosts"] == 1
        assert not (await radio.status())["peer"] and (await radio.status())["served"] == 1
        tasks.cancel_scope.cancel()


class Pieces(Chunks):
    """A stream that also keeps what it is sent."""

    def __init__(self, *pieces: bytes) -> None:
        super().__init__(*pieces)
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)


@pytest.mark.anyio
async def test_a_bridge_is_asked_for_its_controller_and_what_its_half_says_first_is_passed_over():
    buffer = bytearray()
    hello = record(HELLO, b'{"version": 2, "name": "Phone"}')
    # (the half's hello, in two pieces; then the answer, with the first of the controller's HCI behind it)
    stream = Pieces(hello[:7], hello[7:] + ASKS + RESET_DONE[:3], RESET_DONE[3:])
    await _ask_for_controller(stream, buffer)  # ty: ignore[invalid-argument-type]
    assert stream.sent == [ASKS]
    assert await read_packet(stream, buffer) == RESET_DONE  # ty: ignore[invalid-argument-type]
    # What is no bridge (a controller's own port: HCI from its first byte) is said to be none.
    with pytest.raises(NotH4, match="not a bridge's"):
        await _ask_for_controller(Pieces(b"\x04\x0e\x04\x01\x03\x0c\x00"), bytearray())  # ty: ignore[invalid-argument-type]
    with pytest.raises(anyio.EndOfStream):
        await _ask_for_controller(Pieces(hello), bytearray())  # ty: ignore[invalid-argument-type]


class Forward:
    """What the exporter and the far end are to the driver: a listener whose connections reach a controller
    that answers a Reset, until they are cut. The far end is a bridge's port, which is asked for its controller
    first, or (``asked`` False) a controller's own."""

    def __init__(self, port: int, *, asked: bool = True) -> None:
        self.port = port
        self.asked = asked
        self.reachable = True
        self.heard: list[bytes] = []
        self.streams: list = []
        self.connections = 0

    async def serve(self, *, task_status=anyio.TASK_STATUS_IGNORED) -> None:
        async with await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=self.port) as listener:
            task_status.started()
            await listener.serve(self._connected)

    async def _connected(self, stream) -> None:
        async with stream:
            if not self.reachable:
                await anyio.sleep(0.05)  # (taken, held, then dropped: the far end is not there)
                return
            self.connections += 1
            self.streams.append(stream)
            buffer = bytearray()
            try:
                if self.asked:
                    while len(buffer) < len(ASKS):
                        buffer += await stream.receive()
                    assert bytes(buffer[: len(ASKS)]) == ASKS
                    del buffer[: len(ASKS)]
                    await stream.send(record(HELLO, b"{}") + ASKS)
                # As rootcanal: a hardware error for anything before a reset. The first two are the driver's.
                assert await read_packet(stream, buffer) == RESET
                await stream.send(RESET_DONE)
                assert await read_packet(stream, buffer) == READ_ADDRESS
                await stream.send(ADDRESS)
                while True:
                    packet = await read_packet(stream, buffer)
                    self.heard.append(packet)
                    if packet == RESET:
                        await stream.send(RESET_DONE[:3])  # (in two pieces: the driver passes whole packets)
                        await anyio.sleep(0.01)
                        await stream.send(RESET_DONE[3:])
            except (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError):
                pass

    async def cut(self) -> None:
        for stream in self.streams:
            await stream.aclose()
        self.streams.clear()


async def until(condition, timeout: float = 5.0) -> None:
    with anyio.fail_after(timeout):
        while not condition():
            await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_the_client_of_a_controllers_own_port_asks_nothing():
    forward = Forward(free_port(), asked=False)
    requires = Port(
        name="bluetooth", direction=PortDirection.REQUIRES, protocol=PROTOCOL, listen=f"127.0.0.1:{forward.port}"
    )
    radio = BluetoothRemoteController(guest=f"127.0.0.1:{free_port()}", ports=[requires], retry=0.02)
    async with anyio.create_task_group() as tasks:
        await tasks.start(forward.serve)
        async with radio.serving():
            await until(lambda: radio._joined)
            assert (await radio.status())["controller"] == "DA:4C:10:DE:17:01"
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_device_keeps_its_connector_while_the_path_comes_and_goes():
    forward = Forward(free_port())
    restarts: list[bool] = []
    radio = BluetoothRemoteController(
        guest=f"127.0.0.1:{free_port()}", listen=f"127.0.0.1:{forward.port}", retry=0.02, adb="device"
    )

    async def restart(*, was_set_up: bool) -> None:
        restarts.append(was_set_up)

    radio._restart_bluetooth = restart  # ty: ignore[invalid-assignment]
    guest_host, guest_port = radio.guest.split(":")
    async with anyio.create_task_group() as tasks:
        await tasks.start(forward.serve)
        async with radio.serving():
            # The path is open before the device is powered on: nothing to restart.
            await until(lambda: radio._joined)
            status = await radio.status()
            assert status["running"] and status["listening"] and status["peer"] and not status["attached"]
            assert status["controller"] == "DA:4C:10:DE:17:01"
            assert restarts == []

            async with await anyio.connect_tcp(guest_host, int(guest_port)) as connector:
                await until(lambda: radio._device is not None)
                await connector.send(RESET[:1])
                await connector.send(RESET[1:])
                assert await connector.receive() == RESET_DONE  # whole, though it was sent in two pieces
                assert forward.heard == [RESET]

                # The path is cut: the connector is kept, and what the device says is said to nobody.
                forward.reachable = False
                await forward.cut()
                await until(lambda: not radio._joined)
                await connector.send(ACL)
                await until(lambda: radio._dropped == 1)
                status = await radio.status()
                assert status["attached"] and not status["peer"] and status["carried"] == 1
                assert forward.heard == [RESET]

                # It comes back as a new controller: the stack that had set the old one up starts again.
                forward.reachable = True
                await until(lambda: radio._joined and restarts == [True])
                await connector.send(RESET)
                assert await connector.receive() == RESET_DONE
                status = await radio.status()
                assert (status["paths"], status["restarts"], status["heard"], status["sent"]) == (2, 1, 3, 2)

                # `stop` leaves the controller, `start` looks for it again.
                await radio.stop()
                await until(lambda: not radio._joined)
                assert not (await radio.status())["running"]
                await radio.start()
                await radio.start()
                await until(lambda: radio._joined and restarts == [True, True])
            await until(lambda: radio._device is None)
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_guest_whose_serial_port_listens_is_dialed_and_told_of_a_new_controller_in_its_own_hci():
    """A QEMU guest: its HCI is a serial port that listens beside QEMU, and it has no ADB."""
    forward = Forward(free_port())
    guest_port = free_port()
    guests: list = []
    radio = BluetoothRemoteController(
        guest=f"127.0.0.1:{guest_port}",
        guest_listens=True,
        listen=f"127.0.0.1:{forward.port}",
        retry=0.02,
        new_controller="hardware-error",
    )

    async def qemu(*, task_status=anyio.TASK_STATUS_IGNORED) -> None:
        async def connected(stream) -> None:
            guests.append(stream)
            await anyio.sleep_forever()

        async with await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=guest_port) as listener:
            task_status.started()
            await listener.serve(connected)

    async with anyio.create_task_group() as tasks:
        await tasks.start(forward.serve)
        async with radio.serving():
            # The guest is not powered on yet: it is looked for, and nothing listens here for it.
            await until(lambda: radio._joined)
            status = await radio.status()
            assert not status["listening"] and not status["attached"]

            await tasks.start(qemu)
            await until(lambda: radio._device is not None and len(guests) == 1)
            guest = guests[0]
            await guest.send(RESET)
            assert await guest.receive() == RESET_DONE

            # Linux sets a timeout on a link it has encrypted. rootcanal stops at that command, and the phone
            # stops with it: the simulator is not given it, and the guest is told that it was done.
            await guest.send(bytes.fromhex("017c0c0400022003"))
            assert await guest.receive() == bytes.fromhex("040e06017c0c000002")
            assert forward.heard == [RESET]
            assert (await radio.status())["answered"] == 1

            # A new controller: the guest's stack had set the old one up, and is told so as a controller would.
            await forward.cut()
            await until(lambda: radio._restarts == 1)
            assert await guest.receive() == bytes.fromhex("04100100")
            assert (await radio.status())["paths"] == 2

            # QEMU goes away (the guest is powered off) and comes back: it is dialed again.
            await guest.aclose()
            await until(lambda: len(guests) == 2 and radio._device is not None)
        tasks.cancel_scope.cancel()


def test_how_a_device_is_told_of_a_new_controller():
    assert BluetoothRemoteController().new_controller == "none"
    assert BluetoothRemoteController(adb="127.0.0.1:6520").new_controller == "adb"
    assert BluetoothRemoteController(adb="127.0.0.1:6520", new_controller="none").new_controller == "none"
    with pytest.raises(ValueError, match="needs 'adb'"):
        BluetoothRemoteController(new_controller="adb")


@pytest.mark.anyio
async def test_a_device_that_only_ever_talked_to_nobody_is_switched_on_not_off_and_on():
    forward = Forward(free_port())
    forward.reachable = False
    commands: list[tuple[str, ...]] = []
    radio = BluetoothRemoteController(
        guest=f"127.0.0.1:{free_port()}", listen=f"127.0.0.1:{forward.port}", retry=0.02, adb="device"
    )

    async def adb(*arguments: str) -> str:
        commands.append(arguments)
        return ""

    radio._adb = adb  # ty: ignore[invalid-assignment]
    guest_host, guest_port = radio.guest.split(":")
    async with anyio.create_task_group() as tasks:
        await tasks.start(forward.serve)
        async with radio.serving(), await anyio.connect_tcp(guest_host, int(guest_port)) as connector:
            await connector.send(RESET)  # (the far device is not powered on yet)
            await until(lambda: radio._dropped == 1)
            assert not radio._joined and commands == []
            forward.reachable = True
            await until(lambda: radio._joined and len(commands) == 1)
            assert commands == [("shell", "cmd bluetooth_manager enable")]
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_stack_that_was_set_up_is_switched_off_then_on():
    commands: list[tuple[str, ...]] = []
    radio = BluetoothRemoteController(adb="127.0.0.1:6520")

    async def adb(*arguments: str) -> str:
        commands.append(arguments)
        return ""

    radio._adb = adb  # ty: ignore[invalid-assignment]
    await radio._restart_bluetooth(was_set_up=True)
    ((shell, script),) = commands
    assert shell == "shell"
    assert [step.split()[-1] for step in script.split(";")] == ["disable", "wait-for-state:STATE_OFF", "enable"]


@pytest.mark.anyio
async def test_the_ends_of_the_direct_path_are_links_and_know_little_of_the_device():
    for driver in (BluetoothControllerPort(), BluetoothRemoteController(autostart=False)):
        state = await driver.get_bluetooth_state()
        assert state["capabilities"] == ["link"] and state["link"] == await driver.status()
        assert state["adapter"] is None and state["connections"] is None and state["bonds"] is None
        with pytest.raises(NotImplementedError, match="a bridge"):
            await driver.identity()
