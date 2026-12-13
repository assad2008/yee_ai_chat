"""DeepSeek Search API client used by the ``web_search`` tool.

DeepSeek's Chat Completions API also has a server-side ``deepseek_web_search``
tool, but the API rejects requests that declare it together with ordinary
function tools.  The standalone Search API is powered by the same DeepSeek
search engine and can be exposed as a normal function tool, so the model can
mix web search with the date/time, lunar and weather tools in one turn.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from ..core.settings import Settings

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"


class WebSearchError(RuntimeError):
    """A user-safe web-search failure."""


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


class DeepSeekWebSearch:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=settings.web_search_timeout,
            headers={"User-Agent": "bk7258-wss-agent/1.3"},
        )
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: str, count: int = 3) -> dict:
        query = " ".join(str(query or "").split())
        if not query:
            raise WebSearchError("搜索内容不能为空")
        query = query[:128]
        try:
            count = int(count or 3)
        except (TypeError, ValueError):
            count = 3
        count = max(1, min(count, 5))

        url = (self._settings.web_search_url or DEFAULT_SEARCH_URL).strip()
        headers = {
            "Authorization": f"Bearer {self._settings.web_search_api_key}",
            "Content-Type": "application/json",
        }
        payload = {"query": query, "count": count, "need_content": False}

        try:
            response = await self._client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise WebSearchError("联网搜索网络连接失败") from exc

        if response.status_code == 401:
            raise WebSearchError("联网搜索的 API Key 无效")
        if response.status_code == 402:
            raise WebSearchError("联网搜索账户余额不足")
        if response.status_code == 429:
            raise WebSearchError("联网搜索太频繁了，请稍后再试")
        if response.status_code >= 500:
            raise WebSearchError("联网搜索服务暂时不可用")
        if response.status_code != 200:
            raise WebSearchError(f"联网搜索返回 HTTP {response.status_code}")

        try:
            data = response.json()
        except ValueError as exc:
            raise WebSearchError("联网搜索返回了无效数据") from exc
        if not isinstance(data, dict):
            raise WebSearchError("联网搜索返回格式无效")

        results: list[dict] = []
        for item in (data.get("results") or [])[:count]:
            if not isinstance(item, dict):
                continue
            summary = item.get("summary") or item.get("snippet") or ""
            results.append(
                {
                    "title": _clip(item.get("title"), 100),
                    "url": _clip(item.get("url"), 300),
                    "site": _clip(item.get("site_name"), 60),
                    "date": _clip(item.get("date"), 30),
                    "summary": _clip(summary, 600),
                }
            )

        logger.info("web search %r -> %d results", query, len(results))
        return {
            "query": query,
            "results": results,
            "note": (
                "以上是联网搜索的结果摘要。请用简短口语回答，不要读出网址或列表符号。"
                if results
                else "没有找到相关结果，请换个说法或直接告诉用户暂时没查到。"
            ),
        }
