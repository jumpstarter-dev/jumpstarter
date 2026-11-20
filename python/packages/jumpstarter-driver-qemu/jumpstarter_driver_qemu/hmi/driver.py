"""``QemuHmi``: a QEMU machine's display and input as an HMI of the HMI interface.

It is built by the ``hmi:`` option of :class:`~jumpstarter_driver_qemu.driver.Qemu` and uses that machine's VNC
socket::

    export:
      qemu:
        type: jumpstarter_driver_qemu.driver.Qemu
        config:
          hmi: {}

Everything an HMI is (``video()``, ``input()``, ``hmi_info()``, ``status()``, ``start`` / ``stop``, the hub) is
:class:`~jumpstarter_driver_hmi.driver.HmiDriver`'s; the QEMU part is
:class:`~jumpstarter_driver_qemu.hmi.source.QemuVncSource`, which reads the display from QEMU's VNC server, encodes it
(H.264 with libx264 by default, MJPEG where the exporter has no encoder or when asked) and sends the pointer and the
keyboard back on the same connection. This class adds the options: which input devices the machine is given
(``hid``), and how the picture is encoded (``max_fps``, ``h264_crf``, ``idr_interval_s``, ``jpeg_quality``).

The stream starts on first use (a viewer, an input stream, ``start``) and needs the machine to be powered on; it ends
when the machine is powered off, when the lease ends, on ``stop``, or after ``idle_stop_s`` seconds with nobody
watching.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jumpstarter_driver_hmi.driver import HmiDriver
from jumpstarter_driver_hmi.source import HmiSource

from .source import CODECS, QemuVncSource
from jumpstarter.common.exceptions import ConfigurationError

if TYPE_CHECKING:
    from jumpstarter_driver_qemu.driver import Qemu

#: What the ``hmi:`` option of a machine may not set: the machine itself, and what the framework fills in.
_NOT_OPTIONS = frozenset({"parent", "children", "uuid"})
#: The input devices a machine can be given.
HID_CHOICES = ("usb", "virtio", "none")
#: Pictures a second when ``max_fps`` is not set.
DEFAULT_MAX_FPS = 15
#: The most ``max_fps`` may be: QEMU refreshes a display about 30 times a second.
MAX_FPS_LIMIT = 60


def hid_devices(hid: str, virtio_transport: str = "pci") -> list[str]:
    """The ``-device`` arguments that give a machine the keyboard and the pointer of ``hid``.

    The pointer is a tablet in both cases: an absolute device, so that a position in the picture is a position on the
    guest's screen.

    Raises:
        ValueError: If ``hid`` is not one of ``usb``, ``virtio`` and ``none``.
    """
    if hid == "usb":
        return ["qemu-xhci,id=hmi-usb", "usb-kbd,bus=hmi-usb.0", "usb-tablet,bus=hmi-usb.0"]
    if hid == "virtio":
        suffix = "device" if virtio_transport == "mmio" else "pci"
        return [f"virtio-keyboard-{suffix}", f"virtio-tablet-{suffix}"]
    if hid == "none":
        return []
    raise ValueError(f"hid must be one of {', '.join(HID_CHOICES)}: {hid!r}")


@dataclass(kw_only=True)
class QemuHmi(HmiDriver):
    """A QEMU machine's display and input, through its VNC server. See the module documentation."""

    #: The machine this is the HMI of: its VNC socket is used as it is.
    parent: Qemu = field(repr=False)

    #: The input devices the machine is started with (QEMU is started with none of its own): ``usb`` (the default: a
    #: USB keyboard and tablet on an xHCI controller, which firmware, boot loaders and every guest system know),
    #: ``virtio`` (a virtio keyboard and tablet: the guest needs the drivers) or ``none`` (no input device: the HMI is
    #: view only).
    hid: str = "usb"
    #: H.264 only: libx264's constant rate factor, 0 (lossless) to 51 (smallest); 23 is libx264's own default. The
    #: quality is constant and the bit rate follows what the screen does.
    h264_crf: int = 23
    #: H.264 only: seconds between key pictures while pictures are produced (a still display produces none, and a
    #: viewer that needs one then is given one at once).
    idr_interval_s: int | float = 2
    #: MJPEG only: the JPEG quality of a picture, 1 (smallest) to 95 (best).
    jpeg_quality: int = 80

    @classmethod
    def client(cls) -> str:
        """Import path of the matching client class: the generic HMI client."""
        return "jumpstarter_driver_hmi.client.HmiClient"

    def __post_init__(self) -> None:
        """Check the configuration; touches no machine and no socket."""
        super().__post_init__()
        if self.hid not in HID_CHOICES:
            raise ConfigurationError(f"hid must be one of {', '.join(HID_CHOICES)}: {self.hid!r}")
        quality = self.jpeg_quality
        if isinstance(quality, bool) or not isinstance(quality, int) or not 1 <= quality <= 95:
            raise ConfigurationError("jpeg_quality must be a whole number from 1 to 95")
        crf = self.h264_crf
        if isinstance(crf, bool) or not isinstance(crf, int) or not 0 <= crf <= 51:
            raise ConfigurationError("h264_crf must be a whole number from 0 to 51")
        interval = self.idr_interval_s
        if isinstance(interval, bool) or not isinstance(interval, int | float) or not 0.1 <= interval <= 600:
            raise ConfigurationError("idr_interval_s must be a number of seconds from 0.1 to 600")
        if self.max_fps is not None and self.max_fps > MAX_FPS_LIMIT:
            raise ConfigurationError(f"max_fps must be a whole number from 1 to {MAX_FPS_LIMIT}")
        if self.max_size is not None or self.bit_rate is not None:
            raise ConfigurationError(
                "a QEMU HMI shows the display at its own size and at a constant quality: max_size and bit_rate are "
                "not options here (max_fps, h264_crf and jpeg_quality are)"
            )
        if self.codec is not None and self.codec not in CODECS:
            raise ConfigurationError(f"codec must be one of {', '.join(CODECS)}: this HMI makes no {self.codec}")

    def make_source(self) -> HmiSource:
        """The VNC source, for this machine's VNC socket."""
        parent = self.parent
        return QemuVncSource(
            path=lambda: parent._vnc,
            max_fps=self.max_fps or DEFAULT_MAX_FPS,
            jpeg_quality=self.jpeg_quality,
            h264_crf=self.h264_crf,
            idr_interval_s=float(self.idr_interval_s),
            control=self.control and self.hid != "none",
        )


def validate_hmi_config(config: Any) -> None:
    """Check a machine's ``hmi`` option before its child is built: a mapping of options this HMI has.

    Raises:
        ConfigurationError: If it is not a mapping, or names an option that is not one (never a ``TypeError``).
    """
    if config is None:
        return
    allowed = {f.name for f in dataclasses.fields(QemuHmi) if f.init} - _NOT_OPTIONS
    if isinstance(config, dict) and not set(config) - allowed:
        return
    unknown = sorted(map(str, set(config) - allowed)) if isinstance(config, dict) else []
    hint = f" (not options: {', '.join(unknown)})" if unknown else ""
    raise ConfigurationError(f"hmi accepts only {', '.join(sorted(allowed))}{hint}")
