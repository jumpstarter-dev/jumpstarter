# GNSS Driver

`jumpstarter-driver-gnss` defines the GNSS interface. Use this interface to
tell a device under test (DUT) its position.

All GNSS backends use the same calls. For example, a backend can control an
Android emulator, or a virtual machine that reads [NMEA 0183][nmea] data from a
serial port. A backend can also control a head unit with a dead-reckoning
receiver. Each backend changes the calls into the format of its device. Each
backend also sends updates at the rate that its device expects.

## Sources of position

You can give a position to the device in three ways:

- **Hold a fix** (`set_fix`): The device stays at one position. The fix can
  also show a speed and a course.
- **Play a scenario** (`play`): The exporter runs a sequence of holds, drives
  and trajectories. The exporter controls the timing, thus network delay has
  no effect. The scenario continues if the client disconnects.
- **Feed a live stream** (`feed`): The client sends fixes and dead-reckoning
  data when they occur. The source can be a driving simulator, a recorded
  drive, a reference receiver or a map in a browser.

When you start a source, it replaces the source that runs.

Use `set_signal` to change the receiver state. The state applies to all
sources:

- `ok`: The receiver sends fixes.
- `no_fix`: The receiver operates but has no GNSS fix, for example in a
  tunnel. Dead-reckoning data continues.
- `silent`: The receiver sends no data, for example when it is disconnected.

Use `stop` to stop the simulation. The device then uses its own receiver, if it
has one.

This package contains:

- The interface and its data model.
- The client and its command-line interface (CLI).
- `MockGnss`, a backend without a device, for tests.

The backends for real targets are in the driver packages of those targets.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-gnss
```

## Configuration

```yaml
export:
  gnss:
    type: jumpstarter_driver_gnss.driver.MockGnss
    config:
      rate: 1.0  # Hz
```

## Usage

### CLI

Use these commands in a `jmp shell`:

```console
$ j gnss set 48.8584,2.2945                          # Hold a position
$ j gnss set 48.8584,2.2945 --speed 50km/h --course 90
$ j gnss drive 48.8584,2.2945 48.8606,2.3376 --speed 30mi/h
$ j gnss signal no_fix                               # Go into a tunnel
$ j gnss signal ok
$ j gnss pause && j gnss resume
$ j gnss monitor -n 5                                # Show the data that the device receives
$ j gnss play scenario.json
$ j gnss feed < drive.jsonl                          # Send a recorded feed
$ j gnss stop
```

Each speed must have a unit: `13m/s`, `50km/h`, `30mi/h` (or `mph`), `10ft/s`
or `20kn`. The CLI does not accept a number without a unit.

### Python

```python
from jumpstarter_driver_gnss.common import DeadReckoning, GnssFix, Position, Vector3
from jumpstarter_driver_gnss.units import Speed, SpeedUnit

gnss = client.gnss
eiffel = Position(latitude=48.8584, longitude=2.2945)

gnss.set_position(eiffel, speed=Speed.kmh(50), course=90)
gnss.drive([eiffel, Position(latitude=48.8606, longitude=2.3376)], speed=Speed.mph(30))

with gnss.feeder() as feed:  # For example, one update for each tick of a simulator
    feed.send(GnssFix(position=eiffel, speed=Speed.mps(13.9), course=90))
    feed.send(DeadReckoning(speed=Speed.mps(13.9), angular_rate=Vector3(x=0, y=0, z=-2.5)))

for update in gnss.monitor():
    if update.fix and update.fix.speed:
        print(update.fix.position, update.fix.speed.to(SpeedUnit.KMH))
```

## Data model

The data model uses standard definitions where they exist:

| Subject | Standard |
| --- | --- |
| Meaning of the fix fields | [W3C Geolocation API][w3c-geolocation] and [Android `Location`][android-location] |
| Coordinate reference system | [WGS 84 (EPSG:4326)][wgs84] |
| Coordinate arrays | [GeoJSON, RFC 7946][rfc7946] |
| Timestamps | [RFC 3339][rfc3339] |
| Units of measure | [UCUM][ucum] |
| Vehicle axes | [ISO 8855][iso8855] |
| Format of the live feed | [JSON Lines][jsonlines] |

A field with the value `None` is unknown. `None` does not mean zero.

### Positions

A `Position` has these fields:

- `latitude`: Decimal degrees, from -90 to 90. North is positive.
- `longitude`: Decimal degrees, from -180 to 180. East is positive.
- `altitude`: Meters above the WGS 84 ellipsoid. This field is optional.

The fields always have names. Thus, you cannot put latitude and longitude in the
wrong order. GeoJSON puts longitude first: `[longitude, latitude, altitude]`.
Use `Position.from_geojson()` and `Position.to_geojson()` to change between the
two formats.

Some formats use the height above mean sea level, for example the NMEA GGA
sentence. For these formats, a backend uses `geoid_separation`:
`msl = altitude - geoid_separation`.

### Speeds

In Python, a `Speed` always has a unit. Use one of these methods to make a
speed: `Speed.mps()`, `Speed.kmh()`, `Speed.mph()`, `Speed.fps()`,
`Speed.knots()` or `Speed.of(value, unit)`.

Python code cannot use a number without a unit as a speed. Type checkers find
this error, and validation also stops it.

In JSON, a speed is a number in meters per second, the same as in W3C and
Android: `"speed": 13.9`.

Use `speed.to(SpeedUnit.KMH)` to read a speed in a different unit. The values
of `SpeedUnit` are UCUM codes.

### Angles

Angles are in degrees, from 0 to 360, clockwise from true north.

- `course` is the direction of travel. W3C calls this value `heading`. Android
  calls it `bearing`.
- `vehicle_heading` is the direction in which the vehicle points. This value is
  different from `course` when the vehicle moves backward.

### Accuracy and time

Accuracy values are in meters, at the 68% confidence level (one standard
deviation). W3C and Android use the same definition.

All times are in UTC. JSON uses the RFC 3339 format for times. If an update has
no `time`, the exporter clock sets it.

### Models

| Model | Contents |
| --- | --- |
| `GnssFix` | One navigation solution: `position`, `quality`, `speed`, `course`, `climb`, `vehicle_heading`, accuracies, DOPs and `satellites_used` |
| `DeadReckoning` | The vehicle sensor data that a dead-reckoning receiver uses: wheel `speed`, `reverse`, `odometer`, gyroscope `angular_rate` and `acceleration`. The axes are the ISO 8855 vehicle axes: x forward, y left, z up |
| `Satellite` | One satellite in view: `constellation`, `svid`, `elevation`, `azimuth`, `cn0` and `used` |
| `GnssUpdate` | A fix, dead-reckoning data, satellites, or a combination of them. The feed and `monitor` use this model |
| `Scenario` | A list of `Hold`, `Drive` and `Trajectory` segments, with `loop`, `start_time` and `rate` |
| `GnssCapabilities` | The fields that a backend sends to its device (`fields`), its update `rate`, and if it is `live` |

A backend always sends the position to the device. It sends the other fields
only if the device can use them. `capabilities().fields` shows the fields that
a backend sends.

If a backend needs a field that its source does not send, the backend
calculates the field where possible. For example, a backend can calculate
dead-reckoning data from the movement between fixes.

### Live feed

The `feed` method opens a byte stream in the JSON Lines format. Each line
contains one `GnssUpdate`:

```json
{"fix": {"position": {"latitude": 48.8584, "longitude": 2.2945}, "speed": 13.9, "course": 90}}
{"dead_reckoning": {"speed": 13.9, "reverse": false, "angular_rate": {"x": 0, "y": 0, "z": -2.5}}}
```

An update has an effect when the exporter receives it. Between updates, the
backend continues to send the last state to the device at the device rate.

A new feed replaces an old feed. `set_fix`, `play` and `stop` also replace a
feed.

### Scenarios

```json
{
  "segments": [
    {"kind": "drive", "speed": 13.9,
     "path": [{"latitude": 48.8584, "longitude": 2.2945}, {"latitude": 48.8606, "longitude": 2.3376}]},
    {"kind": "drive", "speed": 13.9, "signal": "no_fix",
     "path": [{"latitude": 48.8620, "longitude": 2.3500}]},
    {"kind": "hold"}
  ]
}
```

The `signal` field of a segment sets the receiver state during that segment.
In this example, the second drive goes through a tunnel. The vehicle continues
to move, but the receiver has no fix.

`start_time` sets the UTC time that the device receives.

```{caution}
Some devices set their system clock from the GNSS time. Do not set
`start_time` unless the test needs a different date.
```

## Write a backend

To write a backend:

1. Implement `GnssInterface` on a `Driver` class. All methods of the interface
   are abstract.
2. Return correct values from `capabilities()`. A caller must know, without a
   test, if the backend does not send a field or cannot go to `silent`.
3. Read each speed in the unit that the device uses. For example, use
   `fix.speed.to(SpeedUnit.KNOTS)` for NMEA 0183.
4. Send each update that the device receives to `monitor`. Tests use `monitor`
   to make sure that the device received the correct data.

## References

- [W3C Geolocation API][w3c-geolocation]: field names, units and the 68%
  accuracy level.
- [Android `Location`][android-location]: the Android definitions of the same
  fields.
- [WGS 84 (EPSG:4326)][wgs84]: the coordinate reference system of all positions.
- [RFC 7946: The GeoJSON Format][rfc7946]: coordinate arrays, longitude first.
- [RFC 3339: Date and Time on the Internet: Timestamps][rfc3339]: the time format
  in JSON.
- [UCUM: The Unified Code for Units of Measure][ucum]: the codes of `SpeedUnit`.
- [ISO 8855: Road vehicles, vehicle dynamics and road-holding ability,
  vocabulary][iso8855]: the vehicle axes of `DeadReckoning`.
- [JSON Lines][jsonlines]: the format of the live feed.
- [NMEA 0183][nmea]: the serial data format of many GNSS receivers.

[w3c-geolocation]: https://www.w3.org/TR/geolocation/
[android-location]: https://developer.android.com/reference/android/location/Location
[wgs84]: https://epsg.io/4326
[rfc7946]: https://www.rfc-editor.org/rfc/rfc7946
[rfc3339]: https://www.rfc-editor.org/rfc/rfc3339
[ucum]: https://ucum.org/ucum
[iso8855]: https://www.iso.org/standard/51180.html
[jsonlines]: https://jsonlines.org/
[nmea]: https://www.nmea.org/nmea-0183.html

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_gnss.client.GnssClient()
    :members:

.. autoclass:: jumpstarter_driver_gnss.driver.GnssInterface()
    :members:

.. autoclass:: jumpstarter_driver_gnss.driver.MockGnss()

.. autoclass:: jumpstarter_driver_gnss.common.Position()
    :members: from_geojson, to_geojson

.. autoclass:: jumpstarter_driver_gnss.units.Speed()
    :members: of, mps, kmh, mph, fps, knots, parse, to, to_mps

.. autoclass:: jumpstarter_driver_gnss.units.SpeedUnit()
    :members:
```
