from typing import TYPE_CHECKING, Any

import time
from abc import ABCMeta, abstractmethod
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from inspect import iscoroutinefunction

from anyio import to_thread

from .common import PowerReading
from jumpstarter.driver import Driver, export

if TYPE_CHECKING:
    from jumpstarter.metrics.driver import DriverMetrics


class PowerInterface(metaclass=ABCMeta):
    """Interface for power drivers.

    Drivers may also export an optional ``status()`` returning the power state (for
    example "on", "off" or "unknown"). It is not abstract, so drivers that can't
    report their state don't need it; ``PowerClient.status()`` returns None for them.
    """

    driver_type = "power"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_power.client.PowerClient"

    @abstractmethod
    async def on(self) -> None: ...

    @abstractmethod
    async def off(self) -> None: ...

    @abstractmethod
    async def read(self) -> AsyncGenerator[PowerReading, None]: ...


class VirtualPowerInterface(metaclass=ABCMeta):
    driver_type = "power"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_power.client.VirtualPowerClient"

    @abstractmethod
    async def on(self) -> None: ...

    @abstractmethod
    async def off(self, destroy: bool = False) -> None: ...

    @abstractmethod
    async def read(self) -> AsyncGenerator[PowerReading, None]: ...




class _PowerTelemetry:
    """Shared telemetry for the reference power drivers (JEP-0013 Phase 4)."""

    if TYPE_CHECKING:
        # Provided by Driver, which every class using this mixin also inherits.
        # Declared here so the mixin type-checks on its own.
        metrics: DriverMetrics

        def emit_event(self, message: str, **attributes: object) -> None: ...

    def _transition_handles(self, state: str) -> dict[str, Any]:
        """Declare and bind the transition instruments before the state changes.

        A conflicting definition or an undeclared label is an author error.
        Declaring here makes it fail the call with nothing switched, instead of
        raising after the driver has already moved.
        """
        metrics = self.metrics
        transitions = metrics.counter(
            "transitions",
            "Power transitions performed by the driver",
            labels=("state", "result"),
        )
        durations = metrics.histogram(
            "transition_seconds",
            "Time spent in a power transition",
            labels=("state",),
            buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 5.0),
        )
        return {
            "success": transitions.labels(state=state, result="success"),
            "failure": transitions.labels(state=state, result="failure"),
            "duration": durations.labels(state=state),
        }

    def _record_transition(
        self, handles: dict[str, Any], state: str, result: str, started: float
    ) -> None:
        handles[result].inc()
        handles["duration"].observe(time.perf_counter() - started)
        self.emit_event(f"power {state}", operation=state, result=result)


class MockPower(PowerInterface, _PowerTelemetry, Driver):
    """
    MockPower is a mock driver implementing the PowerInterface

    >>> with serve(MockPower()) as power:
    ...     power.on()
    ...     assert power.status() == "on"
    ...     power.off()
    ...     assert power.status() == "off"
    ...
    ...     assert list(power.read()) == [
    ...         PowerReading(voltage=0.0, current=0.0),
    ...         PowerReading(voltage=5.0, current=2.0),
    ...     ]
    """

    _state: str = "off"

    async def _transition(self, state: str) -> None:
        started = time.perf_counter()
        handles = self._transition_handles(state)
        try:
            self.logger.info("power %s", state)
            self._state = state
        except Exception:
            self._record_transition(handles, state, "failure", started)
            raise
        self._record_transition(handles, state, "success", started)

    @export
    async def on(self) -> None:
        await self._transition("on")

    @export
    async def off(self) -> None:
        await self._transition("off")

    @export
    async def status(self) -> str:
        return self._state

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        yield PowerReading(voltage=0.0, current=0.0)
        yield PowerReading(voltage=5.0, current=2.0)


class SyncMockPower(PowerInterface, _PowerTelemetry, Driver):
    """
    SyncMockPower is a mock driver implementing the PowerInterface

    >>> with serve(SyncMockPower()) as power:
    ...     power.on()
    ...     assert power.status() == "on"
    ...     power.off()
    ...     assert power.status() == "off"
    ...
    ...     assert list(power.read()) == [
    ...         PowerReading(voltage=0.0, current=0.0),
    ...         PowerReading(voltage=5.0, current=2.0),
    ...     ]
    """

    _state: str = "off"

    def _transition(self, state: str) -> None:
        started = time.perf_counter()
        handles = self._transition_handles(state)
        try:
            self.logger.info("power %s", state)
            self._state = state
        except Exception:
            self._record_transition(handles, state, "failure", started)
            raise
        self._record_transition(handles, state, "success", started)

    @export
    def on(self) -> None:
        self._transition("on")

    @export
    def off(self) -> None:
        self._transition("off")

    @export
    def status(self) -> str:
        return self._state

    @export
    def read(self) -> Generator[PowerReading, None]:
        yield PowerReading(voltage=0.0, current=0.0)
        yield PowerReading(voltage=5.0, current=2.0)


async def _call(child, name: str):
    # Like a driver call: synchronous methods run in a worker thread, so that a
    # slow child does not block the exporter's event loop.
    method = getattr(child, name)
    if iscoroutinefunction(method):
        return await method()
    return await to_thread.run_sync(method)


@dataclass(kw_only=True)
class PowerGroup(PowerInterface, Driver):
    """
    PowerGroup switches its children together, for a device powered through
    more than one path, such as a USB data connection that backfeeds power
    separately from the power supply. Power on switches the children in
    configuration order, power off in reverse order. If a child fails to
    switch, power on or off stops and raises the error, so that the children
    left as they were keep the device either fully powered or off: switching
    the supply off after a failed USB off would leave the device powered over
    USB alone.

    Children provide ``on()`` and ``off()`` taking no arguments: other power
    drivers, or digital outputs such as
    ``jumpstarter_driver_gpiod.driver.DigitalOutput``.

    >>> with serve(PowerGroup(children={"supply": MockPower(), "usb": MockPower()})) as power:
    ...     power.on()
    ...     assert power.status() == "on"
    ...     power.off()
    ...     assert power.status() == "off"
    """

    def __post_init__(self):
        super().__post_init__()
        if not self.children:
            raise ValueError("PowerGroup requires at least one child")

    @export
    async def on(self) -> None:
        for name, child in self.children.items():
            await _call(child, "on")
            self.logger.info("%s on", name)

    @export
    async def off(self) -> None:
        for name, child in reversed(self.children.items()):
            await _call(child, "off")
            self.logger.info("%s off", name)

    @export
    async def status(self) -> str:
        """``on`` or ``off`` when all children agree; ``unknown`` when a child has
        no ``status()`` or reports ``unknown`` and the children do not agree;
        otherwise ``mixed`` when they do not agree."""
        states = {
            await _call(child, "status") if callable(getattr(child, "status", None)) else "unknown"
            for child in self.children.values()
        }
        if len(states) == 1:
            return states.pop()
        return "unknown" if "unknown" in states else "mixed"

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        raise NotImplementedError("PowerGroup switches its children; it does not measure power")
        yield  # makes this an async generator
