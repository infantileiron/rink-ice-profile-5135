import random
import time

import pytest

from src.business.algorithm import analyze
from src.business.demo import demo_rows
from src.business.fill import (
    DEPTH_LIMIT_MM,
    TRUCK_LITERS,
    fill_segments,
    plan_water_slip,
    reconcile_slip,
    revise_slip,
)
from src.business.surveys import latest_per_cell, split_surveys


def cell(sample, strip, number, height, scan="N", gap=0.0):
    return {
        "sample_id": sample,
        "split": "待排程",
        "scan_id": scan,
        "strip": strip,
        "cell": number,
        "delta_mm": height + gap / 2,
        "repeat_mm": height - gap / 2,
    }


def rows(*descriptions):
    return [cell(f"S{i}", strip, number, height) for i, (strip, number, height) in enumerate(descriptions)]


def test_demo_run_water_slip_matches_east_and_west_lows():
    result = analyze(demo_rows(), 1.55)
    slip = result["water_slip"]
    segments = {(s["strip"], s["from_cell"], s["through_cell"]): s for s in slip["segments"]}
    assert (("东侧", 4, 4) in segments) and (("西侧", 2, 2) in segments)
    assert segments[("东侧", 4, 4)]["liters"] == pytest.approx(1.8 * 0.82, abs=0.01)
    assert slip["used_l"] == pytest.approx(1.476 + 1.152, abs=0.01)
    assert slip["policy"] == "deepest_first"
    assert slip["second_truck_at"] == "23:30"


def test_segments_join_consecutive_negative_cells_and_keep_shallow_fillers():
    segments = fill_segments(rows(("东侧", 1, -0.7), ("东侧", 2, -0.2), ("东侧", 3, -0.6)))
    assert len(segments) == 1
    assert segments[0]["from_cell"] == 1 and segments[0]["through_cell"] == 3
    assert segments[0]["cell_count"] == 3
    assert segments[0]["min_mm"] == pytest.approx(-0.7)
    assert segments[0]["liters"] == pytest.approx(1.8 * 1.5, abs=0.01)


def test_positive_cell_breaks_the_run():
    segments = fill_segments(rows(("东侧", 1, -0.7), ("东侧", 2, 0.1), ("东侧", 3, -0.6)))
    assert [s["from_cell"] for s in segments] == [1, 3]


def test_segment_needs_deepest_cell_below_limit():
    shallow = fill_segments(rows(("东侧", 1, -0.5), ("东侧", 2, -0.4)))
    slip = plan_water_slip(rows(("东侧", 1, -0.5), ("东侧", 2, -0.4)))
    assert not shallow[0]["min_mm"] < DEPTH_LIMIT_MM
    assert slip["scheduled"] == [] and slip["deferred"] == []
    exact = plan_water_slip(rows(("东侧", 1, -0.55)))
    assert exact["scheduled"] == []  # strictly below -0.55 only


def test_two_head_disagreement_breaks_the_run():
    inconsistent = cell("X", "东侧", 2, -0.8, gap=0.4)
    rows_ = rows(("东侧", 1, -0.7), ("东侧", 3, -0.6)) + [inconsistent]
    segments = fill_segments(rows_)
    assert [s["from_cell"] for s in segments] == [1, 3]


def test_220_litre_truck_defers_whole_segments():
    big = rows(("东侧", 1, -3.0), ("东侧", 2, -0.3), ("中线", 1, -2.0), ("西侧", 1, -2.5))
    slip = plan_water_slip(big, capacity_l=6.0)
    assert slip["scheduled"]
    assert slip["deferred"]
    for segment in slip["deferred"]:
        assert segment["status"] == "deferred"
        assert segment["truck"] == "23:30"
        assert segment["order"] is None
        assert segment["second_order"] >= 1
    for segment in slip["scheduled"]:
        assert segment["truck"] == "22:10"
        assert segment["liters"] <= 6.0
    assert slip["remaining_l"] < min(s["liters"] for s in slip["deferred"])


def test_deepest_segment_goes_first():
    slip = plan_water_slip(rows(("东侧", 1, -0.7), ("中线", 1, -0.9), ("西侧", 1, -0.6)))
    order = [s["strip"] for s in slip["scheduled"]]
    assert order[0] == "中线"
    assert slip["policy_note"].startswith("先保深段")


def test_spread_policy_prefers_cheap_segments():
    sample = rows(("东侧", 1, -0.7), ("中线", 1, -1.6), ("西侧", 1, -0.6))
    slip = plan_water_slip(sample, capacity_l=2.0, policy="spread_first")
    assert slip["scheduled"][0]["strip"] == "西侧"
    assert slip["policy"] == "spread_first"


def test_strip_totals_and_eight_percent_reconciliation():
    slip = plan_water_slip(rows(("东侧", 1, -0.7), ("西侧", 1, -0.9)))
    check = reconcile_slip(slip, {"东侧": 1.3, "西侧": 1.60})
    assert check["passed"]
    bad = reconcile_slip(slip, {"东侧": 1.1})
    assert not bad["passed"]
    assert bad["checks"][0]["difference_ratio"] > 0.08


def test_latest_remeasurement_wins_and_is_not_double_counted():
    base = rows(("东侧", 1, -0.7), ("东侧", 2, -0.6))
    late = [cell("LATE", "东侧", 2, -0.4, scan="N2")]
    merged = latest_per_cell(base + late)
    assert len(merged) == 2
    picked = next(r for r in merged if r["cell"] == 2)
    assert picked["sample_id"] == "LATE"
    segments = fill_segments(base + late)
    assert len(segments) == 1
    assert segments[0]["cell_count"] == 2


def test_issued_volumes_are_frozen_on_revision():
    base = rows(("东侧", 1, -0.7), ("东侧", 2, -0.6), ("中线", 1, -0.9))
    slip = plan_water_slip(base, capacity_l=2.0)
    released_before = [(s["strip"], s["from_cell"], s["through_cell"], s["liters"]) for s in slip["scheduled"]]
    late = [cell("LATE", "东侧", 1, -0.20, scan="N2")]
    revised = revise_slip(slip, base + late, capacity_l=2.0)
    released_after = [(s["strip"], s["from_cell"], s["through_cell"], s["liters"])
                      for s in revised["released"]]
    assert released_after == released_before
    assert all(s["status"] == "released" for s in revised["released"])
    assert revised["used_l"] <= 2.0


def test_revision_does_not_recount_released_cells():
    base = rows(("东侧", 1, -0.7), ("东侧", 2, -0.6))
    slip = plan_water_slip(base)
    assert slip["scheduled"][0]["through_cell"] == 2
    revised = revise_slip(slip, base, capacity_l=1.0)
    unreleased_ids = {c["sample_id"] for s in revised["segments"] if s["status"] != "released" for c in s["cells"]}
    assert unreleased_ids == set()


def test_second_truck_repacks_from_late_reading():
    base = rows(("东侧", 1, -0.62), ("西侧", 1, -0.7))
    slip = plan_water_slip(base, capacity_l=1.2)
    assert len(slip["deferred"]) == 1
    deep_late = [cell("LATE", "西侧", 2, -1.2, scan="N2")]
    revised = revise_slip(slip, base + deep_late, capacity_l=5.0)
    second = [s for s in revised["segments"] if s["status"] == "scheduled"]
    assert any(s["from_cell"] == 1 and s["through_cell"] == 2 for s in second if s["strip"] == "西侧")


def test_retries_do_not_inflate_the_candidate_count():
    base = demo_rows()
    late = [dict(row, sample_id=row["sample_id"] + "-R", scan_id="SW-1129-N2")
            for row in base if row["split"] == "待排程"]
    _, _, normal = split_surveys(base)
    _, _, retried = split_surveys(base + late)
    assert len(retried) == len(normal)


def test_twelve_scan_budget():
    rng = random.Random(11)
    rows_ = []
    for scan in range(12):
        split = "拟合" if scan < 3 else ("留出" if scan < 5 else "待排程")
        for strip in ("东侧", "中线", "西侧"):
            for number in range(1, 121):
                height = min(2.1, rng.lognormvariate(-1.2, 0.85)) - 0.43
                if (strip == "东侧" and 40 <= number <= 47) or (strip == "中线" and 70 <= number <= 75):
                    height -= 1.4
                rows_.append(cell(f"S{scan}-{strip[0]}{number}", strip, number,
                                  round(height, 3), scan=f"SW-{scan:02}", gap=0.0))
                rows_[-1]["split"] = split
                rows_[-1]["delta_mm"] = round(height + rng.gauss(0, 0.02), 3)
                rows_[-1]["repeat_mm"] = round(height + rng.gauss(0, 0.02), 3)
    assert len(rows_) == 4320
    started = time.perf_counter()
    result = analyze(rows_, 1.55)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.1
    assert result["water_slip"]["liters_per_cell_mm"] == 1.8
