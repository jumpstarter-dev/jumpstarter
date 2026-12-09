"""The ``hmi:`` option of a ``Qemu``: the child it builds, what it refuses and when its packages are imported."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from jumpstarter_driver_hmi.client import HmiClient
from jumpstarter_driver_hmi.driver import MockHmi

from ..driver import Qemu
from .driver import QemuHmi, hid_devices, validate_hmi_config
from .fakes import FakeVncServer
from jumpstarter.common.exceptions import ConfigurationError
from jumpstarter.common.utils import serve

# -- the child -----------------------------------------------------------------------------------------------------


def test_the_hmi_child_exists_only_when_configured():
    assert "hmi" not in Qemu().children
    machine = Qemu(hmi={})
    child = machine.children["hmi"]
    assert isinstance(child, QemuHmi) and child.parent is machine
    assert (child.hid, child.jpeg_quality, child.max_fps, child.control, child.codec) == ("usb", 80, None, True, None)
    assert (child.h264_crf, child.idr_interval_s) == (23, 2)
    assert "vnc" in machine.children, "the display is still exported as VNC"


def test_the_options_of_the_option_are_the_hmis():
    machine = Qemu(hmi={"hid": "virtio", "max_fps": 30, "jpeg_quality": 60, "control": False, "idle_stop_s": 5})
    child = machine.children["hmi"]
    assert isinstance(child, QemuHmi)
    assert (child.hid, child.max_fps, child.jpeg_quality, child.control, child.idle_stop_s) == (
        "virtio",
        30,
        60,
        False,
        5,
    )


def test_a_hand_written_child_of_that_name_is_refused():
    with pytest.raises(ConfigurationError, match="child hmi conflicts with the hmi option"):
        Qemu(hmi={}, children={"hmi": MockHmi()})
    assert "hmi" in Qemu(children={"hmi": MockHmi()}).children  # without the option: fine


@pytest.mark.parametrize("config", [{"nope": 1}, {"parent": "x"}, {"children": {}}, {"frame_rate": 10}])
def test_an_option_the_hmi_does_not_have_is_a_configuration_error_and_not_a_type_error(config):
    with pytest.raises(ConfigurationError, match="hmi accepts only"):
        Qemu(hmi=config)


@pytest.mark.parametrize("config", ["hmi", ["hid"], 5, True])
def test_the_option_must_be_a_mapping(config):
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        Qemu(hmi=config)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"hid": "ps2"}, "hid must be one of usb, virtio, none"),
        ({"hid": None}, "hid must be one of"),
        ({"jpeg_quality": 0}, "jpeg_quality must be a whole number from 1 to 95"),
        ({"jpeg_quality": 96}, "jpeg_quality"),
        ({"jpeg_quality": "high"}, "jpeg_quality"),
        ({"jpeg_quality": True}, "jpeg_quality"),
        ({"max_fps": 0}, "max_fps must be a positive whole number"),
        ({"max_fps": 61}, "max_fps must be a whole number from 1 to 60"),
        ({"max_fps": 12.5}, "max_fps"),
        ({"max_size": 960}, "max_size and bit_rate are not options here"),
        ({"bit_rate": 2_000_000}, "max_size and bit_rate are not options here"),
        ({"codec": "hevc"}, "codec must be one of h264, mjpeg: this HMI makes no hevc"),
        ({"h264_crf": -1}, "h264_crf must be a whole number from 0 to 51"),
        ({"h264_crf": 52}, "h264_crf"),
        ({"h264_crf": 23.5}, "h264_crf"),
        ({"h264_crf": True}, "h264_crf"),
        ({"idr_interval_s": 0}, "idr_interval_s must be a number of seconds from 0.1 to 600"),
        ({"idr_interval_s": 601}, "idr_interval_s"),
        ({"idr_interval_s": "2"}, "idr_interval_s"),
        ({"codec": "vp9"}, "codec must be one of"),
        ({"control": "yes"}, "control must be true or false"),
        ({"stall_s": "x"}, "stall_s"),
    ],
)
def test_a_wrong_value_is_refused_when_the_machine_is_configured(config, message):
    with pytest.raises(ConfigurationError, match=message):
        Qemu(hmi=config)


@pytest.mark.parametrize("codec", ["h264", "mjpeg"])
def test_the_codec_may_be_named(codec):
    child = Qemu(hmi={"codec": codec, "h264_crf": 0, "idr_interval_s": 0.5}).children["hmi"]
    assert isinstance(child, QemuHmi) and (child.codec, child.h264_crf, child.idr_interval_s) == (codec, 0, 0.5)


def test_validate_takes_none_and_a_mapping_of_options():
    validate_hmi_config(None)
    validate_hmi_config({})
    validate_hmi_config({"hid": "none", "max_fps": 5})
    with pytest.raises(ConfigurationError, match=r"not options: a, b"):
        validate_hmi_config({"b": 1, "a": 2, "hid": "usb"})


def test_the_child_is_built_without_touching_the_machine_or_a_socket():
    machine = Qemu(hmi={})
    child = machine.children["hmi"]
    assert isinstance(child, QemuHmi)
    assert child._source is None and getattr(machine.children["power"], "_process", None) is None
    assert not Path(machine._vnc).exists()


# -- the input devices ---------------------------------------------------------------------------------------------


def test_the_devices_of_each_hid():
    assert hid_devices("usb") == ["qemu-xhci,id=hmi-usb", "usb-kbd,bus=hmi-usb.0", "usb-tablet,bus=hmi-usb.0"]
    assert hid_devices("usb", "mmio") == hid_devices("usb")
    assert hid_devices("virtio") == ["virtio-keyboard-pci", "virtio-tablet-pci"]
    assert hid_devices("virtio", "mmio") == ["virtio-keyboard-device", "virtio-tablet-device"]
    assert hid_devices("none") == []
    with pytest.raises(ValueError, match="hid must be one of"):
        hid_devices("ps2")


def test_without_input_devices_the_hmi_is_view_only():
    for config in ({"hid": "none"}, {"control": False}):
        child = Qemu(hmi=config).children["hmi"]
        assert isinstance(child, QemuHmi)
        declared = child.hmi_info()["input"]
        assert declared["pointer"]["kinds"] == [] and declared["keyboard"] == {
            "codes": [],
            "text": False,
            "layout": None,
        }
        assert child._the_source().input_sink() is None


# -- when the HMI package is imported ------------------------------------------------------------------------------


def run_python(code: str) -> subprocess.CompletedProcess:
    """``code`` in a Python of its own (what has been imported is the question)."""
    prelude = """
    import sys
    from jumpstarter_driver_qemu.driver import Qemu

    def hmi_modules():
        return sorted(
            m for m in sys.modules
            if m == "av" or m.startswith(("jumpstarter_driver_hmi", "jumpstarter_driver_qemu.hmi", "PIL", "av."))
        )
    """
    program = textwrap.dedent(prelude) + textwrap.dedent(code)
    return subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=120, check=False)


def test_a_machine_without_the_option_never_imports_the_hmi_or_pillow():
    done = run_python(
        """
        machine = Qemu()
        assert "hmi" not in machine.children
        assert not hmi_modules(), hmi_modules()
        """
    )
    assert done.returncode == 0, done.stderr


def test_a_machine_with_the_option_imports_them():
    done = run_python(
        """
        machine = Qemu(hmi={})
        assert "jumpstarter_driver_hmi.driver" in sys.modules
        assert "jumpstarter_driver_qemu.hmi.driver" in sys.modules
        assert "PIL.Image" in sys.modules
        assert "av" not in sys.modules, "the encoder is not looked for until the HMI is asked what it is"
        codecs = machine.children["hmi"].hmi_info()["codecs"]
        assert codecs[-1] == "mjpeg" and (codecs[0] == "h264") == ("av" in sys.modules and len(codecs) == 2)
        """
    )
    assert done.returncode == 0, done.stderr


def test_the_protocol_and_the_key_tables_need_neither():
    done = run_python(
        """
        from jumpstarter_driver_qemu.hmi import keys, rfb
        assert not [m for m in hmi_modules() if not m.startswith("jumpstarter_driver_qemu")], hmi_modules()
        """
    )
    assert done.returncode == 0, done.stderr


@pytest.fixture(params=["jumpstarter_driver_hmi", "PIL"])
def without_the_extra(request, monkeypatch):
    """A package of the ``hmi`` extra is not installed: importing it fails, and what imported it before is imported
    again."""
    for name in list(sys.modules):
        if name == request.param or name.startswith((request.param + ".", "jumpstarter_driver_qemu.hmi.")):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, request.param, None)


def test_without_the_extra_the_configuration_is_refused_with_what_to_install(without_the_extra):
    with pytest.raises(ConfigurationError, match=r"pip install jumpstarter-driver-qemu\[hmi\]"):
        Qemu(hmi={})
    assert "hmi" not in Qemu().children  # a machine that does not ask for one does not need it


def test_an_import_error_that_is_not_the_missing_extra_is_not_reported_as_one(monkeypatch):
    for name in list(sys.modules):
        if name.startswith("jumpstarter_driver_qemu.hmi."):
            monkeypatch.delitem(sys.modules, name)  # imported again, when the machine asks for its HMI
    monkeypatch.setitem(sys.modules, "jumpstarter_driver_qemu.hmi.keys", None)  # and something is broken in it
    with pytest.raises(ImportError) as raised:
        Qemu(hmi={})
    assert not isinstance(raised.value, ConfigurationError) and "keys" in str(raised.value)


# -- the machine and its HMI on the client's side ------------------------------------------------------------------


def test_the_machine_client_has_the_hmi_and_its_commands_when_the_exporter_configures_one():
    with serve(Qemu(hmi={})) as client:
        assert isinstance(client.hmi, HmiClient)
        info = client.hmi.hmi_info()
        assert info["codecs"] in (["h264", "mjpeg"], ["mjpeg"]) and info["codec"] == info["codecs"][0]
        assert info["recording"] is (info["codec"] == "h264")
        assert info["input"]["pointer"]["kinds"] == ["mouse"] and info["input"]["keys"] == []
        group = client.cli()
        assert "hmi" in group.commands and "view" in group.commands["hmi"].commands


def test_the_machine_client_without_a_hmi_has_none():
    with serve(Qemu()) as client:
        assert "hmi" not in client.children and "hmi" not in client.cli().commands


def test_the_stream_of_a_machine_that_is_off_says_to_power_it_on():
    with serve(Qemu(hmi={})) as client:
        with pytest.raises(Exception, match="the QEMU machine is not running: power it on first"):
            client.hmi.start()
        assert client.hmi.status()["state"] == "error"


def test_the_hmi_reads_the_machines_own_vnc_socket():
    with FakeVncServer(64, 48) as server:
        # in sidecar mode the sockets are beside the launcher's: the fake's directory stands in for that volume
        machine = Qemu(hmi={}, launcher_socket=str(Path(server.path).parent / "launcher.sock"))
        assert machine._vnc == server.path
        with serve(machine) as client:
            with client.hmi.video(timeout=10) as video:
                assert (video.header["width"], video.header["height"]) == (64, 48)
            assert client.hmi.status()["device"]["vnc"] == server.path
