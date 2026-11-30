import json

from .recorder import Recorder, percentiles, summarize


def test_percentiles():
    assert percentiles([]) is None
    assert percentiles([5.0]) == {"p50": 5.0, "p95": 5.0, "p99": 5.0}
    result = percentiles([float(v) for v in range(1, 101)])
    assert result == {"p50": 50.5, "p95": 95.0, "p99": 99.0}


def test_summary_excludes_warmup_and_failures_from_latency():
    records = [
        {"warmup": True, "outcome": "ok", "lease_ready_ms": 1000.0},
        {"warmup": False, "outcome": "ok", "lease_ready_ms": 10.0},
        {"warmup": False, "outcome": "ok", "lease_ready_ms": 20.0},
        {"warmup": False, "outcome": "timeout", "lease_ready_ms": 5000.0},
        {"warmup": False, "outcome": "error"},
        {"warmup": False, "outcome": "unobserved"},
    ]
    summary = summarize(records, ["lease_ready_ms", "delete_ms"], measurement_seconds=2)
    assert summary["warmup_cycles"] == 1
    assert summary["completed_cycles"] == 2
    assert (summary["errors"], summary["timeouts"], summary["unobserved"]) == (1, 1, 1)
    assert summary["completed_cycles_per_second"] == 1.0
    assert summary["lease_ready_ms"]["p99"] <= 20.0
    assert summary["delete_ms"] is None


def test_summary_separates_setup_samples_and_totals_successful_cycles():
    records = [
        {"setup": True, "outcome": "ok", "session_ready_ms": 30.0},
        {"setup": True, "outcome": "error"},
        {"warmup": True, "outcome": "ok", "bytes": 100},
        {"warmup": False, "outcome": "ok", "bytes": 100},
        {"warmup": False, "outcome": "ok", "bytes": 100},
        {"warmup": False, "outcome": "error", "bytes": 100},
    ]
    summary = summarize(records, [], 4, setup_metrics=["session_ready_ms"], totals=["bytes"])
    assert (summary["warmup_cycles"], summary["completed_cycles"], summary["errors"]) == (1, 2, 1)
    assert (summary["bytes"], summary["bytes_per_second"]) == (200, 50.0)
    assert summary["setup"]["completed"] == 1
    assert summary["setup"]["failed"] == 1
    assert summary["setup"]["session_ready_ms"]["p50"] == 30.0
    assert "setup" not in summarize(records[2:], [], 4)


def test_recorder_writes_json_lines(tmp_path):
    recorder = Recorder(tmp_path / "operations.jsonl")
    recorder.write({"a": 1})
    recorder.write({"a": 2})
    recorder.close()
    lines = (tmp_path / "operations.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == [{"a": 1}, {"a": 2}]
