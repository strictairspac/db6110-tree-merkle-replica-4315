"""入账编排测试：并发树锁、幂等重试、整单暂缓、整单撤销与运行结果归类。"""

import threading
import unittest

from src.constants.backfill_state import SheetState
from src.domain import backfill as bf
from src.domain.posting import PostingService
from tests.memory_store import MemoryBackfillStore


def make_sheet(store, run_id, trees, area="ST-XH"):
    lines = [bf.LineRecord(tree=tree, street="槐河路", status="巡检完成", revision=1) for tree in trees]
    return store.create_sheet(area, run_id, lines, "reviewer", store.now())


def verify_all(store, sheet_id):
    store.mark_verified(sheet_id, store.now())


class PostingTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryBackfillStore()
        self.service = PostingService(self.store, clock=self.store.now)

    def test_post_writes_whole_sheet_and_returns_receipt(self):
        sheet_id = make_sheet(self.store, 1, [101, 102])
        verify_all(self.store, sheet_id)
        view = self.service.post(sheet_id, "operator")
        self.assertEqual(view["label"], "已入账")
        self.assertIsNotNone(view["receipt_no"])
        self.assertEqual(view["posted_trees"], [101, 102])
        self.assertEqual(self.store.sheets[sheet_id].state, SheetState.POSTED)
        # 主账与流水都留下了整单痕迹。
        self.assertEqual(len(self.store.ledger), 2)
        self.assertEqual([entry.action for entry in self.store.journal], ["post", "post"])

    def test_suspended_sheet_posts_nothing_and_keeps_pending(self):
        sheet_id = make_sheet(self.store, 1, [101, 102])
        verify_all(self.store, sheet_id)
        # 点验后改动（哪怕改回原样）-> 整单暂缓。
        bf.amend_line(self.store.sheets[sheet_id].lines[0], {"revision": 1}, self.store.now())
        view = self.service.post(sheet_id, "operator")
        self.assertTrue(view["suspended"])
        self.assertEqual(view["label"], "待入账")
        self.assertEqual(view["receipt_no"], None)
        self.assertEqual(self.store.ledger, {})
        self.assertEqual(self.store.journal, [])
        self.assertTrue(self.store.sheets[sheet_id].suspended)

    def test_unverified_sheet_refused(self):
        sheet_id = make_sheet(self.store, 1, [101])
        with self.assertRaises(bf.LinesNotVerified):
            self.service.post(sheet_id, "operator")
        self.assertEqual(self.store.ledger, {})

    def test_idempotent_retry_returns_same_receipt_and_writes_once(self):
        sheet_id = make_sheet(self.store, 1, [101, 102])
        verify_all(self.store, sheet_id)
        first = self.service.post(sheet_id, "operator", idempotency_key="key-1")
        # 模拟断线后重试：同一幂等键直接取回原回执。
        second = self.service.post(sheet_id, "operator", idempotency_key="key-1")
        self.assertEqual(first["receipt_no"], second["receipt_no"])
        self.assertEqual(len(self.store.journal), 2, "主账只允许写一次")
        self.assertEqual(len(self.store.idempotent), 1)

    def test_revoke_restores_only_this_sheets_trees(self):
        # 第一张单写入 101、102。
        first_id = make_sheet(self.store, 1, [101, 102])
        verify_all(self.store, first_id)
        self.service.post(first_id, "operator")
        # 第二张单写入 103，并修改 101（别的单据事后动过的树）。
        second_id = make_sheet(self.store, 2, [103])
        verify_all(self.store, second_id)
        self.service.post(second_id, "operator")
        self.store.upsert_ledger("ST-XH", 101,
                                 {"tree": 101, "street": "槐河路", "status": "待复验", "revision": 9},
                                 self.store.now())
        # 第一张单撤销：101 被动过 -> 整单不退。
        with self.assertRaises(bf.RevocationConflict):
            self.service.revoke(first_id, "operator", "误录撤销")
        self.assertEqual(self.store.sheets[first_id].state, SheetState.POSTED)
        # 第二张单的树都没被动过，整单撤销，新增树从主账移除。
        view = self.service.revoke(second_id, "operator", "误录撤销")
        self.assertEqual(view["label"], "已撤销")
        self.assertIsNone(self.store.get_ledger("ST-XH", 103))
        self.assertIsNotNone(self.store.get_ledger("ST-XH", 101))
        self.assertTrue(any(entry.action == "revoke" for entry in self.store.journal))

    def test_revoke_restores_before_image_for_existing_tree(self):
        # 主账先有一棵旧树，入账覆盖后撤销应恢复前像。
        self.store.upsert_ledger("ST-XH", 201,
                                 {"tree": 201, "street": "栖霞巷", "status": "巡检完成", "revision": 1},
                                 self.store.now())
        sheet_id = make_sheet(self.store, 3, [201])
        verify_all(self.store, sheet_id)
        self.service.post(sheet_id, "operator")
        self.assertEqual(self.store.get_ledger("ST-XH", 201).revision, 1)
        self.service.revoke(sheet_id, "operator", "恢复")
        restored = self.store.get_ledger("ST-XH", 201)
        self.assertEqual(restored.street, "栖霞巷")


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryBackfillStore()
        self.service = PostingService(self.store, clock=self.store.now)
        self.barrier = threading.Barrier(2)

    def _ready_sheet(self, run_id, trees):
        sheet_id = make_sheet(self.store, run_id, trees)
        verify_all(self.store, sheet_id)
        return sheet_id

    def test_disjoint_trees_do_not_wait_on_each_other(self):
        first = self._ready_sheet(1, [301, 302])
        second = self._ready_sheet(2, [401, 402])
        order = []

        def worker(sheet_id, label):
            # 两个线程同时到达，再一起申请各自不重叠的树锁。
            self.barrier.wait()
            self.service.post(sheet_id, "operator")
            order.append(label)

        t1 = threading.Thread(target=worker, args=(first, "A"))
        t2 = threading.Thread(target=worker, args=(second, "B"))
        t1.start(); t2.start(); t1.join(timeout=5); t2.join(timeout=5)
        self.assertFalse(t1.is_alive() or t2.is_alive(), "不重叠单据不应互锁")
        self.assertEqual(len(order), 2)
        self.assertEqual(len(self.store.ledger), 4)
        self.assertEqual({sheet.state for sheet in self.store.sheets.values()}, {SheetState.POSTED})

    def test_overlapping_trees_serialize_and_both_post(self):
        first = self._ready_sheet(1, [501, 502])
        second = self._ready_sheet(2, [502, 503])
        done = []

        def worker(sheet_id):
            self.barrier.wait()
            self.service.post(sheet_id, "operator")
            done.append(sheet_id)

        t1 = threading.Thread(target=worker, args=(first,))
        t2 = threading.Thread(target=worker, args=(second,))
        t1.start(); t2.start(); t1.join(timeout=5); t2.join(timeout=5)
        self.assertEqual(sorted(done), [first, second])
        # 重叠树 502 被串行写两次，最终主账仍一致，没有丢写。
        self.assertEqual(len(self.store.ledger), 3)
        self.assertEqual(self.store.get_ledger("ST-XH", 502).tree, 502)


class AutoRunTest(unittest.TestCase):
    def test_run_groups_results_by_three_labels(self):
        store = MemoryBackfillStore()
        service = PostingService(store, clock=store.now)
        clean = make_sheet(store, 1, [601])
        verify_all(store, clean)
        dirty_sheet = make_sheet(store, 2, [602])
        verify_all(store, dirty_sheet)
        bf.amend_line(store.sheets[dirty_sheet].lines[0], {"revision": 2}, store.now())
        posted = make_sheet(store, 3, [603])
        verify_all(store, posted)
        service.post(posted, "operator")

        results = service.auto_post([clean, dirty_sheet, posted], "operator")
        labels = {result["sheet_id"]: result["label"] for result in results}
        self.assertEqual(labels[clean], "已入账")
        self.assertEqual(labels[dirty_sheet], "待入账")
        self.assertTrue(results[1]["suspended"], "点验后改动的单整单暂缓、留在待入账")
        # 已入账单不重复写，直接归入已入账，且没有错误。
        self.assertEqual(labels[posted], "已入账")
        self.assertIsNone(results[2].get("error"))
        # 已入账只写过一次主账；auto_post 仅给 clean 单新增一条入账流水。
        self.assertEqual(len(store.journal), 2)
        self.assertEqual(sorted(entry.tree for entry in store.journal), [601, 603])


if __name__ == "__main__":
    unittest.main()
