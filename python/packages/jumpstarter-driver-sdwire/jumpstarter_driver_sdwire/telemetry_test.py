"""Telemetry adoption tests for the SD Wire storage mux."""

from __future__ import annotations

import logging
from collections import deque

import pytest

from .driver import SDWire
from jumpstarter.common import LogSource
from jumpstarter.exporter.logging import LogHandler, get_logger
from jumpstarter.metrics import get_registry


class FakeDevice:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[dict] = []

    def ctrl_transfer(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("usb error")
        return b"\x00"


def _sdwire(device: FakeDevice) -> SDWire:
    sdwire = object.__new__(SDWire)
    sdwire.dev = device  # ty: ignore[invalid-assignment]
    sdwire.logger = get_logger("test-sdwire", LogSource.DRIVER)
    sdwire.logger.setLevel(logging.INFO)
    sdwire.labels = {}
    return sdwire


def _captured(sdwire: SDWire) -> deque:
    queue: deque = deque()
    handler = LogHandler(queue, source=LogSource.DRIVER)
    sdwire.logger.addHandler(handler)
    return queue


def test_select_emits_switch_event_host_and_dut():
    sdwire = _sdwire(FakeDevice())
    events = _captured(sdwire)

    sdwire.select(0xF1)  # host
    sdwire.select(0xF0)  # dut

    assert [(e.operation, e.structured_fields["result"]) for e in events] == [
        ("host", "success"),
        ("dut", "success"),
    ]
    assert [e.driver_type for e in events] == ["storage", "storage"]
    assert [e.structured_fields["target"] for e in events] == ["0xf1", "0xf0"]


def test_select_failure_emits_failure_event_and_reraises():
    sdwire = _sdwire(FakeDevice(fail=True))
    events = _captured(sdwire)

    with pytest.raises(RuntimeError, match="usb error"):
        sdwire.select(0xF1)

    assert len(events) == 1
    assert events[0].structured_fields["result"] == "failure"
    assert events[0].operation == "host"


def test_select_registers_no_driver_metric():
    """DriverCall records the RPC metric; the mux does not duplicate it."""
    from jumpstarter.metrics._testing import reset_registry_for_tests

    reset_registry_for_tests()
    sdwire = _sdwire(FakeDevice())
    sdwire.select(0xF1)

    definitions = {d.name for d in get_registry().driver_catalog()}
    assert not any(
        name.startswith(
            ("jumpstarter_driver_sdwire_operations", "jumpstarter_driver_sdwire_operation_seconds")
        )
        for name in definitions
    )
