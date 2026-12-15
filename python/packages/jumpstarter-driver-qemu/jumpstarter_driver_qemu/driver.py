from __future__ import annotations

import glob
import json
import logging
import os
import platform
import re
import shutil
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from secrets import randbits
from subprocess import PIPE, CalledProcessError, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from typing import Annotated, ClassVar, Literal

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
    open_process,
    run_process,
    sleep,
    to_thread,
)
from anyio.abc import ObjectStream
from anyio.streams.file import FileReadStream, FileWriteStream
from jumpstarter_driver_network.driver import TcpNetwork, UnixNetwork, VsockNetwork
from jumpstarter_driver_power.driver import PowerInterface, PowerReading
from jumpstarter_driver_pyserial.driver import PySerial
from pydantic import (
    BaseModel,
    ByteSize,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
    validate_call,
)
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


def _host_arch() -> str:
    """The host's architecture as QEMU names it (macOS reports arm64, Windows AMD64)."""
    machine = platform.machine()
    return {"arm64": "aarch64", "AMD64": "x86_64", "amd64": "x86_64"}.get(machine, machine)


def _kvm_available() -> bool:
    return platform.system() == "Linux" and os.access("/dev/kvm", os.R_OK | os.W_OK)


def _nested_virt() -> bool:
    """True when this Linux host is itself a VM, so a KVM guest here runs nested.

    The signals systemd-detect-virt also reads: Xen's /sys/hypervisor, a hypervisor's DMI product or
    vendor string, and on x86 the `hypervisor` CPU flag. Bare metal reports none of them.
    """
    if platform.system() != "Linux":
        return False
    try:
        if Path("/sys/hypervisor/type").read_text().strip():
            return True
    except OSError:
        pass
    for path in ("/sys/class/dmi/id/product_name", "/sys/class/dmi/id/sys_vendor"):
        try:
            value = Path(path).read_text().strip().lower()
        except OSError:
            continue
        if any(k in value for k in ("qemu", "kvm", "krun", "apple virtualization", "virtual machine", "vmware")):
            return True
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("flags") and "hypervisor" in line.split():
                return True
    except OSError:
        pass
    return False


def _render_node() -> str | None:
    """The first DRM render node this process may open, for `egl-headless`."""
    for node in sorted(glob.glob("/dev/dri/renderD*")):
        if os.access(node, os.R_OK | os.W_OK):
            return node
    return None


#: What _headless_gles found, by QEMU command and environment: it starts a QEMU, so it is asked once.
_HEADLESS_GLES: dict[tuple[str, ...], bool] = {}


async def _headless_gles(command: list[str]) -> bool:
    """Whether this QEMU can render headless with OpenGL ES (`-display egl-headless,gl=es`).

    That is the only headless GL a QEMU on macOS can have: there is no render node, so egl-headless
    needs a build whose EGL comes from ANGLE (OpenGL ES over Metal), and ANGLE has no desktop GL, so
    gl=on fails ("eglBindAPI failed"). Stock builds have no egl-headless at all, and some have it but
    fail to initialize it, so the only reliable test is to start one: a machine of nothing (-M none)
    with the display, paused, and ask it something. Not its greeting: QEMU greets before every display is
    up. A command is answered only from the main loop, after initialization, so an answer means the
    display initialized; an exit means it did not.
    `command` is the QEMU binary with what it runs under (an env prefix, jumpstarter-exec).
    """
    key = tuple(command)
    if key in _HEADLESS_GLES:
        return _HEADLESS_GLES[key]
    probe = [*command, "-M", "none", "-nodefaults", "-S", "-display", "egl-headless,gl=es",
             "-qmp", "stdio", "-monitor", "none", "-serial", "none"]
    found = False
    try:
        async with await open_process(probe, stdin=PIPE, stdout=PIPE, stderr=PIPE) as process:
            assert process.stdin is not None and process.stdout is not None  # both are pipes, asked for above
            await process.stdin.send(b'{"execute":"qmp_capabilities"}\n{"execute":"query-status"}\n')
            output = b""
            with move_on_after(10):
                async for chunk in process.stdout:
                    output += chunk
                    if b'"status"' in output:
                        found = True
                        break
            if process.returncode is None:
                process.kill()
    except OSError as e:
        logging.getLogger(__name__).debug("headless GL probe could not start %s: %s", command, e)
    _HEADLESS_GLES[key] = found
    return found


#: An option value as configured; QEMU spells booleans on/off.
OptionValue = str | int | float | bool

#: The scalar fields of Qemu and their types, checked when the driver is created.
_FIELD_TYPES: dict[str, object] = {
    "arch": str,
    "cpu": str | None,
    "smp": Annotated[int, Field(ge=1)],
    "mem": str | int,
    "disk_size": str | None,
    "hostname": str,
    "username": str,
    "password": str,
    "virtio_transport": Literal["pci", "mmio"],
    "nic": str,
    "root_interface": str,
    "qemu": str | None,
    "accel": Literal["auto", "kvm", "hvf", "tcg"],
    "machine": str | None,
    "msix": Literal["auto", "on", "off"],
    "append": str | None,
    "storage_dir": str | None,
    "cloud_init": bool,
    "extra_args": list[str],
    "env": dict[str, str],
    "oci_layout": Literal["disk", "partitions"],
    "partition_map": dict[str, str | None],
    "fls_version": str | None,
    "fls_allow_custom_binaries": bool,
    "fls_custom_binary_url": str | None,
    "flash_timeout": Annotated[int, Field(ge=1)],
    "launcher_socket": str | None,
}


def _qemu_value(value: OptionValue) -> str:
    """One QEMU option value: booleans as on/off, and commas doubled, QEMU's escape for them."""
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value).replace(",", ",,")


def _qemu_options(options: dict[str, OptionValue | None]) -> str:
    """`,key=value` for each option that is set, in order."""
    return "".join(f",{k}={_qemu_value(v)}" for k, v in options.items() if v is not None)


def _switch(value):
    """YAML 1.1 reads a bare on/off as a boolean; take it back as the on/off it was written as."""
    return {True: "on", False: "off"}.get(value, value) if isinstance(value, bool) else value


#: The devices built on virtio-pci, which take the `vectors` property that `msix` sets. virtio-vga and
#: virtio-vga-gl are virtio-pci devices too, though "pci" is not in their names.
_VIRTIO_PCI = re.compile(r"^(?:(?:virtio|vhost)-[\w-]*pci[\w-]*|virtio-vga(?:-gl)?)$")

#: The partitions that decide how a machine boots: which of them exist chooses firmware, a direct
#: kernel boot, its initrd and device tree.
_BOOT_PARTITIONS = ("kernel", "initrd", "dtb", "bios", "OVMF_CODE.fd", "OVMF_VARS.fd")

#: Names a named disk cannot take: the driver's own partitions, and the sockets and links it keeps
#: in the same directory when there is no separate disk directory (outside sidecar mode).
_RESERVED_PARTITIONS = frozenset(
    {"root", *_BOOT_PARTITIONS, "pty", "vnc", "qmp", "serial.sock", "jumpstarter-exec", "launcher.sock"}
)



class Disk(BaseModel):
    """A disk after the root disk. Its image is the flasher partition of the same name."""

    model_config = ConfigDict(extra="forbid")

    #: Create the image blank, at this size, when there is none yet (e.g. "8G"). Without it the disk
    #: must be flashed before power-on.
    size: str | None = None
    #: The image format; detected with qemu-img when unset. A blank disk is created as qcow2 by default.
    format: Literal["raw", "qcow2", "qcow", "vmdk"] | None = None
    #: The device the disk is attached with: "virtio-blk" (PCI or MMIO, following virtio_transport),
    #: or any QEMU block device driver, e.g. "nvme", "scsi-hd" (add its controller to `devices`) or
    #: "usb-storage".
    interface: str = "virtio-blk"
    readonly: bool = False
    serial: str | None = None
    bootindex: int | None = None
    #: Further properties of the device, e.g. {"logical_block_size": 4096}.
    options: dict[str, OptionValue] = Field(default_factory=dict)


class Display(BaseModel):
    """The machine's GPU and how its picture reaches the VNC server."""

    model_config = ConfigDict(extra="forbid")

    #: The GPU device, e.g. "virtio-gpu-pci", "virtio-gpu-gl-pci", "ramfb" or "bochs-display", or
    #: "none" for no GPU. Unset picks virtio-gpu-pci, or virtio-gpu-gl-pci when GL is in use.
    device: str | None = None
    #: Render with the host GPU through virgl and `egl-headless`. "on", "core" and "es" are QEMU's own
    #: GL modes (desktop GL, its core profile, OpenGL ES); "auto" uses GL on Linux when a DRM render
    #: node can be opened, and on macOS when the QEMU can render headless with OpenGL ES (a build whose
    #: EGL is ANGLE, over Metal: macOS has no render node and ANGLE no desktop GL), and falls back to
    #: the guest's software rendering otherwise.
    gl: Literal["auto", "on", "off", "core", "es"] = "off"

    @model_validator(mode="after")
    def _one_adapter(self):
        if self.vga is not None and self.device not in (None, "none"):
            raise ValueError("display: set either vga (the machine's own adapter) or device, not both")
        return self

    @field_validator("gl", mode="before")
    @classmethod
    def _yaml_switch(cls, value):
        return _switch(value)
    #: The render node for `egl-headless`; unset picks the first one that can be opened.
    rendernode: str | None = None
    #: The machine's own display adapter, placed by the machine (`-vga <type>`: std, cirrus, virtio, ...),
    #: instead of `device`. Some firmware only finds a card where its machine puts it: OpenBIOS on a
    #: sparc64 sun4u faults on a VGA card attached as a plain device.
    vga: str | None = None
    #: The GPU's preferred resolution, passed to virtio-gpu devices.
    xres: int | None = Field(default=None, ge=1)
    yres: int | None = Field(default=None, ge=1)
    #: QEMU's VNC sharing policy; unset keeps QEMU's default ("allow-exclusive"). "force-shared" stops
    #: a client that asks for an exclusive session from disconnecting the others.
    vnc_share: Literal["allow-exclusive", "force-shared", "ignore"] | None = None


class Backend(BaseModel):
    """A host-side backend: `-<kind> <type>,id=<id>,...`, with every other key passed as an option.

    For example ``{kind: netdev, type: socket, id: lan, mcast: "230.0.0.1:1234"}`` or
    ``{kind: audiodev, type: pa, id: snd0}``.
    """

    model_config = ConfigDict(extra="allow")

    kind: Literal["netdev", "chardev", "audiodev", "object"]
    type: str
    id: str

    def args(self) -> list[str]:
        return [f"-{self.kind}", f"{self.type},id={self.id}" + _qemu_options(self.model_extra or {})]


class Device(BaseModel):
    """A guest device: `-device <driver>,...`, with every other key passed as a property.

    For example ``{driver: virtio-net-pci, netdev: lan, mac: "52:54:00:12:34:57"}``.
    """

    model_config = ConfigDict(extra="allow")

    driver: str

    def spec(self) -> str:
        return self.driver + _qemu_options(self.model_extra or {})


class QmpLogFilter(logging.Filter):
    def filter(self, record):
        return False


@dataclass(kw_only=True)
class QemuFlasher(FlasherInterface, Driver):
    parent: Qemu
    # Staging directories of multi-partition flashes in progress here, which a sweep for leftovers
    # must not remove. No lock is held across the flash: it streams progress, and a lock held across
    # a generator's yields is released from whichever task closes it.
    _staging: set[str] = field(default_factory=set, init=False, repr=False)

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

        With `oci_layout: partitions` and no partition given, every partition the image annotates is
        flashed, each to the driver partition `partition_map` maps it to (by default the same name).

        Args:
            oci_url: OCI image reference (must start with oci://)
            partition: Target partition name (default: root, or every partition with oci_layout: partitions)
            oci_username: Registry username for OCI authentication
            oci_password: Registry password for OCI authentication
        """
        if not oci_url.startswith("oci://"):
            raise ValueError(f"OCI URL must start with oci://, got: {oci_url}")

        from jumpstarter.common.oci import resolve_oci_credentials

        creds = resolve_oci_credentials(oci_url, username=oci_username, password=oci_password)

        fls_binary = get_fls_binary(
            fls_version=self.parent.fls_version,
            fls_binary_url=self.parent.fls_custom_binary_url,
            allow_custom_binaries=self.parent.fls_allow_custom_binaries,
        )

        fls_env = None
        if creds.is_authenticated:
            fls_env = os.environ.copy()
            fls_env["FLS_REGISTRY_USERNAME"] = creds.username or ""
            fls_env["FLS_REGISTRY_PASSWORD"] = creds.plain_password or ""

        try:
            if partition is None and self.parent.oci_layout == "partitions":
                async for chunk in self._flash_oci_partitions(fls_binary, oci_url, fls_env):
                    yield chunk
                return

            fls_cmd = [fls_binary, "from-url", oci_url, str(self.parent.validate_partition(partition))]
            self.logger.info(f"Running fls: {' '.join(fls_cmd)}")
            async for chunk in self._stream_subprocess(fls_cmd, fls_env):
                yield chunk
        except FileNotFoundError:
            raise RuntimeError("fls command not found. Install fls or configure fls_version in the driver.") from None

    async def _flash_oci_partitions(
        self, fls_binary: str, oci_url: str, env: dict[str, str] | None
    ) -> AsyncGenerator[tuple[str, str, int | None], None]:
        """Flash every partition of a multi-partition OCI image, all or nothing.

        `fls extract` writes the partitions to a staging directory beside the disk images (so moving
        them into place is a rename on the same filesystem). Every partition is mapped and validated
        before anything is touched, so an image with a partition this machine does not have fails
        without changing the disks. Then, under the power lock, the machine is stopped if it is
        running and left off, as any VM's disk replacement does, and the partitions are moved into
        place, shielded from cancellation, so a client that stops reading cannot leave a half-flashed
        machine.

        The image is the machine's whole boot chain: a boot partition (`_BOOT_PARTITIONS`) it does not
        carry is removed rather than left from an earlier image, where it would decide how this one
        boots (a stale kernel bypasses the new disk's bootloader; a stale initrd boots with the new
        kernel). Named disks hold data, so ones the image does not carry are kept.
        """
        parent = self.parent
        power = parent.children["power"]
        assert isinstance(power, QemuPower)
        disk_dir = Path(parent._disk_dir)

        # Staging directories left by an exporter that was killed mid-flash.
        for leftover in disk_dir.glob(".oci-*"):
            if str(leftover) not in self._staging:
                shutil.rmtree(leftover, ignore_errors=True)

        with TemporaryDirectory(dir=disk_dir, prefix=".oci-") as staging:
            self._staging.add(staging)
            try:
                fls_cmd = [fls_binary, "extract", oci_url, staging]
                self.logger.info(f"Running fls: {' '.join(fls_cmd)}")
                returncode = None
                stderr_seen = ""
                try:
                    async for stdout, stderr, code in self._stream_subprocess(fls_cmd, env):
                        if code is None:
                            stderr_seen += stderr
                            yield stdout, stderr, None
                        else:
                            returncode = code
                except RuntimeError as e:
                    if "unrecognized subcommand" in stderr_seen:
                        raise RuntimeError(
                            "oci_layout: partitions needs an fls with the `extract` command; set fls_version "
                            "to a release that has it"
                        ) from e
                    raise

                plan, stale = self._plan_partitions(Path(staging))
                # No yield until the commit is over: it runs to completion under the power lock.
                messages = await self._commit_partitions(power, plan, stale)
            finally:
                self._staging.discard(staging)
            for message in messages:
                self.logger.info(message.rstrip())
                yield message, "", None

        yield "", "", returncode

    def _plan_partitions(self, staging: Path) -> tuple[dict[Path, Path], list[Path]]:
        """Map and validate what `fls extract` staged: destination -> staged file, and stale boot files.

        Raises before anything is touched if a partition has no place on this machine, or if two
        partitions map to the same one.
        """
        parent = self.parent
        # File names are relative to the index, which is in the staging directory.
        extracted: dict[str, str] = json.loads((staging / "partitions.json").read_text())
        plan: dict[Path, Path] = {}
        unknown: list[str] = []
        for name, file in sorted(extracted.items()):
            target = parent.partition_map.get(name, name)
            if target is None:
                self.logger.info("Skipping partition %s, which partition_map leaves out", name)
                continue
            try:
                destination = parent.validate_partition(target)
            except ValueError:
                unknown.append(name if target == name else f"{name} (mapped to {target})")
                continue
            if destination in plan:
                raise RuntimeError(
                    f"two of the image's partitions map to {target}: partition_map must name each target once. "
                    "Nothing was flashed."
                )
            plan[destination] = staging / file
        if unknown:
            raise RuntimeError(
                f"the image has partitions this machine does not: {', '.join(unknown)}; map them to a "
                "partition, or leave them out with `partition_map: {<name>: null}`. Nothing was flashed."
            )
        stale = [
            path
            for path in (parent.validate_partition(name) for name in _BOOT_PARTITIONS)
            if path not in plan and path.exists()
        ]
        return plan, stale

    async def _commit_partitions(self, power: QemuPower, plan: dict[Path, Path], stale: list[Path]) -> list[str]:
        """Stop the machine if it runs, then move the staged partitions into place; never half done."""
        messages: list[str] = []
        async with power._power_lock:
            with CancelScope(shield=True):
                process = power._process
                if process is not None and process.poll() is None:
                    await power._stop(warn_if_off=False)
                    messages.append("powered off to replace the disks; the machine is left off\n")
                for destination, source in plan.items():
                    os.replace(source, destination)
                    messages.append(f"{source.stem} -> {destination.name}\n")
                for path in stale:
                    path.unlink()
                    messages.append(f"removed {path.name}, which the image does not carry\n")
        return messages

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

    async def _start(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            self.logger.warning("already powered on, ignoring request")
            return
        self._cleanup_power_off()

        cmdline = await self._build_cmdline()

        process = Popen(self.parent._wrap_command(self.parent._env_prefix() + cmdline), stdin=PIPE)  # noqa: ASYNC220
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
                    # A command line QEMU refuses (an unsupported device, too many CPUs for the
                    # machine) exits at once; say so instead of waiting out the QMP timeout.
                    if (returncode := process.poll()) is not None:
                        raise RuntimeError(
                            f"QEMU exited during startup (status {returncode}); its error is in the exporter's log"
                        ) from None
                    await sleep(0.5)

            if not self.parent.launcher_socket:
                chardevs = await qmp.execute("query-chardev")
                pty = next(c for c in chardevs if c["label"] == "serial0")["filename"].lstrip("pty:")  # ty: ignore[not-iterable]
                Path(self.parent._pty).unlink(missing_ok=True)
                Path(self.parent._pty).symlink_to(pty)

            await qmp.execute("cont")
            await qmp.disconnect()
        returncode = process.poll()
        if returncode is not None:
            raise RuntimeError(f"QEMU exited during startup (status {returncode})")
        self._serial_process = process
        self._notify_serial_change()

        await self._post_boot()

    async def _post_boot(self) -> None:
        """Run once the VM is up, on every power-on; a no-op here.

        Override this in a subclass for work that has to follow each boot, for example waiting for the
        guest's SSH and configuring it. The serial console is already live when this runs, so its
        progress can be watched there. It runs under the power lock, so an `off()` waits for it, and
        an exception from it fails `on()` and stops the VM, exactly like a failed startup.
        """

    async def _build_cmdline(self) -> list[str]:  # noqa: C901
        """Return the QEMU command line for the next boot, before `_wrap_command`.

        Override this in a subclass to add to the command line, calling `super()` first; pass any
        `-device` you add through `self.parent._device()` so the machine-wide rules (`msix`) reach it.
        Note that it is not pure: it resizes the root disk when `disk_size` asks for it, creates blank
        `disks` that do not exist yet, and creates the cloud-init CIDATA directory that lives until
        power-off.
        """
        parent = self.parent

        root = parent.validate_partition("root", use_default_partitions=True)
        bios = parent.validate_partition("bios", use_default_partitions=True)

        # AIB aboot images boot over the mmio transport via a u-boot "bios" whose DTB (e.g.
        # qemu-tcg.dtb) hardcodes a 4G memory layout. A smaller -m silently fails to boot, so fail
        # loudly instead. Only with that firmware: mmio itself has no such limit (x86 microvm, or
        # an arm virt machine booting its own kernel, run in far less).
        has_bios = bios.exists() or parent._runtime_firmware_path(bios)
        if parent.virtio_transport == "mmio" and has_bios and parent._parse_size(parent.mem) < 4 * 1024**3:
            raise RuntimeError(
                f"virtio_transport='mmio' with a bios boots AIB aboot images, whose DTB hardcodes a 4G "
                f"memory layout; mem={parent.mem} is too small - set mem to at least 4G."
            )
        ovmf_code = parent.validate_partition("OVMF_CODE.fd", use_default_partitions=True)
        ovmf_vars = parent.validate_partition("OVMF_VARS.fd", use_default_partitions=True)
        kernel = parent.validate_partition("kernel", use_default_partitions=True)
        initrd = parent.validate_partition("initrd", use_default_partitions=True)
        dtb = parent.validate_partition("dtb", use_default_partitions=True)

        accel = parent._resolved_accel()
        node = await self._find_render_node() if parent.display.gl != "off" else None
        gl = parent._gl(node)
        if gl is None and parent._gles_may_be_headless():
            if await _headless_gles(parent._wrap_command(parent._env_prefix() + [parent._qemu_binary()])):
                gl = "es"
            else:
                self.logger.info("%s cannot render headless with OpenGL ES: the guest renders in software",
                                 parent._qemu_binary())
        cpu = parent.cpu
        if cpu is None:
            match accel, parent.arch:
                case ("kvm" | "hvf"), _:
                    cpu = "host"
                case _, "aarch64":
                    cpu = "cortex-a57"
                case _, "x86_64":
                    cpu = "qemu64,+ssse3,+sse4.1,+sse4.2,+popcnt"

        cmdline = [
            parent._qemu_binary(),
            "-nodefaults",
            # Start paused: power-on continues the machine once QMP and the console are attached, so
            # the console sees the firmware's first line. A machine that ran first and was then reset
            # lost that output, and one whose firmware halts at once (an s390 or PA-RISC machine
            # with nothing to boot) had already stopped, where a reset leaves it in prelaunch.
            "-S",
            *parent._display_args(gl, node),
        ]

        if accel != "tcg" or parent.accel == "tcg":
            cmdline += ["-accel", accel]

        if machine := parent._resolved_machine():
            cmdline += ["-machine", machine]

        if cpu is not None:
            cmdline += ["-cpu", cpu]

        cmdline += [
            "-qmp",
            f"unix:{parent._qmp},server=on,wait=off",
            "-smp",
            str(parent.smp),
            "-m",
            parent.mem,
            "-vnc",
            f"unix:{parent._vnc}" + (f",share={parent.display.vnc_share}" if parent.display.vnc_share else ""),
            "-vga",
            parent.display.vga or "none",
            "-serial",
            f"unix:{parent._serial_socket},server=on,wait=off"
            if parent.launcher_socket
            else "pty",
        ]
        if parent.nic != "none":
            cmdline += [
                "-netdev",
                ",".join(
                    ["user", "id=eth0"]
                    + [
                        f"hostfwd={v.protocol}:{v.hostaddr}:{v.hostport}-:{v.guestport}"
                        for k, v in parent.hostfwd.items()
                    ]
                ),
            ]

        virtio_suffix = "device" if parent.virtio_transport == "mmio" else "pci"
        net_device = f"virtio-net-{virtio_suffix}" if parent.nic == "virtio-net" else parent.nic
        blk_device = f"virtio-blk-{virtio_suffix}"
        root_device = blk_device if parent.root_interface == "virtio-blk" else parent.root_interface

        devices = [] if parent.nic == "none" else [f"{net_device},netdev=eth0"]

        if gpu := parent._gpu_device(gl):
            devices.append(gpu)

        if _vsock_available():
            devices.append(f"vhost-vsock-pci,guest-cid={parent._cid}")

        for device in devices:
            cmdline += parent._device(device)

        if bios.exists() or parent._runtime_firmware_path(bios):
            cmdline += [
                "-bios",
                str(bios),
            ]

        if (ovmf_code.exists() or parent._runtime_firmware_path(ovmf_code)) and (
            ovmf_vars.exists() or parent._runtime_firmware_path(ovmf_vars)
        ):
            cmdline += [
                "-drive",
                f"file={ovmf_code},if=pflash,format=raw,unit=0,readonly=on",
                "-drive",
                f"file={ovmf_vars},if=pflash,format=raw,unit=1,snapshot=on,readonly=off",
            ]

        if kernel.exists() or parent._runtime_firmware_path(kernel):
            cmdline += ["-kernel", str(kernel)]
            if initrd.exists() or parent._runtime_firmware_path(initrd):
                cmdline += ["-initrd", str(initrd)]
            if dtb.exists() or parent._runtime_firmware_path(dtb):
                cmdline += ["-dtb", str(dtb)]
            if parent.append is not None:
                cmdline += ["-append", parent.append]
        elif parent.append is not None:
            raise RuntimeError("append is set but there is no kernel to pass it to; flash the kernel partition")

        if root.exists():
            image_driver, current_virtual_size = await self._image_info(root)

            # Resize disk if configured
            if parent.disk_size:
                requested = parent._parse_size(parent.disk_size)

                if requested < current_virtual_size:
                    raise RuntimeError(
                        f"Shrinking disk is not supported: current {ByteSize(current_virtual_size).human_readable()}, "
                        f"requested {parent.disk_size}"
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
                        parent._wrap_command(["qemu-img", "resize", str(root), str(requested)]),
                        stdout=PIPE,
                        stderr=PIPE,
                        check=False,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(f"Failed to resize disk: {proc.stderr.decode()}")

            cmdline += [
                "-blockdev",
                f"driver={image_driver},node-name=rootfs,file.driver=file,file.filename={_qemu_value(str(root))}",
                *parent._device(f"{root_device},drive=rootfs,bootindex=1"),
            ]

        # Named disks follow the root disk in the order they are configured, so on a virtio-blk guest
        # they enumerate as vdb, vdc, … after vda, ahead of the CIDATA disk.
        for name, disk in parent.disks.items():
            cmdline += await self._disk_args(name, disk, blk_device)

        # aboot images (mmio transport) boot via u-boot, whose bootcmd probes a
        # single virtio device (devnum=0). QEMU assigns virtio-mmio devices in
        # reverse command-line order, so a cloud-init CIDATA disk (vvfat, no GPT)
        # would take virtio 0 and shadow the real boot disk. Skip it, matching
        # `air --aboot`, which attaches no cidata (aboot images carry their
        # config baked in from the AIB manifest).
        if parent.cloud_init and parent.virtio_transport != "mmio":
            self._cidata = parent.cidata()

            cmdline += [
                "-blockdev",
                f"driver=vvfat,node-name=cidata,read-only=on,dir={self._cidata.name},label=CIDATA",
                *parent._device(f"{blk_device},drive=cidata"),
            ]

        for backend in parent.backends:
            cmdline += backend.args()

        for device in parent.devices:
            cmdline += parent._device(device if isinstance(device, str) else device.spec())

        return cmdline + list(parent.extra_args)

    async def _find_render_node(self) -> str | None:
        """The DRM render node for egl-headless, found where QEMU runs.

        In sidecar mode that is the runtime container, not this one: the exporter's container has no
        /dev/dri even when the runtime container has a GPU, so the probe runs through jumpstarter-exec.
        """
        parent = self.parent
        if parent.display.rendernode:
            return parent.display.rendernode
        if not parent.launcher_socket:
            return _render_node()
        probe = 'for n in /dev/dri/renderD*; do [ -r "$n" ] && [ -w "$n" ] && { echo "$n"; exit 0; }; done; exit 1'
        proc = await run_process(parent._wrap_command(["sh", "-c", probe]), stdout=PIPE, stderr=PIPE, check=False)
        return (proc.stdout.decode().strip() or None) if proc.returncode == 0 else None

    async def _image_info(self, path: Path) -> tuple[str, int]:
        """The block driver for the image at `path`, and its virtual size."""
        proc = await run_process(
            self.parent._wrap_command(["qemu-img", "info", "--output=json", str(path)]),
            stdout=PIPE,
            stderr=PIPE,
            check=False,
        )
        try:
            proc.check_returncode()
            info = json.loads(proc.stdout)
            image_format = info.get("format", "raw")
            virtual_size = info.get("virtual-size") or path.stat().st_size
            match image_format:
                case "raw" | "qcow2" | "qcow" | "vmdk":
                    return image_format, virtual_size
                case _:
                    raise ValueError(f"unsupported image format: {image_format}")
        except CalledProcessError:
            self.logger.warning("unable to detect image format of %s, assuming raw", path)
            return "raw", path.stat().st_size

    async def _disk_args(self, name: str, disk: Disk, blk_device: str) -> list[str]:
        """The `-blockdev` and `-device` of the named disk, creating it blank first if it has a size."""
        parent = self.parent
        path = parent.validate_partition(name, use_default_partitions=True)
        if not path.exists() and not parent._runtime_firmware_path(path):
            if disk.size is None:
                raise RuntimeError(f"disk {name!r} has no image at {path}: flash it, or give it a size to start blank")
            fmt = disk.format or "qcow2"
            proc = await run_process(
                parent._wrap_command(["qemu-img", "create", "-f", fmt, str(path), str(parent._parse_size(disk.size))]),
                stdout=PIPE,
                stderr=PIPE,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Failed to create disk {name!r}: {proc.stderr.decode()}")
            if parent.launcher_socket:
                # Created in the runtime container, as its (root) user: hand it to the exporter, which
                # flashes this partition later without root.
                proc = await run_process(
                    parent._wrap_command(["chown", f"{os.getuid()}:{os.getgid()}", str(path)]),
                    stdout=PIPE,
                    stderr=PIPE,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"Failed to hand disk {name!r} to the exporter: {proc.stderr.decode()}")
            image_driver = fmt
        elif disk.format is not None:
            image_driver = disk.format
        else:
            image_driver, _size = await self._image_info(path)

        node = f"disk-{name}"
        blockdev = f"driver={image_driver},node-name={node},file.driver=file,file.filename={_qemu_value(str(path))}"
        if disk.readonly:
            blockdev += ",read-only=on"
        driver = blk_device if disk.interface == "virtio-blk" else disk.interface
        spec = f"{driver},drive={node}" + _qemu_options(
            {"serial": disk.serial, "bootindex": disk.bootindex, **disk.options}
        )
        return ["-blockdev", blockdev, *parent._device(spec)]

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


@dataclass(kw_only=True)
class Qemu(Driver):
    """QEMU virtual machine management driver."""

    driver_type = "composite"

    #: The power child's class. A subclass of Qemu points this at its own QemuPower subclass to extend
    #: `_build_cmdline` or `_post_boot`; the console is built on the same instance, so it follows.
    power_class: ClassVar[type[QemuPower]] = QemuPower
    #: The flasher child's class, likewise: a subclass can accept its own image formats (a vendor
    #: update package, say) and write them to the partitions `validate_partition` names.
    flasher_class: ClassVar[type[QemuFlasher]] = QemuFlasher

    arch: str = field(default_factory=_host_arch)
    cpu: str | None = None

    #: The QEMU binary; unset runs qemu-system-<arch> from PATH. Point it at a custom build.
    qemu: str | None = None
    #: "auto" uses KVM on Linux, or Hypervisor.framework on macOS, when arch is the host's; TCG otherwise.
    accel: Literal["auto", "kvm", "hvf", "tcg"] = "auto"
    #: The -machine value, with any options, e.g. "virt,gic-version=3,highmem=on"; unset picks
    #: "virt" for aarch64 and "q35" for x86_64.
    machine: str | None = None
    #: MSI-X on every virtio-pci device, this driver's and those in `devices` alike. "off" makes them
    #: fall back to legacy INTx (`vectors=0`), which a nested KVM guest needs: MSI-X injection into an
    #: L2 guest is unreliable, and the boot hangs at a different point each time. "auto" turns it off
    #: only when KVM runs nested, so bare metal and HVF keep MSI-X.
    msix: Literal["auto", "on", "off"] = "auto"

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
    #: The device of the user-mode network that `hostfwd` forwards into: "virtio-net" (PCI or MMIO,
    #: following virtio_transport), any QEMU NIC model for a guest without virtio drivers (e.g.
    #: "e1000", "rtl8139", "sungem"), or "none" for no such network (then hostfwd must be empty).
    nic: str = "virtio-net"
    #: The device the root disk is attached with: "virtio-blk", or any QEMU block device for a guest or
    #: firmware that cannot use virtio (e.g. "ide-hd", "scsi-hd" with its controller in `devices`, "nvme").
    root_interface: str = "virtio-blk"

    #: The kernel command line, for a direct kernel boot: flash the "kernel" partition (and optionally
    #: "initrd" and "dtb"), or name them in default_partitions.
    append: str | None = None
    #: Disks after the root disk, attached in this order. Each is the flasher partition of its name.
    disks: dict[str, Disk] = field(default_factory=dict)
    #: Keep the disk images here instead of in a temporary directory, so they survive the exporter.
    storage_dir: str | None = None
    #: Attach the cloud-init NoCloud CIDATA disk that sets hostname, username and password. Turn it off
    #: for guests without cloud-init, where it is only an unexpected extra disk.
    cloud_init: bool = True
    display: Display = field(default_factory=Display)
    #: Host-side backends (-netdev, -chardev, -audiodev, -object), for the devices below to use.
    backends: list[Backend] = field(default_factory=list)
    #: Further guest devices: a Device, or a raw "-device" value such as "virtio-rng-pci".
    devices: list[Device | str] = field(default_factory=list)
    #: Arguments appended to the command line as they are: the escape hatch for anything not modelled.
    #: They bypass the device rules, msix included, so prefer `devices` for a -device.
    extra_args: list[str] = field(default_factory=list)
    #: Environment variables for QEMU, on top of the exporter's: e.g. where a self-contained build finds
    #: the libraries it loads at run time (DYLD_FALLBACK_LIBRARY_PATH for ANGLE's libEGL on macOS, which
    #: is loaded by name and so is never found through the binary's own load commands).
    env: dict[str, str] = field(default_factory=dict)

    #: What `flash oci://...` writes when no partition is named. "disk": the image's disk layer, to
    #: root. "partitions": every partition the image annotates, each to the partition of that name;
    #: for machines whose kernel, disks or firmware ship as separate images in one artifact.
    oci_layout: Literal["disk", "partitions"] = "disk"
    #: Renames for image partitions with oci_layout: partitions, e.g. {"rootfs": "root"}; null leaves a
    #: partition out (e.g. {"vbmeta": null}, for one this machine has no use for).
    partition_map: dict[str, str | None] = field(default_factory=dict)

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

        self._validate_config()

        power = self.power_class(parent=self)
        self.children["power"] = power
        self.children["flasher"] = self.flasher_class(parent=self)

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

    def _validate_config(self) -> None:
        """Check and normalise the configuration, as it arrives from YAML or a provisioner's JSON."""
        self.hostfwd = {k: Hostfwd.model_validate(v) for k, v in self.hostfwd.items()}
        self.default_partitions = {k: Path(v) for k, v in self.default_partitions.items()}
        # Qemu is a plain dataclass, so nothing else checks its fields: a typo would otherwise reach
        # QEMU, or worse, silently fall through to a default (a string extra_args split into
        # characters, "MMIO" taken as pci). Exporter configs and provisioners pass plain YAML/JSON.
        for name, type_ in _FIELD_TYPES.items():
            value = getattr(self, name)
            if name == "msix":
                value = _switch(value)
            setattr(self, name, TypeAdapter(type_).validate_python(value))
        self.mem = str(self.mem)
        self.arch = {"arm64": "aarch64", "amd64": "x86_64", "AMD64": "x86_64"}.get(self.arch, self.arch)
        self.disks = {k: Disk.model_validate(v) for k, v in self.disks.items()}
        self.display = Display.model_validate(self.display)
        self.backends = TypeAdapter(list[Backend]).validate_python(self.backends)
        self.devices = TypeAdapter(list[Device | str]).validate_python(self.devices)
        if self.nic == "none" and self.hostfwd:
            raise ValueError("hostfwd forwards into the driver's user-mode network, which nic: none removes")
        for backend in self.backends:
            if backend.kind == "netdev" and backend.id == "eth0":
                raise ValueError("netdev id eth0 is the driver's own user-mode network; choose another id")
        for name in self.disks:
            if name in _RESERVED_PARTITIONS or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ValueError(f"invalid disk name: {name!r}")
        if self.storage_dir is not None:
            if self.launcher_socket:
                raise ValueError("storage_dir cannot be combined with launcher_socket, whose disks live on /disk")
            Path(self.storage_dir).mkdir(parents=True, exist_ok=True)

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
        """Directory for flashable guest disk images (root, bios, ...)."""
        if self.launcher_socket:
            work = Path(self._work_dir)
            # Production sidecar: shared volume for sockets, separate mount for guest disk.
            # Keep in sync with Go constants in exporterset/provisioners/qemu and disk packages.
            if work == Path("/shared"):
                return "/disk"
            return str(work)
        if self.storage_dir is not None:
            return self.storage_dir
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

    def _wrap_command(self, cmd: list[str]) -> list[str]:
        """Wrap a command with jumpstarter-exec for remote execution in sidecar mode."""
        if self.launcher_socket:
            return [
                str(Path(self._work_dir) / "jumpstarter-exec"),
                "exec", "--socket", self.launcher_socket, "--",
            ] + cmd
        return cmd

    def _resolved_accel(self) -> str:
        if self.accel != "auto":
            return self.accel
        if self.arch == _host_arch():
            if _kvm_available():
                return "kvm"
            # HVF exposes only the host CPU, so a configured CPU model (or firmware built for TCG,
            # which comes with one) keeps TCG.
            if platform.system() == "Darwin" and self.cpu in (None, "host"):
                return "hvf"
        return "tcg"

    def _resolved_machine(self) -> str | None:
        if self.machine is not None:
            return self.machine
        return {"aarch64": "virt", "x86_64": "q35"}.get(self.arch)

    def _msix_off(self) -> bool:
        match self.msix:
            case "off":
                return True
            case "on":
                return False
        # The hang it avoids (MSI-X injection into a nested guest wedging the boot) is the nested
        # arm64/GICv3 case. x86 guests on cloud VMs, which also run nested, keep MSI-X: turning it off
        # there would change their command line for nothing. Set msix: off to force it.
        return self.arch == "aarch64" and self._resolved_accel() == "kvm" and _nested_virt()

    def _device(self, spec: str) -> list[str]:
        """`-device spec`, with the machine-wide device rules applied: every `-device` goes through here."""
        driver = spec.split(",", 1)[0]
        if self._msix_off() and _VIRTIO_PCI.match(driver) and ",vectors=" not in f",{spec}":
            spec += ",vectors=0"
        return ["-device", spec]

    def _qemu_binary(self) -> str:
        return self.qemu or f"qemu-system-{self.arch}"

    def _env_prefix(self) -> list[str]:
        """`env NAME=value ...` for the configured environment, in front of QEMU: the same where QEMU runs
        here as through jumpstarter-exec, which passes its command and not this process's environment."""
        return ["env", *(f"{name}={value}" for name, value in self.env.items())] if self.env else []

    def _gl(self, node: str | None) -> str | None:
        """The GL mode to render with (QEMU's gl= value), or None for none, given the render node found
        where QEMU runs. "auto" on macOS is decided by _gles_may_be_headless and a probe of the QEMU."""
        mode = self.display.gl
        if mode == "off":
            return None
        if mode != "auto":
            return mode
        # Sidecar mode runs QEMU in a Linux runtime container, whatever the exporter's platform.
        if (platform.system() == "Linux" or self.launcher_socket is not None) and node is not None:
            return "on"
        return None

    def _gles_may_be_headless(self) -> bool:
        """Whether "auto" should ask this QEMU for headless OpenGL ES: on macOS, run here."""
        return self.display.gl == "auto" and platform.system() == "Darwin" and self.launcher_socket is None

    def _display_args(self, gl: str | None, node: str | None) -> list[str]:
        # Headless means no local window; the picture is still served on VNC. That is -display none,
        # not -nographic, which also tells the firmware there is no display (fw_cfg "nographic"):
        # OpenBIOS then never draws on the GPU and keeps its console on serial. -nographic's other
        # effects (serial and monitor on stdio) do not apply here, with -nodefaults and -serial set.
        if not gl:
            return ["-display", "none"]
        # egl-headless renders on the host GPU and copies each frame to the VNC server.
        options = (f",gl={gl}" if gl != "on" else "") + (f",rendernode={node}" if node else "")
        return ["-display", "egl-headless" + options]

    def _gpu_device(self, gl: str | None) -> str | None:
        if self.display.vga is not None:
            return None  # the machine's own adapter, from -vga
        device = self.display.device or ("virtio-gpu-gl-pci" if gl else "virtio-gpu-pci")
        if device == "none":
            return None
        if device.split(",", 1)[0].startswith("virtio-gpu"):
            device += _qemu_options({"xres": self.display.xres, "yres": self.display.yres})
        return device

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
            case "bios" | "kernel" | "initrd" | "dtb":
                path = Path(self._disk_dir) / partition
            case _ if partition in self.disks:
                path = Path(self._disk_dir) / partition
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
