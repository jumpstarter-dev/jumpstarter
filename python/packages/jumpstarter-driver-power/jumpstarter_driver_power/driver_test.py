"""Tests for the reference power drivers: PowerGroup semantics and telemetry adoption."""

from __future__ import annotations

import asyncio  # noqa: TID251
import logging
import threading
from dataclasses import dataclass, field

import pytest
from click.testing import CliRunner

from .driver import MockPower, PowerGroup, SyncMockPower
from jumpstarter.client.core import DriverError
from jumpstarter.common.utils import serve
from jumpstarter.driver import Driver, export


@dataclass(kw_only=True)
class Output(Driver):
    """A synchronous on/off output, like a gpiod DigitalOutput."""

    label: str
    events: list
    fail_off: bool = False
    threads: list = field(default_factory=list, init=False)

    @classmethod
    def client(cls) -> str:
        return "jumpstarter.client.DriverClient"

    @export
    def on(self) -> None:
        self.threads.append(threading.current_thread())
        self.events.append((self.label, "on"))

    @export
    def off(self) -> None:
        self.events.append((self.label, "off"))
        if self.fail_off:
            raise RuntimeError(f"{self.label} off failed")


def group(events, **options):
    return PowerGroup(
        children={label: Output(label=label, events=events, **options.get(label, {})) for label in ("supply", "usb")}
    )


def test_on_in_order_off_in_reverse():
    events = []
    with serve(group(events)) as power:
        power.on()
        power.off()
    assert events == [("supply", "on"), ("usb", "on"), ("usb", "off"), ("supply", "off")]


def test_cycle():
    events = []
    with serve(group(events)) as power:
        power.cycle(wait=0)
    assert events == [("usb", "off"), ("supply", "off"), ("supply", "on"), ("usb", "on")]


def test_sync_children_do_not_block_the_event_loop():
    @dataclass(kw_only=True)
    class AsyncOutput(Driver):
        threads: list = field(default_factory=list, init=False)

        @classmethod
        def client(cls) -> str:
            return "jumpstarter.client.DriverClient"

        @export
        async def on(self) -> None:
            self.threads.append(threading.current_thread())

        @export
        async def off(self) -> None: ...

    loop = AsyncOutput()
    supply = Output(label="supply", events=[])
    with serve(PowerGroup(children={"loop": loop, "supply": supply})) as power:
        power.on()
    assert supply.threads[0] is not loop.threads[0]


def test_off_stops_at_first_failure():
    """A failed USB off must not leave the device powered over USB alone."""
    events = []
    with serve(group(events, usb={"fail_off": True})) as power, pytest.raises(DriverError, match="usb off failed"):
        power.off()
    assert events == [("usb", "off")]


def test_status():
    supply, usb = MockPower(), MockPower()
    with serve(PowerGroup(children={"supply": supply, "usb": usb})) as power:
        assert power.status() == "off"
        power.on()
        assert power.status() == "on"
        usb._state = "off"
        assert power.status() == "mixed"
        result = CliRunner().invoke(power.cli(), ["status"])
        assert result.output.strip() == "mixed"


def test_status_unknown_when_a_child_reports_unknown():
    supply, usb = MockPower(), MockPower()
    with serve(PowerGroup(children={"supply": supply, "usb": usb})) as power:
        power.on()
        usb._state = "unknown"
        assert power.status() == "unknown"


def test_status_unknown_without_child_status():
    with serve(PowerGroup(children={"relay": Output(label="relay", events=[]), "supply": MockPower()})) as power:
        assert power.status() == "unknown"


def test_requires_children():
    with pytest.raises(ValueError, match="at least one child"):
        PowerGroup(children={})


def test_read_is_unsupported():
    with serve(group([])) as power, pytest.raises(NotImplementedError):
        list(power.read())

from jumpstarter.metrics import DriverMetrics, get_registry
from jumpstarter.metrics._testing import reset_registry_for_tests
from jumpstarter.metrics.definitions import MetricConflictError


def _sample(series: str, **labels):
    for family in get_registry().collector_registry.collect():
        for sample in family.samples:
            if sample.name == series and all(
                sample.labels.get(key) == value for key, value in labels.items()
            ):
                return sample
    return None


def _new_power(cls=MockPower):
    return cls(labels={"jumpstarter.dev/name": "lab-01"}, children={})


def test_async_power_records_reading_metrics():
    reset_registry_for_tests()
    power = _new_power()

    async def readings() -> list:
        return [reading async for reading in power.read()]

    asyncio.run(readings())

    assert _sample(
        "jumpstarter_driver_power_reading_volts_count", exporter="lab-01", driver_type="power"
    ).value == 2.0
    assert _sample(
        "jumpstarter_driver_power_reading_amps_count", exporter="lab-01", driver_type="power"
    ).value == 2.0


def test_sync_power_records_reading_metrics():
    reset_registry_for_tests()
    power = _new_power(SyncMockPower)

    list(power.read())

    assert _sample(
        "jumpstarter_driver_power_reading_volts_count", driver_type="power"
    ) is not None




def test_reading_declaration_conflict_fails_before_recording():
    reset_registry_for_tests()
    try:
        power = _new_power()

        # Declare the same family with different help: the driver's declaration
        # must fail before it records anything, and the state must not have
        # moved.
        conflicting = DriverMetrics(
            namespace="power",
            driver_type=lambda: "power",
            logger=logging.getLogger("test-power-conflict"),
        )
        conflicting.histogram("reading_volts", "Different help", buckets=(0.0, 1.0))

        with pytest.raises(MetricConflictError):
            asyncio.run(anext(power.read()))

        assert power._state == "off"
    finally:
        # Leave no conflicting family behind for tests that share the process.
        reset_registry_for_tests()


def test_power_uses_the_declared_category():
    reset_registry_for_tests()
    power = _new_power()

    async def drain() -> None:
        async for _ in power.read():
            pass

    asyncio.run(drain())
    definitions = {d.name: d for d in get_registry().driver_catalog()}
    hist = definitions["jumpstarter_driver_power_reading_volts"]
    assert hist.namespace == "power"
    assert hist.type == "histogram"
