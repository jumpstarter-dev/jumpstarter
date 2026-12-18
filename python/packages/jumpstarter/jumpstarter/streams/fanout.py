from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import AsyncGenerator, Callable, Hashable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import assert_never, override

import anyio
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from anyio.abc import ObjectStream, TaskGroup
from anyio.from_thread import run_sync as run_sync_from_thread
from anyio.lowlevel import checkpoint

from jumpstarter.common.cancel import run_shielded
from jumpstarter.common.exceptions import CONSOLE_IN_USE_MARKER, JumpstarterException
from jumpstarter.driver.decorators import export, exportstream

logger = logging.getLogger(__name__)

# Max time an attach_*() call waits for the reader to open the source before
# giving up, so a hung source_factory can't wedge an attach (or the write token).
_SOURCE_READY_TIMEOUT = 30.0

# Max time to wait for the source to close when the reader stops, so a source
# whose close hangs can't wedge a detach, a hold or the end of a session.
_SOURCE_CLOSE_TIMEOUT = 5.0

# Bytes buffered for each client, and kept as scrollback for a new observer.
_BUFFER_BYTES = 65536

# Delay before reopening a source that ended or failed, doubling up to the max.
_RECONNECT_BACKOFF = 0.1
_RECONNECT_BACKOFF_MAX = 5.0


class ExclusiveSessionActive(JumpstarterException):
    """Another client holds the write token.

    The exporter cannot see an authenticated client identity for a driver
    stream (the router stream carries no principal), so the holder is not
    named here. Attributing the token to a specific client requires the
    controller to plumb the dialing client's name through Dial/Listen; until
    then the message is deliberately identity-free rather than misleading.
    """

    def __init__(self):
        # Prefix a stable machine marker so the CLI can recognize this rejection
        # by token (plus the FAILED_PRECONDITION gRPC code) rather than by the
        # human wording; the CLI strips the marker before display.
        super().__init__(f"{CONSOLE_IN_USE_MARKER} Console in use by another client. Use --observe or release-console.")


class WriteTokenRevokedError(JumpstarterException):
    """Write token was revoked via release_console."""


class ReadOnlyStreamError(JumpstarterException):
    """Write attempted on an observer stream."""


class SourceHeld(Exception):
    """Raised by a source to close itself and stay closed until ``unhold(reason)``.

    For a source that knows it is gone rather than failed, so that reopening it
    would reach nothing, or the wrong device. The reader stops as if
    ``hold(reason)`` had been called: clients stay attached and see nothing.
    """

    def __init__(self, reason: Hashable) -> None:
        super().__init__(str(reason))
        self.reason = reason


class ClientBuffer:
    """One client's pending output, bounded in bytes.

    push() never blocks the reader: past the bound it drops the oldest chunks,
    and the next pull() says how many bytes were lost.
    """

    def __init__(self, max_bytes: int = _BUFFER_BYTES) -> None:
        self._buf: deque[bytes] = deque()
        self._max_bytes = max_bytes
        self._current_bytes = 0
        self._dropped_bytes = 0
        self._event = anyio.Event()
        self._closed = False

    def push(self, data: bytes) -> None:
        while self._buf and self._current_bytes + len(data) > self._max_bytes:
            dropped = self._buf.popleft()
            self._current_bytes -= len(dropped)
            self._dropped_bytes += len(dropped)
        self._buf.append(data)
        self._current_bytes += len(data)
        self._event.set()

    async def pull(self) -> bytes:
        """Wait for data; once closed and drained, raise EndOfStream."""
        while not self._buf:
            if self._closed:
                raise EndOfStream
            self._event = anyio.Event()
            await self._event.wait()
        data = self._buf.popleft()
        self._current_bytes -= len(data)
        if self._dropped_bytes:
            data = f"\r\n[{self._dropped_bytes} bytes dropped]\r\n".encode() + data
            self._dropped_bytes = 0
        return data

    def close(self) -> None:
        """End the client's stream after what it has not read yet."""
        self._closed = True
        self._event.set()


class _ClientStream(ObjectStream[bytes]):
    """A client's end of the fan-out. It ends (EndOfStream) when the client is kicked."""

    def __init__(self, fanout: StreamFanOut, buffer: ClientBuffer) -> None:
        self._fanout = fanout
        self._buffer = buffer

    async def receive(self) -> bytes:
        return await self._buffer.pull()

    async def send_eof(self) -> None:
        pass

    async def aclose(self) -> None:
        await self._fanout._detach(self._buffer)


class ExclusiveStream(_ClientStream):
    """Read+write stream for the write token holder.

    While the source is not open (held, not yet opened, or being reopened after
    it failed) what it sends is discarded, like typing on an unplugged serial
    line, and never replayed.
    """

    async def send(self, item: bytes) -> None:
        # Allow cancellation before reading the token and the phase, even when
        # there is no I/O to await.
        await checkpoint()
        if self._buffer is not self._fanout._writer:
            raise WriteTokenRevokedError("write token revoked")
        if (source := self._fanout._source) is not None:
            try:
                await source.send(item)
            except (BrokenResourceError, ClosedResourceError):
                # The reader sees the source fail too and reopens it. A write
                # that may have partly gone out is never retried.
                pass


class ObserverStream(_ClientStream):
    """Read-only stream for observers."""

    @override
    async def send(self, item: bytes) -> None:
        raise ReadOnlyStreamError("observer stream is read-only")


@dataclass(eq=False, slots=True)
class _Reader:
    """One run of the reader task."""

    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    settled: anyio.Event = field(default_factory=anyio.Event)
    """Set once the source first opened, or the reader ended before it did. Attaching waits for it."""
    done: anyio.Event = field(default_factory=anyio.Event)


@dataclass(frozen=True, slots=True)
class _Running:
    """running() is open: its task group, and the event loop thread that owns the fan-out."""

    tasks: TaskGroup
    thread: int


@dataclass(frozen=True, slots=True)
class ReaderStopped:
    """No reader runs: no client wants one, or the source is held."""


@dataclass(frozen=True, slots=True)
class ReaderOpening:
    """The reader is opening the source, for the first time or after it ended or failed."""

    reader: _Reader


@dataclass(frozen=True, slots=True)
class ReaderConnected:
    """The source is open and the reader hands what it reads to every client."""

    reader: _Reader
    source: ObjectStream[bytes]


ReaderPhase = ReaderStopped | ReaderOpening | ReaderConnected


class StreamFanOut:
    """Fan out a source stream to one exclusive writer and any number of observers.

    A reader task, run in the task group of ``running()``, opens the source
    through the factory and pushes every chunk into each attached client's
    bounded buffer, so it never waits on a slow client. When the source ends or
    fails it tells the clients, and reopens it after a backoff.

    The reader runs while a client wants it and nothing holds the source:

    - The first attach starts it. Without ``always_on`` it stops when the last
      client leaves; with it, it runs on until ``running()`` ends.
    - ``hold(reason)`` closes the source and keeps it closed until every reason
      is lifted with ``unhold(reason)``: while another process uses the port,
      say, or while the device behind it is off. Clients stay attached through
      a hold and see nothing; what the writer sends meanwhile is discarded.
    - A source that raises ``SourceHeld(reason)`` holds itself closed the same way.
    - ``held()`` holds it for a block, with a hold no other caller can lift.

    ``source_factory`` opens the source as an async context manager. Stopping
    the reader cancels it, and the next reader opens the source only once the
    last one has closed it, so opening and closing must honor cancellation.
    Closing is cancelled after ``_SOURCE_CLOSE_TIMEOUT``.
    """

    def __init__(
        self,
        source_factory: Callable[[], AbstractAsyncContextManager[ObjectStream[bytes]]],
        *,
        always_on: bool = True,
        source_ready_timeout: float = _SOURCE_READY_TIMEOUT,
    ) -> None:
        self._source_factory = source_factory
        self._always_on = always_on
        self._source_ready_timeout = source_ready_timeout

        self._phase: ReaderPhase = ReaderStopped()
        self._holds: set[Hashable] = set()
        # With always_on, the first attach keeps the reader wanted until running() ends.
        self._pinned = False
        self._running: _Running | None = None
        self._lock = anyio.Lock()
        self._writer: ClientBuffer | None = None
        self._observers: set[ClientBuffer] = set()
        self._scrollback: deque[bytes] = deque()
        self._scrollback_bytes = 0

    @property
    def active(self) -> bool:
        """Whether running() is open."""
        return self._running is not None

    @property
    def _source(self) -> ObjectStream[bytes] | None:
        phase = self._phase
        match phase:
            case ReaderConnected(source=source):
                return source
            case ReaderStopped() | ReaderOpening():
                return None
            case _:
                assert_never(phase)

    def _clients(self) -> list[ClientBuffer]:
        return [*self._observers] if self._writer is None else [*self._observers, self._writer]

    def _in_use(self) -> bool:
        """Whether a client wants the reader: one is attached, or always_on and one has been."""
        return self._pinned or self._writer is not None or bool(self._observers)

    def _record(self, data: bytes) -> None:
        self._scrollback.append(data)
        self._scrollback_bytes += len(data)
        while self._scrollback_bytes > _BUFFER_BYTES:
            self._scrollback_bytes -= len(self._scrollback.popleft())

    def _clear_scrollback(self) -> None:
        self._scrollback.clear()
        self._scrollback_bytes = 0

    def _broadcast(self, data: bytes) -> None:
        for buf in self._clients():
            buf.push(data)

    async def _read(self, reader: _Reader) -> None:
        """Hand the source's output to every client, reopening the source when it ends or fails."""
        backoff = _RECONNECT_BACKOFF
        reopening = False
        while True:
            # The one place the reader decides to open the source, however the last
            # one ended: a source that held itself stays closed even if its close
            # then failed. This waits inside reader.scope: _stop_reader holds _lock
            # while it waits for the reader, and must be able to cancel this wait.
            async with self._lock:
                if self._holds or not self._in_use():
                    return
            recorded_hold = False
            try:
                async with self._open_source() as source:
                    if reopening:
                        self._broadcast(b"[reconnected]\r\n")
                    self._phase = ReaderConnected(reader, source)
                    backoff = _RECONNECT_BACKOFF
                    reader.settled.set()
                    try:
                        async for data in source:
                            self._record(data)
                            self._broadcast(data)
                    except SourceHeld as held:
                        # Record the hold synchronously before _open_source() awaits
                        # stack.aclose(), so an unhold() arriving during teardown can
                        # lift it instead of being overwritten afterwards.
                        self._holds.add(held.reason)
                        recorded_hold = True
                        raise
                    finally:
                        # Stop new writes before the source's asynchronous
                        # teardown can yield control with a failed port.
                        self._phase = ReaderOpening(reader)
                logger.warning("Source ended; discarding input and reopening it in %.1fs", backoff)
            except SourceHeld as held:
                logger.info("Source closed itself until %r is lifted: %s", held.reason, held.__cause__)
                if not recorded_hold:
                    self._holds.add(held.reason)
                # Reopened at once if an unhold() lifted the hold while the source was closing.
                reopening = False
                continue
            except (OSError, BrokenResourceError, ClosedResourceError) as e:
                logger.warning(
                    "Source failed (%s: %s); discarding input and reopening it in %.1fs", type(e).__name__, e, backoff
                )
                self._broadcast(f"[disconnected: {e}, reconnecting...]\r\n".encode())
            reopening = True
            await anyio.sleep(backoff)
            backoff = min(backoff * 2, _RECONNECT_BACKOFF_MAX)

    @asynccontextmanager
    async def _open_source(self) -> AsyncGenerator[ObjectStream[bytes], None]:
        """Open the source and close it even while the reader is being cancelled.

        The teardown scope encloses the source, so a source that holds a cancel
        scope across its yield still exits its scopes in the order it entered them.
        """
        exc: BaseException | None = None
        with anyio.CancelScope() as teardown:
            stack = AsyncExitStack()
            source = await stack.enter_async_context(self._source_factory())
            try:
                yield source
            except BaseException as e:
                exc = e
                raise
            finally:
                teardown.shield = True
                teardown.deadline = anyio.current_time() + _SOURCE_CLOSE_TIMEOUT
                await stack.aclose()
        if teardown.cancelled_caught:
            logger.warning("Source did not close within %.0fs", _SOURCE_CLOSE_TIMEOUT)
            if exc is not None:
                raise exc
        if exc is None:
            await checkpoint()

    async def _run_reader(self, reader: _Reader) -> None:
        try:
            with reader.scope:
                try:
                    await self._read(reader)
                except Exception:
                    logger.exception("Reader failed unexpectedly; ending every client")
                    # End the clients' streams, so the failure shows, and let the
                    # next attach start a new reader. This stays inside
                    # reader.scope: _stop_reader holds _lock while it waits for
                    # the reader, and must be able to cancel this wait.
                    async with self._lock:
                        self.kick()
                        self._clear_scrollback()
        finally:
            self._phase = ReaderStopped()
            reader.settled.set()
            reader.done.set()

    def _start_reader(self) -> _Reader | None:
        """Return the running reader, starting it if a client wants it and nothing holds the source.

        Hold _lock.
        """
        phase = self._phase
        match phase:
            case ReaderOpening(reader=reader) | ReaderConnected(reader=reader):
                return reader
            case ReaderStopped():
                if self._holds or not self._in_use():
                    return None
                # Clients and the pin exist only inside running().
                assert self._running is not None
                reader = _Reader()
                self._phase = ReaderOpening(reader)
                self._running.tasks.start_soon(self._run_reader, reader)
                return reader
            case _:
                assert_never(phase)

    async def _stop_reader(self) -> None:
        """Stop the reader and wait until it has closed the source. Hold _lock."""
        phase = self._phase
        match phase:
            case ReaderStopped():
                return
            case ReaderOpening(reader=reader) | ReaderConnected(reader=reader):
                reader.scope.cancel()
                # Keep _lock until the source is closed even if gRPC cancels this handler.
                await run_shielded(reader.done.wait)
            case _:
                assert_never(phase)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[StreamFanOut, None]:
        """Run the reader for as long as this context is open.

        Leaving it ends every client and stops the reader, waiting for the
        source to close.
        """
        if self._running is not None:
            raise RuntimeError("StreamFanOut is already running")
        try:
            async with anyio.create_task_group() as tg:
                self._running = _Running(tg, threading.get_ident())
                try:
                    yield self
                finally:
                    self._running = None
                    self._pinned = False
                    self.kick()
                    tg.cancel_scope.cancel()
        finally:
            self._clear_scrollback()

    async def hold(self, reason: Hashable) -> None:
        """Close the source and keep it closed until ``unhold(reason)``.

        Returns once the source is closed. Clients stay attached and see nothing
        meanwhile; what the writer sends is discarded. Holding again for the
        same reason changes nothing.
        """
        async with self._lock:
            self._holds.add(reason)
            await self._stop_reader()

    async def unhold(self, reason: Hashable) -> None:
        """Lift a hold; once none is left, reopen the source if a client wants it."""
        async with self._lock:
            self._holds.discard(reason)
            self._start_reader()

    @asynccontextmanager
    async def held(self) -> AsyncGenerator[None, None]:
        """Hold the source closed for the block, with a hold of the caller's own.

        Any caller can lift a named hold, so two holders of one reason reopen
        the source under each other. Only leaving this block lifts its hold.
        """
        reason = object()
        try:
            await self.hold(reason)
            yield
        finally:
            await run_shielded(self.unhold, reason)

    def _join(self) -> _Reader | None:
        """Start the reader for a client that just joined, unless the source is held. Hold _lock."""
        self._pinned = self._pinned or self._always_on
        return self._start_reader()

    def _check_running(self) -> None:
        if self._running is None:
            raise RuntimeError("StreamFanOut is not running; attach inside running()")

    @asynccontextmanager
    async def _attached(self, buf: ClientBuffer, reader: _Reader | None) -> AsyncGenerator[None, None]:
        """Wait for the reader to first open the source, then hold the client attached.

        The wait is bounded, so a hung source_factory can't wedge the client.
        There is nothing to wait for while the source is held.
        """
        try:
            if reader is not None:
                with anyio.move_on_after(self._source_ready_timeout) as scope:
                    await reader.settled.wait()
                if scope.cancelled_caught:
                    raise TimeoutError(f"source not ready within {self._source_ready_timeout:.1f}s")
            yield
        finally:
            await run_shielded(self._detach, buf)

    @asynccontextmanager
    async def attach_exclusive(self) -> AsyncGenerator[ExclusiveStream, None]:
        """Attach with the write token. Yields an ExclusiveStream."""
        buf = ClientBuffer()
        async with self._lock:
            self._check_running()
            if self._writer is not None:
                raise ExclusiveSessionActive()
            self._writer = buf
            # New exclusive writer = new session. Clear stale scrollback so
            # observers who attach later see only output from this session.
            self._clear_scrollback()
            reader = self._join()

        async with self._attached(buf, reader):
            yield ExclusiveStream(self, buf)

    @asynccontextmanager
    async def attach_observer(self) -> AsyncGenerator[ObserverStream, None]:
        """Attach as a read-only observer, starting from the scrollback. Yields an ObserverStream."""
        buf = ClientBuffer()
        async with self._lock:
            self._check_running()
            for chunk in self._scrollback:
                buf.push(chunk)
            self._observers.add(buf)
            reader = self._join()

        async with self._attached(buf, reader):
            yield ObserverStream(self, buf)

    async def _detach(self, buf: ClientBuffer) -> None:
        """Remove a client. Without always_on, the last one to leave stops the reader."""
        async with self._lock:
            buf.close()
            if self._writer is buf:
                self._writer = None
            self._observers.discard(buf)
            if not self._in_use():
                await self._stop_reader()
                self._clear_scrollback()

    def release_write_token(self) -> None:
        """Take the write token from its holder, which stays attached as an observer.

        Its next write raises WriteTokenRevokedError.
        """
        if self._writer is not None:
            self._writer.push(b"\r\n[write token revoked]\r\n")
            self._observers.add(self._writer)
            self._writer = None

    def kick(self) -> None:
        """End every client's stream and free the write token.

        The reader keeps running through the kick itself. Without always_on it
        stops once the kicked clients' attach contexts unwind and _detach finds
        no client left (unless a new client attached first); closing a serial
        port may toggle DTR and reset the attached board. Leaving running() is
        the full teardown. Run on the event loop thread.
        """
        for buf in self._clients():
            buf.close()
        self._writer = None
        self._observers.clear()

    def on_loop_thread(self) -> bool:
        """Whether the caller runs on the event loop thread that running() is open on."""
        return self._running is not None and threading.get_ident() == self._running.thread

    def status(self) -> dict[str, bool | int]:
        """Return current fan-out status for diagnostics."""
        return {
            # The holder is not named: the router stream carries no client
            # principal (see ExclusiveSessionActive).
            "write_token_held": self._writer is not None,
            "observer_count": len(self._observers),
            "total_clients": len(self._clients()),
            "reader_running": isinstance(self._phase, ReaderConnected),
            "scrollback_bytes": self._scrollback_bytes,
        }


@dataclass(kw_only=True)
class FanOutStreamMixin:
    """Export a driver's StreamFanOut as a console.

    Provides connect() (exclusive), observe() (read-only), release_console()
    and console_status() as exported driver methods, and runs the fan-out
    while the session serves the driver. The driver creates ``self._fanout``
    in its ``__post_init__``.
    """

    _fanout: StreamFanOut = field(init=False, repr=False)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Imported here: driver/base.py loads this module, through the exporter
        # package, before Driver is defined.
        from jumpstarter.driver.base import Driver

        if Driver in cls.__mro__ and cls.__mro__.index(Driver) < cls.__mro__.index(FanOutStreamMixin):
            # Driver.serving() ends the super() chain, so the fan-out reader would never start.
            raise TypeError(f"{cls.__name__} must list FanOutStreamMixin before Driver")

    @asynccontextmanager
    async def serving(self) -> AsyncGenerator[None, None]:
        """Run the fan-out reader while the session serves this driver."""
        async with super().serving(), self._fanout.running():  # ty: ignore[missing-attribute]
            yield

    @exportstream
    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[ExclusiveStream, None]:
        async with self._fanout.attach_exclusive() as stream:
            yield stream

    @exportstream
    @asynccontextmanager
    async def observe(self) -> AsyncGenerator[ObserverStream, None]:
        async with self._fanout.attach_observer() as stream:
            yield stream

    @export
    async def release_console(self) -> None:
        """Force-release the write token."""
        self._fanout.release_write_token()

    @export
    async def console_status(self) -> dict[str, bool | int]:
        """Return current console session status."""
        return self._fanout.status()

    def close(self) -> None:
        """Client-callable: end every attached client's stream and free the write token.

        Without always_on the reader stops once the kicked clients unwind.
        Closing a serial port may toggle DTR and reset the attached board.
        """
        if self._fanout.active:
            if self._fanout.on_loop_thread():
                self._fanout.kick()  # Another driver calling close() from its async code.
            else:
                # Exported sync methods run in an AnyIO worker thread (DriverCall),
                # and the fan-out belongs to the event loop.
                run_sync_from_thread(self._fanout.kick)
            # Return without chaining to Driver.close(): session teardown runs
            # close() again after serving() has ended, when the fan-out is inactive.
            return
        super().close()  # ty: ignore[missing-attribute]
