from unittest.mock import MagicMock, PropertyMock

import pytest
from jumpstarter_driver_pyserial.driver import PySerial

from .driver import Esp32Flasher, _parse_region
from jumpstarter.client.core import DriverError
from jumpstarter.common.utils import serve


class _MockPort:
    # No portstr or name, so closing it leaves /proc/self/fd alone
    portstr = None
    closed = False

    def close(self):
        self.closed = True


class _MockEsp:
    """The ROM loader detect_chip returns; run_stub returns a separate stub on the same port, as esptool does."""

    CHIP_NAME = "ESP32-D0WD-V3"
    IS_STUB = False

    def __init__(self, calls: list):
        # Calls on the loader and its stub, in order, as ("rom" | "stub", method, *args)
        self.calls = calls
        self._port = _MockPort()

    def _record(self, *call):
        self.calls.append(("stub" if self.IS_STUB else "rom", *call))

    def change_baud(self, baud):
        self._record("change_baud", baud)

    def get_chip_description(self):
        return "ESP32-D0WD-V3 (revision v3.1)"

    def get_chip_features(self):
        return ["Wi-Fi", "BT", "Dual Core"]

    def read_mac(self):
        return [0x5C, 0x01, 0x3B, 0x68, 0xAB, 0x0C]

    def run_stub(self):
        self._record("run_stub")
        stub = _MockEsp(self.calls)
        stub.IS_STUB = True
        stub._port = self._port
        return stub

    def hard_reset(self):
        self._record("hard_reset")


def _make_driver(**config):
    serial = PySerial(url="loop://", check_present=False)
    return Esp32Flasher(children={"serial": serial}, **config)


@pytest.fixture()
def mock_esptool(monkeypatch):
    calls: list = []
    mock_esp = _MockEsp(calls)
    mocks: dict = {"detect_chip": MagicMock(return_value=mock_esp)}
    for name in ("write_flash", "read_flash", "erase_flash"):
        mocks[name] = MagicMock(side_effect=lambda esp, *args, name=name, **kwargs: esp._record(name))
    for name, mock in mocks.items():
        monkeypatch.setattr(f"esptool.cmds.{name}", mock)
    mocks["esp"] = mock_esp
    mocks["calls"] = calls
    return mocks


def test_get_chip_info(mock_esptool):
    with serve(_make_driver()) as client:
        info = client.get_chip_info()
        assert "ESP32" in info["chip"]
        assert "Wi-Fi" in info["features"]
        assert info["mac"] == "5c:01:3b:68:ab:0c"


def test_flash(mock_esptool, tmp_path):
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"\xde\xad" * 512)

    with serve(_make_driver()) as client:
        client.flash(firmware, target="0x10000")

    mock_esptool["write_flash"].assert_called_once()
    _, flash_entries = mock_esptool["write_flash"].call_args[0]
    assert flash_entries[0][0] == 0x10000


def test_flash_default_address(mock_esptool, tmp_path):
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"\x00" * 64)

    with serve(_make_driver()) as client:
        client.flash(firmware)

    _, flash_entries = mock_esptool["write_flash"].call_args[0]
    assert flash_entries[0][0] == 0x0


@pytest.mark.parametrize(
    ("operation", "esptool_call", "config", "baud"),
    [
        (lambda client, path: client.flash(path), "write_flash", {}, 460800),
        # Reads stay at the connect rate, which bridges without flow control keep up with
        (lambda client, path: client.dump(path), "read_flash", {"baudrate": 230400}, 230400),
        (lambda client, path: client.erase(), "erase_flash", {}, 460800),
        # Below the 115200 connect rate: the rate is switched down as well as up
        (lambda client, path: client.flash(path), "write_flash", {"flash_baudrate": 57600}, 57600),
    ],
    ids=["flash", "dump", "erase", "flash-below-connect-rate"],
)
def test_stub_session(mock_esptool, tmp_path, operation, esptool_call, config, baud):
    """Flash and erase run on the stub at flash_baudrate, dump at baudrate; then the chip is reset."""
    image = tmp_path / "image.bin"
    image.write_bytes(b"\x00" * 64)

    with serve(_make_driver(**config)) as client:
        operation(client, image)

    assert mock_esptool["calls"] == [
        ("rom", "run_stub"),
        ("stub", "change_baud", baud),
        ("stub", esptool_call),
        ("stub", "hard_reset"),
    ]


def test_stub_session_failure(mock_esptool, monkeypatch):
    """A failed rate switch reaches the client, releases the port and leaves the chip unreset."""

    def change_baud(self, baud):
        self._record("change_baud", baud)
        raise RuntimeError("no reply at the new baud rate")

    monkeypatch.setattr(_MockEsp, "change_baud", change_baud)

    with serve(_make_driver()) as client, pytest.raises(DriverError, match="no reply at the new baud rate"):
        client.erase()

    assert mock_esptool["calls"] == [("rom", "run_stub"), ("stub", "change_baud", 460800)]
    assert mock_esptool["esp"]._port.closed


def test_dump(mock_esptool, tmp_path):
    test_data = b"flash content"

    def fake_read_flash(esp, address, size, filename):
        with open(filename, "wb") as f:
            f.write(test_data)

    mock_esptool["read_flash"].side_effect = fake_read_flash

    output = tmp_path / "dump.bin"
    with serve(_make_driver()) as client:
        client.dump(output, target="0x0:0x1000")

    assert output.read_bytes() == test_data


def test_erase(mock_esptool):
    with serve(_make_driver()) as client:
        client.erase()

    mock_esptool["erase_flash"].assert_called_once()


def _make_mock_serial():
    """Create a mock serial with tracked .dtr and .rts property assignments."""
    mock_serial = MagicMock()
    dtr_prop = PropertyMock()
    rts_prop = PropertyMock()
    type(mock_serial).dtr = dtr_prop
    type(mock_serial).rts = rts_prop
    return mock_serial, dtr_prop, rts_prop


def test_hard_reset(mock_esptool, monkeypatch):
    mock_serial, dtr_prop, rts_prop = _make_mock_serial()
    monkeypatch.setattr(
        "jumpstarter_driver_pyserial.driver.serial_for_url",
        MagicMock(return_value=mock_serial),
    )

    with serve(_make_driver()) as client:
        client.hard_reset()

    dtr_calls = [c.args[0] for c in dtr_prop.call_args_list]
    rts_calls = [c.args[0] for c in rts_prop.call_args_list]
    assert dtr_calls == [False]
    assert rts_calls == [True, False]


def test_enter_bootloader(mock_esptool, monkeypatch):
    mock_serial, dtr_prop, rts_prop = _make_mock_serial()
    monkeypatch.setattr(
        "jumpstarter_driver_pyserial.driver.serial_for_url",
        MagicMock(return_value=mock_serial),
    )

    with serve(_make_driver()) as client:
        client.enter_bootloader()

    dtr_calls = [c.args[0] for c in dtr_prop.call_args_list]
    rts_calls = [c.args[0] for c in rts_prop.call_args_list]
    assert dtr_calls == [False, True, False]
    assert rts_calls == [True, False]


def test_parse_region_default():
    assert _parse_region(None) == (0x0, 0x400000)


def test_parse_region_address_only():
    assert _parse_region("0x1000") == (0x1000, 0x400000)


def test_parse_region_address_and_size():
    assert _parse_region("0x1000:0x2000") == (0x1000, 0x2000)


def test_parse_region_decimal():
    assert _parse_region("4096:8192") == (4096, 8192)


def test_connect_esp_calls_close_before_detect_chip(mock_esptool):
    """_connect_esp() must call serial.close() before esptool.detect_chip()
    to release any active serial stream that would lock the port.
    """
    call_order = []

    serial = PySerial(url="loop://", check_present=False)
    original_close = serial.close

    def tracking_close():
        call_order.append("close")
        original_close()

    serial.close = tracking_close

    def tracking_detect_chip(**kwargs):
        call_order.append("detect_chip")
        return _MockEsp([])

    mock_esptool["detect_chip"].side_effect = tracking_detect_chip

    driver = Esp32Flasher(children={"serial": serial})
    driver._connect_esp()

    assert call_order == ["close", "detect_chip"]


def test_connect_esp_clears_traceback_on_failure(mock_esptool):
    """If detect_chip fails, the exception traceback is cleared so esptool's
    internal serial port references are freed.
    """
    import pytest

    mock_esptool["detect_chip"].side_effect = RuntimeError("connection failed")

    serial = PySerial(url="loop://", check_present=False)
    driver = Esp32Flasher(children={"serial": serial})

    with pytest.raises(RuntimeError, match="connection failed") as exc_info:
        driver._connect_esp()

    assert exc_info.value.__traceback__ is not None
    # The original deep frames from detect_chip are not in the traceback -
    # only the re-raise site and above
    tb = exc_info.value.__traceback__
    frame_names = []
    while tb is not None:
        frame_names.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert "detect_chip" not in frame_names
