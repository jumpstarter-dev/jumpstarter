from __future__ import annotations

from abc import ABCMeta, abstractmethod
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field

import anyio
from anyio.abc import ObjectStream
from anyio.streams.memory import MemoryObjectSendStream
from pydantic import ValidationError

from .common import (
    GnssCapabilities,
    GnssField,
    GnssFix,
    GnssMode,
    GnssStatus,
    GnssUpdate,
    Scenario,
    SignalState,
    from_wire,
    utc_now,
)
from jumpstarter.driver import Driver, export, exportstream


class GnssInterface(metaclass=ABCMeta):
    """A simulated GNSS receiver: tell a device where it is.

    One interface for every way a device can be given a position: a serial line
    carrying NMEA or a vendor protocol, an emulator's console, a
    mock-location API. The caller picks one of three sources and the backend
    turns it into whatever its device understands, at the device's own rate:

    * :meth:`set_fix` holds one fix.
    * :meth:`play` runs a :class:`~jumpstarter_driver_gnss.common.Scenario` on the
      exporter: holds, drives along waypoints, explicit trajectories.
    * :meth:`feed` is a live stream of updates from the client: newline-delimited
      JSON, one :class:`~jumpstarter_driver_gnss.common.GnssUpdate` per line. For a
      simulator such as CARLA, a recorded drive, a real reference receiver or a map.

    The most recent of the three wins: each replaces whatever was running. While
    a source is active the backend keeps the device supplied between updates,
    repeating the latest state with its time advancing (and, for a feed, its
    position extrapolated at its velocity for a backend-defined time before it
    falls back to ``no_fix``). :meth:`set_signal` applies on top of any source.

    :meth:`stop` ends the simulation and gives the device back: to its real
    receiver where it has one, to no fix where it has not.
    """

    driver_type = "gnss"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_gnss.client.GnssClient"

    @abstractmethod
    async def capabilities(self) -> GnssCapabilities:
        """What this backend delivers to the device, and how fast."""

    @abstractmethod
    async def status(self) -> GnssStatus:
        """The current source, signal state and last delivered update."""

    @abstractmethod
    async def set_fix(self, fix: GnssFix) -> None:
        """Hold one fix until something else replaces it."""

    @abstractmethod
    async def play(self, scenario: Scenario) -> None:
        """Start playing a scenario; returns once it has started."""

    @abstractmethod
    async def pause(self) -> None:
        """Freeze a running scenario in place (the device keeps receiving its
        current position, stationary)."""

    @abstractmethod
    async def resume(self) -> None:
        """Continue a paused scenario."""

    @abstractmethod
    async def set_signal(self, state: SignalState) -> None:
        """Set the receiver state: ``ok``, ``no_fix`` (as in a tunnel) or ``silent``."""

    @abstractmethod
    async def stop(self) -> None:
        """End the simulation and give the device back."""

    @abstractmethod
    def monitor(self) -> AsyncGenerator[GnssUpdate, None]:
        """Each update as it is delivered to the device, starting with its current
        state (``status().last``); ``time`` is always filled in."""

    @abstractmethod
    def feed(self) -> AbstractAsyncContextManager:
        """A byte stream that takes a live feed: newline-delimited JSON, one
        ``GnssUpdate`` per line. A newer feed connection replaces an older one."""


def validate_update_line(line: bytes) -> GnssUpdate:
    """Parse one line of the live feed."""
    return GnssUpdate.model_validate_json(line)


@dataclass(kw_only=True, eq=False)
class FeedSink(ObjectStream[bytes]):
    """The exporter end of a live feed: a byte stream that splits what it is sent
    into lines and hands each to ``deliver`` as it arrives, with no task of its own.

    It sends nothing back. Its receiving side ends (``EndOfStream``) once the
    client half-closes, or once ``active`` turns false because a newer source
    replaced this feed, so the session can close the call in order.
    """

    deliver: Callable[[bytes], None]
    active: Callable[[], bool]
    _buffer: bytes = field(default=b"", init=False)
    _done: anyio.Event = field(default_factory=anyio.Event, init=False)

    async def send(self, item: bytes) -> None:
        if self._done.is_set():
            raise anyio.ClosedResourceError
        if not self.active():
            self._done.set()  # replaced: drop the data and let the call end
            return
        self._buffer += item
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            if line.strip():
                self.deliver(line)

    async def send_eof(self) -> None:
        if self._buffer.strip() and self.active():
            self.deliver(self._buffer)  # a last line without a newline
        self._buffer = b""
        self._done.set()

    async def receive(self) -> bytes:
        await self._done.wait()
        raise anyio.EndOfStream

    async def aclose(self) -> None:
        self._done.set()


def merge_updates(state: GnssUpdate | None, update: GnssUpdate) -> GnssUpdate:
    """The device's state after ``update``: the newest fix, dead reckoning and
    satellites, each kept until a newer one of its kind arrives."""
    if state is None:
        return update
    return GnssUpdate(
        fix=update.fix if update.fix is not None else state.fix,
        dead_reckoning=update.dead_reckoning if update.dead_reckoning is not None else state.dead_reckoning,
        satellites=update.satellites if update.satellites is not None else state.satellites,
    )


@dataclass(kw_only=True)
class MockGnss(GnssInterface, Driver):
    """A GNSS backend with no device behind it, for tests and examples.

    It accepts every call and delivers every update immediately (to
    :meth:`~GnssInterface.monitor`), but it does not move: a scenario is accepted and reported
    in :meth:`~GnssInterface.status`, nothing more.

    >>> from jumpstarter.common.utils import serve
    >>> from jumpstarter_driver_gnss.common import Position
    >>> from jumpstarter_driver_gnss.units import Speed
    >>> with serve(MockGnss()) as gnss:
    ...     fix = gnss.set_position(Position(latitude=48.8584, longitude=2.2945), speed=Speed.kmh(50))
    ...     delivered = gnss.status().last.fix
    ...     assert (delivered.position, delivered.speed) == (fix.position, fix.speed)
    """

    rate: float = 1.0

    _mode: GnssMode = field(default=GnssMode.IDLE, init=False)
    _signal: SignalState = field(default=SignalState.OK, init=False)
    _paused: bool = field(default=False, init=False)
    _last: GnssUpdate | None = field(default=None, init=False)
    _subscribers: set[MemoryObjectSendStream[GnssUpdate]] = field(default_factory=set, init=False)
    _feed_generation: int = field(default=0, init=False)

    def _deliver(self, update: GnssUpdate) -> None:
        now = utc_now()
        if update.fix is not None and update.fix.time is None:
            update = update.model_copy(update={"fix": update.fix.model_copy(update={"time": now})})
        if update.dead_reckoning is not None and update.dead_reckoning.time is None:
            dr = update.dead_reckoning.model_copy(update={"time": now})
            update = update.model_copy(update={"dead_reckoning": dr})
        self._last = merge_updates(self._last, update)
        for subscriber in list(self._subscribers):
            try:
                subscriber.send_nowait(update)
            except anyio.WouldBlock:
                self.logger.debug("monitor subscriber is behind, dropping an update")
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                self._subscribers.discard(subscriber)

    def _start(self, mode: GnssMode) -> None:
        self._mode = mode
        self._paused = False
        self._feed_generation += 1

    @export
    async def capabilities(self) -> GnssCapabilities:
        return GnssCapabilities(fields=set(GnssField), rate=self.rate, signal_states=set(SignalState))

    @export
    async def status(self) -> GnssStatus:
        return GnssStatus(
            mode=self._mode,
            signal=self._signal,
            paused=self._paused,
            last=self._last,
            elapsed=0.0 if self._mode == GnssMode.SCENARIO else None,
        )

    @export
    async def set_fix(self, fix: GnssFix) -> None:
        fix = from_wire(GnssFix, fix)
        self._start(GnssMode.HOLD)
        self._deliver(GnssUpdate(fix=fix))

    @export
    async def play(self, scenario: Scenario) -> None:
        from_wire(Scenario, scenario)
        self._start(GnssMode.SCENARIO)

    @export
    async def pause(self) -> None:
        if self._mode != GnssMode.SCENARIO:
            raise ValueError("no scenario is playing")
        self._paused = True

    @export
    async def resume(self) -> None:
        if self._mode != GnssMode.SCENARIO:
            raise ValueError("no scenario is playing")
        self._paused = False

    @export
    async def set_signal(self, state: SignalState) -> None:
        self._signal = SignalState(state)

    @export
    async def stop(self) -> None:
        self._start(GnssMode.IDLE)
        self._signal = SignalState.OK

    @export
    async def monitor(self) -> AsyncGenerator[GnssUpdate, None]:
        send, receive = anyio.create_memory_object_stream[GnssUpdate](64)
        self._subscribers.add(send)
        try:
            if self._last is not None:
                yield self._last
            async with receive:
                async for update in receive:
                    yield update
        finally:
            self._subscribers.discard(send)
            send.close()

    @exportstream
    @asynccontextmanager
    async def feed(self):
        self._start(GnssMode.FEED)
        generation = self._feed_generation
        sink = FeedSink(deliver=self._deliver_line, active=lambda: generation == self._feed_generation)
        async with sink:
            yield sink

    def _deliver_line(self, line: bytes) -> None:
        try:
            self._deliver(validate_update_line(line))
        except ValidationError as e:
            self.logger.warning("ignoring an invalid feed line: %s", e.errors()[0]["msg"])
