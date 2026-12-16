"""统一错误与信封。

对外一律 {code, message, data, timestamp}；6xxx 段与 promo 侧含义保持一致，
便于两侧联调时按同一个码定位。
"""

from __future__ import annotations

from typing import Any, Dict


class AppError(Exception):
    def __init__(self, message: str, code: int = 6500, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class InvalidPayload(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, 6006, 400)


class FeatureDisabledError(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, 6005, 503)


def envelope(code: int = 0, message: str = "ok", data: Any = None) -> Dict[str, Any]:
    import time

    return {"code": code, "message": message, "data": data, "timestamp": int(time.time() * 1000)}
