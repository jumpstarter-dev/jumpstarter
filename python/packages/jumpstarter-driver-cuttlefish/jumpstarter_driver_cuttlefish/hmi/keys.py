"""What a Cuttlefish device takes from a keyboard and as hard keys, as its WebRTC streamer does.

The streamer's ``input-channel`` takes a key by its W3C ``KeyboardEvent.code`` and maps it to a Linux key code itself
(``DomKeyCodeToLinux``), so the HMI's key codes go through unchanged: :data:`KEY_CODES` are the codes that table has.
The hard keys are the buttons of the stock client's control panel, sent on the ``device-control`` channel as
``{"command": <name>, "button_state": "down" | "up"}``.
"""

from __future__ import annotations

from jumpstarter_driver_hmi.common import HardKey

#: The ``KeyboardEvent.code`` names the streamer maps to a key of the virtual keyboard.
KEY_CODES: tuple[str, ...] = (
    *(f"Key{letter}" for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
    *(f"Digit{digit}" for digit in "0123456789"),
    *("Backquote", "Backslash", "Backspace", "BracketLeft", "BracketRight", "Comma", "Equal", "IntlBackslash"),
    *("IntlRo", "IntlYen", "Minus", "Period", "Quote", "Semicolon", "Slash"),
    *("AltLeft", "AltRight", "CapsLock", "ContextMenu", "ControlLeft", "ControlRight", "Enter", "MetaLeft"),
    *("MetaRight", "ShiftLeft", "ShiftRight", "Space", "Tab"),
    *("Delete", "End", "Help", "Home", "Insert", "PageDown", "PageUp"),
    *("ArrowDown", "ArrowLeft", "ArrowRight", "ArrowUp"),
    *("NumLock", *(f"Numpad{digit}" for digit in "0123456789")),
    *("NumpadAdd", "NumpadComma", "NumpadDecimal", "NumpadDivide", "NumpadEnter", "NumpadEqual", "NumpadMultiply"),
    *("NumpadSubtract", "Escape", *(f"F{number}" for number in range(1, 13)), "PrintScreen", "ScrollLock", "Pause"),
)

#: The interface's hard-key names and the streamer's ``device-control`` command for each.
COMMANDS: dict[str, str] = {
    "HOME": "home",
    "BACK": "back",
    "MENU": "menu",
    "VOLUME_UP": "volumeup",
    "VOLUME_DOWN": "volumedown",
    "POWER": "power",
}
#: Every press is a button going down and up, so a key takes all four.
_PRESSES = ("short", "long", "down", "up")
#: The buttons a UI draws by default. The power button is not one of them: the exporter lists it to have it (it puts
#: the device to sleep, and a device whose only way in is its display is then out of reach).
HARD_KEYS: tuple[HardKey, ...] = (
    HardKey("BACK", "Back", _PRESSES),
    HardKey("HOME", "Home", _PRESSES),
    HardKey("MENU", "Menu", _PRESSES),
    HardKey("VOLUME_DOWN", "Volume down", _PRESSES),
    HardKey("VOLUME_UP", "Volume up", _PRESSES),
)
KEYS: tuple[str, ...] = tuple(key.key for key in HARD_KEYS)
OPTIONAL_KEYS: tuple[str, ...] = ("POWER",)
#: How long a ``short`` and a ``long`` press hold the button, in seconds.
SHORT_PRESS_S = 0.08
LONG_PRESS_S = 0.8


def touch_message(display: str, slot: int, x: int, y: int, down: bool) -> dict:
    """One contact on a display, as the streamer's ``input-channel`` takes it: in the display's own pixels, with the
    contact's number (the same number while it is down, so that several contacts are several fingers).
    """
    return {"type": "multi-touch", "id": [slot], "x": [x], "y": [y], "down": 1 if down else 0, "device_label": display}


def keyboard_message(code: str, down: bool) -> dict:
    """One key of the keyboard going down or up, by its ``KeyboardEvent.code``."""
    return {"type": "keyboard", "keycode": code, "event_type": "keydown" if down else "keyup"}


def button_message(key: str, down: bool) -> dict:
    """One hard key going down or up, for the ``device-control`` channel.

    Raises:
        KeyError: If ``key`` is not one of :data:`COMMANDS`.
    """
    return {"command": COMMANDS[key], "button_state": "down" if down else "up"}
