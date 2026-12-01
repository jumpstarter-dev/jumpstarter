import math
import pickle

import pytest
from pydantic import BaseModel, ValidationError

from .units import WIRE_CONTEXT, NonNegativeSpeed, PositiveSpeed, Speed, SpeedUnit


class _Model(BaseModel):
    speed: NonNegativeSpeed
    climb: Speed | None = None
    target: PositiveSpeed | None = None


@pytest.mark.parametrize(
    ("speed", "mps"),
    [
        (Speed.mps(13), 13.0),
        (Speed.kmh(36), 10.0),
        (Speed.mph(30), 13.4112),
        (Speed.fps(10), 3.048),
        (Speed.knots(10), 5.144444),
    ],
)
def test_conversion_to_meters_per_second(speed, mps):
    assert speed.to_mps() == pytest.approx(mps)


def test_conversion_between_units():
    assert Speed.kmh(100).to(SpeedUnit.MPH) == pytest.approx(62.137119)
    assert Speed.mph(60).to(SpeedUnit.FPS) == pytest.approx(88.0)
    for unit in SpeedUnit:
        assert Speed.of(42, unit).to(unit) == pytest.approx(42)


def test_a_speed_is_a_value_ordered_by_magnitude():
    assert Speed.kmh(36) == Speed.mps(10)
    assert Speed.mph(30) > Speed.kmh(30) > Speed.mps(1)
    assert len({Speed.kmh(36), Speed.mps(10)}) == 1
    assert Speed.mps(1) != 1
    with pytest.raises(ValidationError):
        Speed.mps(1).meters_per_second = 2  # ty: ignore[invalid-assignment]
    assert pickle.loads(pickle.dumps(Speed.kmh(50))) == Speed.kmh(50)
    assert str(Speed.mps(13.5)) == "13.5 m/s"


def test_units_are_ucum_codes():
    assert [u.value for u in SpeedUnit] == ["m/s", "km/h", "[mi_i]/h", "[ft_i]/s", "[kn_i]"]


def test_rejects_non_numbers_and_non_finite_values():
    with pytest.raises(ValidationError):
        Speed.mps(math.inf)
    with pytest.raises(TypeError):
        Speed.of("13", SpeedUnit.MPS)  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        Speed.mps(True)
    with pytest.raises(ValueError):
        Speed.of(1, "furlong/fortnight")  # ty: ignore[invalid-argument-type]
    assert Speed(meters_per_second=13) == Speed.mps(13)  # the field name carries the unit


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("50km/h", Speed.kmh(50)),
        ("30 mi/h", Speed.mph(30)),
        ("30mph", Speed.mph(30)),
        ("30[mi_i]/h", Speed.mph(30)),
        ("10ft/s", Speed.fps(10)),
        ("13 M/S", Speed.mps(13)),
        ("-2.5m/s", Speed.mps(-2.5)),
        (".5 kn", Speed.knots(0.5)),
        ("20 knots", Speed.knots(20)),
    ],
)
def test_parse(text, expected):
    assert Speed.parse(text) == expected


@pytest.mark.parametrize("text", ["13", "fast", "13 furlongs/fortnight", "km/h", ""])
def test_parse_requires_a_number_and_a_known_unit(text):
    with pytest.raises(ValueError):
        Speed.parse(text)


def test_python_fields_take_only_speeds():
    assert _Model(speed=Speed.kmh(36)).speed == Speed.mps(10)
    for loose in (10, 10.0, "36km/h", {"value": 10, "unit": "m/s"}, True):
        with pytest.raises(ValidationError):
            _Model(speed=loose)  # ty: ignore[invalid-argument-type]


def test_the_wire_is_a_number_of_meters_per_second():
    model = _Model(speed=Speed.kmh(36), climb=Speed.fps(-10))
    assert model.model_dump(mode="json") == {"speed": 10.0, "climb": -3.048, "target": None}
    assert model.model_dump()["speed"] == {"meters_per_second": 10.0}  # Python mode: the named field
    assert _Model.model_validate(model.model_dump()) == model
    assert _Model.model_validate_json(model.model_dump_json()) == model
    assert _Model.model_validate({"speed": 10.0}, context={WIRE_CONTEXT: True}).speed == Speed.mps(10)
    for bad in ('{"speed": "10"}', '{"speed": {"value": 10, "unit": "m/s"}}', '{"speed": NaN}'):
        with pytest.raises(ValidationError):
            _Model.model_validate_json(bad)


def test_field_constraints():
    with pytest.raises(ValidationError, match="negative"):
        _Model(speed=Speed.mps(-1))
    with pytest.raises(ValidationError, match="negative"):
        _Model.model_validate_json('{"speed": -1}')
    with pytest.raises(ValidationError, match="greater than zero"):
        _Model(speed=Speed.mps(0), target=Speed.kmh(0))


def test_json_schema_is_a_number():
    speed = _Model.model_json_schema()["$defs"]["Speed"]
    assert speed["type"] == "number"
    assert "meters per second" in speed["description"]
