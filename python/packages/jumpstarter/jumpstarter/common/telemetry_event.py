"""Structured event fields for drivers (JEP-0013 DD-2).

The caps shared with ``TelemetryLogHandler`` live in ``jumpstarter.common.limits``
(``maxExtraFields`` / ``maxKeyLen`` / ``maxValueLen`` in the Go service, same
names in Python). Bounding here keeps a driver from building a record the
service would silently truncate, leaves room for the ``fields_dropped`` marker
and keeps reserved ``LogRecord`` keys out of ``extra`` (which would raise).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from jumpstarter.common.limits import MAX_EXTRA_FIELDS, MAX_KEY_LENGTH, MAX_VALUE_LENGTH

# Every attribute logging.LogRecord already owns (message, msg, args, levelname,
# time, ...). Passing one through ``extra=`` raises KeyError in makeRecord.
RESERVED_FIELD_KEYS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys()
) | frozenset({"asctime", "message"})


def bounded_structured_fields(
    fields: Mapping[str, Any] | None, *, reserved: int = 0
) -> tuple[dict[str, str], int]:
    """Return bounded fields and the number dropped.

    Drops reserved keys and ``None`` values, truncates keys to 64 and values to
    256 characters, and caps the mapping at ``MAX_EXTRA_FIELDS - reserved``
    entries (leaving one slot for the ``fields_dropped`` marker when anything
    was dropped). ``reserved`` covers the framework-held slots the caller will
    merge on top (e.g. event metadata), so the final record never exceeds
    ``MAX_EXTRA_FIELDS``.
    """
    if not fields:
        return {}, 0

    cap = max(1, MAX_EXTRA_FIELDS - reserved)

    bounded: dict[str, str] = {}
    dropped = 0
    for key, value in fields.items():
        text_key = str(key)
        if text_key in RESERVED_FIELD_KEYS or value is None:
            dropped += 1
            continue
        if len(bounded) >= cap - 1:
            dropped += 1
            continue
        bounded[text_key[:MAX_KEY_LENGTH]] = str(value)[:MAX_VALUE_LENGTH]

    if dropped:
        while len(bounded) >= cap:
            bounded.pop(next(reversed(bounded)))
        bounded["fields_dropped"] = str(dropped)
    return bounded, dropped
