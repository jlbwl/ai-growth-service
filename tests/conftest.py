from __future__ import annotations

import os
import pathlib
from typing import Generator

import pytest

# 必须在导入 app 之前把环境定死：Settings 有 lru_cache
os.environ["APP_ENV"] = "test"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ["GROWTH_DB_URL"] = "sqlite+pysqlite:///./test_growth.sqlite3"
# 本系统不持有手机号哈希密钥：确保外部 shell 里即便有也不生效
os.environ.pop("PHONE_HASH_KEY", None)
os.environ.pop("PHONE_HASH_KEY_ID", None)
os.environ["PROMO_INTERNAL_KEYS"] = '{"test-2026a":"secret-a"}'
os.environ["PROMO_INTERNAL_KEY_ID"] = "test-2026a"
os.environ["PROMO_BASE_URL"] = "http://127.0.0.1:9"
os.environ["WECOM_MODE"] = "none"
os.environ["WECOM_TOKEN"] = ""
os.environ["WECOM_AES_KEY"] = ""
os.environ["PUBLIC_BASE_PATH"] = ""

from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.db import session as dbs  # noqa: E402
from app.db.models import Base  # noqa: E402

DB_FILE = pathlib.Path("test_growth.sqlite3")


@pytest.fixture(scope="session", autouse=True)
def _prepare_db() -> Generator[None, None, None]:
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbs.reset_engine_for_tests(os.environ["GROWTH_DB_URL"])
    Base.metadata.create_all(dbs.get_engine())
    yield
    if DB_FILE.exists():
        DB_FILE.unlink()


@pytest.fixture(autouse=True)
def _clean_tables(_prepare_db: None) -> Generator[None, None, None]:
    from app.db.models import Conversation, Lead, Message, OutboxEvent, PullCursor

    session = dbs.get_session_factory()()
    try:
        for model in (Message, Conversation, Lead, OutboxEvent, PullCursor):
            session.query(model).delete()
        session.commit()
    finally:
        session.close()
    yield


@pytest.fixture()
def db_session():
    session = dbs.get_session_factory()()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
