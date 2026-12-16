"""集中配置：所有外部依赖与开关都从这里取，禁止在业务代码里直接读 os.environ。"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Dict, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = Field("dev", alias="APP_ENV")
    log_level: str = Field("INFO", alias="LOG_LEVEL")

    # 独立库；默认用本地 sqlite 便于开发者零依赖起服务，生产必须走 GROWTH_DB_URL
    growth_db_url: str = Field("sqlite+pysqlite:///./growth_dev.sqlite3", alias="GROWTH_DB_URL")

    promo_base_url: str = Field("http://127.0.0.1:3000", alias="PROMO_BASE_URL")
    promo_timeout_ms: int = Field(5000, alias="PROMO_TIMEOUT_MS")
    promo_internal_keys: str = Field("{}", alias="PROMO_INTERNAL_KEYS")
    promo_internal_key_id: str = Field("", alias="PROMO_INTERNAL_KEY_ID")
    promo_enable_events_pull: bool = Field(False, alias="PROMO_ENABLE_EVENTS_PULL")

    wecom_mode: str = Field("none", alias="WECOM_MODE")
    wecom_corp_id: str = Field("", alias="WECOM_CORP_ID")
    wecom_token: str = Field("", alias="WECOM_TOKEN")
    wecom_aes_key: str = Field("", alias="WECOM_AES_KEY")
    wecom_kf_secret: str = Field("", alias="WECOM_KF_SECRET")

    # 注意：本系统不持有手机号哈希密钥（PHONE_HASH_KEY）。
    # 哈希由 promo 用它的 INTERNAL_PHONE_HASH_KEY 计算并随响应回传，本地只存返回值。

    lead_param_signing_key: str = Field("", alias="LEAD_PARAM_SIGNING_KEY")
    # 渠道参数防篡改三态：off / warn（默认，灰度观察）/ enforce
    lead_param_sign_mode: str = Field("warn", alias="LEAD_PARAM_SIGN_MODE")
    public_base_path: str = Field("", alias="PUBLIC_BASE_PATH")
    # 反代前缀：Nginx 用 proxy_pass 带尾斜杠已剥掉该前缀，这里只用于生成绝对 URL
    root_path: str = Field("", alias="ROOT_PATH")

    @property
    def internal_keys(self) -> Dict[str, str]:
        """解析多 key 配置；容忍外层单引号（运维 `source .env` 场景）。"""
        raw = (self.promo_internal_keys or "").strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
            raw = raw[1:-1]
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items() if isinstance(v, str) and v}

    @property
    def active_internal_key(self) -> Optional[tuple]:
        """返回 (keyId, secret)；未配置返回 None。"""
        keys = self.internal_keys
        if not keys:
            return None
        key_id = self.promo_internal_key_id or next(iter(keys))
        secret = keys.get(key_id) or next(iter(keys.values()))
        return key_id, secret

    @property
    def wecom_configured(self) -> bool:
        return bool(self.wecom_token and self.wecom_aes_key and self.wecom_mode != "none")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
