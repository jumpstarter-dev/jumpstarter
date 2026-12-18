import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

from anyio import BrokenResourceError, create_memory_object_stream, get_cancelled_exc_class, sleep, to_thread

# pyserial-asyncio returns asyncio streams, and anyio adapts those only in its private backend.
from anyio._backends._asyncio import StreamReaderWrapper, StreamWriterWrapper  # noqa: TID251
from anyio.abc import (
    ByteReceiveStream,
    ByteSendStream,
    ObjectReceiveStream,
    ObjectSendStream,
    ObjectStream,
)
from serial import SerialException, serial_for_url
from serial_asyncio import SerialTransport, open_serial_connection

from jumpstarter.driver import Driver, export
from jumpstarter.streams.fanout import FanOutStreamMixin, StreamFanOut

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# What closing a failed port raises: pyserial passes termios errors through as they are.
_CLOSE_ERRORS: tuple[type[Exception], ...] = (OSError,) if termios is None else (OSError, termios.error)

LOOP = "loop://"
# The fan-out hold that release() places and acquire() lifts.
_RELEASED = "released"


@dataclass(kw_only=True)
class AsyncSerial(ObjectStream[bytes]):
    """A serial port as a byte stream, optionally throttled to ``cps`` characters per second."""

    reader: ObjectReceiveStream[bytes] | ByteReceiveStream
    writer: ObjectSendStream[bytes] | ByteSendStream
    cps: float | None = None  # characters per second throttling; None or 0 disables it

    async def send(self, item: bytes):
        try:
            if self.cps is not None and self.cps > 0:
                await self._send_throttled(item, 1.0 / self.cps)
            else:
                await self.writer.send(item)
        except (SerialException, ConnectionError) as exc:
            raise BrokenResourceError from exc

    async def _send_throttled(self, item: bytes, delay_per_char: float):
        for i in range(len(item)):
            if i:
                await sleep(delay_per_char)
            await self.writer.send(item[i : i + 1])

    async def receive(self):
        return await self.reader.receive()

    async def send_eof(self):
        pass  # A serial line has no half-close.

    async def aclose(self):
        try:
            await self.writer.aclose()
        finally:
            await self.reader.aclose()


@asynccontextmanager
async def open_serial_stream(
    url: str,
    baudrate: int,
    *,
    cps: float | None = None,
    on_open: Callable[[Any], None] | None = None,
) -> AsyncGenerator[AsyncSerial, None]:
    """Open a serial port as an AsyncSerial stream; on exit, wait until its fd is closed.

    transport.close() only schedules the close: pyserial-asyncio closes the fd in
    a later loop callback, which wait_closed() waits for. A fan-out hold returns
    once this does, so another process (esptool, say) never opens the tty while
    we still read from it.

    Before that, the port sends what is still queued, as closing it always has,
    but the wait is off the event loop: pyserial-asyncio would wait in tcdrain()
    on the loop, and a stalled port (hardware flow control held off, a PTY nobody
    reads on macOS) never drains. If the caller stops waiting, as the fan-out does
    after its close timeout, the rest is dropped and the fd closes on the next
    loop iteration.
    """
    reader, writer = await open_serial_connection(url=url, baudrate=baudrate)
    transport = cast(SerialTransport, writer.transport)
    try:
        writer.transport.set_write_buffer_limits(high=4096, low=0)
        if on_open is not None:
            on_open(getattr(writer.transport, "serial", None))
        yield AsyncSerial(reader=StreamReaderWrapper(reader), writer=StreamWriterWrapper(writer), cps=cps)
    finally:
        try:
            if not transport.is_closing():  # A failed port is closing itself already.
                try:
                    await writer.drain()
                    await to_thread.run_sync(transport.serial.flush, abandon_on_cancel=True)
                except get_cancelled_exc_class():
                    transport.abort()  # Closes the port on the next loop iteration, where it
                    transport.serial.reset_output_buffer()  # would otherwise wait for this output.
                    raise
                finally:
                    if not transport.is_closing():
                        writer.close()
            await writer.wait_closed()
        except _CLOSE_ERRORS:
            # The port failed (unplugged, say); its fd is closed all the same.
            logger.debug("Closing %s failed", url, exc_info=True)


@dataclass(kw_only=True)
class PySerial(FanOutStreamMixin, Driver):
    driver_type = "serial"

    url: str
    baudrate: int = field(default=115200)
    check_present: bool = field(default=True)
    cps: float | None = field(default=None)  # characters per second throttling
    disable_hupcl: bool = field(default=False)
    always_on: bool = field(default=False)

    def __post_init__(self):
        super().__post_init__()
        if self.check_present and self.url != LOOP:
            with serial_for_url(self.url, baudrate=self.baudrate):
                pass
        self._fanout = StreamFanOut(self._open_source, always_on=self.always_on)

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_pyserial.client.PySerialClient"

    def _maybe_disable_hupcl(self, serial_port: Any):
        """Disable HUPCL to avoid MCU reset on serial port close when supported."""
        if not self.disable_hupcl or os.name != "posix" or termios is None:
            return

        if serial_port is None:
            self.logger.warning("disable_hupcl is enabled but serial transport has no serial handle")
            return

        try:
            fd = serial_port.fileno()
            attrs = termios.tcgetattr(fd)
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            self.logger.info("Disabled HUPCL on %s", self.url)
        except (AttributeError, OSError, TypeError):
            self.logger.warning("Failed to disable HUPCL on %s", self.url)

    @asynccontextmanager
    async def _open_source(self) -> AsyncGenerator[ObjectStream[bytes], None]:
        cps_info = f", cps: {self.cps}" if self.cps is not None else ""
        self.logger.info("Connecting to %s, baudrate: %d%s", self.url, self.baudrate, cps_info)

        if self.url == LOOP:
            tx, rx = create_memory_object_stream[bytes](32)  # type: ignore[call-overload]
            async with AsyncSerial(reader=rx, writer=tx, cps=self.cps) as stream:
                yield stream
            return

        async with open_serial_stream(
            self.url, self.baudrate, cps=self.cps, on_open=self._maybe_disable_hupcl
        ) as stream:
            yield stream
        self.logger.info("Disconnected from %s", self.url)

    @export
    async def release(self):
        """Close the tty so another process on the exporter (typically a
        flasher driver) can open it; returns once it is closed.

        Attached clients (connect/observe) stay attached and see nothing until
        acquire(), and clients can attach meanwhile. Input sent while released
        is discarded.
        """
        self.logger.info("Releasing %s", self.url)
        await self._fanout.hold(_RELEASED)

    @export
    async def acquire(self):
        """Reopen the tty previously released with release()."""
        self.logger.info("Acquiring %s", self.url)
        await self._fanout.unhold(_RELEASED)

    @asynccontextmanager
    async def released(self) -> AsyncGenerator[None, None]:
        """Keep the tty closed for the block, for another process on the exporter.

        For drivers that lend the port to a tool (a flasher, say). The hold is
        the block's own: neither acquire() nor another holder reopens the port
        before the block ends, and the block ending does not reopen it while
        release() or another holder keeps it closed.
        """
        self.logger.info("Lending %s", self.url)
        async with self._fanout.held():
            yield

    @export
    def close(self):
        """Boot every attached console client and release the write token.

        Client-callable recovery hook: use it to reclaim a console wedged or
        abandoned by another client. If this was the last client and
        ``always_on`` is false, the reader stops and the serial port closes.
        Closing a port can toggle DTR and reset some boards unless
        ``disable_hupcl`` is set. Leaving serving() at session end is the
        full teardown.
        """
        # FanOutStreamMixin.close() kicks clients + releases the token while
        # serving, and chains to Driver.close() at session teardown.
        super().close()

    @export
    def set_dtr(self, value: bool):
        """Set the DTR control signal."""
        s = serial_for_url(self.url, baudrate=self.baudrate)
        try:
            s.dtr = value
        finally:
            s.close()

    @export
    def set_rts(self, value: bool):
        """Set the RTS control signal."""
        s = serial_for_url(self.url, baudrate=self.baudrate)
        try:
            s.rts = value
        finally:
            s.close()
