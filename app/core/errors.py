"""统一错误与信封。

对外一律 {code, message, data, timestamp}；6xxx 段与 promo 侧含义保持一致，
便于两侧联调时按同一个码定位。
"""

from __future__ import annotations

from typing import Any, Dict


class AppError(Exception):
    def __init__(
        self, message: str, code: int = 6500, status_code: int = 400, data: Any = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.data = data


class InvalidPayload(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, 6006, 400)


class FeatureDisabledError(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, 6005, 503)


# 上游（promo）不可用时的统一对外文案：不暴露内部细节，但让用户知道"待会儿再试"。
UPSTREAM_BUSY_MESSAGE = "系统繁忙，请稍后重试"


class UpstreamUnavailable(AppError):
    """promo 不可用（网络/超时/5xx/限流重试用尽/契约不兼容）。"""

    def __init__(self, message: str = UPSTREAM_BUSY_MESSAGE) -> None:
        super().__init__(message, 6504, 503)


class UpstreamRejected(AppError):
    """promo 明确拒绝本次请求（4xx 业务错误）。"""

    def __init__(self, message: str, code: int = 6504) -> None:
        super().__init__(message, code, 400)


class RateLimited(AppError):
    """答疑被限流：带 retry_after 秒数，响应侧同时回 Retry-After 头。"""

    def __init__(self, retry_after: int = 60) -> None:
        super().__init__("提问太频繁，请稍后再试", 6429, 429)
        self.retry_after = max(1, int(retry_after))


def envelope(code: int = 0, message: str = "ok", data: Any = None) -> Dict[str, Any]:
    import time

    return {"code": code, "message": message, "data": data, "timestamp": int(time.time() * 1000)}
