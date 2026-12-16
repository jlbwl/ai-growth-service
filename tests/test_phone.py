from __future__ import annotations

import os

from app.core.config import Settings
from app.core.phone import normalize_phone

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


def test_same_normalized_value_for_all_variants() -> None:
    """各种写法必须收敛到同一个号码——这是 promo 侧算出的哈希能相等的唯一前提。"""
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
    assert {normalize_phone(v).value for v in variants} == {"13800138000"}


def test_masked_and_empty_are_invalid() -> None:
    for raw in ("138****8000", "", "   ", None):
        assert normalize_phone(raw).ok is False


def test_growth_does_not_compute_phone_hash() -> None:
    """哈希只在 promo 侧算：本地不得再有哈希入口，也不得有哈希密钥配置。"""
    import app.core.phone as phone_mod

    assert not hasattr(phone_mod, "hash_phone")
    assert not hasattr(phone_mod, "split_phone_hash")
    assert not [name for name in Settings.model_fields if "phone_hash" in name]
    assert "PHONE_HASH_KEY" not in os.environ
    assert "PHONE_HASH_KEY_ID" not in os.environ
