"""The data model of the GNSS interface.

Every GNSS backend, whatever the device speaks natively (NMEA 0183, a vendor
binary protocol, an emulator console, a mock-location API), consumes and
reports these models. A backend converts them to its wire format and says,
through :class:`GnssCapabilities`, which fields it can carry.

Conventions, for every model in this module. Where a standard defines a field,
the model follows it: the W3C Geolocation API and Android's ``Location`` for the
fix, RFC 7946 (GeoJSON) for coordinate arrays, RFC 3339 for times, UCUM for
units and ISO 8855 for the vehicle frame.

* A :class:`Position` is a WGS84 point: latitude and longitude in decimal
  degrees, ``altitude`` in meters above the WGS84 ellipsoid (as in W3C, Android
  and GeoJSON). Formats that carry height above mean sea level (NMEA GGA, for
  one) use ``geoid_separation``: ``msl = altitude - geoid_separation``.
* Speeds are :class:`~jumpstarter_driver_gnss.units.Speed` values: built with a
  unit in Python (``Speed.kmh(50)``, where a bare number is refused) and written
  in JSON as a plain number of meters per second, as W3C and Android do.
* Angles are in degrees, measured clockwise from true north and normalized to
  ``[0, 360)``. ``course`` is the direction of travel (what W3C calls
  ``heading`` and Android ``bearing``); ``vehicle_heading`` is where the vehicle
  points.
* Accuracies are 68% (one sigma), as in W3C and Android. Distances are in meters,
  durations in seconds. A field left ``None`` is unknown, not zero.
* Times are timezone-aware UTC datetimes (RFC 3339 in JSON). A ``time`` left out
  is filled in by the exporter's clock when the update is delivered.
* Vehicle-frame vectors (:class:`DeadReckoning`) follow ISO 8855: x forward,
  y left, z up. A positive yaw rate is a left (counter-clockwise) turn.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .units import WIRE_CONTEXT, NonNegativeSpeed, PositiveSpeed, Speed

Finite = Annotated[float, Field(allow_inf_nan=False)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Elevation = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]


def _wrap_degrees(value: float | None) -> float | None:
    return None if value is None else value % 360.0


class FixQuality(StrEnum):
    """What kind of solution a fix is."""

    NO_FIX = "no_fix"
    DEAD_RECKONING = "dead_reckoning"
    """Dead reckoning only, no GNSS contribution."""
    FIX_2D = "2d"
    FIX_3D = "3d"
    GNSS_DR = "gnss_dr"
    """GNSS combined with dead reckoning."""
    DGNSS = "dgnss"
    RTK_FLOAT = "rtk_float"
    RTK_FIXED = "rtk_fixed"


class Constellation(StrEnum):
    GPS = "gps"
    GLONASS = "glonass"
    GALILEO = "galileo"
    BEIDOU = "beidou"
    QZSS = "qzss"
    NAVIC = "navic"
    SBAS = "sbas"


class SignalState(StrEnum):
    """What the receiver as a whole is doing."""

    OK = "ok"
    """Receiving: fixes are delivered."""
    NO_FIX = "no_fix"
    """The receiver is alive but has no GNSS fix, as in a tunnel. Dead reckoning,
    where the backend carries it, continues."""
    SILENT = "silent"
    """The receiver produces no output at all, as if unplugged."""


class GnssField(StrEnum):
    """An optional part of the model a backend may or may not carry to the device."""

    ALTITUDE = "altitude"
    SPEED = "speed"
    COURSE = "course"
    CLIMB = "climb"
    VEHICLE_HEADING = "vehicle_heading"
    ACCURACY = "accuracy"
    DOP = "dop"
    TIME = "time"
    SATELLITES = "satellites"
    DEAD_RECKONING = "dead_reckoning"


class Position(BaseModel):
    """A point on the WGS84 ellipsoid: a value, compared and hashed by its fields.

    Latitude and longitude are always named, so they cannot be swapped by
    position; GeoJSON's ``[longitude, latitude, altitude]`` order is only used
    through :meth:`from_geojson` and :meth:`to_geojson`.

    >>> p = Position(latitude=48.8584, longitude=2.2945)
    >>> p.to_geojson()
    [2.2945, 48.8584]
    >>> Position.from_geojson([2.2945, 48.8584, 35.0]).altitude
    35.0
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    latitude: Latitude
    """Decimal degrees, north positive, ``[-90, 90]``."""
    longitude: Longitude
    """Decimal degrees, east positive, ``[-180, 180]``."""
    altitude: Finite | None = None
    """Meters above the WGS84 ellipsoid."""

    @classmethod
    def from_geojson(cls, coordinates: list[float] | tuple[float, ...]) -> Position:
        """A position from a GeoJSON (RFC 7946) position: ``[lon, lat]`` or
        ``[lon, lat, alt]``."""
        if len(coordinates) not in (2, 3):
            raise ValueError(f"a GeoJSON position has 2 or 3 elements, got {len(coordinates)}")
        altitude = coordinates[2] if len(coordinates) == 3 else None
        return cls(latitude=coordinates[1], longitude=coordinates[0], altitude=altitude)

    def to_geojson(self) -> list[float]:
        """This position as a GeoJSON (RFC 7946) position, ``[lon, lat(, alt)]``."""
        point = [self.longitude, self.latitude]
        return point if self.altitude is None else [*point, self.altitude]


class GnssFix(BaseModel):
    """One navigation solution, as a receiver would report it."""

    position: Position
    time: AwareDatetime | None = None
    """UTC time of the fix. Left out, the exporter's clock fills it in."""
    quality: FixQuality = FixQuality.FIX_3D
    geoid_separation: Finite | None = None
    """Height of the geoid above the ellipsoid, in meters."""
    speed: NonNegativeSpeed | None = None
    """Speed over ground."""
    course: Finite | None = None
    """Direction of travel, degrees clockwise from true north. Unknown (``None``)
    when stationary."""
    climb: Speed | None = None
    """Vertical speed, positive up."""
    vehicle_heading: Finite | None = None
    """Direction the vehicle points, degrees clockwise from true north. It differs
    from ``course`` when reversing or sliding; left out, receivers that need it
    use ``course``."""
    horizontal_accuracy: NonNegative | None = None
    """Horizontal position error, meters, 68%."""
    vertical_accuracy: NonNegative | None = None
    """Altitude error, meters, 68%."""
    speed_accuracy: NonNegativeSpeed | None = None
    """Speed error, 68%."""
    course_accuracy: NonNegative | None = None
    """Course error, degrees, 68%."""
    hdop: NonNegative | None = None
    vdop: NonNegative | None = None
    pdop: NonNegative | None = None
    satellites_used: Annotated[int, Field(ge=0)] | None = None

    @field_validator("course", "vehicle_heading")
    @classmethod
    def wrap_angles(cls, value: float | None) -> float | None:
        return _wrap_degrees(value)


class Vector3(BaseModel):
    x: Finite
    y: Finite
    z: Finite


class DeadReckoning(BaseModel):
    """Vehicle sensor data a dead-reckoning receiver fuses with GNSS.

    Every field is optional: send what the source has. A backend that needs a
    field its source does not send derives it from the fixes (speed from
    position, yaw rate from course) where it can.
    """

    time: AwareDatetime | None = None
    speed: NonNegativeSpeed | None = None
    """Vehicle (wheel) speed, never negative; see ``reverse``."""
    reverse: bool | None = None
    odometer: NonNegative | None = None
    """Cumulative distance traveled, meters. Backends that speak wheel ticks
    convert with their own ticks-per-meter."""
    angular_rate: Vector3 | None = None
    """Gyroscope, degrees per second, vehicle frame (ISO 8855). ``z`` is the yaw
    rate, positive turning left."""
    acceleration: Vector3 | None = None
    """Accelerometer specific force, m/s², vehicle frame (ISO 8855); about
    +9.81 on ``z`` at rest on level ground."""


class Satellite(BaseModel):
    constellation: Constellation
    svid: Annotated[int, Field(ge=1)]
    """Satellite number within its constellation (the PRN for GPS)."""
    elevation: Elevation
    azimuth: Finite
    cn0: NonNegative
    """Carrier-to-noise density, dB-Hz."""
    used: bool = False
    """Whether the satellite is used in the fix."""

    @field_validator("azimuth")
    @classmethod
    def wrap_azimuth(cls, value: float) -> float:
        return value % 360.0


class GnssUpdate(BaseModel):
    """What the device is told at one instant: any combination of a fix, dead
    reckoning data and the satellites in view.

    This is the unit of the live feed (one JSON object per line) and of
    :meth:`~jumpstarter_driver_gnss.driver.GnssInterface.monitor`.
    """

    fix: GnssFix | None = None
    dead_reckoning: DeadReckoning | None = None
    satellites: list[Satellite] | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> GnssUpdate:
        if self.fix is None and self.dead_reckoning is None and self.satellites is None:
            raise ValueError("an update needs a fix, dead_reckoning or satellites")
        return self


class GnssCapabilities(BaseModel):
    """What a backend can deliver to its device."""

    fields: set[GnssField]
    """The optional parts of the model the device receives. Latitude and longitude
    always are; anything not listed here is dropped on the way."""
    rate: Positive
    """Rate, in Hz, at which the device receives updates."""
    live: bool = True
    """True when a new fix reaches the device within about one update period.
    False for backends that render ahead and hand the device a whole file."""
    latency: NonNegative | None = None
    """Typical seconds from a call to the device seeing it, where known."""
    signal_states: set[SignalState] = Field(default_factory=lambda: {SignalState.OK})
    """The states :meth:`set_signal` can produce on this device."""


class GnssMode(StrEnum):
    IDLE = "idle"
    """Not simulating: the device is on its own source, or has none."""
    HOLD = "hold"
    """Holding the fix given to ``set_fix``."""
    FEED = "feed"
    """Following a live feed."""
    SCENARIO = "scenario"
    """Playing a scenario."""


class GnssStatus(BaseModel):
    mode: GnssMode
    signal: SignalState = SignalState.OK
    paused: bool = False
    last: GnssUpdate | None = None
    """What the device was last told: the newest fix, dead reckoning and
    satellites delivered, each the most recent of its kind."""
    elapsed: NonNegative | None = None
    """Seconds into the scenario, in scenario mode."""
    duration: NonNegative | None = None
    """Length of the scenario in seconds, where it is bounded."""


# ---- scenarios ---------------------------------------------------------------


class _Segment(BaseModel):
    signal: SignalState = SignalState.OK
    """The receiver state during the segment: ``no_fix`` drives through a tunnel,
    the vehicle still moving and dead reckoning still reported."""


class Hold(_Segment):
    """Stay in one place."""

    kind: Literal["hold"] = "hold"
    duration: NonNegative | None = None
    """Seconds; left out, the hold lasts until the scenario is stopped, so it must
    be the last segment."""
    position: Position | None = None
    """Where to hold; left out, where the previous segment ended."""
    vehicle_heading: Finite | None = None
    """Where the vehicle points while it holds; left out, as it arrived."""


class Drive(_Segment):
    """Drive along a path of waypoints at a target speed.

    The vehicle accelerates from rest (or from the previous segment's speed),
    follows the path through each waypoint and, with ``stop``, slows to rest at
    the last one.
    """

    kind: Literal["drive"] = "drive"
    path: Annotated[list[Position], Field(min_length=1)]
    speed: PositiveSpeed
    """Target speed."""
    acceleration: Positive = 2.0
    deceleration: Positive = 3.0
    stop: bool = True
    """Come to rest at the last waypoint."""


class TrajectorySample(GnssUpdate):
    t: NonNegative
    """Seconds from the start of the segment."""


class Trajectory(_Segment):
    """Explicit, time-stamped samples, for anything the other segments cannot
    express. The backend interpolates fixes between samples at its own rate and
    passes dead reckoning and satellites through as given."""

    kind: Literal["trajectory"] = "trajectory"
    samples: Annotated[list[TrajectorySample], Field(min_length=1)]

    @model_validator(mode="after")
    def _increasing(self) -> Trajectory:
        times = [s.t for s in self.samples]
        if any(b <= a for a, b in pairwise(times)):
            raise ValueError("trajectory sample times must be strictly increasing")
        return self


Segment = Annotated[Hold | Drive | Trajectory, Field(discriminator="kind")]


class Scenario(BaseModel):
    """A sequence of segments, played by the exporter on the device's clock."""

    start: Position | None = None
    """The initial position; left out, the first position the segments give."""
    segments: Annotated[list[Segment], Field(min_length=1)]
    loop: bool = False
    """Start over after the last segment, until stopped."""
    start_time: AwareDatetime | None = None
    """UTC time the scenario starts at, for the device's clock; left out, the
    exporter's current time. Some devices set their system clock from GNSS."""
    rate: Positive | None = None
    """Update rate, Hz; left out, the backend's own rate."""

    @model_validator(mode="after")
    def _bounded_holds(self) -> Scenario:
        for i, segment in enumerate(self.segments):
            if isinstance(segment, Hold) and segment.duration is None:
                if i != len(self.segments) - 1:
                    raise ValueError("only the last segment may hold forever")
                if self.loop:
                    raise ValueError("a looping scenario cannot end in a hold that never ends")
        return self

    @model_validator(mode="after")
    def _has_position(self) -> Scenario:
        if self.start is None and not any(_segment_has_position(s) for s in self.segments):
            raise ValueError("the scenario never says where it is: give start or a positioned segment")
        return self


def _segment_has_position(segment: Hold | Drive | Trajectory) -> bool:
    match segment:
        case Hold(position=position):
            return position is not None
        case Drive():
            return True
        case Trajectory(samples=samples):
            return any(s.fix is not None for s in samples)
    return False


def from_wire[M: BaseModel](model: type[M], data: object) -> M:
    """Decode ``data`` that came over the wire as ``model``.

    Jumpstarter hands drivers and clients JSON-shaped Python data rather than
    JSON text, so this is where wire-only forms, such as a speed as a bare
    number of meters per second, are accepted. Python code building models
    directly gets no such leniency.
    """
    return model.model_validate(data, context={WIRE_CONTEXT: True})


def utc_now() -> datetime:
    return datetime.now(UTC)
