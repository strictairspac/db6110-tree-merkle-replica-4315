"""测试用内存存储：与 SqlBackfillStore 实现同一端口，内置真实线程锁，
用于验证「树号不重叠互不等候、重叠串行」的并发语义。

注意：内存版不模拟数据库事务的整体回滚（测试不注入写中途失败），
但树锁、幂等、状态机、主账与流水的行为与 SQL 版完全一致。
"""

import threading
from contextlib import contextmanager

from src.constants.backfill_state import SheetState
from src.domain import backfill as domain


class MemoryBackfillStore:
    def __init__(self):
        self._guard = threading.RLock()          # 只保护短临界区，不覆盖整段入账
        self._tree_locks: dict[tuple[str, int], threading.Lock] = {}
        self.sheets: dict[int, domain.SheetRecord] = {}
        self.ledger: dict[tuple[str, int], domain.LedgerRecord] = {}
        self.journal: list[domain.JournalEntry] = []
        self.idempotent: dict[str, dict] = {}
        self.audits: list[tuple] = []
        self._clock = iter(range(1_000, 10_000))

    def now(self):
        return next(self._clock)

    @contextmanager
    def transaction(self):
        # 内存版事务边界不持全局锁；并发隔离由每树锁保证。
        yield

    # -- 核查单 -------------------------------------------------------------

    def lock_sheet(self, sheet_id):
        with self._guard:
            sheet = self.sheets.get(sheet_id)
        if sheet is None:
            raise domain.BackfillError(f"核查单 {sheet_id} 不存在")
        return sheet

    def get_sheet(self, sheet_id):
        with self._guard:
            sheet = self.sheets.get(sheet_id)
        if sheet is None:
            raise domain.BackfillError(f"核查单 {sheet_id} 不存在")
        return sheet

    def get_sheet_by_run(self, run_id):
        with self._guard:
            return next((sheet for sheet in self.sheets.values() if sheet.run_id == run_id), None)

    def list_sheets(self, limit=100):
        with self._guard:
            return sorted(self.sheets.values(), key=lambda item: item.id, reverse=True)[:limit]

    def create_sheet(self, area, run_id, lines, actor, now):
        with self._guard:
            sheet_id = (max(self.sheets, default=0) + 1)
            self.sheets[sheet_id] = domain.SheetRecord(
                id=sheet_id, run_id=run_id, area=area, state=SheetState.PENDING,
                created_by=actor, created_at=now, lines=lines,
            )
            return sheet_id

    def mark_verified(self, sheet_id, now):
        with self._guard:
            for line in self.sheets[sheet_id].lines:
                line.verified = True
                line.dirty = False
                line.updated_at = now

    def amend_line(self, sheet_id, tree, changes, now):
        with self._guard:
            line = next(item for item in self.sheets[sheet_id].lines if item.tree == tree)
            for key, value in changes.items():
                setattr(line, key, value)
            line.updated_at = now

    def mark_suspended(self, sheet_id):
        with self._guard:
            self.sheets[sheet_id].suspended = True

    def mark_posted(self, sheet_id, receipt_no, now):
        with self._guard:
            sheet = self.sheets[sheet_id]
            sheet.state = SheetState.POSTED
            sheet.suspended = False
            sheet.receipt_no = receipt_no
            sheet.posted_at = now

    def mark_revoked(self, sheet_id, reason, now):
        with self._guard:
            sheet = self.sheets[sheet_id]
            sheet.state = SheetState.REVOKED
            sheet.revoked_at = now
            sheet.revoke_reason = reason

    # -- 树锁 ---------------------------------------------------------------

    @contextmanager
    def lock_trees(self, area, trees):
        # 每棵 (片区, 树号) 一把独立互斥锁；不重叠的单据拿不同锁，互不等候。
        ordered = sorted(set(trees))
        acquired = []
        for tree in ordered:
            key = (area, tree)
            with self._guard:
                lock = self._tree_locks.setdefault(key, threading.Lock())
            lock.acquire()
            acquired.append(lock)
        try:
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()

    # -- 主账与流水 ---------------------------------------------------------

    def get_ledger(self, area, tree):
        with self._guard:
            return self.ledger.get((area, tree))

    def list_ledger(self, area=None, limit=500):
        with self._guard:
            records = list(self.ledger.values())
        if area:
            records = [record for record in records if record.area == area]
        return sorted(records, key=lambda item: (item.area, item.tree))[:limit]

    def upsert_ledger(self, area, tree, values, now):
        with self._guard:
            self.ledger[(area, tree)] = domain.LedgerRecord(
                area=area, tree=tree, street=values["street"], status=values["status"],
                revision=values["revision"], updated_at=now,
            )

    def get_post_before(self, area, tree, sheet_id):
        """本单入账流水的前像；新增树为 None。"""

        with self._guard:
            for entry in reversed(self.journal):
                if (entry.area == area and entry.tree == tree
                        and entry.sheet_id == sheet_id and entry.action == "post"):
                    return entry.before
            return None

    def restore_ledger(self, area, tree, before_image, now):
        with self._guard:
            if before_image is None:
                self.ledger.pop((area, tree), None)
            else:
                self.ledger[(area, tree)] = domain.LedgerRecord(
                    area=area, tree=tree, street=before_image["street"],
                    status=before_image["status"], revision=before_image["revision"],
                    updated_at=now,
                )

    def append_journal(self, entry):
        with self._guard:
            self.journal.append(entry)

    def list_journal(self, area=None, limit=200):
        with self._guard:
            entries = list(self.journal)
        if area:
            entries = [entry for entry in entries if entry.area == area]
        return [{"area": entry.area, "tree": entry.tree, "sheet_id": entry.sheet_id,
                 "action": entry.action, "before_value": entry.before,
                 "after_value": entry.after, "receipt_no": entry.receipt_no,
                 "created_at": entry.created_at} for entry in reversed(entries[-limit:])]

    def next_receipt_no(self, area, sheet_id):
        # 与 SQL 端口一致：用核查单主键生成全局唯一回执号。
        return f"BL-{area}-{sheet_id:06d}"

    # -- 幂等 ---------------------------------------------------------------

    def find_idempotent(self, key):
        with self._guard:
            entry = self.idempotent.get(key)
            if entry is None:
                return None
            if entry["response"] is None:
                raise domain.BackfillError("同一请求正在入账中")
            return entry["response"]

    def reserve_idempotent(self, key, sheet_id, actor):
        with self._guard:
            if key in self.idempotent:
                raise domain.BackfillError("同一请求正在入账中")
            self.idempotent[key] = {"response": None, "sheet_id": sheet_id}

    def finish_idempotent(self, key, response):
        if key:
            with self._guard:
                self.idempotent[key]["response"] = response

    def audit(self, action, actor, entity, entity_id):
        with self._guard:
            self.audits.append((action, actor, entity, entity_id))
