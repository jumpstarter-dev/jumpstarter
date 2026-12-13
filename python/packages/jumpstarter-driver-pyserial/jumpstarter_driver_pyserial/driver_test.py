import asyncio  # noqa: TID251
import contextlib
import errno
import os
import socket
import threading
import time
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import anyio
import pytest
import serial
from anyio import create_memory_object_stream
from anyio.abc import ObjectStream
from anyio.streams.memory import MemoryObjectSendStream
from anyio.streams.stapled import StapledObjectStream
from serial import PortNotOpenError, SerialException, SerialTimeoutException

from . import driver as driver_module
from .client import PySerialClient
from .driver import AsyncSerial, PySerial, open_serial_stream
from jumpstarter.common.utils import serve
from jumpstarter.streams import fanout as fanout_module
from jumpstarter.streams.fanout import ExclusiveStream, SourceReopening


def test_bare_pyserial():
    with serve(PySerial(url="loop://")) as client, client.stream() as stream:
        stream.send(b"hello")
        assert "hello".startswith(stream.receive().decode("utf-8"))


@pytest.mark.parametrize(
    "error_type", [SerialException, SerialTimeoutException, PortNotOpenError, ConnectionResetError, BrokenPipeError]
)
@pytest.mark.parametrize("cps", [None, 1000])
def test_async_serial_normalizes_write_disconnect(error_type, cps):
    writer = AsyncMock()
    error = error_type()
    writer.send.side_effect = error
    stream = AsyncSerial(reader=AsyncMock(), writer=writer, cps=cps)

    async def scenario():
        with pytest.raises(anyio.BrokenResourceError) as exc_info:
            await stream.send(b"input")
        assert exc_info.value.__cause__ is error
        writer.send.assert_awaited_once_with(b"i" if cps else b"input")

    anyio.run(scenario)


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOMEM, "writer registration failed"),
        TimeoutError("write timed out"),
        RuntimeError("unexpected failure"),
        ValueError("invalid input"),
        asyncio.CancelledError(),
    ],
)
def test_async_serial_preserves_other_write_errors(error):
    writer = AsyncMock()
    writer.send.side_effect = error
    stream = AsyncSerial(reader=AsyncMock(), writer=writer)

    async def scenario():
        with pytest.raises(type(error)) as exc_info:
            await stream.send(b"input")
        assert exc_info.value is error

    anyio.run(scenario)


def test_async_serial_forwards_successful_write():
    writer = AsyncMock()
    stream = AsyncSerial(reader=AsyncMock(), writer=writer)
    anyio.run(stream.send, b"input")
    writer.send.assert_awaited_once_with(b"input")



def test_second_exclusive_connect_surfaces_console_in_use():
    """A second exclusive stream should fail with a clean 'console in use' error."""
    with (
        serve(PySerial(url="loop://")) as client,
        client.stream() as _held,
        pytest.raises(Exception) as exc_info,
        client.stream() as stream,
    ):
        stream.receive()

    combined = []
    cause = exc_info.value
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        combined.append(str(cause))
        details = getattr(cause, "details", None)
        if callable(details):
            combined.append(str(details()))
        next_cause = cause.__cause__
        if next_cause is None and not getattr(cause, "__suppress_context__", False):
            next_cause = cause.__context__
        cause = next_cause
    text = "\n".join(combined)
    assert "Console in use" in text
    assert "Unexpected <class" not in text



def test_bare_open_pyserial():
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        stream = client.open_stream()
        stream.send(b"hello")
        assert "hello".startswith(stream.receive().decode("utf-8"))
        client.close()


def test_pexpect_open_pyserial_forget_close():
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)  # this is only necessary for the editor to recognize the client methods
        pexpect = client.open()
        pexpect.sendline("hello")
        assert pexpect.expect("hello") == 0


def test_pexpect_open_pyserial():
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        pexpect = client.open()
        pexpect.sendline("hello")
        assert pexpect.expect("hello") == 0
        client.close()


def test_pexpect_context_pyserial():
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        with client.pexpect() as pexpect:
            pexpect.sendline("hello")
            assert pexpect.expect("hello") == 0


def test_can_open_not_present():
    with serve(PySerial(url="/dev/doesNotExist", check_present=False)):
        # we only verify that the context manager does not raise an exception
        pass


def test_cps_throttling():
    """Test that CPS throttling is configured correctly."""
    cps = 5  # 5 characters per second
    test_data = b"hello"  # 5 characters

    with serve(PySerial(url="loop://", cps=cps)) as client, client.stream() as stream:
        # Just verify that the throttling doesn't break functionality
        # The actual timing test is done at the async level
        stream.send(test_data)

        # Verify data was sent correctly (receive character by character)
        received_data = b""
        for _ in range(len(test_data)):
            received_data += stream.receive()
        assert test_data == received_data


def test_no_cps_throttling():
    """Test that without CPS throttling, transmission is fast."""
    test_data = b"hello"

    with serve(PySerial(url="loop://")) as client, client.stream() as stream:
        start_time = time.perf_counter()
        stream.send(test_data)
        end_time = time.perf_counter()

        elapsed_time = end_time - start_time
        # Without throttling, should be fast; allow headroom for CI noise
        assert elapsed_time < 0.5, f"Expected fast transmission, got {elapsed_time}s"

        received = stream.receive()
        assert test_data.decode("utf-8").startswith(received.decode("utf-8"))


def test_cps_zero_disables_throttling():
    """Test that CPS=0 disables throttling."""
    test_data = b"hello"

    with serve(PySerial(url="loop://", cps=0)) as client, client.stream() as stream:
        start_time = time.perf_counter()
        stream.send(test_data)
        end_time = time.perf_counter()

        elapsed_time = end_time - start_time
        # With CPS=0, should be fast (no throttling) - allow headroom
        assert elapsed_time < 0.5, f"Expected fast transmission with cps=0, got {elapsed_time}s"

        received = stream.receive()
        assert test_data.decode("utf-8").startswith(received.decode("utf-8"))


def test_throttled_stream_async():
    """Test that cps throttling paces writes at the async level."""
    import anyio

    async def _test():
        cps = 5  # 5 characters per second
        test_data = b"hello world!"  # 12 characters
        expected_min_time = (len(test_data) - 1) / cps  # Should take at least 11/5 = 2.2 seconds

        # A loopback, as for loop://
        tx, rx = create_memory_object_stream[bytes](32)
        async with AsyncSerial(reader=rx, writer=tx, cps=cps) as throttled_stream:
            start_time = time.perf_counter()
            await throttled_stream.send(test_data)
            end_time = time.perf_counter()

            elapsed_time = end_time - start_time
            # Allow some overhead for CI environments but not excessive delay
            expected_max_time = expected_min_time * 1.5  # 50% overhead for CI slowness
            assert expected_min_time <= elapsed_time <= expected_max_time, (
                f"Expected {expected_min_time}s-{expected_max_time}s, got {elapsed_time}s"
            )

            # Verify data was sent correctly (character by character)
            received_data = b""
            for _ in range(len(test_data)):
                received_data += await throttled_stream.receive()
            assert test_data == received_data

    anyio.run(_test)


def test_cps_with_pexpect():
    """Test that CPS throttling works with pexpect interface."""
    cps = 10  # 10 characters per second

    with serve(PySerial(url="loop://", cps=cps)) as client:
        client = cast(PySerialClient, client)
        with client.pexpect() as pexpect:
            # Just verify that pexpect works with throttling enabled
            pexpect.sendline("test")
            assert pexpect.expect("test") == 0
            # We don't test timing here since pexpect has complex buffering


def test_disable_hupcl_applies_termios_flags(monkeypatch):
    calls = {}

    class FakeSerial:
        @staticmethod
        def fileno():
            return 42

    def fake_tcgetattr(fd):
        calls["fd_get"] = fd
        return [0, 0, 0x4000 | 0x0008, 0, 0, 0, []]

    def fake_tcsetattr(fd, when, attrs):
        calls["fd_set"] = fd
        calls["when"] = when
        calls["attrs"] = attrs

    monkeypatch.setattr(driver_module.os, "name", "posix")

    monkeypatch.setattr(
        driver_module,
        "termios",
        SimpleNamespace(HUPCL=0x4000, TCSANOW=0, tcgetattr=fake_tcgetattr, tcsetattr=fake_tcsetattr),
    )

    driver = PySerial(url="/dev/ttyUSB0", check_present=False, disable_hupcl=True)
    driver._maybe_disable_hupcl(FakeSerial())

    assert calls["fd_get"] == 42
    assert calls["fd_set"] == 42
    assert calls["when"] == 0
    assert calls["attrs"][2] & 0x4000 == 0


def _wait_reader_running(client: PySerialClient, running: bool, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while client.call("console_status")["reader_running"] != running:
        if time.monotonic() > deadline:
            raise AssertionError(f"reader_running never became {running}")
        time.sleep(0.05)


def _receive_until(stream, needle: bytes, timeout: float = 5.0) -> bytes:
    """Receive until needle shows up, skipping fan-out system messages."""
    data = b""
    deadline = time.monotonic() + timeout
    while needle not in data:
        if time.monotonic() > deadline:
            raise AssertionError(f"{needle!r} not received, got {data!r}")
        data += stream.receive()
    return data


def test_release_keeps_stream_attached_across_acquire():
    """release() closes the port but keeps clients attached; after acquire()
    the same stream carries data again (a pause, not EOF)."""
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        with client.stream() as stream:
            _wait_reader_running(client, True)

            client.release()
            _wait_reader_running(client, False)
            # The source stays closed while released (reader parked).
            time.sleep(0.3)
            assert client.call("console_status")["reader_running"] is False
            assert client.call("console_status")["total_clients"] == 1

            client.acquire()
            _wait_reader_running(client, True)

            stream.send(b"x")
            assert b"x" in _receive_until(stream, b"x")


def test_released_context_manager_reacquires_on_exit():
    """The released() context manager must re-acquire even on exceptions."""
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        with client.stream() as stream:
            _wait_reader_running(client, True)

            with client.released():
                _wait_reader_running(client, False)
            # Acquire should have run — the port reopens and data flows.
            _wait_reader_running(client, True)
            stream.send(b"x")
            _receive_until(stream, b"x")

            try:
                with client.released():
                    _wait_reader_running(client, False)
                    raise RuntimeError("boom")
            except RuntimeError:
                pass

            # Still re-acquired despite the exception.
            _wait_reader_running(client, True)
            stream.send(b"y")
            _receive_until(stream, b"y")


def _fds_open_on(path: str) -> list[str]:
    fds = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            if os.readlink(f"/proc/self/fd/{fd}") == path:
                fds.append(fd)
    return fds


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_release_closes_tty_before_returning():
    """release() must return only once the tty fd is closed: a flasher (e.g.
    esptool) started right after it must not share the port with our reader."""
    import pty

    master, slave = pty.openpty()
    path = os.ttyname(slave)
    os.close(slave)  # the driver opens the slave by path; master keeps it alive

    def wait_until(condition, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.01)

    try:
        # serve() runs the exporter in this process, so /proc/self/fd sees the
        # driver's fd. A real tty, not loop://: the test is about its fd.
        with serve(PySerial(url=path, check_present=False)) as client, client.stream():
            client = cast(PySerialClient, client)
            wait_until(lambda: _fds_open_on(path))

            client.release()
            assert _fds_open_on(path) == [], "tty still open after release() returned"
            # Stays closed while released (the reader is parked).
            time.sleep(0.5)
            assert _fds_open_on(path) == []

            client.acquire()
            wait_until(lambda: _fds_open_on(path))
    finally:
        os.close(master)


@pytest.mark.parametrize("drops_output", [True, False])
def test_release_closes_a_wedged_port_without_blocking_the_event_loop(monkeypatch, drops_output):
    """The kernel waits in tcdrain() and close() for output that a wedged port never sends,
    and a USB adapter does not even drop it on request. A flasher started after release()
    still finds the port closed, although a client's write was waiting for it."""
    monkeypatch.setattr(fanout_module, "_SOURCE_CLOSE_TIMEOUT", 0.1)
    loop_ran = []  # Whether the event loop could run during each wait in the kernel.

    async def scenario(path, opened):
        loop = asyncio.get_running_loop()

        class WedgedPort(serial.Serial):
            out_waiting = 1

            def reset_output_buffer(self):
                if drops_output:
                    self.out_waiting = 0

            def flush(self):
                if self.is_open and self.out_waiting:
                    ran = threading.Event()
                    loop.call_soon_threadsafe(ran.set)
                    loop_ran.append(ran.wait(5))

            def close(self):
                self.flush()
                super().close()

        monkeypatch.setattr(serial, "Serial", WedgedPort)
        driver = PySerial(url=path, check_present=False)
        with anyio.fail_after(5):
            async with driver.serving(), driver.connect() as console, anyio.create_task_group() as writes:
                writes.start_soon(console.send, bytes(1 << 20))  # Nobody reads it, so the PTY fills up.
                await anyio.wait_all_tasks_blocked()
                await driver.release()
                [port] = opened
                assert not port.is_open

    with _pty_serial(monkeypatch) as (_device, path, opened):
        anyio.run(scenario, path, opened)
    assert loop_ran == ([] if drops_output else [True])


def test_closing_a_port_first_sends_what_is_queued(monkeypatch):
    """The last thing typed before a console closes still goes out."""
    device, port = os.openpty()
    queued = [0, 5, 7]  # What each look finds, last first. A PTY on Linux never queues anything.
    monkeypatch.setattr(serial.Serial, "out_waiting", property(lambda _port: queued.pop()))
    dropped = []
    monkeypatch.setattr(serial.Serial, "reset_output_buffer", lambda port: dropped.append(port))

    async def scenario():
        async with open_serial_stream(os.ttyname(port), 115200):
            pass

    try:
        anyio.run(scenario)
    finally:
        os.close(device)
        os.close(port)
    assert not queued and not dropped


def test_closing_a_port_ends_the_writes_waiting_for_it():
    """One waits until the port takes more, the next for its turn to write."""
    device, port = os.openpty()

    async def write(stream):
        with pytest.raises(anyio.ClosedResourceError):
            await stream.send(bytes(1 << 20))  # Nobody reads it, so the PTY fills up.

    async def scenario():
        with anyio.fail_after(5):
            async with anyio.create_task_group() as writes:
                with anyio.move_on_after(1):  # macOS queues the output, and nobody reads it.
                    async with open_serial_stream(os.ttyname(port), 115200) as stream:
                        writes.start_soon(write, stream)
                        writes.start_soon(write, stream)
                        await anyio.wait_all_tasks_blocked()

    try:
        anyio.run(scenario)
    finally:
        os.close(device)
        os.close(port)


def test_a_write_never_overlaps_the_close(monkeypatch):
    """The port can turn writable just as the close starts."""
    device, port = os.openpty()
    order = []
    close = serial.Serial.close
    monkeypatch.setattr(serial.Serial, "write", lambda _port, data: order.append("write") or len(data))
    monkeypatch.setattr(serial.Serial, "close", lambda port: (order.append("close"), close(port)))

    async def scenario():
        async with open_serial_stream(os.ttyname(port), 115200) as stream, anyio.create_task_group() as closer:

            async def turn_writable_as_the_close_starts(_port):
                closer.start_soon(stream.aclose)
                await anyio.sleep(0.1)

            monkeypatch.setattr(driver_module, "wait_writable", turn_writable_as_the_close_starts)
            await stream.send(b"x")

    try:
        anyio.run(scenario)
    finally:
        os.close(device)
        os.close(port)
    assert order[:2] == ["write", "close"]


def test_closing_the_stream_before_leaving_its_block():
    """AsyncSerial closes its writer and its reader, which here are the same port."""
    device, port = os.openpty()
    opened = []

    async def scenario():
        async with open_serial_stream(os.ttyname(port), 115200, on_open=opened.append) as stream:
            await stream.aclose()
            assert not opened[0].is_open

    try:
        anyio.run(scenario)
    finally:
        os.close(device)
        os.close(port)


def test_port_behind_a_tcp_socket():
    """pyserial's socket:// port cannot tell how much output it has queued."""

    async def scenario():
        async with open_serial_stream(f"socket://127.0.0.1:{server.getsockname()[1]}", 115200) as stream:
            device, _ = server.accept()
            with device:
                device.settimeout(5)
                await stream.send(b"uname\n")
                assert device.recv(100) == b"uname\n"
                device.sendall(b"Linux\n")
                assert await stream.receive() == b"Linux\n"

    with socket.create_server(("127.0.0.1", 0)) as server:
        anyio.run(scenario)


def test_acquire_without_release_is_noop():
    """acquire() on an already-acquired port should not raise or block."""
    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        client.acquire()  # no-op
        # Stream still works.
        with client.stream() as stream:
            stream.send(b"hi")
            assert stream.receive().startswith(b"hi")


def test_disable_hupcl_noop_when_disabled(monkeypatch):
    called = {"tcgetattr": False}

    def fake_tcgetattr(_fd):
        called["tcgetattr"] = True
        return [0, 0, 0x4000, 0, 0, 0, []]

    monkeypatch.setattr(
        driver_module,
        "termios",
        SimpleNamespace(HUPCL=0x4000, TCSANOW=0, tcgetattr=fake_tcgetattr, tcsetattr=lambda *_: None),
    )

    driver = PySerial(url="/dev/ttyUSB0", check_present=False, disable_hupcl=False)
    driver._maybe_disable_hupcl(None)

    assert called["tcgetattr"] is False


def test_close_noop_when_no_stream():
    """close() should be safe to call when no stream is active."""
    with serve(PySerial(url="loop://")) as client:
        client.call("close")


@contextlib.contextmanager
def _pty_serial(monkeypatch):
    """A pseudo-terminal to use as a serial port; yields its device end, its path and every port opened on it."""
    device, port = os.openpty()
    opened = []

    def open_port(*args, **kwargs):
        opened.append(serial.serial_for_url(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(driver_module, "serial_for_url", open_port)
    try:
        yield device, os.ttyname(port), opened
    finally:
        os.close(device)
        os.close(port)


def test_last_detach_closes_port(monkeypatch):
    """The default lazy reader closes the port after the last detach, while the session still serves."""
    with _pty_serial(monkeypatch) as (device, path, opened):

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"test-data")
                await _read_until(stream, b"test-data")
            await _wait_for_console_status(client, total_clients=0, reader_running=False)
            [port] = opened
            with anyio.fail_after(5):
                while port.is_open:  # reader_running turns false before the port has closed.
                    await anyio.sleep(0.01)

        with serve(PySerial(url=path, check_present=False)) as client:
            client.portal.call(scenario, client)


def test_a_port_that_vanishes_while_it_is_configured_is_an_outage(monkeypatch):
    """pyserial then raises termios.error, which is no OSError. Clients stay attached all the same."""
    termios = pytest.importorskip("termios")
    configure = termios.tcsetattr
    failures = [termios.error(errno.EIO, "Input/output error")]

    def tcsetattr(*args):
        if failures:
            raise failures.pop()
        configure(*args)

    monkeypatch.setattr(termios, "tcsetattr", tcsetattr)
    with _pty_serial(monkeypatch) as (device, path, _opened):

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"back")
                await _read_until(stream, b"back")

        with serve(PySerial(url=path, check_present=False)) as client:
            client.portal.call(scenario, client)
    assert not failures


def test_always_on_keeps_port_open_until_session_ends(monkeypatch):
    """With always_on, neither a disconnect nor a console kick closes the port; ending the session does."""
    with _pty_serial(monkeypatch) as (device, path, opened):

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"first")
                await _read_until(stream, b"first")
            await _wait_for_console_status(client, total_clients=0)

            async with _console_client(client) as stream:
                os.write(device, b"second")
                await _read_until(stream, b"second")
                await client.call_async("close")
                [port] = opened
                assert port.is_open

        with serve(PySerial(url=path, check_present=False, always_on=True)) as client:
            client.portal.call(scenario, client)

        [port] = opened
        assert not port.is_open


class VanishingDevice:
    """Loopback serial source that disappears and returns, like a power-cycled USB serial."""

    def __init__(self):
        self.present = True
        self._tx: MemoryObjectSendStream[bytes] | None = None

    @contextlib.asynccontextmanager
    async def open(self) -> AsyncGenerator[ObjectStream[bytes]]:
        if not self.present:
            raise OSError("device not present")
        tx, rx = create_memory_object_stream[bytes](32)
        self._tx = tx
        async with StapledObjectStream(tx, rx) as stream:
            yield stream

    def unplug(self):
        assert self._tx is not None, "unplug() before the device was opened"
        self.present = False
        self._tx.close()  # reader sees EOF; reopen attempts fail until present again


async def _read_until(stream, marker: bytes, timeout: float = 5) -> bytes:
    seen = b""
    with anyio.fail_after(timeout):
        while marker not in seen:
            seen += await stream.receive()
    return seen


@contextlib.asynccontextmanager
async def _console_client(client, method: str = "connect"):
    """Attach to the console as a client that disconnects when it leaves.

    Leaving stream_async() only half-closes the RPC, and the exporter keeps the
    client attached until the RPC ends, so cancel it as closing the channel would.
    """
    async with client.stream_async(method) as stream:
        try:
            yield stream
        finally:
            stream.stream.context.cancel()


async def _wait_for_console_status(client, timeout: float = 5, **expected) -> None:
    """Wait until the exporter's console_status reports the expected values."""
    with anyio.fail_after(timeout):
        while True:
            status = await client.call_async("console_status")
            if all(status[key] == value for key, value in expected.items()):
                return
            await anyio.sleep(0.01)


@pytest.fixture
def processed_input(monkeypatch):
    """Observe exporter-side processing without adding acknowledgements to the wire."""
    events = {}
    original_send = ExclusiveStream.send

    async def send(stream, data):
        await original_send(stream, data)
        if event := events.get(data):
            event.set()

    def track(data):
        events[data] = anyio.Event()
        return events[data]

    monkeypatch.setattr(ExclusiveStream, "send", send)
    return track


@pytest.mark.parametrize(
    "type_while_gone",
    [False, True],
    ids=["idle", "typing"],
)
def test_console_stream_survives_device_power_cycle(type_while_gone, processed_input):
    """An attached console stays connected while the device vanishes and returns."""
    device = VanishingDevice()
    driver = PySerial(url="loop://")
    driver._fanout._source_factory = device.open

    async def scenario(client):
        async with client.stream_async(method="connect") as stream:
            await stream.send(b"before")
            await _read_until(stream, b"before")
            device.unplug()
            await _read_until(stream, b"[disconnected")
            if type_while_gone:
                processed = processed_input(b"x")
                await stream.send(b"x")
                # Wait for exporter-side processing before restoring the device.
                with anyio.fail_after(5):
                    await processed.wait()
            device.present = True
            await _read_until(stream, b"[reconnected]")
            await stream.send(b"after")
            await _read_until(stream, b"after")

    with serve(driver) as client:
        client.portal.call(scenario, client)


@pytest.mark.parametrize("error_type", [anyio.BrokenResourceError, anyio.ClosedResourceError])
@pytest.mark.parametrize("always_on", [False, True])
def test_write_failure_before_reader_disconnect_preserves_console(monkeypatch, processed_input, error_type, always_on):
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    fanout = driver._fanout

    @contextlib.asynccontextmanager
    async def factory():
        async with device.open() as source:
            original_send = source.send

            async def send(data):
                if data == b"racing input":
                    assert fanout._source is source
                    device.unplug()
                    raise error_type("source disconnected during write")
                await original_send(data)

            monkeypatch.setattr(source, "send", send)
            yield source

    fanout._source_factory = factory

    async def scenario(client):
        with anyio.fail_after(5):
            async with client.stream_async("connect") as stream:
                rpc = stream.stream.context
                holder = fanout._writer
                await stream.send(b"before")
                await _read_until(stream, b"before")

                processed = processed_input(b"racing input")
                await stream.send(b"racing input")
                await processed.wait()
                await _read_until(stream, b"[disconnected")
                assert not rpc.done()
                assert fanout._writer is holder

                device.present = True
                output = await _read_until(stream, b"[reconnected]")
                assert b"racing input" not in output
                await stream.send(b"after")
                assert await _read_until(stream, b"after") == b"after"
                assert not rpc.done()
                assert fanout._writer is holder

    with serve(driver) as client:
        client.portal.call(scenario, client)


@pytest.mark.parametrize("always_on", [False, True])
def test_offline_input_preserves_console_rpc_and_observer(always_on, processed_input):
    """An outage discards input, not the logical RPC, token, or observer."""
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    fanout = driver._fanout
    fanout._source_factory = device.open

    async def scenario(client):
        with anyio.fail_after(5):
            async with (
                client.stream_async("connect") as stream,
                client.stream_async("observe") as observer,
            ):
                rpc = stream.stream.context
                holder = fanout._writer
                for _outage in range(2):
                    await stream.send(b"before outage")
                    await _read_until(stream, b"before outage")
                    await _read_until(observer, b"before outage")
                    device.unplug()
                    await _read_until(stream, b"[disconnected")
                    assert fanout._source is None

                    processed = processed_input(b"offline keystrokes")
                    await stream.send(b"offline keystrokes")
                    # Wait for exporter-side processing before restoring the device.
                    await processed.wait()
                    assert not rpc.done()
                    assert fanout._writer is holder
                    assert isinstance(fanout._phase, SourceReopening)

                    device.present = True
                    output = await _read_until(stream, b"[reconnected]")
                    assert b"offline keystrokes" not in output
                    assert b"input discarded" not in output
                    observed = await _read_until(observer, b"[reconnected]")
                    assert b"input discarded" not in observed
                    await stream.send(b"after outage")
                    assert await _read_until(stream, b"after outage") == b"after outage"
                    assert await _read_until(observer, b"after outage") == b"after outage"
                    assert not rpc.done()
                    assert fanout._writer is holder

    with serve(driver) as client:
        client.portal.call(scenario, client)


@pytest.mark.parametrize("always_on", [False, True])
@pytest.mark.parametrize("termination", ["close", "revoke"])
def test_offline_console_still_terminates(always_on, termination, processed_input):
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    driver._fanout._source_factory = device.open

    async def scenario(client):
        with anyio.fail_after(5):
            async with client.stream_async("connect") as stream:
                device.unplug()
                await _read_until(stream, b"[disconnected")
                processed = processed_input(b"offline input")
                await stream.send(b"offline input")
                await processed.wait()

                if termination == "close":
                    await client.call_async("close")
                else:
                    await client.call_async("release_console")
                    await _read_until(stream, b"[write token revoked]")
                    await stream.send(b"revoked input")

                with pytest.raises((anyio.EndOfStream, anyio.BrokenResourceError)):
                    # Retry notifications may already be queued; only a stream
                    # error counts as termination, not an in-band message.
                    while True:
                        await stream.receive()

    with serve(driver) as client:
        client.portal.call(scenario, client)
