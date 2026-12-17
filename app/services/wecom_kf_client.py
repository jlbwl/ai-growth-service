"""微信客服（kf）服务端 API 客户端：只做传输与 token 缓存，不含业务判断。

用到的接口（都要求 corpId + 微信客服 Secret 换来的 access_token）：
- `GET /cgi-bin/gettoken`：token 2 小时有效，本地缓存到过期前 5 分钟；
- `POST /cgi-bin/kf/sync_msg`：回调只推"有新消息"，正文必须靠它拉；
- `POST /cgi-bin/kf/send_msg`：回复客户（文本 + 可点菜单 msgmenu）；
- `POST /cgi-bin/kf/service_state/get`：查会话当前由谁接待（决定 AI 能不能插话）；
- `POST /cgi-bin/kf/service_state/trans`：把会话转入人工/待接入池，避免转人工后沉底。

边界：
- 密钥只从 Settings 读，任何日志与异常信息里都不出现 token/secret；
- 只记录操作名与 errcode，不记录 open_kfid/external_userid 原值（运营侧排查用 msgid 即可）；
- 这里不做重试：sync_msg 由企微重推回调触发，send_msg 失败交给上层标记重试，
  静默重试会造成"用户收到两条相同回复"。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional, Sequence, Tuple

import httpx

from app.core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_BASE = "https://qyapi.weixin.qq.com"
TOKEN_SAFETY_SECONDS = 300


class WeComKfError(RuntimeError):
    """微信客服接口不可用（网络/超时/errcode 非 0/响应结构不符）。

    `errcode` 保留企微原始错误码：上层需要区分"会话状态不允许发送（95018）"
    与真正的传输失败，二者对消息最终状态（skipped / failed）的判定不同。
    """

    def __init__(self, message: str, errcode: int = 0) -> None:
        super().__init__(message)
        self.errcode = int(errcode or 0)


class WeComKfClient:
    def __init__(
        self,
        corp_id: str,
        secret: str,
        base_url: str = DEFAULT_BASE,
        timeout_ms: int = 5000,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self._corp_id = (corp_id or "").strip()
        self._secret = (secret or "").strip()
        self._base = (base_url or DEFAULT_BASE).rstrip("/")
        self._timeout = max(1, timeout_ms) / 1000
        self._transport = transport
        self._token = ""
        self._token_expire_at = 0.0
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._corp_id and self._secret)

    # ---------------------------------------------------------------- token
    def access_token(self) -> str:
        if not self.configured:
            raise WeComKfError("WECOM_CORP_ID / WECOM_KF_SECRET 未配置")
        now = time.monotonic()
        with self._lock:
            if self._token and now < self._token_expire_at:
                return self._token
            data = self._request(
                "GET",
                "/cgi-bin/gettoken",
                params={"corpid": self._corp_id, "corpsecret": self._secret},
            )
            token = str(data.get("access_token") or "")
            if not token:
                raise WeComKfError("gettoken 响应缺少 access_token")
            expires_in = int(data.get("expires_in") or 7200)
            self._token = token
            self._token_expire_at = now + max(60, expires_in - TOKEN_SAFETY_SECONDS)
            return token

    def _drop_token(self) -> None:
        with self._lock:
            self._token = ""
            self._token_expire_at = 0.0

    # ---------------------------------------------------------------- 底层请求
    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        with_token: bool = False,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = dict(params or {})
        if with_token:
            query["access_token"] = self.access_token()
        url = f"{self._base}{path}"
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                if method == "GET":
                    resp = client.get(url, params=query)
                else:
                    resp = client.post(url, params=query, json=payload or {})
        except httpx.HTTPError as exc:
            # 只留异常类型：httpx 的消息里可能带 URL（含 query 中的参数名，但绝不带 token 值）
            raise WeComKfError(f"{path} 请求失败：{type(exc).__name__}") from None

        try:
            data = resp.json()
        except ValueError:
            raise WeComKfError(f"{path} 响应不是 JSON（status={resp.status_code}）") from None
        if not isinstance(data, dict):
            raise WeComKfError(f"{path} 响应结构不符")
        errcode = int(data.get("errcode") or 0)
        if errcode != 0:
            logger.warning("[kf] 接口返回错误 path=%s errcode=%s", path, errcode)
            raise WeComKfError(f"{path} errcode={errcode}", errcode)
        return data

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._request("POST", path, payload=payload, with_token=True)
        except WeComKfError as exc:
            # token 过期时清缓存重试一次；其它错误直接抛，由上层决定是否标记失败
            if exc.errcode not in (40014, 42001):
                raise
            self._drop_token()
            return self._request("POST", path, payload=payload, with_token=True)

    # ---------------------------------------------------------------- 业务接口
    def sync_msg(
        self, cursor: str, token: str, open_kfid: str = "", limit: int = 1000
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "cursor": cursor or "",
            "token": token or "",
            "limit": max(1, min(int(limit or 1000), 1000)),
            "voice_format": 0,
        }
        if open_kfid:
            payload["open_kfid"] = open_kfid
        return self._post("/cgi-bin/kf/sync_msg", payload)

    def send_text(self, external_userid: str, open_kfid: str, content: str) -> str:
        payload = {
            "touser": external_userid,
            "open_kfid": open_kfid,
            "msgtype": "text",
            "text": {"content": content},
        }
        data = self._post("/cgi-bin/kf/send_msg", payload)
        return str(data.get("msgid") or "")

    def send_menu(
        self,
        external_userid: str,
        open_kfid: str,
        head_content: str,
        items: Sequence[Tuple[str, str]],
        tail_content: str = "",
    ) -> str:
        """发一条可点菜单（msgtype=msgmenu）。items 是 (菜单 id, 展示文案)。

        客户点某一项后，企微按**文本消息**推送回来：`msgtype=text`，
        `text.content` 为展示文案，`text.menu_id` 为这里给的菜单 id
        （2026-12-17 生产实测，见 wecom_kf_flow 顶部说明）。
        """
        menu_items = [
            {"type": "click", "click": {"id": str(item_id), "content": str(content)}}
            for item_id, content in items
        ]
        payload = {
            "touser": external_userid,
            "open_kfid": open_kfid,
            "msgtype": "msgmenu",
            "msgmenu": {
                "head_content": head_content,
                "list": menu_items,
                "tail_content": tail_content,
            },
        }
        data = self._post("/cgi-bin/kf/send_msg", payload)
        return str(data.get("msgid") or "")

    def get_service_state(self, external_userid: str, open_kfid: str) -> int:
        """查会话当前接待状态：0 未处理 / 1 人工接待中 / 2 智能助手接待中 / 3 待接入池。

        查不到（会话已被企微清理、接口报错）时抛 `WeComKfError`，由上层决定
        是"照常尝试发送"还是跳过——发送本身还有 95018 兜底，不必在这里猜。
        """
        data = self._post(
            "/cgi-bin/kf/service_state/get",
            {"open_kfid": open_kfid, "external_userid": external_userid},
        )
        raw = data.get("service_state")
        if raw is None:
            raise WeComKfError("service_state/get 响应缺少 service_state")
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise WeComKfError("service_state/get 响应缺少 service_state") from None

    def trans_service_state(
        self,
        external_userid: str,
        open_kfid: str,
        service_state: int,
        servicer_userid: str = "",
    ) -> Dict[str, Any]:
        """service_state：1 人工接待中（需指定接待人）、2 智能助手接待中、3 待接入池排队。"""
        payload: Dict[str, Any] = {
            "open_kfid": open_kfid,
            "external_userid": external_userid,
            "service_state": int(service_state),
        }
        if servicer_userid:
            payload["servicer_userid"] = servicer_userid
        return self._post("/cgi-bin/kf/service_state/trans", payload)
