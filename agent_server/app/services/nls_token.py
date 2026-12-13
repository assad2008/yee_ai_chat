"""Alibaba Cloud NLS access-token provider (CreateToken, cached).

Uses the official SDK when installed; otherwise falls back to a small
HMAC-SHA1 RPC signer so the service can run without the SDK.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from ..core.settings import Settings

logger = logging.getLogger(__name__)

try:
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest
except ImportError:  # pragma: no cover - manual signer is used instead
    AcsClient = None
    CommonRequest = None


def _percent_encode(value: str) -> str:
    return quote(str(value), safe="~")


class NLSTokenError(RuntimeError):
    pass


class NLSTokenProvider:
    """Fetch and cache the NLS token.

    The token is valid for ~24-36 h. We refresh 60 s before ExpireTime.
    """

    def __init__(self, settings: Settings):
        self._settings = settings
        self._lock = asyncio.Lock()
        self._token: str = ""
        self._expire_at: float = 0.0

    def _fetch_blocking(self) -> tuple[str, float]:
        if AcsClient is not None and CommonRequest is not None:
            try:
                return self._fetch_sdk()
            except Exception as exc:
                logger.warning("NLS SDK CreateToken failed, trying manual signer: %s", exc)
        return self._fetch_manual()

    def _fetch_sdk(self) -> tuple[str, float]:
        client = AcsClient(
            self._settings.aliyun_access_key_id,
            self._settings.aliyun_access_key_secret,
            self._settings.nls_region,
        )
        request = CommonRequest()
        request.set_method("POST")
        request.set_protocol_type("https")
        request.set_domain(self._settings.nls_token_domain)
        request.set_version(self._settings.nls_token_version)
        request.set_action_name("CreateToken")
        if hasattr(request, "set_accept_format"):
            request.set_accept_format("json")

        raw = client.do_action_with_exception(request)
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        return self._parse_token(data)

    def _fetch_manual(self) -> tuple[str, float]:
        params = {
            "Action": "CreateToken",
            "Version": self._settings.nls_token_version,
            "Format": "JSON",
            "RegionId": self._settings.nls_region,
            "AccessKeyId": self._settings.aliyun_access_key_id,
            "SignatureMethod": "HMAC-SHA1",
            "SignatureVersion": "1.0",
            "SignatureNonce": uuid.uuid4().hex,
            "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        canonical = "&".join(
            f"{_percent_encode(key)}={_percent_encode(value)}"
            for key, value in sorted(params.items())
        )
        string_to_sign = "POST&%2F&" + _percent_encode(canonical)
        digest = hmac.new(
            (self._settings.aliyun_access_key_secret + "&").encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        params["Signature"] = base64.b64encode(digest).decode("utf-8")

        url = f"https://{self._settings.nls_token_domain}/"
        try:
            response = httpx.post(
                url,
                data=params,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=self._settings.nls_timeout,
            )
        except httpx.HTTPError as exc:
            raise NLSTokenError(f"CreateToken network error: {exc}") from exc

        if response.status_code != 200:
            raise NLSTokenError(
                f"CreateToken HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise NLSTokenError(
                f"CreateToken returned non-JSON: {response.text[:300]}"
            ) from exc
        return self._parse_token(data)

    @staticmethod
    def _parse_token(data: dict) -> tuple[str, float]:
        token_info = data.get("Token") or {}
        token = str(token_info.get("Id") or "")
        expire = float(token_info.get("ExpireTime") or 0)
        if not token:
            raise NLSTokenError(f"CreateToken returned no token: {data!r}")
        return token, expire

    async def get_token(self) -> str:
        now = time.time()
        if self._token and now < self._expire_at - 60:
            return self._token

        async with self._lock:
            now = time.time()
            if self._token and now < self._expire_at - 60:
                return self._token

            token, expire_at = await asyncio.to_thread(self._fetch_blocking)
            self._token = token
            self._expire_at = expire_at
            logger.info(
                "NLS token refreshed: expires_in=%ds",
                max(0, int(expire_at - now)),
            )
            return token

    def invalidate(self) -> None:
        self._token = ""
        self._expire_at = 0.0
