"""Low-spot fill water slip.

A *fill segment* is a run of consecutive negative cells on one strip.  A
segment is only worth a water trip when its deepest cell is strictly below
-0.55 mm; shallower depression runs stay on the routine list.

The 22:10 slip is sized for a single 220 L truck.  The crew has not fixed
whether to chase the deepest spots or to spread water over as many segments
as possible, so this module picks one policy explicitly and freezes it on the
slip (``deepest_first`` by default).  Segments that do not fit are deferred
*whole* to the 23:30 second truck; a segment is never half-watered.

Late retries and re-measurements are folded in per physical cell: one reading
per strip/cell, the newest one wins, and an already-issued slip keeps the
volumes it was signed with.
"""

from .passes import STRIP_ORDER
from .surveys import GAUGE_LIMIT_MM, mean_height

LITERS_PER_CELL_MM = 1.8
TRUCK_LITERS = 220.0
DEPTH_LIMIT_MM = -0.55
DELIVERY_AT = "22:10"
SECOND_TRUCK_AT = "23:30"

POLICY = "deepest_first"
POLICIES = {
    "deepest_first": (
        "先保深段：按段内最低点由深到浅装车，装不下的整段推迟到第二车。",
        lambda segment: (segment["min_mm"], STRIP_ORDER[segment["strip"]], segment["from_cell"]),
    ),
    "spread_first": (
        "先多铺段：按段水量由小到大装车，用首车覆盖尽量多的段，装不下的整段推迟到第二车。",
        lambda segment: (segment["liters"], segment["min_mm"], STRIP_ORDER[segment["strip"]], segment["from_cell"]),
    ),
}


def cell_liters(mean_mm):
    """Litres needed to bring one cell of depth ``mean_mm`` back to level."""
    return LITERS_PER_CELL_MM * max(0.0, -float(mean_mm))


def _height(row):
    value = row.get("mean_mm")
    return mean_height(row) if value is None else value


def _gap(row):
    value = row.get("gauge_difference_mm")
    if value is None:
        value = abs(float(row["delta_mm"]) - float(row["repeat_mm"]))
    return float(value)


def latest_readings(rows):
    """One row per strip/cell; a later record overwrites an earlier one.

    A retried head or a re-measure that arrives late re-uses the same physical
    cell, so the previous copy is dropped rather than counted twice.
    """
    newest = {}
    for row in rows:
        key = (row["strip"], int(row["cell"]))
        newest.pop(key, None)
        newest[key] = row
    return list(newest.values())


def _runs(cells):
    run = []
    previous = None
    for cell in cells:
        if previous is not None and cell["cell"] != previous + 1:
            yield run
            run = []
        run.append(cell)
        previous = cell["cell"]
    if run:
        yield run


def _summarize(strip, cells, order=None, status="pending"):
    depths = [cell["mean_mm"] for cell in cells]
    return {
        "strip": strip,
        "from_cell": cells[0]["cell"],
        "through_cell": cells[-1]["cell"],
        "cell_count": len(cells),
        "min_mm": round(min(depths), 4),
        "depth_mm": round(sum(-depth for depth in depths), 4),
        "liters": round(sum(cell["liters"] for cell in cells), 3),
        "cells": cells,
        "sample_ids": [cell["sample_id"] for cell in cells],
        "scan_ids": sorted({cell["scan_id"] for cell in cells}),
        "order": order,
        "status": status,
    }


def fill_segments(rows):
    """Group consecutive negative, gauge-consistent cells into fill segments.

    Cells whose two heads disagree by more than 0.25 mm are excluded and break
    the run: their mean height cannot size a water volume and they belong to
    the re-measure queue.  Every remaining negative cell joins the run even
    when it is shallower than -0.55 mm, because the whole run is levelled;
    dropping it would leave a gap in the water slip.
    """
    by_strip = {}
    for row in latest_readings(rows):
        if _gap(row) > GAUGE_LIMIT_MM:
            continue
        height = round(float(_height(row)), 6)
        if height >= 0:
            continue
        by_strip.setdefault(row["strip"], []).append(
            {
                "sample_id": row["sample_id"],
                "scan_id": row["scan_id"],
                "cell": int(row["cell"]),
                "mean_mm": height,
                "liters": round(cell_liters(height), 6),
            }
        )

    segments = []
    for strip, cells in by_strip.items():
        cells.sort(key=lambda cell: cell["cell"])
        for run in _runs(cells):
            segments.append(_summarize(strip, run))
    return segments


def qualifies(segment):
    return segment["min_mm"] < DEPTH_LIMIT_MM


def _strip_totals(segments):
    totals = {strip: 0.0 for strip in STRIP_ORDER}
    for segment in segments:
        totals[segment["strip"]] = round(totals.get(segment["strip"], 0.0) + segment["liters"], 3)
    return totals


def _pack(segments, capacity_l, policy, truck, starting_order=0):
    """Load whole segments in policy order; anything that does not fit defers.

    A deep segment that does not fit the residual capacity is deferred whole,
    but later (shallower) segments are still tried so the truck is not left
    part-empty.  Deferred segments keep their full litres for the second truck
    and are ordered shallow-to-deep for that truck's own fill order.
    """
    order_key = POLICIES[policy][1]
    ordered = sorted(segments, key=order_key)
    used = 0.0
    scheduled = []
    deferred = []
    for segment in ordered:
        liters = segment["liters"]
        if used + liters <= capacity_l + 1e-9:
            used += liters
            scheduled.append({**segment, "order": starting_order + len(scheduled) + 1,
                              "status": "scheduled", "truck": truck})
        else:
            deferred.append({**segment, "order": None, "status": "deferred", "truck": SECOND_TRUCK_AT,
                             "reason": f"{truck} 车余量 {round(capacity_l - used, 3)} L，不足整段 {liters} L"})
    for index, segment in enumerate(sorted(deferred, key=order_key), start=1):
        segment["second_order"] = index
        segment["second_liters"] = segment["liters"]
    return scheduled, deferred, round(used, 3)


def _slip(capacity_l, policy, segments, scheduled, deferred, used, **extra):
    slip = {
        "delivered_at": extra.pop("delivered_at", DELIVERY_AT),
        "second_truck_at": SECOND_TRUCK_AT,
        "policy": policy,
        "policy_note": POLICIES[policy][0],
        "depth_limit_mm": DEPTH_LIMIT_MM,
        "liters_per_cell_mm": LITERS_PER_CELL_MM,
        "capacity_l": round(capacity_l, 3),
        "used_l": used,
        "remaining_l": round(capacity_l - used, 3),
        "segments": segments,
        "scheduled": scheduled,
        "deferred": deferred,
        "strip_totals": _strip_totals(segments),
        "scheduled_cell_count": sum(segment["cell_count"] for segment in scheduled),
        "deferred_cell_count": sum(segment["cell_count"] for segment in deferred),
        "note": "已装段按所报水量补平；推迟段整段留给第二车，不拆段、不预扣水量。",
    }
    slip.update(extra)
    return slip


def plan_water_slip(rows, capacity_l=TRUCK_LITERS, policy=POLICY):
    """Build the 22:10 slip: segment volumes, fill order and deferrals."""
    if policy not in POLICIES:
        raise ValueError(f"未知装车策略：{policy}。可选 {' / '.join(POLICIES)}。")
    if capacity_l <= 0:
        raise ValueError("首车容量必须为正。")

    candidates = [segment for segment in fill_segments(rows) if qualifies(segment)]
    scheduled, deferred, used = _pack(candidates, capacity_l, policy, DELIVERY_AT)
    return _slip(capacity_l, policy, scheduled + deferred, scheduled, deferred, used)


def reconcile_strips(computed_l, measured_l, tolerance=0.08, scope="all"):
    """Compare per-strip slip totals with the closing measurement.

    ``computed_l`` is the slip's ``strip_totals``; ``measured_l`` is the
    closing actual in litres per strip.  A strip passes when the absolute
    difference is at most ``tolerance`` (8% by default) of the measurement.
    """
    checks = []
    for strip in STRIP_ORDER:
        if strip not in measured_l:
            continue
        computed = float(computed_l.get(strip, 0.0))
        measured = float(measured_l[strip])
        difference = round(computed - measured, 3)
        ratio = None if measured == 0 else round(abs(difference) / abs(measured), 6)
        checks.append(
            {
                "strip": strip,
                "computed_l": round(computed, 3),
                "measured_l": round(measured, 3),
                "difference_l": difference,
                "difference_ratio": ratio,
                "within_tolerance": ratio is not None and ratio <= tolerance,
            }
        )
    return {
        "scope": scope,
        "tolerance": tolerance,
        "checks": checks,
        "passed": bool(checks) and all(check["within_tolerance"] for check in checks),
    }


def reconcile_slip(slip, measured_l, tolerance=0.08, scope="all"):
    """Reconcile a slip against closing measurements.

    ``scope='all'`` compares every listed segment (what the ice needs by the
    second truck); ``scope='first'`` compares only the first-truck volumes.
    """
    if scope not in ("all", "first"):
        raise ValueError("scope 只能是 all 或 first。")
    totals = slip["strip_totals"] if scope == "all" else _strip_totals(slip["scheduled"])
    return reconcile_strips(totals, measured_l, tolerance, scope)


SLIP_KEYS = ["order", "second_order", "status", "truck", "strip", "from_cell", "through_cell",
             "cell_count", "min_mm", "depth_mm", "liters", "cells", "sample_ids", "note"]


def slip_keys():
    return list(SLIP_KEYS)


def slip_lines(slip):
    """Flat rows for the water-slip CSV / hand-off sheet."""
    lines = []
    for segment in slip["segments"]:
        lines.append(
            {
                "order": segment["order"] if segment["order"] is not None else "推迟",
                "second_order": segment.get("second_order", ""),
                "status": {"scheduled": "先补", "deferred": "推迟", "released": "已装"}[segment["status"]],
                "truck": segment.get("truck", ""),
                "strip": segment["strip"],
                "from_cell": segment["from_cell"],
                "through_cell": segment["through_cell"],
                "cell_count": segment["cell_count"],
                "min_mm": segment["min_mm"],
                "depth_mm": segment["depth_mm"],
                "liters": segment["liters"],
                "cells": " ".join(str(cell["cell"]) for cell in segment["cells"]),
                "sample_ids": " ".join(segment["sample_ids"]),
                "note": segment.get("reason", ""),
            }
        )
    return lines


def revise_slip(issued_slip, rows, capacity_l=TRUCK_LITERS, policy=None):
    """Apply late re-measurements without changing volumes already issued.

    Segments scheduled on the issued slip are treated as released and copied
    verbatim.  Their cells are removed from the fresh segmentation, the rest
    is re-cut into runs and planned for the second truck.  A cell therefore
    never counts twice, and a late reading can only move unreleased water.
    """
    policy = policy or issued_slip.get("policy", POLICY)
    if policy not in POLICIES:
        raise ValueError(f"未知装车策略：{policy}。可选 {' / '.join(POLICIES)}。")
    if policy != issued_slip.get("policy", POLICY):
        raise ValueError("已签发的首车水单不能改装车策略，请新建计算单。")

    issued = issued_slip.get("released") or issued_slip.get("scheduled", [])
    released = [{**segment, "status": "released", "released": True,
                 "truck": segment.get("truck", issued_slip.get("delivered_at", DELIVERY_AT))} for segment in issued]
    released_cells = {(segment["strip"], cell["cell"]) for segment in released for cell in segment["cells"]}

    fresh = [segment for segment in fill_segments(rows) if qualifies(segment)]
    unreleased = []
    for segment in fresh:
        kept = [cell for cell in segment["cells"] if (segment["strip"], cell["cell"]) not in released_cells]
        for run in _runs(kept):
            unreleased.append(_summarize(segment["strip"], run))

    second, deferred, used = _pack(unreleased, capacity_l, policy, SECOND_TRUCK_AT, starting_order=len(released))
    segments = released + second + deferred
    return _slip(
        capacity_l,
        policy,
        segments,
        second,
        deferred,
        used,
        delivered_at=issued_slip.get("delivered_at", DELIVERY_AT),
        released=released,
        released_cell_count=len(released_cells),
        released_l=round(sum(segment["liters"] for segment in released), 3),
        revised_from=issued_slip.get("sequence"),
        note="已签发段沿用原水量；晚到复测只重算未放行段，被放行格不重复计。",
    )
