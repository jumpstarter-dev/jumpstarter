from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from secrets import randbits
from subprocess import PIPE, CalledProcessError, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from typing import Literal

import yaml
from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    Event,
    Lock,
    create_task_group,
    current_time,
    fail_after,
    move_on_after,
    run_process,
    sleep,
    to_thread,
)
from anyio.abc import ObjectStream
from anyio.streams.file import FileReadStream, FileWriteStream
from jumpstarter_driver_network.driver import TcpNetwork, UnixNetwork, VsockNetwork
from jumpstarter_driver_power.driver import PowerInterface, PowerReading
from jumpstarter_driver_pyserial.driver import PySerial
from pydantic import BaseModel, ByteSize, Field, TypeAdapter, ValidationError, model_validator, validate_call
from qemu.qmp import QMPClient
from qemu.qmp.protocol import ConnectError, Runstate

from jumpstarter.common.fls import get_fls_binary
from jumpstarter.common.process import open_streaming_process
from jumpstarter.driver import Driver, FlasherInterface, export
from jumpstarter.streams.encoding import AutoDecompressIterator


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


def _host_arch() -> str:
    """The host's architecture as QEMU names it: macOS says arm64 of what QEMU calls aarch64."""
    machine = platform.machine()
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(machine.lower(), machine)


def _accelerator(arch: str) -> str | None:
    """The hypervisor a guest of this architecture runs under on this host: KVM on Linux, the Hypervisor
    framework (hvf) on macOS. None for a guest of another architecture, or a host with neither: QEMU
    then emulates the guest (TCG)."""
    if arch != _host_arch():
        return None
    if os.access("/dev/kvm", os.R_OK | os.W_OK):
        return "kvm"
    if sys.platform == "darwin":
        return "hvf"
    return None


@dataclass(kw_only=True)
class QemuPower(PowerInterface, Driver):
    parent: Qemu
    _process: Popen[bytes] | None = field(default=None, init=False, repr=False)
    # Publish serial readiness only after startup, and withdraw it before stopping.
    _serial_process: Popen[bytes] | None = field(default=None, init=False, repr=False)
    _serial_changed: Event = field(default_factory=Event, init=False, repr=False)
    # The console's single fanout reader owns this scope, including physical open/read.
    _serial_read_scope: CancelScope | None = field(default=None, init=False, repr=False)
    _power_lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @asynccontextmanager
    async def serving(self):
        async with super().serving():
            try:
                yield
            finally:
                with CancelScope(shield=True):
                    await self._off(warn_if_off=False)

    @export
    async def on(self) -> None:
        async with self._power_lock:
            try:
                await self._start()
            except BaseException:
                await self._stop(warn_if_off=False)
                raise

    async def _start(self) -> None:  # noqa: C901
        process = self._process
        if process is not None and process.poll() is None:
            self.logger.warning("already powered on, ignoring request")
            return
        self._cleanup_power_off()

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

        if accelerator := _accelerator(self.parent.arch):
            cmdline += [
                "-accel",
                accelerator,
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
            f"unix:{self.parent._serial_socket},server=on,wait=off"
            if self.parent.launcher_socket
            else "pty",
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

        cmdline += self.parent._serial_port_arguments()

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

        # aboot images (mmio transport) boot via u-boot, whose bootcmd probes a
        # single virtio device (devnum=0). QEMU assigns virtio-mmio devices in
        # reverse command-line order, so a cloud-init CIDATA disk (vvfat, no GPT)
        # would take virtio 0 and shadow the real boot disk. Skip it, matching
        # `air --aboot`, which attaches no cidata (aboot images carry their
        # config baked in from the AIB manifest).
        if self.parent.virtio_transport != "mmio":
            self._cidata = self.parent.cidata()

            cmdline += [
                "-blockdev",
                f"driver=vvfat,node-name=cidata,read-only=on,dir={self._cidata.name},label=CIDATA",
                "-device",
                f"{blk_device},drive=cidata",
            ]

        process = Popen(self.parent._wrap_command(cmdline), stdin=PIPE)  # noqa: ASYNC220
        self._process = process

        qmp = QMPClient(self.parent.hostname)

        logging.getLogger(
            f"qemu.qmp.protocol.{self.parent.hostname}",
        ).addFilter(QmpLogFilter())

        with fail_after(10):
            while qmp.runstate != Runstate.RUNNING:
                try:
                    await qmp.connect(self.parent._qmp)
                except ConnectError:
                    await sleep(0.5)

            if not self.parent.launcher_socket:
                chardevs = await qmp.execute("query-chardev")
                pty = next(c for c in chardevs if c["label"] == "serial0")["filename"].lstrip("pty:")  # ty: ignore[not-iterable]
                Path(self.parent._pty).unlink(missing_ok=True)
                Path(self.parent._pty).symlink_to(pty)

            await qmp.execute("system_reset")
            await qmp.disconnect()
        returncode = process.poll()
        if returncode is not None:
            raise RuntimeError(f"QEMU exited during startup (status {returncode})")
        self._serial_process = process
        self._notify_serial_change()

    def _notify_serial_change(self) -> None:
        self._serial_changed.set()
        self._serial_changed = Event()
        if self._serial_read_scope is not None:
            self._serial_read_scope.cancel()

    @export
    async def off(self) -> None:
        await self._off(warn_if_off=True)

    async def _off(self, warn_if_off: bool) -> None:
        async with self._power_lock:
            await self._stop(warn_if_off)

    async def _stop(self, warn_if_off: bool) -> None:
        # Both callers hold _power_lock, including rollback of incomplete startup.
        # gRPC cancels the handler directly; its child must finish before releasing the lock.
        async with create_task_group() as tasks:
            tasks.start_soon(self._stop_process, warn_if_off)

    async def _stop_process(self, warn_if_off: bool) -> None:
        with CancelScope(shield=True):
            self._serial_process = None
            self._notify_serial_change()
            process = self._process
            if process is None or process.poll() is not None:
                self.logger.log(
                    logging.WARNING if warn_if_off else logging.DEBUG, "already powered off, ignoring request"
                )
            else:
                process.terminate()
                try:
                    await to_thread.run_sync(process.wait, 5)
                except TimeoutExpired:
                    process.kill()
            self._cleanup_power_off()

    def _cleanup_power_off(self) -> None:
        self._process = None

        if hasattr(self, "_cidata"):
            del self._cidata

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        raise NotImplementedError


@dataclass(kw_only=True)
class _QemuSerialStream(ObjectStream[bytes]):
    """Keep a logical serial line open while QEMU's physical PTY comes and goes."""

    console: QemuConsole
    source_factory: Callable[[], AbstractAsyncContextManager[ObjectStream[bytes]]]
    _stack: AsyncExitStack = field(default_factory=AsyncExitStack, init=False)
    _source: ObjectStream[bytes] | None = field(default=None, init=False)
    # Reuse the readiness event as a generation token when release() invalidates the source.
    _generation: Event | None = field(default=None, init=False)
    _closed: bool = field(default=False, init=False)

    def _current_process(self) -> Popen[bytes] | None:
        process = self.console.power._serial_process
        return process if not self.console._released and process is not None and process.poll() is None else None

    @contextmanager
    def _physical_io(self):
        with CancelScope() as scope:
            self.console.power._serial_read_scope = scope
            try:
                yield
            finally:
                self.console.power._serial_read_scope = None

    async def _disconnect(self) -> None:
        self._source = None
        self._generation = None
        await self._stack.aclose()

    async def receive(self) -> bytes:
        power = self.console.power
        while not self._closed:
            changed = power._serial_changed
            if self._generation is not changed:
                await self._disconnect()
            if power._serial_changed is not changed:
                continue
            if self._current_process() is None:
                await self._disconnect()
                await changed.wait()
                continue

            if self._source is None:
                try:
                    with self._physical_io():
                        self._source = await self._stack.enter_async_context(self.source_factory())
                        self._generation = changed
                except (OSError, BrokenResourceError, ClosedResourceError, EndOfStream):
                    await self._disconnect()
                    if self._current_process() is not None and power._serial_changed is changed:
                        raise  # Initial-open failures must stay visible while the VM is ready.
                # Recheck readiness after opening before reading from the physical port.
                continue

            try:
                with self._physical_io():
                    data = await self._source.receive()
                    if self._current_process() is not None and power._serial_changed is changed:
                        return data
            except (OSError, BrokenResourceError, ClosedResourceError, EndOfStream) as exc:
                await self._disconnect()
                power.logger.warning("Serial source disconnected; waiting for power or acquire: %s", exc)
                # An established PTY hangup stays silent until power or release state changes.
                await changed.wait()
        raise ClosedResourceError

    async def send(self, item: bytes) -> None:
        if self._closed:
            raise ClosedResourceError
        source = self._source
        generation = self._generation
        if (
            source is None
            or self._current_process() is None
            or generation is not self.console.power._serial_changed
        ):
            return  # An unavailable serial line silently discards input; never replay it.
        try:
            await source.send(item)
        except (OSError, BrokenResourceError, ClosedResourceError, EndOfStream):
            if self._current_process() is not None and generation is self.console.power._serial_changed:
                raise

    async def send_eof(self) -> None:
        pass  # A serial line has no half-close.

    async def aclose(self) -> None:
        self._closed = True
        self.console.power._notify_serial_change()
        await self._disconnect()


@dataclass(kw_only=True)
class QemuConsole(PySerial):
    power: QemuPower

    @export
    async def release(self):
        try:
            await super().release()
        finally:
            self.power._notify_serial_change()

    @export
    async def acquire(self):
        if not self._released:
            return
        await super().acquire()
        self.power._notify_serial_change()

    @asynccontextmanager
    async def _open_source(self):
        async with _QemuSerialStream(console=self, source_factory=super()._open_source) as stream:
            yield stream


class Hostfwd(BaseModel):
    protocol: Literal["tcp"] = "tcp"
    hostaddr: str = "127.0.0.1"
    hostport: int = Field(ge=1, le=65535)
    guestport: int = Field(ge=1, le=65535)


class SerialPort(BaseModel):
    """A serial port of the guest whose other end is a TCP socket beside QEMU: a byte stream between
    something in the guest and something on the exporter. A guest's Bluetooth is one such: its HCI (H4) on a
    serial port, as on a board whose controller is on a UART, with a controller or a
    ``jumpstarter_driver_bluetooth`` link at the socket.

    Exactly one of ``listen`` and ``connect``, each ``host:port``. With ``listen`` QEMU has the port from when
    it starts, and takes one client at a time; what the guest says while nobody is there is lost. With
    ``connect`` QEMU dials, and dials again a second after the connection went away (QEMU 9.2 or newer).
    """

    # "virtconsole": /dev/hvcN in a Linux guest (virtio_console), the first one hvc0.
    # "pci-serial": a 16550 UART on PCI, /dev/ttySN: for a guest without virtio_console.
    device: Literal["virtconsole", "pci-serial"] = "virtconsole"
    listen: str | None = None
    connect: str | None = None

    @model_validator(mode="after")
    def _one_end(self) -> SerialPort:
        if (self.listen is None) == (self.connect is None):
            raise ValueError("a serial port has either 'listen' or 'connect'")
        host, _, port = (self.listen or self.connect or "").rpartition(":")
        if not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("a serial port's address is host:port")
        return self

    def chardev(self, name: str) -> str:
        host, _, port = (self.listen or self.connect or "").rpartition(":")
        end = "server=on,wait=off" if self.listen else "reconnect-ms=1000"
        return f"socket,id={name},host={host},port={port},nodelay=on,{end}"


@dataclass(kw_only=True)
class Qemu(Driver):
    """QEMU virtual machine management driver."""

    driver_type = "composite"

    arch: str = field(default_factory=_host_arch)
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

    # Serial ports of the guest that are sockets on the exporter, by name, in the order the guest numbers
    # them: see SerialPort.
    serial_ports: dict[str, SerialPort] = field(default_factory=dict)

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
        self.serial_ports = {k: SerialPort.model_validate(v) for k, v in self.serial_ports.items()}
        self.default_partitions = {k: Path(v) for k, v in self.default_partitions.items()}

        power = QemuPower(parent=self)
        self.children["power"] = power
        self.children["flasher"] = QemuFlasher(parent=self)

        if self.launcher_socket:
            self.children["console"] = UnixNetwork(path=self._serial_socket)
        else:
            # The power child enables the console's Ctrl-] x3 power-cycle hotkey.
            self.children["console"] = QemuConsole(
                power=power, url=self._pty, check_present=False, children={"power": power}
            )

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
    def _pty(self) -> str:
        return str(Path(self._work_dir) / "pty")

    @property
    def _serial_socket(self) -> str:
        return str(Path(self._work_dir) / "serial.sock")

    @property
    def _vnc(self) -> str:
        return str(Path(self._work_dir) / "vnc")

    @property
    def _qmp(self) -> str:
        return str(Path(self._work_dir) / "qmp")

    def _serial_port_arguments(self) -> list[str]:
        """The chardev and the device of each of `serial_ports`, in their order."""
        arguments: list[str] = []
        mmio = self.virtio_transport == "mmio"
        if any(port.device == "virtconsole" for port in self.serial_ports.values()):
            arguments += ["-device", "virtio-serial-device" if mmio else "virtio-serial-pci"]
        for name, port in self.serial_ports.items():
            if port.device == "pci-serial" and mmio:
                raise ValueError(f"serial port '{name}': 'pci-serial' is not for virtio_transport='mmio'")
            arguments += ["-chardev", port.chardev(name), "-device", f"{port.device},chardev={name}"]
        return arguments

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
