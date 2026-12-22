import asyncio  # noqa: TID251
import contextlib
import errno
import logging
import os
import time
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
import serial_asyncio
from anyio import create_memory_object_stream
from anyio.abc import ObjectStream
from anyio.streams.memory import MemoryObjectSendStream
from anyio.streams.stapled import StapledObjectStream
from serial import PortNotOpenError, SerialException, SerialTimeoutException

from . import driver as driver_module
from .client import PySerialClient
from .driver import AsyncSerial, PySerial, ThrottledStream
from jumpstarter.common.utils import serve
from jumpstarter.streams.fanout import ExclusiveStream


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


def test_serial_port_glob(tmp_path, monkeypatch):
    port = tmp_path / "usb-FTDI_A-if00-port0"
    port.touch()
    (tmp_path / "usb-FTDI_A-if01-port0").touch()
    open_port = MagicMock()
    monkeypatch.setattr(driver_module, "serial_for_url", open_port)
    monkeypatch.setattr(driver_module, "_SERIAL_BY_ID", str(tmp_path))

    driver = PySerial(url="usb-FTDI*-if00-port0")
    open_port.assert_called_once_with(str(port), baudrate=driver.baudrate)
    assert driver.url == str(port)


def test_serial_port_glob_requires_one_match(tmp_path):
    pattern = str(tmp_path / "ttyUSB*")
    with pytest.raises(SerialException, match="No serial port"):
        PySerial(url=pattern)

    (tmp_path / "ttyUSB1").touch()
    (tmp_path / "ttyUSB0").touch()
    with pytest.raises(ValueError, match="Multiple serial ports.*ttyUSB0.*ttyUSB1"):
        PySerial(url=pattern)


def test_serial_url_options_are_not_globs(monkeypatch):
    open_port = MagicMock()
    monkeypatch.setattr(driver_module, "serial_for_url", open_port)
    url = "socket://localhost:1234?logging=debug"
    driver = PySerial(url=url)
    open_port.assert_called_once_with(url, baudrate=driver.baudrate)


@pytest.mark.parametrize("signal", ["set_dtr", "set_rts"])
def test_control_signal_resolves_a_late_port(tmp_path, monkeypatch, signal):
    open_port = MagicMock()
    monkeypatch.setattr(driver_module, "serial_for_url", open_port)
    driver = PySerial(url=str(tmp_path / "ttyUSB*"), check_present=False)
    port = tmp_path / "ttyUSB0"
    port.touch()

    getattr(driver, signal)(True)
    open_port.assert_called_once_with(str(port), baudrate=driver.baudrate)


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
    """Test that ThrottledStream works correctly at the async level."""
    import anyio

    async def _test():
        cps = 5  # 5 characters per second
        test_data = b"hello world!"  # 12 characters
        expected_min_time = (len(test_data) - 1) / cps  # Should take at least 11/5 = 2.2 seconds

        # Create a memory stream for testing
        tx, rx = create_memory_object_stream[bytes](32)
        stapled_stream = StapledObjectStream(tx, rx)
        # Wrap it with throttling and ensure proper closure
        async with ThrottledStream(stream=stapled_stream, cps=cps) as throttled_stream:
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


def test_release_blocks_new_connect_until_acquire():
    """release() should make subsequent connect() block; acquire() releases."""
    import threading

    with serve(PySerial(url="loop://")) as client:
        client = cast(PySerialClient, client)
        client.release()

        opened = threading.Event()
        completed = threading.Event()

        def open_stream():
            with client.stream() as _stream:
                opened.set()
            completed.set()

        worker = threading.Thread(target=open_stream, daemon=True)
        worker.start()
        # While released, the stream call must block.
        assert not opened.wait(0.5)

        client.acquire()
        # After acquire, the stream must open promptly.
        assert opened.wait(5.0), "stream did not open after acquire()"
        assert completed.wait(5.0)
        worker.join(timeout=5.0)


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
    """Open the driver's serial port on a pseudo-terminal; yields its device end and every transport opened on it."""
    device, port = os.openpty()
    transports = []

    async def open_pty(**kwargs):
        reader, writer = await serial_asyncio.open_serial_connection(url=os.ttyname(port))
        writer.transport.close = MagicMock(wraps=writer.transport.close)
        transports.append(writer.transport)
        return reader, writer

    monkeypatch.setattr(driver_module, "open_serial_connection", open_pty)
    try:
        yield device, transports
    finally:
        os.close(device)
        os.close(port)


def test_last_detach_closes_transport(monkeypatch):
    """The default lazy reader releases the transport after the last detach, while the session still serves."""
    with _pty_serial(monkeypatch) as (device, transports):

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"test-data")
                await _read_until(stream, b"test-data")
            await _wait_for_console_status(client, total_clients=0, reader_running=False)
            [transport] = transports
            transport.close.assert_called_once_with()

        with serve(PySerial(url="/dev/ttyMOCK", check_present=False)) as client:
            client.portal.call(scenario, client)


def test_always_on_keeps_port_open_until_session_ends(monkeypatch):
    """With always_on, neither a disconnect nor a console kick closes the port; ending the session does."""
    with _pty_serial(monkeypatch) as (device, transports):

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"first")
                await _read_until(stream, b"first")
            await _wait_for_console_status(client, total_clients=0)

            async with _console_client(client) as stream:
                os.write(device, b"second")
                await _read_until(stream, b"second")
                await client.call_async("close")
                [transport] = transports
                transport.close.assert_not_called()

        with serve(PySerial(url="/dev/ttyMOCK", check_present=False, always_on=True)) as client:
            client.portal.call(scenario, client)

        [transport] = transports
        transport.close.assert_called_once_with()


def test_shutdown_closes_port_the_reader_still_holds(monkeypatch):
    """shutdown() closes the port itself and boots every client.

    A session stops the reader before it calls shutdown(), so call it while the
    session still serves: the reader holds the port open and a console is attached.
    """
    with _pty_serial(monkeypatch) as (device, transports):
        driver = PySerial(url="/dev/ttyMOCK", check_present=False, always_on=True)

        async def scenario(client):
            async with _console_client(client) as stream:
                os.write(device, b"hello")
                await _read_until(stream, b"hello")
                driver.shutdown()
                [transport] = transports
                transport.close.assert_called_once_with()
                status = await client.call_async("console_status")
                assert status["total_clients"] == 0
                assert not status["write_token_held"]
                assert not status["reader_running"]

        with serve(driver) as client:
            client.portal.call(scenario, client)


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
    driver._get_fanout()._source_factory = device.open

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
def test_write_failure_before_reader_disconnect_preserves_console(
    monkeypatch, processed_input, caplog, error_type, always_on
):
    caplog.set_level(logging.WARNING, logger="jumpstarter.streams.fanout")
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    fanout = driver._get_fanout()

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
                holder = fanout._write_token_holder
                await stream.send(b"before")
                await _read_until(stream, b"before")

                processed = processed_input(b"racing input")
                await stream.send(b"racing input")
                await processed.wait()
                await _read_until(stream, b"[disconnected")
                assert not rpc.done()
                assert fanout._write_token_holder == holder
                assert sum(
                    record.getMessage() == "Discarding input until source reconnects"
                    for record in caplog.records
                ) == 1

                device.present = True
                output = await _read_until(stream, b"[reconnected]")
                assert b"racing input" not in output
                await stream.send(b"after")
                assert await _read_until(stream, b"after") == b"after"
                assert not rpc.done()
                assert fanout._write_token_holder == holder

    with serve(driver) as client:
        client.portal.call(scenario, client)


@pytest.mark.parametrize("always_on", [False, True])
def test_offline_input_preserves_console_rpc_and_observer(always_on, processed_input, caplog):
    """An outage discards input, not the logical RPC, token, or observer."""
    caplog.set_level(logging.WARNING, logger="jumpstarter.streams.fanout")
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    fanout = driver._get_fanout()
    fanout._source_factory = device.open

    async def scenario(client):
        with anyio.fail_after(5):
            async with (
                client.stream_async("connect") as stream,
                client.stream_async("observe") as observer,
            ):
                rpc = stream.stream.context
                holder = fanout._write_token_holder
                reader = fanout._reader
                for outage in range(2):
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
                    assert sum(
                        record.getMessage() == "Discarding input until source reconnects"
                        for record in caplog.records
                    ) == outage + 1
                    assert not rpc.done()
                    assert fanout._write_token_holder == holder
                    assert fanout._reader is reader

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
                    assert fanout._write_token_holder == holder

    with serve(driver) as client:
        client.portal.call(scenario, client)


@pytest.mark.parametrize("always_on", [False, True])
@pytest.mark.parametrize("termination", ["close", "shutdown", "revoke"])
def test_offline_console_still_terminates(always_on, termination, processed_input):
    device = VanishingDevice()
    driver = PySerial(url="loop://", always_on=always_on)
    driver._get_fanout()._source_factory = device.open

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
                elif termination == "shutdown":
                    driver.shutdown()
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
