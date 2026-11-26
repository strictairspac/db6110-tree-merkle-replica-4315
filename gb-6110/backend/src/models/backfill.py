from sqlalchemy import JSON, BigInteger, Boolean, Column, ForeignKey, Integer, String, Table, UniqueConstraint

from .base import metadata


backfill_sheets = Table(
    "backfill_sheets", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", ForeignKey("runs.id"), nullable=False, unique=True),
    Column("area", String(48), nullable=False, index=True),
    Column("state", String(16), nullable=False, index=True),
    Column("suspended", Boolean, nullable=False, default=False),
    Column("receipt_no", String(48), nullable=True),
    Column("created_by", String(48), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("posted_at", BigInteger, nullable=True),
    Column("revoked_at", BigInteger, nullable=True),
    Column("revoke_reason", String(500), nullable=True),
)


backfill_lines = Table(
    "backfill_lines", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("sheet_id", ForeignKey("backfill_sheets.id"), nullable=False, index=True),
    Column("tree", Integer, nullable=False),
    Column("street", String(32), nullable=False),
    Column("status", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("verified", Boolean, nullable=False, default=False),
    Column("dirty", Boolean, nullable=False, default=False),
    Column("updated_at", BigInteger, nullable=True),
    UniqueConstraint("sheet_id", "tree", name="uq_backfill_line_tree"),
)


# 本片区巡养主账：按 (片区, 树号) 唯一。
ledger_trees = Table(
    "ledger_trees", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("area", String(48), nullable=False, index=True),
    Column("tree", Integer, nullable=False),
    Column("street", String(32), nullable=False),
    Column("status", String(16), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    UniqueConstraint("area", "tree", name="uq_ledger_area_tree"),
)


# 主账流水：入账写前像/后像，撤销同样留痕，主账内容可追溯、可回放。
ledger_journal = Table(
    "ledger_journal", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("area", String(48), nullable=False, index=True),
    Column("tree", Integer, nullable=False, index=True),
    Column("sheet_id", Integer, nullable=False, index=True),
    Column("action", String(16), nullable=False),
    Column("before_value", JSON(none_as_null=True), nullable=True),
    Column("after_value", JSON(none_as_null=True), nullable=True),
    Column("receipt_no", String(48), nullable=True),
    Column("created_at", BigInteger, nullable=False),
)


# 树锁注册表：行锁即树锁，存在即代表这棵树的串行入口。
tree_locks = Table(
    "tree_locks", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("area", String(48), nullable=False),
    Column("tree", Integer, nullable=False),
    UniqueConstraint("area", "tree", name="uq_tree_lock"),
)


# 幂等回执：断线后同键重试，直接取回第一次写账的回执，主账不重复写。
idempotent_posts = Table(
    "idempotent_posts", metadata,
    Column("idempotency_key", String(80), primary_key=True),
    Column("sheet_id", Integer, nullable=False),
    Column("actor", String(48), nullable=False),
    Column("state", String(16), nullable=False),
    Column("response", JSON(none_as_null=True), nullable=True),
    Column("created_at", BigInteger, nullable=False),
)
