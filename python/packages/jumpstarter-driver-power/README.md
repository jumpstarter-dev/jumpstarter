# Power Driver

`jumpstarter-driver-power` provides functionality for interacting with power
control devices.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-power
```

## Configuration

Example configuration:

```yaml
export:
  power:
    type: jumpstarter_driver_power.driver.MockPower
```

## Power groups

`PowerGroup` switches several outputs as one power supply. For example, on
some devices, the USB data connection backfeeds power separately from the
actual power supply, so the device stays powered until both are switched off.
Switching both with one power driver makes `j power off` and `j power cycle`
work as expected.

`on` switches the children in configuration order, and `off` in reverse
order, so list the main supply first. If a child fails to switch, `on` or
`off` stops and raises the error, so the children not yet switched keep the
device either fully powered or off: switching the supply off after a failed
USB off would leave the device powered over USB alone. Children provide
`on()` and `off()` taking no arguments: other power drivers, or digital
outputs.

```yaml
export:
  power:
    type: jumpstarter_driver_power.driver.PowerGroup
    children:
      supply:
        type: jumpstarter_driver_gpiod.driver.DigitalOutput
        config:
          device: /dev/gpiochip0
          line: 2
      usb:
        type: jumpstarter_driver_gpiod.driver.DigitalOutput
        config:
          device: /dev/gpiochip0
          line: 3
```

`status` reports `on` or `off` when all children agree. When they do not, it
reports `unknown` if a child has no `status()` or reports `unknown`, and
`mixed` otherwise. `read` is not supported.

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_power.client.PowerClient()
    :members: on, off, read, cycle, status
```

`status` is optional for power drivers. It returns the state the driver reports
(for example `on`, `off`, or `unknown`), or `None` when the driver cannot report
its state. `j power status` exits with an error in that case.
