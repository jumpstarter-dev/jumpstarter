from typing import Any

from prometheus_client.parser import text_string_to_metric_families

from .timeseries import Sample, summarize

Scrape = tuple[float, list[dict[str, Any]]]  # (unix time, series)

_PREFIXES = ("controller_runtime_", "workqueue_")
# (metric, summary field, is a counter); reconcile counts are further split by result.
_REPORTED = (
    ("controller_runtime_reconcile_total", "reconciles", True),
    ("controller_runtime_reconcile_errors_total", "reconcile_errors", True),
    ("workqueue_depth", "workqueue_depth", False),
    ("workqueue_adds_total", "workqueue_adds", True),
    ("controller_runtime_active_workers", "active_workers", False),
)


def parse(text: str) -> list[dict[str, Any]]:
    """The controller-runtime and work queue series of one scrape.

    Histogram buckets are dropped. Sums and counts are kept for investigation but not reported: on the
    Jumpstarter controller their counts disagree with controller_runtime_reconcile_total and their sums
    decrease between scrapes of the same pod.
    """
    return [
        {"name": s.name, "labels": s.labels, "value": s.value}
        for family in text_string_to_metric_families(text)
        for s in family.samples
        if s.name.startswith(_PREFIXES) and not s.name.endswith("_bucket")
    ]


def _series(pods: list[list[Scrape]], name: str) -> dict[tuple[str, str], list[list[Sample]]]:
    """Samples of one metric per (controller, result), one list per pod."""
    out: dict[tuple[str, str], list[list[Sample]]] = {}
    for scrapes in pods:
        per_pod: dict[tuple[str, str], list[Sample]] = {}
        for t, series in scrapes:
            for s in series:
                if s["name"] == name:
                    labels = s["labels"]
                    key = (labels.get("controller") or labels.get("name", ""), labels.get("result", ""))
                    per_pod.setdefault(key, []).append((t, s["value"]))
        for key, samples in per_pod.items():
            out.setdefault(key, []).append(samples)
    return out


def summarize_controllers(pods: list[list[Scrape]], start: float, end: float, max_gap: float) -> dict[str, Any]:
    """Per controller: reconcile and queue-add rates, errors, queue depth and workers over the window.

    Counters and gauges are summed across controller pods; only the leader reconciles.
    """
    controllers: dict[str, dict[str, Any]] = {}
    for metric, field, counter in _REPORTED:
        for (controller, result), series in sorted(_series(pods, metric).items()):
            value = summarize(series, start, end, counter=counter, max_gap=max_gap)
            entry = controllers.setdefault(controller, {})
            if result:
                entry.setdefault(field, {})[result] = value
            else:
                entry[field] = value
    for (controller, _), series in _series(pods, "controller_runtime_max_concurrent_reconciles").items():
        peaks = [summarize([s], start, end, counter=False, max_gap=max_gap).get("peak") for s in series]
        controllers.setdefault(controller, {})["max_concurrent_reconciles"] = max(
            (p for p in peaks if p is not None), default=None
        )
    return controllers
