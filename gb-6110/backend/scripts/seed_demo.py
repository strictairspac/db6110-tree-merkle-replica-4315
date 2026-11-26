import json

from sqlalchemy import func, insert, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert

from migrations.v001_workbench import upgrade as upgrade_v1
from migrations.v002_backfill import upgrade as upgrade_v2
from src.config.resources import engine
from src.config.settings import DEMO_PASSWORD
from src.constants.roles import Role
from src.domain.scenario import FIXTURES
from src.models.backfill import ledger_trees
from src.models.cases import cases
from src.models.users import users
from src.utils.passwords import hash_password


def insert_ignore(db, table, key, values):
    """存在即跳过的幂等插入，覆盖 MySQL/PostgreSQL/SQLite（本地测试）三方言。"""

    dialect = db.dialect.name
    if dialect == "postgresql":
        stmt = pg_insert(table).values(**values).on_conflict_do_nothing(index_elements=[key])
    elif dialect == "mysql":
        stmt = mysql_insert(table).values(**values).on_duplicate_key_update(**{key: table.c[key]})
    else:  # SQLite
        stmt = insert(table).prefix_with("OR IGNORE").values(**values)
    db.execute(stmt)


# 向后兼容旧名称。
insert_new = insert_ignore


def setup_schema():
    with engine.begin() as db:
        upgrade_v1(db)
        upgrade_v2(db)


def _area_code(code):
    return code.rsplit("-", 1)[0]


def seed_ledger(db, now):
    """用演示资料的主侧快照作为各片区巡养主账的初始账（已存在的树不覆盖）。"""

    for fixture in FIXTURES:
        area = _area_code(fixture["code"])
        for row in fixture["payload"]["reference"]:
            insert_ignore(db, ledger_trees, ["area", "tree"], {
                "area": area, "tree": row["tree"], "street": row["street"],
                "status": row["status"], "revision": row["revision"], "updated_at": now,
            })


def seed():
    with engine.begin() as db:
        existing = set(db.execute(select(users.c.username)).scalars())
        for role in Role:
            if role.value not in existing:
                insert_ignore(db, users, "username", {
                    "username": role.value, "role": role.value, "password_hash": hash_password(DEMO_PASSWORD),
                })
        for fixture in FIXTURES:
            insert_ignore(db, cases, "code", {**fixture, "created_by": "seed"})
        seed_ledger(db, 1_763_000_000)
        return {table.name: db.scalar(select(func.count()).select_from(table))
                for table in (users, cases, ledger_trees)}


if __name__ == "__main__":
    setup_schema()
    print(json.dumps(seed(), sort_keys=True))
