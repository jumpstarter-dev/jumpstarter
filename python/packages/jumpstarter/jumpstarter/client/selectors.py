"""Kubernetes label selector parsing and matching utilities."""

from __future__ import annotations

import re

_KEY = r"([a-zA-Z0-9_./-]+)"
_VALUE = r"[a-zA-Z0-9_.-]*"
# Possessive \s*+: around an empty value, the same spaces could match in exponentially many ways
_VALUES = rf"\(\s*+({_VALUE}(?:\s*,\s*+{_VALUE})*)\s*\)"


def parse_label_selector(selector: str) -> tuple[dict[str, str], list[tuple[str, str, list[str]]]]:
    """Parse a label selector string into matchLabels and matchExpressions.

    Returns (matchLabels, matchExpressions) where matchExpressions is a list of
    (key, operator, values) tuples. Operators: "=", "!=", "in", "notin", "exists", "!exists"

    Raises ValueError for a term it cannot parse: leaving the term out would make
    the selector match more than was asked for.
    """
    if not selector or not selector.strip():
        return {}, []

    match_labels: dict[str, str] = {}
    match_expressions: list[tuple[str, str, list[str]]] = []

    # Split by comma, but not inside parentheses
    parts = re.split(r",(?![^()]*\))", selector)

    for part in parts:
        part = part.strip()

        # Match "key in (v1, v2, ...)" syntax
        if m := re.fullmatch(rf"{_KEY}\s+in\s*{_VALUES}", part):
            key, values = m.groups()
            match_expressions.append((key, "in", [v.strip() for v in values.split(",")]))
        # key notin (v1, v2, ...)
        elif m := re.fullmatch(rf"{_KEY}\s+notin\s*{_VALUES}", part):
            key, values = m.groups()
            match_expressions.append((key, "notin", [v.strip() for v in values.split(",")]))
        # !key (DoesNotExist)
        elif m := re.fullmatch(rf"!\s*{_KEY}", part):
            match_expressions.append((m.group(1), "!exists", []))
        # Match "key != value" syntax (whitespace-tolerant)
        elif m := re.fullmatch(rf"{_KEY}\s*!=\s*({_VALUE})", part):
            key, value = m.groups()
            match_expressions.append((key, "!=", [value]))
        # Match "key=value" or "key==value" syntax (whitespace-tolerant)
        elif m := re.fullmatch(rf"{_KEY}\s*==?\s*({_VALUE})", part):
            key, value = m.groups()
            if match_labels.setdefault(key, value) != value:
                raise ValueError(f"label {key!r} cannot equal both {match_labels[key]!r} and {value!r}")
        # key (Exists) - bare key without operator
        elif re.fullmatch(_KEY, part):
            match_expressions.append((part, "exists", []))
        else:
            raise ValueError(f"invalid term {part!r} in label selector {selector!r}")

    return match_labels, match_expressions


def extract_match_labels_filter(selector: str | None) -> str | None:
    """Extract only the matchLabels portion from a selector string.

    This is used to send only the server-filterable portion to the server,
    since matchExpressions can't be matched against metadata.labels.
    """
    if not selector:
        return None
    match_labels, _ = parse_label_selector(selector)
    if not match_labels:
        return None
    # Format matchLabels dict back to a selector string.
    # Example: {"board": "rpi", "env": "test"} -> "board=rpi,env=test"
    return ",".join(f"{k}={v}" for k, v in match_labels.items())


def _label_satisfies_expression(sel_labels: dict[str, str], key: str, operator: str, values: list[str]) -> bool:
    if operator == "!exists":
        return key not in sel_labels
    if operator in ("notin", "!="):
        return key not in sel_labels or sel_labels[key] not in values
    if operator == "in":
        return key in sel_labels and sel_labels[key] in values
    if operator == "exists":
        return key in sel_labels
    raise ValueError(f"unknown label selector operator: {operator!r}")


def selector_contains(selector: str, requirements: str) -> bool:
    """Check if selector satisfies all criteria from requirements.

    Returns True if all matchLabels in `requirements` are present in `selector`
    and all matchExpressions in `requirements` are satisfied by `selector`
    (either by exact match in matchExpressions or by evaluation against matchLabels).

    Raises ValueError if either selector cannot be parsed, or if `requirements`
    contains an expression with an unknown operator that is not exactly matched by
    the selector's matchExpressions.
    """
    if not requirements or not requirements.strip():
        return True

    req_labels, req_exprs = parse_label_selector(requirements)
    # The controller renders the empty selector of a lease made by exporter name as "<none>"
    sel_labels, sel_exprs = parse_label_selector("" if selector == "<none>" else selector)

    # All required matchLabels must be in selector's matchLabels
    for key, value in req_labels.items():
        if sel_labels.get(key) != value:
            return False

    # All required matchExpressions must be satisfied by selector's
    # matchExpressions or matchLabels
    for r_key, r_op, r_vals in req_exprs:
        found = any(s_key == r_key and s_op == r_op and set(s_vals) == set(r_vals) for s_key, s_op, s_vals in sel_exprs)
        if not found:
            found = _label_satisfies_expression(sel_labels, r_key, r_op, r_vals)
        if not found:
            return False

    return True
