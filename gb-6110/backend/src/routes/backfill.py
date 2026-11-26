from fastapi import APIRouter, Depends, Header

from src.config.resources import engine
from src.controllers.access import identity, operator, reviewer
from src.controllers.workbench import (
    new_backfill_amend,
    new_backfill_post,
    new_backfill_revoke,
    new_backfill_run,
    new_backfill_verify,
)
from src.schemas.backfill import LineAmend, PostingView, RevokeInput, SheetView
from src.services import backfill

router = APIRouter(prefix="/backfill", tags=["Backfill"])


@router.get("/sheets", response_model=list[SheetView], dependencies=[Depends(identity)])
def list_sheets():
    # 旧单照样查：待入账、已入账、已撤销全部保留，不做物理删除。
    with engine.connect() as db:
        return backfill.list_sheets(db)


@router.get("/sheets/{sheet_id}", response_model=SheetView, dependencies=[Depends(identity)])
def sheet_detail(sheet_id: int):
    with engine.connect() as db:
        return backfill.get_sheet(db, sheet_id)


@router.get("/runs/{run_id}/sheet", response_model=SheetView | None, dependencies=[Depends(identity)])
def sheet_by_run(run_id: int):
    with engine.connect() as db:
        return backfill.get_sheet_by_run(db, run_id)


@router.get("/ledger", dependencies=[Depends(identity)])
def ledger(area: str | None = None):
    with engine.connect() as db:
        return {"area": area, "trees": backfill.list_ledger(db, area)}


@router.get("/journal", dependencies=[Depends(identity)])
def journal(area: str | None = None):
    with engine.connect() as db:
        return {"area": area, "entries": backfill.list_journal(db, area)}


@router.post("/sheets/{sheet_id}/verify", response_model=SheetView)
def verify(sheet_id: int, user=Depends(reviewer)):
    return new_backfill_verify(sheet_id, user)


@router.patch("/sheets/{sheet_id}/lines/{tree}", response_model=SheetView)
def amend(sheet_id: int, tree: int, form: LineAmend, user=Depends(reviewer)):
    return new_backfill_amend(sheet_id, tree, form, user)


@router.post("/sheets/{sheet_id}/post", response_model=PostingView)
def post_sheet(
    sheet_id: int,
    user=Depends(operator),
    idempotency_key: str | None = Header(default=None, max_length=80),
):
    # 断线重试用同一个 Idempotency-Key：主账只写一次，重复请求取回原回执。
    return new_backfill_post(sheet_id, idempotency_key, user)


@router.post("/sheets/{sheet_id}/revoke", response_model=PostingView)
def revoke(sheet_id: int, form: RevokeInput, user=Depends(operator)):
    return new_backfill_revoke(sheet_id, form, user)


@router.post("/run")
def run_pending(user=Depends(operator)):
    # 一次性运行全部待入账核查单，结果按待入账/已入账/已撤销归类。
    return new_backfill_run(user)
