"""Fixtures of the HMI's tests: a managed-looking Cuttlefish driver in front of a fake operator."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .fakes import DEVICE_ID, FakeOperator


@pytest.fixture(autouse=True)
def no_adb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building a ``Cuttlefish`` builds its ``adb`` child, which finds the ``adb`` executable and starts an ADB server:
    these tests never use it, so none is looked for or started, and a machine without adb (CI) builds the device too.
    With no server taken, the child has none to release when it is closed."""
    import jumpstarter_driver_adb.driver as adb

    monkeypatch.setattr(adb, "_resolve_adb_path", lambda adb_path, connect_timeout: "/usr/bin/adb")
    monkeypatch.setattr(adb, "_acquire_server", lambda *args, **kwargs: None)


def make_device(operator: FakeOperator, *, inventory: bool = False, **hmi: Any) -> Any:
    """A ``Cuttlefish`` driver whose operator and TURN ports are the fake's, with an ``hmi`` of these options.

    The device id is the fake's (the real driver reads it from the inventory of a running device). The inventory
    itself is the fake's with ``inventory``; without, there is none to ask, as for a device that is off. Connections
    to the streamer are not spaced out unless a test asks (``session_interval_s``).
    """
    from jumpstarter_driver_cuttlefish.driver import Cuttlefish, CuttlefishError

    def no_inventory(group: str, name: str) -> dict:
        raise CuttlefishError("not connected to Host Orchestrator")

    options = {"idle_stop_s": 0, "session_interval_s": 0, **hmi}
    device = Cuttlefish(webui_port=operator.port, turn_port=operator.turn_port, hmi=options)
    device._webrtc_device_id = lambda: DEVICE_ID
    device._backend.get_cvd = (
        (lambda group, name: operator.inventory()) if inventory else no_inventory
    )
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
