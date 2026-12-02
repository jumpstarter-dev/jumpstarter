import json
import statistics
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any


class Recorder:
    """Appends one JSON object per operation, flushed so partial runs keep their samples."""

    def __init__(self, path: Path):
        self.path = path
        self.records: list[dict[str, Any]] = []
        self._file = path.open("a")

    def write(self, record: dict[str, Any]) -> None:
        self.records.append(record)
        self._file.write(json.dumps(record) + "\n")
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def percentiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    if len(values) == 1:
        return {"p50": values[0], "p95": values[0], "p99": values[0]}
    q = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": round(q[49], 1), "p95": round(q[94], 1), "p99": round(q[98], 1)}


def summarize(
    records: list[dict[str, Any]],
    metrics: Sequence[str],
    measurement_seconds: float,
    *,
    setup_metrics: Sequence[str] = (),
    totals: Sequence[str] = (),
) -> dict[str, Any]:
    """Outcome counts for measured (non-warmup) operations; latency percentiles from successful ones only.

    Setup samples are summarized separately, and ``totals`` are summed over successful measured operations.
    """
    setup = [r for r in records if r.get("setup")]
    cycles = [r for r in records if not r.get("setup")]
    measured = [r for r in cycles if not r["warmup"]]
    outcomes = Counter(r["outcome"] for r in measured)
    ok = [r for r in measured if r["outcome"] == "ok"]

    def rate(value: float) -> float | None:
        return round(value / measurement_seconds, 2) if measurement_seconds else None

    def latencies(rows: list[dict[str, Any]], names: Sequence[str]) -> dict[str, Any]:
        return {name: percentiles([r[name] for r in rows if r.get(name) is not None]) for name in names}

    summary = {
        "measurement_seconds": round(measurement_seconds, 2),
        "warmup_cycles": len(cycles) - len(measured),
        "completed_cycles": len(ok),
        "errors": outcomes["error"],
        "timeouts": outcomes["timeout"],
        "unobserved": outcomes["unobserved"],
        "completed_cycles_per_second": rate(len(ok)),
        **latencies(ok, metrics),
    }
    for name in totals:
        total = sum(r.get(name, 0) for r in ok)
        summary |= {name: total, f"{name}_per_second": rate(total)}
    if setup_metrics:
        setup_ok = [r for r in setup if r["outcome"] == "ok"]
        summary["setup"] = {
            "completed": len(setup_ok),
            "failed": len(setup) - len(setup_ok),
            **latencies(setup_ok, setup_metrics),
        }
    return summary
