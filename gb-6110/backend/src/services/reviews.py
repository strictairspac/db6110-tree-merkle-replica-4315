from time import time

from fastapi import HTTPException
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from src.constants.job_state import JobState
from src.models.reviews import reviews
from . import audit, backfill, runs


def get(db, run_id):
    row = db.execute(select(reviews).where(reviews.c.run_id == run_id)).mappings().first()
    return dict(row) if row else None


def sign(db, run_id, data, actor):
    run = runs.get(db, run_id)
    if run["status"] != JobState.DONE:
        raise HTTPException(409, "批次执行成功后才能签核")
    # 签核时选定要补录的副侧记录；未显式选择时默认纳入全部可补录的副侧差异行。
    tree_ids = data.tree_ids
    if tree_ids is None:
        tree_ids = [row["树号"] for row in run["result"]["rows"]
                    if row.get("树号") is not None and row.get("副侧记录")]
    try:
        db.execute(insert(reviews).values(
            run_id=run_id, note=data.note, actor=actor, created_at=int(time())
        ))
    except IntegrityError as exc:
        raise HTTPException(409, "该批次已经签核") from exc
    audit.record(db, "review", actor, "run", run_id)
    # 签署与建单同一事务：签署成功即生成整单核查单，供现场点验与写回主账。
    sheet = backfill.create_from_review(db, run_id, tree_ids, actor)
    return get(db, run_id), sheet
