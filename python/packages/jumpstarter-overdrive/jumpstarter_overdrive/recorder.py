import json
import math
import statistics
from bisect import bisect_left
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import accumulate
from pathlib import Path
from typing import Any

# Histograms put values in log-spaced buckets, each bucket's representative value within this relative error.
_RELATIVE_ERROR = 0.01
_GAMMA = (1 + _RELATIVE_ERROR) / (1 - _RELATIVE_ERROR)
# Smaller values share the lowest bucket; the samples are milliseconds, already rounded to 0.1.
_MIN_VALUE = 0.01
_QUANTILES = (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))


def bucket_index(value: float) -> int:
    return math.ceil(math.log(max(value, _MIN_VALUE), _GAMMA))


def bucket_value(index: int) -> float:
    return 2 * _GAMMA**index / (_GAMMA + 1)


class Recorder:
    """Appends one JSON object per operation or bucket of operations, flushed so partial runs keep their samples."""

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


class Buckets:
    """Aggregates one metric's successful samples into one record per worker and second, not one per sample.

    A record has the sample ``count``, the summed ``totals``, and the metric's ``_min``, ``_max``, ``_sum`` and
    ``_histogram`` (bucket index to count, see ``bucket_value``), which ``summarize`` merges. Records are written when
    their second is over; call ``flush`` to write the ones still open.
    """

    def __init__(self, recorder: Recorder, op: str, metric: str):
        self._recorder = recorder
        self._op = op
        self._metric = metric
        self._open: dict[int, dict[str, Any]] = {}

    def add(self, second: int, record: dict[str, Any], value: float, **totals: float) -> None:
        """Add a sample of the cycle in ``record``, which started in the given second of the measurement window."""
        worker, metric = record["worker"], self._metric
        bucket: dict[str, Any] | None = self._open.get(worker)
        if bucket is not None and (bucket["second"], bucket["warmup"]) != (second, record["warmup"]):
            self._write(worker)
            bucket = None
        if bucket is None:
            bucket = {
                "op": self._op,
                "worker": worker,
                "start_utc": record["start_utc"],
                "warmup": record["warmup"],
                "outcome": "ok",
                "second": second,
                "count": 0,
                f"{metric}_min": value,
                f"{metric}_max": value,
                f"{metric}_sum": 0.0,
                f"{metric}_histogram": Counter(),
            }
            self._open[worker] = bucket
        bucket["count"] += 1
        bucket[f"{metric}_min"] = min(bucket[f"{metric}_min"], value)
        bucket[f"{metric}_max"] = max(bucket[f"{metric}_max"], value)
        bucket[f"{metric}_sum"] += value
        bucket[f"{metric}_histogram"][bucket_index(value)] += 1
        for name, amount in totals.items():
            bucket[name] = bucket.get(name, 0) + amount

    def flush(self) -> None:
        for worker in list(self._open):
            self._write(worker)

    def _write(self, worker: int) -> None:
        bucket = self._open.pop(worker)
        bucket[f"{self._metric}_sum"] = round(bucket[f"{self._metric}_sum"], 1)
        bucket[f"{self._metric}_histogram"] = dict(sorted(bucket[f"{self._metric}_histogram"].items()))
        self._recorder.write(bucket)


def percentiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    if len(values) == 1:
        return {"p50": values[0], "p95": values[0], "p99": values[0]}
    q = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": round(q[49], 1), "p95": round(q[94], 1), "p99": round(q[98], 1)}


def histogram_percentiles(counts: Mapping[int, int], low: float, high: float) -> dict[str, float]:
    """Nearest-rank percentiles of bucketed values, within the relative error of the buckets and of [low, high]."""
    indexes = sorted(counts)
    cumulative = list(accumulate(counts[i] for i in indexes))
    result = {}
    for name, q in _QUANTILES:
        index = indexes[bisect_left(cumulative, math.ceil(q * cumulative[-1]))]
        result[name] = round(min(max(bucket_value(index), low), high), 1)
    return result


def metric_percentiles(rows: list[dict[str, Any]], name: str) -> dict[str, float] | None:
    """Percentiles of a metric from single samples (``name``) and bucket records (``name_histogram``, ...)."""
    values = [r[name] for r in rows if r.get(name) is not None]
    buckets = [r for r in rows if f"{name}_histogram" in r]
    if not buckets:
        if name == "rtt_ms" and values:
            values.sort()
            return {label: values[math.ceil(q * len(values)) - 1] for label, q in _QUANTILES}
        return percentiles(values)
    counts = Counter(bucket_index(v) for v in values)
    for bucket in buckets:
        # JSON object keys are strings, which is how the records look when read back from the file.
        counts.update({int(index): count for index, count in bucket[f"{name}_histogram"].items()})
    low = min(values + [b[f"{name}_min"] for b in buckets])
    high = max(values + [b[f"{name}_max"] for b in buckets])
    return histogram_percentiles(counts, low, high)


def summarize(
    records: list[dict[str, Any]],
    metrics: Sequence[str],
    measurement_seconds: float,
    *,
    setup_metrics: Sequence[str] = (),
    totals: Sequence[str] = (),
) -> dict[str, Any]:
    """Outcome counts for measured (non-warmup) operations; latency percentiles from successful ones only.

    Setup samples are summarized separately, and ``totals`` are summed over successful measured operations. A bucket
    record (see ``Buckets``) stands for its ``count`` successful operations.
    """
    setup = [r for r in records if r.get("setup")]
    cycles = [r for r in records if not r.get("setup")]
    measured = [r for r in cycles if not r["warmup"]]
    outcomes: Counter[str] = Counter()
    for r in measured:
        outcomes[r["outcome"]] += r.get("count", 1)
    ok = [r for r in measured if r["outcome"] == "ok"]

    def rate(value: float) -> float | None:
        return round(value / measurement_seconds, 2) if measurement_seconds else None

    def latencies(rows: list[dict[str, Any]], names: Sequence[str]) -> dict[str, Any]:
        return {name: metric_percentiles(rows, name) for name in names}

    summary = {
        "measurement_seconds": round(measurement_seconds, 2),
        "warmup_cycles": sum(r.get("count", 1) for r in cycles) - sum(outcomes.values()),
        "completed_cycles": outcomes["ok"],
        "errors": outcomes["error"],
        "timeouts": outcomes["timeout"],
        "unobserved": outcomes["unobserved"],
        "completed_cycles_per_second": rate(outcomes["ok"]),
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
