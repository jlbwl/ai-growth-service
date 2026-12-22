"""集中配置：所有外部依赖与开关都从这里取，禁止在业务代码里直接读 os.environ。"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Dict, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _parse_key_map(raw_value: str) -> Dict[str, str]:
    """解析 `{"keyId":"secret"}`；容忍外层单/双引号（运维 `source .env` 场景）。"""
    raw = (raw_value or "").strip()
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


KF_ROLE_ONBOARDING = "onboarding"
KF_ROLE_SERVICE = "service"
KF_ROLES: tuple[str, ...] = (KF_ROLE_ONBOARDING, KF_ROLE_SERVICE)


def _parse_role_map(raw_value: str) -> Dict[str, str]:
    """解析 `{"open_kfid":"onboarding"}`；容忍外层引号，坏 JSON 返回空（由校验报错）。"""
    raw = (raw_value or "").strip()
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
    return {
        str(key).strip(): str(value).strip()
        for key, value in parsed.items()
        if str(key).strip()
    }


def _validate_kf_roles(roles: Dict[str, str]) -> str:
    """角色映射必须"恰好各一个"：缺角色、角色不认识、同一角色映射多个账号都算配置错误。"""
    if not roles:
        return "未配置客服账号角色映射（WECOM_KF_ROLE_MAP）"
    unknown = sorted({role for role in roles.values() if role not in KF_ROLES})
    if unknown:
        return f"存在未知角色：{','.join(unknown)}"
    counts: Dict[str, int] = {}
    for role in roles.values():
        counts[role] = counts.get(role, 0) + 1
    duplicated = sorted(role for role, count in counts.items() if count > 1)
    if duplicated:
        return f"角色重复映射多个客服账号：{','.join(duplicated)}"
    missing = [role for role in KF_ROLES if counts.get(role, 0) == 0]
    if missing:
        return f"缺少角色：{','.join(missing)}"
    return ""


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

    # promo → growth 的入站 internal 调用（知识库维护）：与出站密钥**分开**配置，
    # 单向泄露不会同时拿到两个方向；keyId 形如 promo-2026a。
    growth_internal_keys: str = Field("{}", alias="GROWTH_INTERNAL_KEYS")
    growth_internal_key_id: str = Field("", alias="GROWTH_INTERNAL_KEY_ID")
    growth_internal_api_enabled: bool = Field(True, alias="GROWTH_INTERNAL_API_ENABLED")
    # 只接受本机回环直连（与 promo 的 loopbackOnly 对齐）：公网/反代请求一律 401
    growth_internal_loopback_only: bool = Field(True, alias="GROWTH_INTERNAL_LOOPBACK_ONLY")

    # 知识库导出：发布成功后把最新已发布快照写成种子文件。
    # 固定落 shared（不写 release 目录：发布目录不可变、回滚即丢），文件名固定 kb_v1.json。
    kb_export_dir: str = Field("/www/wwwroot/ai-growth/shared/kb_export", alias="KB_EXPORT_DIR")
    # 仓库内「可查阅窗口」；留空 = app/knowledge/kb_v1.json（由导出脚本覆盖，不接受手改）
    kb_export_seed_path: str = Field("", alias="KB_EXPORT_SEED_PATH")

    wecom_mode: str = Field("none", alias="WECOM_MODE")
    wecom_corp_id: str = Field("", alias="WECOM_CORP_ID")
    wecom_token: str = Field("", alias="WECOM_TOKEN")
    wecom_aes_key: str = Field("", alias="WECOM_AES_KEY")
    wecom_kf_secret: str = Field("", alias="WECOM_KF_SECRET")
    # 微信客服：默认客服账号（回调里也会带 open_kfid，这里只作主动发送的兜底）
    wecom_kf_open_kfid: str = Field("", alias="WECOM_KF_OPEN_KFID")
    # 旧字段（单账号）：「金卢比网络客服」的 open_kfid。**不再有默认值**，
    # 且只在 WECOM_KF_ROLE_MAP 为空时用于合成角色映射；新部署请直接配 ROLE_MAP。
    wecom_kf_open_kfid_service: str = Field("", alias="WECOM_KF_OPEN_KFID_SERVICE")
    # 微信客服双账号 → 角色，显式映射（JSON）：{"wkA":"onboarding","wkB":"service"}。
    # 为什么必须显式：以前是"等于 B 就归服务，否则归入驻"的兜底，新客服账号一接入就被
    # 当成入驻咨询账号，口径全错且没有告警。现在未知 kfid 一律拒绝处理（见 kf_persona）。
    wecom_kf_role_map: str = Field("", alias="WECOM_KF_ROLE_MAP")
    # 转人工时指定的接待人员 userid；留空则转入"待接入池"排队，由工作台分派
    wecom_kf_handoff_servicer: str = Field("", alias="WECOM_KF_HANDOFF_SERVICER")
    # 总开关：人工接管后超过该秒数"无任何互动"（客户消息或接待人员消息）则交还 AI；<=0 关闭
    wecom_kf_ai_reclaim_seconds: int = Field(7200, alias="WECOM_KF_AI_RECLAIM_SECONDS")
    # 接待人员一条都没回过时的短兜底（从转人工那一刻算）；<=0 表示沿用上面的总阈值
    wecom_kf_unanswered_reclaim_seconds: int = Field(
        900, alias="WECOM_KF_UNANSWERED_RECLAIM_SECONDS"
    )
    # 转人工宽限：先把话术+菜单发出去、会话留在 state=0/1，超过该秒数仍未选才 trans 进人工队列。
    # 这样客户点「继续问AI」时还能在 state=1 下立刻收到开场白（trans 后 send_msg 会 95018/95013）。
    # <=0 表示不宽限，按旧行为立即转人工。
    wecom_kf_handoff_grace_seconds: int = Field(60, alias="WECOM_KF_HANDOFF_GRACE_SECONDS")
    # 欢迎语去重窗口（秒）：同一会话在该时长内只发一次 enter_session 欢迎语，避免客户反复进出刷屏；
    # <=0 关闭去重（每次进入都发）。
    wecom_kf_welcome_dedupe_seconds: int = Field(
        600, alias="WECOM_KF_WELCOME_DEDUPE_SECONDS"
    )
    # 答疑上下文的时间窗口（秒）：超过该时长没有互动就视为新会话，不再带旧历史；<=0 关闭
    chat_context_ttl_seconds: int = Field(1800, alias="CHAT_CONTEXT_TTL_SECONDS")
    # 微信客服「账号内换人设」：切换后该人设的粘性窗口（秒），窗口内模糊追问不换人设；<=0 关闭
    wecom_kf_persona_sticky_seconds: int = Field(
        1800, alias="WECOM_KF_PERSONA_STICKY_SECONDS"
    )
    # 防横跳：同一会话人设切换次数上限，超过就转人工（不再锁回默认人设硬答）；<=0 关闭
    wecom_kf_persona_max_switches: int = Field(
        2, alias="WECOM_KF_PERSONA_MAX_SWITCHES"
    )
    wecom_kf_api_base: str = Field("https://qyapi.weixin.qq.com", alias="WECOM_KF_API_BASE")

    # 注意：本系统不持有手机号哈希密钥（PHONE_HASH_KEY）。
    # 哈希由 promo 用它的 INTERNAL_PHONE_HASH_KEY 计算并随响应回传，本地只存返回值。

    lead_param_signing_key: str = Field("", alias="LEAD_PARAM_SIGNING_KEY")
    # 渠道参数防篡改三态：off / warn（默认，灰度观察）/ enforce
    lead_param_sign_mode: str = Field("warn", alias="LEAD_PARAM_SIGN_MODE")
    public_base_path: str = Field("", alias="PUBLIC_BASE_PATH")
    # 反代前缀：Nginx 用 proxy_pass 带尾斜杠已剥掉该前缀，这里只用于生成绝对 URL
    root_path: str = Field("", alias="ROOT_PATH")

    # ---- 站内 AI 答疑（OpenAI 兼容端点，httpx 直连，不引入 SDK）----
    dashscope_api_key: str = Field("", alias="DASHSCOPE_API_KEY")
    dashscope_base_url: str = Field(
        "https://dashscope.aliyuncs.com/compatible-mode/v1", alias="DASHSCOPE_BASE_URL"
    )
    llm_model: str = Field("qwen-plus", alias="LLM_MODEL")
    llm_timeout_ms: int = Field(20000, alias="LLM_TIMEOUT_MS")
    llm_max_retries: int = Field(2, alias="LLM_MAX_RETRIES")
    llm_enabled: bool = Field(False, alias="LLM_ENABLED")
    # 单次回复的 token 上限：普通问答收紧，流程/清单类放宽，
    # 截断后重试一次给更大额度；仍截断则回退知识库原文（见 ai_chat）。
    llm_max_tokens: int = Field(400, alias="LLM_MAX_TOKENS")
    llm_max_tokens_list: int = Field(1200, alias="LLM_MAX_TOKENS_LIST")
    llm_max_tokens_retry: int = Field(2000, alias="LLM_MAX_TOKENS_RETRY")
    # 输出校验的字符上限：普通回复 400 字；清单类放宽，避免 D0–D7 被整段替换。
    ai_max_answer_chars: int = Field(400, alias="AI_MAX_ANSWER_CHARS")
    ai_max_answer_chars_list: int = Field(2000, alias="AI_MAX_ANSWER_CHARS_LIST")
    # 高置信单条知识库直出的最低余弦相似度（低于它仍走模型）。
    # 0.8 = 实测里"几乎同义提问"的位置；0.7 会让近半数问题绕过模型，
    # 人设/过渡话术/多轮上下文都会失效，所以直出必须保持"罕见"。
    ai_kb_direct_min_score: float = Field(0.8, alias="AI_KB_DIRECT_MIN_SCORE")

    # ---- 向量检索：Qwen Embedding + FAISS ----
    # 与 chat 共用 DASHSCOPE_API_KEY / DASHSCOPE_BASE_URL，只换端点（/embeddings）。
    embedding_model: str = Field("text-embedding-v3", alias="EMBEDDING_MODEL")
    embedding_dim: int = Field(1024, alias="EMBEDDING_DIM")
    embedding_timeout_ms: int = Field(8000, alias="EMBEDDING_TIMEOUT_MS")
    embedding_max_retries: int = Field(1, alias="EMBEDDING_MAX_RETRIES")
    # 余弦相似度门槛：低于它就判"未命中"，不把资料传给模型。
    # 0.55 是 66 条评测集上的拐点：0.6 会漏掉 3 条正常问题（recall 95.5%、整链路 89.4%），
    # 0.55 保住 100% recall / 93.9% 整链路准确率，越界拦截率不变（见 README 评测表）。
    kb_vector_min_score: float = Field(0.55, alias="KB_VECTOR_MIN_SCORE")
    # 索引落点固定在 shared（不写 release 目录：发布目录不可变、回滚即丢）。
    # 缺失/损坏/模型变更时由 kb_index 自动重建；重建失败只降级为"未命中 + 转人工"。
    kb_index_dir: str = Field("/www/wwwroot/ai-growth/shared/kb_index", alias="KB_INDEX_DIR")

    # 限流阈值：会话维度收紧（单人问答节奏），IP 维度放宽（办公室/4G 出口常被多人共享）
    ai_rl_conv_per_min: int = Field(6, alias="AI_RL_CONV_PER_MIN")
    ai_rl_conv_per_hour: int = Field(30, alias="AI_RL_CONV_PER_HOUR")
    ai_rl_conv_per_day: int = Field(60, alias="AI_RL_CONV_PER_DAY")
    ai_rl_ip_per_min: int = Field(20, alias="AI_RL_IP_PER_MIN")
    ai_rl_ip_per_hour: int = Field(120, alias="AI_RL_IP_PER_HOUR")
    ai_rl_ip_per_day: int = Field(300, alias="AI_RL_IP_PER_DAY")
    # 全站每日问答上限：模型调用是唯一按次计费的外部依赖，需要一道总闸
    ai_daily_query_cap: int = Field(2000, alias="AI_DAILY_QUERY_CAP")

    # ---- 对话内身份验证（查本人佣金/结算前必须先过短信验证）----
    # 一次挑战（等手机号 + 等验证码）的有效期；过期必须重新发起
    identity_challenge_ttl_seconds: int = Field(1800, alias="IDENTITY_CHALLENGE_TTL_SECONDS")
    # 同一渠道用户 1 小时内最多发几次码（promo 侧还有同号 1/分、5/天）
    identity_sends_per_hour: int = Field(3, alias="IDENTITY_SENDS_PER_HOUR")
    # 两次发码最小间隔（秒），与 promo 的 1/分 对齐，避免用户连点
    identity_resend_seconds: int = Field(60, alias="IDENTITY_RESEND_SECONDS")
    # 同一挑战最多输错几次验证码；超过即作废，需重新发起
    identity_code_max_attempts: int = Field(5, alias="IDENTITY_CODE_MAX_ATTEMPTS")
    # 本人佣金摘要里带几条近期明细（promo 侧上限同值）
    identity_query_recent_limit: int = Field(3, alias="IDENTITY_QUERY_RECENT_LIMIT")

    @property
    def llm_ready(self) -> bool:
        """真实模型可用 = 开关打开且密钥存在；缺一项都退回演示模式。"""
        return bool(self.llm_enabled and self.dashscope_api_key.strip())

    @property
    def ai_mode(self) -> str:
        return "live" if self.llm_ready else "demo"

    @property
    def internal_keys(self) -> Dict[str, str]:
        """出站（growth → promo）密钥。"""
        return _parse_key_map(self.promo_internal_keys)

    @property
    def inbound_internal_keys(self) -> Dict[str, str]:
        """入站（promo → growth）密钥；与出站分开配置。"""
        return _parse_key_map(self.growth_internal_keys)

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
    def wecom_kf_roles(self) -> Dict[str, str]:
        """open_kfid → 角色（onboarding / service）。

        来源优先级：`WECOM_KF_ROLE_MAP` > 旧的单账号字段（仅在 ROLE_MAP 为空时合成，
        让存量部署不改配置也能起来）。ROLE_MAP 写了但解析不出来，**不回退**旧字段——
        配置写错就按错误处理（由 `wecom_kf_roles_error` 报出来）。未知 kfid 不在这里兜底。
        """
        raw = (self.wecom_kf_role_map or "").strip()
        if raw:
            return _parse_role_map(raw)
        legacy: Dict[str, str] = {}
        onboarding = (self.wecom_kf_open_kfid or "").strip()
        service = (self.wecom_kf_open_kfid_service or "").strip()
        if onboarding:
            legacy[onboarding] = KF_ROLE_ONBOARDING
        if service:
            legacy[service] = KF_ROLE_SERVICE
        return legacy

    @property
    def wecom_kf_roles_error(self) -> str:
        """映射校验结果：空串=通过。启动时（wecom_kf_ready）不通过直接拒绝启动。"""
        raw = (self.wecom_kf_role_map or "").strip()
        if raw and not _parse_role_map(raw):
            return "WECOM_KF_ROLE_MAP 不是合法的 JSON 对象"
        return _validate_kf_roles(self.wecom_kf_roles)

    @property
    def wecom_configured(self) -> bool:
        return bool(self.wecom_token and self.wecom_aes_key and self.wecom_mode != "none")

    @property
    def wecom_kf_ready(self) -> bool:
        """微信客服真正可用 = 回调凭据齐 + corpId + 客服 Secret 齐 + 模式为 kf。"""
        return bool(
            self.wecom_configured
            and self.wecom_mode == "kf"
            and self.wecom_corp_id
            and self.wecom_kf_secret
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
