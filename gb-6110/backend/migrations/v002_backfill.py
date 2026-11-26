"""现场补录模块：核查单、明细、片区主账、主账流水、树锁、幂等回执。"""

from src.models import backfill  # noqa: F401  注册表定义到 metadata。
from src.models.base import metadata


def upgrade(connection):
    # 新表均为追加式，declarative create_all 只创建缺失的表，不动既有表。
    metadata.create_all(connection)
