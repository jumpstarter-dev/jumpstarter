import logging
from dataclasses import dataclass

import click
from rich import traceback

from jumpstarter.client import DriverClient
from jumpstarter.client.base import StubDriverClient
from jumpstarter.client.decorators import driver_click_group


def _opt_log_level_callback(ctx, param, value):
    traceback.install()

    # Set the log level
    log_level = value.upper() if value else "INFO"

    # Update the root logger level to ensure all loggers inherit it
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Update all existing loggers to use the new level
    for logger_name in logging.Logger.manager.loggerDict:
        logger = logging.getLogger(logger_name)
        logger.setLevel(log_level)


@dataclass(kw_only=True)
class CompositeClient(DriverClient):
    def __getattr__(self, name):
        # Read children from __dict__: if __init__ never set it (the constructor
        # raised), self.children would land back here and recurse forever.
        try:
            return self.__dict__["children"][name]
        except KeyError:
            raise AttributeError(name) from None

    def close(self):
        # __del__ calls this on half-built clients too, which have no children.
        for v in getattr(self, "children", {}).values():
            if hasattr(v, "close"):
                v.close()

    def cli(self):
        @driver_click_group(self)
        @click.option(
            "--log-level",
            "log_level",
            type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
            help="Set the log level",
            expose_value=False,
            callback=_opt_log_level_callback,
        )
        def base():
            """Generic composite device"""

        for k, v in self.children.items():
            if isinstance(v, StubDriverClient):
                continue
            if hasattr(v, "cli"):
                base.add_command(v.cli(), k)  # ty: ignore[not-callable]

        return base
