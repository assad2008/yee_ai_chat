"""QWeather (和风天气) authentication helpers.

The public API accepts two kinds of credentials:

* **API Key** – sent in the ``X-QW-Api-Key`` request header.
* **Ed25519 JWT** – sent as ``Authorization: Bearer <token>``.  The token is
  signed locally with the project's Ed25519 private key (PKCS#8, PEM or plain
  Base64).  ``kid`` is the KeyID shown in the QWeather console and ``sub`` is
  the Project ID.  Tokens are cached and re-signed shortly before they expire.

Reference: https://dev.qweather.com/docs/configuration/authentication/

本模块只负责和风天气的凭证处理：加载 Ed25519 私钥、按 JWT 规范签名，并缓存
短期 token；API Key 方式不需要经过这里的任何代码。
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any

# cryptography 是可选依赖：缺失时仅禁用 JWT 方式，API Key 方式仍可工作。
try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    _CRYPTO_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - optional dependency
    serialization = None  # type: ignore[assignment]
    Ed25519PrivateKey = None  # type: ignore[assignment]
    _CRYPTO_ERROR = exc


def b64url(data: bytes) -> str:
    """Base64url-encode without padding, as required by JWT (RFC 7515).

    JWT 要求 base64url 且去掉尾部“=”，因此不能直接使用标准 base64。
    """
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_ed25519_private_key(text: str) -> "Ed25519PrivateKey":
    """Load an Ed25519 private key from PEM or Base64-encoded PKCS#8 DER.

    同时兼容 PEM 文本和去掉换行的裸 Base64（PKCS#8 DER）；格式非法、缺少
    依赖或密钥类型不对时抛出 ValueError。
    """
    if serialization is None or Ed25519PrivateKey is None:
        raise ValueError(
            "缺少 cryptography 依赖，无法使用和风天气 JWT；"
            "请执行 pip install cryptography，或改用 QWEATHER_API_KEY"
        ) from _CRYPTO_ERROR

    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("和风天气私钥为空")

    if "BEGIN" in cleaned:
        # 带 PEM 头的文本按完整 PEM 解析。
        key: Any = serialization.load_pem_private_key(
            cleaned.encode("ascii"), password=None
        )
    else:
        # 裸 Base64 先去掉空白并补齐“=”填充，再做严格解码。
        raw = "".join(cleaned.split())
        raw += "=" * (-len(raw) % 4)
        try:
            der = base64.b64decode(raw, validate=True)
        except ValueError as exc:
            raise ValueError("和风天气私钥不是合法的 Base64") from exc
        key = serialization.load_der_private_key(der, password=None)

    # 和风天气只接受 Ed25519 密钥，RSA/ECDSA 在这里直接拒绝。
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("和风天气私钥不是 Ed25519 PKCS#8")
    return key


class QWeatherJwtAuth:
    """Signs and caches QWeather Bearer JWT tokens with Ed25519.

    线程安全地用 Ed25519 私钥签发和风天气 Bearer JWT，并在过期前自动续签。
    """

    def __init__(
        self,
        private_key: str,
        kid: str,
        project_id: str,
        token_ttl: int = 3600,
    ) -> None:
        kid = (kid or "").strip()
        project_id = (project_id or "").strip()
        if not kid or not project_id:
            raise ValueError("和风天气 JWT 需要 KeyID (kid) 和 ProjectID (sub)")

        self._key = load_ed25519_private_key(private_key)
        self._kid = kid
        self._project_id = project_id
        # QWeather rejects tokens valid for more than 24 hours.
        # token 有效期夹在 300~86400 秒（5 分钟~24 小时）之间。
        self._ttl = max(300, min(int(token_ttl or 3600), 86400))
        self._token = ""
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def headers(self) -> dict[str, str]:
        """Return the Authorization header, refreshing the token if needed.

        取 token 时加锁；距过期不足 60 秒就重新签发，避免请求途中失效。
        """
        with self._lock:
            now = time.time()
            if not self._token or now >= self._expires_at - 60:
                self._token, self._expires_at = self._issue(now)
            return {"Authorization": f"Bearer {self._token}"}

    def _issue(self, now: float) -> tuple[str, float]:
        """生成并签名一枚新的 JWT，返回 token 与过期时间（秒）。"""
        # iat 回拨 30 秒，容忍设备与和风天气服务器之间的时钟偏差。
        issued_at = int(now) - 30
        expires_at = int(now) + self._ttl
        # JWT 头部与载荷使用紧凑 JSON（无空格）编码后再做 base64url。
        header = b64url(
            json.dumps(
                {"alg": "EdDSA", "kid": self._kid}, separators=(",", ":")
            ).encode("utf-8")
        )
        payload = b64url(
            json.dumps(
                {"sub": self._project_id, "iat": issued_at, "exp": expires_at},
                separators=(",", ":"),
            ).encode("utf-8")
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        # Ed25519 直接对“header.payload”的 ASCII 串签名，无需预先哈希。
        signature = b64url(self._key.sign(signing_input))
        return f"{header}.{payload}.{signature}", float(expires_at)
