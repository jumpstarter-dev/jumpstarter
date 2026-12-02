import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from unittest.mock import MagicMock, patch

import pexpect
import pytest
from jumpstarter_driver_power.driver import MockPower
from jumpstarter_driver_pyserial.driver import PySerial

from .client import UbootConsoleClient
from .driver import UbootConsole
from jumpstarter.common.utils import serve
from jumpstarter.driver import Driver


def test_reboot_to_console_yields_on_prompt_match() -> None:
    mock_power = MagicMock()
    mock_pexpect_process = MagicMock()
    mock_pexpect_process.send = MagicMock()
    mock_pexpect_process.expect_exact = MagicMock(
        side_effect=[pexpect.TIMEOUT("timeout"), pexpect.TIMEOUT("timeout"), None]
    )

    @contextmanager
    def fake_pexpect():
        yield mock_pexpect_process

    mock_serial = MagicMock()
    mock_serial.pexpect = fake_pexpect

    client = object.__new__(UbootConsoleClient)
    client.children = {"power": mock_power, "serial": mock_serial}
    client.logger = logging.getLogger("test_uboot")

    client.__dict__["interrupt"] = "\x1b"

    prompt_value = "=> "
    with patch.object(type(client), "prompt", new_callable=lambda: property(lambda self: prompt_value)):
        entered = False
        with client.reboot_to_console(retries=5):
            entered = True

    assert entered
    assert mock_pexpect_process.send.call_count == 3
    mock_power.cycle.assert_called_once()


def test_reboot_to_console_retries_zero_raises_immediately() -> None:
    mock_power = MagicMock()
    mock_pexpect_process = MagicMock()

    @contextmanager
    def fake_pexpect():
        yield mock_pexpect_process

    mock_serial = MagicMock()
    mock_serial.pexpect = fake_pexpect

    client = object.__new__(UbootConsoleClient)
    client.children = {"power": mock_power, "serial": mock_serial}
    client.logger = logging.getLogger("test_uboot")

    client.__dict__["interrupt"] = "\x1b"

    prompt_value = "=> "
    with (
        patch.object(type(client), "prompt", new_callable=lambda: property(lambda self: prompt_value)),
        pytest.raises(RuntimeError, match="Failed to get U-Boot prompt"),client.reboot_to_console(retries=0)
    ):
        pass

    mock_pexpect_process.send.assert_not_called()
    mock_power.cycle.assert_called_once()


@pytest.mark.parametrize(
    ("config", "kwargs", "window"),
    [
        ({"prompt_timeout": 0.5}, {}, 0.5),
        ({"prompt_timeout": 60}, {"retries": 3}, 0.3),
    ],
)
def test_reboot_to_console_waits_for_the_prompt_until_the_window_ends(monkeypatch, config, kwargs, window) -> None:
    """loop:// echoes ESC back and never shows a prompt, so only the end of the window stops the wait."""
    console = UbootConsole(children={"power": MockPower(), "serial": PySerial(url="loop://")}, **config)
    with serve(console) as client:
        monkeypatch.setattr(client.power, "cycle", partial(client.power.cycle, wait=0))
        start = time.monotonic()
        with (
            pytest.raises(RuntimeError, match=rf"Failed to get U-Boot prompt within {window:g}s"),
            client.reboot_to_console(**kwargs),
        ):
            pass
        elapsed = time.monotonic() - start

    assert window <= elapsed < window + 2


@dataclass(kw_only=True)
class UbootConsoleWithoutPromptTimeout(Driver):
    """The exporter side of UbootConsole before get_prompt_timeout existed"""

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_uboot.client.UbootConsoleClient"


def test_prompt_timeout_is_15s_on_exporters_without_the_setting() -> None:
    with serve(UbootConsoleWithoutPromptTimeout()) as client:
        assert client.prompt_timeout == 15


def _mock_console_client(expect_side_effect, interrupt):
    mock_power = MagicMock()
    mock_pexpect_process = MagicMock()
    mock_pexpect_process.expect_exact = MagicMock(side_effect=expect_side_effect)

    @contextmanager
    def fake_pexpect():
        yield mock_pexpect_process

    mock_serial = MagicMock()
    mock_serial.pexpect = fake_pexpect

    client = object.__new__(UbootConsoleClient)
    client.children = {"power": mock_power, "serial": mock_serial}
    client.logger = logging.getLogger("test_uboot")
    client.__dict__["prompt"] = "=> "
    client.__dict__["prompt_timeout"] = 5.0
    client.__dict__["interrupt"] = interrupt
    return client, mock_power, mock_pexpect_process


def test_reboot_to_console_sends_the_configured_interrupt() -> None:
    client, mock_power, p = _mock_console_client([pexpect.TIMEOUT("timeout"), None], "s")

    with client.reboot_to_console():
        pass

    assert [c.args for c in p.send.call_args_list] == [("s",), ("s",)]
    mock_power.cycle.assert_called_once()


def test_interrupt_comes_from_the_exporter() -> None:
    console = UbootConsole(children={"power": MockPower(), "serial": PySerial(url="loop://")}, interrupt="s")
    with serve(console) as client:
        assert client.interrupt == "s"


@pytest.mark.parametrize("interrupt", ["s\r", "\n"])
def test_interrupt_with_a_newline_is_rejected(interrupt) -> None:
    with pytest.raises(ValueError, match="must not contain a newline"):
        UbootConsole(children={"power": MockPower(), "serial": PySerial(url="loop://")}, interrupt=interrupt)


def test_interrupt_is_esc_on_exporters_without_the_setting() -> None:
    with serve(UbootConsoleWithoutPromptTimeout()) as client:
        assert client.interrupt == "\x1b"


def test_reboot_to_console_is_ready_before_the_power_cycle() -> None:
    """The interrupt lookup and the console both take time, so neither may sit between power-on and the interrupt"""
    events = []
    client, mock_power, p = _mock_console_client([None], "s")
    del client.__dict__["interrupt"]

    def call(method):
        events.append(method)
        return "s"

    client.call = call
    mock_power.cycle.side_effect = lambda: events.append("cycle")
    p.send.side_effect = lambda data: events.append("send")

    @contextmanager
    def recording_pexpect():
        events.append("open")
        yield p

    client.children["serial"].pexpect = recording_pexpect

    with client.reboot_to_console():
        pass

    assert events == ["get_interrupt", "open", "cycle", "send"]


def test_attach_console_waits_for_the_prompt_without_a_power_cycle() -> None:
    # the last two expects are the resync on the echoed marker
    client, mock_power, p = _mock_console_client([pexpect.TIMEOUT("timeout"), None, None, None], "\x03s")

    with client.attach_console():
        assert client.p is p

    assert not hasattr(client, "p")
    assert [c.args for c in p.send.call_args_list] == [("#\x03\x03s",), ("#\x03\x03s",)]
    mock_power.cycle.assert_not_called()


def test_attach_console_gives_up_after_its_timeout() -> None:
    console = UbootConsole(children={"power": MockPower(), "serial": PySerial(url="loop://")}, prompt_timeout=60)
    with serve(console) as client:
        start = time.monotonic()
        with (
            pytest.raises(RuntimeError, match=r"Failed to get U-Boot prompt within 0.3s"),
            client.attach_console(timeout=0.3),
        ):
            pass
        elapsed = time.monotonic() - start

    assert 0.3 <= elapsed < 2.3
