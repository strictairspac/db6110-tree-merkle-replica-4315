from redis import Redis
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from .settings import DATABASE_URL, REDIS_URL

# 内存 SQLite（仅测试用）需要静态连接池，让多连接共享同一份库；
# 生产的 MySQL/PostgreSQL 走默认连接池。
if DATABASE_URL.startswith("sqlite") and ":memory:" in DATABASE_URL:
    engine = create_engine(
        DATABASE_URL, connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
cache = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=3)
