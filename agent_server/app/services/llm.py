"""OpenAI-compatible LLM client with optional function-calling tools.

Supports Alibaba DashScope Qwen, DeepSeek, OpenAI and Ollama.  The tool loop is
kept in this client because every provider uses the same OpenAI-compatible
``tools`` / ``tool_calls`` format.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from ..core.privacy import redact_for_log
from ..core.settings import Settings

logger = logging.getLogger(__name__)

ToolRunner = Callable[[str, str | dict | None], Awaitable[str]]
ActivityCallback = Callable[[], Awaitable[None]]
PrefixCallback = Callable[[str], None]
TextCallback = Callable[[str], None]


class LLMError(RuntimeError):
    pass


@dataclass(slots=True)
class LLMAnswer:
    text: str
    reasoning_content: str | None = None


def _request_body(
    settings: Settings,
    messages: list[dict],
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> dict:
    body = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": settings.llm_temperature,
        "max_tokens": settings.llm_max_tokens,
        "stream": False,
    }
    model = settings.llm_model.lower()
    # DeepSeek enables thinking by default for deepseek-flash / deepseek-v4-pro.
    # Send the explicit toggle so the default is "off" and the admin page can
    # turn it back on without changing models.
    if settings.llm_provider == "deepseek" and model.startswith("deepseek"):
        body["thinking"] = {"type": "enabled" if settings.llm_thinking else "disabled"}
    elif settings.llm_provider == "dashscope" and model.startswith(("qwen3", "qwen-3")):
        body["enable_thinking"] = bool(settings.llm_thinking)
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    return body


class OpenAICompatibleLLM:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._settings = settings
        self._no_stream: set[tuple[str, str]] = set()
        self._client = client or httpx.AsyncClient(
            timeout=settings.llm_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def chat(
        self, messages: list[dict], *, settings: Settings | None = None
    ) -> str:
        answer = await self.chat_with_tools(messages, settings=settings)
        return answer.text

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_runner: ToolRunner | None = None,
        activity_callback: ActivityCallback | None = None,
        *,
        settings: Settings | None = None,
        on_prefix: PrefixCallback | None = None,
        on_text: TextCallback | None = None,
    ) -> LLMAnswer:
        current = settings or self._settings
        headers = {"Content-Type": "application/json"}
        if current.llm_api_key:
            headers["Authorization"] = f"Bearer {current.llm_api_key}"

        conversation = [dict(message) for message in messages]
        active_tools = tools if (tools and tool_runner is not None) else None
        # Keep at least one final request that cannot call another tool.
        max_rounds = max(1, min(int(current.tool_max_rounds or 1), 6))

        for round_index in range(max_rounds):
            force_answer = active_tools is not None and round_index == max_rounds - 1
            body = _request_body(
                current,
                conversation,
                active_tools,
                "none" if force_answer else None,
            )
            if (
                (on_prefix is not None or on_text is not None)
                and (current.llm_base_url, current.llm_model) not in self._no_stream
            ):
                message = await self._stream_chat(
                    headers, body, current, on_prefix, on_text
                )
            else:
                message = await self._post_chat(headers, body, current)

            content = message.get("content")
            reasoning = message.get("reasoning_content")
            tool_calls = message.get("tool_calls") or []

            if not tool_calls:
                text = str(content or "").strip()
                if not text:
                    raise LLMError("LLM returned empty content")
                if reasoning:
                    logger.info(
                        "LLM thinking enabled (%d chars of reasoning), "
                        "disable it in the admin page for lower latency",
                        len(str(reasoning)),
                    )
                logger.info("LLM ok: %r", redact_for_log(text, 80))
                return LLMAnswer(
                    text=text,
                    reasoning_content=str(reasoning) if reasoning else None,
                )

            if active_tools is None:
                raise LLMError("LLM requested tools but no tool runner is configured")
            if force_answer:
                raise LLMError("LLM kept calling tools after tool_choice=none")

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": content or "",
                "tool_calls": tool_calls,
            }
            # DeepSeek/Qwen thinking mode requires the reasoning of tool-call
            # steps to be passed back in subsequent requests.
            if reasoning:
                assistant_message["reasoning_content"] = reasoning
            conversation.append(assistant_message)

            for call in tool_calls:
                call_id = str(call.get("id") or "")
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments = function.get("arguments")
                if not call_id or not name:
                    logger.warning("ignoring malformed tool call: %r", call)
                    continue

                logger.info("LLM tool call %s(%s)", name, redact_for_log(str(arguments), 120))
                if activity_callback is not None:
                    try:
                        await activity_callback()
                    except Exception:
                        logger.exception("activity callback failed")
                try:
                    result = await tool_runner(name, arguments)
                except Exception:
                    logger.exception("tool runner failed for %s", name)
                    result = json.dumps({"error": "工具执行失败"}, ensure_ascii=False)
                logger.info("LLM tool result %s: %s", name, redact_for_log(str(result), 160))
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": result,
                    }
                )

        raise LLMError("LLM did not produce a final answer")

    async def _stream_chat(
        self,
        headers: dict,
        body: dict,
        settings: Settings,
        on_prefix: PrefixCallback | None,
        on_text: TextCallback | None = None,
    ) -> dict:
        """Consume OpenAI-compatible SSE. Never send reasoning/tool arguments to TTS."""
        content = ""
        reasoning = []
        calls: dict[int, dict] = {}
        finished = False
        try:
            async with self._client.stream(
                "POST", settings.llm_base_url, json={**body, "stream": True}, headers=headers
            ) as response:
                if response.status_code in (400, 405, 415, 422, 501):
                    # Some compatible gateways only implement JSON responses.
                    logger.info("Streaming unsupported, using non-streaming chat")
                    if response.status_code in (405, 415, 501):
                        self._no_stream.add((settings.llm_base_url, settings.llm_model))
                elif response.status_code >= 500:
                    logger.warning("Streaming HTTP %d, retrying without SSE", response.status_code)
                elif response.status_code != 200:
                    raise LLMError(f"LLM HTTP {response.status_code}")
                elif "application/json" in response.headers.get("content-type", ""):
                    data = json.loads(await response.aread())
                    return data["choices"][0]["message"]
                else:
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            finished = True
                            break
                        if not raw:
                            continue
                        event = json.loads(raw)
                        if event.get("error"):
                            raise LLMError("LLM stream returned an error")
                        if not event.get("choices"):
                            continue
                        choice = event["choices"][0]
                        delta = choice.get("delta") or {}
                        if choice.get("finish_reason"):
                            finished = True
                        if delta.get("reasoning_content"):
                            reasoning.append(delta["reasoning_content"])
                        for part in delta.get("tool_calls") or []:
                            index = int(part.get("index", 0))
                            call = calls.setdefault(index, {
                                "id": "", "type": "function",
                                "function": {"name": "", "arguments": ""},
                            })
                            if part.get("id"):
                                call["id"] = part["id"]
                            func = part.get("function") or {}
                            for key in ("name", "arguments"):
                                call["function"][key] += func.get(key) or ""
                        if delta.get("content"):
                            piece = delta["content"]
                            content += piece
                            if on_text is not None:
                                on_text(piece)
                            if not calls and on_prefix is not None:
                                on_prefix(content.lstrip())
                        if finished:
                            break
                    if finished:
                        return {
                            "content": content,
                            "reasoning_content": "".join(reasoning),
                            "tool_calls": [calls[i] for i in sorted(calls)],
                        }
                    if content or calls:
                        raise LLMError("Incomplete LLM response")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            if content or calls:
                raise LLMError("Interrupted LLM stream") from exc
            logger.warning("Streaming unavailable, retrying JSON: %s", type(exc).__name__)
        return await self._post_chat(headers, body, settings)

    async def _post_chat(
        self, headers: dict, body: dict, settings: Settings | None = None
    ) -> dict:
        current = settings or self._settings
        for attempt in range(2):
            try:
                response = await self._client.post(
                    current.llm_base_url, json=body, headers=headers
                )
            except httpx.HTTPError as exc:
                if attempt == 0:
                    logger.warning("LLM network error, retrying: %s", exc)
                    continue
                raise LLMError(f"LLM network error: {exc}") from exc

            if response.status_code >= 500 and attempt == 0:
                logger.warning("LLM HTTP %s, retrying", response.status_code)
                continue

            if response.status_code != 200:
                raise LLMError(
                    f"LLM HTTP {response.status_code}: {response.text[:300]}"
                )

            try:
                data = response.json()
                if isinstance(data, dict) and data.get("error"):
                    raise LLMError(f"LLM error: {str(data.get('error'))[:300]}")
                message = data["choices"][0]["message"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise LLMError(
                    f"LLM response format invalid: {response.text[:300]}"
                ) from exc
            if not isinstance(message, dict):
                raise LLMError("LLM response message is not an object")
            return message

        raise LLMError("LLM request failed")

    async def aclose(self) -> None:
        await self._client.aclose()


class MockLLM:
    async def chat(self, messages: list[dict], **_kwargs) -> str:
        last = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                last = str(message.get("content", ""))
                break
        if last:
            return f"我听到你说“{last}”。这是本地 Mock 回复。"
        return "你好呀，我是小艾。这是本地 Mock 回复。"

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_runner: ToolRunner | None = None,
        activity_callback: ActivityCallback | None = None,
        **_kwargs,
    ) -> LLMAnswer:
        return LLMAnswer(text=await self.chat(messages))

    async def aclose(self) -> None:
        return None
