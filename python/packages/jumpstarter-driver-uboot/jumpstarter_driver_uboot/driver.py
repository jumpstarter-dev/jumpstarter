from dataclasses import dataclass

from .common import DEFAULT_PROMPT_TIMEOUT, ESC
from jumpstarter.driver import Driver, export


@dataclass(kw_only=True)
class UbootConsole(Driver):
    driver_type = "console"

    prompt: str = "\n=>"
    # seconds the target may take from a power cycle to the U-Boot prompt
    prompt_timeout: float = DEFAULT_PROMPT_TIMEOUT
    # sent repeatedly to stop autoboot; boards with a keyed autoboot
    # (CONFIG_AUTOBOOT_KEYED) need their stop key or string here
    interrupt: str = ESC

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_uboot.client.UbootConsoleClient"

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()

        for child in ("power", "serial"):
            if child not in self.children:
                raise ValueError(f"UbootConsole: {child} driver not configured as a child")

        if "\r" in self.interrupt or "\n" in self.interrupt:
            raise ValueError(
                f"UbootConsole: interrupt {self.interrupt!r} must not contain a newline:"
                " at the U-Boot prompt it runs the typed line, or repeats the last command"
            )

    @export
    def get_prompt(self) -> str:
        return self.prompt

    @export
    def get_prompt_timeout(self) -> float:
        return self.prompt_timeout

    @export
    def get_interrupt(self) -> str:
        return self.interrupt
