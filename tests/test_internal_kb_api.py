"""promo → growth 知识库内部接口：鉴权、nonce 去重、编辑/发布/版本。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.services import kb_index, kb_store
from tests.conftest import sign_internal

BASE = "/internal/v1/kb"


def _headers(method: str, path: str, body: bytes = b"", **kwargs) -> dict:
    return sign_internal(method, path, body=body, **kwargs)


def test_requires_signature(client) -> None:
    resp = client.get(f"{BASE}/entries")
    assert resp.status_code == 401
    assert resp.json()["code"] == 6001


def test_rejects_bad_signature_and_expired_timestamp(client) -> None:
    import time

    bad = sign_internal("GET", f"{BASE}/entries", secret="wrong-secret")
    assert client.get(f"{BASE}/entries", headers=bad).status_code == 401

    expired = sign_internal("GET", f"{BASE}/entries", timestamp=int(time.time()) - 3600)
    assert client.get(f"{BASE}/entries", headers=expired).status_code == 401


def test_rejects_nonce_replay(client) -> None:
    headers = _headers("GET", f"{BASE}/entries", nonce="fixed-nonce-123456")
    assert client.get(f"{BASE}/entries", headers=headers).status_code == 200
    second = client.get(f"{BASE}/entries", headers=headers)
    assert second.status_code == 401
    assert second.json()["code"] == 6001


def test_list_entries_returns_seed_and_published(client) -> None:
    headers = _headers("GET", f"{BASE}/entries")
    resp = client.get(f"{BASE}/entries", headers=headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data["entries"]) >= 20
    assert data["published"]["version"].startswith("kb-")
    assert data["dirty"] is False
    assert all("enabled" in item for item in data["entries"])


def test_canonical_path_strips_root_path() -> None:
    from starlette.requests import Request

    from app.core.internal_auth import canonical_path

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/growth-api/internal/v1/kb/entries",
        "root_path": "/growth-api",
        "query_string": b"",
        "headers": [],
    }
    assert canonical_path(Request(scope), "/growth-api") == "/internal/v1/kb/entries"
    assert canonical_path(Request({**scope, "path": "/internal/v1/kb/entries"}), "") == (
        "/internal/v1/kb/entries"
    )


def test_update_and_publish_flow(client) -> None:
    body = json.dumps(
        {"title": "交单中心怎么用", "body": "交单在用户端交单中心完成，平台收单前可撤回。"},
        ensure_ascii=False,
    ).encode()
    headers = _headers("PUT", f"{BASE}/entries/kb-submit-01", body=body)
    resp = client.put(f"{BASE}/entries/kb-submit-01", content=body, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["updatedBy"] == "promo-test"

    listed = client.get(f"{BASE}/entries", headers=_headers("GET", f"{BASE}/entries")).json()["data"]
    assert listed["dirty"] is True
    seed_version = listed["published"]["version"]

    publish_body = json.dumps({"note": "后台改一条", "operator": "admin-42"}, ensure_ascii=False).encode()
    published = client.post(
        f"{BASE}/publish",
        content=publish_body,
        headers=_headers("POST", f"{BASE}/publish", body=publish_body),
    )
    assert published.status_code == 200, published.text
    version = published.json()["data"]["version"]
    assert version.startswith("kb-")
    # 版本新旧按 (日期, 全局序号) 比，不能只拆 `.` 后的数字：跨天后序号不重置
    assert kb_store.version_key(version) > kb_store.version_key(seed_version)
    assert published.json()["data"]["publishedBy"] == "admin-42"

    versions = client.get(
        f"{BASE}/versions", headers=_headers("GET", f"{BASE}/versions")
    ).json()["data"]["versions"]
    assert versions[0]["version"] == version

    detail = client.get(
        f"{BASE}/versions/{version}", headers=_headers("GET", f"{BASE}/versions/{version}")
    ).json()["data"]
    row = next(item for item in detail["entries"] if item["id"] == "kb-submit-01")
    assert row["body"] == "交单在用户端交单中心完成，平台收单前可撤回。"

    # 发布必须触发向量索引重建：新版本号的索引文件落到 KB_INDEX_DIR，内存缓存同步切换
    index_dir = Path(os.environ["KB_INDEX_DIR"])
    assert (index_dir / f"index-{version}.faiss").is_file()
    status = kb_index.status()
    assert status is not None and status.version == version


def test_update_rejects_forbidden_content(client) -> None:
    body = json.dumps({"body": "每单佣金 8 元，T+3 到账。"}, ensure_ascii=False).encode()
    resp = client.put(
        f"{BASE}/entries/kb-settle-01",
        content=body,
        headers=_headers("PUT", f"{BASE}/entries/kb-settle-01", body=body),
    )
    assert resp.status_code == 400
    payload = resp.json()
    assert payload["code"] == 6006
    assert payload["data"]["errors"]


def test_publish_rejects_invalid_draft(client, db_session) -> None:
    from app.services import kb_store

    kb_store.ensure_kb_seeded(db_session)
    # 绕过 API 直接写一条越界草稿，模拟脏数据/历史遗留：发布时必须整单拒绝
    row = db_session.get(kb_store.KbEntryRecord, "kb-settle-01")
    assert row is not None
    row.body = "结算周期为周结，保证通过。"
    db_session.commit()

    body = json.dumps({}).encode()
    resp = client.post(
        f"{BASE}/publish",
        content=body,
        headers=_headers("POST", f"{BASE}/publish", body=body),
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == 6006
    assert any("kb-settle-01" in item for item in resp.json()["data"]["errors"])
