from __future__ import annotations

from app.core.logging import redact_ip, redact_meta, redact_text


def test_phone_is_masked() -> None:
    assert redact_text("联系电话 13800138000 已提交") == "联系电话 138****8000 已提交"


def test_pii_cipher_is_masked() -> None:
    assert redact_text("enc=v1:AbCdEf012345678") == "enc=v1:***"


def test_sha256_is_truncated() -> None:
    assert redact_text("a" * 64) == "aaaaaaaa…"


def test_signature_and_nonce_truncated() -> None:
    out = redact_meta({"signature": "f" * 64, "nonce": "abcdef123456"})
    assert out is not None
    assert out["signature"] == "ffffff…"
    assert out["nonce"] == "abcdef…"


def test_codes_fully_masked() -> None:
    out = redact_meta({"code": "123456", "smsCode": "654321"})
    assert out == {"code": "***", "smsCode": "***"}


def test_body_and_bytes() -> None:
    out = redact_meta({"rawBody": '{"phone":"13800138000"}', "body": b"secret"})
    assert out == {"rawBody": "***", "body": "<bytes 6>"}


def test_token_password_secret() -> None:
    out = redact_meta({"token": "t", "password": "p", "jwtSecret": "s", "authorization": "Bearer x"})
    assert out == {"token": "***", "password": "***", "jwtSecret": "***", "authorization": "***"}


def test_ip_keeps_three_octets() -> None:
    assert redact_ip("来自 203.0.113.42") == "来自 203.0.113.***"


def test_nested_and_long() -> None:
    out = redact_meta({"ctx": {"phone": "13800138000", "phoneHash": "b" * 64}, "long": "x" * 600})
    assert out is not None
    assert out["ctx"]["phone"] == "138****8000"
    assert out["ctx"]["phoneHash"] == "bbbbbbbb…"
    assert "redacted" in out["long"]
