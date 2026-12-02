import json
from pathlib import Path
from typing import Any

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
    metric = SCENARIOS[rows[0]["scenario"]].table_metric
    dims = [k for k in rows[0]["load"] if k not in Load.model_fields]
    header = ["Step", "Rep", *dims, "Completed/s", f"{metric} p50/p95/p99", "Errors", "Timeouts", "Unobserved"]
    lines = []
    for s in rows:
        p = s.get(metric)
        lines.append(
            [
                str(s["step"]),
                str(s["repetition"]),
                *(str(s["load"][d]) for d in dims),
                str(s["completed_cycles_per_second"]),
                f"{p['p50']} / {p['p95']} / {p['p99']}" if p else "N/A",
                str(s["errors"]),
                str(s["timeouts"]),
                str(s["unobserved"]),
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
        f"{coverage([cpu, memory, rx, tx]):.0%}",
    ]


def _resources(rel: Path, resources: dict[str, Any]) -> list[str]:
    if resources["status"] == "unavailable":
        return [f"Resources: {_na(resources)}", ""]
    start, end = resources["window_utc"]
    out = [f"Resources over {start} to {end}, summed across replicas:", ""]
    aggregate, replicas = [], []
    for name, component in resources["components"].items():
        if component["status"] == "unavailable":
            aggregate.append([name, "0", _na(component), *[""] * (len(_RESOURCE_HEADER) - 1)])
            continue
        aggregate.append([name, str(len(component["replicas"])), *_resource_cells(component["aggregate"])])
        for r in component["replicas"]:
            samples = f"[samples]({rel / r['samples_file']})" if r["samples_file"] else "none"
            replicas.append([name, r["pod"], *_resource_cells(r), samples])
    out += _table(["Component", "Replicas", *_RESOURCE_HEADER], aggregate)
    if replicas:
        out += ["Per replica:", ""] + _table(["Component", "Pod", *_RESOURCE_HEADER, "Samples"], replicas)
    return out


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
                f"{coverage(c):.0%}",
            ]
        )
    samples = ", ".join(f"[{p['pod']}]({rel / p['samples_file']})" for p in metrics["pods"] if p.get("samples_file"))
    out = ["Controller metrics (controller-runtime, summed across controller pods):", ""]
    out += _table(_CONTROLLER_HEADER, rows)
    out += [f"Scrapes: {samples or 'none'}; scrape errors in window: {len(metrics['scrape_errors'])}", ""]
    return out


def write_report(out: Path, run: dict[str, Any]) -> None:
    """report.md: readable tables per scenario and repetition, linking to the summaries and samples."""
    summaries = [
        (path.parent.relative_to(out), json.loads(path.read_text()))
        for path in sorted(out.glob("scenarios/*/step-*/repetition-*/summary.json"))
    ]
    lines = [
        f"# Overdrive run {run['run_id']}",
        "",
        f"Status: {run['status']}, from {run['started_utc']} to {run['finished_utc']}.",
        f"Versions: {', '.join(f'{k} {v}' for k, v in run['versions'].items())}.",
        "See [summary.json](summary.json) and [config.yaml](config.yaml).",
        "",
        "Latency percentiles describe successful operations only; errors, timeouts and unobserved operations",
        "are counted separately. Resource and controller metrics cover each repetition's measurement window,",
        "excluding warmup; coverage is the share of the window with samples, and missing data is N/A, never 0.",
        "",
    ]
    for name in dict.fromkeys(s["scenario"] for _, s in summaries):
        rows = [(rel, s) for rel, s in summaries if s["scenario"] == name]
        header, table = scenario_rows([s for _, s in rows])
        files = [
            [s["status"], f"[summary]({rel / 'summary.json'}), [operations]({rel / s['operations_file']})"]
            for rel, s in rows
        ]
        lines += [f"## {name}", ""]
        lines += _table([*header, "Status", "Files"], [t + f for t, f in zip(table, files, strict=True)])
        for rel, s in rows:
            dims = ", ".join(f"{k}={v}" for k, v in s["load"].items() if k not in Load.model_fields)
            lines += [f"### Step {s['step']}, repetition {s['repetition']}: {dims}", ""]
            lines += _resources(rel, s["resource_metrics"])
            lines += _controllers(rel, s["controller_metrics"])
    (out / "report.md").write_text("\n".join(lines))
