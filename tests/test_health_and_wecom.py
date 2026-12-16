from __future__ import annotations


def test_health_ready(client) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["ready"] is True
    assert data["degraded"] is False
    assert data["checks"]["db"]["ok"] is True


def test_health_live_does_not_touch_db(client) -> None:
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "live"


def test_wecom_callback_returns_503_when_not_configured(client) -> None:
    for method, path in (
        ("get", "/wecom/callback/kf"),
        ("post", "/wecom/callback/kf"),
        ("get", "/wecom/callback/external"),
        ("post", "/wecom/callback/external"),
    ):
        resp = getattr(client, method)(path)
        assert resp.status_code == 503, (method, path)
        assert resp.json()["code"] == 6005


def test_wecom_unsupported_mode_also_503(client) -> None:
    assert client.get("/wecom/callback/unknown").status_code == 503
