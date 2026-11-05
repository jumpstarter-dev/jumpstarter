import contextlib
import gc
import os
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import esptool.cmds
from anyio import to_thread
from anyio.streams.file import FileReadStream, FileWriteStream
from jumpstarter_driver_opendal.driver import FlasherInterface

from jumpstarter.driver import Driver, export


@dataclass(kw_only=True)
class Esp32Flasher(FlasherInterface, Driver):
    """ESP32 flasher driver for Jumpstarter.

    Requires a PySerial child driver named "serial" for serial port access.
    """

    baudrate: int = 115200
    flash_baudrate: int = 460800
    chip: str = "esp32"

    @property
    def _serial(self):
        return self.children["serial"]

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_esp32.client.Esp32FlasherClient"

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

    @export
    async def flash(self, source, target: str | None = None):
        address = int(target or "0", 0)
        with _temporary_filename() as filename:
            async with await FileWriteStream.from_path(filename) as stream, self.resource(source) as res:
                async for chunk in res:
                    await stream.send(chunk)

            def _do_flash():
                with self._stub_session(self.flash_baudrate) as esp, open(filename, "rb") as f:
                    esptool.cmds.write_flash(esp, [(address, f)])

            await to_thread.run_sync(_do_flash)

    @export
    async def dump(self, target, partition: str | None = None):
        address, size = _parse_region(partition)
        with _temporary_filename() as filename:

            def _do_read():
                # Not at flash_baudrate: the stub streams a read without waiting
                # for the host, and a USB-serial bridge without flow control,
                # such as a CH340, drops bytes at 460800, failing the whole read.
                with self._stub_session(self.baudrate) as esp:
                    esptool.cmds.read_flash(esp, address, size, filename)

            await to_thread.run_sync(_do_read)

            async with await FileReadStream.from_path(filename) as stream, self.resource(target) as res:
                async for chunk in stream:
                    await res.send(chunk)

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


def _parse_region(partition: str | None) -> tuple[int, int]:
    if partition is None:
        return (0x0, 0x400000)
    if ":" in partition:
        addr_str, size_str = partition.split(":", 1)
        return (int(addr_str, 0), int(size_str, 0))
    return (int(partition, 0), 0x400000)


@contextmanager
def _temporary_filename():
    fd, name = tempfile.mkstemp()
    os.close(fd)
    try:
        yield name
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass
