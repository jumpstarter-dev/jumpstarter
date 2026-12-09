"""The snoop log of an Android device, as an ``adb bugreport`` carries it.

A shell user cannot read the log where the stack writes it (``/data/misc/bluetooth/logs`` is the stack's own,
and SELinux keeps it so), but ``dumpstate``, which makes a bugreport, can: AOSP's copies that directory into
the zip as it is, under ``FS/`` (``ds.AddDir("/data/misc/bluetooth/logs", true)`` in dumpstate.cpp), after it
has asked ``dumpsys bluetooth_manager``. A vendor's stack may write its log somewhere else, and its dumpstate
copies that instead, so the log is looked for by its name in the whole of ``FS/``, the stack's own place first.

The same zip says what mode the log is in, which a shell user may not be told (``getprop`` answers nothing for
a property its SELinux domain may not read): dumpstate reads every property, and lists them in its main text.
"""

from __future__ import annotations

import io
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import IO

# Where dumpstate puts the files it copies from the device.
ROOT = "FS"
# The name of the zip's main text, which AOSP's dumpstate writes into this entry.
MAIN_ENTRY = "main_entry.txt"
PROPERTIES = "------ SYSTEM PROPERTIES"
SECTION = "------ "
PROPERTY = re.compile(r"^\[(?P<name>[^\]]+)\]: \[(?P<value>.*)\]\s*$")


class NotABugreport(ValueError):
    """What adb wrote is not the zip of a bugreport (an Android older than 7 writes plain text)."""


@dataclass
class Bugreport:
    """The parts of a bugreport that are the stack's snoop log: each file by its name in the zip."""

    logs: dict[str, bytes] = field(default_factory=dict)
    # ``persist.bluetooth.btsnooplogmode`` as the bugreport listed it; "" when it is not set, None when the
    # bugreport has no list of properties to say.
    mode: str | None = None
    # Seconds the bugreport took, from asking to having the zip.
    took: float = 0.0

    def find(self, path: str, suffix: str = "") -> str | None:
        """The name of the log in the zip: the one at ``path`` on the device (with ``suffix``) if there is one,
        else the first, in the zip's order, of that file name anywhere else. An empty file is no log: one
        left at the stack's own place does not hide the vendor's that has the packets."""
        wanted = ROOT + path + suffix
        if self.logs.get(wanted):
            return wanted
        name = posixpath.basename(path) + suffix
        return next((entry for entry, log in self.logs.items() if log and posixpath.basename(entry) == name), None)


def _mode(archive: zipfile.ZipFile, names: list[str], prop: str) -> str | None:
    main = None
    if MAIN_ENTRY in names:
        main = archive.read(MAIN_ENTRY).decode(errors="replace").strip()
    if main not in names:
        texts = [info for info in archive.infolist() if re.fullmatch(r"bugreport.*\.txt", info.filename)]
        main = max(texts, key=lambda info: info.file_size).filename if texts else None
    if main is None:
        return None
    listed = False
    with archive.open(main) as raw:
        for line in io.TextIOWrapper(raw, encoding="utf-8", errors="replace"):
            if line.startswith(PROPERTIES):
                listed = True
            elif listed and line.startswith(SECTION):
                break  # (the list is over, and the property was not in it: it is not set)
            elif listed and (found := PROPERTY.match(line)) and found["name"] == prop:
                return found["value"]
    return "" if listed else None


def read_bugreport(source: str | os.PathLike | IO[bytes], names: tuple[str, ...], prop: str) -> Bugreport:
    """The snoop logs of a bugreport (its zip, or the path of it), and the mode it says the log is in.
    ``names`` are the file names of a log (``btsnoop_hci.log``, ``btsnoop_hci.log.last``, ...), looked for
    under `ROOT`; ``prop`` is the property of the mode. Nothing else of the zip is read into memory: a
    bugreport is tens of megabytes."""
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as error:
        raise NotABugreport("what adb wrote is not a bugreport's zip (Android 7 or later writes one)") from error
    with archive:
        entries = archive.namelist()
        logs = {
            entry: archive.read(entry)
            for entry in entries
            if entry.startswith(ROOT + "/") and posixpath.basename(entry) in names
        }
        return Bugreport(logs=logs, mode=_mode(archive, entries, prop))
