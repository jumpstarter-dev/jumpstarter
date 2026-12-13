import json
import logging
import os
import platform
import socket
import sys
import tarfile
import threading

# gRPC owns native asyncio tasks; AnyIO does not expose their cancellation request count.
from asyncio import current_task  # noqa: TID251
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from anyio import (
    BrokenResourceError,
    CancelScope,
    EndOfStream,
    Event,
    connect_unix,
    create_task_group,
    fail_after,
    move_on_after,
    sleep,
    wait_all_tasks_blocked,
)
from anyio.lowlevel import checkpoint
from click.testing import CliRunner
from jumpstarter_driver_composite.driver import Composite, Proxy
from jumpstarter_driver_pyserial.client import PySerialClient
from jumpstarter_driver_pyserial.console import Console
from qemu.qmp.protocol import ConnectError, Runstate

from jumpstarter_driver_qemu import driver as qemu_driver
from jumpstarter_driver_qemu.driver import Qemu, QemuConsole, QemuFlasher, QemuPower, _Off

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


class FakeQemu:
    """A QEMU process serving its guest's serial line on a unix socket, as
    -serial unix:...,server=on,wait=off does. It exits when stopped, or when its
    guest powers off."""

    def __init__(self, lines, path):
        self._lines = lines
        self._path = Path(path)
        self._path.unlink(missing_ok=True)  # QEMU replaces a socket left behind.
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(path)
        self._listener.listen()
        self._listener.setblocking(False)
        self._console: socket.socket | None = None
        lines.append(self)
        self.returncode = None
        self._exited = Event()
        self.terminate = MagicMock(side_effect=self.exit)
        self.kill = MagicMock(side_effect=self.exit)

    def hang_up(self):
        """Close the serial socket, as QEMU does on its way out."""
        if self in self._lines:
            self._lines.remove(self)
            if self._console is not None:
                self._console.close()
            self._listener.close()
            self._path.unlink(missing_ok=True)

    def exit(self, returncode=0):
        if self.returncode is None:
            self.hang_up()
            self.returncode = returncode
            self._exited.set()

    async def power_off_guest(self):
        """Exit as QEMU does when its guest powers off: the serial socket closes a few ms before the process exits."""
        self.hang_up()
        await sleep(0.005)
        self.exit()

    async def wait(self):
        await self._exited.wait()
        return self.returncode

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        await self.wait()

    async def _connection(self):
        """The console's connection, waited for. QEMU serves one client at a time, and the next once it leaves."""
        with fail_after(2):
            while True:
                if self._console is not None:
                    try:
                        if not self._console.recv(1, socket.MSG_PEEK):  # The console left.
                            self._console.close()
                            self._console = None
                    except BlockingIOError:
                        pass  # Still connected, with nothing sent.
                if self._console is not None:
                    return self._console
                try:
                    console, _ = self._listener.accept()
                except BlockingIOError:
                    await sleep(0.01)
                else:
                    console.setblocking(False)
                    self._console = console

    async def output(self, data):
        """Print data on the guest's serial line."""
        (await self._connection()).sendall(data)

    async def expect_input(self, expected):
        """Read what the console sent the guest, which must be exactly expected."""
        connection = await self._connection()
        received = b""
        with fail_after(2):
            while len(received) < len(expected):
                try:
                    chunk = connection.recv(1024)
                except BlockingIOError:
                    await sleep(0.01)
                    continue
                assert chunk, "the console disconnected before sending the expected input"
                received += chunk
        assert received == expected

    async def assert_no_input(self):
        """Nothing the console sent before this VM ran is waiting for the guest."""
        with pytest.raises(BlockingIOError):
            (await self._connection()).recv(1024)


@pytest.fixture
def qemu_serial(monkeypatch, qemu_qmp, qemu_processes):
    """Exercise QEMU's serial socket for real, without launching a VM or downloading an image."""
    driver = Qemu()
    power = driver.children["power"]
    console = driver.children["console"]
    assert isinstance(power, QemuPower)
    assert isinstance(console, QemuConsole)
    lines = []

    async def launch(*_args, **_kwargs):
        process = FakeQemu(lines, driver._serial_socket)
        qemu_processes.append(process)
        return process

    async def execute(_command):
        return {}

    qemu_qmp.execute.side_effect = execute
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.open_process", launch)
    try:
        yield driver, power, console, lines
    finally:
        for process in [*lines]:
            process.hang_up()
        driver._tmp_dir.cleanup()


@asynccontextmanager
async def serving(power, console):
    """Serve the VM's power and console as the session does."""
    async with power.serving(), console.serving():
        yield


def refuse_console_connect():
    """Fail the test if the console connects to a VM's serial socket."""
    return patch("jumpstarter_driver_qemu.driver.connect_unix", side_effect=AssertionError("connected to a VM"))


async def wait_console(console, *, is_open=True):
    """Wait until the console has connected to the VM's serial socket, or has closed its connection."""
    with fail_after(2):
        while (await console.console_status())["reader_running"] != is_open:
            await sleep(0.01)


async def read_until(stream, marker):
    seen = b""
    while marker not in seen:
        seen += await stream.receive()
    return seen


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["connect", "observe"])
@pytest.mark.parametrize("process_state", ["absent", "exited", "stopped"])
async def test_off_console_is_open_silent_and_does_not_connect(qemu_serial, qemu_processes, method, process_state):
    _driver, power, console, _lines = qemu_serial
    with refuse_console_connect() as physical_open, fail_after(2):
        async with serving(power, console):
            if process_state != "absent":
                await power.on()
                if process_state == "stopped":
                    await power.off()
                else:
                    await qemu_processes[-1].power_off_guest()
                    await wait_all_tasks_blocked()
            async with getattr(console, method)() as stream:
                if method == "connect":
                    await stream.send(b"discard while off")
                with move_on_after(0.15) as idle:
                    await stream.receive()
                    raise AssertionError("An unpowered serial line must stay silent")
                assert idle.cancelled_caught
                physical_open.assert_not_called()


@pytest.mark.anyio
async def test_console_does_not_connect_during_startup(qemu_serial, monkeypatch):
    driver, power, console, _lines = qemu_serial
    preparing = Event()
    finish_preparation = Event()
    connected = []
    driver.validate_partition("root").touch()

    async def image_info(*_args, **_kwargs):
        preparing.set()
        await finish_preparation.wait()
        return SimpleNamespace(check_returncode=lambda: None, stdout=b'{"format": "raw", "virtual-size": 0}')

    async def connect(path):
        connected.append(path)
        return await connect_unix(path)

    monkeypatch.setattr("jumpstarter_driver_qemu.driver.run_process", image_info)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver.connect_unix", connect)

    with fail_after(2):
        async with serving(power, console), create_task_group() as tasks:
            tasks.start_soon(power.on)
            await preparing.wait()
            async with console.connect() as stream:
                await stream.send(b"discard during startup")
                await wait_all_tasks_blocked()
                assert not connected
                finish_preparation.set()
                await wait_console(console)
                assert connected == [driver._serial_socket]


@pytest.mark.anyio
async def test_serial_hangup_closes_the_console_until_the_next_boot(qemu_serial, qemu_processes, caplog):
    """QEMU closes its serial socket as it exits, however long the exit then takes.
    The console goes quiet and connects to nothing, acquire included, until the next boot."""
    _driver, power, console, lines = qemu_serial
    caplog.set_level(logging.WARNING)
    with fail_after(3):
        async with serving(power, console), console.connect() as stream:
            await power.on()
            await wait_console(console)
            exiting = qemu_processes[-1]
            exiting.hang_up()  # QEMU is on its way out; its process has not exited yet.
            await wait_console(console, is_open=False)
            with refuse_console_connect():
                await console.release()
                await console.acquire()
                await stream.send(b"discard while exiting")
                with move_on_after(0.15) as idle:
                    await stream.receive()
                    raise AssertionError("the console must stay quiet while QEMU exits")
                assert idle.cancelled_caught
            exiting.exit()
            await wait_all_tasks_blocked()
            await power.on()
            await wait_console(console)
            await lines[-1].assert_no_input()
            await lines[-1].output(b"booted\n")
            assert await stream.receive() == b"booted\n"
    assert "Source failed" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["system_reset", "disconnect"])
async def test_qmp_startup_timeout_releases_queued_power_off(qemu_serial, qemu_qmp, monkeypatch, phase):
    _driver, power, console, lines = qemu_serial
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
        async with serving(power, console):
            async with create_task_group() as tasks:
                tasks.start_soon(start)
                await pending.wait()
                tasks.start_soon(stop)
                await started.wait()
                await stopped.wait()
            assert not lines


@pytest.mark.anyio
@pytest.mark.parametrize("returncode", [0, 1])
async def test_startup_reports_an_already_exited_vm(qemu_serial, qemu_qmp, qemu_processes, returncode):
    """A VM that exits during startup fails power-on and leaves the console closed."""
    _driver, power, console, lines = qemu_serial

    async def disconnect():
        qemu_processes[-1].exit(returncode)
        await wait_all_tasks_blocked()  # QemuPower has seen the exit before startup ends.

    qemu_qmp.disconnect.side_effect = disconnect
    with fail_after(2):
        async with serving(power, console):
            with pytest.raises(RuntimeError, match=f"QEMU exited during startup.*{returncode}"):
                await power.on()
            assert not lines
            with refuse_console_connect() as physical_open:
                async with console.connect():
                    await wait_all_tasks_blocked()
                    physical_open.assert_not_called()


@pytest.mark.anyio
async def test_startup_does_not_connect_attached_client_when_vm_already_exited(
    qemu_serial, qemu_qmp, qemu_processes
):
    """An attached console must never briefly connect to the dead VM when QEMU exits during startup."""
    _driver, power, console, lines = qemu_serial

    async def disconnect():
        qemu_processes[-1].exit(1)
        await wait_all_tasks_blocked()

    qemu_qmp.disconnect.side_effect = disconnect
    with fail_after(2):
        async with serving(power, console), console.connect():
            with refuse_console_connect() as physical_open:
                with pytest.raises(RuntimeError, match="QEMU exited during startup.*1"):
                    await power.on()
                await wait_all_tasks_blocked()
                physical_open.assert_not_called()
            assert not lines


@pytest.mark.anyio
async def test_startup_fails_fast_when_qemu_exits_before_qmp_connects(qemu_serial, qemu_qmp, qemu_processes):
    """If QEMU crashes before QMP comes up, power.on() fails immediately instead of waiting for the QMP timeout."""
    _driver, power, console, lines = qemu_serial
    qemu_qmp.runstate = Runstate.IDLE

    async def connect(_path):
        qemu_processes[-1].exit(1)
        raise ConnectError("connection refused", ConnectionRefusedError())

    qemu_qmp.connect = AsyncMock(side_effect=connect)
    with fail_after(1):
        async with serving(power, console):
            with pytest.raises(RuntimeError, match="QEMU exited during startup.*1"):
                await power.on()
            assert not lines


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["cancel", "error"])
async def test_launch_interruption_does_not_orphan_vm(qemu_serial, monkeypatch, failure):
    """Cancelling or failing during open_process must never hang serving() teardown."""
    _driver, power, console, lines = qemu_serial
    launching = Event()

    async def launch(*_args, **_kwargs):
        launching.set()
        if failure == "error":
            raise FileNotFoundError("qemu-system not found")
        await Event().wait()

    monkeypatch.setattr("jumpstarter_driver_qemu.driver.open_process", launch)
    with fail_after(2):
        async with serving(power, console):
            if failure == "error":
                with pytest.raises(FileNotFoundError, match="qemu-system not found"):
                    await power.on()
            else:
                with CancelScope() as scope:
                    async with create_task_group() as tasks:
                        tasks.start_soon(power.on)
                        await launching.wait()
                        scope.cancel()
            assert isinstance(power._state, _Off)
            assert not lines


@pytest.mark.anyio
async def test_session_ending_during_launch_stops_the_new_vm(qemu_serial, qemu_processes, monkeypatch):
    """The session can end while on() waits for QEMU to launch: the VM it gets is then stopped, not orphaned."""
    driver, power, console, lines = qemu_serial
    launching, may_launch = Event(), Event()

    async def launch(*_args, **_kwargs):
        launching.set()
        await may_launch.wait()
        process = FakeQemu(lines, driver._serial_socket)
        qemu_processes.append(process)
        return process

    async def session():
        async with serving(power, console):
            tasks.start_soon(power.on)
            await launching.wait()

    monkeypatch.setattr("jumpstarter_driver_qemu.driver.open_process", launch)
    with fail_after(2):
        async with create_task_group() as tasks:
            tasks.start_soon(session)
            await launching.wait()
            await wait_all_tasks_blocked()  # serving() is ending, and waits for on() to finish.
            may_launch.set()
    [process] = qemu_processes
    process.terminate.assert_called_once_with()
    assert not lines


@pytest.mark.anyio
async def test_every_boot_in_a_session_attaches_the_same_cidata(qemu_serial, monkeypatch):
    """CIDATA is the driver's configuration: the session writes it once, and removes it when it ends."""
    driver, power, console, _lines = qemu_serial
    cidata = driver.cidata
    written, launched = [], []

    def write_cidata():
        directory = cidata()
        written.append(Path(directory.name))
        return directory

    launch = qemu_driver.open_process

    async def record_launch(cmdline, **kwargs):
        launched.append(cmdline)
        return await launch(cmdline, **kwargs)

    monkeypatch.setattr(driver, "cidata", write_cidata)
    monkeypatch.setattr(qemu_driver, "open_process", record_launch)
    with fail_after(3):
        async with serving(power, console):
            [directory] = written
            for _ in range(2):
                await power.on()
                await power.off()
            assert (directory / "user-data").is_file()
        assert not directory.exists()
    assert len(launched) == 2
    for cmdline in launched:
        assert f"driver=vvfat,node-name=cidata,read-only=on,dir={directory},label=CIDATA" in cmdline


@pytest.mark.anyio
async def test_power_off_waits_for_startup(qemu_serial, qemu_qmp):
    _driver, power, console, lines = qemu_serial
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
        async with serving(power, console), create_task_group() as tasks:
            tasks.start_soon(start)
            await starting.wait()
            tasks.start_soon(stop)
            await wait_all_tasks_blocked()
            assert not stopped.is_set()
            assert lines
            finish_start.set()
            await startup_done.wait()
            await stopped.wait()
            assert not lines


@pytest.mark.anyio
async def test_power_on_while_an_exited_vm_is_cleaned_up_boots_a_new_one(qemu_serial, qemu_processes, monkeypatch):
    """A guest that powered off leaves QEMU's cleanup running for a moment: on() then waits for it."""
    _driver, power, console, _lines = qemu_serial
    cleaning_up, may_finish = Event(), Event()
    hold_powered_off = QemuConsole.hold_powered_off

    async def slow_hold(self):
        cleaning_up.set()
        await may_finish.wait()
        await hold_powered_off(self)

    with fail_after(5):
        async with serving(power, console):
            await power.on()
            monkeypatch.setattr(QemuConsole, "hold_powered_off", slow_hold)
            await qemu_processes[0].power_off_guest()
            await cleaning_up.wait()
            async with create_task_group() as tg:
                tg.start_soon(power.on)
                try:
                    await sleep(0.05)
                    assert len(qemu_processes) == 1  # Not while the old VM's cleanup runs.
                finally:
                    may_finish.set()  # Else a failed assertion leaves the cleanup, and the test, hanging.
            assert len(qemu_processes) == 2
            assert qemu_processes[1].returncode is None


@pytest.mark.parametrize("process_state", ["absent", "exited"])
def test_power_off_recognizes_already_stopped_vm(qemu_serial, qemu_processes, caplog, process_state):
    driver, power, _console, lines = qemu_serial
    caplog.set_level(logging.WARNING)

    async def cleaned_up():
        with fail_after(2):
            while not isinstance(power._state, _Off):
                await sleep(0.01)

    with serve(driver) as client:
        if process_state == "exited":
            client.power.on()
            process = qemu_processes[-1]
            client.portal.call(process.power_off_guest)
            client.portal.call(cleaned_up)
        client.power.off()

        assert "already powered off" in caplog.text
        assert not lines
        if process_state == "exited":
            process.terminate.assert_not_called()
            process.kill.assert_not_called()
        else:
            assert not qemu_processes


@pytest.mark.parametrize("needs_kill", [False, True])
def test_power_off_stops_live_vm(qemu_serial, qemu_processes, monkeypatch, caplog, needs_kill):
    driver, _power, _console, lines = qemu_serial
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._STOP_TIMEOUT", 0.1)
    with serve(driver) as client:
        client.power.on()
        process = qemu_processes[-1]
        if needs_kill:
            process.terminate.side_effect = None  # QEMU ignores SIGTERM.
        client.power.off()

        process.terminate.assert_called_once_with()
        assert process.kill.call_count == int(needs_kill)
        assert "already powered off" not in caplog.text
        assert not lines

        client.power.off()
        assert "already powered off" in caplog.text
        process.terminate.assert_called_once_with()


@pytest.mark.parametrize("shutdown", ["power", "guest"])
def test_client_stream_survives_offline_input_and_power_cycles(
    qemu_serial, qemu_processes, processed_input, shutdown, caplog
):
    driver, _power, console, lines = qemu_serial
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
                        assert len(lines) == 1
                        await wait_console(console)
                        await lines[-1].output(b"boot\n")
                        # The previous VM's exit left nothing on the console either.
                        assert await stream.receive() == b"boot\n"
                        assert await observer.receive() == b"boot\n"
                        await stream.send(b"working input")
                        await lines[-1].expect_input(b"working input")  # Offline input must never be replayed.
                        if shutdown == "power":
                            await client.power.call_async("off")
                        else:
                            await qemu_processes[-1].power_off_guest()

        client.portal.call(exercise)
    assert "Source failed" not in caplog.text
    assert "Source ended" not in caplog.text
    assert "already powered on" in caplog.text


@pytest.mark.parametrize("outcome", ["cancel", "error"])
def test_incomplete_startup_can_be_retried_on_the_same_console(qemu_serial, qemu_qmp, outcome):
    driver, _power, console, lines = qemu_serial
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
                await wait_console(console)
                await lines[-1].output(b"recovered\n")
                assert await writer.receive() == b"recovered\n"
                assert await observer.receive() == b"recovered\n"
                await writer.send(b"working input")
                await lines[-1].expect_input(b"working input")

        client.portal.call(recover)
        assert attempts == 2
        assert len(lines) == 1


@pytest.mark.parametrize("operation", ["off", "rollback"])
def test_cancelled_stop_finishes_before_restart(qemu_serial, qemu_qmp, qemu_processes, monkeypatch, operation):
    driver, power, _console, lines = qemu_serial
    terminating = threading.Event()
    handlers = {}
    stop_method = "off" if operation == "off" else "on"
    driver_call = power.DriverCall
    # Long enough that only the test ends the stop, never the kill fallback.
    monkeypatch.setattr("jumpstarter_driver_qemu.driver._STOP_TIMEOUT", 60)

    async def tracked_call(request, context):
        if request.method == stop_method:
            handlers.setdefault("stop", current_task())
        return await driver_call(request, context)

    def hold_stop():
        # QEMU ignores SIGTERM until the test makes it exit.
        qemu_processes[-1].terminate.side_effect = terminating.set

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
            assert terminating.wait(2)
            process = qemu_processes[-1]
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
            client.portal.call(process.exit)
            restarting.result(timeout=3)
            assert qemu_processes[-1] is not process
            assert len(lines) == 1
        finally:
            for process in qemu_processes:
                client.portal.call(process.exit)


@pytest.mark.anyio
async def test_acquire_after_guest_exit_does_not_connect_to_the_exited_vm(qemu_serial, qemu_processes):
    _driver, power, console, lines = qemu_serial
    with fail_after(3):
        async with serving(power, console), console.connect() as stream:
            await power.on()
            await wait_console(console)
            await console.release()
            await qemu_processes[-1].power_off_guest()
            await wait_all_tasks_blocked()
            with patch(
                "jumpstarter_driver_qemu.driver.connect_unix",
                side_effect=FileNotFoundError("QEMU's serial socket is gone"),
            ) as physical_connect:
                await console.acquire()
                await wait_all_tasks_blocked()
                physical_connect.assert_not_called()
            await stream.send(b"discard while off")
            await power.on()
            await wait_console(console)
            await lines[-1].assert_no_input()
            await lines[-1].output(b"restarted\n")
            assert await stream.receive() == b"restarted\n"


def test_rpc_console_release_preserves_writer_and_observer(qemu_serial, qemu_processes, processed_input, caplog):
    driver, _power, console, lines = qemu_serial
    caplog.set_level(logging.WARNING)
    with serve(driver) as client:

        async def exercise():
            with fail_after(5):
                await client.power.call_async("on")
                async with (
                    client.console.stream_async("connect") as writer,
                    client.console.stream_async("observe") as observer,
                ):
                    await wait_console(console)
                    await lines[-1].output(b"before release\n")
                    assert await writer.receive() == b"before release\n"
                    assert await observer.receive() == b"before release\n"
                    await client.console.call_async("acquire")
                    await writer.send(b"input after redundant acquire")
                    await lines[-1].expect_input(b"input after redundant acquire")
                    await client.console.call_async("release")
                    assert not (await console.console_status())["reader_running"]
                    processed = processed_input(b"discard while released")
                    await writer.send(b"discard while released")
                    await processed.wait()
                    await client.console.call_async("acquire")
                    await wait_console(console)
                    await lines[-1].output(b"after acquire\n")
                    assert await writer.receive() == b"after acquire\n"
                    assert await observer.receive() == b"after acquire\n"
                    await writer.send(b"input after acquire")
                    await lines[-1].expect_input(b"input after acquire")

        client.portal.call(exercise)
    assert len(qemu_processes) == 1
    assert "Source failed" not in caplog.text


def test_console_close_kicks_clients_without_stopping_vm(qemu_serial):
    driver, _power, console, lines = qemu_serial
    with serve(driver) as client:

        async def exercise():
            with fail_after(5):
                await client.power.call_async("on")
                async with (
                    client.console.stream_async("connect") as writer,
                    client.console.stream_async("observe") as observer,
                ):
                    await wait_console(console)
                    await lines[-1].output(b"before kick\n")
                    assert await writer.receive() == b"before kick\n"
                    assert await observer.receive() == b"before kick\n"
                    await client.console.call_async("close")
                    for stream in (writer, observer):
                        with pytest.raises((EndOfStream, BrokenResourceError)):
                            await stream.receive()
                async with client.console.stream_async("connect") as replacement:
                    await wait_console(console)
                    await replacement.send(b"still running")
                    await lines[-1].expect_input(b"still running")

        client.portal.call(exercise)
    assert not lines


@pytest.mark.anyio
@pytest.mark.parametrize("powered_on", [False, True])
async def test_power_serving_cleanup_is_shielded(qemu_serial, caplog, powered_on):
    _driver, power, _console, lines = qemu_serial
    caplog.set_level(logging.WARNING)
    with fail_after(2), CancelScope() as scope:
        async with power.serving():
            if powered_on:
                await power.on()
                assert lines
            scope.cancel()
    assert not lines
    assert "already powered off" not in caplog.text


@pytest.mark.parametrize("phase", ["preparation", "qmp"])
def test_session_end_stops_pending_startup(qemu_serial, qemu_qmp, monkeypatch, phase):
    driver, _power, _console, lines = qemu_serial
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
        assert bool(lines) == (phase == "qmp")
    assert startup.done()
    if not startup.cancelled():
        with pytest.raises(DriverError, match="CANCELLED"):
            startup.result()
    assert not lines


@pytest.mark.parametrize("route", ["nested", "reference"])
@pytest.mark.parametrize("observe", [False, True])
def test_cli_opens_off_console_with_hotkeys_and_references(qemu_serial, route, observe):
    driver, _power, _console, lines = qemu_serial
    root = Composite(
        children={"qemu": driver, "power": Proxy(ref="qemu.power"), "console": Proxy(ref="qemu.console")}
    )
    _run_console_cli(root, lines, route, observe)


def _run_console_cli(root, lines, route, observe):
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
                        while not lines:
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
        assert len(lines) == (0 if observe else 1)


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


async def _launch_fails(driver):
    """Power on while the power driver serves, as in a session, up to a launch that raises "mock popen"."""
    await _power_on_fails(driver, "mock popen")


async def _power_on_fails(driver, match):
    """Power on while the power driver serves, as in a session, and expect it to fail with match."""
    power = driver.children["power"]
    async with power.serving():
        with pytest.raises(RuntimeError, match=match):
            await power.on()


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
    ):
        await _power_on_fails(driver, "Shrinking disk is not supported")


@pytest.mark.anyio
async def test_resize_insufficient_space_blocked(resize_test):
    """Resize beyond available host space should raise RuntimeError."""
    driver, current = resize_test("100G", 10)  # requested: 100G, current: 10G

    mock_usage = SimpleNamespace(free=5 * 1024**3)  # only 5G free

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(current)),
        patch("jumpstarter_driver_qemu.driver.shutil.disk_usage", return_value=mock_usage),
    ):
        await _power_on_fails(driver, "Not enough disk space")


@pytest.mark.anyio
async def test_resize_succeeds(resize_test):
    """Resize should call qemu-img resize with correct size."""
    driver, current = resize_test("20G", 10)  # requested: 20G, current: 10G
    mock_usage = SimpleNamespace(free=50 * 1024**3)

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_mock_qemu_img_info(current)) as mock_run,
        patch("jumpstarter_driver_qemu.driver.shutil.disk_usage", return_value=mock_usage),
        patch("jumpstarter_driver_qemu.driver.open_process", side_effect=RuntimeError("mock popen")),
    ):
        await _launch_fails(driver)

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
    ):
        await _power_on_fails(driver, "Failed to resize disk: qemu-img failed")


@pytest.mark.anyio
async def test_unreadable_image_info_falls_back_to_raw(cmdline_test):
    driver = cmdline_test()

    with (
        patch("jumpstarter_driver_qemu.driver.run_process", side_effect=_qemu_img(0, failing=("info",))),
        patch("jumpstarter_driver_qemu.driver.open_process", side_effect=RuntimeError("mock popen")) as mock_popen,
    ):
        await _launch_fails(driver)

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
        patch("jumpstarter_driver_qemu.driver.open_process", side_effect=RuntimeError("mock popen")) as mock_popen,
    ):
        await _launch_fails(driver)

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
    """mmio boots AIB aboot images whose DTB hardcodes a 4G memory layout, so
    too-little memory must fail loudly instead of silently failing to boot."""
    driver = cmdline_test(virtio_transport="mmio")  # default mem=512M

    with patch("jumpstarter_driver_qemu.driver.open_process") as mock_popen:
        await _power_on_fails(driver, "4G")

    mock_popen.assert_not_called()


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
