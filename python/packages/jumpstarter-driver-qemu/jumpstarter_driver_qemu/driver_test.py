import errno
import json
import logging
import os
import platform
import sys
import tarfile
import threading

# gRPC owns native asyncio tasks; AnyIO does not expose their cancellation request count.
from asyncio import current_task  # noqa: TID251
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    Event,
    create_task_group,
    fail_after,
    move_on_after,
    sleep,
    to_thread,
    wait_all_tasks_blocked,
)
from anyio.lowlevel import checkpoint
from click.testing import CliRunner
from jumpstarter_driver_composite.driver import Composite, Proxy
from jumpstarter_driver_pyserial.client import PySerialClient
from jumpstarter_driver_pyserial.console import Console
from jumpstarter_driver_pyserial.driver import PySerial
from pydantic import ValidationError
from qemu.qmp.protocol import Runstate
from serial import SerialException

from jumpstarter_driver_qemu.driver import Disk, Display, Qemu, QemuConsole, QemuFlasher, QemuPower, _QemuSerialStream

from jumpstarter.client.core import DriverError
from jumpstarter.common.oci import OciCredentials
from jumpstarter.common.utils import serve
from jumpstarter.streams.fanout import ExclusiveStream

# .github/workflows/python-tests.yaml downloads and caches the same image for CI,
# under FEDORA_CLOUD_VERSION too; Renovate bumps both together.
# renovate: datasource=custom.fedora-cloud-qcow2 depName=fedora-cloud-base-generic
FEDORA_CLOUD_VERSION = "45-1.4"


@pytest.fixture
def anyio_backend():
    """Use only asyncio backend for anyio tests."""
    return "asyncio"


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
        events[data] = Event()
        return events[data]

    monkeypatch.setattr(ExclusiveStream, "send", send)
    return track


@pytest.fixture
def qemu_qmp(monkeypatch):
    qmp = MagicMock()
    qmp.runstate = Runstate.RUNNING
    qmp.execute = AsyncMock()
    qmp.disconnect = AsyncMock()
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.QMPClient", lambda _name: qmp)
    return qmp


@pytest.fixture
def qemu_processes():
    return []


@pytest.fixture
def qemu_serial(monkeypatch, qemu_qmp, qemu_processes):
    """Exercise real serial PTYs without launching a VM or downloading an image."""
    driver = Qemu()
    power = driver.children["power"]
    console = driver.children["console"]
    assert isinstance(power, QemuPower)
    assert isinstance(console, QemuConsole)
    ptys = []

    def launch(*_args, **_kwargs):
        master, slave = os.openpty()
        os.set_blocking(master, False)
        ptys.append((master, slave))
        process = MagicMock()
        process.poll.return_value = None

        def terminate():
            os.close(master)
            os.close(slave)
            ptys.remove((master, slave))
            process.poll.return_value = 0

        process.terminate.side_effect = terminate
        process.kill.side_effect = terminate
        qemu_processes.append(process)
        return process

    async def execute(command):
        if command == "query-chardev":
            return [{"label": "serial0", "filename": f"pty:{os.ttyname(ptys[-1][1])}"}]
        return {}

    qemu_qmp.execute.side_effect = execute
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.Popen", launch)
    try:
        yield driver, power, console, ptys
    finally:
        for master, slave in ptys:
            os.close(master)
            os.close(slave)
        driver._tmp_dir.cleanup()


async def wait_serial_open(console):
    with fail_after(2):
        while console._transport is None:
            await sleep(0.01)


async def assert_pty_input(master, expected):
    received = b""
    with fail_after(2):
        while len(received) < len(expected):
            try:
                chunk = os.read(master, 1024)
                assert chunk, "PTY closed before receiving expected input"
                received += chunk
            except BlockingIOError:
                await sleep(0.01)
    assert received == expected


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["connect", "observe"])
@pytest.mark.parametrize("process_state", ["absent", "exited", "stopped"])
async def test_off_console_is_open_silent_and_does_not_touch_pty(qemu_serial, method, process_state):
    _driver, power, console, _ptys = qemu_serial
    if process_state != "absent":
        await power.on()
        if process_state == "stopped":
            await power.off()
        else:
            power._process.poll.return_value = 1
    with patch.object(PySerial, "_open_source") as physical_open, fail_after(2):
        async with console.serving(), getattr(console, method)() as stream:
            if method == "connect":
                await stream.send(b"discard while off")
            with move_on_after(0.15) as idle:
                await stream.receive()
                raise AssertionError("An unpowered serial line must stay silent")
            assert idle.cancelled_caught
            physical_open.assert_not_called()


@pytest.mark.anyio
async def test_console_does_not_open_stale_pty_during_startup(qemu_serial, monkeypatch):
    driver, power, console, _ptys = qemu_serial
    preparing = Event()
    finish_preparation = Event()
    opened = []
    original_open = PySerial._open_source
    Path(driver._pty).symlink_to("/dev/null")
    driver.validate_partition("root").touch()

    async def image_info(*_args, **_kwargs):
        preparing.set()
        await finish_preparation.wait()
        return SimpleNamespace(check_returncode=lambda: None, stdout=b'{"format": "raw", "virtual-size": 0}')

    @asynccontextmanager
    async def physical_open(self):
        opened.append(self.url)
        async with original_open(self) as stream:
            yield stream

    monkeypatch.setattr("jumpstarter_driver_qemu.driver.run_process", image_info)
    monkeypatch.setattr(PySerial, "_open_source", physical_open)
    startup_done = Event()

    async def start():
        await power.on()
        startup_done.set()

    with fail_after(2):
        async with console.serving(), create_task_group() as tasks:
            tasks.start_soon(start)
            await preparing.wait()
            async with console.connect() as stream:
                await stream.send(b"discard during startup")
                await wait_all_tasks_blocked()
                assert not opened
                finish_preparation.set()
                await startup_done.wait()
                await wait_serial_open(console)
                assert opened == [driver._pty]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stage,error",
    [
        ("open", RuntimeError("unexpected open failure")),
        ("open", PermissionError("denied")),
        ("open", BrokenResourceError()),
        ("open", EndOfStream()),
        ("read", RuntimeError("unexpected read failure")),
    ],
)
async def test_serial_failure_stays_visible(qemu_serial, stage, error):
    _driver, power, console, _ptys = qemu_serial
    await power.on()

    @asynccontextmanager
    async def factory():
        if stage == "open":
            raise error
        yield SimpleNamespace(receive=AsyncMock(side_effect=error))

    async with _QemuSerialStream(console=console, source_factory=factory) as stream:
        with fail_after(2), pytest.raises(type(error)) as exc_info:
            await stream.receive()
        assert exc_info.value is error
        power._process.wait.assert_not_called()
        await stream.send_eof()
    with pytest.raises(ClosedResourceError):
        await stream.send(b"closed")
    with pytest.raises(ClosedResourceError):
        await stream.receive()


@pytest.mark.anyio
@pytest.mark.parametrize("transition", ["power", "guest", "close"])
@pytest.mark.parametrize(
    "error",
    [SerialException("serial disconnected"), EndOfStream()],
)
async def test_serial_hangup_waits_quietly_for_power_change_or_close(qemu_serial, caplog, transition, error):
    _driver, power, console, _ptys = qemu_serial
    caplog.set_level(logging.WARNING, logger=power.logger.name)
    await power.on()
    process = power._process
    disconnected = Event()
    failed_source = SimpleNamespace(receive=AsyncMock(side_effect=error), send=AsyncMock())
    recovered_source = SimpleNamespace(receive=AsyncMock(return_value=b"recovered"), send=AsyncMock())
    opens = 0

    @asynccontextmanager
    async def factory():
        nonlocal opens
        opens += 1
        try:
            yield failed_source if opens == 1 else recovered_source
        finally:
            disconnected.set()

    finished = Event()
    received = []

    async def receive(stream):
        if transition == "close":
            with pytest.raises(ClosedResourceError):
                await stream.receive()
        else:
            received.append(await stream.receive())
        finished.set()

    with fail_after(3):
        async with _QemuSerialStream(console=console, source_factory=factory) as stream, create_task_group() as tasks:
            tasks.start_soon(receive, stream)
            await disconnected.wait()
            await sleep(0.05)
            assert not finished.is_set()
            assert opens == 1
            assert "Serial source disconnected" in caplog.text
            process.wait.assert_not_called()
            process.terminate.assert_not_called()
            process.kill.assert_not_called()
            await stream.send(b"discard after hangup")
            failed_source.send.assert_not_awaited()
            if transition == "close":
                await stream.aclose()
            else:
                if transition == "guest":
                    process.terminate()
                else:
                    await power.off()
                await power.on()
            await finished.wait()
            if transition != "close":
                assert received == [b"recovered"]
                assert opens == 2
                await stream.send(b"working input")
                recovered_source.send.assert_awaited_once_with(b"working input")


@pytest.mark.anyio
@pytest.mark.parametrize("finish_late", [False, True])
async def test_power_change_during_port_open_discards_stale_source(qemu_serial, finish_late):
    _driver, power, console, _ptys = qemu_serial
    await power.on()
    opening = Event()
    finish_open = Event()
    old_source = AsyncMock()
    old_source.receive.return_value = b"stale output"
    new_source = AsyncMock()
    new_source.receive.return_value = b"current output"
    attempts = 0

    @asynccontextmanager
    async def factory():
        nonlocal attempts
        attempts += 1
        source = old_source if attempts == 1 else new_source
        try:
            if attempts == 1:
                opening.set()
                with CancelScope(shield=finish_late):
                    await finish_open.wait()
            yield source
        finally:
            await source.aclose()

    received = []
    finished = Event()

    async def receive(stream):
        received.append(await stream.receive())
        finished.set()

    with fail_after(2):
        async with _QemuSerialStream(console=console, source_factory=factory) as stream, create_task_group() as tasks:
            tasks.start_soon(receive, stream)
            await opening.wait()
            await power.off()
            await power.on()
            finish_open.set()
            await finished.wait()
            assert received == [b"current output"]
            old_source.receive.assert_not_awaited()
            old_source.aclose.assert_awaited_once()
    new_source.aclose.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("hangup", [False, True])
async def test_power_on_notification_during_port_close_is_not_lost(qemu_serial, hangup):
    _driver, power, console, _ptys = qemu_serial
    await power.on()
    closing = Event()
    finish_close = Event()
    finished = Event()
    received = []
    opens = 0

    @asynccontextmanager
    async def factory():
        nonlocal opens
        opens += 1
        first = opens == 1
        try:
            read = AsyncMock(return_value=b"first" if first else b"current")
            if first and hangup:
                read.side_effect = [b"first", EndOfStream()]
            yield SimpleNamespace(receive=read)
        finally:
            if first:
                closing.set()
                await finish_close.wait()

    async def receive(stream):
        received.append(await stream.receive())
        finished.set()

    with fail_after(2):
        async with _QemuSerialStream(console=console, source_factory=factory) as stream, create_task_group() as tasks:
            assert await stream.receive() == b"first"
            if not hangup:
                await power.off()
            tasks.start_soon(receive, stream)
            await closing.wait()
            if hangup:
                await power.off()
            await power.on()
            finish_close.set()
            await finished.wait()
            assert received == [b"current"]


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["query-chardev", "cont", "disconnect"])
async def test_qmp_startup_timeout_releases_queued_power_off(qemu_serial, qemu_qmp, monkeypatch, phase):
    _driver, power, _console, ptys = qemu_serial
    pending = Event()
    started = Event()
    stopped = Event()
    original_execute = qemu_qmp.execute.side_effect

    async def pause():
        pending.set()
        await Event().wait()

    async def execute(command):
        if phase == command:
            await pause()
        return await original_execute(command)

    async def disconnect():
        if phase == "disconnect":
            await pause()

    qemu_qmp.execute.side_effect = execute
    qemu_qmp.disconnect.side_effect = disconnect
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.fail_after", lambda _timeout: fail_after(0.15))

    async def start():
        with pytest.raises(TimeoutError):
            await power.on()
        started.set()

    async def stop():
        await power.off()
        stopped.set()

    with fail_after(2):
        async with create_task_group() as tasks:
            tasks.start_soon(start)
            await pending.wait()
            tasks.start_soon(stop)
            await started.wait()
            await stopped.wait()
    assert not ptys


@pytest.mark.anyio
@pytest.mark.parametrize("returncode", [0, 1])
async def test_startup_reports_an_already_exited_vm(qemu_serial, qemu_qmp, returncode):
    _driver, power, _console, ptys = qemu_serial

    async def disconnect():
        power._process.terminate()
        power._process.poll.return_value = returncode

    qemu_qmp.disconnect.side_effect = disconnect
    with pytest.raises(RuntimeError, match=f"QEMU exited during startup.*{returncode}"):
        await power.on()
    assert not ptys


@pytest.mark.anyio
async def test_power_off_waits_for_startup(qemu_serial, qemu_qmp):
    _driver, power, _console, ptys = qemu_serial
    starting = Event()
    finish_start = Event()

    async def disconnect():
        starting.set()
        await finish_start.wait()

    qemu_qmp.disconnect.side_effect = disconnect
    startup_done = Event()
    stopped = Event()

    async def start():
        await power.on()
        startup_done.set()

    async def stop():
        await power.off()
        stopped.set()

    with fail_after(3):
        async with create_task_group() as tasks:
            tasks.start_soon(start)
            await starting.wait()
            tasks.start_soon(stop)
            await wait_all_tasks_blocked()
            assert not stopped.is_set()
            assert ptys
            finish_start.set()
            await startup_done.wait()
            await stopped.wait()
            assert not ptys


@pytest.mark.anyio
async def test_shutdown_interrupts_pending_read_without_blocking_loop(qemu_serial):
    _driver, power, console, _ptys = qemu_serial
    await power.on()
    process = power._process
    reading = Event()
    disconnected = Event()
    waiting = threading.Event()
    finish_wait = threading.Event()

    async def read():
        reading.set()
        await Event().wait()

    @asynccontextmanager
    async def factory():
        try:
            yield SimpleNamespace(receive=read)
        finally:
            disconnected.set()

    def wait(*_args, **_kwargs):
        waiting.set()
        assert finish_wait.wait(3), "process wait blocked the event loop"

    process.wait.side_effect = wait
    stopped = Event()

    async def stop():
        await power.off()
        stopped.set()

    with fail_after(2):
        async with _QemuSerialStream(console=console, source_factory=factory) as stream, create_task_group() as tasks:
            tasks.start_soon(stream.receive)
            try:
                await reading.wait()
                tasks.start_soon(stop)
                assert await to_thread.run_sync(waiting.wait, 1)
                await disconnected.wait()
                assert power._serial_process is None
                assert not stopped.is_set()
                finish_wait.set()
                await stopped.wait()
            finally:
                finish_wait.set()
                tasks.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize("powered_on", [False, True])
async def test_console_waits_for_notification_and_close_wakes_reader(qemu_serial, powered_on):
    _driver, power, console, _ptys = qemu_serial
    if powered_on:
        await power.on()
    reading = Event()

    async def read():
        reading.set()
        await Event().wait()

    @asynccontextmanager
    async def factory():
        assert powered_on, "An off console must not open a PTY"
        yield SimpleNamespace(receive=read)

    closed = Event()

    async def receive(stream):
        with pytest.raises(ClosedResourceError):
            await stream.receive()
        closed.set()

    with fail_after(2):
        async with _QemuSerialStream(console=console, source_factory=factory) as stream, create_task_group() as tasks:
            tasks.start_soon(receive, stream)
            if powered_on:
                await reading.wait()
            await wait_all_tasks_blocked()
            assert not closed.is_set()
            await stream.aclose()
            await closed.wait()


@pytest.mark.parametrize("process_state", ["absent", "exited"])
def test_power_off_recognizes_already_stopped_vm(
    qemu_serial, qemu_processes, tmp_path, monkeypatch, caplog, process_state
):
    driver, _power, _console, ptys = qemu_serial
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(driver, "cidata", lambda: TemporaryDirectory(dir=tmp_path))
    with serve(driver) as client:
        if process_state == "exited":
            client.power.on()
            assert len(list(tmp_path.iterdir())) == 1
            process = qemu_processes[-1]
            process.terminate()  # Simulate guest-initiated exit without changing driver state.
        client.power.off()

        assert "already powered off" in caplog.text
        assert not ptys
        assert not list(tmp_path.iterdir())
        if process_state == "exited":
            process.terminate.assert_called_once_with()
            process.wait.assert_not_called()
            process.kill.assert_not_called()
        else:
            assert not qemu_processes


@pytest.mark.parametrize("needs_kill", [False, True])
def test_power_off_stops_live_vm(qemu_serial, qemu_processes, tmp_path, monkeypatch, caplog, needs_kill):
    driver, _power, _console, ptys = qemu_serial
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(driver, "cidata", lambda: TemporaryDirectory(dir=tmp_path))
    with serve(driver) as client:
        client.power.on()
        assert len(list(tmp_path.iterdir())) == 1
        process = qemu_processes[-1]
        if needs_kill:
            process.terminate.side_effect = None
            process.wait.side_effect = TimeoutExpired("qemu", 5)
        client.power.off()

        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(5)
        assert process.kill.call_count == int(needs_kill)
        assert "already powered off" not in caplog.text
        assert not ptys
        assert not list(tmp_path.iterdir())

        client.power.off()
        assert "already powered off" in caplog.text
        process.terminate.assert_called_once_with()


@pytest.mark.anyio
@pytest.mark.parametrize("transition", ["power", "release", "reacquire"])
async def test_write_racing_with_serial_change_does_not_close_console(qemu_serial, transition):
    _driver, power, console, _ptys = qemu_serial
    await power.on()

    async def disconnect_on_write(_data):
        if transition == "power":
            await power.off()
        else:
            await console.release()
            if transition == "reacquire":
                await console.acquire()
                assert await stream.receive() == b"ready"
        raise BrokenResourceError

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace(receive=AsyncMock(return_value=b"ready"), send=disconnect_on_write)

    async with _QemuSerialStream(console=console, source_factory=factory) as stream:
        assert await stream.receive() == b"ready"
        await stream.send(b"typed at disconnect")


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [RuntimeError, PermissionError, EndOfStream])
async def test_live_vm_write_failure_stays_visible(qemu_serial, error_type):
    _driver, power, console, _ptys = qemu_serial
    await power.on()
    error = error_type("unexpected write failure")

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace(receive=AsyncMock(return_value=b"ready"), send=AsyncMock(side_effect=error))

    async with _QemuSerialStream(console=console, source_factory=factory) as stream:
        await stream.receive()
        with pytest.raises(error_type) as exc_info:
            await stream.send(b"input")
        assert exc_info.value is error


@pytest.mark.parametrize("shutdown", ["power", "guest"])
def test_client_stream_survives_offline_input_and_power_cycles(qemu_serial, processed_input, shutdown, caplog):
    driver, power, console, ptys = qemu_serial
    caplog.set_level(logging.WARNING)
    with serve(driver) as client:
        async def exercise():
            with fail_after(5):
                async with (
                    client.console.stream_async("connect") as stream,
                    client.console.stream_async("observe") as observer,
                ):
                    for _ in range(2):
                        processed = processed_input(b"discard while off")
                        await stream.send(b"discard while off")
                        await processed.wait()
                        await client.power.call_async("on")
                        await client.power.call_async("on")
                        assert len(ptys) == 1
                        await wait_serial_open(console)
                        master = ptys[-1][0]
                        os.write(master, b"boot\n")
                        assert await stream.receive() == b"boot\n"
                        assert await observer.receive() == b"boot\n"
                        await stream.send(b"working input")
                        await assert_pty_input(master, b"working input")  # Offline input must never be replayed.
                        if shutdown == "power":
                            await client.power.call_async("off")
                        else:
                            power._process.terminate()

        client.portal.call(exercise)
    assert "Source disconnected" not in caplog.text
    assert "already powered on" in caplog.text


@pytest.mark.parametrize("outcome", ["cancel", "error"])
def test_incomplete_startup_can_be_retried_on_the_same_console(qemu_serial, qemu_qmp, outcome):
    driver, _power, console, ptys = qemu_serial
    starting = Event()
    attempts = 0

    async def disconnect():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            starting.set()
            if outcome == "error":
                raise RuntimeError("startup failed")
            await Event().wait()

    qemu_qmp.disconnect.side_effect = disconnect

    async def wait_for_startup():
        with fail_after(2):
            await starting.wait()

    with (
        serve(driver) as client,
        client.portal.wrap_async_context_manager(client.console.stream_async("connect")) as writer,
        client.portal.wrap_async_context_manager(client.console.stream_async("observe")) as observer,
    ):
        startup = client.portal.start_task_soon(client.power.call_async, "on")
        client.portal.call(wait_for_startup)
        if outcome == "cancel":
            startup.cancel()
        else:
            with pytest.raises(DriverError, match="startup failed"):
                startup.result(timeout=2)

        async def recover():
            with fail_after(5):
                await client.power.call_async("on")
                await wait_serial_open(console)
                master = ptys[-1][0]
                os.write(master, b"recovered\n")
                assert await writer.receive() == b"recovered\n"
                assert await observer.receive() == b"recovered\n"
                await writer.send(b"working input")
                await assert_pty_input(master, b"working input")

        client.portal.call(recover)
        assert attempts == 2
        assert len(ptys) == 1


@pytest.mark.parametrize("operation", ["off", "rollback"])
def test_cancelled_stop_finishes_before_restart(qemu_serial, qemu_qmp, monkeypatch, operation):
    driver, power, _console, ptys = qemu_serial
    waiting = threading.Event()
    finish_wait = threading.Event()
    waited = threading.Event()
    handlers = {}
    stop_method = "off" if operation == "off" else "on"
    driver_call = power.DriverCall

    async def tracked_call(request, context):
        if request.method == stop_method:
            handlers.setdefault("stop", current_task())
        return await driver_call(request, context)

    def hold_stop():
        process = power._process
        terminate = process.terminate.side_effect
        process.terminate.side_effect = None

        def wait(_timeout):
            waiting.set()
            try:
                assert finish_wait.wait(3), "cancelled stop never finished"
                terminate()
                return 0
            finally:
                waited.set()

        process.wait.side_effect = wait

    async def fail_start():
        hold_stop()
        qemu_qmp.disconnect.side_effect = None
        raise RuntimeError("startup failed")

    monkeypatch.setattr(power, "DriverCall", tracked_call)
    with serve(driver) as client:
        if operation == "off":
            client.power.on()
            hold_stop()
        else:
            qemu_qmp.disconnect.side_effect = fail_start
        try:
            stopping = client.portal.start_task_soon(client.power.call_async, stop_method)
            assert waiting.wait(2)
            process = power._process
            stopping.cancel()
            restarting = client.portal.start_task_soon(client.power.call_async, "on")

            async def wait_for_server():
                with fail_after(2):
                    while not handlers["stop"].cancelling():
                        await checkpoint()
                    while power._power_lock.statistics().tasks_waiting != 1:
                        assert not restarting.done(), "restart escaped before reaching the held power lock"
                        await checkpoint()
                    await wait_all_tasks_blocked()
                assert power._power_lock.statistics().tasks_waiting == 1

            client.portal.call(wait_for_server)
            assert not restarting.done(), "restart escaped before the cancelled stop completed"
            finish_wait.set()
            restarting.result(timeout=3)
            assert power._process is not process
            assert len(ptys) == 1
        finally:
            finish_wait.set()
            assert waited.wait(3)


@pytest.mark.anyio
async def test_acquire_after_guest_exit_does_not_open_stale_pty(qemu_serial):
    _driver, power, console, ptys = qemu_serial
    await power.on()
    await console.release()
    finished = Event()
    received = []

    async def receive(stream):
        received.append(await stream.receive())
        finished.set()

    with fail_after(3):
        async with console._open_source() as stream, create_task_group() as tasks:
            tasks.start_soon(receive, stream)
            await wait_all_tasks_blocked()
            power._process.terminate()
            with patch(
                "jumpstarter_driver_pyserial.driver.open_serial_connection",
                side_effect=FileNotFoundError("guest PTY is gone"),
            ) as physical_open:
                await console.acquire()
                await wait_all_tasks_blocked()
                physical_open.assert_not_awaited()
                assert not finished.is_set()
            await stream.send(b"discard while off")
            await power.on()
            await wait_serial_open(console)
            master = ptys[-1][0]
            with pytest.raises(BlockingIOError):
                os.read(master, 1024)
            os.write(master, b"restarted\n")
            await finished.wait()
            assert received == [b"restarted\n"]


def test_rpc_console_release_preserves_writer_and_observer(qemu_serial, processed_input, caplog):
    driver, power, console, ptys = qemu_serial
    caplog.set_level(logging.WARNING)
    with serve(driver) as client:
        async def exercise():
            with fail_after(5):
                await client.power.call_async("on")
                process = power._process
                async with (
                    client.console.stream_async("connect") as writer,
                    client.console.stream_async("observe") as observer,
                ):
                    await wait_serial_open(console)
                    master = ptys[-1][0]
                    os.write(master, b"before release\n")
                    assert await writer.receive() == b"before release\n"
                    assert await observer.receive() == b"before release\n"
                    await client.console.call_async("acquire")
                    await writer.send(b"input after redundant acquire")
                    await assert_pty_input(master, b"input after redundant acquire")
                    old_transport = console._transport
                    await client.console.call_async("release")
                    processed = processed_input(b"discard while released")
                    await writer.send(b"discard while released")
                    await processed.wait()
                    await client.console.call_async("acquire")
                    while console._transport is old_transport:
                        await sleep(0.01)
                    await wait_serial_open(console)
                    os.write(master, b"after acquire\n")
                    assert await writer.receive() == b"after acquire\n"
                    assert await observer.receive() == b"after acquire\n"
                    await writer.send(b"input after acquire")
                    await assert_pty_input(master, b"input after acquire")
                    assert power._process is process

        client.portal.call(exercise)
    assert "Source disconnected" not in caplog.text


def test_console_close_kicks_clients_without_stopping_vm(qemu_serial):
    driver, _power, console, ptys = qemu_serial
    with serve(driver) as client:
        async def exercise():
            with fail_after(5):
                await client.power.call_async("on")
                async with (
                    client.console.stream_async("connect") as writer,
                    client.console.stream_async("observe") as observer,
                ):
                    await wait_serial_open(console)
                    master = ptys[-1][0]
                    os.write(master, b"before kick\n")
                    assert await writer.receive() == b"before kick\n"
                    assert await observer.receive() == b"before kick\n"
                    await client.console.call_async("close")
                    for stream in (writer, observer):
                        with pytest.raises((EndOfStream, BrokenResourceError)):
                            await stream.receive()
                async with client.console.stream_async("connect") as replacement:
                    await wait_serial_open(console)
                    await replacement.send(b"still running")
                    await assert_pty_input(master, b"still running")

        client.portal.call(exercise)
    assert not ptys


@pytest.mark.anyio
@pytest.mark.parametrize("powered_on", [False, True])
async def test_power_serving_cleanup_is_shielded(qemu_serial, caplog, powered_on):
    _driver, power, _console, ptys = qemu_serial
    caplog.set_level(logging.WARNING)
    with fail_after(2), CancelScope() as scope:
        async with power.serving():
            if powered_on:
                await power.on()
                assert ptys
            scope.cancel()
    assert not ptys
    assert "already powered off" not in caplog.text


@pytest.mark.parametrize("phase", ["preparation", "qmp"])
def test_session_end_stops_pending_startup(qemu_serial, qemu_qmp, monkeypatch, phase):
    driver, _power, _console, ptys = qemu_serial
    starting = Event()

    async def pause(*_args, **_kwargs):
        starting.set()
        await Event().wait()

    async def wait_for_startup():
        with fail_after(2):
            await starting.wait()

    if phase == "preparation":
        driver.validate_partition("root").touch()
        monkeypatch.setattr("jumpstarter_driver_qemu.driver.run_process", pause)
    else:
        qemu_qmp.disconnect.side_effect = pause

    with serve(driver) as client:
        startup = client.portal.start_task_soon(client.power.call_async, "on")
        client.portal.call(wait_for_startup)
        assert bool(ptys) == (phase == "qmp")
    assert startup.done()
    if not startup.cancelled():
        with pytest.raises(DriverError, match="CANCELLED"):
            startup.result()
    assert not ptys


def _drain_pty(ptys, stop_draining):
    # Closing the serial port runs tcdrain() on the event loop, which on macOS blocks until
    # the PTY master has read every forwarded hotkey prefix. Read from a separate thread,
    # since a reader on the event loop would be blocked too.
    while not ptys:
        if stop_draining.wait(0.01):
            return
    fd = os.dup(ptys[-1][0])
    try:
        # Poll until told to stop. An empty read (macOS) or EIO (Linux) only means no slave is
        # attached at the moment, not that the PTY is gone, so neither ends the drain.
        while not stop_draining.is_set():
            try:
                os.read(fd, 1024)
            except BlockingIOError:
                pass
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
            stop_draining.wait(0.01)
    finally:
        os.close(fd)


@pytest.mark.parametrize("route", ["nested", "reference"])
@pytest.mark.parametrize("observe", [False, True])
def test_cli_opens_off_console_with_hotkeys_and_references(qemu_serial, route, observe):
    driver, _power, _console, ptys = qemu_serial
    root = Composite(
        children={"qemu": driver, "power": Proxy(ref="qemu.power"), "console": Proxy(ref="qemu.console")}
    )
    stop_draining = threading.Event()
    drainer = threading.Thread(target=_drain_pty, args=(ptys, stop_draining), daemon=True)
    if not observe:
        drainer.start()
    try:
        _run_console_cli(root, ptys, route, observe)
    finally:
        stop_draining.set()
        if drainer.is_alive():
            drainer.join(timeout=5)


def _run_console_cli(root, ptys, route, observe):
    with serve(root) as client:
        def bounded_call(func, *args):
            future = client.portal.start_task_soon(func, *args)
            try:
                return future.result(timeout=5)
            except TimeoutError:
                future.cancel()
                raise

        qemu = client.children["qemu"]
        console_client = qemu.children["console"] if route == "nested" else client.children["console"]
        assert isinstance(console_client, PySerialClient)
        assert console_client.uuid == qemu.children["console"].uuid
        commands = ["qemu", "console", "console"] if route == "nested" else ["console", "console"]
        if observe:
            commands.append("--observe")
        read_fd, write_fd = os.pipe()
        with (
            os.fdopen(read_fd, "rb", buffering=0) as keyboard,
            os.fdopen(write_fd, "wb", buffering=0) as keys,
            patch.object(Console, "setraw", return_value=nullcontext()),
            patch.object(client.portal, "call", bounded_call),
        ):
            async def type_keys():
                with fail_after(5):
                    field = "observer_count" if observe else "write_token_held"
                    while not (await console_client.call_async("console_status"))[field]:
                        await sleep(0.01)
                    if not observe:
                        keys.write(b"\x1d" * 3)
                        while not ptys:
                            await sleep(0.01)
                    keys.write(b"\x02" * 3)

            typing = client.portal.start_task_soon(type_keys)
            try:
                result = CliRunner().invoke(client.cli(), commands, input=keyboard)
            finally:
                try:
                    typing.result(timeout=5)
                finally:
                    typing.cancel()
        assert result.exit_code == 0, result.exception
        assert len(ptys) == (0 if observe else 1)


@pytest.fixture(scope="session")
def ovmf(tmpdir_factory):
    tmp_path = tmpdir_factory.mktemp("ovmf")

    # renovate: datasource=github-releases depName=rust-osdev/ovmf-prebuilt
    ver = "edk2-stable202605-r1"
    url = f"https://github.com/rust-osdev/ovmf-prebuilt/releases/download/{ver}/{ver}-bin.tar.xz"

    with requests.get(url, stream=True) as r:
        r.raise_for_status()
        with (tmp_path / "ovmf.tar.xz").open("wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)

    with tarfile.open(tmp_path / "ovmf.tar.xz") as tf:
        tf.extractall(tmp_path, filter="data")

    yield tmp_path / f"{ver}-bin"


# Get native architecture
def get_native_arch_config():
    native_arch = platform.machine()
    if native_arch == "x86_64":
        return "x86_64", "x64"
    elif native_arch == "aarch64":
        return "aarch64", "aarch64"
    else:
        pytest.skip(f"Unsupported architecture: {native_arch}")  # ty: ignore[too-many-positional-arguments, invalid-argument-type]


@pytest.mark.xfail(
    platform.system() == "Darwin" and os.getenv("GITHUB_ACTIONS") == "true",
    reason="QEMU tests are flaky on macOS in GitHub CI",
)
def test_driver_qemu(tmp_path, ovmf):
    arch, ovmf_arch = get_native_arch_config()

    with serve(
        Qemu(
            arch=arch,
            default_partitions={
                "OVMF_CODE.fd": ovmf / ovmf_arch / "code.fd",
                "OVMF_VARS.fd": ovmf / ovmf_arch / "vars.fd",
            },
        )
    ) as qemu:
        hostname = qemu.hostname
        username = qemu.username
        password = qemu.password

        release = FEDORA_CLOUD_VERSION.split("-")[0]
        image = f"Fedora-Cloud-Base-Generic-{FEDORA_CLOUD_VERSION}.{arch}.qcow2"
        cached_image = Path(__file__).parent.parent / "images" / image

        if cached_image.exists():
            qemu.flasher.flash(cached_image.resolve())
        else:
            qemu.flasher.flash(
                f"https://download.fedoraproject.org/pub/fedora/linux/releases/{release}/Cloud/{arch}/images/{image}",
            )

        qemu.power.on()

        with qemu.novnc() as _:
            pass

        with qemu.console.pexpect() as p:
            p.logfile = sys.stdout.buffer
            p.expect_exact(f"{hostname} login:", timeout=600)
            p.sendline(username)
            p.expect_exact("Password:")
            p.sendline(password)
            p.expect_exact(f"[{username}@{hostname} ~]$")
            p.sendline("sudo setenforce 0")
            p.expect_exact(f"[{username}@{hostname} ~]$")

        with qemu.shell() as s:
            # The kernel build differs from image to image; its release and arch do not.
            assert s.run("uname -r").stdout.strip().endswith(f".fc{release}.{arch}")

        qemu.power.off()


@pytest.fixture
def resize_test():
    """Create a Qemu driver with a sparse root disk, cleanup after test."""
    driver = None

    def _create(disk_size, current_size_gb):
        nonlocal driver
        driver = Qemu(disk_size=disk_size)
        root = Path(driver._tmp_dir.name) / "root"
        root.write_bytes(b"")
        os.truncate(root, current_size_gb * 1024**3)
        return driver, current_size_gb * 1024**3

    yield _create

    if driver:
        driver._tmp_dir.cleanup()


def _mock_qemu_img_info(virtual_size):
    """Return a mock for run_process that simulates qemu-img info."""

    async def mock(cmd, **kwargs):
        result = AsyncMock()
        result.returncode = 0
        result.stdout = json.dumps({"format": "raw", "virtual-size": virtual_size}).encode()
        result.check_returncode = lambda: None
        return result

    return mock


@pytest.mark.anyio
async def test_resize_shrink_blocked(resize_test):
    """Shrinking disk should raise RuntimeError."""
    driver, current = resize_test("10G", 20)  # requested: 10G, current: 20G

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(current)),
        pytest.raises(RuntimeError, match="Shrinking disk is not supported"),
    ):
        await driver.children["power"].on()


@pytest.mark.anyio
async def test_resize_insufficient_space_blocked(resize_test):
    """Resize beyond available host space should raise RuntimeError."""
    driver, current = resize_test("100G", 10)  # requested: 100G, current: 10G

    mock_usage = SimpleNamespace(free=5 * 1024**3)  # only 5G free

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(current)),
        patch("jumpstarter_driver_qemu.driver.shutil.disk_usage", return_value=mock_usage),
        pytest.raises(RuntimeError, match="Not enough disk space"),
    ):
        await driver.children["power"].on()


@pytest.mark.anyio
async def test_resize_succeeds(resize_test):
    """Resize should call qemu-img resize with correct size."""
    driver, current = resize_test("20G", 10)  # requested: 20G, current: 10G
    mock_usage = SimpleNamespace(free=50 * 1024**3)

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(current)) as mock_run,
        patch("jumpstarter_driver_qemu.driver.shutil.disk_usage", return_value=mock_usage),
        patch("jumpstarter_driver_qemu.driver.Popen", side_effect=RuntimeError("mock popen")),
        pytest.raises(RuntimeError, match="mock popen"),
    ):
        await driver.children["power"].on()

    # Find the resize call and verify size argument
    resize_calls = [c for c in mock_run.call_args_list if "resize" in c.args[0]]
    assert resize_calls, "qemu-img resize should be called"
    resize_cmd = resize_calls[0].args[0]  # ['qemu-img', 'resize', path, size]
    assert resize_cmd[-1] == str(20 * 1024**3)


def _qemu_img(virtual_size, *, failing=()):
    """A run_process double that, like anyio's, raises on failure unless check=False."""

    async def run_process(cmd, *, check=True, **kwargs):
        returncode = 1 if any(subcommand in cmd for subcommand in failing) else 0
        stdout = b"" if returncode else json.dumps({"format": "raw", "virtual-size": virtual_size}).encode()
        stderr = b"qemu-img failed" if returncode else b""
        if check and returncode:
            raise CalledProcessError(returncode, cmd, stdout, stderr)
        return CompletedProcess(cmd, returncode, stdout, stderr)

    return run_process


@pytest.mark.anyio
async def test_failed_resize_reports_the_qemu_img_error(resize_test):
    driver, current = resize_test("20G", 10)

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_qemu_img(current, failing=("resize",))),
        patch("jumpstarter_driver_qemu.driver.shutil.disk_usage", return_value=SimpleNamespace(free=50 * 1024**3)),
        pytest.raises(RuntimeError, match="Failed to resize disk: qemu-img failed"),
    ):
        await driver.children["power"].on()


@pytest.mark.anyio
async def test_unreadable_image_info_falls_back_to_raw(cmdline_test):
    driver = cmdline_test()

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_qemu_img(0, failing=("info",))),
        patch("jumpstarter_driver_qemu.driver.Popen", side_effect=RuntimeError("mock popen")) as mock_popen,
        pytest.raises(RuntimeError, match="mock popen"),
    ):
        await driver.children["power"].on()

    assert mock_popen.called


@pytest.fixture
def cmdline_test():
    """Create a Qemu driver with a root disk, cleanup after test."""
    driver = None

    def _create(**kwargs):
        nonlocal driver
        driver = Qemu(**kwargs)
        root = Path(driver._tmp_dir.name) / "root"
        root.write_bytes(b"")
        return driver

    yield _create

    if driver:
        driver._tmp_dir.cleanup()


async def _captured_cmdline(driver):
    """Power on `driver`, aborting at Popen, and return the cmdline it was given."""
    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(0)),
        patch("jumpstarter_driver_qemu.driver.Popen", side_effect=RuntimeError("mock popen")) as mock_popen,
        pytest.raises(RuntimeError, match="mock popen"),
    ):
        await driver.children["power"].on()

    return mock_popen.call_args.args[0]


@pytest.mark.anyio
async def test_virtio_transport_defaults_to_pci(cmdline_test):
    """Default transport should keep the existing PCI-attached devices."""
    cmdline = await _captured_cmdline(cmdline_test())

    assert "virtio-net-pci,netdev=eth0" in cmdline
    assert "virtio-blk-pci,drive=rootfs,bootindex=1" in cmdline
    assert "virtio-blk-pci,drive=cidata" in cmdline


@pytest.mark.anyio
async def test_virtio_transport_mmio(cmdline_test):
    """mmio transport should switch network and disk devices, for firmware
    (e.g. u-boot booting an aboot image) that can't enumerate PCI early enough
    to see them."""
    # mmio images need >=4G (their DTB hardcodes it); see below.
    cmdline = await _captured_cmdline(cmdline_test(virtio_transport="mmio", mem="4G"))

    assert "virtio-net-device,netdev=eth0" in cmdline
    assert "virtio-blk-device,drive=rootfs,bootindex=1" in cmdline
    # No cidata disk in mmio mode: u-boot's aboot bootcmd probes a single virtio
    # device (devnum=0), and QEMU's reverse virtio-mmio ordering would otherwise
    # let the GPT-less cidata disk shadow the real boot disk. Matches air --aboot.
    assert not any("cidata" in str(arg) for arg in cmdline)
    assert "virtio-net-pci,netdev=eth0" not in cmdline
    assert "virtio-blk-pci,drive=rootfs,bootindex=1" not in cmdline


@pytest.mark.anyio
async def test_virtio_transport_mmio_requires_4g(cmdline_test):
    """mmio with a u-boot bios boots AIB aboot images whose DTB hardcodes a 4G memory
    layout, so too-little memory must fail loudly instead of silently failing to boot."""
    driver = cmdline_test(virtio_transport="mmio")  # default mem=512M
    driver.validate_partition("bios").write_bytes(b"")

    with patch("jumpstarter_driver_qemu.driver.Popen") as mock_popen, pytest.raises(RuntimeError, match="4G"):
        await driver.children["power"].on()

    mock_popen.assert_not_called()


@pytest.mark.anyio
async def test_mmio_without_that_firmware_has_no_memory_floor(cmdline_test, no_nesting):
    """mmio itself has no 4G limit: an x86 microvm or a machine booting its own kernel runs in less."""
    cmdline = await _captured_cmdline(cmdline_test(virtio_transport="mmio", machine="microvm", arch="x86_64"))
    assert _value(cmdline, "-m") == "512M"
    assert "virtio-blk-device,drive=rootfs,bootindex=1" in _devices(cmdline)


def test_set_disk_size_valid():
    """Valid size strings should be accepted."""
    driver = Qemu()
    driver.set_disk_size("20G")
    assert driver.disk_size == "20G"


def test_set_disk_size_invalid():
    """Invalid size strings should raise ValueError."""
    driver = Qemu()
    with pytest.raises(ValueError, match="Invalid size"):
        driver.set_disk_size("invalid")


def test_set_memory_size_valid():
    """Valid size strings should be accepted."""
    driver = Qemu()
    driver.set_memory_size("2G")
    assert driver.mem == "2G"


def test_set_memory_size_invalid():
    """Invalid size strings should raise ValueError."""
    driver = Qemu()
    with pytest.raises(ValueError, match="Invalid size"):
        driver.set_memory_size("invalid")


def test_disk_dir_uses_tmp_by_default():
    driver = Qemu()
    assert driver._disk_dir == driver._tmp_dir.name


def test_disk_dir_stays_with_shared_in_tests(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    driver = Qemu(launcher_socket=str(shared / "launcher.sock"))
    assert driver._disk_dir == str(shared)


def test_disk_dir_is_slash_disk_in_production_sidecar():
    driver = Qemu(launcher_socket="/shared/launcher.sock")
    assert driver._disk_dir == "/disk"


def test_console_wires_power_child():
    """The console gets the power child so its hotkey can power-cycle the VM."""
    driver = Qemu()
    assert driver.children["console"].children["power"] is driver.children["power"]


def test_cidata_uses_tmp_by_default():
    """Local mode keeps cloud-init vvfat content under a system temp dir."""
    driver = Qemu()
    cidata = driver.cidata()
    try:
        assert Path(cidata.name).exists()
        assert (Path(cidata.name) / "meta-data").is_file()
        assert (Path(cidata.name) / "user-data").is_file()
        assert not str(cidata.name).startswith("/shared")
    finally:
        cidata.cleanup()


def test_cidata_uses_shared_work_dir_with_launcher_socket(tmp_path):
    """Sidecar mode must place cidata on the shared volume so QEMU can read it."""
    shared = tmp_path / "shared"
    shared.mkdir()
    # Real _work_dir derives from the launcher socket parent directory.
    driver = Qemu(launcher_socket=str(shared / "launcher.sock"))
    cidata = driver.cidata()
    try:
        assert Path(cidata.name).is_relative_to(shared)
        assert (Path(cidata.name) / "meta-data").is_file()
        assert (Path(cidata.name) / "user-data").is_file()
    finally:
        cidata.cleanup()


# OCI Flash Tests


FAKE_FLS = """\
import json, os, sys, time
with open(os.environ["FAKE_FLS_RECORD"], "w") as record:
    json.dump(
        {
            "argv": sys.argv[1:],
            "pid": os.getpid(),
            "username": os.environ.get("FLS_REGISTRY_USERNAME"),
            "password": os.environ.get("FLS_REGISTRY_PASSWORD"),
        },
        record,
    )
if sys.argv[1:2] == ["extract"] and os.environ.get("FAKE_FLS_PARTITIONS"):
    out = sys.argv[3]
    index = {}
    for name, content in json.loads(os.environ["FAKE_FLS_PARTITIONS"]).items():
        with open(os.path.join(out, name + ".img"), "w") as f:
            f.write(content)
        index[name] = name + ".img"  # relative to the index, as fls writes it
    with open(os.path.join(out, "partitions.json"), "w") as f:
        json.dump(index, f)
for line in os.environ["FAKE_FLS_STDOUT"].splitlines():
    print(line, flush=True)
for line in os.environ["FAKE_FLS_STDERR"].splitlines():
    print(line, file=sys.stderr, flush=True)
time.sleep(float(os.environ["FAKE_FLS_SLEEP"]))
sys.exit(int(os.environ["FAKE_FLS_EXIT"]))
"""


@pytest.fixture
def fake_fls(tmp_path, monkeypatch):
    """Point the flasher at a fake fls that records how it was invoked."""
    fls = tmp_path / "fls"
    fls.write_text(f"#!{sys.executable}\n{FAKE_FLS}")
    fls.chmod(0o755)
    record = tmp_path / "fls.json"
    monkeypatch.setenv("FAKE_FLS_RECORD", str(record))
    get_fls_binary = MagicMock(return_value=str(fls))
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.get_fls_binary", get_fls_binary)

    def configure(*, stdout="", stderr="", exit_code=0, sleep=0):
        monkeypatch.setenv("FAKE_FLS_STDOUT", stdout)
        monkeypatch.setenv("FAKE_FLS_STDERR", stderr)
        monkeypatch.setenv("FAKE_FLS_EXIT", str(exit_code))
        monkeypatch.setenv("FAKE_FLS_SLEEP", str(sleep))

    configure()
    return SimpleNamespace(
        path=str(fls),
        configure=configure,
        get_fls_binary=get_fls_binary,
        invocation=lambda: json.loads(record.read_text()),
    )


def _assert_gone(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def _collect_flash_oci(flasher, *args, **kwargs):
    """Collect all output from flash_oci async generator."""
    results = []
    async for chunk in flasher.flash_oci(*args, **kwargs):
        results.append(chunk)
    return results


@pytest.mark.anyio
async def test_flash_oci_success(fake_fls):
    """flash_oci should invoke fls from-url with the correct arguments."""
    driver = Qemu()
    flasher = driver.children["flasher"]
    expected_target = str(Path(driver._tmp_dir.name) / "root")
    fake_fls.configure(stdout="Flashing complete")

    results = await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")

    assert results[-1] == ("", "", 0)
    assert fake_fls.invocation()["argv"][:3] == ["from-url", "oci://quay.io/org/image:tag", expected_target]


@pytest.mark.anyio
async def test_flash_oci_with_partition(fake_fls):
    """flash_oci should write to the correct partition path."""
    driver = Qemu()
    flasher = driver.children["flasher"]

    await _collect_flash_oci(flasher, "oci://quay.io/org/bios:v1", partition="bios")

    assert fake_fls.invocation()["argv"][2] == str(Path(driver._tmp_dir.name) / "bios")


@pytest.mark.anyio
async def test_flash_oci_with_credentials(fake_fls):
    """OCI credentials should be passed via env vars, not command args."""
    flasher = Qemu().children["flasher"]

    await _collect_flash_oci(
        flasher, "oci://quay.io/private/image:tag", oci_username="myuser", oci_password="mypass"
    )

    invocation = fake_fls.invocation()
    assert "myuser" not in invocation["argv"]
    assert "mypass" not in invocation["argv"]
    assert (invocation["username"], invocation["password"]) == ("myuser", "mypass")


@pytest.mark.anyio
async def test_flash_oci_no_credentials(fake_fls):
    """Without credentials, fls inherits the environment and sees no registry login."""
    flasher = Qemu().children["flasher"]
    env_clean = {k: v for k, v in os.environ.items() if k not in ("OCI_USERNAME", "OCI_PASSWORD")}

    with (
        patch.dict(os.environ, env_clean, clear=True),
        patch("jumpstarter.common.oci.read_auth_file_credentials", return_value=OciCredentials()),
    ):
        await _collect_flash_oci(flasher, "oci://quay.io/public/image:tag")

    invocation = fake_fls.invocation()
    assert (invocation["username"], invocation["password"]) == (None, None)


@pytest.mark.anyio
async def test_flash_oci_credentials_from_env(fake_fls):
    """flash_oci should read OCI_USERNAME/OCI_PASSWORD from env when not explicitly provided."""
    flasher = Qemu().children["flasher"]

    with patch.dict(os.environ, {"OCI_USERNAME": "envuser", "OCI_PASSWORD": "envpass"}):
        await _collect_flash_oci(flasher, "oci://quay.io/private/image:tag")

    invocation = fake_fls.invocation()
    assert (invocation["username"], invocation["password"]) == ("envuser", "envpass")


@pytest.mark.anyio
async def test_flash_oci_explicit_credentials_override_env(fake_fls):
    """Explicit credentials should take precedence over env vars."""
    flasher = Qemu().children["flasher"]

    with patch.dict(os.environ, {"OCI_USERNAME": "envuser", "OCI_PASSWORD": "envpass"}):
        await _collect_flash_oci(
            flasher,
            "oci://quay.io/private/image:tag",
            oci_username="explicit_user",
            oci_password="explicit_pass",
        )

    invocation = fake_fls.invocation()
    assert (invocation["username"], invocation["password"]) == ("explicit_user", "explicit_pass")


@pytest.mark.anyio
async def test_flash_oci_streams_output(fake_fls):
    """flash_oci should yield stdout and stderr lines as they arrive."""
    flasher = Qemu().children["flasher"]
    fake_fls.configure(stdout="downloading layer 1\ndownloading layer 2", stderr="progress: 50%\nprogress: 100%")

    results = await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")

    assert [r[0] for r in results if r[0]] == ["downloading layer 1\n", "downloading layer 2\n"]
    assert [r[1] for r in results if r[1]] == ["progress: 50%\n", "progress: 100%\n"]
    assert results[-1] == ("", "", 0)


@pytest.mark.anyio
async def test_flash_oci_rejects_non_oci_url():
    """URLs without oci:// prefix should be rejected."""
    driver = Qemu()
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(ValueError, match="OCI URL must start with oci://"):
        async for _ in flasher.flash_oci("docker://image:tag"):
            pass

    with pytest.raises(ValueError, match="OCI URL must start with oci://"):
        async for _ in flasher.flash_oci("quay.io/org/image:tag"):
            pass


@pytest.mark.anyio
async def test_flash_oci_partial_credentials_rejected():
    """Providing only username or only password should be rejected."""
    driver = Qemu()
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(ValueError, match="OCI authentication requires both"):
        async for _ in flasher.flash_oci("oci://image:tag", oci_username="user", oci_password=None):
            pass

    with pytest.raises(ValueError, match="OCI authentication requires both"):
        async for _ in flasher.flash_oci("oci://image:tag", oci_username=None, oci_password="pass"):
            pass


@pytest.mark.anyio
async def test_flash_oci_fls_failure(fake_fls):
    """Non-zero return code from fls should raise RuntimeError."""
    flasher = Qemu().children["flasher"]
    fake_fls.configure(exit_code=1)

    with pytest.raises(RuntimeError, match="fls flash failed"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")


@pytest.mark.anyio
async def test_flash_oci_fls_timeout(fake_fls):
    """Flash should kill fls and raise RuntimeError when the timeout is exceeded."""
    flasher = Qemu(flash_timeout=1).children["flasher"]
    fake_fls.configure(sleep=60)

    with fail_after(10), pytest.raises(RuntimeError, match="fls flash timed out"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")

    _assert_gone(fake_fls.invocation()["pid"])


@pytest.mark.anyio
async def test_flash_oci_process_cleanup_on_early_exit(fake_fls):
    """Abandoning the output early should stop fls."""
    flasher = Qemu().children["flasher"]
    fake_fls.configure(stdout="line1\nline2", sleep=60)
    gen = flasher._stream_subprocess([fake_fls.path, "from-url", "oci://img", "/tmp/root"], None)  # ty: ignore[missing-attribute]

    with fail_after(10):
        async for _ in gen:
            break
        await gen.aclose()

    _assert_gone(fake_fls.invocation()["pid"])


@pytest.mark.anyio
async def test_flash_oci_fls_not_found(fake_fls):
    """FileNotFoundError should raise RuntimeError with install hint."""
    flasher = Qemu().children["flasher"]
    fake_fls.get_fls_binary.return_value = "/nonexistent/fls"

    with pytest.raises(RuntimeError, match="fls command not found"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")


@pytest.mark.anyio
async def test_flash_oci_uses_fls_config(fake_fls):
    """flash_oci should pass fls config from parent Qemu driver."""
    flasher = Qemu(fls_version="0.2.0").children["flasher"]

    await _collect_flash_oci(flasher, "oci://quay.io/org/image:tag")

    fake_fls.get_fls_binary.assert_called_once_with(
        fls_version="0.2.0",
        fls_binary_url=None,
        allow_custom_binaries=False,
    )


@pytest.mark.anyio
async def test_flash_oci_invalid_partition():
    """Invalid partition names should raise ValueError."""
    driver = Qemu()
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(ValueError, match="invalid partition name"):
        async for _ in flasher.flash_oci("oci://image:tag", partition="nonexistent"):
            pass


# OCI Client Integration Tests


def test_flash_oci_via_flasher_client(fake_fls):
    """flasher.flash('oci://...') should route through flash_oci on the driver."""
    fake_fls.configure(stdout="done")

    with serve(Qemu()) as qemu:
        qemu.flasher.flash("oci://quay.io/org/image:tag")

    assert fake_fls.invocation()["argv"][:2] == ["from-url", "oci://quay.io/org/image:tag"]


def test_flash_oci_convenience_method(fake_fls):
    """qemu.flash_oci() should delegate to flasher.flash()."""
    with serve(Qemu()) as qemu:
        qemu.flash_oci("oci://quay.io/org/image:tag", partition="bios")

    argv = fake_fls.invocation()["argv"]
    assert argv[:2] == ["from-url", "oci://quay.io/org/image:tag"]
    assert Path(argv[2]).name == "bios"


@pytest.mark.anyio
async def test_flash_routes_oci_to_flash_oci():
    """Driver-side flash() should detect oci:// URLs and route to flash_oci."""
    driver = Qemu()
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    async def mock_generator(*args, **kwargs):
        yield "", "", 0

    mock = MagicMock(side_effect=mock_generator)

    with patch.object(flasher, "flash_oci", mock):
        await flasher.flash("oci://quay.io/org/image:tag", partition="root")

        mock.assert_called_once_with("oci://quay.io/org/image:tag", "root")


class _ExtendedPower(QemuPower):
    """A subclass's power child: adds to the command line and records what it saw after boot."""

    seen: ClassVar[list[bool]] = []

    async def _build_cmdline(self) -> list[str]:
        return [*await super()._build_cmdline(), "-device", "virtio-rng-pci"]

    async def _post_boot(self) -> None:
        # The console must already be live, so a slow post-boot step can be watched on it.
        self.seen.append(self._serial_process is not None)


class _ExtendedFlasher(QemuFlasher):
    pass


class _ExtendedQemu(Qemu):
    power_class = _ExtendedPower
    flasher_class = _ExtendedFlasher


@pytest.fixture
def booting(monkeypatch, qemu_qmp):
    """Let power-on run to completion against a fake QEMU process."""

    async def execute(command):
        if command == "query-chardev":
            return [{"label": "serial0", "filename": "pty:/dev/null"}]
        return {}

    qemu_qmp.execute.side_effect = execute
    process = MagicMock()
    process.poll.return_value = None

    def stopped(*_args):
        process.poll.return_value = 0

    process.terminate.side_effect = stopped
    process.popen = MagicMock(return_value=process)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.Popen", process.popen)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.run_process", _mock_qemu_img_info(0))
    return process


def _power(driver: Qemu) -> QemuPower:
    power = driver.children["power"]
    assert isinstance(power, QemuPower)
    return power


def test_power_class_selects_the_power_child_and_the_console_follows():
    driver = _ExtendedQemu()
    try:
        power = driver.children["power"]
        assert type(power) is _ExtendedPower
        console = driver.children["console"]
        assert isinstance(console, QemuConsole)
        assert console.power is power
        assert type(driver.children["flasher"]) is _ExtendedFlasher
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.anyio
async def test_subclass_extends_the_cmdline(cmdline_test):
    base = await _captured_cmdline(cmdline_test())
    driver = _ExtendedQemu()
    (Path(driver._tmp_dir.name) / "root").write_bytes(b"")
    try:
        extended = await _captured_cmdline(driver)
    finally:
        driver._tmp_dir.cleanup()

    assert extended[-2:] == ["-device", "virtio-rng-pci"]
    assert "virtio-rng-pci" not in base


@pytest.mark.anyio
async def test_post_boot_runs_after_the_console_is_ready(booting):
    _ExtendedPower.seen = []
    driver = _ExtendedQemu()
    try:
        await _power(driver).on()
        assert _ExtendedPower.seen == [True]
        await _power(driver).off()
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.anyio
async def test_post_boot_failure_fails_power_on_and_stops_the_vm(booting, monkeypatch):
    driver = Qemu()
    power = _power(driver)

    async def fail():
        raise RuntimeError("guest setup failed")

    monkeypatch.setattr(power, "_post_boot", fail)
    try:
        with pytest.raises(RuntimeError, match="guest setup failed"):
            await power.on()
        booting.terminate.assert_called_once()
        assert power._process is None
        assert power._serial_process is None
    finally:
        driver._tmp_dir.cleanup()


# --- Configuration: everything below is reachable from an exporter config's YAML ---------------------


def _from_yaml(config: str) -> Qemu:
    from jumpstarter.config.exporter import ExporterConfigV1Alpha1DriverInstance

    driver = ExporterConfigV1Alpha1DriverInstance.from_str(config).instantiate()
    assert isinstance(driver, Qemu)
    return driver


async def _cmdline_and_runs(driver: Qemu) -> tuple[list[str], list[list[str]]]:
    """Power on `driver`, aborting at Popen; the cmdline, and every run_process argv on the way."""
    runs: list[list[str]] = []
    info = _mock_qemu_img_info(0)

    async def run(cmd, **kwargs):
        runs.append(cmd)
        return await info(cmd, **kwargs)

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=run),
        patch("jumpstarter_driver_qemu.driver.Popen", side_effect=RuntimeError("mock popen")) as mock_popen,
        pytest.raises(RuntimeError, match="mock popen"),
    ):
        await _power(driver).on()
    return mock_popen.call_args.args[0], runs


def _devices(cmdline: list[str]) -> list[str]:
    return [cmdline[i + 1] for i, arg in enumerate(cmdline) if arg == "-device"]


def _value(cmdline: list[str], flag: str) -> str:
    return cmdline[cmdline.index(flag) + 1]


def _has(cmdline: list[str], flag: str, value: str) -> bool:
    return any(cmdline[i : i + 2] == [flag, value] for i in range(len(cmdline) - 1))


def booting_cmdline(process) -> list[str]:
    return process.popen.call_args.args[0]


@pytest.fixture
def no_nesting(monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._nested_virt", lambda: False)


@pytest.mark.anyio
async def test_a_full_machine_from_yaml(tmp_path, no_nesting, monkeypatch):
    """A non-trivial machine, entirely from YAML: direct kernel boot, persistent named disks, GL,
    MSI-X off, a second NIC on its own backend, audio, and a raw argument."""
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._render_node", lambda: "/dev/dri/renderD128")
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.platform.system", lambda: "Linux")
    storage = tmp_path / "disks"
    driver = _from_yaml(f"""
type: jumpstarter_driver_qemu.driver.Qemu
config:
  arch: aarch64
  qemu: /opt/qemu/bin/qemu-system-aarch64
  accel: kvm
  machine: virt,gic-version=3,highmem=on
  msix: off  # unquoted: YAML reads it as false, which must still mean off
  smp: 4
  mem: 6G
  storage_dir: {storage}
  append: root=/dev/vda rw console=ttyAMA0 video=Virtual-1:1280x800
  cloud_init: false
  disks:
    data: {{size: 8G}}
    log: {{size: 4G, serial: log0}}
  display: {{gl: auto, xres: 1280, yres: 800, vnc_share: force-shared}}
  backends:
    - {{kind: netdev, type: socket, id: lan, mcast: "230.0.0.1:1234"}}
    - {{kind: audiodev, type: pa, id: snd0, out.frequency: 48000}}
  devices:
    - {{driver: virtio-net-pci, netdev: lan, mac: "52:54:00:12:34:57"}}
    - intel-hda
    - hda-micro,audiodev=snd0
  extra_args: [-rtc, base=utc]
""")
    (storage / "root").write_bytes(b"")
    (storage / "kernel").write_bytes(b"")

    cmdline, runs = await _cmdline_and_runs(driver)

    assert cmdline[0] == "/opt/qemu/bin/qemu-system-aarch64"
    assert _value(cmdline, "-accel") == "kvm"
    assert _value(cmdline, "-cpu") == "host"
    assert _value(cmdline, "-machine") == "virt,gic-version=3,highmem=on"
    assert _value(cmdline, "-display") == "egl-headless,rendernode=/dev/dri/renderD128"
    assert "-nographic" not in cmdline and "none" not in cmdline[3:5]
    assert _value(cmdline, "-vnc").endswith(",share=force-shared")
    assert _value(cmdline, "-kernel") == str(storage / "kernel")
    assert _value(cmdline, "-append") == "root=/dev/vda rw console=ttyAMA0 video=Virtual-1:1280x800"
    assert not any("cidata" in arg for arg in cmdline)
    assert _has(cmdline, "-netdev", "socket,id=lan,mcast=230.0.0.1:1234")
    assert _has(cmdline, "-audiodev", "pa,id=snd0,out.frequency=48000")
    assert cmdline[-2:] == ["-rtc", "base=utc"]

    # Blank disks are created, in the storage directory, at their size.
    creates = [r for r in runs if r[:2] == ["qemu-img", "create"]]
    assert creates == [
        ["qemu-img", "create", "-f", "qcow2", str(storage / "data"), str(8 * 1024**3)],
        ["qemu-img", "create", "-f", "qcow2", str(storage / "log"), str(4 * 1024**3)],
    ]

    devices = _devices(cmdline)
    # Root, then the named disks in order: vda, vdb, vdc.
    blk = [d for d in devices if d.startswith("virtio-blk-pci")]
    assert blk == [
        "virtio-blk-pci,drive=rootfs,bootindex=1,vectors=0",
        "virtio-blk-pci,drive=disk-data,vectors=0",
        "virtio-blk-pci,drive=disk-log,serial=log0,vectors=0",
    ]
    assert "virtio-gpu-gl-pci,xres=1280,yres=800,vectors=0" in devices
    # msix reaches the configured devices too, and leaves non-virtio ones alone.
    assert "virtio-net-pci,netdev=lan,mac=52:54:00:12:34:57,vectors=0" in devices
    assert "intel-hda" in devices
    assert "hda-micro,audiodev=snd0" in devices


@pytest.mark.anyio
async def test_defaults_are_unchanged(cmdline_test, no_nesting):
    cmdline = await _captured_cmdline(cmdline_test())

    assert cmdline[2] == "-S"  # started paused, continued once the console is attached
    assert cmdline[3:5] == ["-display", "none"]  # headless, without telling the firmware there is no display
    assert "-nographic" not in cmdline
    assert "virtio-gpu-pci" in cmdline
    assert not any("vectors=" in arg for arg in cmdline)
    assert "-kernel" not in cmdline
    assert any("cidata" in arg for arg in cmdline)
    assert _value(cmdline, "-vnc").startswith("unix:") and "share=" not in _value(cmdline, "-vnc")


def test_macos_arm64_is_aarch64(monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.platform.machine", lambda: "arm64")
    driver = Qemu()
    try:
        assert driver.arch == "aarch64"
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.parametrize(
    ("system", "kvm", "arch", "expected"),
    [
        ("Linux", True, "native", "kvm"),
        ("Linux", False, "native", "tcg"),
        ("Darwin", False, "native", "hvf"),
        ("Linux", True, "foreign", "tcg"),
        ("Darwin", False, "foreign", "tcg"),
    ],
)
def test_auto_accel(monkeypatch, system, kvm, arch, expected):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.platform.system", lambda: system)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._kvm_available", lambda: kvm)
    from jumpstarter_driver_qemu.driver import _host_arch

    native = _host_arch()
    driver = Qemu(arch=native if arch == "native" else ("x86_64" if native == "aarch64" else "aarch64"))
    try:
        assert driver._resolved_accel() == expected
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("msix", "nested", "vectors"),
    [("auto", True, True), ("auto", False, False), ("on", True, False), ("off", False, True)],
)
async def test_msix_reaches_every_virtio_pci_device(cmdline_test, monkeypatch, msix, nested, vectors):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._nested_virt", lambda: nested)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._vsock_available", lambda: True)
    # aarch64 explicitly: msix: auto applies to aarch64 guests only, and the default arch is the host's.
    driver = cmdline_test(
        arch="aarch64", accel="kvm", msix=msix, devices=["virtio-rng-pci", "virtio-serial-pci,vectors=2", "e1000"]
    )

    devices = _devices(await _captured_cmdline(driver))

    virtio = [d for d in devices if d.split(",")[0] not in ("e1000", "virtio-serial-pci")]
    assert virtio and all(d.endswith(",vectors=0") == vectors for d in virtio)
    assert any(d.startswith("vhost-vsock-pci") for d in virtio)
    assert "e1000" in devices  # not virtio
    assert "virtio-serial-pci,vectors=2" in devices  # an explicit vectors wins


@pytest.mark.anyio
async def test_msix_auto_is_off_only_under_kvm(cmdline_test, monkeypatch):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._nested_virt", lambda: True)
    cmdline = await _captured_cmdline(cmdline_test(accel="tcg"))
    assert not any("vectors=" in arg for arg in cmdline)
    assert _value(cmdline, "-accel") == "tcg"


@pytest.mark.anyio
async def test_mmio_devices_never_get_vectors(cmdline_test, no_nesting):
    cmdline = await _captured_cmdline(cmdline_test(virtio_transport="mmio", mem="4G", msix="off"))
    assert "virtio-blk-device,drive=rootfs,bootindex=1" in _devices(cmdline)
    assert "virtio-net-device,netdev=eth0" in _devices(cmdline)


@pytest.mark.anyio
async def test_direct_kernel_boot_with_initrd_and_dtb(cmdline_test, no_nesting):
    driver = cmdline_test(append="console=ttyAMA0")
    for name in ("kernel", "initrd", "dtb"):
        driver.validate_partition(name).write_bytes(b"")

    cmdline = await _captured_cmdline(driver)

    for flag, name in (("-kernel", "kernel"), ("-initrd", "initrd"), ("-dtb", "dtb")):
        assert _value(cmdline, flag) == str(driver.validate_partition(name))
    assert _value(cmdline, "-append") == "console=ttyAMA0"


@pytest.mark.anyio
async def test_kernel_from_default_partitions(cmdline_test, tmp_path, no_nesting):
    kernel = tmp_path / "Image"
    kernel.write_bytes(b"")
    cmdline = await _captured_cmdline(cmdline_test(default_partitions={"kernel": str(kernel)}))
    assert _value(cmdline, "-kernel") == str(kernel)


@pytest.mark.anyio
async def test_append_without_a_kernel_fails(cmdline_test):
    with pytest.raises(RuntimeError, match="no kernel"):
        await cmdline_test(append="console=ttyAMA0").children["power"].on()


@pytest.mark.anyio
async def test_disk_without_image_or_size_fails(cmdline_test):
    with pytest.raises(RuntimeError, match="flash it, or give it a size"):
        await cmdline_test(disks={"data": {}}).children["power"].on()


@pytest.mark.anyio
async def test_existing_disk_is_used_as_it_is(cmdline_test, no_nesting):
    driver = cmdline_test(
        disks={
            "scratch": {"format": "raw", "interface": "nvme", "readonly": True, "options": {"logical_block_size": 4096}}
        }
    )
    driver.validate_partition("scratch").write_bytes(b"")

    cmdline, runs = await _cmdline_and_runs(driver)

    assert not any(r[:2] == ["qemu-img", "create"] for r in runs)
    path = driver.validate_partition("scratch")
    assert f"driver=raw,node-name=disk-scratch,file.driver=file,file.filename={path},read-only=on" in cmdline
    assert "nvme,drive=disk-scratch,logical_block_size=4096" in _devices(cmdline)


def test_named_disks_are_flasher_partitions(tmp_path):
    driver = Qemu(storage_dir=str(tmp_path), disks={"data": Disk(size="1G")})
    assert driver.validate_partition("data") == tmp_path / "data"
    assert driver.validate_partition("root") == tmp_path / "root"
    with pytest.raises(ValueError, match="invalid partition"):
        driver.validate_partition("other")


@pytest.mark.parametrize("name", ["root", "kernel", "../escape", ""])
def test_disk_names_are_checked(name):
    with pytest.raises(ValueError, match="invalid disk name"):
        Qemu(disks={name: Disk(size="1G")})


def test_unknown_keys_are_refused():
    with pytest.raises(ValidationError):
        Qemu(disks={"data": {"capacity": "1G"}})  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        Qemu(display={"resolution": "1280x800"})  # ty: ignore[invalid-argument-type]


def test_storage_dir_and_launcher_socket_conflict(tmp_path):
    with pytest.raises(ValueError, match="storage_dir"):
        Qemu(storage_dir=str(tmp_path), launcher_socket="/shared/launcher.sock")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("display", "system", "node", "gpu", "args"),
    [
        ({"gl": "on"}, "Linux", None, "virtio-gpu-gl-pci", ["-display", "egl-headless"]),
        ({"gl": "auto"}, "Linux", None, "virtio-gpu-pci", ["-display", "none"]),
        ({"gl": "auto"}, "Darwin", "/dev/dri/renderD128", "virtio-gpu-pci", ["-display", "none"]),
        ({"gl": "auto", "_gles": True}, "Darwin", None, "virtio-gpu-gl-pci", ["-display", "egl-headless,gl=es"]),
        ({"gl": "auto", "_gles": True}, "Linux", None, "virtio-gpu-pci", ["-display", "none"]),
        ({"gl": "es"}, "Linux", "/dev/dri/renderD128", "virtio-gpu-gl-pci",
         ["-display", "egl-headless,gl=es,rendernode=/dev/dri/renderD128"]),
        ({"gl": "on", "rendernode": "/dev/dri/renderD129"}, "Linux", None, "virtio-gpu-gl-pci",
         ["-display", "egl-headless,rendernode=/dev/dri/renderD129"]),
        ({"device": "ramfb"}, "Linux", None, "ramfb", ["-display", "none"]),
    ],
)
async def test_display(cmdline_test, monkeypatch, no_nesting, display, system, node, gpu, args):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.platform.system", lambda: system)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._render_node", lambda: node)
    display = dict(display)
    gles = display.pop("_gles", False)
    probed = []

    async def headless_gles(command):
        probed.append(command)
        return gles

    monkeypatch.setattr("jumpstarter_driver_qemu.driver._headless_gles", headless_gles)

    cmdline = await _captured_cmdline(cmdline_test(display=display))

    assert gpu in _devices(cmdline)
    assert cmdline[3 : 3 + len(args)] == args
    # only "auto" on macOS asks the QEMU
    assert bool(probed) == (display.get("gl") == "auto" and system == "Darwin")


@pytest.mark.anyio
async def test_headless_gles_is_probed_by_starting_qemu(tmp_path, monkeypatch):
    """A greeting on QMP means the display initialised; an exit means it did not. Asked once per command."""
    from jumpstarter_driver_qemu import driver as module

    monkeypatch.setattr(module, "_HEADLESS_GLES", {})
    works, fails = tmp_path / "works", tmp_path / "fails"
    works.write_text('#!/bin/sh\necho \'{"QMP": {}}\'\nread a\necho \'{"return": {}}\'\nread b\n'
                     'echo \'{"return": {"status": "prelaunch"}}\'\nexec sleep 30\n')
    # a greeting is not enough: QEMU greets before its displays are up, and one that fails exits after it
    fails.write_text("#!/bin/sh\necho '{\"QMP\": {}}'\necho 'egl: not available on this platform' >&2\nexit 1\n")
    for script in (works, fails):
        script.chmod(0o755)

    assert await module._headless_gles([str(works)]) is True
    assert await module._headless_gles([str(fails)]) is False
    assert await module._headless_gles(["/nonexistent/qemu"]) is False
    works.unlink()  # a cached answer: the binary is not started again
    assert await module._headless_gles([str(works)]) is True


def test_env_is_given_to_qemu():
    from jumpstarter.common.exceptions import ConfigurationError

    driver = Qemu(env={"DYLD_FALLBACK_LIBRARY_PATH": "/opt/qemu/lib", "ANGLE_DEFAULT_PLATFORM": "metal"})
    assert driver._env_prefix() == [
        "env", "DYLD_FALLBACK_LIBRARY_PATH=/opt/qemu/lib", "ANGLE_DEFAULT_PLATFORM=metal",
    ]
    assert Qemu()._env_prefix() == []
    with pytest.raises((ValueError, ConfigurationError)):
        Qemu(env={"A": ["not", "a", "string"]})  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_no_gpu(cmdline_test, no_nesting):
    devices = _devices(await _captured_cmdline(cmdline_test(display={"device": "none"})))
    assert not any("gpu" in d or d == "ramfb" for d in devices)


def test_option_values_are_escaped():
    from jumpstarter_driver_qemu.driver import Backend, Device

    assert Device(driver="x", flag=True, off=False, path="/a,b").spec() == "x,flag=on,off=off,path=/a,,b"
    assert Backend(kind="chardev", type="socket", id="c", path="/tmp/s", server=True).args() == [
        "-chardev",
        "socket,id=c,path=/tmp/s,server=on",
    ]


# --- Subclassing: for what YAML cannot say ----------------------------------------------------------


@pytest.mark.anyio
async def test_a_subclass_from_yaml_extends_both_seams(booting):
    """A subclass is named by its type in YAML like any driver, takes the same config, and can add
    to the command line and act after every boot."""
    _ExtendedPower.seen = []
    driver = _from_yaml(f"""
type: {__name__}._ExtendedQemu
config:
  devices: [virtio-balloon-pci]
""")
    try:
        assert type(driver) is _ExtendedQemu
        await _power(driver).on()
        cmdline = booting_cmdline(booting)
        assert "virtio-balloon-pci" in _devices(cmdline)
        assert cmdline[-2:] == ["-device", "virtio-rng-pci"]
        assert _ExtendedPower.seen == [True]
        await _power(driver).off()
    finally:
        driver._tmp_dir.cleanup()


def test_typos_in_scalar_choices_are_refused():
    with pytest.raises(ValidationError):
        Qemu(accel="kmv")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        Qemu(msix="sometimes")  # ty: ignore[invalid-argument-type]


def test_yaml_booleans_mean_on_and_off():
    driver = _from_yaml("""
type: jumpstarter_driver_qemu.driver.Qemu
config: {msix: on, display: {gl: off}}
""")
    try:
        assert driver.msix == "on"
        assert driver.display.gl == "off"
    finally:
        driver._tmp_dir.cleanup()


# --- Multi-partition OCI images -------------------------------------------------------------------


def _partitions_image(monkeypatch, partitions: dict[str, str]):
    """Make the fake fls's `extract` produce these partitions, by name and content."""
    monkeypatch.setenv("FAKE_FLS_PARTITIONS", json.dumps(partitions))


@pytest.mark.anyio
async def test_a_multi_partition_image_flashes_every_partition(fake_fls, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"root": "disk", "kernel": "kernel", "dtb": "dtb", "data": "data"})
    driver = Qemu(storage_dir=str(tmp_path / "disks"), oci_layout="partitions", disks={"data": Disk(size="1G")})
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    results = await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")

    argv = fake_fls.invocation()["argv"]
    assert argv[:2] == ["extract", "oci://quay.io/org/machine:1"]
    staging = Path(argv[2])
    assert staging.parent == tmp_path / "disks", "staged beside the disks, so placing them is a rename"
    assert not staging.exists(), "the staging directory is removed"
    for name, content in {"root": "disk", "kernel": "kernel", "dtb": "dtb", "data": "data"}.items():
        assert driver.validate_partition(name).read_text() == content
    assert results[-1] == ("", "", 0)
    assert "kernel -> kernel\n" in [r[0] for r in results]


@pytest.mark.anyio
async def test_partition_map_renames_and_leaves_out(fake_fls, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"rootfs": "disk", "kernel": "kernel", "vbmeta": "vbmeta"})
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions", partition_map={"rootfs": "root", "vbmeta": None})
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")

    assert (tmp_path / "root").read_text() == "disk"
    assert (tmp_path / "kernel").read_text() == "kernel"
    assert not any(p.name.startswith("vbmeta") for p in tmp_path.iterdir())


@pytest.mark.anyio
async def test_an_unknown_partition_flashes_nothing(fake_fls, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"root": "new disk", "kernel": "kernel", "boot_a": "boot"})
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    (tmp_path / "root").write_text("old disk")
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(RuntimeError, match="boot_a.*Nothing was flashed"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")

    assert (tmp_path / "root").read_text() == "old disk"
    assert not (tmp_path / "kernel").exists()
    assert not any(p.name.startswith(".oci-") for p in tmp_path.iterdir())


@pytest.mark.anyio
async def test_a_named_partition_still_flashes_just_that_one(fake_fls, tmp_path):
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1", partition="kernel")

    assert fake_fls.invocation()["argv"] == ["from-url", "oci://quay.io/org/machine:1", str(tmp_path / "kernel")]


@pytest.mark.anyio
async def test_the_default_layout_is_unchanged(fake_fls, tmp_path):
    driver = Qemu(storage_dir=str(tmp_path))
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    await _collect_flash_oci(flasher, "oci://quay.io/org/image:1")

    assert fake_fls.invocation()["argv"] == ["from-url", "oci://quay.io/org/image:1", str(tmp_path / "root")]


def test_multi_partition_flashing_from_yaml(tmp_path):
    driver = _from_yaml(f"""
type: jumpstarter_driver_qemu.driver.Qemu
config:
  storage_dir: {tmp_path}
  oci_layout: partitions
  partition_map: {{rootfs: root, vbmeta: null}}
""")
    assert driver.oci_layout == "partitions"
    assert driver.partition_map == {"rootfs": "root", "vbmeta": None}
    with pytest.raises(ValidationError):
        Qemu(oci_layout="everything")  # ty: ignore[invalid-argument-type]


# --- Review fixes -----------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_client_that_stops_reading_cannot_leave_a_half_flashed_machine(fake_fls, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"root": "new disk", "kernel": "new kernel", "dtb": "new dtb"})
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    stream = flasher.flash_oci("oci://quay.io/org/machine:1")
    async for stdout, _stderr, _code in stream:
        if "->" in stdout:
            break  # the first partition reported, then the client goes away
    await stream.aclose()

    for name, content in {"root": "new disk", "kernel": "new kernel", "dtb": "new dtb"}.items():
        assert (tmp_path / name).read_text() == content


@pytest.mark.anyio
async def test_boot_partitions_the_image_lacks_do_not_survive_it(fake_fls, monkeypatch, tmp_path):
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions", disks={"data": Disk(size="1G")})
    for name in ("kernel", "initrd", "dtb", "data"):
        (tmp_path / name).write_text(f"old {name}")
    _partitions_image(monkeypatch, {"root": "new disk", "kernel": "new kernel"})
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    results = await _collect_flash_oci(flasher, "oci://quay.io/org/machine:2")

    assert (tmp_path / "kernel").read_text() == "new kernel"
    assert not (tmp_path / "initrd").exists(), "the old initrd would boot with the new kernel"
    assert not (tmp_path / "dtb").exists()
    assert (tmp_path / "data").read_text() == "old data", "disks hold data: kept"
    assert "removed initrd, which the image does not carry\n" in [r[0] for r in results]


@pytest.mark.anyio
async def test_flashing_stops_a_running_machine_and_leaves_it_off(fake_fls, booting, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"root": "disk", "kernel": "kernel"})
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    (tmp_path / "root").write_text("old disk")
    power = _power(driver)
    await power.on()
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    results = await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")

    booting.terminate.assert_called_once()
    assert power._process is None
    assert (tmp_path / "root").read_text() == "disk"
    assert any(stdout.startswith("powered off") for stdout, _stderr, _code in results)


@pytest.mark.anyio
async def test_staging_left_by_a_killed_exporter_is_swept(fake_fls, monkeypatch, tmp_path):
    (tmp_path / ".oci-leftover").mkdir()
    (tmp_path / ".oci-leftover" / "root.img").write_text("half a disk")
    _partitions_image(monkeypatch, {"root": "disk"})
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")

    assert not any(p.name.startswith(".oci-") for p in tmp_path.iterdir())


@pytest.mark.anyio
async def test_two_partitions_cannot_map_to_one(fake_fls, monkeypatch, tmp_path):
    _partitions_image(monkeypatch, {"rootfs": "a", "system": "b"})
    driver = Qemu(
        storage_dir=str(tmp_path), oci_layout="partitions", partition_map={"rootfs": "root", "system": "root"}
    )
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(RuntimeError, match="map to root"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")
    assert not (tmp_path / "root").exists()


@pytest.mark.anyio
async def test_an_fls_without_extract_says_so(fake_fls, tmp_path):
    fake_fls.configure(stderr="error: unrecognized subcommand 'extract'", exit_code=2)
    driver = Qemu(storage_dir=str(tmp_path), oci_layout="partitions")
    flasher = driver.children["flasher"]
    assert isinstance(flasher, QemuFlasher)

    with pytest.raises(RuntimeError, match="needs an fls with the `extract` command"):
        await _collect_flash_oci(flasher, "oci://quay.io/org/machine:1")


@pytest.mark.parametrize(("arch", "expected"), [("aarch64", "off"), ("x86_64", "on")])
def test_msix_auto_is_off_only_for_nested_arm64(monkeypatch, arch, expected):
    """The hang msix works around is the nested arm64 case; x86 cloud VMs nest too, and keep MSI-X."""
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._nested_virt", lambda: True)
    driver = Qemu(arch=arch, accel="kvm")
    try:
        assert driver._msix_off() == (expected == "off")
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.parametrize(("cpu", "expected"), [(None, "hvf"), ("host", "hvf"), ("cortex-a57", "tcg")])
def test_a_configured_cpu_model_keeps_tcg_on_macos(monkeypatch, cpu, expected):
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.platform.system", lambda: "Darwin")
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._kvm_available", lambda: False)
    from jumpstarter_driver_qemu.driver import _host_arch

    driver = Qemu(arch=_host_arch(), cpu=cpu)
    try:
        assert driver._resolved_accel() == expected
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.parametrize("device", ["virtio-vga", "virtio-vga-gl", "virtio-gpu-gl-pci", "vhost-user-fs-pci"])
def test_msix_reaches_virtio_pci_devices_without_pci_in_the_name(device):
    driver = Qemu(msix="off")
    try:
        assert driver._device(device) == ["-device", f"{device},vectors=0"]
    finally:
        driver._tmp_dir.cleanup()


@pytest.mark.parametrize("name", ["vnc", "qmp", "pty", "serial.sock", "OVMF_VARS.fd"])
def test_disks_cannot_shadow_the_drivers_own_files(name):
    with pytest.raises(ValueError, match="invalid disk name"):
        Qemu(disks={name: Disk(size="1G")})


@pytest.mark.parametrize(
    "config",
    [
        {"extra_args": "-device foo"},
        {"virtio_transport": "MMIO"},
        {"smp": "many"},
        {"smp": 0},
        {"arch": 64},
        {"flash_timeout": -1},
    ],
)
def test_every_field_is_validated(config):
    with pytest.raises(ValidationError):
        Qemu(**config)


def test_validated_fields_are_normalised():
    driver = Qemu(cloud_init="false", mem=4096, arch="arm64")  # ty: ignore[invalid-argument-type]
    try:
        assert driver.cloud_init is False
        assert driver.mem == "4096"
        assert driver.arch == "aarch64"
    finally:
        driver._tmp_dir.cleanup()


def test_the_drivers_netdev_id_is_reserved():
    with pytest.raises(ValueError, match="eth0"):
        Qemu(backends=[{"kind": "netdev", "type": "socket", "id": "eth0"}])  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_commas_in_disk_paths_are_escaped(cmdline_test, no_nesting, tmp_path):
    storage = tmp_path / "a,b"
    driver = Qemu(storage_dir=str(storage), disks={"data": Disk(size="1G")})
    (storage / "root").write_bytes(b"")

    cmdline, _runs = await _cmdline_and_runs(driver)

    assert f"file.filename={storage}/root".replace(",", ",,") in " ".join(cmdline)
    assert f"file.filename={storage}/data".replace(",", ",,") in " ".join(cmdline)


@pytest.mark.anyio
async def test_sidecar_probes_the_gpu_and_hands_disks_over_where_qemu_runs(tmp_path, no_nesting):
    shared = tmp_path / "shared"
    shared.mkdir()
    driver = Qemu(
        launcher_socket=str(shared / "launcher.sock"), display=Display(gl="auto"), disks={"data": Disk(size="1G")}
    )
    (shared / "root").write_bytes(b"")
    runs: list[list[str]] = []

    async def run(cmd, **kwargs):
        runs.append(cmd)
        result = MagicMock()
        result.returncode = 0
        result.stdout = b"/dev/dri/renderD128\n" if "sh" in cmd else json.dumps({"format": "raw"}).encode()
        result.stderr = b""
        result.check_returncode = lambda: None
        return result

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=run),
        patch("jumpstarter_driver_qemu.driver.platform.system", lambda: "Darwin"),  # the exporter's own platform
    ):
        cmdline = await _power(driver)._build_cmdline()

    exec_prefix = [str(shared / "jumpstarter-exec"), "exec", "--socket", str(shared / "launcher.sock"), "--"]
    probes = [r for r in runs if r[len(exec_prefix):][:1] == ["sh"]]
    assert probes and all(r[: len(exec_prefix)] == exec_prefix for r in probes), "probed in the runtime container"
    assert cmdline[3:5] == ["-display", "egl-headless,rendernode=/dev/dri/renderD128"]
    chowns = [r[len(exec_prefix):] for r in runs if "chown" in r]
    assert chowns == [["chown", f"{os.getuid()}:{os.getgid()}", str(shared / "data")]]


# --- Machines without virtio: guests and firmware that cannot use virtio devices --------------------


@pytest.mark.anyio
async def test_a_machine_without_virtio_from_yaml(tmp_path, no_nesting):
    """A machine whose firmware and guest have no virtio drivers, the shape of an older PowerPC machine:
    root disk on IDE, the user-mode network on the machine's own NIC, std VGA."""
    driver = _from_yaml(f"""
type: jumpstarter_driver_qemu.driver.Qemu
config:
  arch: ppc
  machine: mac99,via=pmu
  smp: 1
  storage_dir: {tmp_path}
  cloud_init: false
  root_interface: ide-hd
  nic: sungem
  hostfwd: {{ssh: {{hostport: 2222, guestport: 22}}}}
  display: {{device: VGA}}
""")
    (tmp_path / "root").write_bytes(b"")

    cmdline, _runs = await _cmdline_and_runs(driver)

    assert cmdline[0] == "qemu-system-ppc"
    assert "-cpu" not in cmdline and "-accel" not in cmdline  # TCG, the machine's own CPU
    devices = _devices(cmdline)
    assert "ide-hd,drive=rootfs,bootindex=1" in devices
    assert "sungem,netdev=eth0" in devices
    assert _has(cmdline, "-netdev", "user,id=eth0,hostfwd=tcp:127.0.0.1:2222-:22")
    assert "VGA" in devices
    assert not any(d.startswith("virtio") for d in devices)


@pytest.mark.anyio
async def test_nic_none_has_no_user_network(cmdline_test, no_nesting):
    cmdline = await _captured_cmdline(cmdline_test(nic="none"))
    assert "-netdev" not in cmdline
    assert not any(d.startswith("virtio-net") for d in _devices(cmdline))


def test_nic_none_refuses_hostfwd():
    with pytest.raises(ValueError, match="nic: none"):
        Qemu(nic="none", hostfwd={"ssh": {"hostport": 2222, "guestport": 22}})  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_a_qemu_that_exits_at_startup_is_reported_at_once(cmdline_test, qemu_qmp, monkeypatch):
    """QEMU refusing its command line used to surface as a QMP timeout ten seconds later."""
    from qemu.qmp.protocol import ConnectError

    qemu_qmp.runstate = Runstate.IDLE
    qemu_qmp.connect = AsyncMock(side_effect=ConnectError("no socket", OSError()))
    process = MagicMock()
    process.poll.return_value = 1
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.Popen", MagicMock(return_value=process))
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.run_process", _mock_qemu_img_info(0))
    driver = cmdline_test()

    with fail_after(5), pytest.raises(RuntimeError, match=r"QEMU exited during startup \(status 1\)"):
        await _power(driver).on()



@pytest.mark.anyio
async def test_the_machines_own_display_adapter(cmdline_test, no_nesting):
    cmdline = await _captured_cmdline(cmdline_test(display={"vga": "std"}))
    assert _value(cmdline, "-vga") == "std"
    assert not any("gpu" in d or d == "VGA" for d in _devices(cmdline))


def test_vga_and_device_are_exclusive():
    with pytest.raises(ValidationError, match="either vga"):
        Qemu(display={"vga": "std", "device": "VGA"})  # ty: ignore[invalid-argument-type]
