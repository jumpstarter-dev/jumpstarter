import json

from .report import write_report

RUN = {
    "run_id": "ovd-test",
    "status": "complete",
    "started_utc": "2026-11-30T00:00:00+00:00",
    "finished_utc": "2026-11-30T00:05:00+00:00",
    "versions": {"python": "3.12"},
    "cluster": {"kubernetes": {"version": "v1.34.0"}, "nodes": {"unavailable": "403 Forbidden"}},
    "quota": {"warnings": ["count/secrets: the run needs 9 at once, the namespace quota leaves 8"]},
    "repetitions": [
        {"summary": "lease-scheduling/s01-r1.summary.json", "status": "complete"},
        {"summary": "lease-scheduling/s02-r1.summary.json", "status": "complete"},
    ],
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
        "achieved_concurrency": 9.5,
        "watch_gaps": 1,
        "watch_interruptions": 2,
        "watch_downtime_seconds": 3.5,
        "exporters_lost_during_measurement": ["e1", "e2"] if step == 1 else [],
        "operations_file": f"s0{step}-r1.operations.jsonl",
        "resource_metrics": resources,
        "controller_metrics": controller,
    }


def test_report_tables_links_and_unavailable(tmp_path):
    replica = {
        "pod": "router-a",
        "namespace": "lab",
        "uid": "uid-r1",
        "samples_file": "s01-r1.metrics.jsonl",
        "cpu_cores": METRIC,
        "memory_bytes": METRIC | {"mean": 100 * 2**20, "peak": 120 * 2**20},
        "network_receive_bytes_per_second": NETWORK,
        "network_transmit_bytes_per_second": NETWORK,
    }
    resources = {
        "status": "partial",
        "warnings": [
            "the measurement window (30s) is shorter than 300s (5 monitoring intervals), so figures are coarse"
        ],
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
        "pods": [
            {"pod": "ctrl-a", "samples_file": "s01-r1.metrics.jsonl"},
            {"pod": "ctrl-b", "samples_file": "s01-r1.metrics.jsonl"},
            {"pod": "ctrl-c", "scrapes": 0},
        ],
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
        scenario = tmp_path / "lease-scheduling"
        scenario.mkdir(exist_ok=True)
        (scenario / f"s0{step}-r1.summary.json").write_text(json.dumps(_summary(step, res, ctrl)))
    write_report(tmp_path, RUN)
    report = (tmp_path / "report.md").read_text()
    assert "Cluster: Kubernetes v1.34.0; unreadable: nodes." in report
    assert "Warning: cleanup failed" not in report
    assert "Cleanup warning" not in report
    scenario = "lease-scheduling"
    assert "| 1 | 1 | 10 | 10 | 10 | 4.2 | 50 / 90 / 120 | 0 | 1 | 0 | complete |" in report
    assert f"[summary]({scenario}/s01-r1.summary.json)" in report
    assert f"[operations]({scenario}/s01-r1.operations.jsonl)" in report
    assert f"[samples]({scenario}/s01-r1.metrics.jsonl)" in report
    assert f"Scrapes: [samples]({scenario}/s01-r1.metrics.jsonl) from ctrl-a, ctrl-b;" in report
    assert "| router | 1 | 0.25 / 0.5 | 100.0 / 120.0 | 2.0 / 4.0 | 2.0 / 4.0 | 60 / 60 | 100% |" in report
    assert "| controller | 0 | N/A (no running pods match component=controller) |" in report
    assert "| lease | 6.00 / 0.10 / N/A / N/A | 3 | 12.0 / 35.0 | 7.00 | 1.00 / 1.00 | 1 | 100% |" in report
    assert "Resources: N/A (monitoring is not configured)" in report
    assert "Controller metrics: N/A (monitoring is not configured)" in report
    assert "Repetitions: 2 complete." in report
    assert "Warning: count/secrets: the run needs 9 at once, the namespace quota leaves 8" in report
    assert "- Achieved concurrency: 9.5" in report
    assert "- Watch: 1 gap(s), 2 interruption(s), 3.5s down" in report
    assert "- Exporters lost during measurement: e1, e2 (a capacity shortfall, not scheduler latency)" in report
    assert "- Exporters lost during measurement: none" in report
    assert "Warning: the measurement window (30s) is shorter" in report
    assert "Setup samples" not in report
    assert "Summary error" not in report


def test_report_scenario_without_a_table_metric_skips_the_latency_column(tmp_path):
    """idle-fleet records no per-cycle metrics; its tables must not invent a percentile column."""
    unavailable = {"status": "unavailable", "reason": "monitoring is not configured"}
    summary = {
        "scenario": "idle-fleet",
        "step": 1,
        "repetition": 1,
        "status": "complete",
        "load": {"warmup": 0, "duration": 5, "exporters": 0},
        "completed_cycles_per_second": 0.0,
        "errors": 0,
        "timeouts": 0,
        "unobserved": 0,
        "achieved_concurrency": None,
        "watch_gaps": 0,
        "watch_interruptions": 0,
        "watch_downtime_seconds": 0.0,
        "exporters_lost_during_measurement": [],
        "setup": {"completed": 1, "failed": 0, "startup_ms": {"p50": 1200, "p95": 1200, "p99": 1200}},
        "operations_file": "s01-r1.operations.jsonl",
        "resource_metrics": unavailable,
        "controller_metrics": unavailable,
    }
    (tmp_path / "idle-fleet").mkdir()
    (tmp_path / "idle-fleet" / "s01-r1.summary.json").write_text(json.dumps(summary))
    write_report(tmp_path, RUN | {"repetitions": [{"summary": "idle-fleet/s01-r1.summary.json", "status": "complete"}]})
    report = (tmp_path / "report.md").read_text()
    assert "| Step | Rep | exporters | Completed/s | Errors | Timeouts | Unobserved | Status | Files |" in report
    assert "| 1 | 1 | 0 | 0.0 | 0 | 0 | 0 | complete |" in report
    assert "p50/p95/p99" not in report
    assert "N/A / N/A / N/A" not in report
    assert "- Setup samples (p50 / p95 / p99): 1 completed, 0 failed; startup_ms 1200 / 1200 / 1200" in report
    assert "- Exporters lost during measurement: none" in report


def test_report_shows_throughput_totals_setup_and_a_failed_summary(tmp_path):
    summary = _summary(1, {"status": "unavailable", "reason": "r"}, {"status": "unavailable", "reason": "c"})
    summary |= {
        "scenario": "router-traffic",
        "load": {"warmup": 5, "duration": 30, "payload_bytes": 1024},
        "rtt_ms": {"p50": 1, "p95": 2, "p99": 3},
        "bytes": 4096,
        "bytes_per_second": 136.53,
        "setup": {
            "completed": 8,
            "failed": 1,
            "lease_ready_ms": {"p50": 10, "p95": 20, "p99": 30},
            "dial_ms": None,
        },
    }
    (tmp_path / "router-traffic").mkdir()
    (tmp_path / "router-traffic" / "s01-r1.summary.json").write_text(json.dumps(summary))
    sparse = {key: summary[key] for key in ("scenario", "step", "load", "resource_metrics", "controller_metrics")} | {
        "repetition": 2,
        "status": "failed",
        "summary_error": "KeyError: 'outcome'",
        "operations_file": "s01-r2.operations.jsonl",
    }
    (tmp_path / "router-traffic" / "s01-r2.summary.json").write_text(json.dumps(sparse))
    index = [
        {"summary": "router-traffic/s01-r1.summary.json", "status": "complete"},
        {"summary": "router-traffic/s01-r2.summary.json", "status": "failed"},
    ]
    summary["cleanup_errors"] = ["stop e1: no reply from host process"]
    (tmp_path / "router-traffic" / "s01-r1.summary.json").write_text(json.dumps(summary))
    write_report(
        tmp_path,
        RUN
        | {
            "quota": {"unavailable": "403 Forbidden"},
            "repetitions": index,
            "cleanup_errors": ["delete exporters/e9: Internal Server Error"],
        },
    )
    report = (tmp_path / "report.md").read_text()
    assert "| Step | Rep | payload_bytes | Completed/s | bytes/s | rtt_ms p50/p95/p99 |" in report
    assert "| 1 | 1 | 1024 | 4.2 | 136.53 | 1 / 2 / 3 |" in report
    assert "- Setup samples (p50 / p95 / p99): 8 completed, 1 failed; lease_ready_ms 10 / 20 / 30" in report
    assert "- **Summary error:** KeyError: 'outcome'" in report
    assert "- **Cleanup warning:** stop e1: no reply from host process; recovery may still be required" in report
    assert (
        "Warning: cleanup failed: delete exporters/e9: Internal Server Error; recovery may still be "
        "required (see [summary.json](summary.json))." in report
    )
    assert "| 1 | 2 | 1024 | N/A | N/A | N/A | N/A | N/A | N/A |" in report
    assert "1 failed" in report
    assert "Quota check unavailable: 403 Forbidden." in report
