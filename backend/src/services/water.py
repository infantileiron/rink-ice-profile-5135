"""Water slip persistence: issued snapshot + late revisions.

Sequence 0 is the slip produced by the calculation and fetched at 22:10.
Later sequences are revisions triggered by retries or late re-measurements;
they keep the first-truck segments and volumes untouched and only replan
unreleased water for the 23:30 truck.
"""

from fastapi import HTTPException
from sqlalchemy import select

from src.business.fill import revise_slip, slip_lines
from src.config.settings import Session
from src.constants.workflow import Decision, Stage
from src.models.water import WaterSlip
from src.services import reviews, runs
from src.services.audit import record


def _snapshot(db, run, sequence, payload, actor, note):
    item = WaterSlip(run_id=run.id, sequence=sequence, policy=payload["policy"],
                     payload=payload, actor=actor, note=note)
    db.add(item)
    return item


def _latest(db, run_id):
    return db.scalar(
        select(WaterSlip).where(WaterSlip.run_id == run_id).order_by(WaterSlip.sequence.desc()).limit(1)
    )


def _require_run(db, run_id):
    run = runs.require(db, run_id)
    if run.status != Stage.SUCCEEDED.value or run.result is None:
        raise HTTPException(409, "计算完成后才能读写补冰水单。")
    if "water_slip" not in run.result:
        raise HTTPException(409, "这次计算没有生成补冰水单。")
    return run


def current(db, run_id):
    """The latest slip version; sequence 0 is materialised from the run on demand."""
    run = _require_run(db, run_id)
    item = _latest(db, run_id)
    if item is None:
        item = _snapshot(db, run, 0, run.result["water_slip"], run.actor, "计算生成")
        db.commit()
    return item


def history(run_id):
    with Session() as db:
        _require_run(db, run_id)
        items = db.scalars(select(WaterSlip).where(WaterSlip.run_id == run_id).order_by(WaterSlip.sequence)).all()
        return [
            {"sequence": item.sequence, "policy": item.policy, "actor": item.actor,
             "note": item.note, "created_at": item.created_at.isoformat(), "water_slip": item.payload}
            for item in items
        ]


def issue(run_id, body, actor):
    """Freeze the slip actually handed to the crew."""
    with Session.begin() as db:
        run = _require_run(db, run_id)
        latest = _latest(db, run_id)
        payload = latest.payload if latest else run.result["water_slip"]
        if body.policy and body.policy != payload["policy"]:
            raise HTTPException(409, "装车策略在实际装车后不能更改；请新建计算单。")
        item = _snapshot(db, run, (latest.sequence if latest else -1) + 1, payload, actor, body.note)
        db.flush()
        record(db, actor, "water_slip_issued", run.id)
        return item


def revise(run_id, late_rows, actor, policy=None, capacity_l=220.0):
    """Apply retries / late re-measurements to the unreleased part only."""
    with Session.begin() as db:
        run = _require_run(db, run_id)
        review = reviews.lookup(db, run_id)
        if review is not None and review.decision != Decision.APPROVE.value:
            raise HTTPException(409, "交接已退回复核，请先重新签发再修订水单。")
        latest = _latest(db, run_id)
        base = latest.payload if latest else run.result["water_slip"]
        if policy and policy != base["policy"]:
            raise HTTPException(409, "装车策略在实际装车后不能更改；请新建计算单。")
        merged = list(run.result["rows"]) + list(late_rows)
        try:
            payload = revise_slip(base, merged, capacity_l=capacity_l, policy=policy)
            payload["revised_from"] = latest.sequence if latest else 0
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        item = _snapshot(db, run, (latest.sequence if latest else 0) + 1, payload, actor, "晚到复测修订")
        db.flush()
        record(db, actor, "water_slip_revised", run.id)
        return item


def lift(run_id):
    """Rows ready for the crew: 22:10 first truck, then deferred whole segments."""
    with Session() as db:
        item = current(db, run_id)
        return {"run_id": run_id, "sequence": item.sequence, "policy": item.policy,
                "rows": slip_lines(item.payload)}
