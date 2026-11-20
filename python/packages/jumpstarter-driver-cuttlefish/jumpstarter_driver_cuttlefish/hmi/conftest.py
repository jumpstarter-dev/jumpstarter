"""Fixtures of the HMI's tests: a managed-looking Cuttlefish driver in front of a fake operator."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .fakes import DEVICE_ID, FakeOperator


def make_device(operator: FakeOperator, **hmi: Any) -> Any:
    """A ``Cuttlefish`` driver whose operator and TURN ports are the fake's, with an ``hmi`` of these options.

    The device id is the fake's (the real driver reads it from the inventory of a running device).
    """
    from jumpstarter_driver_cuttlefish.driver import Cuttlefish

    device = Cuttlefish(webui_port=operator.port, turn_port=operator.turn_port, hmi={"idle_stop_s": 0, **hmi})
    device._webrtc_device_id = lambda: DEVICE_ID  # ty: ignore[invalid-assignment]
    return device


@pytest.fixture
def operator() -> Iterator[FakeOperator]:
    """A fake operator with no streamer behind it: what it is sent is recorded, and a test says what it answers."""
    fake = FakeOperator()
    yield fake
    fake.close()


@pytest.fixture
def streamed() -> Iterator[FakeOperator]:
    """A fake operator with a fake streamer behind it (two displays, real peer connections)."""
    fake = FakeOperator(streamer=True)
    yield fake
    fake.close()
