from datetime import timedelta

import click
from jumpstarter_cli_common.alias import AliasedGroup
from jumpstarter_cli_common.config import opt_config
from jumpstarter_cli_common.exceptions import handle_exceptions_with_reauthentication
from jumpstarter_cli_common.opt import OutputType, opt_output_all
from jumpstarter_cli_common.print import model_print

from .common import EXTENSION
from .login import relogin_client


@click.group(cls=AliasedGroup)
def extend():
    """
    Extend a resource
    """


@extend.command(name="lease")
@opt_config(exporter=False)
@click.argument("name")
@click.argument("extra", metavar="DURATION", type=EXTENSION)
@opt_output_all
@handle_exceptions_with_reauthentication(relogin_client)
def extend_lease(config, name: str, extra: timedelta, output: OutputType):
    """
    Extend a lease

    Add DURATION to the lease, so it ends that much later than it would have.
    DURATION takes the same formats as --duration of 'jmp create lease',
    e.g. 30m, 1h30m, PT1H30M or 01:30:00.

    Example:

    \b
        $ jmp extend lease my-lease 30m
    """
    lease = config.get_lease(name)
    updated = config.update_lease(name, duration=lease.duration + extra)
    model_print(updated, output)
