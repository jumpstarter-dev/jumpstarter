"""USB hub port power, switched through the Linux sysfs port ``disable`` files."""
import os
import re
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from jumpstarter_driver_power.common import PowerReading
from jumpstarter_driver_power.driver import PowerInterface

from jumpstarter.driver import Driver, export

HUB_LOCATION = re.compile(r"usb[0-9]+|[0-9]+-[1-9][0-9]*(\.[1-9][0-9]*)*")


@dataclass(kw_only=True)
class UsbHubPower(PowerInterface, Driver):
    """VBUS of some or all ports of one USB hub.

    Writing 1 to ``/sys/bus/usb/devices/<hub>/<hub>:1.0/<hub>-port<N>/disable``
    makes the kernel switch the port power off and keep it off; writing 0
    switches it back on. The USB 3 twin of each port, linked as ``peer``, is
    switched with it: on powers the USB 3 ports first, so that a USB 3 device
    does not come up on the USB 2 port at high speed, and off switches them
    last.

    Hubs with ganged power switching only cut VBUS once every port is off:
    leave ``ports`` unset for them. The hub must also support power switching
    at all; many hubs accept the request and keep VBUS on.

    ``on`` and ``off`` are synchronous, so that other drivers can call them
    on this one as a power child.
    """

    #: Hub location, as in /sys/bus/usb/devices, such as ``1-1`` or ``3-2.4``,
    #: or ``usb1`` for the ports of the host's root hub on bus 1. Hubs are
    #: found by the port they are plugged into, since hubs may not have a
    #: unique serial number.
    hub: str
    #: Port numbers; every port of the hub when unset. Required for a root
    #: hub, whose other ports may feed devices the exporter host needs.
    ports: list[int] | None = None
    #: Root of the USB devices in sysfs, for tests.
    sysfs: str = "/sys/bus/usb/devices"

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()
        if not HUB_LOCATION.fullmatch(self.hub):
            raise ValueError(f"hub must be a USB location such as 1-1 or 3-2.4, or a root hub such as usb1, "
                             f"not {self.hub!r}")
        if self.ports is not None and (not self.ports or any(port < 1 for port in self.ports)):
            raise ValueError("ports must list port numbers from 1, or be unset for every port")
        if self.ports is None and self.hub.startswith("usb"):
            raise ValueError(f"ports must be given for root hub {self.hub}: its other ports may feed "
                             "devices the exporter host needs, such as its network adapter")

    def _ports(self) -> list[Path]:
        """The port directories to switch: the USB 3 ports first, then the
        USB 2 ports, whichever of the two twin hubs is configured."""
        # A root hub usbN has its interface at N-0:1.0; other hubs at <hub>:1.0.
        name = f"{self.hub.removeprefix('usb')}-0" if self.hub.startswith("usb") else self.hub
        interface = Path(self.sysfs) / self.hub / f"{name}:1.0"
        if not interface.is_dir():
            raise FileNotFoundError(f"No USB hub at {self.hub}: {interface} does not exist")
        ports = self._hub_ports(interface)
        peers = [(port / "peer").resolve() for port in ports if (port / "peer").exists()]
        for port in ports + peers:
            if not (port / "disable").exists():
                raise FileNotFoundError(f"{port.name} has no disable file: switching USB port power "
                                        "needs Linux 6.0 or later")
        if peers and _superspeed(interface.parent):
            return ports + peers
        return peers + ports

    def _hub_ports(self, interface: Path) -> list[Path]:
        """The configured ports of the hub itself, in port number order."""
        if self.ports is None:
            ports = sorted(interface.glob(f"{self.hub}-port*"),
                           key=lambda path: int(path.name.rpartition("port")[2]))
            if not ports:
                raise FileNotFoundError(f"USB device {self.hub} has no hub ports")
            return ports
        ports = [interface / f"{self.hub}-port{port}" for port in self.ports]
        for port in ports:
            if not port.is_dir():
                raise FileNotFoundError(f"USB hub {self.hub} has no {port.name}")
        return ports

    @staticmethod
    def _switch(port: Path, value: str) -> None:
        disable = port / "disable"
        try:
            fd = os.open(disable, os.O_WRONLY)  # never create: sysfs refuses with EACCES
            try:
                os.write(fd, value.encode())
            finally:
                os.close(fd)
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot switch {port.name}: give the exporter user write access to "
                f"{disable} with a udev rule") from exc
        except OSError as exc:
            raise OSError(f"Cannot switch {port.name}: {exc.strerror or exc}") from exc

    def _switch_all(self, ports: list[Path], value: str, state: str) -> None:
        """Switch every port, even if some fail, then raise an error naming
        the ports that failed."""
        errors = []
        for port in ports:
            try:
                self._switch(port, value)
            except OSError as exc:
                self.logger.error("%s", exc)
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise OSError(f"Cannot switch {len(errors)} ports of USB hub {self.hub} {state}: "
                          + "; ".join(str(exc).removeprefix("Cannot switch ") for exc in errors))
        self.logger.info("USB hub %s %s", self.hub, state)

    @export
    def on(self) -> None:
        """Switch the ports on, the USB 3 ports first. A port that fails does
        not keep the others off."""
        self._switch_all(self._ports(), "0", "on")

    @export
    def off(self) -> None:
        """Switch the ports off, the USB 3 ports last. A port that fails does
        not keep the others on, so that as much as possible is cut."""
        self._switch_all(list(reversed(self._ports())), "1", "off")

    @export
    def status(self) -> str:
        """Return "on" or "off" as the ports' disable files show it, or "unknown"
        when only some of the ports are off. This is the port power the hub
        reports, not a measurement of VBUS."""
        disabled = {(port / "disable").read_text().strip() for port in self._ports()}
        if disabled == {"0"}:
            return "on"
        if disabled == {"1"}:
            return "off"
        return "unknown"

    @export
    def read(self) -> Generator[PowerReading, None, None]:
        raise NotImplementedError("UsbHubPower switches hub ports; it does not measure power")
        yield  # Standard streaming power interface, without fake readings.


def _superspeed(hub: Path) -> bool:
    """Whether the hub is the USB 3 twin, from its speed in Mb/s: "480" for
    USB 2, "5000" or more for USB 3."""
    try:
        speed = (hub / "speed").read_text().strip()
    except OSError:
        return False
    return speed.isdigit() and int(speed) >= 5000
