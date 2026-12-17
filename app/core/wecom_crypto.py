"""企微回调的签名校验与 AES 解密（安全模式，微信客服 / 客户联系共用）。

企微回调只有"安全模式"一种可用形态，规则固定：
- 签名：`msg_signature = sha1(sort(token, timestamp, nonce, encrypt) 拼接)`；
  URL 校验（GET）时 encrypt 就是 `echostr` 本身——**echostr 是密文，不是签名**，
  必须解密后原样返回明文，否则企微后台永远提示"回调地址校验失败"；
- 密文：AES-256-CBC + PKCS#7（块长 32），
  `key = base64decode(EncodingAESKey + "=")`（32 字节），`iv = key[:16]`；
- 明文结构：`random(16) + msg_len(4, 大端) + msg + receive_id`。
  `receive_id` 必须等于本企业 corpId——这是挡住"别家企业的合法密文被重放进本回调"的唯一手段，
  校验不过一律按解密失败处理，不做任何容错。

为什么用 cryptography 而不是手写 AES：这条路径直接决定"谁能往系统里灌消息"，
手写分组密码的历史教训太多；依赖本身是纯 wheel（无编译步骤），部署成本只有一行 pip。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
from typing import List

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BLOCK_SIZE = 32
AES_KEY_CHARS = 43
# 企微回调体是 KB 级；超过这个量级必然不是正常回调，先挡在解密之前
MAX_CIPHER_BYTES = 1 << 20


class WeComCryptoError(ValueError):
    """签名不匹配 / 密文非法 / receive_id 不是本企业。"""


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % BLOCK_SIZE != 0:
        raise WeComCryptoError("密文长度不是块大小的整数倍")
    pad = data[-1]
    if pad < 1 or pad > BLOCK_SIZE or pad > len(data):
        raise WeComCryptoError("填充字节非法")
    if data[-pad:] != bytes([pad]) * pad:
        raise WeComCryptoError("填充内容非法")
    return data[:-pad]


def _pkcs7_pad(data: bytes) -> bytes:
    pad = BLOCK_SIZE - len(data) % BLOCK_SIZE
    return data + bytes([pad]) * pad


class WeComCrypto:
    """一个企业一份 token/aesKey；构造时就把 key 解出来，配置非法立即失败。"""

    def __init__(self, token: str, encoding_aes_key: str, receive_id: str) -> None:
        token = (token or "").strip()
        encoding_aes_key = (encoding_aes_key or "").strip()
        if not token:
            raise WeComCryptoError("WECOM_TOKEN 未配置")
        if len(encoding_aes_key) != AES_KEY_CHARS:
            raise WeComCryptoError("WECOM_AES_KEY 长度必须是 43 位")
        try:
            key = base64.b64decode(encoding_aes_key + "=")
        except (ValueError, TypeError) as exc:
            raise WeComCryptoError("WECOM_AES_KEY 不是合法 base64") from exc
        if len(key) != 32:
            raise WeComCryptoError("WECOM_AES_KEY 解析后不是 32 字节")
        if not (receive_id or "").strip():
            # receive_id（corpId）缺失时不放行：否则任何企业的合法密文都能进来
            raise WeComCryptoError("WECOM_CORP_ID 未配置")
        self._token = token
        self._key = key
        self._iv = key[:16]
        self._receive_id = receive_id.strip()

    # ---------------------------------------------------------------- 签名
    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        items: List[str] = sorted([self._token, str(timestamp or ""), str(nonce or ""), str(encrypt or "")])
        return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()  # noqa: S324 企微规范固定 sha1

    def verify(self, msg_signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
        provided = (msg_signature or "").strip().lower()
        if not provided or not encrypt:
            return False
        return hmac.compare_digest(self.signature(timestamp, nonce, encrypt), provided)

    # ---------------------------------------------------------------- 解密
    def decrypt(self, encrypt: str) -> str:
        raw = (encrypt or "").strip()
        if not raw:
            raise WeComCryptoError("密文为空")
        if len(raw) > MAX_CIPHER_BYTES:
            raise WeComCryptoError("密文过大")
        try:
            cipher_bytes = base64.b64decode(raw, validate=True)
        except (ValueError, TypeError) as exc:
            raise WeComCryptoError("密文不是合法 base64") from exc
        if len(cipher_bytes) % BLOCK_SIZE != 0:
            raise WeComCryptoError("密文长度非法")

        decryptor = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).decryptor()
        plain = _pkcs7_unpad(decryptor.update(cipher_bytes) + decryptor.finalize())
        if len(plain) < 20:
            raise WeComCryptoError("明文结构非法")
        msg_len = struct.unpack("!I", plain[16:20])[0]
        if msg_len < 0 or 20 + msg_len > len(plain):
            raise WeComCryptoError("明文长度字段非法")
        msg = plain[20 : 20 + msg_len]
        receive_id = plain[20 + msg_len :]
        if receive_id.decode("utf-8", "replace") != self._receive_id:
            raise WeComCryptoError("receive_id 与本企业 corpId 不一致")
        try:
            return msg.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WeComCryptoError("明文不是合法 UTF-8") from exc

    # ---------------------------------------------------------------- 加密
    def encrypt(self, msg: str) -> str:
        """只用于本地联调/测试自证（回包企微要求明文，不需要加密）。"""
        body = (msg or "").encode("utf-8")
        content = os.urandom(16) + struct.pack("!I", len(body)) + body + self._receive_id.encode("utf-8")
        encryptor = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).encryptor()
        cipher_bytes = encryptor.update(_pkcs7_pad(content)) + encryptor.finalize()
        return base64.b64encode(cipher_bytes).decode("ascii")
