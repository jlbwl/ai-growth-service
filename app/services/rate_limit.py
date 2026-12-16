"""答疑限流：会话 + 来源 IP 双维度（进程内滑动窗口）。

为什么是内存而不是 Redis：
- 生产是 systemd **单实例**跑 uvicorn（127.0.0.1:3100），进程内计数就是全局限流；
- 这一层的目标是挡脚本刷问答、保护按次计费的模型调用，不是精确计费；
  重启清零可接受（丢失的最多是几十秒窗口）。
若将来扩到多实例，这里必须换成 Redis 固定窗口（或把 Nginx limit_req 作为兜底），
否则每个实例各算一份，阈值会线性放大。

阈值依据（默认值，可用环境变量覆盖）：
- 会话维度 6/min、30/h、60/天：单次咨询是"一问一答"，正常用户 1 分钟内最多 3–5 问
  （含追问与改问法），6 留了余量；60/天覆盖"把 FAQ 从头问一遍"的极端情况。
- IP 维度 20/min、120/h、300/天：移动网络与办公室常见多人共用出口 IP，
  20/min 允许约 3 人同时正常使用；300/天兜住单个出口的脚本刷。
- 全站每日 2000 次：模型调用是唯一按次计费的外部依赖，需要一道与业务无关的总闸；
  按单次 <1k tokens 估算，上限对应的成本可控，超出后统一转人工而不报错。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date
from typing import Deque, Dict

from app.core.clock import now_cn


@dataclass(frozen=True)
class Limits:
    per_minute: int
    per_hour: int
    per_day: int


@dataclass(frozen=True)
class Decision:
    allowed: bool
    scope: str = ""
    retry_after: int = 0


class RateLimiter:
    def __init__(self, conversation: Limits, ip: Limits, global_daily: int) -> None:
        self.conversation = conversation
        self.ip = ip
        self.global_daily = global_daily
        self._buckets: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()
        self._day: date = now_cn().date()
        self._day_count = 0

    # ---- 内部 ----
    @staticmethod
    def _count_since(bucket: Deque[float], now: float, window: float) -> int:
        cutoff = now - window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        return len(bucket)

    def _check_bucket(self, key: str, limits: Limits, now: float) -> Decision:
        bucket = self._buckets.setdefault(key, deque())
        minute = self._count_since(bucket, now, 60)
        if minute >= limits.per_minute:
            return Decision(False, key, 60)
        hour = self._count_since(bucket, now, 3600)
        if hour >= limits.per_hour:
            return Decision(False, key, 3600)
        day = self._count_since(bucket, now, 86400)
        if day >= limits.per_day:
            return Decision(False, key, 86400)
        return Decision(True)

    def _roll_day(self) -> None:
        today = now_cn().date()
        if today != self._day:
            self._day = today
            self._day_count = 0

    # ---- 对外 ----
    def hit(self, conversation_id: str, client_ip: str) -> Decision:
        """先判定再计数：被拦的那次不占用配额，避免"被刷时额度反而被吃掉"。"""
        now = time.monotonic()
        with self._lock:
            self._roll_day()
            conv_decision = self._check_bucket(f"conv:{conversation_id}", self.conversation, now)
            if not conv_decision.allowed:
                return conv_decision
            ip_decision = self._check_bucket(f"ip:{client_ip or 'unknown'}", self.ip, now)
            if not ip_decision.allowed:
                return ip_decision
            if self._day_count >= self.global_daily:
                return Decision(False, "global", 3600)

            self._buckets[f"conv:{conversation_id}"].append(now)
            self._buckets[f"ip:{client_ip or 'unknown'}"].append(now)
            self._day_count += 1
            return Decision(True)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._day = now_cn().date()
            self._day_count = 0
