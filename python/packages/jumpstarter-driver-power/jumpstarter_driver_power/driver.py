from abc import ABCMeta, abstractmethod
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from inspect import iscoroutinefunction

from anyio import to_thread

from .common import PowerReading
from jumpstarter.driver import Driver, export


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



class MockPower(PowerInterface, Driver):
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

    @export
    async def on(self) -> None:
        self.logger.info("power on")
        self._state = "on"

    @export
    async def off(self) -> None:
        self.logger.info("power off")
        self._state = "off"

    @export
    async def status(self) -> str:
        return self._state

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        yield PowerReading(voltage=0.0, current=0.0)
        yield PowerReading(voltage=5.0, current=2.0)


class SyncMockPower(PowerInterface, Driver):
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

    @export
    def on(self) -> None:
        self.logger.info("power on")
        self._state = "on"

    @export
    def off(self) -> None:
        self.logger.info("power off")
        self._state = "off"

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
    switch on, power on stops and raises the error. Power off switches every
    child even if one fails, then raises the first error.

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
        error = None
        for name, child in reversed(self.children.items()):
            try:
                await _call(child, "off")
                self.logger.info("%s off", name)
            except Exception as e:  # one failed child must not keep the others on
                self.logger.exception("%s off failed", name)
                error = error or e
        if error is not None:
            raise error

    @export
    async def status(self) -> str:
        """``on`` or ``off`` when all children agree, ``mixed`` when they do not,
        ``unknown`` when a child has no ``status()``."""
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
