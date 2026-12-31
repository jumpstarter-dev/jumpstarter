import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

from anyio import (
    BrokenResourceError,
    CancelScope,
    ClosedResourceError,
    Lock,
    create_memory_object_stream,
    get_cancelled_exc_class,
    notify_closing,
    sleep,
    to_thread,
    wait_readable,
    wait_writable,
)
from anyio.abc import (
    ByteReceiveStream,
    ByteSendStream,
    ObjectReceiveStream,
    ObjectSendStream,
    ObjectStream,
)
from serial import Serial, SerialException, serial_for_url

from jumpstarter.driver import Driver, export
from jumpstarter.streams.fanout import FanOutStreamMixin, StreamFanOut

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]

# What a failed port raises: pyserial passes termios errors through as they are.
_PORT_ERRORS: tuple[type[Exception], ...] = (OSError,) if termios is None else (OSError, termios.error)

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


@dataclass(kw_only=True)
class _SerialPort(ObjectStream[bytes]):
    """An open port, read and written as its fd becomes ready. Buffers nothing itself."""

    port: Serial
    # Held by a write or by the close, so they never overlap.
    _lock: Lock = field(default_factory=Lock, init=False)
    _closed: bool = field(default=False, init=False)

    async def receive(self) -> bytes:
        while True:
            await wait_readable(self.port)
            if data := self.port.read(4096):
                return data

    async def send(self, item: bytes) -> None:
        # Only one task may wait for an fd, and a new writer can arrive while the
        # last one's write still waits.
        async with self._lock:
            while item:
                if self._closed:
                    raise ClosedResourceError
                await wait_writable(self.port)  # pyserial's write() would spin until then.
                item = item[self.port.write(item) :]

    async def send_eof(self) -> None:
        pass  # A serial line has no half-close.

    async def aclose(self) -> None:
        """Send what is queued, for as long as the caller waits, then close the port.

        The close runs in a worker thread: while output is left it blocks in the
        kernel, on Linux for up to 30 s. Most USB adapters cannot drop it either.
        """
        if not self._closed:
            self._closed = True
            notify_closing(self.port)  # Ends a write that still waits.
        with CancelScope(shield=True):  # Brief: no write waits any more.
            await self._lock.acquire()
        try:
            if self.port.is_open:  # AsyncSerial closes its writer and its reader, and both are this port.
                await self._drain_and_close()
        finally:
            self._lock.release()

    async def _drain_and_close(self) -> None:
        try:
            with suppress(OSError):  # A failed port sends nothing more.
                while getattr(self.port, "out_waiting", 0):  # socket:// has no such queue.
                    await sleep(0.01)
        except get_cancelled_exc_class():
            with suppress(*_PORT_ERRORS):
                self.port.reset_output_buffer()
            raise
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(self.port.close)


@asynccontextmanager
async def open_serial_stream(
    url: str,
    baudrate: int,
    *,
    cps: float | None = None,
    on_open: Callable[[Serial], None] | None = None,
) -> AsyncGenerator[AsyncSerial, None]:
    """Open a serial port as an AsyncSerial stream; on exit, return once its fd is closed.

    A fan-out hold returns once this does, so another process (esptool, say)
    never opens the tty while we still read from it.
    """
    try:
        port = serial_for_url(url, baudrate=baudrate, timeout=0, write_timeout=0)
    except _PORT_ERRORS as exc:
        raise SerialException(*exc.args) from exc  # An OSError, so the fan-out tries again.
    async with _SerialPort(port=port) as stream:
        if on_open is not None:
            on_open(port)
        yield AsyncSerial(reader=stream, writer=stream, cps=cps)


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

        try:
            fd = serial_port.fileno()
            attrs = termios.tcgetattr(fd)
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            self.logger.info("Disabled HUPCL on %s", self.url)
        except (AttributeError, TypeError, *_PORT_ERRORS):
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
        is discarded. Any client's acquire() ends the release, even one still
        waiting for the tty to close; a driver lends the port with released().
        """
        self.logger.info("Releasing %s", self.url)
        self._fanout.hold(_RELEASED)
        await self._fanout.wait_closed()

    @export
    async def acquire(self):
        """Reopen the tty previously released with release()."""
        self.logger.info("Acquiring %s", self.url)
        self._fanout.unhold(_RELEASED)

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
