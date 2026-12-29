from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import anyio
import click
from anyio.abc import AnyByteStream

from .common import (
    DeadReckoning,
    Drive,
    GnssCapabilities,
    GnssFix,
    GnssStatus,
    GnssUpdate,
    Hold,
    Position,
    Satellite,
    Scenario,
    SignalState,
    from_wire,
)
from .units import Speed
from jumpstarter.client import DriverClient
from jumpstarter.client.decorators import driver_click_group
from jumpstarter.streams.blocking import BlockingStream


def parse_position(value: str) -> Position:
    """A position from command-line text: ``"lat,lon"`` or ``"lat,lon,alt"``
    (decimal degrees, altitude in meters above the ellipsoid; spaces work too)."""
    parts = value.replace(",", " ").split()
    if len(parts) not in (2, 3):
        raise ValueError(f"expected 'lat,lon[,alt]', got {value!r}")
    numbers = [float(p) for p in parts]
    return Position(latitude=numbers[0], longitude=numbers[1], altitude=numbers[2] if len(numbers) == 3 else None)


@dataclass(kw_only=True)
class GnssFeed:
    """The client end of a live feed: each :meth:`send` reaches the device as soon
    as the exporter receives it."""

    stream: BlockingStream

    def send(
        self,
        update: GnssUpdate | GnssFix | DeadReckoning | list[Satellite],
    ) -> None:
        if isinstance(update, GnssFix):
            update = GnssUpdate(fix=update)
        elif isinstance(update, DeadReckoning):
            update = GnssUpdate(dead_reckoning=update)
        elif isinstance(update, list):
            update = GnssUpdate(satellites=update)
        self.stream.send(update.model_dump_json(exclude_none=True).encode() + b"\n")


class GnssClient(DriverClient):
    """Client for any GNSS backend (``driver_type = "gnss"``)."""

    def capabilities(self) -> GnssCapabilities:
        """What the backend delivers to the device, and how fast."""
        return from_wire(GnssCapabilities, self.call("capabilities"))

    def status(self) -> GnssStatus:  # ty: ignore[incompatible-property-override]
        """The current source, signal state and last delivered update."""
        return from_wire(GnssStatus, self.call("status"))

    def set_fix(self, fix: GnssFix) -> None:
        """Hold one fix until something else replaces it."""
        self.call("set_fix", fix)

    def set_position(
        self,
        position: Position,
        *,
        speed: Speed | None = None,
        course: float | None = None,
        **fields,
    ) -> GnssFix:
        """Hold the device at ``position``, optionally reporting it moving at
        ``speed`` towards ``course``. Other :class:`GnssFix` fields go in
        ``fields``. Returns the fix sent."""
        fix = GnssFix(position=position, speed=speed, course=course, **fields)
        self.set_fix(fix)
        return fix

    def play(self, scenario: Scenario) -> None:
        """Start a scenario on the exporter; returns once it has started."""
        self.call("play", scenario)

    def drive(
        self,
        path: Iterable[Position],
        *,
        speed: Speed,
        loop: bool = False,
        hold: bool = True,
    ) -> Scenario:
        """Drive through the waypoints of ``path`` at ``speed``. With ``hold`` the
        device then stays at the last waypoint until stopped; with ``loop`` it
        drives the path again. Returns the scenario played."""
        segments: list = [Drive(path=list(path), speed=speed)]
        if hold and not loop:
            segments.append(Hold())
        scenario = Scenario(segments=segments, loop=loop)
        self.play(scenario)
        return scenario

    def pause(self) -> None:
        """Freeze a running scenario in place."""
        self.call("pause")

    def resume(self) -> None:
        """Continue a paused scenario."""
        self.call("resume")

    def set_signal(self, state: SignalState | str) -> None:
        """Set the receiver state: ``ok``, ``no_fix`` or ``silent``."""
        self.call("set_signal", SignalState(state))

    def stop(self) -> None:
        """End the simulation and give the device back."""
        self.call("stop")

    def monitor(self) -> Generator[GnssUpdate, None, None]:
        """Each update as the device receives it, starting with the latest."""
        for update in self.streamingcall("monitor"):
            yield from_wire(GnssUpdate, update)

    @contextmanager
    def feeder(self) -> Generator[GnssFeed, None, None]:
        """Open a live feed. Replaces any running source while it is open."""
        with self.stream("feed") as stream:
            yield GnssFeed(stream=stream)
            # End the feed in order: say we are done, then wait for the exporter to
            # close its side, so neither end tears the call down under the other.
            self.portal.call(_finish_feed, stream.stream)

    def cli(self):  # noqa: C901
        @driver_click_group(self)
        def base():
            """Simulated GNSS receiver"""

        @base.command()
        def status():
            """Show the current source and last fix"""
            click.echo(self.status().model_dump_json(indent=2, exclude_none=True))

        @base.command()
        def capabilities():
            """Show what this backend delivers to the device"""
            click.echo(self.capabilities().model_dump_json(indent=2))

        @base.command("set")
        @click.argument("position")
        @click.option("--speed", help="Speed with a unit: 13m/s, 50km/h, 30mi/h, 10ft/s, 20kn")
        @click.option("--course", type=float, help="Direction of travel, degrees from north")
        @click.option("--vehicle-heading", type=float, help="Where the vehicle points, degrees from north")
        @click.option("--accuracy", type=float, help="Horizontal accuracy, meters (68%)")
        def set_(position, speed, course, vehicle_heading, accuracy):
            """Hold the device at POSITION ("lat,lon[,alt]")"""
            p = _parse_or_fail(parse_position, position)
            self.set_position(
                p,
                speed=None if speed is None else _parse_or_fail(Speed.parse, speed),
                course=course,
                vehicle_heading=vehicle_heading,
                horizontal_accuracy=accuracy,
            )
            click.echo(f"holding {p.latitude:.6f}, {p.longitude:.6f}")

        @base.command()
        @click.argument("waypoints", nargs=-1, required=True)
        @click.option("--speed", required=True, help="Target speed with a unit: 13m/s, 50km/h, 30mi/h, 10ft/s")
        @click.option("--loop", is_flag=True, help="Drive the path again until stopped")
        def drive(waypoints, speed, loop):
            """Drive through WAYPOINTS (each "lat,lon[,alt]")"""
            path = [_parse_or_fail(parse_position, w) for w in waypoints]
            self.drive(path, speed=_parse_or_fail(Speed.parse, speed), loop=loop)
            click.echo(f"driving {len(path)} waypoint(s)")

        @base.command()
        @click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
        def play(file: Path):
            """Play a scenario from a JSON FILE"""
            self.play(Scenario.model_validate_json(file.read_text()))
            click.echo(f"playing {file}")

        @base.command()
        def pause():
            """Pause the running scenario"""
            self.pause()

        @base.command()
        def resume():
            """Resume a paused scenario"""
            self.resume()

        @base.command()
        @click.argument("state", type=click.Choice([s.value for s in SignalState]))
        def signal(state):
            """Set the receiver state"""
            self.set_signal(state)

        @base.command()
        def stop():
            """End the simulation and give the device back"""
            self.stop()

        @base.command()
        @click.option("--count", "-n", type=int, help="Stop after N updates")
        def monitor(count):
            """Print each update as the device receives it (JSON lines)"""
            for update in islice(self.monitor(), count):
                click.echo(update.model_dump_json(exclude_none=True))

        @base.command()
        @click.argument("file", type=click.File("r"), default="-")
        def feed(file):
            """Feed JSON lines (one update each) from FILE or stdin"""
            with self.feeder() as feeder:
                for line in file:
                    if line.strip():
                        feeder.send(GnssUpdate.model_validate_json(line))

        return base


async def _finish_feed(stream: AnyByteStream, timeout: float = 5.0) -> None:
    with (
        anyio.move_on_after(timeout),
        suppress(anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError),
    ):
        await stream.send_eof()
        while True:
            await stream.receive()


def _parse_or_fail(parse, value):
    try:
        return parse(value)
    except ValueError as e:
        raise click.BadParameter(str(e)) from None
