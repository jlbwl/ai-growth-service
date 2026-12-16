from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Generator, Tuple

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
    from app.db.models import Conversation, InboundEvent, Lead, Message, OutboxEvent, PullCursor

    session = dbs.get_session_factory()()
    try:
        for model in (Message, Conversation, Lead, OutboxEvent, PullCursor, InboundEvent):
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


class FakePromo:
    """替代真实 PromoClient：模拟 promo 侧算哈希、并模拟同号唯一键行为。

    growth 不再本地算哈希，哈希必须由"promo"回传——验证的是
    "本地存的是 promo 返回的值"，而不是"增长侧算法对不对"。

    reuse_lead_id=True 模拟线上真实行为：promo 的
    uniq_lead_source_phone_channel_campaign 让同号只保留一行，
    再次提交会回传那一行原有的 leadId（isNewLead=False）。
    """

    def __init__(self) -> None:
        self.calls: list[Dict[str, Any]] = []
        self.hash_by_phone: Dict[str, str] = {}
        # 与 promo 的 uniq_lead_source_phone_channel_campaign 同构：键是 (号, 渠道, 活动)
        self.lead_id_by_key: Dict[tuple[str, str, str], str] = {}
        self.reuse_lead_id = True

    def upsert_lead(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        phone = str(payload["phone"])
        digest = self.hash_by_phone.setdefault(phone, hashlib.sha256(phone.encode()).hexdigest())
        key = (phone, str(payload.get("channel") or ""), str(payload.get("campaignId") or ""))
        known = self.lead_id_by_key.get(key)
        if known and self.reuse_lead_id:
            promo_lead_id, is_new = known, False
        else:
            promo_lead_id, is_new = str(payload["leadId"]), True
            self.lead_id_by_key[key] = promo_lead_id
        return {
            "leadId": promo_lead_id,
            "phoneHash": digest,
            "phoneTail": phone[-4:],
            "matchStatus": "unmatched",
            "leadStatus": "unverified",
            "isNewLead": is_new,
            "phoneEncStored": True,
        }

    def revoke_consent(self, phone_hash: str, reason: str, requested_at: str) -> Dict[str, Any]:
        return {"revoked": True}


class _PromoStub(BaseHTTPRequestHandler):
    """最小 promo 桩：可控状态码与响应延迟（用来造 500 与超时）。"""

    status = 500
    delay = 0.0

    def do_POST(self) -> None:  # noqa: N802  BaseHTTPRequestHandler 的约定命名
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if type(self).delay:
            time.sleep(type(self).delay)
        body = json.dumps({"code": 6500, "message": "stub down", "data": None}).encode()
        try:
            self.send_response(type(self).status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已超时断开，桩继续活着不影响断言
            pass

    def log_message(self, *args: Any) -> None:
        pass


def _start_stub(status: int, delay: float) -> Tuple[str, HTTPServer]:
    stub = type("_Stub", (_PromoStub,), {"status": status, "delay": delay})
    server = HTTPServer(("127.0.0.1", 0), stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}", server


@pytest.fixture()
def fake_promo() -> Generator[FakePromo, None, None]:
    from app.api.leads import get_promo_client
    from app.main import app

    fake = FakePromo()
    app.dependency_overrides[get_promo_client] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_promo_client, None)


@contextlib.contextmanager
def _use_client(client_obj: Any) -> Generator[None, None, None]:
    """把真实 PromoClient 注入到路由（验证真实的错误分类路径，而不是假异常）。"""
    from app.api.leads import get_promo_client
    from app.main import app

    app.dependency_overrides[get_promo_client] = lambda: client_obj
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_promo_client, None)


def _real_client(base_url: str, timeout_ms: int = 300) -> Any:
    from app.services.promo_client import PromoClient

    # max_retries=0：快速失败场景下不必真的等退避，但错误分类逻辑完全一样
    return PromoClient(base_url=base_url, keys={"t-2026a": "secret-a"}, key_id="t-2026a",
                       timeout_ms=timeout_ms, max_retries=0)
