"""入账编排：把核查单整单写回片区巡养主账。

设计要点（对应现场补录规则）：

* 两张单同时写入、树号不重叠时互不等候——按 (片区, 树号) 申请细粒度树锁，
  重叠树号才串行；
* 整单原子：单内任一行写失败，本单全部不生效；
* 断线重试不重复入账：同一幂等键第二次提交直接取回原回执，主账只写一次；
* 撤销只恢复本单写过的树，有树事后被别的单据动过则整单不退。

store 以鸭子类型注入，生产用 SQLAlchemy 实现，测试用内存实现，规则代码只写一遍。
"""

from src.constants.backfill_state import SheetState
from src.domain import backfill as domain


class PostingService:
    def __init__(self, store, clock):
        self.store = store
        self.clock = clock

    # -- 入账 ---------------------------------------------------------------

    def post(self, sheet_id, actor, idempotency_key=None):
        """把一张核查单整单写回本片区主账，返回收据视图。"""

        store = self.store
        # 1. 幂等：断线重试用同一个键，直接取回原回执，不再写账。
        if idempotency_key:
            existing = store.find_idempotent(idempotency_key)
            if existing is not None:
                return existing
            store.reserve_idempotent(idempotency_key, sheet_id, actor)

        with store.transaction():
            sheet = store.lock_sheet(sheet_id)
            try:
                domain.ensure_postable(sheet)
            except domain.SheetSuspended:
                # 暂缓也是一种运行结果：整单不入账，保留待入账状态并打上暂缓标记。
                store.mark_suspended(sheet_id)
                view = self._view(store.get_sheet(sheet_id), posted_trees=[])
                if idempotency_key:
                    store.finish_idempotent(idempotency_key, view)
                return view

            trees = [line.tree for line in sheet.lines]
            # 2. 按 (片区, 树号) 排序后逐树上锁：不重叠的单据不会争用同一把锁。
            with store.lock_trees(sheet.area, trees):
                before_images = {}
                for line in sheet.lines:
                    before_images[line.tree] = store.get_ledger(sheet.area, line.tree)
                # 3. 整单写回：先全部通过校验再统一落库，任一行失败整体回滚。
                # 回执号用核查单自身的全局唯一主键，杜绝并发重号。
                receipt_no = store.next_receipt_no(sheet.area, sheet.id)
                now = self.clock()
                for line in sheet.lines:
                    before = before_images[line.tree]
                    store.upsert_ledger(
                        sheet.area, line.tree,
                        {"tree": line.tree, "street": line.street,
                         "status": line.status, "revision": line.revision},
                        now,
                    )
                    store.append_journal(domain.JournalEntry(
                        area=sheet.area, tree=line.tree, sheet_id=sheet.id, action="post",
                        before=before.business() if before else None,
                        after=line.business(), receipt_no=receipt_no, created_at=now,
                    ))
                store.mark_posted(sheet_id, receipt_no, now)
                view = self._view(store.get_sheet(sheet_id), posted_trees=trees, receipt_no=receipt_no)
            if idempotency_key:
                store.finish_idempotent(idempotency_key, view)
            store.audit("post_backfill", actor, "backfill_sheet", sheet_id)
            return view

    # -- 撤销 ---------------------------------------------------------------

    def revoke(self, sheet_id, actor, reason):
        store = self.store
        with store.transaction():
            sheet = store.lock_sheet(sheet_id)
            current = {(sheet.area, line.tree): store.get_ledger(sheet.area, line.tree)
                       for line in sheet.lines}
            # 有树事后被别的单据动过：整单不退，主账保持现状。
            domain.ensure_revocable(sheet, current)
            now = self.clock()
            for line in sheet.lines:
                # 恢复到本单「入账前」的前像；前像为 None 表示该树由本单新增，直接删除。
                before_image = store.get_post_before(sheet.area, line.tree, sheet_id)
                store.restore_ledger(sheet.area, line.tree, before_image, now)
                store.append_journal(domain.JournalEntry(
                    area=sheet.area, tree=line.tree, sheet_id=sheet.id, action="revoke",
                    before=current[(sheet.area, line.tree)].business(),
                    after=before_image, receipt_no=sheet.receipt_no, created_at=now,
                ))
            store.mark_revoked(sheet_id, reason, now)
            view = self._view(store.get_sheet(sheet_id))
            store.audit("revoke_backfill", actor, "backfill_sheet", sheet_id)
            return view

    # -- 批量运行结果 -------------------------------------------------------

    def auto_post(self, sheet_ids, actor):
        """逐单运行并按待入账/已入账/已撤销归类，任一单失败不影响其他单。

        待入账单尝试写回（暂缓或未点验则留在待入账）；已入账、已撤销单不重复写，
        直接按当前状态归类，保证三类运行结果都能标出。
        """

        results = []
        for sheet_id in sheet_ids:
            sheet = self.store.get_sheet(sheet_id)
            error = None
            if sheet.state == SheetState.PENDING:
                try:
                    results.append(self.post(sheet_id, actor))
                    continue
                except domain.BackfillError as exc:
                    error = str(exc)
                    sheet = self.store.get_sheet(sheet_id)
            results.append({
                "sheet_id": sheet_id,
                "state": sheet.state.value,
                "label": domain.result_label(sheet.state),
                "suspended": sheet.suspended,
                "receipt_no": sheet.receipt_no,
                "posted_trees": [],
                "error": error,
            })
        return results

    # -- 视图 ---------------------------------------------------------------

    @staticmethod
    def _view(sheet, posted_trees=None, receipt_no=None):
        return {
            "sheet_id": sheet.id,
            "state": sheet.state.value,
            "label": domain.result_label(sheet.state),
            "suspended": sheet.suspended,
            "receipt_no": receipt_no or sheet.receipt_no,
            "posted_trees": posted_trees if posted_trees is not None else [],
        }
