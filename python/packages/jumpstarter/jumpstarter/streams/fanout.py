from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import AsyncGenerator, Callable, Hashable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import NoReturn, assert_never, override

import anyio
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from anyio.abc import ObjectStream
from anyio.from_thread import run_sync as run_sync_from_thread
from anyio.lowlevel import checkpoint

from jumpstarter.common.exceptions import CONSOLE_IN_USE_MARKER, JumpstarterException
from jumpstarter.driver.decorators import export, exportstream

logger = logging.getLogger(__name__)

# Max time an attach_*() call waits for the reader to open the source before
# giving up, so a hung source_factory can't wedge an attach (or the write token).
_SOURCE_READY_TIMEOUT = 30.0

# How long the source may take to close before its close is cancelled. What it
# shields from that (closing a serial port's fd, say) is still waited for.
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
        self.closed = False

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
            if self.closed:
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
        self.closed = True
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
        self._fanout._detach(self._buffer)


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


@dataclass(frozen=True, slots=True)
class SourceClosed:
    """No client wants the source, or it is held."""


@dataclass(frozen=True, slots=True)
class SourceOpening:
    """Being opened for the first time since it was closed. Attaching waits for it."""


@dataclass(frozen=True, slots=True)
class SourceOpen:
    """What it reads goes to every client, and what the writer sends goes to it."""

    source: ObjectStream[bytes]


@dataclass(frozen=True, slots=True)
class SourceReopening:
    """It was open, but ended or failed. Clients stay attached, and new ones do not wait for it."""


@dataclass(frozen=True, slots=True)
class SourceClosing:
    """Being closed, because no client wants it any more or it is held."""


SourcePhase = SourceClosed | SourceOpening | SourceOpen | SourceReopening | SourceClosing


class StreamFanOut:
    """Fan out a source stream to one exclusive writer and any number of observers.

    One task, run by ``running()``, opens, reads and closes the source; attaching,
    detaching and holding only change what it should do. It pushes every chunk
    into each attached client's bounded buffer, so it never waits on a slow
    client. When the source ends or fails it tells the clients, and reopens it
    after a backoff.

    The source is open while a client wants it and nothing holds it:

    - The first attach opens it. Without ``always_on`` it closes when the last
      client leaves; with it, it stays open until ``running()`` ends.
    - ``hold(reason)`` closes the source and keeps it closed until every reason
      is lifted with ``unhold(reason)``: while another process uses the port,
      say, or while the device behind it is off. Clients stay attached through
      a hold and see nothing; what the writer sends meanwhile is discarded.
    - ``held()`` holds it for a block, with a hold no other caller can lift.

    ``source_factory`` opens the source as an async context manager. It is
    cancelled to close the source, and the source is opened again only once
    closed, so opening and closing must honor cancellation. Closing is
    cancelled after ``_SOURCE_CLOSE_TIMEOUT``.

    Call every method on the event loop thread.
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

        self._phase: SourcePhase = SourceClosed()
        self._holds: set[Hashable] = set()
        # With always_on, the first attach keeps the source wanted until running() ends.
        self._pinned = False
        self._changed = anyio.Event()
        """Set, and replaced, whenever something _when() may wait for changes."""
        self._thread: int | None = None
        """The event loop thread running() is open on."""
        self._writer: ClientBuffer | None = None
        self._observers: set[ClientBuffer] = set()
        self._scrollback: deque[bytes] = deque()
        self._scrollback_bytes = 0

    @property
    def active(self) -> bool:
        """Whether running() is open."""
        return self._thread is not None

    @property
    def _source(self) -> ObjectStream[bytes] | None:
        phase = self._phase
        match phase:
            case SourceOpen(source=source):
                return source
            case SourceClosed() | SourceOpening() | SourceReopening() | SourceClosing():
                return None
            case _:
                assert_never(phase)

    def _clients(self) -> list[ClientBuffer]:
        return [*self._observers] if self._writer is None else [*self._observers, self._writer]

    def _in_use(self) -> bool:
        """Whether a client wants the source: one is attached, or always_on and one has been."""
        return self._pinned or self._writer is not None or bool(self._observers)

    def _wanted(self) -> bool:
        """Whether the source should be open."""
        return self._in_use() and not self._holds

    def _notify(self) -> None:
        self._changed.set()
        self._changed = anyio.Event()

    async def _when(self, condition: Callable[[], bool]) -> None:
        """Wait until the condition holds."""
        while not condition():
            await self._changed.wait()

    def _set_phase(self, phase: SourcePhase) -> None:
        self._phase = phase
        self._notify()

    def _record(self, data: bytes) -> None:
        if not self._in_use():
            return  # The last client has just left, and the source is about to close.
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

    async def _run(self) -> NoReturn:
        """Keep the source open while it is wanted. Nothing else opens or closes it."""
        while True:
            await self._when(self._wanted)
            try:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(self._close_when_unwanted, tg.cancel_scope)
                    await self._read()
            except Exception:
                logger.exception("Reader failed unexpectedly; ending every client")
                # The clients see their streams end, and the next attach tries again.
                self._pinned = False
                self.kick()
            finally:
                self._set_phase(SourceClosed())

    async def _close_when_unwanted(self, reading: anyio.CancelScope) -> None:
        await self._when(lambda: not self._wanted())
        self._set_phase(SourceClosing())  # A client that attaches now waits for the next open.
        reading.cancel()

    async def _read(self) -> NoReturn:
        """Hand the source's output to every client, reopening the source when it ends or fails."""
        backoff = _RECONNECT_BACKOFF
        reopening = False
        self._set_phase(SourceOpening())
        while True:
            try:
                async with self._open_source() as source:
                    if reopening:
                        self._broadcast(b"[reconnected]\r\n")
                    self._set_phase(SourceOpen(source))
                    backoff = _RECONNECT_BACKOFF
                    try:
                        async for data in source:
                            self._record(data)
                            self._broadcast(data)
                    finally:
                        # Stop new writes before the source's asynchronous
                        # teardown can yield control with a failed port.
                        if isinstance(self._phase, SourceOpen):  # Not SourceClosing.
                            self._set_phase(SourceReopening())
                logger.warning("Source ended; discarding input until it reopens")
            except (OSError, BrokenResourceError, ClosedResourceError) as e:
                logger.warning("Source failed (%s: %s); discarding input until it reopens", type(e).__name__, e)
                # A failure to close it on purpose is no outage: this wait is then cancelled.
                await self._when(lambda: self._wanted() and not isinstance(self._phase, SourceClosing))
                self._broadcast(f"[disconnected: {e}, reconnecting...]\r\n".encode())
            reopening = True
            await anyio.sleep(backoff)
            backoff = min(backoff * 2, _RECONNECT_BACKOFF_MAX)

    @asynccontextmanager
    async def _open_source(self) -> AsyncGenerator[ObjectStream[bytes], None]:
        """Open the source and close it even while _read() is being cancelled.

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

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[StreamFanOut, None]:
        """Serve clients for as long as this context is open.

        Leaving it ends every client and waits for the source to close.
        """
        if self._thread is not None:
            raise RuntimeError("StreamFanOut is already running")
        self._changed = anyio.Event()  # The last one may belong to another event loop.
        async with anyio.create_task_group() as tg:
            self._thread = threading.get_ident()
            tg.start_soon(self._run)
            try:
                yield self
            finally:
                self._thread = None
                self._pinned = False
                self.kick()
                tg.cancel_scope.cancel()

    def hold(self, reason: Hashable) -> None:
        """Close the source and keep it closed until ``unhold(reason)``.

        Does not wait for it to close (see ``wait_closed()``), so a source may
        hold itself, for example when its device is gone. Clients stay attached
        and see nothing meanwhile; what the writer sends is discarded. Holding
        again for the same reason changes nothing.
        """
        self._holds.add(reason)
        self._notify()

    def unhold(self, reason: Hashable) -> None:
        """Lift a hold; once none is left, the source reopens if a client wants it."""
        self._holds.discard(reason)
        self._notify()

    async def wait_closed(self) -> None:
        """Wait until the held source is closed, or every hold has been lifted first."""
        await self._when(lambda: isinstance(self._phase, SourceClosed) or not self._holds)

    @asynccontextmanager
    async def held(self) -> AsyncGenerator[None, None]:
        """Hold the source closed for the block, with a hold of the caller's own.

        Any caller can lift a named hold, so two holders of one reason reopen
        the source under each other. Only leaving this block lifts its hold.
        """
        reason = object()
        self.hold(reason)
        try:
            await self.wait_closed()
            yield
        finally:
            self.unhold(reason)

    def _check_running(self) -> None:
        if self._thread is None:
            raise RuntimeError("StreamFanOut is not running; attach inside running()")

    def _joined(self, buf: ClientBuffer) -> bool:
        """Whether a new client is done waiting for the source."""
        return isinstance(self._phase, SourceOpen | SourceReopening) or bool(self._holds) or buf.closed

    @asynccontextmanager
    async def _attached(self, buf: ClientBuffer) -> AsyncGenerator[None, None]:
        """Wait for the source to first open for a new client, then keep the client attached.

        The wait is bounded, so a hung source_factory can't wedge the client.
        There is nothing to wait for while the source is held.
        """
        self._pinned = self._pinned or self._always_on
        self._notify()
        try:
            with anyio.move_on_after(self._source_ready_timeout) as scope:
                await self._when(lambda: self._joined(buf))
            if scope.cancelled_caught:
                raise TimeoutError(f"source not ready within {self._source_ready_timeout:.1f}s")
            yield
        finally:
            self._detach(buf)

    @asynccontextmanager
    async def attach_exclusive(self) -> AsyncGenerator[ExclusiveStream, None]:
        """Attach with the write token. Yields an ExclusiveStream."""
        self._check_running()
        if self._writer is not None:
            raise ExclusiveSessionActive()
        # New exclusive writer = new session. Clear stale scrollback so
        # observers who attach later see only output from this session.
        self._clear_scrollback()
        buf = self._writer = ClientBuffer()
        async with self._attached(buf):
            yield ExclusiveStream(self, buf)

    @asynccontextmanager
    async def attach_observer(self) -> AsyncGenerator[ObserverStream, None]:
        """Attach as a read-only observer, starting from the scrollback. Yields an ObserverStream."""
        self._check_running()
        buf = ClientBuffer()
        for chunk in self._scrollback:
            buf.push(chunk)
        self._observers.add(buf)
        async with self._attached(buf):
            yield ObserverStream(self, buf)

    def _detach(self, *clients: ClientBuffer) -> None:
        """End and remove clients. Without always_on, the source closes after the last one."""
        for buf in clients:
            buf.close()
            if self._writer is buf:
                self._writer = None
            self._observers.discard(buf)
        if not self._in_use():
            self._clear_scrollback()
        self._notify()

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

        Without always_on the source then closes, unless a new client attaches
        first; closing a serial port may toggle DTR and reset the attached
        board. Leaving running() is the full teardown.
        """
        self._detach(*self._clients())

    def on_loop_thread(self) -> bool:
        """Whether the caller runs on the event loop thread that running() is open on."""
        return self._thread == threading.get_ident()

    def status(self) -> dict[str, bool | int]:
        """Return current fan-out status for diagnostics."""
        return {
            # The holder is not named: the router stream carries no client
            # principal (see ExclusiveSessionActive).
            "write_token_held": self._writer is not None,
            "observer_count": len(self._observers),
            "total_clients": len(self._clients()),
            "reader_running": isinstance(self._phase, SourceOpen),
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

        Without always_on the source then closes. Closing a serial port may
        toggle DTR and reset the attached board.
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
