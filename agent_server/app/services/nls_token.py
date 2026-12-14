"""Alibaba Cloud NLS access-token provider (CreateToken, cached).

Uses the official SDK when installed; otherwise falls back to a small
HMAC-SHA1 RPC signer so the service can run without the SDK.

中文职责：向阿里云申请并缓存 NLS 访问 Token，供 ASR/TTS 复用；优先走官方
SDK，未安装或调用失败时退回本地 HMAC-SHA1 签名实现，保证没有 SDK 也能运行。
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
    """按 RFC 3986 做百分号编码，仅保留 ``~`` 不被转义（阿里云 RPC 要求）。"""
    return quote(str(value), safe="~")


class NLSTokenError(RuntimeError):
    """Token 获取失败（网络、HTTP 状态或返回格式异常）的统一异常。"""
    pass


class NLSTokenProvider:
    """Fetch and cache the NLS token.

    The token is valid for ~24-36 h. We refresh 60 s before ExpireTime.

    中文：进程内缓存 Token 与过期时间，并发调用通过 ``asyncio.Lock`` 串行化，
    保证同一时刻只创建一次 Token；提前 60 s 主动刷新，避免请求边界过期。
    """

    def __init__(self, settings: Settings):
        """初始化进程内缓存与互斥锁；首次 ``get_token`` 时才真正请求 Token。"""
        self._settings = settings
        self._lock = asyncio.Lock()
        self._token: str = ""
        self._expire_at: float = 0.0

    def _fetch_blocking(self) -> tuple[str, float]:
        """优先用官方 SDK，未安装或调用失败时退回手写签名实现。"""
        if AcsClient is not None and CommonRequest is not None:
            try:
                return self._fetch_sdk()
            except Exception as exc:
                logger.warning("NLS SDK CreateToken failed, trying manual signer: %s", exc)
        return self._fetch_manual()

    def _fetch_sdk(self) -> tuple[str, float]:
        """通过 ``aliyunsdkcore`` 的 CommonRequest 调用 CreateToken 接口。"""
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
        """按阿里云 RPC 签名规则手工构造 CreateToken 请求（SDK 缺失时的兜底）。

        返回 ``(token, expire_at)``；网络或状态码异常抛 ``NLSTokenError``。
        """
        # 公共参数必须齐全：随机串防重放，时间戳为 UTC。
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
        # 先按参数名 ASCII 升序拼接，再整体做一次百分号编码得到规范化串。
        canonical = "&".join(
            f"{_percent_encode(key)}={_percent_encode(value)}"
            for key, value in sorted(params.items())
        )
        # 待签名串 = HTTP 方法 + 编码后的路径“/” + 编码后的规范化参数。
        string_to_sign = "POST&%2F&" + _percent_encode(canonical)
        # RPC 签名的密钥固定为 AccessKeySecret 再加一个“&”。
        digest = hmac.new(
            (self._settings.aliyun_access_key_secret + "&").encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        params["Signature"] = base64.b64encode(digest).decode("utf-8")

        # 签名随表单一起提交，鉴权信息全部落在请求体中而不是请求头。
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
        """解析响应中的 ``Token.Id`` 与 ``ExpireTime``（Unix 秒），缺 Token 时抛错。"""
        token_info = data.get("Token") or {}
        token = str(token_info.get("Id") or "")
        expire = float(token_info.get("ExpireTime") or 0)
        if not token:
            raise NLSTokenError(f"CreateToken returned no token: {data!r}")
        return token, expire

    async def get_token(self) -> str:
        """返回可用 Token；过期前 60 s 主动刷新，双检锁保证只刷新一次。

        网络/签名失败会抛 ``NLSTokenError``，调用方通常据此降级到 Mock 或报错。
        """
        now = time.time()
        # 提前 60 s 视为过期，留出网络与下游请求的耗时。
        if self._token and now < self._expire_at - 60:
            return self._token

        async with self._lock:
            now = time.time()
            # 等锁期间可能已被其他协程刷新，进入临界区后需再次检查。
            if self._token and now < self._expire_at - 60:
                return self._token

            # 同步 SDK/httpx 调用放到线程池，避免阻塞事件循环。
            token, expire_at = await asyncio.to_thread(self._fetch_blocking)
            self._token = token
            self._expire_at = expire_at
            logger.info(
                "NLS token refreshed: expires_in=%ds",
                max(0, int(expire_at - now)),
            )
            return token

    def invalidate(self) -> None:
        """作废本地缓存，下次 ``get_token`` 会重新创建 Token（用于 40000001 场景）。"""
        self._token = ""
        self._expire_at = 0.0
