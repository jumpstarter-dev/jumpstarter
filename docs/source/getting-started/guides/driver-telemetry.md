# Driver telemetry

Drivers can publish Prometheus metrics and structured operational events without
starting a server or knowing how the exporter collects telemetry. This page is
the driver-author contract for JEP-0013 Phase 4.

The exporter owns one process-wide registry; drivers declare instruments on it
through `self.metrics` and record events through `self.emit_event()`. Nothing in
a driver talks to Loki, Prometheus, or the Telemetry service directly.

```{note}
Do not start an HTTP server in a driver. The exporter already exposes the
registry (locally and through `MetricsStream` reverse-scrape); a per-driver
endpoint would duplicate it and is explicitly out of scope.
```

## Declare a metric

```python
import time

from jumpstarter.driver import Driver, export

class Power(Driver):
    driver_type = "power"

    @export
    def on(self):
        # Declare and bind first: a definition conflict is an author error, and
        # it should fail the call before the hardware changes.
        transitions = self.metrics.counter(
            "transitions",
            "Power transitions performed by the driver",
            labels=("state", "result"),
        ).labels(state="on", result="success")
        seconds = self.metrics.histogram(
            "transition_seconds",
            "Time spent in a power transition",
            labels=("state",),
        ).labels(state="on")

        started = time.perf_counter()
        self._do_on()
        transitions.inc()
        seconds.observe(time.perf_counter() - started)
        self.emit_event("power on", operation="on", result="success")
```

`self.metrics` offers three constructors:

| Method | Resulting series | Notes |
| --- | --- | --- |
| `self.metrics.counter(name, help, *, labels=())` | `..._total` | Counters get `_total` automatically; do not include it |
| `self.metrics.histogram(name, help, *, labels=(), buckets=None)` | `..._bucket/_sum/_count` | Default buckets unless `buckets=` is given |
| `self.metrics.gauge(name, help, *, labels=())` | bare name | Use `set()`/`inc()` |

Instrument names are prefixed `jumpstarter_driver_<namespace>_`. The namespace
is the driver's package slug (`jumpstarter_driver_power` -> `power`), or the
class attribute `metrics_namespace` when set. Names and label names are
validated when declared: an invalid or reserved name raises immediately.

Declaration is idempotent: declaring the same family twice with the same
definition returns the same instrument. Declaring it with a different type,
help, labels, or buckets raises `MetricConflictError` naming the first differing
field, for example:

```text
jumpstarter_driver_power_transitions_total redefined: help was 'Power transitions', now 'Transitions'
```

Declare at the top of the operation, before it touches hardware: a declaration
error is meant to fail the call, and it should fail it with nothing switched.

## Labels

Every driver series carries two labels the driver does not manage:

| Label | Value | Overridable |
| --- | --- | --- |
| `exporter` | exporter name from the log context, resolved when the sample is recorded | no |
| `driver_type` | the driver's category (see below) | yes, per call or context |

Driver-declared labels are added after those two. Values are bounded to
`^[A-Za-z0-9_.:-]{1,64}$`; a value that does not match (a path, a URL, free text)
is recorded as `other`, with a single warning per metric and label. The bound is
syntax and length, not identity: an IP address or a serial number matches it and
is recorded as written. Keep identifiers out of labels deliberately, and put them
in an exemplar or an event field instead. Series cardinality is the driver
author's responsibility.

## Categories and composite drivers

Each driver declares one category from the documented set:

| Category | Typical drivers |
| --- | --- |
| `power` | `power`, `snmp`, `yepkit` |
| `storage` | `flashers`, `tftp`, `iscsi`, `opendal`, `sdwire` |
| `network` | `network`, `ssh`, `http`, `adb`, `mitmproxy` |
| `serial` | `pyserial` |
| `console` | `uboot` |
| `video` | `video`, `ustreamer` |
| `composite` | `qemu`, `renode`, `corellium`, `cuttlefish` |
| `automotive` | `can`, `doip`, `someip`, `xcp`, `obd` |
| `debug` | `probe-rs` |
| `gpio` | `gpiod`, `copilot` |
| `mobile` | `iosdevice` |
| `wireless` | `ble` |
| `testing` | `tmt`, `appium`, `shell` |

A category names what a driver connects through - an interface, a structure, or
an automation surface - not a product, vendor, or operating system. The driver's
identity is already in the series: the metric name carries its package and every
sample carries `exporter`. Fold rather than add, and pick the category the driver
serves: `appium` and `shell` are `testing`, `iosdevice` is `mobile`, `bluetooth`
is `wireless`. `automotive` (CAN, DoIP, SOME/IP, XCP, OBD) and `debug` (SWD/JTAG
probes) stay because each names an interface family other drivers can share.

Drivers without an explicit `driver_type` class attribute report the category of
their base: a driver built on `CompositeInterface` (for example `iossimulator`)
reports `composite`; one with no base declaration (for example `bt-peer`) falls
back to `other`. Declare `driver_type` to opt into a category yourself.

Values outside the operator's `driverTypeEnum` allowlist are remapped to
`other` by the Telemetry service. The default allowlist covers every category
above; administrators can extend it for site-specific drivers.

Composite drivers attribute delegated work with a context manager instead of a
second class attribute:

```python
with self.metrics.driver_type("storage"):
    self.metrics.counter("reads", "Delegated reads").inc()
```

Inside the block, driver metrics and emitted events report `storage`; outside
they report the class value. The context is task-local, so concurrent RPCs
cannot bleed categories.

The context is *not* visible to the RPC layer. `DriverCall` records the
operation metric for the method after it returns, so an exported composite
method that attributes delegated work with this block will still report the
composite driver's category for `jumpstarter_operations_total`, not `storage`.
Attribute the operation metric by declaring the wrapping method on a composite
driver whose `driver_type` is `composite`, or wrap the delegated `Storage`
method with its own `driver_type("storage")` context. The block above governs
only what is recorded *inside* the block's lifetime.

## Exemplars

Counter and histogram observations attach the same default exemplars as the
core exporter metrics (`client`, `lease_id`) from the request context. Pass
`exemplar=` to override:

```python
self.metrics.counter("reads", "Reads").inc(exemplar={"lease_id": "abc123"})
```

Exemplar keys, ordering, and the 128-character budget are managed by the
Telemetry service and the operator's `exemplarKeys`, not by the driver.

## Events

`self.emit_event(message, *, operation=None, result=None, fields=None,
severity="info")` records one structured operational event. The record carries
`driver_type`, `operation`, `result`, the current `lease_id` and `client`, and
the bounded `fields` map:

```python
self.emit_event(
    "flash failed",
    operation="flash",
    result="failure",
    severity="warning",
    event="power.flash_failed",
    fields={"image": "quay.io/example/image:1"},
)
```

`event=` records a stable, filterable event name in the record's
`structured_fields`. Omit it for ad-hoc events; add it when consumers should
be able to select the event without matching the human-facing `message`.
The name is free-form (typically `<driver>.<action>`); it flows into
`structured_fields`, not into the RPC operation metrics.

Limits mirror the Telemetry service: at most 16 fields, keys up to 64
characters, values up to 256. Reserved log keys (`message`, `levelname`,
`time`, ...) are dropped rather than raising. Emit events for significant
transitions, not per byte; the exporter's log fan-out handles backpressure.

## Failure isolation

Recording and event emission never change an operation's outcome: a metrics or
logging failure while recording is reported once and the operation continues (or
re-raises its own error).

Declaration and label binding are author errors rather than runtime failures: a
conflicting definition, an invalid metric or label name, or an undeclared label
raises immediately. That is why declarations and bindings go at the top of the
operation, before it touches hardware - a bad definition then fails the call with
nothing switched, instead of raising after a device has already moved. Every
reference driver declares first for this reason.

## The catalog and the workspace check

Every family the exporter publishes - the five core families and every driver
family declared in-repo - is listed in
[`driver-telemetry-catalog.json`](../../_static/driver-telemetry-catalog.json).

The checks run from `python/`:

```sh
make driver-telemetry-check          # guard + catalog + docs
UPDATE_CATALOG=1 make driver-telemetry-check   # after adding or renaming a metric
```

The check scans `python/packages/jumpstarter-driver-*` on disk (no imports), so
it sees uninstalled drivers too. It fails when:

- a package declares no `driver_type` and is not listed in
  `python/scripts/_driver_type_baseline.txt`;
- a baseline entry now declares a category (remove the line in that change);
- a declared value is outside the documented set;
- the catalog differs from the source, naming added, removed, or changed rows;
- the docs page disagrees with the documented set (the service default is
  the single source of truth for the allowlist).

The baseline may only shrink. Assigning a category to a grandfathered driver is
part of that driver's change.

## Testing a driver

Unit-test with the real registry, no exporter or cluster:

```python
from jumpstarter.metrics import get_registry
from jumpstarter.metrics._testing import reset_registry_for_tests
from jumpstarter_driver_power.driver import SyncMockPower

def test_power_counts_success():
    reset_registry_for_tests()
    power = SyncMockPower(labels={"jumpstarter.dev/name": "lab-01"}, children={})
    power.on()
    body = get_registry().generate_latest().decode()
    assert 'jumpstarter_driver_power_transitions_total{driver_type="power",exporter="lab-01",result="success",state="on"} 1.0' in body
```

Call `reset_registry_for_tests()` so each test starts from the five core
families; handles held by an older driver instance re-register into the new
registry automatically.

`SyncMockPower` keeps the example synchronous. `MockPower` is async, so exercise
it from an anyio test with `await power.on()` rather than calling it directly: an
un-awaited coroutine produces no series.

### Hardware-in-the-loop checklist

Fake-backed tests cover the code paths in CI. Before claiming a driver is
instrumented on real hardware, verify in a lab:

- [ ] The power path records one `transitions` sample and one event for both a
      successful and a failed transition.
- [ ] The flash path records its counter by `result` and an event carrying the
      image reference.
- [ ] Serial/stream traffic appears as `jumpstarter_stream_bytes_total{tx|rx}`.
- [ ] `driver_type` is the documented category, and a composite reports its
      sub-driver categories for delegated work.
