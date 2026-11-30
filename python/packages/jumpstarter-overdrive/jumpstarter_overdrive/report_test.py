import json

from .report import write_report

RUN = {
    "run_id": "ovd-test",
    "status": "complete",
    "started_utc": "2026-11-30T00:00:00+00:00",
    "finished_utc": "2026-11-30T00:05:00+00:00",
    "versions": {"python": "3.12"},
}
METRIC = {"mean": 0.25, "peak": 0.5, "coverage": 1.0, "max_sample_spacing_seconds": 30.0}
NETWORK = METRIC | {"mean": 2048, "peak": 4096, "total": 61440}


def _summary(step, resources, controller):
    return {
        "scenario": "lease-scheduling",
        "step": step,
        "repetition": 1,
        "status": "complete",
        "load": {"warmup": 5, "duration": 30, "exporters": 10 * step, "clients": 10 * step, "concurrent_leases": 10},
        "completed_cycles_per_second": 4.2,
        "lease_ready_ms": {"p50": 50, "p95": 90, "p99": 120},
        "errors": 0,
        "timeouts": 1,
        "unobserved": 0,
        "operations_file": "operations.jsonl",
        "resource_metrics": resources,
        "controller_metrics": controller,
    }


def test_report_tables_links_and_unavailable(tmp_path):
    replica = {
        "pod": "router-a",
        "namespace": "lab",
        "uid": "uid-r1",
        "samples_file": "resources/router/uid-r1.jsonl",
        "cpu_cores": METRIC,
        "memory_bytes": METRIC | {"mean": 100 * 2**20, "peak": 120 * 2**20},
        "network_receive_bytes_per_second": NETWORK,
        "network_transmit_bytes_per_second": NETWORK,
    }
    resources = {
        "status": "partial",
        "window_utc": ["2026-11-30T00:00:05+00:00", "2026-11-30T00:00:35+00:00"],
        "components": {
            "controller": {"status": "unavailable", "reason": "no running pods match component=controller"},
            "router": {
                "status": "complete",
                "aggregate": {k: v for k, v in replica.items() if isinstance(v, dict)},
                "replicas": [replica],
            },
        },
    }
    controller = {
        "status": "complete",
        "pods": [{"pod": "ctrl-a", "samples_file": "controller-metrics/uid-c1.jsonl"}],
        "scrape_errors": [],
        "controllers": {
            "lease": {
                "reconciles": {"success": METRIC | {"mean": 6.0}, "error": METRIC | {"mean": 0.1}},
                "reconcile_errors": METRIC | {"total": 3},
                "workqueue_depth": METRIC | {"mean": 12.0, "peak": 35.0},
                "workqueue_adds": METRIC | {"mean": 7.0},
                "active_workers": METRIC | {"mean": 1.0, "peak": 1.0},
                "max_concurrent_reconciles": 1,
            }
        },
    }
    unavailable = {"status": "unavailable", "reason": "monitoring is not configured"}
    for step, (res, ctrl) in enumerate([(resources, controller), (unavailable, unavailable)], 1):
        rep = tmp_path / "scenarios" / "lease-scheduling" / f"step-{step:03d}" / "repetition-001"
        rep.mkdir(parents=True)
        (rep / "summary.json").write_text(json.dumps(_summary(step, res, ctrl)))
    write_report(tmp_path, RUN)
    report = (tmp_path / "report.md").read_text()
    step1 = "scenarios/lease-scheduling/step-001/repetition-001"
    assert "| 1 | 1 | 10 | 10 | 10 | 4.2 | 50 / 90 / 120 | 0 | 1 | 0 | complete |" in report
    assert f"[summary]({step1}/summary.json)" in report
    assert f"[operations]({step1}/operations.jsonl)" in report
    assert f"[samples]({step1}/resources/router/uid-r1.jsonl)" in report
    assert f"[ctrl-a]({step1}/controller-metrics/uid-c1.jsonl)" in report
    assert "| router | 1 | 0.25 / 0.5 | 100.0 / 120.0 | 2.0 / 4.0 | 2.0 / 4.0 | 60 / 60 | 100% |" in report
    assert "| controller | 0 | N/A (no running pods match component=controller) |" in report
    assert "| lease | 6.00 / 0.10 / N/A / N/A | 3 | 12.0 / 35.0 | 7.00 | 1.00 / 1.00 | 1 | 100% |" in report
    assert "Resources: N/A (monitoring is not configured)" in report
    assert "Controller metrics: N/A (monitoring is not configured)" in report
