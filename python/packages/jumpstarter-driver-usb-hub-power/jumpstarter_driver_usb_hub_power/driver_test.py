import os
from pathlib import Path

import pytest

from jumpstarter_driver_usb_hub_power.driver import UsbHubPower

from jumpstarter.common.utils import serve


def make_hub(sysfs, location, ports=4, peer=None, speed="480"):
    """A hub as sysfs shows it, with its ports linked to the twin hub's."""
    interface = sysfs / location / f"{interface_name(location)}:1.0"
    interface.mkdir(parents=True)
    (sysfs / location / "speed").write_text(f"{speed}\n")
    for port in range(1, ports + 1):
        path = interface / f"{location}-port{port}"
        path.mkdir()
        (path / "disable").write_text("0\n")
        if peer:
            (path / "peer").symlink_to(f"../../../{peer}/{interface_name(peer)}:1.0/{peer}-port{port}")


def interface_name(location):
    return f"{location.removeprefix('usb')}-0" if location.startswith("usb") else location


def disabled(sysfs, location, ports=range(1, 5)):
    return [(sysfs / location / f"{interface_name(location)}:1.0" / f"{location}-port{port}" / "disable")
            .read_text().strip()
            for port in ports]


@pytest.fixture
def sysfs(tmp_path):
    make_hub(tmp_path, "1-1", peer="2-1")
    make_hub(tmp_path, "2-1", peer="1-1", speed="5000")
    make_hub(tmp_path, "1-2")
    return tmp_path


def test_switches_every_port_and_its_usb3_twin(sysfs):
    with serve(UsbHubPower(hub="1-1", sysfs=str(sysfs))) as client:
        assert client.status() == "on"
        client.off()
        assert disabled(sysfs, "1-1") == ["1"] * 4
        assert disabled(sysfs, "2-1") == ["1"] * 4
        assert disabled(sysfs, "1-2") == ["0"] * 4
        assert client.status() == "off"
        client.on()
        assert disabled(sysfs, "1-1") + disabled(sysfs, "2-1") == ["0"] * 8
        assert client.status() == "on"


def test_root_hub(sysfs):
    make_hub(sysfs, "usb3", peer="usb4")
    make_hub(sysfs, "usb4", peer="usb3", speed="10000")
    with serve(UsbHubPower(hub="usb3", ports=[1, 2, 3, 4], sysfs=str(sysfs))) as client:
        client.off()
        assert disabled(sysfs, "usb3") + disabled(sysfs, "usb4") == ["1"] * 8
        assert disabled(sysfs, "1-1") == ["0"] * 4
        assert client.status() == "off"
        client.on()
        assert client.status() == "on"


def test_hub_without_usb3_twin(sysfs):
    driver = UsbHubPower(hub="1-2", sysfs=str(sysfs))
    driver.off()
    assert disabled(sysfs, "1-2") == ["1"] * 4
    assert disabled(sysfs, "1-1") == ["0"] * 4


def test_selected_ports(sysfs):
    driver = UsbHubPower(hub="1-1", ports=[2, 4], sysfs=str(sysfs))
    driver.off()
    assert disabled(sysfs, "1-1") == ["0", "1", "0", "1"]
    assert disabled(sysfs, "2-1") == ["0", "1", "0", "1"]
    assert driver.status() == "off"
    assert UsbHubPower(hub="1-1", sysfs=str(sysfs)).status() == "unknown"


def test_missing_hub_or_port(sysfs):
    with pytest.raises(FileNotFoundError, match="No USB hub at 3-1"):
        UsbHubPower(hub="3-1", sysfs=str(sysfs)).off()
    with pytest.raises(FileNotFoundError, match="no 1-1-port5"):
        UsbHubPower(hub="1-1", ports=[5], sysfs=str(sysfs)).off()
    assert disabled(sysfs, "1-1") == ["0"] * 4


def test_not_a_hub(sysfs):
    (sysfs / "1-3" / "1-3:1.0").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="no hub ports"):
        UsbHubPower(hub="1-3", sysfs=str(sysfs)).off()


@pytest.fixture
def writes(monkeypatch):
    """The ports written, in order, as (hub, port number, value)."""
    writes = []
    opened = {}
    real_open, real_write = os.open, os.write

    def record_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path).name == "disable":
            hub, _, port = Path(path).parent.name.rpartition("-port")
            opened[fd] = (hub, int(port))
        return fd

    def record_write(fd, data):
        if fd in opened:
            writes.append((*opened.pop(fd), data.decode()))
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", record_open)
    monkeypatch.setattr(os, "write", record_write)
    return writes


@pytest.mark.parametrize("hub", ["1-1", "2-1"])
def test_usb3_ports_powered_first(sysfs, writes, hub):
    driver = UsbHubPower(hub=hub, ports=[1], sysfs=str(sysfs))
    driver.on()
    assert writes == [("2-1", 1, "0"), ("1-1", 1, "0")]
    writes.clear()
    driver.off()
    assert writes == [("1-1", 1, "1"), ("2-1", 1, "1")]


def test_ports_sorted_by_number(tmp_path, writes):
    make_hub(tmp_path, "1-4", ports=12)
    writes.clear()
    UsbHubPower(hub="1-4", sysfs=str(tmp_path)).on()
    assert [port for _, port, _ in writes] == list(range(1, 13))


def test_permission_error_names_the_file(sysfs, monkeypatch):
    def denied(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(PermissionError, match="1-2-port1/disable with a udev rule"):
        UsbHubPower(hub="1-2", ports=[1], sysfs=str(sysfs)).on()


def broken(sysfs, location, port):
    """Make writes to a port fail, as they do when the hub stops answering."""
    disable = sysfs / location / f"{interface_name(location)}:1.0" / f"{location}-port{port}" / "disable"
    disable.unlink()
    disable.mkdir()


def test_off_switches_the_other_ports_when_one_fails(sysfs):
    broken(sysfs, "1-1", 2)
    with pytest.raises(OSError, match="Cannot switch 1-1-port2: Is a directory") as info:
        UsbHubPower(hub="1-1", sysfs=str(sysfs)).off()
    assert type(info.value) is OSError
    assert disabled(sysfs, "1-1", [1, 3, 4]) == ["1"] * 3
    assert disabled(sysfs, "2-1") == ["1"] * 4


def test_off_names_every_failed_port(sysfs):
    broken(sysfs, "1-1", 2)
    broken(sysfs, "2-1", 3)
    with pytest.raises(OSError, match="2 ports of USB hub 1-1.*1-1-port2.*2-1-port3"):
        UsbHubPower(hub="1-1", sysfs=str(sysfs)).off()


def test_missing_disable_file_needs_newer_linux(sysfs):
    disable = sysfs / "1-2" / "1-2:1.0" / "1-2-port3" / "disable"
    disable.unlink()
    with pytest.raises(FileNotFoundError, match="1-2-port3 has no disable file.*Linux 6.0"):
        UsbHubPower(hub="1-2", sysfs=str(sysfs)).off()
    assert not disable.exists()


def test_read_is_unsupported(sysfs):
    with pytest.raises(NotImplementedError):
        next(UsbHubPower(hub="1-1", sysfs=str(sysfs)).read())


@pytest.mark.parametrize("config, message", [
    ({"hub": "1"}, "USB location"),
    ({"hub": "../1-1"}, "USB location"),
    ({"hub": "usb"}, "USB location"),
    ({"hub": "1-0"}, "USB location"),
    ({"hub": "usb1"}, "ports must be given for root hub usb1"),
    ({"hub": "1-1", "ports": []}, "ports"),
    ({"hub": "1-1", "ports": [0]}, "ports"),
])
def test_invalid_config(config, message):
    with pytest.raises(ValueError, match=message):
        UsbHubPower(**config)
