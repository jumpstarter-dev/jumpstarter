# USB Hub Power Driver

`jumpstarter-driver-usb-hub-power` switches VBUS on the ports of a USB hub
attached to the {term}`exporter`, through the Linux sysfs port files. A typical
use is to cut a device's USB connections together with its supply, so that a
USB-UART adapter or a USB device port cannot back-power the device while it is
off.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-usb-hub-power
```

## Configuration

Example configuration:

```yaml
export:
  power:
    type: jumpstarter_driver_usb_hub_power.driver.UsbHubPower
    config:
      hub: "1-1"
      # ports: [2, 4]
```

### Config parameters

| Parameter | Description                                                                                | Type      | Required | Default                |
| --------- | ------------------------------------------------------------------------------------------ | --------- | -------- | ---------------------- |
| hub       | Hub location in `/sys/bus/usb/devices`, such as `1-1` or `3-2.4`, or `usb1` for a root hub | str       | yes      |                        |
| ports     | Port numbers to switch; required for a root hub                                            | list[int] | no       | every port of the hub  |
| sysfs     | Root of the USB devices in sysfs, for tests                                                | str       | no       | `/sys/bus/usb/devices` |

The hub is found by its location, that is, by the host ports it is plugged
into, since hubs may not have a unique serial number. Moving the hub to another
port changes its location. A root hub, the host's own ports, is named after its
bus, such as `usb1`. Only some hosts can switch the power of their own ports.
`ports` is required for a root hub, since its other ports may feed devices the
exporter host needs: on a Raspberry Pi 3, for example, the single root port
feeds the on-board hub and the Ethernet adapter.

## How it works

Writing `1` to `/sys/bus/usb/devices/<hub>/<hub>:1.0/<hub>-port<N>/disable`
makes the kernel switch the port power off and keep it off; `0` switches it
back on. A USB 3 hub appears as two hubs, one for USB 2 and one for USB 3,
whose ports are linked to each other as `peer`: the driver switches the USB 3
twin of each port too, since VBUS only goes off once both are off. Configure
the USB 2 twin as `hub`: a hub can have more USB 2 ports than USB 3 ports, and
configuring the USB 3 twin would leave the extra ones on. `on` powers the USB 3 ports
first, so that a USB 3 device does not come up on the USB 2 port at high
speed, and `off` switches them last.

The kernel links twins as `peer` only when it can match them: an external hub's
ports only if the port it is plugged into has a peer itself. Without the link,
the USB 3 twin is not switched and keeps VBUS on.

The `disable` files appeared in Linux 6.0. The kernel keeps a port off only
while the hub stays connected: if the hub is reconnected or the exporter host
reboots, its ports come back powered.

The hub must support port power switching, which most hubs do not: `lsusb -v`
shows it as `wHubCharacteristic`. Hubs with per-port switching can switch each
port; hubs with ganged switching cut VBUS only once every port is off, so
leave `ports` unset for them. Some hubs that claim switching still keep VBUS
on, so check that a bus-powered device on the hub loses power before relying
on one.
[uhubctl](https://github.com/mvp/uhubctl) lists hubs known to work.

`on` and `off` are synchronous, so the driver can be a child of other drivers
that switch power themselves. One driver instance may switch a set of ports:
those listed in `ports`, or every port of the hub, together with their USB 3
twins. If one of them fails to switch, `on` and `off` still switch the rest,
then raise an error naming each port that failed.
`status` reports `on`, `off`, or `unknown` when only some of the ports are off.
It shows the port power the hub reports, not a measurement of VBUS.

### Permissions

The `disable` files belong to root. A udev rule gives the exporter's group
write access to them, for example for the `plugdev` group, with the hub's
vendor and product IDs from `lsusb` in place of `vvvv` and `pppp`:

```text
ACTION!="remove", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_interface", DRIVER=="hub", \
  ATTRS{idVendor}=="vvvv", ATTRS{idProduct}=="pppp", \
  RUN+="/bin/sh -c 'chgrp plugdev /sys%p/*-port*/disable; chmod g+w /sys%p/*-port*/disable'"
```

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_usb_hub_power.driver.UsbHubPower()
   :members: on, off, status
```

### Examples

```shell
j power on
j power off
j power cycle --wait 3
j power status
```
