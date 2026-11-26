"""核查单入账的 SQLAlchemy 存储适配器。

生产用 MySQL：树锁依赖 ``SELECT ... FOR UPDATE`` 行锁；测试用 SQLite 时该子句被
静默忽略，由内存适配器覆盖并发语义测试。
"""

from contextlib import contextmanager

from sqlalchemy import and_, delete, insert, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from src.constants.backfill_state import SheetState
from src.domain import backfill as domain
from src.models.audit import audit
from src.models.backfill import (
    backfill_lines,
    backfill_sheets,
    idempotent_posts,
    ledger_journal,
    ledger_trees,
    tree_locks,
)
from src.services.audit import record


class IdempotencyInFlight(domain.BackfillError):
    """同一幂等键的另一请求仍在写入中。"""


def _to_sheet(row, line_rows):
    return domain.SheetRecord(
        id=row["id"], run_id=row["run_id"], area=row["area"],
        state=SheetState(row["state"]), created_by=row["created_by"],
        created_at=row["created_at"],
        lines=[domain.LineRecord(
            tree=line["tree"], street=line["street"], status=line["status"],
            revision=line["revision"], verified=bool(line["verified"]),
            dirty=bool(line["dirty"]), updated_at=line["updated_at"],
        ) for line in line_rows],
        suspended=bool(row["suspended"]), receipt_no=row["receipt_no"],
        posted_at=row["posted_at"], revoked_at=row["revoked_at"],
        revoke_reason=row["revoke_reason"],
    )


def _to_ledger(row):
    return domain.LedgerRecord(
        area=row["area"], tree=row["tree"], street=row["street"],
        status=row["status"], revision=row["revision"], updated_at=row["updated_at"],
    )


class SqlBackfillStore:
    def __init__(self, db):
        self.db = db

    # -- 事务（外层连接已开事务，这里做可重入空操作） ----------------------

    @contextmanager
    def transaction(self):
        yield self.db

    # -- 核查单 -------------------------------------------------------------

    def lock_sheet(self, sheet_id):
        row = self.db.execute(
            select(backfill_sheets).where(backfill_sheets.c.id == sheet_id).with_for_update()
        ).mappings().first()
        if row is None:
            raise domain.BackfillError(f"核查单 {sheet_id} 不存在")
        return self._load_sheet(row)

    def get_sheet(self, sheet_id):
        row = self.db.execute(
            select(backfill_sheets).where(backfill_sheets.c.id == sheet_id)
        ).mappings().first()
        if row is None:
            raise domain.BackfillError(f"核查单 {sheet_id} 不存在")
        return self._load_sheet(row)

    def get_sheet_by_run(self, run_id):
        row = self.db.execute(
            select(backfill_sheets).where(backfill_sheets.c.run_id == run_id)
        ).mappings().first()
        return self._load_sheet(row) if row else None

    def list_sheets(self, limit=100):
        rows = self.db.execute(
            select(backfill_sheets).order_by(backfill_sheets.c.id.desc()).limit(limit)
        ).mappings().all()
        return [self._load_sheet(row) for row in rows]

    def _load_sheet(self, row):
        line_rows = self.db.execute(
            select(backfill_lines).where(backfill_lines.c.sheet_id == row["id"])
            .order_by(backfill_lines.c.tree)
        ).mappings().all()
        return _to_sheet(row, line_rows)

    def create_sheet(self, area, run_id, lines, actor, now):
        result = self.db.execute(insert(backfill_sheets).values(
            run_id=run_id, area=area, state=SheetState.PENDING.value, suspended=False,
            created_by=actor, created_at=now,
        ))
        sheet_id = result.inserted_primary_key[0]
        for line in lines:
            self.db.execute(insert(backfill_lines).values(
                sheet_id=sheet_id, tree=line.tree, street=line.street,
                status=line.status, revision=line.revision,
                verified=False, dirty=False, updated_at=None,
            ))
        return sheet_id

    def mark_verified(self, sheet_id, now):
        self.db.execute(update(backfill_lines).where(
            backfill_lines.c.sheet_id == sheet_id
        ).values(verified=True, dirty=False, updated_at=now))

    def amend_line(self, sheet_id, tree, changes, now):
        values = {**changes, "updated_at": now}
        self.db.execute(update(backfill_lines).where(and_(
            backfill_lines.c.sheet_id == sheet_id, backfill_lines.c.tree == tree
        )).values(**values))

    def mark_suspended(self, sheet_id):
        self.db.execute(update(backfill_sheets).where(
            backfill_sheets.c.id == sheet_id
        ).values(suspended=True))

    def mark_posted(self, sheet_id, receipt_no, now):
        self.db.execute(update(backfill_sheets).where(
            backfill_sheets.c.id == sheet_id
        ).values(state=SheetState.POSTED.value, suspended=False,
                 receipt_no=receipt_no, posted_at=now))

    def mark_revoked(self, sheet_id, reason, now):
        self.db.execute(update(backfill_sheets).where(
            backfill_sheets.c.id == sheet_id
        ).values(state=SheetState.REVOKED.value, revoked_at=now, revoke_reason=reason))

    # -- 树锁：行锁即树锁，按树号排序申请避免死锁 --------------------------

    @contextmanager
    def lock_trees(self, area, trees):
        ordered = sorted(set(trees))
        for tree in ordered:
            self._ensure_lock_row(area, tree)
        # 一次性对所有锁行加行锁；不重叠的单据命中不同行，互不等候。
        self.db.execute(
            select(tree_locks.c.id).where(and_(
                tree_locks.c.area == area, tree_locks.c.tree.in_(ordered)
            )).with_for_update()
        ).all()
        yield

    def _ensure_lock_row(self, area, tree):
        # 方言级「冲突即忽略」：锁行已存在时不报错，也不破坏外层事务。
        values = {"area": area, "tree": tree}
        if self.db.dialect.name == "mysql":
            stmt = mysql_insert(tree_locks).values(**values).on_duplicate_key_update(
                **{"area": tree_locks.c.area}
            )
        elif self.db.dialect.name == "postgresql":
            stmt = pg_insert(tree_locks).values(**values).on_conflict_do_nothing(
                index_elements=["area", "tree"]
            )
        else:  # SQLite 测试库
            stmt = insert(tree_locks).prefix_with("OR IGNORE").values(**values)
        self.db.execute(stmt)

    # -- 主账与流水 ---------------------------------------------------------

    def get_ledger(self, area, tree):
        row = self.db.execute(select(ledger_trees).where(and_(
            ledger_trees.c.area == area, ledger_trees.c.tree == tree
        ))).mappings().first()
        return _to_ledger(row) if row else None

    def list_ledger(self, area, limit=500):
        query = select(ledger_trees)
        if area:
            query = query.where(ledger_trees.c.area == area)
        rows = self.db.execute(
            query.order_by(ledger_trees.c.area, ledger_trees.c.tree).limit(limit)
        ).mappings().all()
        return [_to_ledger(row) for row in rows]

    def upsert_ledger(self, area, tree, values, now):
        existing = self.db.execute(select(ledger_trees.c.id).where(and_(
            ledger_trees.c.area == area, ledger_trees.c.tree == tree
        ))).scalar()
        if existing is None:
            self.db.execute(insert(ledger_trees).values(
                area=area, tree=tree, street=values["street"], status=values["status"],
                revision=values["revision"], updated_at=now,
            ))
        else:
            self.db.execute(update(ledger_trees).where(and_(
                ledger_trees.c.area == area, ledger_trees.c.tree == tree
            )).values(street=values["street"], status=values["status"],
                      revision=values["revision"], updated_at=now))

    def get_post_before(self, area, tree, sheet_id):
        """取本单入账时记录的前像（撤销恢复的目标）；新增树前像为 None。"""

        row = self.db.execute(select(ledger_journal.c.before_value).where(and_(
            ledger_journal.c.area == area,
            ledger_journal.c.tree == tree,
            ledger_journal.c.sheet_id == sheet_id,
            ledger_journal.c.action == "post",
        )).order_by(ledger_journal.c.id.desc())).scalar()
        return row

    def restore_ledger(self, area, tree, before_image, now):
        # 撤销只恢复本单写过的树；前像为 None 说明是本单新增，删除即可。
        if before_image is None:
            self.db.execute(delete(ledger_trees).where(and_(
                ledger_trees.c.area == area, ledger_trees.c.tree == tree
            )))
        else:
            self.db.execute(update(ledger_trees).where(and_(
                ledger_trees.c.area == area, ledger_trees.c.tree == tree
            )).values(street=before_image["street"], status=before_image["status"],
                      revision=before_image["revision"], updated_at=now))

    def append_journal(self, entry: domain.JournalEntry):
        self.db.execute(insert(ledger_journal).values(
            area=entry.area, tree=entry.tree, sheet_id=entry.sheet_id, action=entry.action,
            before_value=entry.before, after_value=entry.after,
            receipt_no=entry.receipt_no, created_at=entry.created_at,
        ))

    def list_journal(self, area=None, limit=200):
        query = select(ledger_journal)
        if area:
            query = query.where(ledger_journal.c.area == area)
        return [dict(row) for row in self.db.execute(
            query.order_by(ledger_journal.c.id.desc()).limit(limit)
        ).mappings().all()]

    def next_receipt_no(self, area, sheet_id):
        # 回执号用核查单全局唯一主键，天然无并发重号。
        return f"BL-{area}-{sheet_id:06d}"

    # -- 幂等回执 -----------------------------------------------------------

    def find_idempotent(self, key):
        row = self.db.execute(select(idempotent_posts).where(
            idempotent_posts.c.idempotency_key == key
        )).mappings().first()
        if row is None:
            return None
        if row["response"] is None:
            raise IdempotencyInFlight("同一请求正在入账中，请稍后取回回执")
        return dict(row["response"])

    def reserve_idempotent(self, key, sheet_id, actor):
        now = self._now()
        try:
            self.db.execute(insert(idempotent_posts).values(
                idempotency_key=key, sheet_id=sheet_id, actor=actor,
                state=SheetState.PENDING.value, response=None, created_at=now,
            ))
        except IntegrityError as exc:
            raise IdempotencyInFlight("同一请求正在入账中，请稍后取回回执") from exc

    def finish_idempotent(self, key, response):
        if not key:
            return
        self.db.execute(update(idempotent_posts).where(
            idempotent_posts.c.idempotency_key == key
        ).values(state=response["state"], response=response))

    # -- 审计 ---------------------------------------------------------------

    def audit(self, action, actor, entity, entity_id):
        record(self.db, action, actor, entity, entity_id)

    @staticmethod
    def _now():
        from time import time
        return int(time())
