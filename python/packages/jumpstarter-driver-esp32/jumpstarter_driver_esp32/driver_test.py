import bz2
import functools
import gzip
import http.server
import json
import lzma
import sys
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from unittest.mock import MagicMock, PropertyMock

import click
import pytest
from anyio import EndOfStream, create_task_group
from anyio.abc import ObjectStream
from esptool.logger import log
from esptool.util import FatalError
from jumpstarter_driver_opendal.client import FlasherClient
from jumpstarter_driver_pyserial.driver import PySerial

from .driver import DUMP_CHUNK, Esp32Flasher, _Image, _parse_region
from jumpstarter.client.adapters import blocking
from jumpstarter.client.core import DriverError, DriverInvalidArgument
from jumpstarter.client.flasher import FlashPhase
from jumpstarter.common.exceptions import ArgumentError
from jumpstarter.common.utils import serve
from jumpstarter.streams.encoding import Compression

if sys.version_info >= (3, 14):
    from compression import zstd
else:  # pragma: no cover
    from backports import zstd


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
    secure_download_mode = False
    # A 16 MB Winbond chip, as the SPI flash reports its ID
    FLASH_ID = 0x1840EF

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

    def flash_id(self, cache=True):
        return self.FLASH_ID

    def flash_set_parameters(self, size):
        self._record("flash_set_parameters", size)

    def read_flash(self, offset, length, progress_fn=None):
        self._record("read_flash", offset, length)
        return bytes(length)


def _make_driver(driver_class=None, **config):
    serial = PySerial(url="loop://", check_present=False)
    return (driver_class or Esp32Flasher)(children={"serial": serial}, **config)


def _images(tmp_path, images: dict[str, bytes]) -> dict[str, object]:
    """Write each image to a file and map its address to that file."""
    mapping = {}
    for address, data in images.items():
        path = tmp_path / f"{address}.bin"
        path.write_bytes(data)
        mapping[address] = path
    return mapping


def _written(mock_esptool) -> list[tuple[int, bytes]]:
    """Every (address, data) handed to esptool's write_flash, in order."""
    return [entry for call in mock_esptool["write_flash"].call_args_list for entry in call.args[1]]


@pytest.fixture()
def mock_esptool(monkeypatch):
    calls: list = []
    mock_esp = _MockEsp(calls)
    mocks: dict = {"detect_chip": MagicMock(return_value=mock_esp)}
    for name in ("write_flash", "erase_flash"):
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
    ("operation", "work", "config", "baud"),
    [
        (lambda client, path: client.flash(path), [("write_flash",)], {}, 460800),
        # Reads stay at the connect rate, which bridges without flow control
        # keep up with, once the stub knows the flash chip's size
        (
            lambda client, path: client.dump(path, target="0x0:0x1000"),
            [("flash_set_parameters", 16 * 1024 * 1024), ("read_flash", 0x0, 0x1000)],
            {"baudrate": 230400},
            230400,
        ),
        (lambda client, path: client.erase(), [("erase_flash",)], {}, 460800),
        # Below the 115200 connect rate: the rate is switched down as well as up
        (lambda client, path: client.flash(path), [("write_flash",)], {"flash_baudrate": 57600}, 57600),
    ],
    ids=["flash", "dump", "erase", "flash-below-connect-rate"],
)
def test_stub_session(mock_esptool, tmp_path, operation, work, config, baud):
    """Flash and erase run on the stub at flash_baudrate, dump at baudrate; then the chip is reset."""
    image = tmp_path / "image.bin"
    image.write_bytes(b"\x00" * 64)

    with serve(_make_driver(**config)) as client:
        operation(client, image)

    assert mock_esptool["calls"] == [
        ("rom", "run_stub"),
        ("stub", "change_baud", baud),
        *[("stub", *call) for call in work],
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


@pytest.mark.anyio
async def test_flash_closed_early_waits_for_the_write(mock_esptool):
    """A client that goes away mid-flash leaves the write to finish, so the port is free once the stream closes."""
    release = threading.Event()

    def write_flash(esp, entries, **kwargs):
        release.wait()
        esp._record("write_flash")

    mock_esptool["write_flash"].side_effect = write_flash
    driver = _make_driver()
    async with driver.serving():
        statuses = driver._flash([_Image(address=0, data=b"app", name="app")], skip_unchanged=True)
        assert (await anext(statuses)).message.startswith("Connected to")
        # The write is still blocked when the stream closes, so closing has to wait for it
        threading.Timer(0.2, release.set).start()
        await statuses.aclose()

        assert mock_esptool["calls"][-2:] == [("stub", "write_flash"), ("stub", "hard_reset")]
        assert mock_esptool["esp"]._port.closed


def test_flash_stream_write_failure(mock_esptool, tmp_path):
    """A write that fails reaches the client after the updates before it, and leaves the chip unreset."""

    def write_flash(esp, entries, **kwargs):
        esp._record("write_flash", entries[0][0])
        if entries[0][0] == 0x2000:
            raise FatalError("Timed out waiting for packet header")

    mock_esptool["write_flash"].side_effect = write_flash
    statuses = []

    with serve(_make_driver()) as client, pytest.raises(BaseExceptionGroup) as excinfo:
        # extend keeps the updates that arrived before the failure
        statuses.extend(client.flash_stream(_images(tmp_path, {"0x1000": b"a", "0x2000": b"b"})))

    assert excinfo.group_contains(DriverError, match="Timed out waiting for packet header")
    assert statuses[0].message.startswith("Connected to")
    assert FlashPhase.COMPLETE not in [status.phase for status in statuses]
    assert mock_esptool["calls"] == [
        ("rom", "run_stub"),
        ("stub", "change_baud", 460800),
        ("stub", "write_flash", 0x1000),
        ("stub", "write_flash", 0x2000),
    ]
    assert mock_esptool["esp"]._port.closed


def test_flash_images_in_one_session(mock_esptool, tmp_path):
    images = {"0x1000": b"boot" * 10, "0x8000": b"table", "0x10000": b"app" * 100}

    with serve(_make_driver()) as client:
        client.flash(_images(tmp_path, images))

    assert mock_esptool["detect_chip"].call_count == 1
    assert _written(mock_esptool) == [(int(address, 0), data) for address, data in images.items()]


def test_flash_esp_idf_build(mock_esptool, tmp_path):
    (tmp_path / "bootloader").mkdir()
    (tmp_path / "bootloader" / "bootloader.bin").write_bytes(b"boot")
    (tmp_path / "app.bin").write_bytes(b"app")
    (tmp_path / "flasher_args.json").write_text(
        json.dumps({"flash_files": {"0x2000": "bootloader/bootloader.bin", "0x20000": "app.bin"}})
    )

    with serve(_make_driver()) as client:
        client.flash(tmp_path)

    assert _written(mock_esptool) == [(0x2000, b"boot"), (0x20000, b"app")]


@pytest.mark.parametrize(
    ("flasher_args", "reason"),
    [(None, "No such file"), ("{not json", "Expecting property name"), ("{}", "'flash_files'")],
)
def test_flash_esp_idf_build_without_flash_files(mock_esptool, tmp_path, flasher_args, reason):
    if flasher_args is not None:
        (tmp_path / "flasher_args.json").write_text(flasher_args)

    with serve(_make_driver()) as client, pytest.raises(ArgumentError, match=f"flasher_args.json: .*{reason}"):
        client.flash(tmp_path)

    assert not mock_esptool["detect_chip"].called


@contextmanager
def _http_server(directory):
    """Serve ``directory`` over HTTP, yielding its base URL."""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()


def test_flash_url(mock_esptool, tmp_path):
    """The exporter downloads a URL in the same session as the uploaded files around it."""
    images = _images(tmp_path, {"0x1000": b"boot", "0x10000": b"app", "0x200000": b"data"})

    with _http_server(tmp_path) as base, serve(_make_driver()) as client:
        client.flash({**images, "0x10000": f"{base}/0x10000.bin?token=x"})

    assert _written(mock_esptool) == [(0x1000, b"boot"), (0x10000, b"app"), (0x200000, b"data")]


def test_flash_long_url(mock_esptool, tmp_path):
    """A URL is not probed as a build directory: before Python 3.14, a long one raised ENAMETOOLONG."""
    (tmp_path / "app.bin").write_bytes(b"app")

    with _http_server(tmp_path) as base, serve(_make_driver()) as client:
        client.flash(f"{base}/app.bin?token={'x' * 5000}", target="0x10000")

    assert _written(mock_esptool) == [(0x10000, b"app")]


_COMPRESSORS = {
    Compression.GZIP: gzip.compress,
    Compression.XZ: lzma.compress,
    Compression.BZ2: bz2.compress,
    Compression.ZSTD: zstd.compress,
}


@pytest.mark.parametrize("compression", list(Compression))
def test_flash_compressed(mock_esptool, tmp_path, compression):
    """Every image is decompressed on its own, uploaded or downloaded."""
    images = {"0x1000": b"boot" * 100, "0x10000": b"app" * 1000, "0x200000": b"data" * 10}
    compressed = _images(tmp_path, {address: _COMPRESSORS[compression](data) for address, data in images.items()})

    with _http_server(tmp_path) as base, serve(_make_driver()) as client:
        client.flash({**compressed, "0x10000": f"{base}/0x10000.bin"}, compression=compression)

    assert _written(mock_esptool) == [(int(address, 0), data) for address, data in images.items()]


@pytest.mark.parametrize(("kwargs", "skip_flashed"), [({}, True), ({"skip_unchanged": False}, False)])
def test_flash_skip_unchanged(mock_esptool, tmp_path, kwargs, skip_flashed):
    with serve(_make_driver()) as client:
        client.flash(_images(tmp_path, {"0x0": b"\x00" * 64}), **kwargs)

    assert mock_esptool["write_flash"].call_args.kwargs["skip_flashed"] is skip_flashed


def _write_only(*addresses):
    """A write_flash that writes, and reports progress for, only these addresses.

    esptool reports no progress for an image it skips as already flashed.
    """

    def fake_write_flash(esp, addr_data, **kwargs):
        address, data = addr_data[0]
        if address in addresses:
            log.progress_bar(0, len(data))
            log.progress_bar(len(data), len(data))

    return fake_write_flash


def test_flash_stream_reports_progress(mock_esptool, tmp_path):
    mock_esptool["write_flash"].side_effect = _write_only(0x1000)

    with serve(_make_driver()) as client:
        statuses = list(client.flash_stream(_images(tmp_path, {"0x1000": b"a" * 64, "0x2000": b"b" * 64})))

    assert statuses[0].message == "Connected to ESP32-D0WD-V3 (revision v3.1)"
    assert [(s.step_index, s.step_name, s.message, s.progress) for s in statuses[1:-1]] == [
        (1, "0x1000.bin @ 0x1000", "writing", 0.0),
        (1, "0x1000.bin @ 0x1000", "writing", 1.0),
        (2, "0x2000.bin @ 0x2000", "unchanged, not rewritten", None),
    ]
    assert statuses[-1].phase == FlashPhase.COMPLETE
    assert statuses[-1].message == "Flashed 2 image(s): 1 written, 1 unchanged"


@pytest.mark.parametrize(
    ("interval", "sent"),
    [
        # updates closer together than the interval: only the first and the last
        (3600, [0.0, 1.0]),
        # updates at least the interval apart: every one
        (0, [0.0, 0.25, 0.5, 0.75, 1.0]),
    ],
)
def test_flash_stream_progress_interval(mock_esptool, tmp_path, monkeypatch, interval, sent):
    """An image's updates are PROGRESS_INTERVAL apart at most, but its first and last are always sent."""
    monkeypatch.setattr("jumpstarter_driver_esp32.driver.PROGRESS_INTERVAL", interval)

    def write_flash(esp, addr_data, **kwargs):
        for done in range(5):
            log.progress_bar(done, 4)

    mock_esptool["write_flash"].side_effect = write_flash

    with serve(_make_driver()) as client:
        statuses = list(client.flash_stream(_images(tmp_path, {"0x1000": b"a"})))

    assert [status.progress for status in statuses if status.progress is not None] == sent


@pytest.mark.anyio
async def test_concurrent_flashes_get_their_own_progress(mock_esptool):
    """esptool reports through one process-wide logger: two boards flashing at once each get only their own updates."""
    # Both writes start before either reports, and both report before either ends
    in_step = threading.Barrier(2, timeout=10)

    def write_flash(esp, entries, **kwargs):
        _, data = entries[0]
        in_step.wait()
        log.progress_bar(0, len(data))
        in_step.wait()
        log.progress_bar(len(data), len(data))

    mock_esptool["write_flash"].side_effect = write_flash
    progress = {}

    async def flash(driver, name):
        statuses = driver._flash([_Image(address=0x1000, data=b"x", name=name)], skip_unchanged=True)
        progress[name] = [(s.step_name, s.progress) async for s in statuses if s.progress is not None]

    # One exporter serving both boards, as it serves their flashes: on one event loop
    a, b = _make_driver(), _make_driver()
    async with a.serving(), b.serving(), create_task_group() as flashes:
        flashes.start_soon(flash, a, "a.bin")
        flashes.start_soon(flash, b, "b.bin")

    assert progress == {
        "a.bin": [("a.bin @ 0x1000", 0.0), ("a.bin @ 0x1000", 1.0)],
        "b.bin": [("b.bin @ 0x1000", 0.0), ("b.bin @ 0x1000", 1.0)],
    }


@pytest.mark.parametrize(("first_size", "refused"), [(0x1000, False), (0x1001, True)])
def test_flash_refuses_images_sharing_a_sector(mock_esptool, tmp_path, first_size, refused):
    images = _images(tmp_path, {"0x1000": b"a" * first_size, "0x2000": b"b"})

    with serve(_make_driver()) as client:
        if refused:
            with pytest.raises(BaseExceptionGroup) as excinfo:
                client.flash(images)
            assert excinfo.group_contains(
                DriverInvalidArgument, match=r"^0x2000.bin @ 0x2000 overlaps 0x1000.bin @ 0x1000$"
            )
        else:
            client.flash(images)

    assert mock_esptool["detect_chip"].called is not refused


def test_flash_refuses_an_empty_image(mock_esptool, tmp_path):
    with serve(_make_driver()) as client, pytest.raises(BaseExceptionGroup) as excinfo:
        client.flash(_images(tmp_path, {"0x1000": b"boot", "0x8000": b""}))

    assert excinfo.group_contains(DriverInvalidArgument, match=r"^0x8000.bin @ 0x8000 is empty$")
    assert not mock_esptool["detect_chip"].called


def test_flash_on_exporter_without_flash_images(mock_esptool, tmp_path):
    """An exporter from before flash_images (jumpstarter 0.9) still gets every image."""

    class OldEsp32Flasher(Esp32Flasher):
        flash_images = None  # not exported, as in 0.9

    with serve(_make_driver(OldEsp32Flasher)) as client:
        client.flash(_images(tmp_path, {"0x1000": b"boot", "0x8000": b"table"}))

    assert _written(mock_esptool) == [(0x1000, b"boot"), (0x8000, b"table")]


def test_flash_from_client_without_flash_images(mock_esptool, tmp_path):
    """A client from before flash_images (jumpstarter 0.9) still flashes, through the unary call."""
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"app")

    with serve(_make_driver()) as client:
        FlasherClient.flash(client, firmware, target="0x10000")

    assert _written(mock_esptool) == [(0x10000, b"app")]


def test_cli_flash_targets(mock_esptool, tmp_path, monkeypatch):
    # Collect what the command prints. Reading stdout back is racy here:
    # log_cli swaps sys.stdout whenever the exporter thread logs.
    printed = []
    monkeypatch.setattr(click, "echo", lambda message=None, **kwargs: printed.append(message))
    mock_esptool["write_flash"].side_effect = _write_only(0x1000)
    images = _images(tmp_path, {"0x1000": b"boot", "0x8000": b"table"})
    args = ["flash"] + [arg for address, path in images.items() for arg in ("-t", f"{address}:{path}")]

    with serve(_make_driver()) as client:
        client.cli().main(args, standalone_mode=False)

    assert _written(mock_esptool) == [(0x1000, b"boot"), (0x8000, b"table")]
    assert printed == [
        "Connected to ESP32-D0WD-V3 (revision v3.1)",
        "[1/2] 0x1000.bin @ 0x1000: writing 0%",
        "[1/2] 0x1000.bin @ 0x1000: writing 100%",
        "[2/2] 0x8000.bin @ 0x8000: unchanged, not rewritten",
        "Flashed 2 image(s): 1 written, 1 unchanged",
    ]


def test_cli_flash_repeated_target(mock_esptool, tmp_path):
    first, second = tmp_path / "a.bin", tmp_path / "b.bin"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    args = ["flash", "-t", f"0x1000:{first}", "-t", f"0x1000:{second}"]

    with serve(_make_driver()) as client, pytest.raises(click.UsageError, match="0x1000 is given more than once"):
        client.cli().main(args, standalone_mode=False)

    mock_esptool["write_flash"].assert_not_called()


@dataclass
class _Received(ObjectStream[bytes]):
    """The client's end of a dump: keeps what arrives, and wakes whoever waits for it."""

    data: bytearray = field(default_factory=bytearray)
    arrived: threading.Condition = field(default_factory=threading.Condition)

    async def send(self, item: bytes):
        with self.arrived:
            self.data += item
            self.arrived.notify_all()

    async def receive(self) -> bytes:
        raise EndOfStream

    async def send_eof(self):
        pass

    async def aclose(self):
        pass


@blocking
@asynccontextmanager
async def _receiving(*, client, stream):
    async with client.resource_async(stream) as handle:
        yield handle


def test_dump_sends_each_chunk_before_reading_the_next(mock_esptool, monkeypatch):
    """The client gets the flash as it is read, so its transfer bar follows the read."""
    flash = bytes(range(256)) * 256
    address, size = 0x1000, 2 * DUMP_CHUNK + 0x1000
    received = _Received()

    def read_flash(self, offset, length, progress_fn=None):
        self._record("read_flash", offset, length)
        with received.arrived:
            assert received.arrived.wait_for(lambda: len(received.data) == offset - address, timeout=10), (
                "the chunk read before this one has not reached the client"
            )
        return flash[offset : offset + length]

    monkeypatch.setattr(_MockEsp, "read_flash", read_flash)

    with serve(_make_driver()) as client, _receiving(client=client, stream=received) as handle:
        client.call("dump", handle, f"{address:#x}:{size:#x}")

    assert received.data == flash[address : address + size]
    assert [call[2:] for call in mock_esptool["calls"] if call[1] == "read_flash"] == [
        (address, DUMP_CHUNK),
        (address + DUMP_CHUNK, DUMP_CHUNK),
        (address + 2 * DUMP_CHUNK, 0x1000),
    ]


def test_dump_from_a_flash_chip_esptool_does_not_know(mock_esptool, monkeypatch, tmp_path):
    """A chip whose size its ID does not tell keeps the stub's default size, as in esptool."""
    monkeypatch.setattr(_MockEsp, "FLASH_ID", 0xFFFFFF)

    with serve(_make_driver()) as client:
        client.dump(tmp_path / "dump.bin", target="0x0:0x1000")

    assert mock_esptool["calls"][2:] == [("stub", "read_flash", 0x0, 0x1000), ("stub", "hard_reset")]


@pytest.mark.parametrize("target", ["0x1000:-1", "0x1000:0", "-0x1000:0x1000"])
def test_dump_rejects_a_region_outside_the_flash(mock_esptool, tmp_path, target):
    """A negative address, or a size below one, fails instead of dumping nothing."""
    with serve(_make_driver()) as client, pytest.raises(BaseExceptionGroup) as excinfo:
        client.dump(tmp_path / "dump.bin", target=target)

    assert excinfo.group_contains(DriverInvalidArgument, match=f"flash region '{target}' needs")
    assert mock_esptool["calls"] == []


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
