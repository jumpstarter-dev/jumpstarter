import logging
import os
import stat
import sys
from contextlib import AsyncExitStack, contextmanager

import click
from anyio import BrokenResourceError, EndOfStream, create_task_group, open_file, sleep
from anyio.streams.file import FileReadStream
from jumpstarter_driver_network.adapters import PexpectAdapter
from jumpstarter_driver_power.client import PowerClient
from pexpect.fdpexpect import fdspawn

from .console import Console, ConsoleStreamDrop
from jumpstarter.client import DriverClient
from jumpstarter.client.core import ConsoleInUse, DriverMethodNotImplemented
from jumpstarter.client.decorators import driver_click_group

logger = logging.getLogger(__name__)


def _stdin_supplies_data() -> bool:
    """Whether stdin is a pipe, socket or regular file that can feed the console.

    A TTY or a character device such as /dev/null (nohup, systemd, CI) is not:
    auto-enabling input there would take the exclusive write token for a pipe
    that hits EOF immediately and lock interactive users out.
    """
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError):
        # No usable file descriptor (closed, or a test harness stream).
        return not sys.stdin.isatty()
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISREG(mode)


class PySerialClient(DriverClient):
    """
    A client for handling serial communication using pexpect.

    """

    def open(self) -> fdspawn:
        """
        Open a pexpect session. You can find the pexpect documentation
        here: https://pexpect.readthedocs.io/en/stable/api/pexpect.html#spawn-class

        Returns:
            fdspawn: The pexpect session object.
        """
        return self.stack.enter_context(self.pexpect())

    @contextmanager
    def pexpect(self):
        """
        Create a pexpect adapter context manager.

        Yields:
            PexpectAdapter: The pexpect adapter object.
        """
        with PexpectAdapter(client=self) as adapter:
            yield adapter

    def release(self):
        """Release the underlying tty so another exporter-side process
        (typically a sibling flasher driver) can open it. Pairs with
        :meth:`acquire`.

        Attached console/pipe clients stay connected and see a pause;
        input sent while released is discarded."""
        self.call("release")

    def acquire(self):
        """Re-acquire the underlying tty previously released with
        :meth:`release`."""
        self.call("acquire")

    @contextmanager
    def released(self):
        """Context manager that releases the tty on enter and re-acquires
        it on exit — even if the body raises. Intended for runner code that
        wraps a flash operation::

            with client.console.released():
                client.flasher.flash(artifact)
        """
        self.release()
        try:
            yield
        finally:
            self.acquire()

    async def _has_observe(self) -> bool:
        """Whether the exporter supports observe mode (console fanout).

        observe and console_status are both provided by FanOutStreamMixin, so
        console_status doubles as the capability probe.
        """
        try:
            await self.call_async("console_status")
        except DriverMethodNotImplemented:
            return False
        return True

    async def _console_method(self, observe: bool, writes: bool) -> str:
        """Pick the pipe stream method, falling back to connect when observe is unavailable.

        Two kinds of serial driver have no observe: those on exporters released
        before the console fan-out, and drivers that reuse this client without
        FanOutStreamMixin (the Corellium console). Remove the fallback, and
        _has_observe, once neither is supported. Neither has a write token, so
        the fallback connect is not coordinated with other sessions.
        """
        if writes and not observe:
            return "connect"
        if await self._has_observe():
            return "observe"
        if observe:
            raise DriverMethodNotImplemented("observe mode is not available on this exporter")
        click.echo(
            "observe not available on this exporter, falling back to connect (not coordinated with other sessions)",
            err=True,
        )
        return "connect"

    async def _pipe_serial(
        self,
        output_file: str | None = None,
        input_enabled: bool = False,
        append: bool = False,
        no_output: bool = False,
        observe: bool = False,
        retry_count: int = 0,
        retry_interval: float = 0.5,
    ):
        """
        Pipe serial port data to stdout or a file, optionally reading from stdin.

        Args:
            output_file: Path to output file. If None, writes to stdout.
            input_enabled: If True, also pipe stdin to serial port.
            append: If True, append to file instead of overwriting.
            no_output: If True, do not read serial output; only forward stdin to serial.
            observe: If True, use observe mode (read-only).
            retry_count: How many more times to try attaching while another
                client holds the console. Other errors are not retried.
            retry_interval: Seconds to wait between attempts.
        """
        # Only take the exclusive write token when this invocation will actually
        # write to the port. A plain logging/monitoring pipe (no stdin) must
        # attach read-only so it never locks out an interactive user — e.g. a CI
        # job tailing serial into a file while someone drives the console.
        method = await self._console_method(observe=observe, writes=input_enabled)
        async with AsyncExitStack() as stack:
            stream = await self._attach(stack, method, retry_count, retry_interval)
            # Fire-and-forget mode: only forward stdin and exit when stdin reaches EOF.
            if no_output:
                if input_enabled:
                    bytes_read, bytes_sent = await self._stdin_to_serial(stream)
                    if bytes_read != bytes_sent:
                        raise RuntimeError(
                            f"stdin forwarding incomplete: read {bytes_read} bytes but sent {bytes_sent} bytes"
                        )
                return

            async with create_task_group() as tg:
                # Input task: stdin -> serial (optional)
                if input_enabled:
                    tg.start_soon(self._stdin_to_serial, stream)

                # Output runs inline - when the stream ends, we cancel and exit
                await self._serial_to_output(stream, output_file, append)
                tg.cancel_scope.cancel()

    async def _attach(self, stack: AsyncExitStack, method: str, retry_count: int, retry_interval: float):
        """Open the ``method`` stream on ``stack``, retrying while the console is in use."""
        for attempt in range(retry_count + 1):
            try:
                return await stack.enter_async_context(self.stream_async(method=method))
            except ConsoleInUse:
                if attempt == retry_count:
                    raise
                logger.info("Console in use, retrying in %ss (%d/%d)", retry_interval, attempt + 1, retry_count)
                await sleep(retry_interval)

    async def _serial_to_output(self, stream, output_file: str | None, append: bool):
        """Read from serial and write to file or stdout."""
        try:
            if output_file:
                mode = "ab" if append else "wb"
                async with await open_file(output_file, mode) as f:
                    while True:
                        data = await stream.receive()
                        await f.write(data)
                        await f.flush()
            else:
                while True:
                    data = await stream.receive()
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
        except EndOfStream:
            click.echo("\nSerial connection closed normally (end of stream).", err=True)
        except BrokenResourceError:
            click.echo(
                "\nSerial connection lost (broken resource). The connection may have been interrupted.", err=True
            )

    async def _stdin_to_serial(self, stream) -> tuple[int, int]:
        """Read from stdin and write to serial. Returns (bytes_read, bytes_sent)."""
        # Read from the unbuffered raw stream when there is one: BufferedReader.read(n)
        # blocks until n bytes or EOF, which stalls a live stdin (a terminal, a
        # PTY such as twister's --device-serial-pty) until 1024 bytes pile up.
        stdin = FileReadStream(getattr(sys.stdin.buffer, "raw", sys.stdin.buffer))
        bytes_read = 0
        bytes_sent = 0
        try:
            while True:
                data = await stdin.receive(max_bytes=1024)
                if not data:
                    # EOF on stdin, just stop reading but keep serial output running
                    break
                bytes_read += len(data)
                await stream.send(data)
                bytes_sent += len(data)
        except EndOfStream:
            # EOF on stdin, just stop reading but keep serial output running
            pass

        # Signal write completion for streams that support half-close.
        if hasattr(stream, "send_eof"):
            try:
                await stream.send_eof()
            except (AttributeError, BrokenResourceError, EndOfStream):
                pass

        return bytes_read, bytes_sent

    def _power_child(self) -> PowerClient | None:
        """Return the power child when it implements PowerClient."""
        power = self.children.get("power")
        if power is not None and not isinstance(power, PowerClient):
            logger.warning("'power' child is unavailable or not a PowerClient, power cycle hotkey disabled")
            return None
        return power

    def cli(self):  # noqa: C901
        @driver_click_group(self)
        def base():
            """Serial port client"""

        @base.command(aliases=["start-console"])
        @click.option("--observe", is_flag=True, default=False, help="Watch-only mode (read-only)")
        def console(observe):
            """Start serial port console"""
            # Power cycle is disabled in observe mode (passive observer shouldn't control power)
            if observe:
                # Fail as `pipe --observe` does on an exporter without observe,
                # instead of attaching to a stream the exporter rejects.
                self.portal.call(lambda: self._console_method(observe=True, writes=False))
                power_control = None
                click.echo("\nStarting serial console in observe mode (read-only) ... exit with CTRL+B x 3 times\n")
            else:
                power_control = self._power_child()
                click.echo("\nStarting serial port console ... exit with CTRL+B x 3 times\n")
                if power_control is not None:
                    click.echo("Power cycle: CTRL+] x 3 times\n")

            # A drop means the session was closed: the exporter's fanout keeps the
            # stream across device re-enumeration.
            console = Console(serial_client=self, observe=observe, power_control=power_control)
            try:
                console.run()
            except ConsoleStreamDrop:
                raise click.ClickException("serial connection closed") from None

        @base.command()
        def release():
            """Release the remote tty so another exporter-side process can
            open it (e.g. a flasher driver). Pairs with `acquire`."""
            self.release()
            click.echo("Released.", err=True)

        @base.command()
        def acquire():
            """Re-acquire the remote tty previously released."""
            self.acquire()
            click.echo("Acquired.", err=True)

        @base.command()
        @click.option(
            "-o", "--output",
            type=click.Path(),
            default=None,
            help="Output file path. If not specified, writes to stdout.",
        )
        @click.option(
            "-i", "--input",
            "input_flag",
            is_flag=True,
            default=None,
            help="Force enable stdin to serial port. Auto-detected if stdin is piped.",
        )
        @click.option(
            "--no-input",
            is_flag=True,
            default=False,
            help="Disable stdin to serial port, even if stdin is piped.",
        )
        @click.option(
            "-a", "--append",
            is_flag=True,
            default=False,
            help="Append to output file instead of overwriting.",
        )
        @click.option(
            "--no-output",
            is_flag=True,
            default=False,
            help="Disable serial output handling. Send stdin to serial and exit at EOF.",
        )
        @click.option(
            "--observe",
            is_flag=True,
            default=False,
            help="Watch-only mode (read-only). Use when another session has exclusive access.",
        )
        @click.option(
            "--retry-count",
            type=click.IntRange(min=0),
            default=0,
            show_default=True,
            help="Retry attaching this many times while another client holds the console.",
        )
        @click.option(
            "--retry-interval",
            type=click.FloatRange(min=0),
            default=0.5,
            show_default=True,
            help="Seconds between attempts to attach.",
        )
        def pipe(output, input_flag, no_input, append, no_output, observe, retry_count, retry_interval):  # noqa: C901
            """Pipe serial port data to stdout or file.

            By default, reads from the serial port and writes to stdout.
            Automatically detects piped stdin unless --observe is selected.

            When stdin is used, commands are sent until EOF, then continues
            monitoring serial output until Ctrl+C.

            Use -o/--output to write to a file instead.
            Use -i/--input to force enable stdin to serial (auto-detected).
            Use --no-input to disable stdin even when piped.
            Use --no-output for fire-and-forget input (send stdin to serial and exit).
            Use --retry-count to wait for a console another client is still holding.

            Exit with Ctrl+C.

            Examples:

              j serial pipe                # Log serial output to stdout

              j serial pipe -o serial.log  # Log serial output to a file

              echo "hello" | j serial pipe # Send to serial, continue monitoring

              cat commands.txt | j serial pipe -o serial.log # Send commands, log output

              cat commands.txt | j serial pipe --no-output # Fire-and-forget: send and exit at EOF
            """
            if observe and input_flag:
                raise click.UsageError("Cannot use both --observe and --input")

            if observe and no_output:
                raise click.UsageError("Cannot use both --observe and --no-output")

            if input_flag and no_input:
                raise click.UsageError("Cannot use both --input and --no-input")

            if no_output and output:
                raise click.UsageError("Cannot use both --no-output and --output")

            if no_output and append:
                raise click.UsageError("Cannot use both --no-output and --append")

            if append and not output:
                raise click.UsageError("--append requires --output")

            # Auto-detect stdin: enable input only when it is piped or redirected from a file
            stdin_is_piped = _stdin_supplies_data()

            # Determine if input should be enabled
            if no_input:
                input_enabled = False
            elif input_flag:
                input_enabled = True
            else:
                input_enabled = stdin_is_piped and not observe

            if no_output and not input_enabled:
                raise click.UsageError("--no-output requires stdin input (pipe stdin or use --input)")

            # Show appropriate status message
            if input_enabled and stdin_is_piped and not input_flag:
                mode_desc = "auto-detected piped stdin"
            elif input_enabled and input_flag:
                mode_desc = "forced input mode"
            elif input_enabled:
                mode_desc = "input enabled"
            else:
                mode_desc = "read-only"

            if no_output:
                click.echo(f"Fire-and-forget mode ({mode_desc}): stdin→serial, no output (exits at EOF)", err=True)
            elif not output and not input_enabled:
                click.echo(f"Reading from serial port ({mode_desc})... (Ctrl+C to exit)", err=True)
            elif not output and input_enabled:
                msg = f"Bidirectional mode ({mode_desc}): stdin→serial, serial→stdout (Ctrl+C to exit)"
                click.echo(msg, err=True)
            elif output and not input_enabled:
                click.echo(f"Logging serial output to {output} ({mode_desc})... (Ctrl+C to exit)", err=True)
            else:
                msg = f"Bidirectional mode ({mode_desc}) with logging to {output}... (Ctrl+C to exit)"
                click.echo(msg, err=True)

            try:
                self.portal.call(
                    self._pipe_serial, output, input_enabled, append, no_output, observe, retry_count, retry_interval
                )
            except KeyboardInterrupt:
                click.echo("\nStopped.", err=True)

        @base.command("release-console")
        def release_console():
            """Force-release the serial console write token"""
            self.call("release_console")
            click.echo("Write token released.", err=True)

        @base.command("console-status")
        def console_status():
            """Show serial console session status"""
            status = self.call("console_status")
            held = status.get("write_token_held", False)
            observers = status.get("observer_count", 0)
            total = status.get("total_clients", 0)
            running = status.get("reader_running", False)
            scrollback = status.get("scrollback_bytes", 0)

            click.echo(f"Write token held: {'yes' if held else 'no'}")
            click.echo(f"Observers: {observers}")
            click.echo(f"Total clients: {total}")
            click.echo(f"Reader running: {running}")
            click.echo(f"Scrollback: {scrollback} bytes")

        return base
