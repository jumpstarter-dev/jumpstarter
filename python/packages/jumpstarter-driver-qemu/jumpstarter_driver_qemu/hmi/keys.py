"""The keys of a QEMU machine's keyboard: one table from a W3C ``KeyboardEvent.code`` to what QEMU is told.

A key is named on the HMI's wire by the physical key (``KeyA``, ``Digit1``, ``ControlRight``). QEMU's VNC server takes
it in one of two ways, and the table has both:

* its **key number** (QEMU's "qnum"), for the QEMU Extended Key Event: the key's PC XT (set 1) scancode, with 0x80
  added for a key whose scancode has the ``e0`` prefix. ``KeyA`` is 0x1e, ``Enter`` 0x1c, ``ControlRight`` 0x9d
  (``e0 1d``), ``ArrowUp`` 0xc8 (``e0 48``). The numbers are the "AT set1 keycode" column of QEMU's key database
  (``ui/keycodemapdb/data/keymaps.csv``), which is what ``qemu_input_map_qcode_to_qnum`` is generated from;
* its **X11 keysym** in a US layout, for the standard KeyEvent, which QEMU maps back to a key through its own
  keyboard layout (``en-us`` unless QEMU was started with ``-k``): the keysym the key gives alone, and, where it has
  one, the keysym it gives with Shift.

The table is the 104 keys of a PC keyboard, ``IntlBackslash`` (the 105th, between the left Shift and ``Z``) and
nothing else: a code that is not in it is not declared, so the exporter refuses it before it gets here.

:data:`TEXT` is how text is typed on that keyboard in the US layout: for each character, the key and whether Shift is
held.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Key:
    """One key: QEMU's key number, the keysym it gives alone and the one it gives with Shift (``None``: the same)."""

    qnum: int
    keysym: int
    shifted: int | None = None

    def sym(self, shift: bool) -> int:
        """The keysym the key gives, with or without Shift."""
        return self.shifted if shift and self.shifted is not None else self.keysym


def _printable() -> dict[str, tuple[int, str, str]]:
    """The keys that print: the key number, the character alone and the character with Shift, in a US layout."""
    table: dict[str, tuple[int, str, str]] = {}
    for row, first in (("QWERTYUIOP", 0x10), ("ASDFGHJKL", 0x1E), ("ZXCVBNM", 0x2C)):
        for offset, letter in enumerate(row):
            table[f"Key{letter}"] = (first + offset, letter.lower(), letter)
    for offset, (digit, shifted) in enumerate(zip("1234567890", "!@#$%^&*()", strict=True)):
        table[f"Digit{digit}"] = (0x02 + offset, digit, shifted)
    table.update(
        {
            "Minus": (0x0C, "-", "_"),
            "Equal": (0x0D, "=", "+"),
            "BracketLeft": (0x1A, "[", "{"),
            "BracketRight": (0x1B, "]", "}"),
            "Semicolon": (0x27, ";", ":"),
            "Quote": (0x28, "'", '"'),
            "Backquote": (0x29, "`", "~"),
            "Backslash": (0x2B, "\\", "|"),
            "Comma": (0x33, ",", "<"),
            "Period": (0x34, ".", ">"),
            "Slash": (0x35, "/", "?"),
        }
    )
    return table


_PRINTABLE = _printable()

#: The keys of the numeric keypad that are digits (or the decimal point) with Num Lock on and navigation keys with it
#: off: QEMU's VNC server presses Num Lock by itself when the keysym it is given does not fit the guest's Num Lock LED.
KEYPAD_NUMERIC = frozenset({*(f"Numpad{digit}" for digit in range(10)), "NumpadDecimal"})


def _keys() -> dict[str, Key]:
    table = {code: Key(qnum, ord(alone), ord(shifted)) for code, (qnum, alone, shifted) in _PRINTABLE.items()}
    table.update({f"F{n}": Key(0x3A + n, 0xFFBD + n) for n in range(1, 11)})  # F1 is 0x3b, XK_F1 is 0xffbe
    for digit, qnum in zip("7894561230", (0x47, 0x48, 0x49, 0x4B, 0x4C, 0x4D, 0x4F, 0x50, 0x51, 0x52), strict=True):
        table[f"Numpad{digit}"] = Key(qnum, 0xFFB0 + int(digit))  # XK_KP_0 is 0xffb0
    table.update(
        {
            "Escape": Key(0x01, 0xFF1B),
            "Backspace": Key(0x0E, 0xFF08),
            "Tab": Key(0x0F, 0xFF09),
            "Enter": Key(0x1C, 0xFF0D),
            "Space": Key(0x39, 0x20),
            "CapsLock": Key(0x3A, 0xFFE5),
            "F11": Key(0x57, 0xFFC8),
            "F12": Key(0x58, 0xFFC9),
            "ShiftLeft": Key(0x2A, 0xFFE1),
            "ShiftRight": Key(0x36, 0xFFE2),
            "ControlLeft": Key(0x1D, 0xFFE3),
            "ControlRight": Key(0x9D, 0xFFE4),
            "AltLeft": Key(0x38, 0xFFE9),
            "AltRight": Key(0xB8, 0xFFEA),
            "MetaLeft": Key(0xDB, 0xFFEB),  # XK_Super_L
            "MetaRight": Key(0xDC, 0xFFEC),  # XK_Super_R
            "ContextMenu": Key(0xDD, 0xFF67),  # XK_Menu
            "IntlBackslash": Key(0x56, 0x3C, 0x3E),  # the key a US keyboard does not have: < and > in QEMU's en-us
            "PrintScreen": Key(0xB7, 0xFF61),  # XK_Print
            "ScrollLock": Key(0x46, 0xFF14),
            "Pause": Key(0xC6, 0xFF13),
            "Insert": Key(0xD2, 0xFF63),
            "Delete": Key(0xD3, 0xFFFF),
            "Home": Key(0xC7, 0xFF50),
            "End": Key(0xCF, 0xFF57),
            "PageUp": Key(0xC9, 0xFF55),
            "PageDown": Key(0xD1, 0xFF56),
            "ArrowUp": Key(0xC8, 0xFF52),
            "ArrowDown": Key(0xD0, 0xFF54),
            "ArrowLeft": Key(0xCB, 0xFF51),
            "ArrowRight": Key(0xCD, 0xFF53),
            "NumLock": Key(0x45, 0xFF7F),
            "NumpadDivide": Key(0xB5, 0xFFAF),
            "NumpadMultiply": Key(0x37, 0xFFAA),
            "NumpadSubtract": Key(0x4A, 0xFFAD),
            "NumpadAdd": Key(0x4E, 0xFFAB),
            "NumpadEnter": Key(0x9C, 0xFF8D),
            "NumpadDecimal": Key(0x53, 0xFFAE),
        }
    )
    return table


#: Every key the HMI takes, by its W3C ``KeyboardEvent.code``.
KEYS: dict[str, Key] = _keys()
#: The codes, in the order a keyboard is read: what the HMI declares.
CODES: tuple[str, ...] = tuple(KEYS)


def _text() -> dict[str, tuple[str, bool]]:
    table: dict[str, tuple[str, bool]] = {" ": ("Space", False), "\n": ("Enter", False), "\t": ("Tab", False)}
    for code, (_, alone, shifted) in _PRINTABLE.items():
        table[alone] = (code, False)
        table[shifted] = (code, True)
    return table


#: How each character that can be typed is typed in the US layout: the key, and whether Shift is held. Printable ASCII,
#: a new line (Enter) and a tab.
TEXT: dict[str, tuple[str, bool]] = _text()
