import pytest
from pydantic import ValidationError

from .common import (
    DeadReckoning,
    Drive,
    GnssFix,
    GnssUpdate,
    Hold,
    Position,
    Satellite,
    Scenario,
    Trajectory,
    TrajectorySample,
    from_wire,
)
from .units import Speed

HERE = Position(latitude=48.8584, longitude=2.2945)


def test_position_validates_ranges_and_finiteness():
    for latitude, longitude in [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0), (0, float("inf"))]:
        with pytest.raises(ValidationError):
            Position(latitude=latitude, longitude=longitude)
    assert Position(latitude=-90, longitude=180).latitude == -90


def test_position_is_a_value():
    a = Position(latitude=1, longitude=2, altitude=3)
    assert a == Position(latitude=1, longitude=2, altitude=3)
    assert len({a, Position(latitude=1, longitude=2, altitude=3)}) == 1
    with pytest.raises(ValidationError):
        a.latitude = 5  # ty: ignore[invalid-assignment]
    with pytest.raises(ValidationError):
        Position(latitude=1, longitude=2, lat=3)  # ty: ignore[unknown-argument]


def test_position_geojson_order_is_longitude_first():
    p = Position.from_geojson([2.2945, 48.8584, 35])
    assert (p.latitude, p.longitude, p.altitude) == (48.8584, 2.2945, 35)
    assert p.to_geojson() == [2.2945, 48.8584, 35]
    assert HERE.to_geojson() == [2.2945, 48.8584]
    with pytest.raises(ValueError):
        Position.from_geojson([1.0])
    with pytest.raises(ValidationError):
        Position.from_geojson([0, 91])


def test_fix_rejects_bad_values():
    with pytest.raises(ValidationError):
        GnssFix(position=HERE, speed=Speed.mps(-1))
    with pytest.raises(ValidationError):
        GnssFix(position=HERE, horizontal_accuracy=-1)


def test_fix_speed_is_a_speed_in_python_and_si_on_the_wire():
    with pytest.raises(ValidationError, match="expected a Speed"):
        GnssFix(position=HERE, speed=13)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        GnssFix(position=HERE, speed="13")  # ty: ignore[invalid-argument-type]
    fix = GnssFix(position=HERE, speed=Speed.kmh(36))
    assert fix.speed == Speed.mps(10)
    assert fix.model_dump(mode="json")["speed"] == 10.0
    assert GnssFix.model_validate_json(fix.model_dump_json()) == fix
    wire = {"position": {"latitude": 1, "longitude": 2}, "speed": 13.4112}
    assert from_wire(GnssFix, wire).speed == Speed.mps(13.4112)
    with pytest.raises(ValidationError):
        GnssFix.model_validate(wire)  # Python data not marked as wire data
    with pytest.raises(ValidationError):
        GnssFix.model_validate_json('{"position": {"latitude": 1, "longitude": 2}, "speed": "13 m/s"}')


def test_unknowns_are_none_not_zero():
    fix = GnssFix(position=HERE)
    assert (fix.speed, fix.course, fix.climb) == (None, None, None)


def test_angles_are_normalized():
    fix = GnssFix(position=HERE, course=-90, vehicle_heading=450)
    assert (fix.course, fix.vehicle_heading) == (270, 90)
    sat = Satellite(constellation="gps", svid=5, elevation=45, azimuth=360, cn0=40)
    assert sat.azimuth == 0


def test_fix_time_must_be_timezone_aware():
    with pytest.raises(ValidationError):
        GnssFix(position=HERE, time="2026-12-01T12:00:00")
    assert GnssFix(position=HERE, time="2026-12-01T12:00:00Z").time is not None


def test_update_needs_content():
    with pytest.raises(ValidationError):
        GnssUpdate()
    assert GnssUpdate(dead_reckoning=DeadReckoning(speed=Speed.mps(3))).fix is None


def test_scenario_round_trips_through_json():
    scenario = Scenario(
        segments=[
            Drive(path=[HERE, Position(latitude=48.86, longitude=2.2945)], speed=Speed.kmh(50)),
            Drive(path=[Position(latitude=48.87, longitude=2.2945)], speed=Speed.mph(30), signal="no_fix"),
            Trajectory(samples=[TrajectorySample(t=0, fix=GnssFix(position=HERE))]),
            Hold(),
        ]
    )
    again = Scenario.model_validate_json(scenario.model_dump_json())
    assert again == scenario
    assert [s.kind for s in again.segments] == ["drive", "drive", "trajectory", "hold"]


def test_drive_needs_a_positive_speed():
    with pytest.raises(ValidationError, match="greater than zero"):
        Drive(path=[HERE], speed=Speed.kmh(0))


def test_only_the_last_segment_may_hold_forever():
    with pytest.raises(ValidationError, match="last segment"):
        Scenario(segments=[Hold(position=HERE), Hold(duration=5)])
    with pytest.raises(ValidationError, match="looping"):
        Scenario(segments=[Hold(position=HERE)], loop=True)


def test_scenario_must_say_where_it_is():
    with pytest.raises(ValidationError, match="never says where"):
        Scenario(segments=[Hold(duration=5)])
    Scenario(start=HERE, segments=[Hold(duration=5)])


def test_trajectory_times_increase():
    with pytest.raises(ValidationError, match="strictly increasing"):
        Trajectory(
            samples=[
                TrajectorySample(t=1, fix=GnssFix(position=HERE)),
                TrajectorySample(t=1, fix=GnssFix(position=HERE)),
            ]
        )
