"""The key tables: every key of a PC keyboard, with QEMU's key number and its keysym, and the text they type."""

from __future__ import annotations

import string

import pytest

from .keys import CODES, KEYPAD_NUMERIC, KEYS, TEXT, Key

KEY_CODE_NAMES = string.ascii_letters + string.digits


def test_the_table_is_a_pc_keyboard_of_105_keys():
    assert len(KEYS) == 105 and CODES == tuple(KEYS)
    assert all(code[0].isupper() and set(code) <= set(KEY_CODE_NAMES) for code in KEYS)
    for wanted in ("KeyA", "Digit0", "F12", "ControlRight", "MetaLeft", "ContextMenu", "IntlBackslash", "Pause"):
        assert wanted in KEYS
    for absent in ("F13", "IntlRo", "Lang1", "BrowserBack", "AudioVolumeUp", "Power"):
        assert absent not in KEYS


@pytest.mark.parametrize(
    ("code", "qnum"),
    [
        ("KeyA", 0x1E),
        ("KeyQ", 0x10),
        ("KeyZ", 0x2C),
        ("KeyM", 0x32),
        ("Digit1", 0x02),
        ("Digit0", 0x0B),
        ("Enter", 0x1C),
        ("Escape", 0x01),
        ("Space", 0x39),
        ("F1", 0x3B),
        ("F10", 0x44),
        ("F11", 0x57),
        ("F12", 0x58),
        ("ShiftLeft", 0x2A),
        ("ControlRight", 0x9D),  # e0 1d
        ("AltRight", 0xB8),  # e0 38
        ("ArrowUp", 0xC8),  # e0 48
        ("ArrowLeft", 0xCB),
        ("Delete", 0xD3),
        ("MetaLeft", 0xDB),
        ("ContextMenu", 0xDD),
        ("PrintScreen", 0xB7),  # e0 37
        ("Pause", 0xC6),
        ("NumpadEnter", 0x9C),
        ("NumpadDivide", 0xB5),
        ("Numpad7", 0x47),
        ("Numpad0", 0x52),
        ("IntlBackslash", 0x56),
    ],
)
def test_a_key_number_is_the_set_1_scancode_with_0x80_for_an_e0_key(code, qnum):
    assert KEYS[code].qnum == qnum


def test_no_two_keys_have_the_same_number_or_the_same_keysym():
    assert len({key.qnum for key in KEYS.values()}) == len(KEYS)
    assert all(0 < key.qnum < 0x100 for key in KEYS.values())
    # but for the 105th key: in QEMU's en-us layout it gives < and >, as Shift with , and . do
    keys = [key for code, key in KEYS.items() if code != "IntlBackslash"]
    alone = [key.keysym for key in keys]
    shifted = [key.shifted for key in keys if key.shifted is not None]
    assert len(set(alone + shifted)) == len(alone) + len(shifted)
    assert (KEYS["IntlBackslash"].keysym, KEYS["IntlBackslash"].shifted) == (ord("<"), ord(">"))


def test_a_keysym_is_the_us_layouts():
    assert KEYS["KeyA"] == Key(0x1E, ord("a"), ord("A"))
    assert KEYS["Digit2"].sym(False) == ord("2") and KEYS["Digit2"].sym(True) == ord("@")
    assert KEYS["Slash"].sym(True) == ord("?") and KEYS["Backquote"].sym(True) == ord("~")
    assert KEYS["Enter"].sym(True) == KEYS["Enter"].sym(False) == 0xFF0D  # no other keysym with Shift
    assert (KEYS["F1"].keysym, KEYS["F10"].keysym, KEYS["F12"].keysym) == (0xFFBE, 0xFFC7, 0xFFC9)
    assert (KEYS["ShiftLeft"].keysym, KEYS["ControlRight"].keysym, KEYS["AltLeft"].keysym) == (0xFFE1, 0xFFE4, 0xFFE9)
    assert (KEYS["Numpad0"].keysym, KEYS["Numpad9"].keysym, KEYS["NumpadDecimal"].keysym) == (0xFFB0, 0xFFB9, 0xFFAE)


def test_the_numeric_keypad_is_the_digits_and_the_decimal_point():
    assert len(KEYPAD_NUMERIC) == 11 and KEYPAD_NUMERIC <= set(KEYS)
    assert "NumpadEnter" not in KEYPAD_NUMERIC and "NumpadAdd" not in KEYPAD_NUMERIC


def test_text_is_printable_ascii_a_new_line_and_a_tab():
    assert set(TEXT) == {chr(c) for c in range(0x20, 0x7F)} | {"\n", "\t"}
    assert TEXT["a"] == ("KeyA", False) and TEXT["A"] == ("KeyA", True)
    assert TEXT["1"] == ("Digit1", False) and TEXT["!"] == ("Digit1", True)
    assert TEXT[" "] == ("Space", False) and TEXT["\n"] == ("Enter", False) and TEXT["\t"] == ("Tab", False)
    assert TEXT["|"] == ("Backslash", True) and TEXT['"'] == ("Quote", True) and TEXT["_"] == ("Minus", True)
    assert all(code in KEYS for code, _ in TEXT.values())
    # the character a key types is the keysym it gives
    assert all(KEYS[code].sym(shift) == ord(char) for char, (code, shift) in TEXT.items() if char not in "\n\t")
