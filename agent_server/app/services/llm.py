"""OpenAI-compatible LLM client with optional function-calling tools.

Supports Alibaba DashScope Qwen, DeepSeek, OpenAI and Ollama.  The tool loop is
kept in this client because every provider uses the same OpenAI-compatible
``tools`` / ``tool_calls`` format.

中文职责：以 OpenAI 兼容协议对接 DashScope / DeepSeek / OpenAI / Ollama，
封装流式与非流式请求、``tools`` 多轮调用、thinking 开关下发与错误重试；
不负责模型选择策略与业务提示词拼装。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from ..core.privacy import redact_for_log
from ..core.settings import Settings

logger = logging.getLogger(__name__)

# 工具执行器：入参为工具名与原始 arguments（JSON 字符串或已解析对象），返回文本结果。
ToolRunner = Callable[[str, str | dict | None], Awaitable[str]]
# 工具调用开始时的活动回调，用于刷新等待超时等外部状态。
ActivityCallback = Callable[[], Awaitable[None]]
# 流式文本前缀回调：每次收到增量后回调完整前缀，便于尽早触发分句。
PrefixCallback = Callable[[str], None]
# 流式增量文本回调：每收到一个 delta 就回调该片段。
TextCallback = Callable[[str], None]


class LLMError(RuntimeError):
    """LLM 请求或响应异常的统一类型；上层据此给出兜底回复或提示。"""
    pass


@dataclass(slots=True)
class LLMAnswer:
    """一次 LLM 答复：最终文本、可选思考内容，以及结束/截断状态。"""

    text: str
    # 部分厂商（DeepSeek/Qwen）思考模式下返回的推理文本，不进入 TTS。
    reasoning_content: str | None = None
    finish_reason: str = ""
    truncated: bool = False


def _request_body(
    settings: Settings,
    messages: list[dict],
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
) -> dict:
    """按厂商组装 OpenAI 兼容请求体：模型、消息、采样参数与思考开关。

    ``tools`` 非空时才附带工具定义；``tool_choice`` 由调用方在最后一轮传
    ``"none"``，用于强制模型给出最终答复。
    """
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
    # 中文：因此这里总是显式下发开关，默认关闭以降低首字延迟。
    if settings.llm_provider == "deepseek" and model.startswith("deepseek"):
        body["thinking"] = {"type": "enabled" if settings.llm_thinking else "disabled"}
    # DashScope 的 qwen3 系列改用 enable_thinking 布尔字段，语义与上者不同。
    elif settings.llm_provider == "dashscope" and model.startswith(("qwen3", "qwen-3")):
        body["enable_thinking"] = bool(settings.llm_thinking)
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    return body


class OpenAICompatibleLLM:
    """OpenAI 兼容协议的 LLM 客户端，同时支持流式与非流式返回。

    ``_no_stream`` 缓存已确认不支持 SSE 的 (base_url, model)，后续直接走
    非流式，避免每次请求都白付一次失败探测。可注入外部
    ``httpx.AsyncClient`` 以复用连接池或便于测试。
    """

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        """保存配置并初始化连接池；SSE 降级记录初始为空。"""
        self._settings = settings
        self._no_stream: set[tuple[str, str]] = set()
        self._client = client or httpx.AsyncClient(
            timeout=settings.llm_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def chat(
        self, messages: list[dict], *, settings: Settings | None = None
    ) -> str:
        """只要文本的便捷入口，等价于 ``chat_with_tools`` 后取 ``text``。"""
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
        deadline_at: float | None = None,
    ) -> LLMAnswer:
        """完成一次（可能多轮的）对话，可按需执行工具调用。

        ``tools`` 与 ``tool_runner`` 同时提供时才会把工具暴露给模型；每一轮
        把助手消息与工具结果回填到副本会话，最后一轮用 ``tool_choice="none"``
        强制给出文本答复。``on_prefix`` / ``on_text`` 打开时优先使用 SSE 流式
        请求，把增量内容实时回调给调用方（通常用于 TTS 提前出声）。
        返回 ``LLMAnswer``；网络或协议错误、空内容抛 ``LLMError``。
        """
        current = settings or self._settings
        headers = {"Content-Type": "application/json"}
        # 本地 Ollama 等无鉴权服务允许 api_key 为空。
        if current.llm_api_key:
            headers["Authorization"] = f"Bearer {current.llm_api_key}"

        # 复制一份消息列表，工具轮次只改副本，避免污染调用方历史。
        conversation = [dict(message) for message in messages]
        active_tools = tools if (tools and tool_runner is not None) else None
        # Keep at least one final request that cannot call another tool.
        # 最多 6 轮，且最后一轮禁止再调工具，保证一定能拿到文本。
        max_rounds = max(1, min(int(current.tool_max_rounds or 1), 6))

        for round_index in range(max_rounds):
            if deadline_at is not None and time.monotonic() >= deadline_at:
                raise LLMError("LLM deadline exceeded")
            force_answer = active_tools is not None and round_index == max_rounds - 1
            body = _request_body(
                current,
                conversation,
                active_tools,
                "none" if force_answer else None,
            )
            use_stream = (
                (on_prefix is not None or on_text is not None)
                and (current.llm_base_url, current.llm_model) not in self._no_stream
            )
            remaining = (
                max(0.05, deadline_at - time.monotonic())
                if deadline_at is not None
                else None
            )
            try:
                async with asyncio.timeout(remaining):
                    if use_stream:
                        message = await self._stream_chat(
                            headers, body, current, on_prefix, on_text
                        )
                    else:
                        message = await self._post_chat(headers, body, current)
            except TimeoutError as exc:
                raise LLMError("LLM deadline exceeded") from exc

            content = message.get("content")
            reasoning = message.get("reasoning_content")
            tool_calls = message.get("tool_calls") or []
            finish_reason = str(message.get("finish_reason") or "")
            truncated = finish_reason == "length"

            if not tool_calls:
                # 没有工具调用即最终答复；空内容按失败处理，避免下游播报空串。
                text = str(content or "").strip()
                if not text:
                    raise LLMError("LLM returned empty content")
                if reasoning:
                    logger.info(
                        "LLM thinking enabled (%d chars of reasoning), "
                        "disable it in the admin page for lower latency",
                        len(str(reasoning)),
                    )
                if truncated:
                    logger.warning("LLM answer truncated (finish_reason=length)")
                logger.info("LLM ok: %r", redact_for_log(text, 80))
                return LLMAnswer(
                    text=text,
                    reasoning_content=str(reasoning) if reasoning else None,
                    finish_reason=finish_reason,
                    truncated=truncated,
                )

            if active_tools is None:
                # 配置错误：模型要求调用工具，但调用方没有提供执行器。
                raise LLMError("LLM requested tools but no tool runner is configured")
            if force_answer:
                # 最后一轮已用 tool_choice=none，模型仍返回调用属于不守约束。
                raise LLMError("LLM kept calling tools after tool_choice=none")

            # Filter out malformed tool calls (missing id/name or truncated JSON)
            # before appending to history so every call in assistant.tool_calls
            # has a paired role="tool" message.
            valid_calls: list[dict[str, Any]] = []
            for call in tool_calls:
                call_id = str(call.get("id") or "")
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments = function.get("arguments")
                if not call_id or not name:
                    logger.warning("ignoring malformed tool call: %r", call)
                    continue
                if isinstance(arguments, str) and arguments.strip():
                    try:
                        parsed = json.loads(arguments)
                        if not isinstance(parsed, dict):
                            logger.warning("ignoring non-object tool args: %s", name)
                            continue
                    except json.JSONDecodeError:
                        logger.warning("ignoring truncated tool call JSON: %s", name)
                        continue
                valid_calls.append(call)

            if not valid_calls:
                # No executable calls remained (e.g. truncated tool_calls JSON).
                text = str(content or "").strip()
                if text:
                    return LLMAnswer(
                        text=text,
                        reasoning_content=str(reasoning) if reasoning else None,
                        finish_reason=finish_reason or "length",
                        truncated=True,
                    )
                raise LLMError("LLM returned only malformed or truncated tool calls")

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": content or "",
                "tool_calls": valid_calls,
            }
            if reasoning:
                assistant_message["reasoning_content"] = reasoning
            conversation.append(assistant_message)

            for call in valid_calls:
                call_id = str(call.get("id") or "")
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments = function.get("arguments")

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
                    result = json.dumps({"ok": False, "error": "工具执行失败", "code": "error"}, ensure_ascii=False)
                logger.info("LLM tool result %s: %s", name, redact_for_log(str(result), 160))
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": result,
                    }
                )

        # 轮次耗尽仍没有文本答复，说明模型始终在调用工具。
        raise LLMError("LLM did not produce a final answer")

    async def _stream_chat(
        self,
        headers: dict,
        body: dict,
        settings: Settings,
        on_prefix: PrefixCallback | None,
        on_text: TextCallback | None = None,
    ) -> dict:
        """Consume OpenAI-compatible SSE. Never send reasoning/tool arguments to TTS.

        中文：逐行解析 ``data:`` 事件，只把 delta.content 交给播放侧；思考内容
        与工具参数仅用于组装消息。网关不支持流式时自动降级为非流式请求。
        """
        content = ""
        reasoning = []
        calls: dict[int, dict] = {}
        finished = False
        finish_reason = ""
        try:
            async with self._client.stream(
                "POST", settings.llm_base_url, json={**body, "stream": True}, headers=headers
            ) as response:
                if response.status_code in (400, 405, 415, 422, 501):
                    logger.info("Streaming unsupported, using non-streaming chat")
                    if response.status_code in (405, 415, 501):
                        self._no_stream.add((settings.llm_base_url, settings.llm_model))
                elif response.status_code >= 500:
                    logger.warning("Streaming HTTP %d, retrying without SSE", response.status_code)
                elif response.status_code != 200:
                    raise LLMError(f"LLM HTTP {response.status_code}")
                elif "application/json" in response.headers.get("content-type", ""):
                    data = json.loads(await response.aread())
                    choice = data["choices"][0]
                    msg = dict(choice["message"])
                    msg["finish_reason"] = str(choice.get("finish_reason") or "")
                    return msg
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
                            finish_reason = str(choice["finish_reason"])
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
                            "finish_reason": finish_reason,
                        }
                    if content or calls:
                        raise LLMError("Incomplete LLM response")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            if content or calls:
                # 已回调过内容时不能重发请求，否则 TTS 会重复播报同一句。
                raise LLMError("Interrupted LLM stream") from exc
            logger.warning("Streaming unavailable, retrying JSON: %s", type(exc).__name__)
        return await self._post_chat(headers, body, settings)

    async def _post_chat(
        self, headers: dict, body: dict, settings: Settings | None = None
    ) -> dict:
        """非流式 POST，是流式不可用时的兜底路径。

        网络错误与 5xx 各重试一次；4xx、响应格式错误与业务错误直接抛
        ``LLMError``，成功时返回 ``choices[0].message`` 字典。
        """
        current = settings or self._settings
        # 只对网络错误与 5xx 重试一次，避免重复计费或产生重复副作用。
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
                    # 部分网关以 200 + error 字段返回业务失败。
                    raise LLMError(f"LLM error: {str(data.get('error'))[:300]}")
                choice = data["choices"][0]
                message = choice["message"]
                if isinstance(message, dict):
                    message = dict(message)
                    message["finish_reason"] = str(choice.get("finish_reason") or "")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise LLMError(
                    f"LLM response format invalid: {response.text[:300]}"
                ) from exc
            if not isinstance(message, dict):
                # 兼容网关可能把 message 序列化成字符串，这里显式校验。
                raise LLMError("LLM response message is not an object")
            return message

        # 两轮都失败（网络错误或 5xx）才会走到这里。
        raise LLMError("LLM request failed")

    async def aclose(self) -> None:
        """关闭底层 HTTP 连接池。"""
        await self._client.aclose()


class MockLLM:
    """本地 Mock：不访问任何 API，用固定话术让无 Key 环境也能跑通链路。"""

    async def chat(self, messages: list[dict], **_kwargs) -> str:
        """回显最后一条 user 消息；没有用户消息时返回固定问候语。"""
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
        """Mock 不实现工具循环，忽略工具参数直接返回文本。"""
        return LLMAnswer(text=await self.chat(messages))

    async def aclose(self) -> None:
        """Mock 不持有连接，无需释放。"""
        return None
