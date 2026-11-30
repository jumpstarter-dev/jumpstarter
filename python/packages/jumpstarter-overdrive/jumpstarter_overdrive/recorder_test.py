import json
import os
import random
from pathlib import Path

import pytest

from .recorder import Buckets, Recorder, bucket_index, metric_percentiles, percentiles, summarize


def test_router_rtt_percentile_uses_same_rank_for_all_representations():
    def bucket(value):
        return {"rtt_ms_histogram": {bucket_index(value): 1}, "rtt_ms_min": value, "rtt_ms_max": value}

    for rows in ([{"rtt_ms": 1}, {"rtt_ms": 100}], [bucket(1), {"rtt_ms": 100}], [bucket(1), bucket(100)]):
        result = metric_percentiles(rows, "rtt_ms")
        assert result is not None
        assert result["p50"] == pytest.approx(1, rel=0.01)
        assert result["p95"] == pytest.approx(100, rel=0.01)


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


def _echoes(seed=1, n=6000):
    """Per-echo records of two workers over four seconds, the first of them warmup."""
    rng = random.Random(seed)
    return [
        {
            "worker": i % 2,
            "start_utc": "t",
            "warmup": i < n // 4,
            "second": i * 4 // n - 1,
            "outcome": "ok",
            "rtt_ms": round(rng.lognormvariate(1.2, 0.5), 1),
            "bytes": 8192,
        }
        for i in range(n)
    ]


def test_bucketed_summary_matches_the_per_echo_summary():
    echoes = _echoes()
    errors = [{"warmup": False, "outcome": "error"}, {"warmup": False, "outcome": "timeout"}]
    expected = summarize([*echoes, *errors], ["rtt_ms"], 3, totals=["bytes"])

    recorder = Recorder(Path(os.devnull))
    buckets = Buckets(recorder, "echo_bucket", "rtt_ms")
    for r in echoes:
        buckets.add(r["second"], r, r["rtt_ms"], bytes=r["bytes"])
    buckets.flush()
    actual = summarize([*recorder.records, *errors], ["rtt_ms"], 3, totals=["bytes"])

    assert len(recorder.records) == 2 * 4  # a bucket per worker and second
    for key in ("warmup_cycles", "completed_cycles", "errors", "timeouts", "bytes", "bytes_per_second"):
        assert actual[key] == expected[key], key
    assert expected["completed_cycles"] == 4500
    for name, value in expected["rtt_ms"].items():
        # The histogram's 1% bucket error, plus the 0.1 ms rounding of the summary.
        assert actual["rtt_ms"][name] == pytest.approx(value, rel=0.012, abs=0.1), name


def test_buckets_write_one_record_per_worker_second_and_warmup():
    recorder = Recorder(Path(os.devnull))
    buckets = Buckets(recorder, "echo_bucket", "rtt_ms")
    cycle = {"worker": 0, "start_utc": "t0", "warmup": False}
    for rtt in (2.0, 4.0, 3.0):
        buckets.add(0, cycle, rtt, bytes=10)
    buckets.add(0, {**cycle, "worker": 1}, 7.0, bytes=10)
    assert recorder.records == []
    buckets.add(1, {**cycle, "start_utc": "t1"}, 5.0, bytes=10)
    (first,) = recorder.records
    assert first["rtt_ms_histogram"] == {bucket_index(2.0): 1, bucket_index(3.0): 1, bucket_index(4.0): 1}
    assert {k: v for k, v in first.items() if k != "rtt_ms_histogram"} == {
        "op": "echo_bucket",
        "worker": 0,
        "start_utc": "t0",
        "warmup": False,
        "outcome": "ok",
        "second": 0,
        "count": 3,
        "rtt_ms_min": 2.0,
        "rtt_ms_max": 4.0,
        "rtt_ms_sum": 9.0,
        "bytes": 30,
    }
    buckets.add(1, {**cycle, "warmup": True}, 5.0)  # the warmup flag changing starts a bucket too
    buckets.flush()
    assert [(r["worker"], r["second"], r["warmup"], r["count"]) for r in recorder.records] == [
        (0, 0, False, 3),
        (0, 1, False, 1),
        (1, 0, False, 1),
        (0, 1, True, 1),
    ]
    buckets.flush()
    assert len(recorder.records) == 4


def test_summary_merges_buckets_with_single_samples_read_back_from_json():
    bucket = {
        "warmup": False,
        "outcome": "ok",
        "count": 3,
        "rtt_ms_min": 10.0,
        "rtt_ms_max": 30.0,
        "rtt_ms_sum": 60.0,
        "rtt_ms_histogram": {bucket_index(10.0): 1, bucket_index(20.0): 1, bucket_index(30.0): 1},
        "bytes": 300,
    }
    records = [
        json.loads(json.dumps(bucket)),  # histogram keys are strings now
        {"warmup": False, "outcome": "ok", "rtt_ms": 40.0, "bytes": 100},
        {**bucket, "warmup": True},
    ]
    summary = summarize(records, ["rtt_ms"], 2, totals=["bytes"])
    assert (summary["warmup_cycles"], summary["completed_cycles"], summary["bytes"]) == (3, 4, 400)
    assert summary["rtt_ms"]["p50"] == pytest.approx(20.0, rel=0.01)
    assert summary["rtt_ms"]["p99"] == 40.0  # clamped to the largest sample


def test_recorder_writes_json_lines(tmp_path):
    recorder = Recorder(tmp_path / "operations.jsonl")
    recorder.write({"a": 1})
    recorder.write({"a": 2})
    recorder.close()
    lines = (tmp_path / "operations.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == [{"a": 1}, {"a": 2}]
