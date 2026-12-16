from __future__ import annotations

import base64

from app.core.phone import hash_phone, normalize_phone, phone_tail

KEY = base64.b64encode(b"\x07" * 32).decode()  # 与 conftest 的 PHONE_HASH_KEY 一致

# 与 promo 侧 28 条用例逐条对应（顺序、reason 都必须一致）
CASES = [
    ("13800138000", "13800138000"),
    (" 13800138000 ", "13800138000"),
    ("138 0013 8000", "13800138000"),
    ("138-0013-8000", "13800138000"),
    ("138(0013)8000", "13800138000"),
    ("（138）00138000", "13800138000"),
    ("138.0013.8000", "13800138000"),
    ("138·0013·8000", "13800138000"),
    ("＋86 13800138000", "13800138000"),
    ("+8613800138000", "13800138000"),
    ("008613800138000", "13800138000"),
    ("8613800138000", "13800138000"),
    ("１３８００１３８０００", "13800138000"),
    ("＋８６１３８００１３８０００", "13800138000"),
    ("138\u200b0013\u200b8000", "13800138000"),
    ("\t13800138000\n", "13800138000"),
    ("138\u30000013\u30008000", "13800138000"),
    ("", "empty"),
    ("   ", "empty"),
    (None, "empty"),
    ("138****8000", "masked"),
    ("1380013800", "length"),
    ("138001380001", "length"),
    ("010-88886666", "not_mobile"),
    ("12800138000", "not_mobile"),
    ("1380013800a", "non_digit"),
    ("+1 4155552671", "non_cn"),
    ("861380013800", "length"),
]


def test_normalize_cases_match_contract() -> None:
    for raw, expected in CASES:
        result = normalize_phone(raw)
        actual = result.value if result.ok else result.reason
        assert actual == expected, f"{raw!r} -> {actual} != {expected}"


def test_same_hash_for_all_variants() -> None:
    variants = [
        "13800138000",
        " 13800138000 ",
        "138 0013 8000",
        "138-0013-8000",
        "+8613800138000",
        "008613800138000",
        "8613800138000",
        "１３８００１３８０００",
        "138\u200b0013\u200b8000",
        "＋86 13800138000",
    ]
    hashes = {hash_phone(normalize_phone(v).value, KEY) for v in variants}
    assert len(hashes) == 1
    only = hashes.pop()
    assert len(only) == 64
    assert only == only.lower()


def test_masked_and_empty_produce_no_hash() -> None:
    for raw in ("138****8000", "", "   ", None):
        assert normalize_phone(raw).ok is False


def test_phone_tail() -> None:
    assert phone_tail("13800138000") == "8000"
