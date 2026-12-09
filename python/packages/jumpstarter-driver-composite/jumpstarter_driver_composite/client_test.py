import sys
from unittest.mock import MagicMock

import pytest

from .client import CompositeClient


def test_failed_construction_is_finalized_quietly(monkeypatch):
    """A client whose constructor raised still reaches __del__ -> close() with
    no children set. That used to recurse through __getattr__ until the stack
    overflowed, which Python could only report as an unraisable exception."""
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)

    with pytest.raises(TypeError):
        CompositeClient()  # ty: ignore[missing-argument]  # missing stub, portal and stack

    assert unraisable == []


def test_close_closes_children():
    power = MagicMock()
    serial = MagicMock()
    client = CompositeClient(
        stub=MagicMock(), portal=MagicMock(), stack=MagicMock(), children={"power": power, "serial": serial}
    )

    client.close()

    power.close.assert_called_once_with()
    serial.close.assert_called_once_with()
