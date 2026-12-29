"""Speeds with units.

A :class:`Speed` is built from a number and a unit and holds the speed in
meters per second, the SI unit. In Python a bare number is never a speed, so a
value in km/h cannot be taken for m/s by accident, and type checkers say so:

>>> s = Speed.kmh(50)
>>> round(s.to(SpeedUnit.MPH), 2)
31.07
>>> round(s.to_mps(), 3)
13.889
>>> Speed.parse("30 mi/h") == Speed.mph(30)
True
>>> Speed.kmh(36) == Speed.mps(10)
True

In JSON a speed is a plain number of meters per second, as in the W3C
Geolocation API and Android's ``Location``. That bare number is accepted only
when decoding the wire format (JSON text, or Python data passed through
:func:`~jumpstarter_driver_gnss.common.from_wire`), never from Python code.
"""

from __future__ import annotations

import re
from enum import StrEnum
from functools import total_ordering
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema

#: Validation context key that marks Python data as decoded from the wire format.
WIRE_CONTEXT = "jumpstarter_driver_gnss.wire"


class SpeedUnit(StrEnum):
    """A unit of speed, valued by its case-sensitive UCUM code."""

    MPS = "m/s"
    """Meters per second, the SI unit."""
    KMH = "km/h"
    """Kilometers per hour."""
    MPH = "[mi_i]/h"
    """International miles per hour."""
    FPS = "[ft_i]/s"
    """International feet per second."""
    KNOTS = "[kn_i]"
    """International knots (nautical miles per hour)."""


#: Exact conversions to meters per second, as (numerator, denominator).
_TO_MPS: dict[SpeedUnit, tuple[float, float]] = {
    SpeedUnit.MPS: (1, 1),
    SpeedUnit.KMH: (1000, 3600),
    SpeedUnit.MPH: (1609.344, 3600),
    SpeedUnit.FPS: (0.3048, 1),
    SpeedUnit.KNOTS: (1852, 3600),
}

#: Everyday spellings :meth:`Speed.parse` understands besides the UCUM codes.
_ALIASES: dict[str, SpeedUnit] = {
    "mps": SpeedUnit.MPS,
    "kph": SpeedUnit.KMH,
    "kmh": SpeedUnit.KMH,
    "mi/h": SpeedUnit.MPH,
    "mph": SpeedUnit.MPH,
    "ft/s": SpeedUnit.FPS,
    "fps": SpeedUnit.FPS,
    "kn": SpeedUnit.KNOTS,
    "kt": SpeedUnit.KNOTS,
    "kts": SpeedUnit.KNOTS,
    "knots": SpeedUnit.KNOTS,
}
_BY_NAME: dict[str, SpeedUnit] = {u.value.lower(): u for u in SpeedUnit} | _ALIASES
_SPEED_TEXT = re.compile(r"\s*([-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+))\s*([a-z_/\[\]]+)\s*", re.IGNORECASE)


@total_ordering
class Speed(BaseModel):
    """A speed. Build one in the unit you have (``Speed.kmh(50)``), read it in the
    unit you need (``speed.to(SpeedUnit.MPH)``); it is compared, ordered and
    hashed by its value in meters per second."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    meters_per_second: Annotated[float, Field(allow_inf_nan=False)]
    """The speed in meters per second, the SI unit."""

    @classmethod
    def of(cls, value: float, unit: SpeedUnit) -> Speed:
        """A speed of ``value`` in ``unit``."""
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise TypeError(f"a speed's value must be a number, got {value!r}")
        numerator, denominator = _TO_MPS[SpeedUnit(unit)]
        return cls(meters_per_second=float(value) * numerator / denominator)

    @classmethod
    def mps(cls, value: float) -> Speed:
        """A speed in meters per second."""
        return cls.of(value, SpeedUnit.MPS)

    @classmethod
    def kmh(cls, value: float) -> Speed:
        """A speed in kilometers per hour."""
        return cls.of(value, SpeedUnit.KMH)

    @classmethod
    def mph(cls, value: float) -> Speed:
        """A speed in miles per hour."""
        return cls.of(value, SpeedUnit.MPH)

    @classmethod
    def fps(cls, value: float) -> Speed:
        """A speed in feet per second."""
        return cls.of(value, SpeedUnit.FPS)

    @classmethod
    def knots(cls, value: float) -> Speed:
        """A speed in knots."""
        return cls.of(value, SpeedUnit.KNOTS)

    @classmethod
    def parse(cls, text: str) -> Speed:
        """A speed from text with a unit, for command lines: ``"50km/h"``,
        ``"30 mi/h"``, ``"10ft/s"``, ``"13m/s"``, ``"20kn"``, a UCUM code
        (``"30[mi_i]/h"``) or ``kph``, ``mph``, ``fps``, ``mps``, ``knots``. A number
        without a unit is refused."""
        match = _SPEED_TEXT.fullmatch(text)
        if not match:
            raise ValueError(f"not a speed with a unit: {text!r} (try 13m/s, 50km/h, 30mi/h or 10ft/s)")
        number, name = float(match.group(1)), match.group(2)
        unit = _BY_NAME.get(name.lower())
        if unit is None:
            raise ValueError(f"unknown speed unit {name!r}; use one of {', '.join(_BY_NAME)}")
        return cls.of(number, unit)

    def to(self, unit: SpeedUnit) -> float:
        """The speed as a number in ``unit``."""
        numerator, denominator = _TO_MPS[unit]
        return self.meters_per_second * denominator / numerator

    def to_mps(self) -> float:
        """The speed as a number of meters per second."""
        return self.meters_per_second

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Speed):
            return NotImplemented
        return self.meters_per_second < other.meters_per_second

    def __repr__(self) -> str:
        return f"Speed.mps({self.meters_per_second!r})"

    def __str__(self) -> str:
        return f"{self.meters_per_second:g} m/s"

    @model_validator(mode="before")
    @classmethod
    def _from_wire(cls, data: Any, info: ValidationInfo) -> Any:
        """On the wire a speed is a bare number of meters per second: accepted from
        JSON, or from Python data marked as wire data, and nowhere else."""
        if isinstance(data, int | float) and not isinstance(data, bool):
            if info.mode == "json" or (info.context and info.context.get(WIRE_CONTEXT)):
                return {"meters_per_second": data}
            raise ValueError(f"expected a Speed, such as Speed.kmh(50), got the bare number {data!r}")
        return data

    @model_serializer(mode="wrap", when_used="json")
    def _to_wire(self, handler: SerializerFunctionWrapHandler) -> float:
        return self.meters_per_second

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "number", "description": "Speed in meters per second (m/s)"}


def _non_negative(speed: Speed) -> Speed:
    if speed.meters_per_second < 0:
        raise ValueError("speed must not be negative")
    return speed


def _positive(speed: Speed) -> Speed:
    if speed.meters_per_second <= 0:
        raise ValueError("speed must be greater than zero")
    return speed


NonNegativeSpeed = Annotated[Speed, AfterValidator(_non_negative)]
"""A speed that may be zero but not negative."""
PositiveSpeed = Annotated[Speed, AfterValidator(_positive)]
"""A speed greater than zero."""
