"""纯领域规则测试：建单、点验、改动粘滞、整单暂缓、撤销冲突。"""

import unittest

from src.constants.backfill_state import SheetState
from src.domain import backfill as bf


def rows():
    return [
        {"树号": 1234, "副侧记录": "槐河路｜待扶正｜v1",
         "_replica": {"tree": 1234, "street": "槐河路", "status": "待扶正", "revision": 1}},
        {"树号": 1259, "副侧记录": None},  # 副本缺行，不可补录
        {"树号": 1281, "副侧记录": "东砖街｜待修枝｜v1",
         "_replica": {"tree": 1281, "street": "东砖街", "status": "待修枝", "revision": 1}},
    ]


class BuildLinesTest(unittest.TestCase):
    def test_selectable_excludes_missing_replica(self):
        self.assertEqual(bf.selectable_trees(rows()), [1234, 1281])

    def test_build_lines_from_selected_trees(self):
        lines = bf.build_lines(rows(), [1281, 1234])
        self.assertEqual([line.tree for line in lines], [1281, 1234])
        self.assertEqual(lines[0].status, "待修枝")

    def test_unknown_tree_rejected(self):
        with self.assertRaises(bf.UnknownTrees):
            bf.build_lines(rows(), [9999])

    def test_empty_selection_rejected(self):
        with self.assertRaises(bf.UnknownTrees):
            bf.build_lines(rows(), [])

    def test_duplicated_selection_collapsed(self):
        lines = bf.build_lines(rows(), [1234, 1234])
        self.assertEqual([line.tree for line in lines], [1234])


class VerificationAndAmendTest(unittest.TestCase):
    def setUp(self):
        self.lines = bf.build_lines(rows(), [1234, 1281])

    def test_amend_before_verification_is_clean(self):
        dirty = bf.amend_line(self.lines[0], {"status": "待修枝"}, 10)
        self.assertFalse(dirty)
        self.assertFalse(self.lines[0].dirty)

    def test_amend_after_verification_marks_sticky_dirty_even_when_reverted(self):
        bf.mark_verified(self.lines, 20)
        original_status = self.lines[0].status
        bf.amend_line(self.lines[0], {"status": "待修枝"}, 30)
        self.assertTrue(self.lines[0].dirty)
        # 哪怕改回原样，脏标记仍然粘滞。
        bf.amend_line(self.lines[0], {"status": original_status}, 40)
        self.assertTrue(self.lines[0].dirty)

    def test_reverification_clears_dirty(self):
        bf.mark_verified(self.lines, 20)
        bf.amend_line(self.lines[0], {"status": "待修枝"}, 30)
        self.assertTrue(self.lines[0].dirty)
        bf.mark_verified(self.lines, 50)
        self.assertFalse(any(line.dirty for line in self.lines))
        self.assertTrue(all(line.verified for line in self.lines))


class PostGateTest(unittest.TestCase):
    def _sheet(self, state=SheetState.PENDING):
        return bf.SheetRecord(
            id=1, run_id=1, area="ST-XH", state=state, created_by="r", created_at=1,
            lines=bf.build_lines(rows(), [1234, 1281]),
        )

    def test_unverified_sheet_rejected(self):
        with self.assertRaises(bf.LinesNotVerified):
            bf.ensure_postable(self._sheet())

    def test_dirty_sheet_suspended(self):
        sheet = self._sheet()
        bf.mark_verified(sheet.lines, 10)
        bf.amend_line(sheet.lines[0], {"revision": 2}, 20)
        with self.assertRaises(bf.SheetSuspended):
            bf.ensure_postable(sheet)

    def test_clean_verified_sheet_passable(self):
        sheet = self._sheet()
        bf.mark_verified(sheet.lines, 10)
        bf.ensure_postable(sheet)  # 不抛异常即通过

    def test_non_pending_sheet_rejected(self):
        with self.assertRaises(bf.SheetNotPending):
            bf.ensure_postable(self._sheet(state=SheetState.POSTED))


class RevocationTest(unittest.TestCase):
    def setUp(self):
        self.sheet = bf.SheetRecord(
            id=7, run_id=1, area="ST-XH", state=SheetState.POSTED, created_by="o",
            created_at=1, receipt_no="BL-ST-XH-0000007", posted_at=20,
            lines=bf.build_lines(rows(), [1234, 1281]),
        )

    def _ledger(self, *, mutate=False, remove=False):
        ledger = {}
        for line in self.sheet.lines:
            ledger[("ST-XH", line.tree)] = bf.LedgerRecord(
                area="ST-XH", tree=line.tree, street=line.street, status=line.status,
                revision=line.revision, updated_at=20,
            )
        if mutate:
            target = ledger[("ST-XH", 1234)]
            ledger[("ST-XH", 1234)] = bf.LedgerRecord(
                target.area, target.tree, target.street, "待复验", target.revision, 99,
            )
        if remove:
            ledger.pop(("ST-XH", 1281))
        return ledger

    def test_revocable_when_ledger_untouched(self):
        bf.ensure_revocable(self.sheet, self._ledger())  # 不抛异常

    def test_conflict_when_another_sheet_changed_a_tree(self):
        with self.assertRaises(bf.RevocationConflict) as ctx:
            bf.ensure_revocable(self.sheet, self._ledger(mutate=True))
        self.assertEqual(ctx.exception.args[0], "树号 [1234] 在入账后又被改动，整单不退")

    def test_conflict_when_tree_disappeared(self):
        with self.assertRaises(bf.RevocationConflict):
            bf.ensure_revocable(self.sheet, self._ledger(remove=True))

    def test_only_posted_sheet_revocable(self):
        self.sheet.state = SheetState.PENDING
        with self.assertRaises(bf.SheetNotPosted):
            bf.ensure_revocable(self.sheet, self._ledger())

    def test_result_labels(self):
        self.assertEqual(bf.result_label(SheetState.PENDING), "待入账")
        self.assertEqual(bf.result_label(SheetState.POSTED), "已入账")
        self.assertEqual(bf.result_label(SheetState.REVOKED), "已撤销")


if __name__ == "__main__":
    unittest.main()
