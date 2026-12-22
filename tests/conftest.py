from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import tempfile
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
# 入站（promo → growth）密钥：与出站分开，测试里固定一份
os.environ["GROWTH_INTERNAL_KEYS"] = '{"promo-test":"promo-secret"}'
os.environ["GROWTH_INTERNAL_KEY_ID"] = "promo-test"
os.environ["GROWTH_INTERNAL_API_ENABLED"] = "true"
os.environ["WECOM_MODE"] = "none"
os.environ["WECOM_TOKEN"] = ""
os.environ["WECOM_AES_KEY"] = ""
# 客服账号角色映射：测试必须确定性，不能被本机 .env 里的真实 kfid 影响。
# 默认留空（用例各自用 WECOM_KF_OPEN_KFID* 或 kf_role_map fixture 指定）。
os.environ["WECOM_KF_ROLE_MAP"] = ""
os.environ["PUBLIC_BASE_PATH"] = ""
# 答疑默认走演示模式：测试必须确定性，不能被开发者本地 .env 里的真实密钥影响
os.environ["LLM_ENABLED"] = "false"
os.environ["DASHSCOPE_API_KEY"] = ""
os.environ["LLM_MODEL"] = "qwen-plus"
os.environ["AI_RL_CONV_PER_MIN"] = "6"
os.environ["AI_RL_CONV_PER_HOUR"] = "30"
os.environ["AI_RL_CONV_PER_DAY"] = "60"
os.environ["AI_RL_IP_PER_MIN"] = "20"
os.environ["AI_RL_IP_PER_HOUR"] = "120"
os.environ["AI_RL_IP_PER_DAY"] = "300"
os.environ["AI_DAILY_QUERY_CAP"] = "2000"
# 知识库发布后会导出种子文件：测试必须写临时目录，绝不能覆盖仓库内 kb_v1.json
_KB_EXPORT_DIR = pathlib.Path(tempfile.mkdtemp(prefix="kb-export-"))
os.environ["KB_EXPORT_DIR"] = str(_KB_EXPORT_DIR)
os.environ["KB_EXPORT_SEED_PATH"] = str(_KB_EXPORT_DIR / "kb_v1.seed.json")
# 向量索引同理：绝不能写生产 shared 目录；每个测试进程一个临时目录
_KB_INDEX_DIR = pathlib.Path(tempfile.mkdtemp(prefix="kb-index-"))
os.environ["KB_INDEX_DIR"] = str(_KB_INDEX_DIR)
os.environ["KB_VECTOR_MIN_SCORE"] = "0.55"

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
    from app.db.models import (
        AiTrace,
        Conversation,
        HumanTask,
        IdentityBinding,
        IdentityBindingEvent,
        IdentityChallenge,
        InboundEvent,
        InternalNonce,
        KbEntryRecord,
        KbVersion,
        KbVersionEntry,
        Lead,
        LeadFollowLog,
        LeadRevocation,
        Message,
        OutboxEvent,
        PullCursor,
    )
    from app.services.kb_store import clear_published_cache

    session = dbs.get_session_factory()()
    try:
        for model in (
            HumanTask,
            AiTrace,
            Message,
            IdentityBindingEvent,
            IdentityBinding,
            IdentityChallenge,
            Conversation,
            Lead,
            LeadFollowLog,
            LeadRevocation,
            OutboxEvent,
            PullCursor,
            InboundEvent,
            InternalNonce,
            KbVersionEntry,
            KbVersion,
            KbEntryRecord,
        ):
            session.query(model).delete()
        session.commit()
    finally:
        session.close()
    clear_published_cache()
    yield


@pytest.fixture()
def force_model_path(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """把这些用例固定在"走模型"分支：单条高置信直出是另一条路径，单独有用例覆盖。"""
    from app.core.config import get_settings

    monkeypatch.setenv("AI_KB_DIRECT_MIN_SCORE", "1.01")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_ai_state() -> Generator[None, None, None]:
    """每个用例前后都清空限流计数、向量索引缓存并重读配置：用例之间不能互相污染。"""
    from app.core.config import get_settings
    from app.services import embeddings, kb_index
    from app.services.ai_chat import reset_limiter
    from app.services.identity_verify import reset_limiter as reset_identity_limiter
    from tests.embedding_stub import get_fixture_embedder

    # embedding 一律用预计算夹具：测试不连外网（夹具由真实 Qwen 向量生成）
    fixture = get_fixture_embedder()
    embeddings.set_embedding_client(fixture)
    get_settings.cache_clear()
    kb_index.reset_cache()
    reset_limiter()
    reset_identity_limiter()
    yield
    embeddings.set_embedding_client(fixture)
    get_settings.cache_clear()
    kb_index.reset_cache()
    reset_limiter()
    reset_identity_limiter()


QA_DATA_DIR = pathlib.Path(__file__).resolve().parent / "data"


def load_qa(filename: str) -> list[Dict[str, Any]]:
    path = QA_DATA_DIR / filename
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class StubModel:
    """可编程的假模型：验证编排/校验路径，不依赖网络与真实模型。"""

    name = "stub-qwen"

    def __init__(self, answer: str = "请先在用户端用手机号登录完成注册，首次注册会自动创建团队与收款卡。",
                 error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[tuple[str, str]] = []
        self.max_tokens_seen: list[int] = []

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        history: list[tuple[str, str]] | None = None,
        max_tokens: int | None = None,
    ) -> str:
        self.calls.append((system_prompt, user_prompt, list(history or [])))
        self.max_tokens_seen.append(int(max_tokens or 0))
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.fixture()
def stub_model() -> StubModel:
    return StubModel()


@pytest.fixture()
def live_llm(monkeypatch) -> Generator[None, None, None]:
    """切成"真实模型可用"的分支：只用假模型，不会真的发出网络请求。"""
    monkeypatch.setenv("LLM_ENABLED", "true")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield


def override_chat_model(model: Any) -> None:
    from app.main import app
    from app.services.llm_client import get_chat_model

    app.dependency_overrides[get_chat_model] = lambda: model


def clear_chat_model() -> None:
    from app.main import app
    from app.services.llm_client import get_chat_model

    app.dependency_overrides.pop(get_chat_model, None)


@pytest.fixture()
def db_session():
    session = dbs.get_session_factory()()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def kf_role_map(monkeypatch) -> Generator[None, None, None]:
    """给"直接调用 answer_question(channel=wecom_kf)"的用例准备角色映射。

    企微渠道的角色只认显式映射（未登记 kfid 会被拒绝），所以这类用例必须带上
    open_kfid + 映射，不能像过去一样只传 channel。
    """
    monkeypatch.setenv(
        "WECOM_KF_ROLE_MAP",
        '{"wkTESTKF01":"onboarding","wkTESTKFSERVICE02":"service"}',
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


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


def sign_internal(
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    key_id: str = "promo-test",
    secret: str = "promo-secret",
    timestamp: int | None = None,
    nonce: str | None = None,
) -> Dict[str, str]:
    """构造 promo → growth 的 HMAC 头（与 promo 侧 hmac.ts 同算法）。"""
    import time
    import uuid as uuidlib

    from app.core.internal_auth import build_canonical, sign

    ts = str(timestamp if timestamp is not None else int(time.time()))
    nc = nonce or uuidlib.uuid4().hex
    canonical = build_canonical(method, path, query, ts, nc, body)
    return {
        "X-Jlb-Key-Id": key_id,
        "X-Jlb-Timestamp": ts,
        "X-Jlb-Nonce": nc,
        "X-Jlb-Signature": sign(secret, canonical),
        "Content-Type": "application/json",
    }
