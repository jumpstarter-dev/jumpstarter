import secrets
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from functools import cached_property

import pexpect
from jumpstarter_driver_composite.client import CompositeClient

from .common import DEFAULT_PROMPT_TIMEOUT, ESC, DhcpInfo
from jumpstarter.client.core import DriverMethodNotImplemented

# waiting for the prompt sends the interrupt and looks for the prompt this often
PROMPT_POLL_INTERVAL = 0.1
# makes a U-Boot that is already at its prompt print a fresh one without
# running anything (an empty line would repeat the last command)
CTRL_C = "\x03"


class UbootConsoleClient(CompositeClient):
    @cached_property
    def prompt(self) -> str:
        """
        U-Boot prompt to expect
        """

        return self.call("get_prompt")

    @cached_property
    def prompt_timeout(self) -> float:
        """
        Seconds to wait for the U-Boot prompt after power cycling the target
        """

        try:
            return self.call("get_prompt_timeout")
        except DriverMethodNotImplemented:
            # exporters that predate the prompt_timeout setting
            return DEFAULT_PROMPT_TIMEOUT

    @cached_property
    def interrupt(self) -> str:
        """
        Characters sent repeatedly to stop autoboot
        """

        try:
            return self.call("get_interrupt")
        except DriverMethodNotImplemented:
            # exporters that predate the interrupt setting
            return ESC

    @contextmanager
    def reboot_to_console(self, *, debug: bool = False, retries: int | None = None) -> Generator[None]:
        """
        Reboot to U-Boot console

        Power cycle the target and wait for the U-Boot prompt, sending the
        exporter's interrupt characters, for up to the exporter's
        prompt_timeout. retries overrides that for this call, as a
        number of 0.1 s attempts.

        Must be used as a context manager, other methods can only be
        used within the reboot_to_console context

        >>> with uboot.reboot_to_console(debug=True): # doctest: +SKIP
        ...     uboot.set_env("foo", "bar")
        ...     uboot.setup_dhcp()
        >>> # uboot.set_env("foo", "baz") # invalid use
        """

        timeout = self.prompt_timeout if retries is None else retries * PROMPT_POLL_INTERVAL

        # Get the interrupt from the exporter and open the console before
        # powering the target on: a U-Boot with a short or zero bootdelay only
        # stops for an interrupt that arrives right away, and both take time.
        interrupt = self.interrupt
        with self.serial.pexpect() as p:
            if debug:
                p.logfile_read = sys.stdout.buffer

            self.logger.info("Power cycling target...")
            self.power.cycle()

            with self._at_prompt(p, timeout, interrupt):
                yield

    @contextmanager
    def attach_console(self, *, debug: bool = False, timeout: float | None = None) -> Generator[None]:
        """
        Attach to a U-Boot that is already running

        Like reboot_to_console, but without the power cycle: for a U-Boot the
        caller has started some other way, such as one loaded into RAM
        through a recovery mode. The exporter's interrupt characters are sent
        until the prompt appears, for up to timeout seconds (default: the
        exporter's prompt_timeout).

        >>> with uboot.attach_console(): # doctest: +SKIP
        ...     uboot.setup_dhcp()
        """

        timeout = self.prompt_timeout if timeout is None else timeout

        with self.serial.pexpect() as p:
            if debug:
                p.logfile_read = sys.stdout.buffer

            # Unlike after a power cycle, U-Boot can already be idle at its
            # prompt, where only Ctrl-C makes it print a fresh one. The "#"
            # first ends any escape sequence an earlier ESC left open: up to
            # v2023.01, U-Boot types an ESC and the character after it as text,
            # so a Ctrl-C right after an ESC would do nothing.
            with self._at_prompt(p, timeout, "#" + CTRL_C + self.interrupt):
                # U-Boot prints a prompt for every Ctrl-C it read, so more can
                # follow the one just matched. A "#" line ends whatever the keys
                # left on the command line, as in run_command: every U-Boot ends
                # a line on Enter before it looks at escape sequences. Then wait
                # for a marker only the command's output contains, so the other
                # methods start at the newest prompt.
                marker = f"jumpstarter-{secrets.token_hex(4)}"
                p.sendline("#")
                p.sendline(f"echo {marker}")
                p.expect_exact(f"\n{marker}", timeout=timeout)
                p.expect_exact(self.prompt, timeout=timeout)
                yield

    @contextmanager
    def _at_prompt(self, p, timeout: float, keys: str) -> Generator[None]:
        """
        Send keys until the prompt appears, then make p the console the other
        methods use
        """

        self.logger.info(f"Waiting up to {timeout:g}s for U-Boot prompt...")

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                p.send(keys)
                p.expect_exact(self.prompt.lstrip("\n"), timeout=PROMPT_POLL_INTERVAL)
            except pexpect.TIMEOUT:
                continue

            break
        else:
            raise RuntimeError(
                f"Failed to get U-Boot prompt within {timeout:g}s"
                " (a board that boots slower needs a higher prompt_timeout in the exporter config,"
                " and one with a keyed autoboot needs its stop key as interrupt)"
            )

        self.p = p
        try:
            yield
        finally:
            delattr(self, "p")

    def run_command(self, cmd: str, timeout: int = 60, *, _internal_log=True) -> bytes:
        """
        Run raw command in the U-Boot console
        """

        if _internal_log:
            self.logger.info(f"Running command: {cmd}")
        if not hasattr(self, "p"):
            raise RuntimeError("Not in a reboot_to_console or attach_console context")
        self.p.sendline("#") # just sending "\n" re-executes the last command. "#" should be a harmless no-op
        self.p.expect_exact(self.prompt, timeout=timeout)
        self.p.sendline(cmd)
        self.p.expect_exact(self.prompt, timeout=timeout)
        return self.p.before

    def run_command_checked(self, cmd: str, timeout: int = 60, check=True, tries=1) -> list[str]:
        """
        Run command in the U-Boot console and check the exit code
        """

        while tries > 0:
            tries-=1
            self.logger.info(f"Running command checked: {cmd}")
            output = self.run_command(f"{cmd}; echo $?", timeout=timeout, _internal_log=False)
            parsed = output.strip().decode().splitlines()

            if len(parsed) < 2:
                raise RuntimeError(f"Insufficient lines returned from command execution, raw output: {output}")

            try:
                retval = int(parsed[-1])
            except ValueError:
                raise ValueError(f"Failed to parse command return value: {parsed[-1]}") from None

            if retval == 0:
                break
            else:
                self.logger.debug(f"Command failed, {tries} tries left")
                if not tries:
                    break
                self.run_command("sleep 2", _internal_log=False)

        if check and retval != 0:
            raise RuntimeError(f"Command failed with return value: {retval}, output: {output}")

        return parsed[1:-1]

    def setup_dhcp(self, timeout: int = 60) -> DhcpInfo:
        """
        Setup dhcp in U-Boot
        """

        self.logger.info("Running DHCP to obtain network configuration...")

        autoload = self.get_env("autoload", timeout=timeout)
        self.set_env("autoload", "no")
        self.run_command_checked("dhcp", timeout=timeout, tries=3)
        self.set_env("autoload", autoload)

        ipaddr = self.get_env("ipaddr")
        gatewayip = self.get_env("gatewayip")
        netmask = self.get_env("netmask") or "255.255.255.0"

        if not ipaddr or not gatewayip:
            raise ValueError("Could not extract complete network information")

        return DhcpInfo(ip_address=ipaddr, gateway=gatewayip, netmask=netmask)

    def get_env(self, key: str, timeout: int = 5) -> str | None:
        """
        Get U-Boot environment variable value
        """

        self.logger.debug(f"Getting U-Boot env var: {key}")
        try:
            output = self.run_command_checked(f"printenv {key}", timeout, check=False)
            if len(output) != 1:
                raise RuntimeError(
                    f"Invalid number of lines returned from printenv command, output: {output}",
                )

            if output[0].startswith("## Error") and output[0].endswith("not defined"):
                return None

            parsed = output[0].split("=", 1)
            if len(parsed) != 2:
                raise RuntimeError(
                    f"Failed to parse output of printenv command, output: {output[0]}",
                )

            return parsed[1]
        except TimeoutError as err:
            raise TimeoutError(f"Timed out getting var {key}") from err

    def set_env(self, key: str, value: str | None, timeout: int = 5) -> None:
        """
        Set U-Boot environment variable value
        """

        if value is not None:
            cmd = f"setenv {key} '{value}'"
        else:
            cmd = f"setenv {key}"

        try:
            self.run_command_checked(cmd, timeout=timeout)
        except TimeoutError as err:
            raise TimeoutError(f"Timed out setting var {key}") from err

    def set_env_dict(self, env: dict[str, str | None]) -> None:
        """
        Set multiple U-Boot environment variable value
        """

        for key, value in env.items():
            self.set_env(key, value)
