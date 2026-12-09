from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints

from src.business.fill import POLICIES, reconcile_slip, slip_keys, slip_lines
from src.business.profile import PROFILE
from src.config.settings import Session
from src.routes.dependencies import analyst, reviewer
from src.schemas.requests import Request
from src.services import water
from src.utils.csv_data import coerce, render_csv

router = APIRouter()

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=1000)]
Policy = Annotated[str, StringConstraints(pattern="^(deepest_first|spread_first)$")]


class Measured(BaseModel):
    """Closing measured litres per strip; strips may be left out."""

    model_config = {"populate_by_name": True, "extra": "forbid"}
    east: float | None = Field(None, alias="东侧", ge=0)
    middle: float | None = Field(None, alias="中线", ge=0)
    west: float | None = Field(None, alias="西侧", ge=0)


class ReconcileRequest(Request):
    measured: Measured
    tolerance: float = Field(0.08, ge=0, le=1)
    scope: str = Field("all", pattern="^(all|first)$")


class IssueRequest(Request):
    policy: Policy | None = None
    note: Note


class RevisionRequest(Request):
    late_rows: list[dict[str, str]]
    note: Note | None = None
    capacity_l: float = Field(220.0, gt=0, le=5000)


def _late_rows(rows):
    """Validate late records against the same CSV column rules as imports."""
    if not rows:
        raise HTTPException(422, "至少需要一条复测记录。")
    columns = PROFILE["columns"]
    keys = {field["key"] for field in columns}
    parsed = []
    for index, row in enumerate(rows, start=1):
        unknown = set(row) - keys
        if unknown:
            raise HTTPException(422, f"第 {index} 条复测记录含未知字段：{', '.join(sorted(unknown))}。")
        try:
            parsed.append({field["key"]: coerce(str(row[field["key"]]).strip(), field, index) for field in columns})
        except KeyError as exc:
            raise HTTPException(422, f"第 {index} 条复测记录缺少字段 {exc}。") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return parsed


@router.get("/runs/{run_id}/water-slip", summary="读取当前补冰水单")
def read_water_slip(run_id: str):
    with Session() as db:
        item = water.current(db, run_id)
        return {"run_id": run_id, "sequence": item.sequence, **item.payload}


@router.get("/runs/{run_id}/water-slip/history", summary="补冰水单历次版本")
def water_history(run_id: str):
    return water.history(run_id)


@router.get("/runs/{run_id}/water-slip.csv", summary="导出补冰水单")
def water_csv(run_id: str):
    with Session() as db:
        item = water.current(db, run_id)
    body = render_csv(slip_lines(item.payload), slip_keys(), protect=True)
    return Response("﻿" + body, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{run_id}-water-slip.csv"'})


@router.post("/runs/{run_id}/water-slip/issue", status_code=201, summary="签发补冰水单")
def issue_water_slip(run_id: str, body: IssueRequest, account=Depends(reviewer)):
    item = water.issue(run_id, body, account.email)
    return {"run_id": run_id, "sequence": item.sequence, "policy": item.policy, "water_slip": item.payload}


@router.post("/runs/{run_id}/water-slip/revise", status_code=201, summary="记录重试/晚到复测并只重算未放行段")
def revise_water_slip(run_id: str, body: RevisionRequest, account=Depends(analyst)):
    late_rows = _late_rows(body.late_rows)
    item = water.revise(run_id, late_rows, account.email, capacity_l=body.capacity_l)
    return {"run_id": run_id, "sequence": item.sequence, "late_rows": len(late_rows), "water_slip": item.payload}


@router.post("/runs/{run_id}/water-slip/reconcile", summary="按带核对水单水量与闭场实测")
def reconcile(run_id: str, body: ReconcileRequest):
    with Session() as db:
        item = water.current(db, run_id)
    values = {key: value for key, value in body.measured.model_dump(by_alias=True).items() if value is not None}
    if not values:
        raise HTTPException(422, "至少给出一条带的闭场实测水量。")
    return reconcile_slip(item.payload, values, tolerance=body.tolerance, scope=body.scope)


@router.get("/domain/water-slip/{run_id}", summary="补冰水单（下游班组消费）")
def domain_water_slip(run_id: str):
    return water.lift(run_id)


@router.get("/domain/water-policy", summary="可选装车策略说明")
def policy_options():
    return [{"policy": key, "note": note} for key, (note, _) in POLICIES.items()]
