import pytest

from .timeseries import summarize


def test_expected_live_replicas_require_joint_coverage():
    live = [(0.0, 1.0), (10.0, 1.0), (20.0, 1.0)]
    result = summarize([], 0, 20, counter=False, max_gap=10, expected=[(0, 20, [live]), (0, 20, [live[1:]])])
    assert (result["mean"], result["coverage"]) == (2, 0.5)
    missing = summarize([], 0, 20, counter=False, max_gap=10, expected=[(0, 20, [live]), (0, 20, [])])
    assert missing["status"] == "unavailable"
    replaced = summarize([], 0, 20, counter=False, max_gap=10, expected=[(0, 10, [live[:2]]), (10, 20, [live[1:]])])
    assert (replaced["mean"], replaced["coverage"]) == (1, 1)


def test_small_gap_is_not_rounded_to_complete():
    result = summarize([[(4, 1), (1000, 1)]], 0, 1000, counter=False, max_gap=1000)
    assert result["coverage"] == 0.996


def test_counter_rate_and_total_over_the_window():
    # 2 units/s throughout; the window starts and ends mid-segment.
    samples = [(t, 2.0 * t) for t in range(0, 50, 10)]
    s = summarize([samples], 5, 35, counter=True, max_gap=20)
    assert s == {"mean": 2.0, "peak": 2.0, "coverage": 1.0, "max_sample_spacing_seconds": 10.0, "total": 60.0}


def test_tiny_usage_keeps_significant_digits():
    s = summarize([[(0, 41.9057), (60, 41.9081)]], 10, 50, counter=True, max_gap=120)
    assert s["mean"] == pytest.approx(0.00004, rel=0.01)


def test_counter_reset_counts_from_zero_without_a_spike():
    # The container restarted between 20 and 30: the counter fell from 40 to 15.
    samples = [(0, 0.0), (10, 20.0), (20, 40.0), (30, 15.0), (40, 35.0)]
    s = summarize([samples], 0, 40, counter=True, max_gap=20)
    assert s["peak"] == 2.0
    assert s["total"] == 20 + 20 + 15 + 20
    assert min(s["mean"], s["peak"]) >= 0


def test_gap_is_uncovered_not_zero():
    samples = [(0, 0.0), (10, 10.0), (50, 50.0), (60, 60.0)]
    s = summarize([samples], 0, 60, counter=True, max_gap=15)
    assert s["coverage"] == pytest.approx(20 / 60, abs=0.01)
    assert s["mean"] == 1.0
    assert s["total"] == 20.0


def test_warmup_outside_the_window_is_excluded():
    # Heavy usage before 30 (warmup), light after.
    samples = [(0, 0.0), (10, 100.0), (20, 200.0), (30, 300.0), (40, 310.0), (50, 320.0)]
    s = summarize([samples], 30, 50, counter=True, max_gap=15)
    assert s["mean"] == 1.0 and s["peak"] == 1.0


def test_gauge_holds_its_last_sample():
    samples = [(0, 100.0), (10, 300.0), (20, 200.0), (30, 200.0)]
    s = summarize([samples], 5, 25, counter=False, max_gap=15)
    # 5-10 at 100, 10-20 at 300, 20-25 at 200.
    assert s["mean"] == pytest.approx((5 * 100 + 10 * 300 + 5 * 200) / 20)
    assert s["peak"] == 300.0
    assert "total" not in s


def test_sum_across_replicas_with_unaligned_samples():
    a = [(0, 0.0), (10, 10.0), (20, 20.0), (30, 30.0)]  # 1/s
    b = [(5, 0.0), (15, 30.0), (25, 60.0), (35, 90.0)]  # 3/s
    s = summarize([a, b], 10, 25, counter=True, max_gap=15)
    assert s["mean"] == 4.0 and s["peak"] == 4.0 and s["coverage"] == 1.0


def test_replaced_pod_counts_only_while_it_ran():
    old = [(0, 0.0), (10, 10.0), (20, 20.0)]
    new = [(20, 0.0), (30, 20.0), (40, 40.0)]
    s = summarize([old, new], 0, 40, counter=True, max_gap=15)
    assert s["coverage"] == 1.0
    assert s["total"] == 60.0
    assert s["peak"] == 2.0


@pytest.mark.parametrize(
    ("series", "start", "end", "reason"),
    [
        ([], 0, 10, "fewer than two samples"),
        ([[(5, 1.0)]], 0, 10, "fewer than two samples"),
        ([[(0, 0.0), (100, 1.0)]], 10, 20, "no samples cover the window"),
        ([[(0, 0.0), (10, 1.0)]], 20, 30, "no samples cover the window"),
        ([[(0, 0.0), (10, 1.0)]], 5, 5, "empty measurement window"),
    ],
)
def test_unavailable(series, start, end, reason):
    s = summarize(series, start, end, counter=True, max_gap=15)
    assert s["status"] == "unavailable"
    assert reason in s["reason"]
    assert "mean" not in s
