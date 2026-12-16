"""生成带签名的留资链接（渠道参数防篡改）。

用法：
    python -m scripts.sign_url --campaign test-e2e --ch douyin
    python -m scripts.sign_url --campaign test-e2e --ch douyin \
        --base https://www.jlbtg.cn/growth-api --expire-seconds 604800

- 密钥只从环境（`LEAD_PARAM_SIGNING_KEY`）读，**不打印、不接受命令行传入**；
- `--expire-seconds` 默认不带：平台主页链接是长期固定的，强制过期会让历史物料集体失效；
- 输出只有 URL 一行，便于直接贴进物料或脚本。
"""

from __future__ import annotations

import argparse
import sys
import time
from urllib.parse import urlencode

from app.core.config import get_settings
from app.core.signing import EXP_PARAM, SIG_PARAM, sign_params

DEFAULT_BASE = "https://www.jlbtg.cn/growth-api"


def build_url(base: str, campaign_id: str, channel: str, expire_seconds: int = 0) -> str:
    settings = get_settings()
    key = settings.lead_param_signing_key
    if not key:
        raise SystemExit("LEAD_PARAM_SIGNING_KEY 未配置，无法生成签名链接")

    exp = str(int(time.time()) + expire_seconds) if expire_seconds else ""
    sig = sign_params(key, campaign_id, channel, exp)

    query = {SIG_PARAM: sig}
    if exp:
        query[EXP_PARAM] = exp
    query["ch"] = channel
    return f"{base.rstrip('/')}/p/{campaign_id}?{urlencode(query)}"


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description="生成带签名的留资链接")
    parser.add_argument("--campaign", required=True, help="路径里的 campaign_id")
    parser.add_argument("--ch", default="other", help="渠道标识，如 douyin / xiaohongshu / tieba")
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"站点前缀，默认 {DEFAULT_BASE}")
    parser.add_argument("--expire-seconds", type=int, default=0,
                        help="可选：N 秒后过期（默认 0 = 不过期，平台主页链接必须用默认值）")
    args = parser.parse_args(argv)

    print(build_url(args.base, args.campaign, args.ch, args.expire_seconds))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
