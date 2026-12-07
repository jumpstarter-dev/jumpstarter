from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from anyio import sleep

# pyserial-asyncio returns asyncio streams, and anyio adapts those only in its private backend.
from anyio._backends._asyncio import StreamReaderWrapper, StreamWriterWrapper  # noqa: TID251
from anyio.abc import ObjectStream

from ..driver import AsyncSerial, serial_connection
from .manager import DemuxerManager
from jumpstarter.driver import Driver
from jumpstarter.streams.fanout import FanOutStreamMixin, StreamFanOut

# Default glob pattern for NVIDIA Tegra On-Platform Operator devices
NV_DEVICE_PATTERN = "/dev/serial/by-id/usb-NVIDIA_Tegra_On-Platform_Operator_*-if01"


@dataclass(kw_only=True)
class NVDemuxSerial(FanOutStreamMixin, Driver):
    """Serial driver for NVIDIA TCU demultiplexed UART channels.

    This driver wraps the nv_tcu_demuxer tool to extract a specific demultiplexed
    UART channel (like CCPLEX) from a multiplexed serial device. Multiple driver
    instances can share the same demuxer process by specifying different targets.

    Args:
        demuxer_path: Path to the nv_tcu_demuxer binary
        device: Device path or glob pattern for auto-detection.
                Default: /dev/serial/by-id/usb-NVIDIA_Tegra_On-Platform_Operator_*-if01
        target: Target channel to extract (e.g., "CCPLEX: 0", "BPMP: 1")
        chip: Chip type for demuxer (T234 for Orin, T264 for Thor)
        baudrate: Baud rate for the serial connection
        cps: Characters per second throttling (optional)
        timeout: How long a client's first attach waits for the demuxer to detect the pts
        poll_interval: Interval to poll for device reappearance after disconnect

    Note:
        Multiple instances can be created with different targets. All instances
        must use the same demuxer_path, device, and chip configuration.

    All attached clients share one open of the pts via :class:`FanOutStreamMixin`,
    so read-only ``observe`` clients do not steal bytes from the console.
    The reader stays open between attachments and stops at session shutdown;
    the demuxer owns the pts lifetime.
    """

    driver_type = "serial"

    demuxer_path: str
    device: str = field(default=NV_DEVICE_PATTERN)
    target: str = field(default="CCPLEX: 0")
    chip: str = field(default="T264")
    baudrate: int = field(default=115200)
    cps: float | None = field(default=None)
    timeout: float = field(default=10.0)
    poll_interval: float = field(default=1.0)

    def __post_init__(self):
        super().__post_init__()
        self._fanout = StreamFanOut(self._open_source, always_on=True, source_ready_timeout=self.timeout)

        # Register with the DemuxerManager
        manager = DemuxerManager.get_instance()
        try:
            manager.register_driver(
                driver_id=str(self.uuid),
                demuxer_path=self.demuxer_path,
                device=self.device,
                chip=self.chip,
                target=self.target,
                poll_interval=self.poll_interval,
            )
        except ValueError as e:
            self.logger.error("Failed to register with DemuxerManager: %s", e)
            raise

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_pyserial.client.PySerialClient"

    def close(self):
        """Unregister from the DemuxerManager."""
        DemuxerManager.get_instance().unregister_driver(str(self.uuid))
        super().close()

    @asynccontextmanager
    async def _open_source(self) -> AsyncGenerator[ObjectStream[bytes], None]:
        """Open the demultiplexed serial port for the fan-out reader.

        Waits for the demuxer to discover the pts (the device is connected and
        the demuxer runs) for as long as it takes; the fan-out bounds a client's
        first attach by ``timeout``.
        """
        manager = DemuxerManager.get_instance()
        while not (pts_path := manager.get_pts_path(str(self.uuid))):
            await sleep(0.1)

        cps_info = f", cps: {self.cps}" if self.cps is not None else ""
        self.logger.info("Connecting to %s at %s, baudrate: %d%s", self.target, pts_path, self.baudrate, cps_info)

        async with serial_connection(pts_path, self.baudrate) as (reader, writer):
            yield AsyncSerial(reader=StreamReaderWrapper(reader), writer=StreamWriterWrapper(writer), cps=self.cps)
        self.logger.info("Disconnected from %s", pts_path)
