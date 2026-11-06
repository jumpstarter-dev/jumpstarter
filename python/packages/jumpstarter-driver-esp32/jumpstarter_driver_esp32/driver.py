import contextlib
import gc
import logging
import math
import os
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

import esptool.cmds
from anyio import CancelScope, create_memory_object_stream, create_task_group, from_thread, to_thread
from anyio.abc import TaskGroup
from esptool.loader import ESPLoader
from esptool.logger import TemplateLogger, log
from esptool.util import flash_size_bytes
from jumpstarter_driver_opendal.driver import FlasherInterface

from jumpstarter.client.flasher import FlashPhase, FlashStatus
from jumpstarter.common.resources import PresignedRequestResource
from jumpstarter.driver import Driver, export
from jumpstarter.streams.encoding import Compression, create_decompressor

# Least time between two progress updates for one image. The first and the
# last update of each image are always sent.
PROGRESS_INTERVAL = 1.0

# Bytes a dump reads, and sends to the client, at a time: about 1.5 s of
# reading at 115200 baud, against one command round trip per read.
DUMP_CHUNK = 16 * 1024

_progress = threading.local()
_esptool_logger = logging.getLogger("esptool")


class _ExporterLogger(TemplateLogger):
    """Route esptool's output into the exporter.

    esptool reports through one process-wide logger. Write progress goes to
    the flash that a worker thread registered in ``_progress``; messages go
    to the ``esptool`` logger. It keeps no instance state, because esptool
    5.2 installs a logger by swapping the class of its own logger object.
    """

    def print(self, *args, **kwargs):
        message = " ".join(str(arg) for arg in args).strip()
        if message:
            _esptool_logger.info(message)

    def note(self, message: str):
        _esptool_logger.info(message)

    def warning(self, message: str):
        _esptool_logger.warning(message)

    def error(self, message: str):
        _esptool_logger.error(message)

    def stage(self, finish: bool = False):
        pass

    def progress_bar(self, cur_iter, total_iters, prefix="", suffix="", bar_length=30):
        callback = getattr(_progress, "callback", None)
        if callback is not None:
            callback(cur_iter, total_iters)

    def set_verbosity(self, verbosity: str):
        pass


log.set_logger(_ExporterLogger())


@dataclass(frozen=True)
class _Image:
    address: int
    data: bytes
    name: str

    def __str__(self) -> str:
        return f"{self.name} @ {self.address:#x}"


@dataclass(kw_only=True)
class Esp32Flasher(FlasherInterface, Driver):
    """ESP32 flasher driver for Jumpstarter.

    Requires a PySerial child driver named "serial" for serial port access.
    """

    baudrate: int = 115200
    flash_baudrate: int = 460800
    chip: str = "esp32"

    _flashes: TaskGroup = field(init=False, repr=False)

    @property
    def _serial(self):
        return self.children["serial"]

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_esp32.client.Esp32FlasherClient"

    @asynccontextmanager
    async def serving(self):
        """Run each flash in the session's task group (see ``_flash``)."""
        async with super().serving(), create_task_group() as self._flashes:
            yield

    def _connect_esp(self):
        port = self._serial.url
        self.logger.info("_connect_esp: releasing serial port %s via close()...", port)
        self._serial.close()
        self.logger.debug("_connect_esp: serial port released, calling esptool.detect_chip on %s", port)
        try:
            esp = esptool.cmds.detect_chip(
                port=port,
                baud=self.baudrate,
                connect_mode="default_reset",
                trace_enabled=False,
                connect_attempts=7,
            )
        except Exception as e:
            self.logger.debug("_connect_esp: detect_chip failed on %s", port)
            e.__traceback__ = None
            self._force_release_port(port)
            raise
        self.logger.debug("_connect_esp: connected to %s", esp.get_chip_description())  # ty: ignore[missing-attribute]
        return esp

    def _close_esp(self, esp):
        port_path = None
        with contextlib.suppress(Exception):
            if hasattr(esp, "_port") and esp._port:
                port_path = getattr(esp._port, "portstr", None) or getattr(esp._port, "name", None)
                esp._port.close()
                esp._port = None
        if port_path:
            self._force_release_port(port_path)

    def _force_release_port(self, port: str):
        """Force-close any leaked file descriptors pointing to the serial port.

        Scans /proc/self/fd/ for symlinks resolving to the port device and
        closes them. This handles cases where esptool's internal objects
        (ESPLoader, slip_reader generator, exception chains) keep the fd alive.
        """
        gc.collect()
        try:
            real_port = os.path.realpath(port)
        except (OSError, ValueError):
            return
        fd_dir = "/proc/self/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            return
        for fd_name in fds:
            try:
                fd_path = os.path.realpath(os.path.join(fd_dir, fd_name))
                if fd_path == real_port:
                    fd_num = int(fd_name)
                    os.close(fd_num)
                    self.logger.debug("_force_release_port: closed leaked fd %d for %s", fd_num, port)
            except (OSError, ValueError):
                continue

    @contextmanager
    def _stub_session(self, baudrate: int) -> Generator[Any, None, None]:
        """Connect, load the flasher stub and switch to ``baudrate``.

        The chip is reset into its application once the body succeeds.
        """
        esp = self._connect_esp()
        try:
            esp = esp.run_stub()
            esp.change_baud(baudrate)
            yield esp
            esp.hard_reset()
        finally:
            self._close_esp(esp)

    def _write_image(
        self,
        esp,
        image: _Image,
        *,
        skip_unchanged: bool,
        report: Callable[[FlashStatus], None],
        step: int,
        steps: int,
    ) -> bool:
        """Write one image; return False when it already matched the flash."""
        written = False
        last_report: float | None = None

        def status(message: str, progress: float | None) -> FlashStatus:
            return FlashStatus(
                phase=FlashPhase.STEP,
                message=message,
                step_index=step,
                total_steps=steps,
                step_name=str(image),
                progress=progress,
            )

        def on_progress(done: int, total: int):
            nonlocal written, last_report
            written = True
            now = time.monotonic()
            if done < total and last_report is not None and now - last_report < PROGRESS_INTERVAL:
                return
            last_report = now
            report(status("writing", done / total))

        _progress.callback = on_progress
        try:
            esptool.cmds.write_flash(esp, [(image.address, image.data)], skip_flashed=skip_unchanged)
        finally:
            _progress.callback = None
        # esptool reports no progress for an image it skipped as already flashed
        if not written:
            report(status("unchanged, not rewritten", None))
        return written

    def _write_images(self, esp, images: list[_Image], *, skip_unchanged: bool, report) -> int:
        """Write every image in order; return how many were left unchanged."""
        unchanged = 0
        for step, image in enumerate(images, 1):
            if not self._write_image(
                esp, image, skip_unchanged=skip_unchanged, report=report, step=step, steps=len(images)
            ):
                unchanged += 1
        return unchanged

    async def _receive(self, source) -> bytes:
        data = bytearray()
        async with self.resource(source) as res:
            async for chunk in res:
                data += chunk
        return bytes(data)

    @export
    async def flash(self, source, target: str | None = None):
        """Write one image at ``target`` (default 0x0).

        Kept for clients that predate ``flash_images``.
        """
        image = _Image(address=int(target or "0", 0), data=await self._receive(source), name="image")
        async for _ in self._flash([image], skip_unchanged=False):
            pass

    @export
    async def flash_images(
        self,
        source,
        layout: list[dict],
        compression: Compression | None = None,
        skip_unchanged: bool = True,
    ) -> AsyncGenerator[FlashStatus, None]:
        """Write several images in one esptool session, reporting progress.

        ``layout`` gives each image's ``address`` and ``name``, in order, and
        where it comes from: ``size`` bytes of ``source``, which carries those
        images back to back, or a ``url`` to download. Every image is
        decompressed with ``compression``. With ``skip_unchanged``, an image
        that already matches the flash is not rewritten.
        """
        upload = await self._receive(source)
        downloads = [await self._receive(_get(entry["url"])) for entry in layout if "url" in entry]
        images = _split_images(upload, layout, downloads, compression)
        async for status in self._flash(images, skip_unchanged):
            yield status

    async def _flash(self, images: list[_Image], skip_unchanged: bool) -> AsyncGenerator[FlashStatus, None]:
        """Write ``images`` in one esptool session, yielding progress as it goes."""
        # A failed write ends the stream with its exception, raised below
        send, receive = create_memory_object_stream[FlashStatus | Exception](math.inf)

        def report(status: FlashStatus):
            from_thread.run_sync(send.send_nowait, status)

        def work():
            with self._stub_session(self.flash_baudrate) as esp:
                report(FlashStatus(phase=FlashPhase.STEP, message=f"Connected to {esp.get_chip_description()}"))
                unchanged = self._write_images(esp, images, skip_unchanged=skip_unchanged, report=report)
            written = len(images) - unchanged
            report(
                FlashStatus(
                    phase=FlashPhase.COMPLETE,
                    message=f"Flashed {len(images)} image(s): {written} written, {unchanged} unchanged",
                )
            )

        async def run():
            with send:
                try:
                    await to_thread.run_sync(work)
                except Exception as e:  # noqa: BLE001 - raised in the reader's task below
                    send.send_nowait(e)

        # The session owns the write, not this generator: grpc.aio may finalize
        # the generator in another task, so no task group may stay open across
        # its yields.
        self._flashes.start_soon(run)
        with receive:
            try:
                async for update in receive:
                    if isinstance(update, Exception):
                        raise update
                    yield update
            finally:
                # If the client went away mid-flash, let the write finish so that
                # esptool lets go of the serial port before another call needs it.
                with CancelScope(shield=True):
                    async for _ in receive:
                        pass

    @export
    async def dump(self, target, partition: str | None = None):
        """Send the flash region ``partition`` to ``target`` as it is read.

        A read takes about 90 seconds a megabyte at 115200 baud: sending each
        chunk as it arrives lets the client's transfer bar follow it.
        """
        address, size = _parse_region(partition)
        async with self.resource(target) as res:

            def read():
                # Not at flash_baudrate: the stub streams a read without waiting
                # for the host, and a USB-serial bridge without flow control,
                # such as a CH340, drops bytes at 460800, failing the whole read.
                with self._stub_session(self.baudrate) as esp:
                    # Set up as esptool's read_flash command does. A flash chip
                    # it does not recognize keeps the stub's default size there too.
                    flash_size = esptool.cmds.detect_flash_size(esp)
                    if flash_size is not None:
                        esp.flash_set_parameters(flash_size_bytes(flash_size))
                    for offset in range(address, address + size, DUMP_CHUNK):
                        chunk = esp.read_flash(offset, min(DUMP_CHUNK, address + size - offset))
                        from_thread.run(res.send, chunk)

            await to_thread.run_sync(read)

    @export
    def get_chip_info(self) -> dict[str, str]:
        esp = self._connect_esp()
        try:
            mac = esp.read_mac()
            return {
                "chip": esp.get_chip_description(),
                "features": ", ".join(esp.get_chip_features()),
                "mac": ":".join(f"{b:02x}" for b in mac),
            }
        finally:
            self._close_esp(esp)

    @export
    def erase(self):
        with self._stub_session(self.flash_baudrate) as esp:
            esptool.cmds.erase_flash(esp)

    @export
    def hard_reset(self):
        """Hard reset the ESP32 via DTR/RTS toggle.

        On boards with the classic auto-program circuit (two cross-coupled NPN
        transistors), EN is only pulled low when DTR and RTS are in opposite
        states.  We must explicitly de-assert DTR (pin high) before asserting
        RTS (pin low) so that the pair (DTR=1, RTS=0) drives EN low.
        """
        self._serial.set_dtr(False)
        self._serial.set_rts(True)
        time.sleep(0.1)
        self._serial.set_rts(False)

    @export
    def enter_bootloader(self):
        """Enter ESP32 download mode via the classic auto-program circuit.

        Matches esptool's ClassicReset sequence: opposite DTR/RTS states drive
        EN and IO0 through cross-coupled NPN transistors.
        """
        self._serial.set_dtr(False)
        self._serial.set_rts(True)   # DTR=1, RTS=0 → EN low, IO0 high (reset)
        time.sleep(0.1)
        self._serial.set_dtr(True)
        self._serial.set_rts(False)  # DTR=0, RTS=1 → EN high, IO0 low (boot select)
        time.sleep(0.05)
        self._serial.set_dtr(False)  # DTR=1, RTS=1 → EN high, IO0 high (release)


def _get(url: str) -> dict:
    """A resource handle that has the exporter download ``url`` itself."""
    return PresignedRequestResource(headers={}, url=url, method="GET").model_dump(mode="json")


def _split_images(
    upload: bytes, layout: list[dict], downloads: list[bytes], compression: Compression | None
) -> list[_Image]:
    """Build the images ``layout`` describes, in order.

    Entries with a ``url`` take the next of ``downloads``; the others take
    the next ``size`` bytes of ``upload``. Each image is decompressed on its
    own: concatenated compressed files do not decompress as one stream.

    Numbers in ``layout`` arrive as floats: driver call arguments travel as
    protobuf ``Value``, which has no integer type.
    """
    images = []
    offset = 0
    remaining = iter(downloads)
    for entry in layout:
        if "url" in entry:
            data = next(remaining)
        else:
            size = int(entry["size"])
            data = upload[offset : offset + size]
            offset += size
        if compression is not None:
            data = create_decompressor(Compression(compression)).decompress(data)
        image = _Image(address=int(entry["address"]), data=data, name=entry["name"])
        if not image.data:
            # esptool would skip it with a warning, as if it matched the flash
            raise ValueError(f"{image} is empty")
        images.append(image)
    if offset != len(upload):
        raise ValueError(f"received {len(upload)} bytes, but the images add up to {offset}")
    _check_no_overlap(images)
    return images


def _check_no_overlap(images: list[_Image]):
    """Refuse images that share a flash sector: writing one would erase part of the other.

    Mirrors the check the esptool CLI applies to its address/file pairs,
    which its write_flash() API leaves to the caller.
    """
    sector = ESPLoader.FLASH_SECTOR_SIZE
    previous = None
    end = 0
    for image in sorted(images, key=lambda image: image.address):
        if previous is not None and image.address & ~(sector - 1) < end:
            raise ValueError(f"{image} overlaps {previous}")
        end = (image.address + len(image.data) + sector - 1) & ~(sector - 1)
        previous = image


def _parse_region(partition: str | None) -> tuple[int, int]:
    if partition is None:
        return (0x0, 0x400000)
    if ":" in partition:
        addr_str, size_str = partition.split(":", 1)
        address, size = int(addr_str, 0), int(size_str, 0)
    else:
        address, size = int(partition, 0), 0x400000
    # dump reads range(address, address + size), which is empty for a size
    # below one: the dump would succeed with nothing in it.
    if address < 0 or size <= 0:
        raise ValueError(f"flash region {partition!r} needs an address of 0 or more and a size of 1 or more")
    return (address, size)
