import time

import pytest
from click.testing import CliRunner

from .client import parse_position
from .common import DeadReckoning, GnssField, GnssFix, GnssMode, GnssUpdate, Position, SignalState
from .driver import MockGnss
from .units import Speed, SpeedUnit
from jumpstarter.client.core import DriverError
from jumpstarter.common.utils import serve

GREENWICH = Position(latitude=51.4769, longitude=-0.0005)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _last_fix(gnss) -> GnssFix:
    last = gnss.status().last
    assert last is not None and last.fix is not None
    return last.fix


def test_capabilities_and_initial_status():
    with serve(MockGnss(rate=10)) as gnss:
        caps = gnss.capabilities()
        assert caps.rate == 10
        assert GnssField.DEAD_RECKONING in caps.fields
        status = gnss.status()
        assert status.mode == GnssMode.IDLE
        assert status.last is None


def test_set_position_holds_and_fills_in_time():
    with serve(MockGnss()) as gnss:
        gnss.set_position(GREENWICH, speed=Speed.kmh(50), course=90)
        assert gnss.status().mode == GnssMode.HOLD
        fix = _last_fix(gnss)
        assert (fix.position, fix.course) == (GREENWICH, 90)
        assert fix.time is not None


def test_speeds_cross_the_wire_as_meters_per_second():
    with serve(MockGnss()) as gnss:
        gnss.set_position(GREENWICH, speed=Speed.kmh(36))
        assert _last_fix(gnss).speed == Speed.mps(10)
        with gnss.feeder() as feed:
            feed.stream.send(b'{"fix": {"position": {"latitude": 1, "longitude": 2}, "speed": 3.048}}\n')
            _wait_for(lambda: _last_fix(gnss).speed == Speed.fps(10))


def test_monitor_starts_with_the_current_state_then_follows():
    with serve(MockGnss()) as gnss:
        gnss.set_position(Position(latitude=1, longitude=2))
        updates = gnss.monitor()
        first = next(updates).fix
        assert first is not None and first.position.latitude == 1
        gnss.set_position(Position(latitude=3, longitude=4))
        second = next(updates).fix
        assert second is not None and second.position.latitude == 3
        updates.close()


def test_feed_delivers_fixes_and_dead_reckoning():
    with serve(MockGnss()) as gnss, gnss.feeder() as feed:
        feed.send(GnssFix(position=Position(latitude=10, longitude=20), speed=Speed.mps(5), course=45))
        _wait_for(lambda: gnss.status().last is not None)
        assert gnss.status().mode == GnssMode.FEED
        feed.send(DeadReckoning(speed=Speed.mps(5), reverse=False))
        _wait_for(lambda: gnss.status().last.dead_reckoning is not None)
        assert _last_fix(gnss).position.latitude == 10  # kept alongside the newer DR


def test_feed_skips_invalid_lines():
    with serve(MockGnss()) as gnss, gnss.feeder() as feed:
        feed.stream.send(b'{"fix": {"position": {"latitude": 999, "longitude": 0}}}\n')
        feed.stream.send(b'{"fix": {"position": {"latitude": 1, "longitude": 0}, "speed": "13km/h"}}\n')
        feed.stream.send(b"\n")
        feed.send(GnssUpdate(fix=GnssFix(position=Position(latitude=5, longitude=6))))
        _wait_for(lambda: gnss.status().last is not None)
        assert _last_fix(gnss).position.latitude == 5


def test_feed_delivers_a_last_line_without_a_newline():
    with serve(MockGnss()) as gnss:
        with gnss.feeder() as feed:
            feed.stream.send(b'{"fix": {"position": {"latitude": 7, "longitude": 8}}}')
        assert _last_fix(gnss).position == Position(latitude=7, longitude=8)


def test_a_replaced_feed_is_ignored():
    with serve(MockGnss()) as gnss, gnss.feeder() as feed:
        feed.send(GnssFix(position=Position(latitude=1, longitude=1)))
        _wait_for(lambda: gnss.status().last is not None)
        gnss.set_position(GREENWICH)  # a newer source takes over
        feed.send(GnssFix(position=Position(latitude=2, longitude=2)))
        time.sleep(0.2)
        assert gnss.status().mode == GnssMode.HOLD
        assert _last_fix(gnss).position == GREENWICH


def test_scenario_controls():
    with serve(MockGnss()) as gnss:
        with pytest.raises(DriverError):
            gnss.pause()
        gnss.drive(
            [Position(latitude=51.47, longitude=-0.01), Position(latitude=51.49, longitude=-0.01)],
            speed=Speed.mph(30),
        )
        assert gnss.status().mode == GnssMode.SCENARIO
        gnss.pause()
        assert gnss.status().paused
        gnss.resume()
        assert not gnss.status().paused
        gnss.set_signal("no_fix")
        assert gnss.status().signal == SignalState.NO_FIX
        gnss.stop()
        status = gnss.status()
        assert (status.mode, status.signal) == (GnssMode.IDLE, SignalState.OK)


def test_parse_position():
    p = parse_position("51.4769, -0.0005, 45")
    assert p == Position(latitude=51.4769, longitude=-0.0005, altitude=45)
    with pytest.raises(ValueError):
        parse_position("51.4769")


def test_cli():
    # pytest live logging (log_cli) resumes its capture over CliRunner's stdout when a
    # driver call logs at INFO, so keep the driver quiet while the CLI output is read.
    with serve(MockGnss(log_level="WARNING")) as gnss:
        runner = CliRunner()
        cli = gnss.cli()
        result = runner.invoke(cli, ["set", "51.4769,-0.0005", "--speed", "30mph", "--course", "90"])
        assert result.exit_code == 0, result.output
        assert "holding 51.476900, -0.000500" in result.output

        result = runner.invoke(cli, ["monitor", "-n", "1"])
        assert result.exit_code == 0, result.output
        fix = GnssUpdate.model_validate_json(result.output).fix
        assert fix is not None and fix.course == 90
        assert fix.speed is not None and fix.speed.to(SpeedUnit.MPH) == pytest.approx(30)

        result = runner.invoke(cli, ["drive", "51.47,-0.01", "51.49,-0.01", "--speed", "50km/h"])
        assert result.exit_code == 0, result.output
        assert runner.invoke(cli, ["signal", "silent"]).exit_code == 0
        assert gnss.status().signal == SignalState.SILENT
        assert runner.invoke(cli, ["stop"]).exit_code == 0

        result = runner.invoke(cli, ["set", "1,2", "--speed", "13"])
        assert result.exit_code != 0
        assert "with a unit" in result.output

        result = runner.invoke(cli, ["set", "not-a-position"])
        assert result.exit_code != 0
        assert "lat,lon" in result.output
