"""QWeather (和风天气) authentication helpers.

The public API accepts two kinds of credentials:

* **API Key** – sent in the ``X-QW-Api-Key`` request header.
* **Ed25519 JWT** – sent as ``Authorization: Bearer <token>``.  The token is
  signed locally with the project's Ed25519 private key (PKCS#8, PEM or plain
  Base64).  ``kid`` is the KeyID shown in the QWeather console and ``sub`` is
  the Project ID.  Tokens are cached and re-signed shortly before they expire.

Reference: https://dev.qweather.com/docs/configuration/authentication/
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    _CRYPTO_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - optional dependency
    serialization = None  # type: ignore[assignment]
    Ed25519PrivateKey = None  # type: ignore[assignment]
    _CRYPTO_ERROR = exc


def b64url(data: bytes) -> str:
    """Base64url-encode without padding, as required by JWT (RFC 7515)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_ed25519_private_key(text: str) -> "Ed25519PrivateKey":
    """Load an Ed25519 private key from PEM or Base64-encoded PKCS#8 DER."""
    if serialization is None or Ed25519PrivateKey is None:
        raise ValueError(
            "缺少 cryptography 依赖，无法使用和风天气 JWT；"
            "请执行 pip install cryptography，或改用 QWEATHER_API_KEY"
        ) from _CRYPTO_ERROR

    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("和风天气私钥为空")

    if "BEGIN" in cleaned:
        key: Any = serialization.load_pem_private_key(
            cleaned.encode("ascii"), password=None
        )
    else:
        raw = "".join(cleaned.split())
        raw += "=" * (-len(raw) % 4)
        try:
            der = base64.b64decode(raw, validate=True)
        except ValueError as exc:
            raise ValueError("和风天气私钥不是合法的 Base64") from exc
        key = serialization.load_der_private_key(der, password=None)

    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("和风天气私钥不是 Ed25519 PKCS#8")
    return key


class QWeatherJwtAuth:
    """Signs and caches QWeather Bearer JWT tokens with Ed25519."""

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
        self._ttl = max(300, min(int(token_ttl or 3600), 86400))
        self._token = ""
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def headers(self) -> dict[str, str]:
        """Return the Authorization header, refreshing the token if needed."""
        with self._lock:
            now = time.time()
            if not self._token or now >= self._expires_at - 60:
                self._token, self._expires_at = self._issue(now)
            return {"Authorization": f"Bearer {self._token}"}

    def _issue(self, now: float) -> tuple[str, float]:
        issued_at = int(now) - 30
        expires_at = int(now) + self._ttl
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
        signature = b64url(self._key.sign(signing_input))
        return f"{header}.{payload}.{signature}", float(expires_at)
