"""静态资源版本指纹。

模板用 `?v={{ asset_version }}` 引用 style.css / chat.js / lead_form.js：
- 内容一变指纹就变，浏览器会当成新 URL 重新拉取，老用户不需要强刷；
- 指纹只取 10 位，够区分发布批次，也不会让链接难读。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
ASSET_FILES = ("style.css", "chat.js", "lead_form.js")


def compute_asset_version() -> str:
    digest = hashlib.sha256()
    for name in ASSET_FILES:
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = compute_asset_version()
