from collections import defaultdict

FIT = "拟合"
HOLDOUT = "留出"
SHIFT = "待排程"
GAUGE_LIMIT_MM = 0.25


def gauge_gap(row):
    return round(abs(row["delta_mm"] - row["repeat_mm"]), 6)


def mean_height(row):
    return (row["delta_mm"] + row["repeat_mm"]) / 2


def split_surveys(rows):
    cohorts = defaultdict(list)
    scan_cohort = {}
    latest = {}
    for row in rows:
        scan, split = row["scan_id"], row["split"]
        if scan_cohort.setdefault(scan, split) != split:
            raise ValueError(f"测次 {scan} 不能同时用于拟合、留出或待排程。")
        if int(row["cell"]) != row["cell"]:
            raise ValueError(f"样点 {row['sample_id']} 的格号必须是整数。")
        key = (split, scan, row["strip"], int(row["cell"]))
        latest.pop(key, None)
        latest[key] = row

    for (split, *_rest), row in latest.items():
        cohorts[split].append(row)

    fit = reliable_points(cohorts[FIT], 24, "拟合")
    holdout = reliable_points(cohorts[HOLDOUT], 8, "留出")
    candidates = latest_per_cell(cohorts[SHIFT])
    if not candidates:
        raise ValueError("至少需要一个待排程测格。")
    return fit, holdout, candidates


def latest_per_cell(rows):
    """Collapse retries and late re-measurements to one row per physical cell.

    The 待排程 cohort may hold more than one scan of the same strip/cell: a
    retried head or a re-measure that arrives after the first upload.  The
    later record in upload order is the newest reading, so it wins and the
    earlier copy is not counted a second time.
    """
    newest = {}
    for row in rows:
        key = (row["strip"], int(row["cell"]))
        newest.pop(key, None)
        newest[key] = row
    return list(newest.values())


def reliable_points(rows, minimum, label):
    values = [mean_height(row) for row in rows if gauge_gap(row) <= GAUGE_LIMIT_MM]
    if len(values) < minimum:
        raise ValueError(f"{label}测次至少需要 {minimum} 个双测头差值不超过 0.25 mm 的格。")
    if max(values) - min(values) <= 1e-6:
        raise ValueError(f"{label}测次的可信高度没有足够变化，无法评估偏度。")
    return values
