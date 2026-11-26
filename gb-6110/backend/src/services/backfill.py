"""现场补录应用服务：核查单的建单、点验、修正、入账、撤销与查询。"""

from time import time

from fastapi import HTTPException
from sqlalchemy import select

from src.constants.backfill_state import SheetState
from src.constants.job_state import JobState
from src.domain import backfill as domain
from src.domain.posting import PostingService
from src.models.backfill import backfill_sheets
from src.models.cases import cases
from src.models.runs import runs
from .audit import record
from .backfill_store import SqlBackfillStore


# -- 视图 ------------------------------------------------------------------


def _line_view(line):
    return {
        "tree": line.tree, "street": line.street, "status": line.status,
        "revision": line.revision, "verified": line.verified, "dirty": line.dirty,
        "updated_at": line.updated_at,
    }


def sheet_view(sheet):
    return {
        "id": sheet.id, "run_id": sheet.run_id, "area": sheet.area,
        "state": sheet.state.value, "state_label": domain.result_label(sheet.state),
        "suspended": sheet.suspended, "receipt_no": sheet.receipt_no,
        "created_by": sheet.created_by, "created_at": sheet.created_at,
        "posted_at": sheet.posted_at, "revoked_at": sheet.revoked_at,
        "revoke_reason": sheet.revoke_reason,
        "lines": [_line_view(line) for line in sheet.lines],
    }


def _area_of(case_code):
    # ST-XH-1124 -> ST-XH（西河片区），取最后一个连字符前的片区前缀。
    return case_code.rsplit("-", 1)[0]


def _enrich_rows_with_replica(db, run):
    """把批次输入快照中的结构化副侧记录并入点验结果行，供建单取数。"""

    payload = db.scalar(select(cases.c.payload).where(cases.c.id == run["case_id"]))
    replica = {row["tree"]: row for row in payload["replica"]}
    rows = run["result"]["rows"]
    for row in rows:
        if row.get("树号") is not None and row["树号"] in replica:
            row["_replica"] = replica[row["树号"]]
    return rows


# -- 查询（旧单照样查，含已撤销，不做任何物理删除） ------------------------


def get_sheet(db, sheet_id):
    sheet = SqlBackfillStore(db).get_sheet(sheet_id)
    return sheet_view(sheet)


def get_sheet_by_run(db, run_id):
    sheet = SqlBackfillStore(db).get_sheet_by_run(run_id)
    return sheet_view(sheet) if sheet else None


def list_sheets(db):
    return [sheet_view(sheet) for sheet in SqlBackfillStore(db).list_sheets()]


def list_ledger(db, area=None):
    records = SqlBackfillStore(db).list_ledger(area)
    return [record_.business() | {"area": record_.area, "updated_at": record_.updated_at}
            for record_ in records]


def list_journal(db, area=None):
    return SqlBackfillStore(db).list_journal(area)


# -- 签核建单（选定要补录的副侧记录，整单生成） ----------------------------


def create_from_review(db, run_id, tree_ids, actor):
    run = db.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
    if run is None:
        raise HTTPException(404, "执行批次不存在")
    if run["status"] != JobState.DONE:
        raise HTTPException(409, "批次执行成功后才能签核补录")
    store = SqlBackfillStore(db)
    if store.get_sheet_by_run(run_id) is not None:
        raise HTTPException(409, "该批次已签核生成核查单")
    case = db.execute(select(cases).where(cases.c.id == run["case_id"])).mappings().first()
    rows = _enrich_rows_with_replica(db, run)
    try:
        lines = domain.build_lines(rows, tree_ids)
    except domain.UnknownTrees as exc:
        raise HTTPException(422, str(exc)) from exc
    sheet_id = store.create_sheet(_area_of(case["code"]), run_id, lines, actor, int(time()))
    record(db, "create_backfill", actor, "backfill_sheet", sheet_id)
    return sheet_view(store.get_sheet(sheet_id))


# -- 现场点验与点验后修正 --------------------------------------------------


def verify(db, sheet_id, actor):
    store = SqlBackfillStore(db)
    sheet = store.lock_sheet(sheet_id)
    if sheet.state != SheetState.PENDING:
        raise HTTPException(409, "只有待入账的核查单可以点验")
    now = int(time())
    store.mark_verified(sheet_id, now)
    record(db, "verify_backfill", actor, "backfill_sheet", sheet_id)
    return sheet_view(store.get_sheet(sheet_id))


def amend(db, sheet_id, tree, changes, actor):
    store = SqlBackfillStore(db)
    sheet = store.lock_sheet(sheet_id)
    if sheet.state != SheetState.PENDING:
        raise HTTPException(409, "只有待入账的核查单可以修正")
    line = next((item for item in sheet.lines if item.tree == tree), None)
    if line is None:
        raise HTTPException(404, "该树号不在核查单内")
    clean = {key: changes[key] for key in ("street", "status", "revision") if key in changes}
    if "revision" in clean and (not isinstance(clean["revision"], int) or not 1 <= clean["revision"] <= 1_000_000):
        raise HTTPException(422, "修订号须为 1 至 1000000 的整数")
    if "status" in clean and clean["status"] not in {"巡检完成", "待修枝", "待扶正", "待复验"}:
        raise HTTPException(422, "状态须为巡检完成、待修枝、待扶正或待复验")
    if "street" in clean and not (isinstance(clean["street"], str) and 1 <= len(clean["street"]) <= 32):
        raise HTTPException(422, "路段需要 1 至 32 位字符")
    now = int(time())
    dirty = domain.amend_line(line, clean, now)
    # 点验后改动（哪怕改回原样）粘滞为脏：dirty 与字段一起持久化，重做点验才清除。
    values = {**clean, "updated_at": now}
    if dirty:
        values["dirty"] = True
    store.amend_line(sheet_id, tree, values, now)
    if dirty:
        store.mark_suspended(sheet_id)
    record(db, "amend_backfill", actor, "backfill_sheet", sheet_id)
    return sheet_view(store.get_sheet(sheet_id))


# -- 入账 / 撤销 / 批量运行结果 -------------------------------------------


def _service(db):
    return PostingService(SqlBackfillStore(db), clock=lambda: int(time()))


def _handle(error):
    mapping = {
        domain.SheetNotPending: 409,
        domain.LinesNotVerified: 409,
        domain.SheetSuspended: 409,
        domain.SheetNotPosted: 409,
        domain.RevocationConflict: 409,
    }
    for error_type, status in mapping.items():
        if isinstance(error, error_type):
            raise HTTPException(status, str(error)) from error
    raise HTTPException(400, str(error))


def post_sheet(db, sheet_id, actor, idempotency_key=None):
    try:
        return _service(db).post(sheet_id, actor, idempotency_key)
    except domain.BackfillError as exc:
        _handle(exc)


def revoke_sheet(db, sheet_id, reason, actor):
    try:
        return _service(db).revoke(sheet_id, actor, reason)
    except domain.BackfillError as exc:
        _handle(exc)


def run_pending(db, actor):
    """运行全部核查单，结果按待入账/已入账/已撤销归类标注。

    待入账的尝试写回（暂缓或未点验则留在待入账），已入账与已撤销单不重复写、
    按当前状态归类，旧单照样查、照样出现在运行结果里。
    """

    store = SqlBackfillStore(db)
    sheet_ids = [row[0] for row in db.execute(
        select(backfill_sheets.c.id).order_by(backfill_sheets.c.id)
    ).all()]
    results = _service(db).auto_post(sheet_ids, actor)
    grouped = {"待入账": [], "已入账": [], "已撤销": []}
    for result in results:
        # result["label"] 即待入账/已入账/已撤销，三类运行结果都标出。
        grouped[result["label"]].append(result)
    record(db, "run_backfill", actor, "backfill_sheet", 0)
    return {"results": results, "grouped": grouped}
