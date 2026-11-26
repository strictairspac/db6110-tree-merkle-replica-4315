from redis.exceptions import RedisError
from src.config.resources import cache, engine
from src.services import backfill, cases, runs, reviews


def new_case(data, user):
    with engine.begin() as db:
        return cases.create(db, data, user["username"])


def new_run(case_id, data, user):
    with engine.begin() as db:
        run = runs.enqueue(db, case_id, data.parameter, user["username"])
    try:
        cache.lpush("workbench:wake", str(run["id"]))
        cache.ltrim("workbench:wake", 0, 99)
    except RedisError:
        # The database holds the durable queue. The worker also polls it.
        pass
    return run


def new_review(run_id, data, user):
    with engine.begin() as db:
        review, sheet = reviews.sign(db, run_id, data, user["username"])
    return {"review": review, "backfill_sheet": sheet}


def new_backfill_verify(sheet_id, user):
    with engine.begin() as db:
        return backfill.verify(db, sheet_id, user["username"])


def new_backfill_amend(sheet_id, tree, data, user):
    with engine.begin() as db:
        return backfill.amend(db, sheet_id, tree, data.model_dump(exclude_none=True), user["username"])


def new_backfill_post(sheet_id, idempotency_key, user):
    with engine.begin() as db:
        return backfill.post_sheet(db, sheet_id, user["username"], idempotency_key)


def new_backfill_revoke(sheet_id, data, user):
    with engine.begin() as db:
        return backfill.revoke_sheet(db, sheet_id, data.reason, user["username"])


def new_backfill_run(user):
    with engine.begin() as db:
        return backfill.run_pending(db, user["username"])
