from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List

import pytest

from app.services.promo_client import PromoClient, PromoError, build_canonical, canonical_query, sign

SECRET = "secret-a"
KEY_ID = "test-2026a"


class _Recorder(BaseHTTPRequestHandler):
    records: List[Dict[str, Any]] = []
    responses: List[Any] = []

    def _handle(self) -> None:  # noqa: ANN001
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        _Recorder.records.append(
            {
                "method": self.command,
                "path": self.path.split("?")[0],
                "raw_query": self.path.split("?")[1] if "?" in self.path else "",
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        if _Recorder.responses:
            status, payload = _Recorder.responses.pop(0)
        else:
            status, payload = 200, {"code": 0, "data": {}}
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *_args: Any) -> None:  # 静音
        return


@pytest.fixture()
def mock_promo():
    _Recorder.records = []
    _Recorder.responses = []
    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", _Recorder
    finally:
        server.shutdown()
        server.server_close()


def _client(base_url: str, **kwargs: Any) -> PromoClient:
    return PromoClient(base_url=base_url, keys={KEY_ID: SECRET}, key_id=KEY_ID, timeout_ms=2000, **kwargs)


def test_canonical_query_sorted() -> None:
    assert canonical_query("") == ""
    assert canonical_query("b=2&a=1") == "a=1&b=2"


def test_signature_matches_recomputation(mock_promo) -> None:
    base_url, rec = mock_promo
    rec.responses = [
        (200, {"code": 0, "message": "ok", "data": {"leadId": "lead_1", "matchStatus": "unmatched"}})
    ]

    client = _client(base_url)
    out = client.upsert_lead({"leadId": "lead_1", "phone": "13800138000", "channel": "douyin"})
    assert out["leadId"] == "lead_1"

    record = rec.records[-1]
    headers = record["headers"]
    canonical = build_canonical(
        "POST",
        "/internal/v1/leads",
        record["raw_query"],
        headers["x-jlb-timestamp"],
        headers["x-jlb-nonce"],
        record["body"],
    )
    assert headers["x-jlb-key-id"] == KEY_ID
    assert headers["x-jlb-signature"] == sign(SECRET, canonical)
    # body 必须是紧凑 JSON（不能有空格），否则 SHA256 与对端不一致
    assert b", " not in record["body"]
    assert json.loads(record["body"])["leadId"] == "lead_1"


def test_lookup_and_events_query_are_sorted(mock_promo) -> None:
    base_url, rec = mock_promo
    rec.responses = [
        (200, {"code": 0, "data": {"matchStatus": "unmatched"}}),
        (200, {"code": 0, "data": {"events": [], "nextCursor": "0", "hasMore": False, "upperBound": "0"}}),
    ]
    client = _client(base_url)
    client.lookup_identity("a" * 64)
    client.fetch_events(cursor=5, limit=100, upper_bound=99)

    first, second = rec.records[-2], rec.records[-1]
    assert first["path"] == "/internal/v1/identities/lookup"
    assert first["raw_query"] == "phoneHash=" + "a" * 64
    # cursor / limit / upperBound 必须升序拼接
    assert second["raw_query"] == "cursor=5&limit=100&upperBound=99"


def test_5xx_is_retried_then_succeeds(mock_promo) -> None:
    base_url, rec = mock_promo
    rec.responses = [(500, {"code": 500, "message": "boom"}), (200, {"code": 0, "data": {"ok": True}})]
    client = _client(base_url)
    assert client.upsert_lead({"leadId": "x"}) == {"ok": True}
    assert len(rec.records) == 2


def test_4xx_is_not_retried(mock_promo) -> None:
    base_url, rec = mock_promo
    rec.responses = [(401, {"code": 6001, "message": "未授权"})]
    client = _client(base_url)
    with pytest.raises(PromoError) as exc:
        client.upsert_lead({"leadId": "x"})
    assert exc.value.status_code == 401
    assert exc.value.code == 6001
    assert len(rec.records) == 1


def test_missing_keys_fails_fast() -> None:
    client = PromoClient(base_url="http://127.0.0.1:9", keys={}, key_id="")
    with pytest.raises(PromoError, match="PROMO_INTERNAL_KEYS"):
        client.upsert_lead({"leadId": "x"})
