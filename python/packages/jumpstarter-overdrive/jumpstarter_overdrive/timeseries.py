from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

Sample = tuple[float, float]  # (unix time, value)


@dataclass
class _Series:
    """Piecewise-constant values between consecutive samples; a None value marks a gap."""

    segments: list[tuple[float, float, float | None]]

    def at(self, t: float) -> tuple[float, float, float | None] | None:
        """The segment containing t, or None outside the series' first and last sample."""
        if not self.segments or not self.segments[0][0] <= t <= self.segments[-1][1]:
            return None
        return self.segments[bisect_right(self.segments, t, key=lambda s: s[0]) - 1]


def _series(samples: Sequence[Sample], counter: bool, max_gap: float) -> _Series:
    """A counter's value is its rate over a segment; a counter that went down was reset (a restart), so it
    counted from zero. A gauge holds its last sample, as a Prometheus instant query would.
    """
    segments = []
    for (t0, v0), (t1, v1) in pairwise(sorted(dict(samples).items())):
        if t1 - t0 > max_gap:
            value = None
        elif counter:
            value = (v1 - v0 if v1 >= v0 else v1) / (t1 - t0)
        else:
            value = v0
        segments.append((t0, t1, value))
    return _Series(segments)


def tidy(value: float) -> float:
    """Keep four significant digits, so an idle pod's tiny CPU usage does not round to zero."""
    return float(f"{value:.4g}") if abs(value) < 1000 else round(value)


def summarize(
    series: Sequence[Sequence[Sample]],
    start: float,
    end: float,
    *,
    counter: bool,
    max_gap: float,
    expected: Sequence[tuple[float, float, Sequence[Sequence[Sample]]]] = (),
) -> dict[str, Any]:
    """Mean, peak and coverage over [start, end] of the sum of several series, such as one pod's containers.

    A series only exists between its first and last sample, so a pod replaced mid-window counts while
    it ran. Time where a running series has a gap, or no series runs, is uncovered and left out of
    the mean, never counted as zero. For counters, ``total`` is the increase over the covered time.
    """
    if end <= start:
        return {"status": "unavailable", "reason": "empty measurement window"}
    prepared = [s for s in (_series(samples, counter, max_gap) for samples in series) if s.segments]
    required = [(lo, hi, [_series(samples, counter, max_gap) for samples in parts]) for lo, hi, parts in expected]
    if not prepared and not required:
        return {"status": "unavailable", "reason": "fewer than two samples per series"}
    all_series = [*prepared, *(s for _, _, parts in required for s in parts)]
    edges = {t for s in all_series for segment in s.segments for t in segment[:2] if start < t < end}
    edges.update(t for lo, hi, _ in required for t in (lo, hi) if start < t < end)
    covered = integral = spacing = 0.0
    peak: float | None = None
    complete = True
    for a, b in pairwise(sorted(edges | {start, end})):
        mid = (a + b) / 2
        segments = [segment for s in prepared if (segment := s.at(mid)) is not None]
        for lo, hi, parts in required:
            if lo <= mid < hi:
                in_scope = [s.at(mid) for s in parts]
                if not parts or any(s is None for s in in_scope):
                    segments = []
                    break
                segments.extend(s for s in in_scope if s is not None)
        if not segments or any(value is None for _, _, value in segments):
            complete = False
            continue
        total = sum(value for _, _, value in segments if value is not None)
        covered += b - a
        integral += total * (b - a)
        peak = total if peak is None else max(peak, total)
        spacing = max(spacing, *(t1 - t0 for t0, t1, _ in segments))
    if peak is None:
        reason = (
            "no joint coverage across expected replicas"
            if expected
            else f"no samples cover the window (gaps over {max_gap:g}s)"
        )
        return {"status": "unavailable", "reason": reason}
    result = {
        "mean": tidy(integral / covered),
        "peak": tidy(peak),
        "coverage": 1.0 if complete else min(covered / (end - start), 0.9999999999999999),
        "max_sample_spacing_seconds": round(spacing, 1),
    }
    if counter:
        result["total"] = tidy(integral)
    return result
