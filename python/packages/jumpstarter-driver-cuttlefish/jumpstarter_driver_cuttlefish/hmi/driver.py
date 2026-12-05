"""``CuttlefishHmi``: a Cuttlefish virtual device's displays and input as an HMI of the HMI interface.

It is built by the ``hmi:`` option of :class:`~jumpstarter_driver_cuttlefish.driver.Cuttlefish` and uses that
driver's operator port, TURN port and device::

    export:
      cuttlefish:
        type: jumpstarter_driver_cuttlefish.driver.Cuttlefish
        config:
          webui_port: 2090      # injected by the ExporterSet provisioner with webrtc_turn: true
          turn_port: 3478
          hmi: {}

The picture is the device's own WebRTC streamer (the interface's ``webrtc`` transport; there is no framed stream, so
``video()`` is refused and nothing is recorded): :class:`~jumpstarter_driver_hmi.driver.HmiDriver` checks a viewer's
signaling and :class:`~jumpstarter_driver_cuttlefish.hmi.source.CuttlefishSource` translates it into the operator's
protocol. The input is the interface's ``input()`` stream, passed on through a connection of the exporter's own.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jumpstarter_driver_hmi.driver import HmiDriver
from jumpstarter_driver_hmi.source import HmiSource
from jumpstarter_driver_hmi.webrtc import DisplayCaps

from .operator import Operator, inventory_displays
from .source import CuttlefishSource
from jumpstarter.common.exceptions import ConfigurationError
from jumpstarter.driver import export

if TYPE_CHECKING:
    from jumpstarter_driver_cuttlefish.driver import Cuttlefish

#: What the ``hmi:`` option of a device may not set: the device itself, and what the framework fills in.
_NOT_OPTIONS = frozenset({"device", "children", "uuid"})
#: Options of every HMI that are a framed stream's, which this one does not have.
_FRAMED_ONLY = ("codec", "max_size", "bit_rate", "max_fps")


@dataclass(kw_only=True)
class CuttlefishHmi(HmiDriver):
    """A Cuttlefish device's displays and input. See the module documentation."""

    #: The device this is the HMI of: its operator and TURN ports and its device id are used as they are.
    device: Cuttlefish = field(repr=False)

    #: The operator's address (default: ``http://127.0.0.1:<webui_port>`` of a managed device, whose display vhost
    #: answers there; else the device's ``webrtc_url``, or ``<scheme>://<host>:1080``).
    operator_url: str | None = None
    #: Check the operator's certificate (a standalone host's operator on 1443 has a self-signed one: ``false``).
    operator_verify: bool = True
    #: The displays, replacing what the device says: ids, or mappings with ``id``, ``label``, ``width``, ``height``.
    #: Needed only for a device that registers none.
    displays: list[Any] | None = None
    #: Make the exporter's own input connection through the operator's ICE servers (its TURN relay). Not needed where
    #: the exporter shares the device's network namespace, as in a managed Pod.
    input_relay: bool = False
    #: The least time between two connections to the device's streamer, a viewer's WebRTC session or the exporter's
    #: own input connection: one begins this long after the last one began and after the last one ended. The streamer
    #: aborts (and the virtual device stops) when clients come and go in quick succession; a connection that comes
    #: sooner waits its turn, up to ten seconds, and is refused after that. 0: no spacing.
    session_interval_s: float = 2.0

    def __post_init__(self) -> None:
        """Check the configuration; touches no device and no operator."""
        super().__post_init__()
        for name in _FRAMED_ONLY:
            if getattr(self, name) is not None:
                raise ConfigurationError(
                    f"{name} is an option of a framed stream: a Cuttlefish HMI is its device's WebRTC streamer"
                )
        for name in ("operator_verify", "input_relay"):
            if not isinstance(getattr(self, name), bool):
                raise ConfigurationError(f"{name} must be true or false")
        interval = self.session_interval_s
        if isinstance(interval, bool) or not isinstance(interval, int | float) or not 0 <= interval <= 60:
            raise ConfigurationError("session_interval_s must be a number of seconds from 0 to 60")
        if self.operator_url is not None and (
            not isinstance(self.operator_url, str) or not self.operator_url.startswith(("http://", "https://"))
        ):
            raise ConfigurationError("operator_url must be an http:// or https:// address")
        self._displays = self._parse_displays()

    def _parse_displays(self) -> tuple[DisplayCaps, ...]:
        """The displays of the configuration: each an id or a mapping with ``id``, ``label``, ``width``, ``height``."""
        if self.displays is None:
            return ()
        if not isinstance(self.displays, list):
            raise ConfigurationError("displays must be a list")
        try:
            displays = tuple(DisplayCaps.parse(item) for item in self.displays)
        except ValueError as e:
            raise ConfigurationError(str(e)) from e
        if len({display.id for display in displays}) != len(displays):
            raise ConfigurationError("a display id is used once")
        return displays

    def _operator_url(self) -> str:
        if self.operator_url:
            return self.operator_url
        device = self.device
        if device.webui_port:
            return f"http://127.0.0.1:{device.webui_port}"
        return device.webrtc_url or f"{device.scheme}://{device.host}:1080"

    def make_source(self) -> HmiSource:
        """The source, for this device's operator, relay and device id."""
        device = self.device
        return CuttlefishSource(
            operator=Operator(self._operator_url(), verify=self.operator_verify),
            device_id=device._webrtc_device_id,
            relay=("127.0.0.1", device.turn_port) if device.turn_port else None,
            control=self.control,
            displays=self._displays,
            input_relay=self.input_relay,
            inventory=self._inventory_displays,
            session_interval_s=self.session_interval_s,
        )

    def _inventory_displays(self) -> tuple[DisplayCaps, ...]:
        """The device's displays as its inventory lists them now (none while it is not running)."""
        device = self.device
        inventory = device._backend.get_cvd(device._cvd_group or device.group, device._cvd_name or device.name)
        return inventory_displays(inventory)

    @export
    def hmi_info(self) -> dict:
        """What this HMI is and takes. The displays and their sizes are the device's own: its inventory is asked
        (not more than every few seconds), so they are there as soon as the device runs, before any viewer.
        """
        source = self._the_source()
        if isinstance(source, CuttlefishSource):
            source.refresh_displays()
        return super().hmi_info()


def validate_hmi_config(config: Any) -> None:
    """Check a device's ``hmi`` option before its child is built: a mapping of options this HMI has.

    Raises:
        ConfigurationError: If it is not a mapping, or names an option that is not one (never a ``TypeError``).
    """
    if config is None:
        return
    allowed = {f.name for f in dataclasses.fields(CuttlefishHmi) if f.init} - _NOT_OPTIONS
    if isinstance(config, dict) and not set(config) - allowed:
        return
    unknown = sorted(map(str, set(config) - allowed)) if isinstance(config, dict) else []
    hint = f" (not options: {', '.join(unknown)})" if unknown else ""
    raise ConfigurationError(f"hmi accepts only {', '.join(sorted(allowed))}{hint}")
