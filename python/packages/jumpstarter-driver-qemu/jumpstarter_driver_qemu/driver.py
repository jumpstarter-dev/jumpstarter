from __future__ import annotations

import json
import logging
import os
import platform
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from secrets import randbits
from subprocess import PIPE, CalledProcessError
from tempfile import TemporaryDirectory
from typing import Literal, assert_never

import yaml
from anyio import (
    BrokenResourceError,
    CancelScope,
    EndOfStream,
    Event,
    Lock,
    connect_unix,
    create_task_group,
    current_time,
    fail_after,
    move_on_after,
    open_process,
    run_process,
    sleep,
)
from anyio.abc import ObjectStream, Process, TaskGroup, UNIXSocketStream
from anyio.streams.file import FileReadStream, FileWriteStream
from jumpstarter_driver_network.driver import TcpNetwork, UnixNetwork, VsockNetwork
from jumpstarter_driver_power.driver import PowerInterface, PowerReading
from jumpstarter_driver_pyserial.driver import PySerial
from pydantic import BaseModel, ByteSize, Field, TypeAdapter, ValidationError, validate_call
from qemu.qmp import QMPClient
from qemu.qmp.protocol import ConnectError, Runstate

from jumpstarter.common.cancel import run_shielded
from jumpstarter.common.fls import get_fls_binary
from jumpstarter.common.process import open_streaming_process
from jumpstarter.driver import Driver, FlasherInterface, export
from jumpstarter.streams.encoding import AutoDecompressIterator
from jumpstarter.streams.fanout import SourceHeld


def _vsock_available(socket_path: str = "/dev/vhost-vsock") -> bool:
    if platform.system() != "Linux":
        return False

    if not os.path.exists(socket_path):
        return False

    return os.access(socket_path, os.R_OK | os.W_OK)


class QmpLogFilter(logging.Filter):
    def filter(self, record):
        return False


@dataclass(kw_only=True)
class QemuFlasher(FlasherInterface, Driver):
    parent: Qemu

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_qemu.client.QemuFlasherClient"

    @export
    async def flash(self, source, partition: str | None = None):
        """Flash an image to the specified partition.

        Accepts OCI image references (oci://...) or streamed image data.
        Supports transparent decompression of gzip, xz, bz2, and zstd compressed images.
        Compression format is auto-detected from file signature.
        """
        if isinstance(source, str) and source.startswith("oci://"):
            async for _ in self.flash_oci(source, partition):
                pass
            return

        async with (
            await FileWriteStream.from_path(self.parent.validate_partition(partition)) as stream,
            self.resource(source) as res,
        ):
            # Wrap with auto-decompression to handle .gz, .xz, .bz2, .zstd files
            async for chunk in AutoDecompressIterator(source=res):
                await stream.send(chunk)

    @export
    async def flash_oci(
        self,
        oci_url: str,
        partition: str | None = None,
        oci_username: str | None = None,
        oci_password: str | None = None,
    ) -> AsyncGenerator[tuple[str, str, int | None], None]:
        """Flash an OCI image to the specified partition using fls.

        Streams subprocess output back to the caller as it arrives.
        Yields (stdout_chunk, stderr_chunk, returncode) tuples.
        returncode is None until the process completes.

        Args:
            oci_url: OCI image reference (must start with oci://)
            partition: Target partition name (default: root)
            oci_username: Registry username for OCI authentication
            oci_password: Registry password for OCI authentication
        """
        if not oci_url.startswith("oci://"):
            raise ValueError(f"OCI URL must start with oci://, got: {oci_url}")

        from jumpstarter.common.oci import resolve_oci_credentials

        creds = resolve_oci_credentials(oci_url, username=oci_username, password=oci_password)

        target_path = str(self.parent.validate_partition(partition))

        fls_binary = get_fls_binary(
            fls_version=self.parent.fls_version,
            fls_binary_url=self.parent.fls_custom_binary_url,
            allow_custom_binaries=self.parent.fls_allow_custom_binaries,
        )

        fls_cmd = [fls_binary, "from-url", oci_url, target_path]

        fls_env = None
        if creds.is_authenticated:
            fls_env = os.environ.copy()
            fls_env["FLS_REGISTRY_USERNAME"] = creds.username or ""
            fls_env["FLS_REGISTRY_PASSWORD"] = creds.plain_password or ""

        self.logger.info(f"Running fls: {' '.join(fls_cmd)}")

        try:
            async for chunk in self._stream_subprocess(fls_cmd, fls_env):
                yield chunk
        except FileNotFoundError:
            raise RuntimeError("fls command not found. Install fls or configure fls_version in the driver.") from None

    async def _stream_subprocess(
        self, cmd: list[str], env: dict[str, str] | None
    ) -> AsyncGenerator[tuple[str, str, int | None], None]:
        """Run a subprocess and yield (stdout, stderr, returncode) tuples as output arrives."""
        deadline = current_time() + self.parent.flash_timeout
        async with open_streaming_process(cmd, env=env, stop_grace=0) as process:
            while True:
                with move_on_after(deadline - current_time()) as timeout:
                    try:
                        line = await process.receive_line()
                    except EndOfStream:
                        break
                if timeout.cancelled_caught:
                    await process.stop()
                    raise RuntimeError(f"fls flash timed out after {self.parent.flash_timeout}s")
                text = line.data.decode("utf-8", errors="replace")
                yield (text, "", None) if line.source == "stdout" else ("", text, None)
            returncode = await process.wait()

        if returncode != 0:
            self.logger.error(f"fls failed - return code: {returncode}")
            raise RuntimeError(f"fls flash failed (return code {returncode})")

        self.logger.info("OCI flash completed successfully")
        yield "", "", returncode

    @export
    async def dump(self, target, partition: str | None = None):
        async with await FileReadStream.from_path(  # pragma: no cover
            self.parent.validate_partition(partition, use_default_partitions=True)
        ) as stream, self.resource(target) as res:
            async for chunk in stream:
                await res.send(chunk)


# How long power-off waits for QEMU to exit on SIGTERM before killing it.
_STOP_TIMEOUT = 5.0


@dataclass(eq=False, kw_only=True)
class _Vm:
    """One QEMU process, from its launch until it has exited and been cleaned up after."""

    process: Process
    exited: Event = field(default_factory=Event)
    """Set once QEMU has exited and the console is held."""


@dataclass(frozen=True)
class _Serving:
    """What a session gives QemuPower while it serves it."""

    tasks: TaskGroup
    """Runs each VM's _run task."""
    cidata: str | None
    """The cloud-init CIDATA directory every boot attaches; None for the mmio transport, which boots without one."""


@dataclass(frozen=True)
class _Unserved:
    """No session serves QemuPower, so there is nowhere to run a VM."""


@dataclass(frozen=True)
class _Off:
    """Served, with no VM."""

    serving: _Serving


@dataclass(frozen=True)
class _On:
    """Served, with a VM launched: running, or exited and being cleaned up after by _run."""

    serving: _Serving
    vm: _Vm


_PowerState = _Unserved | _Off | _On


@dataclass(kw_only=True)
class QemuPower(PowerInterface, Driver):
    parent: Qemu
    # Set by Qemu. None in sidecar mode, where the console is a UnixNetwork on
    # QEMU's serial socket, which QemuPower does not hold.
    console: QemuConsole | None = field(default=None, init=False, repr=False)
    # Changed under _power_lock, except when a VM's _run task ends its _On.
    _state: _PowerState = field(default_factory=_Unserved, init=False, repr=False)
    _power_lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @asynccontextmanager
    async def serving(self):
        # Every boot attaches the same CIDATA, written from the driver's configuration.
        # aboot images (mmio transport) boot via u-boot, whose bootcmd probes a
        # single virtio device (devnum=0). QEMU assigns virtio-mmio devices in
        # reverse command-line order, so a cloud-init CIDATA disk (vvfat, no GPT)
        # would take virtio 0 and shadow the real boot disk. Skip it, matching
        # `air --aboot`, which attaches no cidata (aboot images carry their
        # config baked in from the AIB manifest).
        cidata = None if self.parent.virtio_transport == "mmio" else self.parent.cidata()
        with cidata or nullcontext():
            async with super().serving(), create_task_group() as tasks:
                await self._close_console()  # No VM runs yet.
                self._state = _Off(_Serving(tasks=tasks, cidata=None if cidata is None else cidata.name))
                try:
                    yield
                finally:
                    with CancelScope(shield=True):
                        async with self._power_lock:
                            await self._stop(warn_if_off=False)
                            self._state = _Unserved()

    @export
    async def on(self) -> None:
        async with self._power_lock:
            try:
                await self._start()
            except BaseException:
                await self._stop(warn_if_off=False)
                raise

    async def _start(self) -> None:  # noqa: C901
        match self._state:
            case _Unserved():
                raise RuntimeError("QemuPower runs a VM only while the session serves it")
            case _On(vm=vm) if vm.process.returncode is None:
                self.logger.warning("already powered on, ignoring request")
                return
            case _On(serving=serving, vm=vm):
                # The guest powered off and _run is still closing the console after it.
                await vm.exited.wait()
            case _Off(serving=serving):
                pass
            case state:
                assert_never(state)

        # The mmio transport exists to boot AIB aboot images via u-boot, whose
        # DTB (e.g. qemu-tcg.dtb) hardcodes a 4G memory layout. A smaller -m
        # silently fails to boot, so fail loudly instead
        if self.parent.virtio_transport == "mmio" and self.parent._parse_size(self.parent.mem) < 4 * 1024**3:
            raise RuntimeError(
                f"virtio_transport='mmio' boots AIB aboot images whose DTB hardcodes a 4G "
                f"memory layout; mem={self.parent.mem} is too small — set mem to at least 4G."
            )

        root = self.parent.validate_partition("root", use_default_partitions=True)
        bios = self.parent.validate_partition("bios", use_default_partitions=True)
        ovmf_code = self.parent.validate_partition("OVMF_CODE.fd", use_default_partitions=True)
        ovmf_vars = self.parent.validate_partition("OVMF_VARS.fd", use_default_partitions=True)

        cpu = self.parent.cpu

        cmdline = [
            f"qemu-system-{self.parent.arch}",
            "-nodefaults",
            "-nographic",
        ]

        if self.parent.arch == platform.machine() and os.access("/dev/kvm", os.R_OK | os.W_OK):
            cmdline += [
                "-accel",
                "kvm",
            ]

            if cpu is None:
                cpu = "host"

        match self.parent.arch:
            case "aarch64":
                cmdline += ["-machine", "virt"]
            case "x86_64":
                cmdline += ["-machine", "q35"]

        if cpu is None:
            match self.parent.arch:
                case "aarch64":
                    cpu = "cortex-a57"
                case "x86_64":
                    cpu = "qemu64,+ssse3,+sse4.1,+sse4.2,+popcnt"

        if cpu is not None:
            cmdline += ["-cpu", cpu]

        cmdline += [
            "-qmp",
            f"unix:{self.parent._qmp},server=on,wait=off",
            "-smp",
            str(self.parent.smp),
            "-m",
            self.parent.mem,
            "-vnc",
            f"unix:{self.parent._vnc}",
            "-vga",
            "none",
            "-serial",
            f"unix:{self.parent._serial_socket},server=on,wait=off",
            "-netdev",
            ",".join(
                ["user", "id=eth0"]
                + [
                    f"hostfwd={v.protocol}:{v.hostaddr}:{v.hostport}-:{v.guestport}"
                    for k, v in self.parent.hostfwd.items()
                ]
            ),
        ]

        net_device = "virtio-net-device" if self.parent.virtio_transport == "mmio" else "virtio-net-pci"
        blk_device = "virtio-blk-device" if self.parent.virtio_transport == "mmio" else "virtio-blk-pci"

        devices = [
            f"{net_device},netdev=eth0",
            "virtio-gpu-pci",
        ]

        if _vsock_available():
            devices.append(f"vhost-vsock-pci,guest-cid={self.parent._cid}")

        for device in devices:
            cmdline += ["-device", device]

        if bios.exists() or self.parent._runtime_firmware_path(bios):
            cmdline += [
                "-bios",
                str(bios),
            ]

        if (ovmf_code.exists() or self.parent._runtime_firmware_path(ovmf_code)) and (
            ovmf_vars.exists() or self.parent._runtime_firmware_path(ovmf_vars)
        ):
            cmdline += [
                "-drive",
                f"file={ovmf_code},if=pflash,format=raw,unit=0,readonly=on",
                "-drive",
                f"file={ovmf_vars},if=pflash,format=raw,unit=1,snapshot=on,readonly=off",
            ]

        if root.exists():
            proc = await run_process(
                self.parent._wrap_command(["qemu-img", "info", "--output=json", str(root)]),
                stdout=PIPE,
                stderr=PIPE,
                check=False,
            )
            try:
                proc.check_returncode()
                info = json.loads(proc.stdout)
                image_format = info.get("format", "raw")
                current_virtual_size = info.get("virtual-size") or root.stat().st_size
                match image_format:
                    case "raw" | "qcow2" | "qcow" | "vmdk":
                        image_driver = image_format
                    case _:
                        raise ValueError(f"unsupported image format: {image_format}")
            except CalledProcessError:
                self.logger.warning("unable to detect image format, assuming raw")
                image_driver = "raw"
                current_virtual_size = root.stat().st_size

            # Resize disk if configured
            if self.parent.disk_size:
                requested = self.parent._parse_size(self.parent.disk_size)

                if requested < current_virtual_size:
                    raise RuntimeError(
                        f"Shrinking disk is not supported: current {ByteSize(current_virtual_size).human_readable()}, "
                        f"requested {self.parent.disk_size}"
                    )

                available = shutil.disk_usage(root.parent).free
                if requested > available:
                    raise RuntimeError(
                        f"Not enough disk space: need {ByteSize(requested).human_readable()}, "
                        f"only {ByteSize(available).human_readable()} available"
                    )

                if requested > current_virtual_size:
                    self.logger.info(f"Resizing disk to {ByteSize(requested).human_readable()}")
                    proc = await run_process(
                        self.parent._wrap_command(["qemu-img", "resize", str(root), str(requested)]),
                        stdout=PIPE,
                        stderr=PIPE,
                        check=False,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(f"Failed to resize disk: {proc.stderr.decode()}")

            cmdline += [
                "-blockdev",
                f"driver={image_driver},node-name=rootfs,file.driver=file,file.filename={root}",
                "-device",
                f"{blk_device},drive=rootfs,bootindex=1",
            ]

        if serving.cidata is not None:
            cmdline += [
                "-blockdev",
                f"driver=vvfat,node-name=cidata,read-only=on,dir={serving.cidata},label=CIDATA",
                "-device",
                f"{blk_device},drive=cidata",
            ]

        # QEMU writes to the exporter's stdout and stderr.
        process = await open_process(self.parent._wrap_command(cmdline), stdin=PIPE, stdout=None, stderr=None)
        vm = _Vm(process=process)
        self._state = _On(serving, vm)
        # Still open: serving() takes _power_lock, which on() holds, before it leaves the task group.
        serving.tasks.start_soon(self._run, serving, vm)

        qmp = QMPClient(self.parent.hostname)

        logging.getLogger(
            f"qemu.qmp.protocol.{self.parent.hostname}",
        ).addFilter(QmpLogFilter())

        with fail_after(10):
            while qmp.runstate != Runstate.RUNNING:
                try:
                    await qmp.connect(self.parent._qmp)
                except ConnectError:
                    if (returncode := vm.process.returncode) is not None:
                        raise RuntimeError(f"QEMU exited during startup (status {returncode})") from None
                    await sleep(0.5)

            await qmp.execute("system_reset")
            await qmp.disconnect()

        if (returncode := vm.process.returncode) is not None:
            raise RuntimeError(f"QEMU exited during startup (status {returncode})")
        # Lift the hold, then re-check QEMU still runs: if it exited while
        # _open_console() awaited, the RuntimeError's rollback holds it again;
        # if after, _run() holds it once it sees the exit.
        await self._open_console()
        if (returncode := vm.process.returncode) is not None:
            raise RuntimeError(f"QEMU exited during startup (status {returncode})")

    async def _run(self, serving: _Serving, vm: _Vm) -> None:
        """Own a launched QEMU process until it exits, by power-off or on its own, then clean up after it."""
        # Shielded: a VM outlives a cancelled session until serving() powers it off.
        with CancelScope(shield=True):
            try:
                async with vm.process:
                    await vm.process.wait()
                await self._close_console()
            finally:
                self._state = _Off(serving)
                vm.exited.set()

    async def _open_console(self) -> None:
        """Let the console connect to the running VM's serial line."""
        if self.console is not None:
            await self.console.unhold_powered_off()

    async def _close_console(self) -> None:
        """Close the console's connection, if open, and keep it closed until a VM runs again."""
        if self.console is not None:
            await self.console.hold_powered_off()

    @export
    async def off(self) -> None:
        await self._off(warn_if_off=True)

    async def _off(self, warn_if_off: bool) -> None:
        async with self._power_lock:
            await self._stop(warn_if_off)

    async def _stop(self, warn_if_off: bool) -> None:
        # Both callers hold _power_lock, including rollback of incomplete startup.
        # gRPC cancels the handler directly; finish stopping before releasing the lock.
        await run_shielded(self._stop_vm, warn_if_off)

    async def _stop_vm(self, warn_if_off: bool) -> None:
        # Close the console before QEMU closes its end of the serial socket. A
        # failed startup may have opened it for a VM that has exited already.
        await self._close_console()
        match self._state:
            case _Unserved() | _Off():
                self.logger.log(
                    logging.WARNING if warn_if_off else logging.DEBUG, "already powered off, ignoring request"
                )
            case _On(vm=vm):
                if vm.process.returncode is None:  # Otherwise QEMU exited on its own and _run is cleaning up.
                    vm.process.terminate()
                    with move_on_after(_STOP_TIMEOUT):
                        await vm.exited.wait()
                    if vm.process.returncode is None:
                        vm.process.kill()
                await vm.exited.wait()
            case state:
                assert_never(state)

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        raise NotImplementedError


# The hold on the console while no VM runs, from power-off (or QEMU closing its
# serial socket as it exits) until the next boot has started: clients see nothing
# meanwhile, rather than failed attempts to connect.
_POWERED_OFF = "powered off"


@dataclass(kw_only=True)
class _QemuSerialLine(ObjectStream[bytes]):
    """The VM's serial line, on the unix socket QEMU serves it on and closes as it exits."""

    stream: UNIXSocketStream

    async def receive(self) -> bytes:
        try:
            return await self.stream.receive()
        except (EndOfStream, BrokenResourceError) as exc:
            # Only QEMU closes its end, and only as it exits, which can take a while
            # longer: the VM is gone, whatever its process says yet. Keep the console
            # closed until the next boot.
            raise SourceHeld(_POWERED_OFF) from exc

    async def send(self, item: bytes) -> None:
        await self.stream.send(item)

    async def send_eof(self) -> None:
        pass  # A serial line has no half-close.

    async def aclose(self) -> None:
        await self.stream.aclose()


@dataclass(kw_only=True)
class QemuConsole(PySerial):
    """The VM's serial console, on the unix socket QEMU serves the serial line on.

    QemuPower holds it closed while no VM runs: clients attach as usual, see
    nothing until the VM boots, and what they type meanwhile is discarded.
    """

    async def hold_powered_off(self) -> None:
        await self._fanout.hold(_POWERED_OFF)

    async def unhold_powered_off(self) -> None:
        await self._fanout.unhold(_POWERED_OFF)

    @asynccontextmanager
    async def _open_source(self) -> AsyncGenerator[ObjectStream[bytes], None]:
        self.logger.info("Connecting to %s", self.url)
        async with await connect_unix(self.url) as stream:
            yield _QemuSerialLine(stream=stream)
        self.logger.info("Disconnected from %s", self.url)


class Hostfwd(BaseModel):
    protocol: Literal["tcp"] = "tcp"
    hostaddr: str = "127.0.0.1"
    hostport: int = Field(ge=1, le=65535)
    guestport: int = Field(ge=1, le=65535)


@dataclass(kw_only=True)
class Qemu(Driver):
    """QEMU virtual machine management driver."""

    driver_type = "composite"

    arch: str = field(default_factory=platform.machine)
    cpu: str | None = None

    smp: int = 2
    mem: str = "512M"
    disk_size: str | None = None  # e.g., "20G" (resize disk before boot)

    hostname: str = "demo"
    username: str = "jumpstarter"
    password: str = "password"

    default_partitions: dict[str, Path] = field(default_factory=dict)

    # "pci" matches UEFI/OVMF boot (default). Boards booting a non-UEFI "bios"
    # firmware (e.g. u-boot for an aboot-partition image, as produced by
    # automotive-image-builder's abootqemu/abootqemukvm targets) generally can't
    # enumerate PCI that early, so the disk and network devices need to be
    # MMIO-attached ("mmio") for that firmware to see them at all.
    virtio_transport: Literal["pci", "mmio"] = "pci"

    hostfwd: dict[str, Hostfwd] = field(default_factory=dict)

    # FLS configuration for OCI flashing
    fls_version: str | None = field(default=None)
    fls_allow_custom_binaries: bool = field(default=False)
    fls_custom_binary_url: str | None = field(default=None)
    flash_timeout: int = field(default=30 * 60)  # 30 minutes

    # Sidecar mode: path to the jumpstarter-exec launcher socket.
    # When set, commands are executed remotely in the runtime
    # container via jumpstarter-exec over this Unix socket.
    launcher_socket: str | None = None

    _tmp_dir: TemporaryDirectory = field(init=False, default_factory=TemporaryDirectory)

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_qemu.client.QemuClient"

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()

        self.hostfwd = {k: Hostfwd.model_validate(v) for k, v in self.hostfwd.items()}
        self.default_partitions = {k: Path(v) for k, v in self.default_partitions.items()}

        power = QemuPower(parent=self)
        self.children["power"] = power
        self.children["flasher"] = QemuFlasher(parent=self)

        if self.launcher_socket:
            # Sidecar consoles keep the client interface they have always had.
            self.children["console"] = UnixNetwork(path=self._serial_socket)
        else:
            # The power child enables the console's Ctrl-] x3 power-cycle hotkey.
            power.console = QemuConsole(url=self._serial_socket, check_present=False, children={"power": power})
            self.children["console"] = power.console

        self.children["vnc"] = UnixNetwork(path=self._vnc)

        if _vsock_available():
            self.children["ssh"] = VsockNetwork(cid=self._cid, port=22)

        for k, v in self.hostfwd.items():
            match v.protocol:
                case "tcp":
                    self.children[k] = TcpNetwork(host=v.hostaddr, port=v.hostport)

    @property
    def _work_dir(self) -> str:
        """Directory for sockets and jumpstarter-exec in sidecar mode."""
        if self.launcher_socket:
            # Sidecar: QEMU only sees the shared volume. Derive from the
            # socket path so production (/shared/launcher.sock) and tests
            # (tmpdir/shared/launcher.sock) both place cidata correctly.
            return str(Path(self.launcher_socket).parent)
        return self._tmp_dir.name

    @property
    def _disk_dir(self) -> str:
        """Directory for flashable guest disk images (root, bios, …)."""
        if self.launcher_socket:
            work = Path(self._work_dir)
            # Production sidecar: shared volume for sockets, separate mount for guest disk.
            # Keep in sync with Go constants in exporterset/provisioners/qemu and disk packages.
            if work == Path("/shared"):
                return "/disk"
            return str(work)
        return self._tmp_dir.name

    @property
    def _serial_socket(self) -> str:
        return str(Path(self._work_dir) / "serial.sock")

    @property
    def _vnc(self) -> str:
        return str(Path(self._work_dir) / "vnc")

    @property
    def _qmp(self) -> str:
        return str(Path(self._work_dir) / "qmp")

    def _wrap_command(self, cmd: list[str]) -> list[str]:
        """Wrap a command with jumpstarter-exec for remote execution in sidecar mode."""
        if self.launcher_socket:
            return [
                str(Path(self._work_dir) / "jumpstarter-exec"),
                "exec", "--socket", self.launcher_socket, "--",
            ] + cmd
        return cmd

    @cached_property
    def _cid(self) -> int:
        return randbits(32)

    def _runtime_firmware_path(self, path: Path) -> bool:
        """True when path is a default firmware path that lives in the runtime image."""
        return self.launcher_socket is not None and path in self.default_partitions.values()

    def validate_partition(
        self,
        partition: str | None = None,
        use_default_partitions: bool = False,
    ) -> Path:
        match partition:
            case "root" | None:
                path = Path(self._disk_dir) / "root"
            case "OVMF_CODE.fd":
                path = Path(self._disk_dir) / "OVMF_CODE.fd"
            case "OVMF_VARS.fd":
                path = Path(self._disk_dir) / "OVMF_VARS.fd"
            case "bios":
                path = Path(self._disk_dir) / "bios"
            case _:
                raise ValueError(f"invalid partition name: {partition}")

        if not path.exists() and partition in self.default_partitions and use_default_partitions:
            return self.default_partitions[partition]

        return path

    def cidata(self) -> TemporaryDirectory:
        # In sidecar mode QEMU runs in the runtime container and can only
        # see paths on the shared volume — never the exporter's /tmp.
        # Runtime runs as root (pod securityContext); TemporaryDirectory's
        # default 0o700 is fine for cross-container read access.
        tmp = TemporaryDirectory(dir=self._work_dir)
        path = Path(tmp.name)

        (path / "meta-data").write_text(
            yaml.safe_dump(
                {
                    "instance-id": str(self.uuid),
                    "local-hostname": self.hostname,
                }
            )
        )
        (path / "user-data").write_text(
            "#cloud-config\n"
            + yaml.safe_dump(
                {
                    "ssh_pwauth": True,
                    "users": [
                        {
                            "name": self.username,
                            "plain_text_passwd": self.password,
                            "lock_passwd": False,
                            "sudo": "ALL=(ALL) NOPASSWD:ALL",
                        }
                    ],
                }
            )
        )

        return tmp

    @export
    @validate_call(validate_return=True)
    def get_hostname(self) -> str:
        return self.hostname

    @export
    @validate_call(validate_return=True)
    def get_username(self) -> str:
        return self.username

    @export
    @validate_call(validate_return=True)
    def get_password(self) -> str:
        return self.password

    def _parse_size(self, size: str) -> int:
        """Parse size string (e.g., '20G') to bytes."""
        try:
            return int(TypeAdapter(ByteSize).validate_python(size + "iB" if size[-1] in "kmgtKMGT" else size))
        except (ValidationError, IndexError):
            raise ValueError(f"Invalid size: '{size}'. Use e.g. '20G', '512M', '2T'") from None

    @export
    @validate_call(validate_return=True)
    def set_disk_size(self, size: str) -> None:
        """Set the disk size for resizing before boot."""
        self._parse_size(size)  # Validate
        self.disk_size = size

    @export
    @validate_call(validate_return=True)
    def set_memory_size(self, size: str) -> None:
        """Set the memory size for next boot."""
        self._parse_size(size)  # Validate
        self.mem = size
