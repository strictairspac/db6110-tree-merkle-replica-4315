"""端到端 API 测试：用 SQLite 内存库跑通签核建单到整单撤销的完整链路。

验证的业务规则：
* 签核选定副侧记录，同事务生成核查单；
* 点验后改动（哪怕改回原样）整单暂缓，重做点验后可入账；
* 断线重试不重复入账，取回同一回执；
* 撤销只恢复本单写过的树，有树后来被动过则整单不退；
* 运行结果标出待入账/已入账/已撤销，旧单照样查。
"""

import os
import unittest

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("JWT_SECRET", "test-secret-0123456789abcdefghijklmn")
os.environ.setdefault("DEMO_PASSWORD", "Test-Pass-2026")

from fastapi.testclient import TestClient
from sqlalchemy import select

import src.config.resources as resources
from src.config.settings import DEMO_PASSWORD
from src.constants.backfill_state import SheetState
from src.constants.job_state import JobState
from src.main import app
from src.models.backfill import backfill_lines, backfill_sheets, idempotent_posts, ledger_journal, ledger_trees
from src.models.base import metadata
from src.models.cases import cases
from src.models.reviews import reviews
from src.models.runs import runs
from src.models.users import users
from src.utils.passwords import hash_password


# DATABASE_URL 指向内存 SQLite，resources 已自动用 StaticPool，
# 所有服务模块 `from src.config.resources import engine` 共享同一连接。
test_engine = resources.engine


def token(username, role):
    import jwt
    from datetime import datetime, timedelta, timezone
    from src.config.settings import JWT_SECRET

    return "Bearer " + jwt.encode(
        {"sub": username, "role": role,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        JWT_SECRET, algorithm="HS256",
    )


AUTH = {
    "operator": {"Authorization": token("operator", "operator")},
    "reviewer": {"Authorization": token("reviewer", "reviewer")},
    "viewer": {"Authorization": token("viewer", "viewer")},
}


def fixture_payload():
    reference = [
        {"tree": 1, "street": "槐河路", "status": "巡检完成", "revision": 2},
        {"tree": 2, "street": "栖霞巷", "status": "巡检完成", "revision": 2},
        {"tree": 3, "street": "东砖街", "status": "巡检完成", "revision": 2},
    ]
    replica = [
        {"tree": 1, "street": "槐河路", "status": "待扶正", "revision": 1},
        {"tree": 2, "street": "栖霞巷", "status": "待复验", "revision": 2},
        # 树 3 副本缺行（不可补录）
        {"tree": 4, "street": "东砖街", "status": "待修枝", "revision": 1},  # 副本多行
    ]
    return {
        "epoch": "2026-11-24T08:40+08:00",
        "replica_epoch": "2026-11-24T08:40+08:00",
        "reference": reference, "replica": replica,
    }


class BackfillFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 直接在打了 StaticPool 补丁的 engine 上建全部表，绕过应用 lifespan。
        metadata.create_all(test_engine)
        with test_engine.begin() as db:
            for role in ("operator", "reviewer", "viewer"):
                db.execute(users.insert().values(
                    username=role, role=role, password_hash=hash_password(DEMO_PASSWORD)))
        # 不用 with 上下文，避免触发 lifespan 的 setup_schema/seed。
        cls.client = TestClient(app)

    def setUp(self):
        # 每个用例清理业务表（保留账号），按外键依赖顺序删除。
        with test_engine.begin() as db:
            for table in (ledger_journal, idempotent_posts, ledger_trees,
                          backfill_lines, backfill_sheets, reviews, runs, cases):
                db.execute(table.delete())

    def _make_done_run(self, code="ST-XH-1124"):
        from src.domain.scenario import run as run_scenario

        with test_engine.begin() as db:
            db.execute(cases.insert().values(
                code=code, title="点验资料", description="端到端用",
                payload=fixture_payload(), created_by="operator"))
            case_id = db.scalar(select(cases.c.id).order_by(cases.c.id.desc()))
            db.execute(runs.insert().values(
                case_id=case_id, status=JobState.QUEUED, parameter=16,
                actor="operator", created_at=1000))
            run_id = db.scalar(select(runs.c.id).order_by(runs.c.id.desc()))
            result = run_scenario(fixture_payload(), 16, db)
            db.execute(runs.update().where(runs.c.id == run_id).values(
                status=JobState.DONE, result=result, finished_at=2000))
        return run_id

    def _sign(self, run_id, tree_ids=None):
        payload = {"note": "现场补录签核意见"}
        if tree_ids is not None:
            payload["tree_ids"] = tree_ids
        return self.client.post(f"/runs/{run_id}/review", json=payload, headers=AUTH["reviewer"])

    # ------------------------------------------------------------------

    def test_full_flow_post_then_revoke(self):
        run_id = self._make_done_run()
        # 签核选定副侧记录 1、2（树 3 缺行不可选，树 4 也可选）。
        response = self._sign(run_id, [1, 2])
        self.assertEqual(response.status_code, 201, response.text)
        sheet = response.json()["backfill_sheet"]
        sheet_id = sheet["id"]
        self.assertEqual(sheet["state"], "pending")
        self.assertEqual([line["tree"] for line in sheet["lines"]], [1, 2])
        self.assertEqual(sheet["area"], "ST-XH")

        # 未点验入账被拒。
        refused = self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=AUTH["operator"])
        self.assertEqual(refused.status_code, 409)

        # 复核员整单点验。
        verified = self.client.post(f"/backfill/sheets/{sheet_id}/verify", headers=AUTH["reviewer"])
        self.assertTrue(verified.json()["lines"][0]["verified"])

        # 入账，带幂等键。
        headers = {**AUTH["operator"], "Idempotency-Key": "key-post-1"}
        first = self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        receipt = first.json()["receipt_no"]
        self.assertEqual(first.json()["label"], "已入账")

        # 断线重试：同键取回原回执，流水不增加。
        with test_engine.connect() as db:
            journal_count = db.execute(select(ledger_journal)).all()
        second = self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=headers)
        self.assertEqual(second.json()["receipt_no"], receipt)
        with test_engine.connect() as db:
            self.assertEqual(len(db.execute(select(ledger_journal)).all()), len(journal_count))
            ledger_rows = db.execute(select(ledger_trees).where(ledger_trees.c.area == "ST-XH")).mappings().all()
        self.assertEqual({row["tree"] for row in ledger_rows}, {1, 2})

        # 撤销：主账被恢复（两树都是本单新增 -> 删除）。
        revoked = self.client.post(f"/backfill/sheets/{sheet_id}/revoke",
                                   json={"reason": "误录，整单撤销"}, headers=AUTH["operator"])
        self.assertEqual(revoked.json()["label"], "已撤销")
        with test_engine.connect() as db:
            self.assertEqual(db.execute(select(ledger_trees)).all(), [])
            sheet_state = db.scalar(select(backfill_sheets.c.state).where(backfill_sheets.c.id == sheet_id))
        self.assertEqual(sheet_state, SheetState.REVOKED.value)
        # 旧单照样查。
        got = self.client.get(f"/backfill/sheets/{sheet_id}", headers=AUTH["viewer"])
        self.assertEqual(got.json()["state_label"], "已撤销")

    def test_amend_after_verification_suspends_even_when_reverted(self):
        run_id = self._make_done_run()
        sheet_id = self._sign(run_id, [1]).json()["backfill_sheet"]["id"]
        self.client.post(f"/backfill/sheets/{sheet_id}/verify", headers=AUTH["reviewer"])
        original = self.client.get(f"/backfill/sheets/{sheet_id}", headers=AUTH["viewer"]).json()
        original_status = original["lines"][0]["status"]
        # 点验后改动。
        self.client.patch(f"/backfill/sheets/{sheet_id}/lines/1",
                          json={"status": "待修枝"}, headers=AUTH["reviewer"])
        # 再改回原样。
        self.client.patch(f"/backfill/sheets/{sheet_id}/lines/1",
                          json={"status": original_status}, headers=AUTH["reviewer"])
        # 整单暂缓，主账不写。
        posted = self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=AUTH["operator"])
        self.assertEqual(posted.json()["label"], "待入账")
        self.assertTrue(posted.json()["suspended"])
        with test_engine.connect() as db:
            self.assertEqual(db.execute(select(ledger_trees)).all(), [])
        # 重新点验清除脏标记后可入账。
        self.client.post(f"/backfill/sheets/{sheet_id}/verify", headers=AUTH["reviewer"])
        ok = self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=AUTH["operator"])
        self.assertEqual(ok.json()["label"], "已入账")

    def test_revoke_conflict_when_tree_changed_after_posting(self):
        run_id = self._make_done_run()
        sheet_id = self._sign(run_id, [1, 2]).json()["backfill_sheet"]["id"]
        self.client.post(f"/backfill/sheets/{sheet_id}/verify", headers=AUTH["reviewer"])
        self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=AUTH["operator"])
        # 另一张单据/外部把树 1 改动（直接模拟主账被别的单据写入）。
        with test_engine.begin() as db:
            db.execute(ledger_trees.update().where(
                (ledger_trees.c.area == "ST-XH") & (ledger_trees.c.tree == 1)
            ).values(status="待复验", revision=9))
        # 撤销：整单不退。
        conflict = self.client.post(f"/backfill/sheets/{sheet_id}/revoke",
                                    json={"reason": "尝试撤销"}, headers=AUTH["operator"])
        self.assertEqual(conflict.status_code, 409)
        with test_engine.connect() as db:
            self.assertEqual(db.scalar(select(backfill_sheets.c.state).where(
                backfill_sheets.c.id == sheet_id)), SheetState.POSTED.value)
            self.assertIsNotNone(db.execute(select(ledger_trees).where(
                (ledger_trees.c.area == "ST-XH") & (ledger_trees.c.tree == 2))).first())

    def test_run_groups_three_labels_and_keeps_old_sheets(self):
        # 第一张：入账后撤销 -> 已撤销。
        run_a = self._make_done_run(code="ST-XH-1124")
        sheet_a = self._sign(run_a, [4]).json()["backfill_sheet"]["id"]
        self.client.post(f"/backfill/sheets/{sheet_a}/verify", headers=AUTH["reviewer"])
        self.client.post(f"/backfill/sheets/{sheet_a}/post", headers=AUTH["operator"])
        self.client.post(f"/backfill/sheets/{sheet_a}/revoke",
                         json={"reason": "误录整单撤回"}, headers=AUTH["operator"])
        # 第二张：干净已点验 -> 运行时入账。
        run_b = self._make_done_run(code="ST-DC-1124")
        sheet_b = self._sign(run_b, [1]).json()["backfill_sheet"]["id"]
        self.client.post(f"/backfill/sheets/{sheet_b}/verify", headers=AUTH["reviewer"])
        # 第三张：未点验 -> 留在待入账。
        run_c = self._make_done_run(code="ST-XH-1125")
        sheet_c = self._sign(run_c, [2]).json()["backfill_sheet"]["id"]

        outcome = self.client.post("/backfill/run", headers=AUTH["operator"]).json()
        counts = {label: len(rows) for label, rows in outcome["grouped"].items()}
        self.assertEqual(counts["已撤销"], 1)
        self.assertEqual(counts["已入账"], 1)
        self.assertEqual(counts["待入账"], 1)
        # 旧单（已撤销）仍然可查。
        listing = self.client.get("/backfill/sheets", headers=AUTH["viewer"]).json()
        self.assertEqual(len(listing), 3)

    def test_reviewer_cannot_post_and_operator_cannot_verify(self):
        run_id = self._make_done_run()
        sheet_id = self._sign(run_id, [1]).json()["backfill_sheet"]["id"]
        self.assertEqual(
            self.client.post(f"/backfill/sheets/{sheet_id}/post", headers=AUTH["reviewer"]).status_code, 403)
        self.assertEqual(
            self.client.post(f"/backfill/sheets/{sheet_id}/verify", headers=AUTH["operator"]).status_code, 403)

    def test_missing_replica_tree_not_selectable(self):
        run_id = self._make_done_run()
        # 树 3 是副本缺行，签核时选它应被拒。
        response = self._sign(run_id, [3])
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
