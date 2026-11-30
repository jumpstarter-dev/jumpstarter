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


def summarize(records: list[dict[str, Any]], metrics: Sequence[str], measurement_seconds: float) -> dict[str, Any]:
    """Outcome counts for measured (non-warmup) operations; latency percentiles from successful ones only."""
    measured = [r for r in records if not r["warmup"]]
    outcomes = Counter(r["outcome"] for r in measured)
    ok = [r for r in measured if r["outcome"] == "ok"]
    return {
        "measurement_seconds": round(measurement_seconds, 2),
        "warmup_cycles": len(records) - len(measured),
        "completed_cycles": len(ok),
        "errors": outcomes["error"],
        "timeouts": outcomes["timeout"],
        "unobserved": outcomes["unobserved"],
        "completed_cycles_per_second": round(len(ok) / measurement_seconds, 2) if measurement_seconds else None,
        **{metric: percentiles([r[metric] for r in ok if r.get(metric) is not None]) for metric in metrics},
    }
