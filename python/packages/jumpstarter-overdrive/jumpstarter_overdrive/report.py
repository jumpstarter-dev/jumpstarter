import json
from collections import Counter
from pathlib import Path
from typing import Any

from .cluster_info import describe as describe_cluster
from .config import Load
from .monitoring import coverage
from .scenarios import SCENARIOS

_MIB, _KIB = 1024 * 1024, 1024
_RESOURCE_HEADER = [
    "CPU mean / peak (cores)",
    "Memory mean / peak (MiB)",
    "RX mean / peak (KiB/s)",
    "TX mean / peak (KiB/s)",
    "RX / TX total (KiB)",
    "Coverage",
]
# controller-runtime's reconcile results; requeue is an immediate retry (the Jumpstarter controller's
# answer to update conflicts), requeue_after a scheduled one.
_RESULTS = ("success", "error", "requeue", "requeue_after")
_CONTROLLER_HEADER = [
    "Controller",
    f"Reconciles/s {' / '.join(_RESULTS)}",
    "Reconcile errors",
    "Queue depth mean / max",
    "Queue adds/s",
    "Active workers mean / max",
    "Max concurrent reconciles",
    "Coverage",
]


def scenario_rows(rows: list[dict[str, Any]]) -> tuple[list[str], list[list[str]]]:
    """One scenario's repetitions: load dimensions, throughput, its table metric and failure counts."""
    scenario = SCENARIOS[rows[0]["scenario"]]
    metric = scenario.table_metric
    dims = [k for k in rows[0]["load"] if k not in Load.model_fields]
    header = [
        "Step",
        "Rep",
        *dims,
        "Completed/s",
        *(f"{total}/s" for total in scenario.totals),
        *((f"{metric} p50/p95/p99",) if metric else ()),
        "Errors",
        "Timeouts",
        "Unobserved",
    ]
    lines = []
    for s in rows:
        p = s.get(metric) if metric else None
        lines.append(
            [
                str(s["step"]),
                str(s["repetition"]),
                *(str(s["load"][d]) for d in dims),
                str(s.get("completed_cycles_per_second", "N/A")),
                *(str(s.get(f"{total}_per_second", "N/A")) for total in scenario.totals),
                *((f"{p['p50']} / {p['p95']} / {p['p99']}" if p else "N/A",) if metric else ()),
                str(s.get("errors", "N/A")),
                str(s.get("timeouts", "N/A")),
                str(s.get("unobserved", "N/A")),
            ]
        )
    return header, lines


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    def line(cells: list[str]) -> str:
        return "| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |"

    return [line(header), line(["---"] * len(header)), *(line(r) for r in rows), ""]


def _na(summary: dict[str, Any]) -> str:
    return f"N/A ({summary.get('reason', 'unavailable')})"


def _mean_peak(summary: dict[str, Any] | None, scale: float = 1, spec: str = ".1f") -> str:
    if not summary or "mean" not in summary:
        return "N/A"
    return f"{summary['mean'] / scale:{spec}} / {summary['peak'] / scale:{spec}}"


def _coverage_label(value: float) -> str:
    label = f"{value:.0%}"
    return "<100%" if value < 1 and label == "100%" else label


def _resource_cells(metrics: dict[str, Any]) -> list[str]:
    rx, tx = metrics.get("network_receive_bytes_per_second"), metrics.get("network_transmit_bytes_per_second")
    totals = (
        f"{rx['total'] / _KIB:.0f} / {tx['total'] / _KIB:.0f}"
        if rx and tx and "total" in rx and "total" in tx
        else "N/A"
    )
    cpu, memory = metrics.get("cpu_cores"), metrics.get("memory_bytes")
    return [
        # Significant digits: an idle replica uses a few millionths of a core.
        _mean_peak(cpu, spec=".3g"),
        _mean_peak(memory, _MIB),
        _mean_peak(rx, _KIB),
        _mean_peak(tx, _KIB),
        totals,
        _coverage_label(coverage([cpu, memory, rx, tx])),
    ]


def _resources(rel: Path, resources: dict[str, Any]) -> list[str]:
    if resources["status"] == "unavailable":
        return [f"Resources: {_na(resources)}", ""]
    start, end = resources["window_utc"]
    out = [f"Resources over {start} to {end}, summed only over jointly covered intervals:", ""]
    out += [f"Warning: {warning}", ""] if (warning := "; ".join(resources.get("warnings", []))) else []
    aggregate, replicas = [], []
    for name, component in resources["components"].items():
        if component["status"] == "unavailable":
            aggregate.append([name, "0", _na(component), *[""] * (len(_RESOURCE_HEADER) - 1)])
            continue
        aggregate.append([name, str(len(component["replicas"])), *_resource_cells(component["aggregate"])])
        if ambiguous := component.get("ambiguous_pods"):
            out += [f"{name}: samples without a unique pod UID for {', '.join(ambiguous)}.", ""]
        for r in component["replicas"]:
            samples = f"[samples]({rel / r['samples_file']})" if r["samples_file"] else "none"
            replicas.append([name, r["pod"], *_resource_cells(r), samples])
    out += _table(["Component", "Replicas", *_RESOURCE_HEADER], aggregate)
    if replicas:
        out += ["Per replica:", ""] + _table(["Component", "Pod", *_RESOURCE_HEADER, "Samples"], replicas)
    return out


def _setup(setup: dict[str, Any]) -> str:
    latencies = [f"{name} {p['p50']} / {p['p95']} / {p['p99']}" for name, p in setup.items() if isinstance(p, dict)]
    return "; ".join([f"{setup['completed']} completed, {setup['failed']} failed", *latencies])


def _repetition(s: dict[str, Any]) -> list[str]:
    """What a repetition achieved and kept: load, watch health, capacity, setup, and a failed summary."""
    out = []
    if "exporters_lost_during_measurement" in s:  # missing when summarizing failed
        concurrency = s["achieved_concurrency"]
        lost = s["exporters_lost_during_measurement"]
        out += [
            f"- Achieved concurrency: {'N/A' if concurrency is None else concurrency}",
            (
                f"- Watch: {s['watch_gaps']} gap(s), {s['watch_interruptions']} interruption(s), "
                f"{s['watch_downtime_seconds']}s down"
            ),
            "- Exporters lost during measurement: "
            + (f"{', '.join(lost)} (a capacity shortfall, not scheduler latency)" if lost else "none"),
        ]
    if "setup" in s:
        out.append(f"- Setup samples (p50 / p95 / p99): {_setup(s['setup'])}")
    if s.get("cleanup_errors"):
        out.append(f"- **Cleanup warning:** {'; '.join(s['cleanup_errors'])}; recovery may still be required")
    if "summary_error" in s:
        out.append(f"- **Summary error:** {s['summary_error']}")
    return [*out, ""] if out else []


def _rate(summary: dict[str, Any] | None) -> str:
    return f"{summary['mean']:.2f}" if summary and "mean" in summary else "N/A"


def _controllers(rel: Path, metrics: dict[str, Any]) -> list[str]:
    if metrics["status"] == "unavailable":
        return [f"Controller metrics: {_na(metrics)}", ""]
    rows = []
    for name, c in metrics["controllers"].items():
        reconciles = c.get("reconciles", {})
        errors = c.get("reconcile_errors")
        rows.append(
            [
                name,
                " / ".join(_rate(reconciles.get(result)) for result in _RESULTS),
                f"{errors['total']:.0f}" if errors and "total" in errors else "N/A",
                _mean_peak(c.get("workqueue_depth")),
                _rate(c.get("workqueue_adds")),
                _mean_peak(c.get("active_workers"), spec=".2f"),
                "N/A" if c.get("max_concurrent_reconciles") is None else f"{c['max_concurrent_reconciles']:g}",
                _coverage_label(min(coverage(c), coverage(metrics["pods"]))),
            ]
        )
    sampled = [p for p in metrics["pods"] if p.get("samples_file")]
    pods = ", ".join(p["pod"] for p in sampled)
    samples = f"[samples]({rel / sampled[0]['samples_file']}) from {pods}" if sampled else "none"
    missing = [f"{p['pod']} ({p['uid']})" for p in metrics["pods"] if coverage(p) < 1]
    scope = (
        "observed values only; not complete replica totals"
        if metrics["status"] == "partial"
        else "summed across controller pods"
    )
    out = [f"Controller metrics (controller-runtime, {scope}):", ""]
    if missing:
        out += [f"Incomplete controller scrape coverage: {', '.join(missing)}.", ""]
    out += _table(_CONTROLLER_HEADER, rows)
    out += [f"Scrapes: {samples}; scrape errors in window: {len(metrics['scrape_errors'])}", ""]
    return out


def _quota(quota: dict[str, Any]) -> list[str]:
    if "unavailable" in quota:
        return [f"Quota check unavailable: {quota['unavailable']}.", ""]
    return [*(f"Warning: {w}" for w in quota["warnings"]), ""] if quota["warnings"] else []


def write_report(out: Path, run: dict[str, Any]) -> None:
    """report.md: readable tables per scenario and repetition, linking to the summaries and samples."""
    summaries = [(Path(r["summary"]), json.loads((out / r["summary"]).read_text())) for r in run["repetitions"]]
    statuses = Counter(r["status"] for r in run["repetitions"])
    lines = [
        f"# Overdrive run {run['run_id']}",
        "",
        f"Status: {run['status']}, from {run['started_utc']} to {run['finished_utc']}.",
        f"Versions: {', '.join(f'{k} {v}' for k, v in run['versions'].items())}.",
        f"Cluster: {describe_cluster(run['cluster'])}.",
        f"Repetitions: {', '.join(f'{n} {status}' for status, n in statuses.items()) or 'none'}.",
        "See [summary.json](summary.json) and [config.yaml](config.yaml).",
        "",
        *_quota(run["quota"]),
        "Latency percentiles describe successful operations only; errors, timeouts and unobserved operations",
        "are counted separately. Resource and controller metrics cover each repetition's measurement window,",
        "excluding warmup; coverage is the share of the window with samples, and missing data is N/A, never 0.",
        "",
    ]
    if run.get("cleanup_errors"):
        # The status line can read complete while the final sweep failed; without this, a failed
        # cleanup looks like a finished run and recovery never happens.
        lines += [
            (
                f"Warning: cleanup failed: {'; '.join(run['cleanup_errors'])}; recovery may still be "
                "required (see [summary.json](summary.json))."
            ),
            "",
        ]
    for name in dict.fromkeys(s["scenario"] for _, s in summaries):
        rows = [(path, s) for path, s in summaries if s["scenario"] == name]
        header, table = scenario_rows([s for _, s in rows])
        files = [
            [s["status"], f"[summary]({path}), [operations]({path.parent / s['operations_file']})"] for path, s in rows
        ]
        lines += [f"## {name}", ""]
        lines += _table([*header, "Status", "Files"], [t + f for t, f in zip(table, files, strict=True)])
        for path, s in rows:
            rel = path.parent
            dims = ", ".join(f"{k}={v}" for k, v in s["load"].items() if k not in Load.model_fields)
            lines += [f"### Step {s['step']}, repetition {s['repetition']}: {dims}", ""]
            lines += _repetition(s)
            lines += _resources(rel, s["resource_metrics"])
            lines += _controllers(rel, s["controller_metrics"])
    (out / "report.md").write_text("\n".join(lines))
