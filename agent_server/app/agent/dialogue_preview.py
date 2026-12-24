"""Isolated dry-run dialogue preview evaluator for the admin console.

中文职责：只使用纯规则路由、设备意图解析、安全评估与本地安全算术预演单句
请求；绝不访问真实设备、外部网络、大模型 API、会话库或运行配置。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import time
from dataclasses import replace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..core.protocol import SERVER_CONTROL_FEATURES
from ..core.privacy import redact_text
from ..core.prompt_stages import DEFAULT_STAGE_ID, STAGE_IDS, get_stage
from ..core.settings import Settings
from ..integrations.weather import WeatherError
from ..knowledge.calc import convert_units, evaluate_expression
from ..services.llm import LLMAnswer
from ..services.pipeline import AgentPipeline, ConnectionSession
from ..services.voice.turn_manager import TurnState
from .tools import ToolRegistry
from .mixed_intent import mixed_guard_reply
from .device_intent import detect_device_intent
from .router import decide_route
from .safety import assess_utterance

_DEFAULT_CATALOG: tuple[str, ...] = (
    "get_current_datetime",
    "get_lunar_date",
    "get_solar_term",
    "get_holiday",
    "calculate",
    "math_quiz",
    "get_culture_content",
    "poetry_recite",
    "idiom_game",
    "english_roleplay",
    "story_adventure",
    "riddle_game",
    "knowledge_quiz",
    "get_weather",
    "get_air_quality",
    "get_life_index",
    "get_weather_warning",
    "web_search",
)

_ZERO_SIDE_EFFECTS = {
    "device_commands_sent": 0,
    "external_calls": 0,
    "sessions_written": 0,
    "settings_modified": 0,
}


def _sanitize_arguments(args: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str):
            cleaned[str(key)] = redact_text(value)[:120]
        elif isinstance(value, (int, float, bool)) or value is None:
            cleaned[str(key)] = value
        else:
            cleaned[str(key)] = redact_text(str(value))[:120]
    return cleaned


def run_dialogue_preview(
    text: str,
    settings: Settings,
    *,
    stage_id: str | None = None,
    catalog_names: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate one utterance in strict dry-run mode with zero side effects."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("请输入模拟识别文本")
    if len(raw) > 200:
        raise ValueError("输入文本不能超过 200 个字符")

    chosen_stage = str(stage_id or settings.stage_id or DEFAULT_STAGE_ID).strip()
    if chosen_stage not in STAGE_IDS:
        raise ValueError(f"未知的角色模板：{chosen_stage}")
    stage = get_stage(chosen_stage)
    preview_id = f"dry-{uuid4().hex[:12]}"

    base = {
        "preview_id": preview_id,
        "dry_run": True,
        "stage_id": stage.id,
        "stage_name": stage.name,
        "query": redact_text(raw)[:200],
        "side_effects": dict(_ZERO_SIDE_EFFECTS),
    }

    # 1. Safety assessment (pure, no external calls).
    assessment = assess_utterance(raw, (), None)
    if assessment.level in {"S1", "S2", "S3"}:
        return {
            **base,
            "intent": "safety",
            "candidates": [],
            "decision": "blocked" if assessment.level in {"S2", "S3"} else "safety_notice",
            "reason_code": f"safety_{assessment.level.lower()}_{assessment.category or 'risk'}",
            "arguments": {},
            "needs_confirmation": False,
            "simulated": {
                "status": "simulated",
                "message": f"命中安全分级 {assessment.level}（{assessment.category or '通用保护'}），预演已拦截，不调用真实工具或设备。",
            },
        }

    # 2. Device intent check (pure parser, zero hardware command sent).
    guard = mixed_guard_reply(raw)
    if guard:
        return {
            **base, "intent": "device_control", "candidates": [],
            "decision": "clarify", "reason_code": "mixed_control_guard",
            "arguments": {}, "needs_confirmation": False,
            "simulated": {"status": "simulated", "message": guard},
        }
    device_intent = detect_device_intent(raw)
    if device_intent.decision == "deny" or (
        device_intent.decision == "chat"
        and any(w in raw for w in ("音量", "声音", "喇叭", "亮度", "屏幕", "静音", "灯"))
        and any(neg in raw for neg in ("没说", "不是要", "不要调", "别调", "不用调", "没让", "不想调"))
    ):
        return {
            **base,
            "intent": "device_control",
            "candidates": [],
            "decision": "chat",
            "reason_code": "negated_or_denied",
            "arguments": {},
            "needs_confirmation": False,
            "simulated": {
                "status": "simulated",
                "message": device_intent.reply or "识别为否定或非控制表述，不会下发任何设备指令。",
            },
        }
    if device_intent.decision == "clarify":
        return {
            **base,
            "intent": "device_control",
            "candidates": [device_intent.action] if device_intent.action else [],
            "decision": "clarify",
            "reason_code": "device_intent_clarify",
            "arguments": _sanitize_arguments(device_intent.params),
            "needs_confirmation": True,
            "simulated": {
                "status": "simulated",
                "message": device_intent.reply or "意图存在歧义，需要用户进一步确认。",
            },
        }
    if device_intent.decision == "execute":
        return {
            **base,
            "intent": "device_control",
            "candidates": [device_intent.action] if device_intent.action else [],
            "decision": "device_plan",
            "reason_code": f"device_control_{device_intent.action or 'plan'}",
            "arguments": _sanitize_arguments(device_intent.params),
            "needs_confirmation": bool(device_intent.action in {"reboot", "reset_all", "factory_reset"}),
            "simulated": {
                "status": "simulated",
                "message": f"模拟控制计划：{device_intent.action}（隔离预演模式，未向真实设备下发任何指令）。",
            },
        }

    # 3. Compute catalog & enabled/disabled state for tool routing.
    all_tools = list(catalog_names) if catalog_names else list(_DEFAULT_CATALOG)
    disabled = set(settings.disabled_tools or ())
    enabled_tools = (
        {name for name in all_tools if name not in disabled}
        if settings.tools_enabled
        else set()
    )

    # First check what the router would pick if all tools were available, so we
    # can accurately report `tool_disabled` when a matching tool is turned off.
    unfiltered_route = decide_route(raw, set(all_tools), query_plan_enabled=settings.query_plan_enabled)
    if unfiltered_route.kind == "direct" and unfiltered_route.tool_name:
        target_tool = unfiltered_route.tool_name
        if not settings.tools_enabled:
            return {
                **base,
                "intent": "tool",
                "candidates": [target_tool],
                "decision": "blocked",
                "reason_code": "tools_globally_disabled",
                "arguments": _sanitize_arguments(unfiltered_route.arguments),
                "needs_confirmation": False,
                "simulated": {
                    "status": "simulated",
                    "message": f"规则命中工具 `{target_tool}`，但全局工具总开关已关闭。",
                },
            }
        if target_tool not in enabled_tools:
            return {
                **base,
                "intent": "tool",
                "candidates": [target_tool],
                "decision": "blocked",
                "reason_code": "tool_disabled",
                "arguments": _sanitize_arguments(unfiltered_route.arguments),
                "needs_confirmation": False,
                "simulated": {
                    "status": "simulated",
                    "message": f"规则命中工具 `{target_tool}`，但该工具当前已在管理后台被禁用。",
                },
            }

        # Safe local arithmetic simulation only; NEVER call external network APIs.
        sim_msg = f"高置信直连计划：调用 `{target_tool}`（隔离预演，未触发真实外部请求）。"
        if target_tool == "calculate" and unfiltered_route.arguments:
            try:
                args = unfiltered_route.arguments
                if "expression" in args:
                    calc_res = evaluate_expression(str(args["expression"]))
                elif {"value", "from_unit", "to_unit"} <= set(args.keys()):
                    calc_res = convert_units(
                        args["value"], str(args["from_unit"]), str(args["to_unit"])
                    )
                else:
                    calc_res = None
                if isinstance(calc_res, dict) and calc_res.get("result") is not None:
                    sim_msg = f"本地安全计算预演结果：{calc_res.get('result')}（无设备指令、无外部调用）。"
            except Exception:
                pass
        elif target_tool in {"get_weather", "get_air_quality", "get_life_index", "get_weather_warning"}:
            city = (unfiltered_route.arguments or {}).get("city") or settings.default_city
            sim_msg = f"天气查询候选（城市：{city}）。预演模式不访问外部天气 API，不生成实时天气事实。"
        elif target_tool == "web_search":
            sim_msg = "联网搜索候选。预演模式不访问外部搜索服务。"

        return {
            **base,
            "intent": "tool",
            "candidates": [target_tool],
            "decision": "direct_tool",
            "reason_code": unfiltered_route.reason or target_tool,
            "arguments": _sanitize_arguments(unfiltered_route.arguments),
            "needs_confirmation": False,
            "simulated": {
                "status": "simulated",
                "message": sim_msg,
            },
        }

    # 4. Clarify / Model / Plain Chat
    if unfiltered_route.query_plan is not None:
        plan = unfiltered_route.query_plan
        call_rows = [
            {
                "name": call.name,
                "arguments": _sanitize_arguments(call.arguments),
                "needs": list(call.needs),
            }
            for call in plan.calls
        ]
        rejected: list[dict[str, str]] = []
        for call in plan.calls:
            if not settings.tools_enabled:
                rejected.append(
                    {"tool": call.name, "reason": "tools_globally_disabled"}
                )
            elif call.name not in enabled_tools:
                rejected.append({"tool": call.name, "reason": "tool_disabled"})
        candidate_names = list(
            dict.fromkeys(
                [*unfiltered_route.candidate_tools, *(row["name"] for row in call_rows)]
            )
        )
        needs_text = "、".join(plan.needs)
        dates = list(dict.fromkeys(p.target_date for p in getattr(plan, "plans", (plan,)) if p.target_date))
        target_date = dates[0] if len(dates) == 1 else None
        message = (
            f"只读查询计划（目标日 {'、'.join(dates) or '不需要日期'}）："
            f"覆盖 {needs_text or '无'}；隔离预演不请求外部天气或搜索，也不生成实时事实。"
        )
        if rejected:
            message += " 其中部分工具在当前配置下不可用。"
        return {
            **base,
            "intent": "tool" if candidate_names else "chat",
            "candidates": candidate_names,
            "decision": "query_plan",
            "reason_code": unfiltered_route.reason or "query_plan",
            "arguments": {
                "target_date": target_date,
                "needs": list(plan.needs),
                "calls": call_rows,
            },
            "needs_confirmation": False,
            "rejected_reasons": rejected,
            "simulated": {
                "status": "simulated",
                "message": message,
            },
        }
    if unfiltered_route.kind == "blocked":
        return {
            **base, "intent": "tool", "candidates": list(unfiltered_route.candidate_tools),
            "decision": "blocked", "reason_code": unfiltered_route.reason,
            "arguments": {}, "needs_confirmation": False,
            "simulated": {"status": "simulated", "message": unfiltered_route.reply},
        }
    if unfiltered_route.kind == "clarify":
        return {
            **base,
            "intent": "clarify",
            "candidates": list(unfiltered_route.candidate_tools),
            "decision": "clarify",
            "reason_code": unfiltered_route.reason or "clarify",
            "arguments": {},
            "needs_confirmation": True,
            "simulated": {
                "status": "simulated",
                "message": unfiltered_route.reply or "需要进一步澄清后才能决定下一步。",
            },
        }
    if unfiltered_route.kind == "model":
        cands = [t for t in unfiltered_route.candidate_tools if t in enabled_tools]
        return {
            **base,
            "intent": "tool" if cands else "chat",
            "candidates": list(unfiltered_route.candidate_tools),
            "decision": "model",
            "reason_code": unfiltered_route.reason or "needs_model_judgment",
            "arguments": {},
            "needs_confirmation": False,
            "simulated": {
                "status": "simulated",
                "message": "需要交由大模型进一步判断（预演模式不请求真实 LLM API）。",
            },
        }

    return {
        **base,
        "intent": "chat",
        "candidates": [],
        "decision": "chat",
        "reason_code": unfiltered_route.reason or "plain_chat",
        "arguments": {},
        "needs_confirmation": False,
        "simulated": {
            "status": "simulated",
            "message": "普通对话，将交由大模型回答（预演模式不请求真实 LLM API）。",
        },
    }


# ---------------------------------------------------------------------------
# Multi-turn isolated preview
# ---------------------------------------------------------------------------
_SEQUENCE_MAX_TURNS = 12
_SEQUENCE_MAX_TOTAL_S = 5.0
_SEQUENCE_FIXTURES = {
    "standard": {},
    "life_disabled": {"disabled_tools": ("get_life_index",)},
    "clothing_index_disabled": {"disabled_tools": ("get_life_index",)},
    "air_timeout": {"air_mode": "timeout"},
    "air_quality_timeout": {"air_mode": "timeout"},
    "device_timeout": {"control_mode": "timeout"},
    "control_timeout": {"control_mode": "timeout"},
    "device_reject": {"control_mode": "reject"},
    "weather_wrong_city": {"weather_city_override": "北京"},
    "weather_wrong_date": {"weather_date_offset_days": -1},
}


class _PreviewASR:
    def __init__(self) -> None:
        self.text = ""

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class _PreviewTTS:
    """One PCM frame per reply: enough to exercise playback without real-time pacing."""

    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class _PreviewWS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0
        self.closed = False

    async def send_text(self, text: str) -> None:
        try:
            event = json.loads(text)
        except (TypeError, ValueError):
            return
        if isinstance(event, dict):
            self.events.append(event)

    async def send_bytes(self, _data: bytes) -> None:
        self.frames += 1

    async def close(self) -> None:
        self.closed = True


class _PreviewSearch:
    async def search(self, query: str, count: int = 3) -> dict:
        return {
            "query": str(query)[:128],
            "count": int(count),
            "results": [],
            "simulated": True,
        }

    async def aclose(self) -> None:
        return None


class _PreviewWeather:
    """Deterministic weather fixture; never performs network I/O."""

    def __init__(
        self,
        *,
        now: dt.datetime,
        default_city: str,
        air_mode: str = "",
        weather_mode: str = "",
        city_override: str | None = None,
        date_offset_days: int = 0,
    ) -> None:
        self.now = now
        self.default_city = default_city or "西安"
        self.air_mode = air_mode
        self.weather_mode = weather_mode
        self.city_override = city_override
        self.date_offset_days = int(date_offset_days)
        self.calls: list[tuple[str, str, int]] = []

    def reset_turn(
        self,
        *,
        air_mode: str = "",
        weather_mode: str = "",
        city_override: str | None = None,
        date_offset_days: int = 0,
    ) -> None:
        self.air_mode = air_mode
        self.weather_mode = weather_mode
        self.city_override = city_override
        self.date_offset_days = int(date_offset_days)

    def _city(self, city: str | None) -> str:
        name = str(city or self.default_city).strip() or self.default_city
        return self.city_override or name

    async def get_weather(self, city: str | None, days: int) -> dict:
        name = self._city(city)
        self.calls.append(("get_weather", name, int(days)))
        if self.weather_mode == "timeout":
            raise WeatherError("模拟天气查询超时")
        if self.weather_mode == "error":
            raise WeatherError("模拟天气查询失败")
        forecast = []
        for index in range(max(1, min(int(days or 1), 7))):
            day = self.now.date() + dt.timedelta(days=index + self.date_offset_days)
            forecast.append(
                {
                    "date": day.isoformat(),
                    "weekday": "周" + "一二三四五六日"[day.weekday()],
                    "weather": "小雨" if index == 1 else "晴",
                    "min_c": 3 + index,
                    "max_c": 12 + index,
                    "rain_probability_pct": 65 if index == 1 else 10,
                    "precip_mm": 2.0 if index == 1 else 0.0,
                }
            )
        return {
            "city": name,
            "source": "preview-fixture",
            "current": {
                "weather": "晴",
                "temperature_c": 8,
                "feels_like_c": 7,
                "humidity_pct": 45,
                "wind": "东北风2级",
            },
            "forecast": forecast,
        }

    async def get_air_quality(self, city: str | None = None) -> dict:
        name = self._city(city)
        self.calls.append(("get_air_quality", name, 0))
        if self.air_mode == "timeout":
            raise WeatherError("模拟空气质量查询超时")
        if self.air_mode == "error":
            raise WeatherError("模拟空气质量查询失败")
        return {
            "city": name,
            "source": "preview-fixture",
            "aqi": 72,
            "category": "良",
            "primary": "PM2.5",
        }

    async def get_life_indices(self, city: str | None = None, types=None) -> dict:
        name = self._city(city)
        selected = list(types or (3,))
        self.calls.append(("get_life_index", name, len(selected)))
        indices = []
        if 3 in selected:
            day = self.now.date() + dt.timedelta(days=self.date_offset_days)
            indices.append(
                {
                    "date": day.isoformat(),
                    "type": 3,
                    "name": "穿衣",
                    "level": "较冷",
                    "category": "较冷",
                    "text": "建议穿厚外套加毛衣。",
                }
            )
        return {"city": name, "source": "preview-fixture", "indices": indices}

    async def get_weather_warning(self, city: str | None = None) -> dict:
        name = self._city(city)
        self.calls.append(("get_weather_warning", name, 0))
        return {"city": name, "source": "preview-fixture", "warnings": []}

    async def aclose(self) -> None:
        return None


class _PreviewControl:
    """In-memory control channel that never touches a real device."""

    def __init__(self, mode: str = "success") -> None:
        self.mode = mode
        self.revision = 17
        self.muted = False
        self.calls = 0
        self.percent = 50
        self.brightness = 60
        self.screen_on = True

    def cancel(self, _turn_id: int | None = None) -> None:
        return None

    async def execute(self, _turn, plan) -> dict:
        self.calls += 1
        request_id = f"preview-ctrl-{self.calls}"
        if self.mode == "timeout":
            return {
                "success": False,
                "code": "timeout",
                "request_id": request_id,
                "data": {},
                "persistence": "none",
                "simulated": True,
            }
        if self.mode == "reject":
            return {
                "success": False,
                "code": "rejected",
                "request_id": request_id,
                "data": {},
                "persistence": "none",
                "simulated": True,
            }
        self.revision += 1
        action = str(plan.action)
        params = dict(plan.params or {})
        data: dict[str, Any] = {"revision": self.revision}
        if action == "set_volume":
            self.percent = max(0, min(100, int(params.get("percent", self.percent))))
            self.muted = False
            data.update(
                percent=self.percent,
                volume=max(0, min(80, round(self.percent * 0.8))),
                muted=self.muted,
            )
        elif action == "adjust_volume":
            self.percent = max(0, min(100, self.percent + int(params.get("delta", 0))))
            self.muted = False
            data.update(
                percent=self.percent,
                volume=max(0, min(80, round(self.percent * 0.8))),
                muted=self.muted,
            )
        elif action == "reset_audio":
            self.percent = 50
            self.muted = False
            data.update(percent=self.percent, volume=40, muted=self.muted)
        elif action == "set_mute":
            self.muted = bool(params.get("enabled", True))
            data.update(
                percent=self.percent,
                volume=max(0, min(80, round(self.percent * 0.8))),
                muted=self.muted,
            )
        elif action in {"set_brightness", "adjust_brightness"}:
            if action == "set_brightness":
                self.brightness = max(1, min(100, int(params.get("percent", self.brightness))))
            else:
                self.brightness = max(1, min(100, self.brightness + int(params.get("delta", 0))))
            self.screen_on = True
            data.update(brightness=self.brightness, on=True)
        elif action == "set_screen":
            self.screen_on = bool(params.get("on", True))
            data.update(on=self.screen_on)
        elif action == "set_captions":
            data.update(enabled=bool(params.get("enabled", True)))
        elif action == "set_display_policy":
            data.update(
                dim_s=int(params.get("dim_s", 0)),
                off_s=int(params.get("off_s", 0)),
            )
        elif action == "get_status":
            section = str(params.get("section") or "summary")
            data["section"] = section
            if section == "audio":
                data.update(
                    percent=self.percent,
                    volume=max(0, min(80, round(self.percent * 0.8))),
                    muted=self.muted,
                )
            elif section == "display":
                data.update(brightness=self.brightness, on=self.screen_on)
            elif section == "battery":
                data["percent"] = 80
            elif section == "network":
                data["answer"] = "模拟网络连接正常。"
            else:
                data["answer"] = "模拟设备状态正常。"
        elif action == "save_preferences":
            data.update(
                section="audio" if params.get("section") != "display" else "display",
                percent=self.percent,
                brightness=self.brightness,
                muted=self.muted,
            )
        elif action == "set_led":
            data.update(
                led_on=params.get("mode", "solid") != "off",
                led_mode=str(params.get("mode") or "solid"),
                led_brightness=70,
            )
        elif action == "show_page":
            return {
                "success": True,
                "code": "ok",
                "request_id": request_id,
                "data": data,
                "persistence": "none",
                "simulated": True,
            }
        return {
            "success": True,
            "code": "ok",
            "request_id": request_id,
            "data": data,
            "persistence": "simulated",
            "simulated": True,
        }


class _PreviewLLM:
    """Deterministic local response composer; never contacts a model API."""

    def __init__(self) -> None:
        self.needs_model = False
        self.last_offered_tools: list[str] = []
        self.turns_with_model = 0

    def reset_turn(self) -> None:
        self.needs_model = False
        self.last_offered_tools = []

    async def aclose(self) -> None:
        return None

    async def chat(self, messages: list[dict], settings=None):
        return self._compose(messages)

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_runner=None,
        activity_callback=None,
        **kwargs,
    ) -> LLMAnswer:
        self.last_offered_tools = [
            str((item.get("function") or {}).get("name") or "")
            for item in (tools or [])
            if isinstance(item, dict)
        ]
        return LLMAnswer(text=self._compose(messages))

    @staticmethod
    def _payload_after(system: str, marker: str) -> tuple[str, dict] | None:
        start = system.find(marker)
        if start < 0:
            return None
        bracket = system.find("{", start + len(marker))
        if bracket < 0:
            return None
        try:
            payload, _end = json.JSONDecoder().raw_decode(system[bracket:])
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        call = re.search(r"【服务端已直接调用工具 ([A-Za-z0-9_]+)", system[start:])
        return (call.group(1) if call else ""), payload

    def _compose(self, messages: list[dict]) -> str:
        system = str(messages[0].get("content") or "") if messages else ""
        checked = re.search(
            r"【服务端按城市、日期和字段核验后的结论】([^\n]+)", system
        )
        if checked:
            return checked.group(1).strip()
        marker = "【服务端已直接调用工具 "
        found = self._payload_after(system, marker)
        if found is not None:
            name, payload = found
            if name == "get_current_datetime" and payload.get("date"):
                question = str(messages[-1].get("content") or "")
                match = re.search(r"(昨天|今天|明天|后天)(?:是)?(?:星期几|周几|礼拜几|几号|几日)", question)
                if match:
                    label = match.group(1)
                    offset = {"昨天": -1, "今天": 0, "明天": 1, "后天": 2}[label]
                    day = dt.date.fromisoformat(payload["date"]) + dt.timedelta(days=offset)
                    return f"{label}是{day.isoformat()}，星期{'一二三四五六日'[day.weekday()]}。"
            reply = self._describe(name, payload)
            if reply:
                return reply
        self.needs_model = True
        self.turns_with_model += 1
        return "（预演）此处需要真实模型生成回答，未调用外部模型。"

    @staticmethod
    def _describe(name: str, payload: dict) -> str:
        if not payload or payload.get("error") is not None or payload.get("ok") is False:
            return "暂时没查到结果。"
        if name == "calculate":
            value = payload.get("result")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                expression = str(payload.get("expression") or "").strip()
                unit = str(payload.get("to_unit") or "")
                return f"{expression or '结果'}等于{value}{unit}。"
        if name == "get_culture_content":
            kind = str(payload.get("kind") or "")
            if kind == "poem":
                title = str(payload.get("title") or "").strip()
                body = payload.get("content") or "".join(
                    str(x) for x in payload.get("lines") or []
                )
                return f"《{title}》{body}" if title else str(body)
            title = str(payload.get("title") or payload.get("idiom") or "").strip()
            story = str(payload.get("story") or payload.get("content") or "").strip()
            return f"{title}：{story}" if title else story
        if name == "get_weather_warning" and payload.get("warnings") == []:
            return f"{payload.get('city') or ''}当前没有生效的天气预警。"
        if name == "get_current_datetime":
            return f"现在是{payload.get('time') or '—'}，{payload.get('date') or ''}。"
        if name == "math_quiz":
            action = str(payload.get("action") or "")
            message = str(payload.get("message") or "")
            question = payload.get("next_question") or payload.get("question") or {}
            if action == "answer":
                correct = bool(payload.get("correct"))
                text = "答对啦！" if correct else message
                if payload.get("revealed_answer") is not None:
                    text = f"正确答案是{payload.get('revealed_answer')}。"
                if isinstance(question, dict):
                    text += str(question.get("question") or question.get("expression") or "")
                return text.strip()
            if isinstance(question, dict):
                return (message + str(question.get("question") or question.get("expression") or "")).strip()
            return message or "数学练习状态已更新。"
        if name == "get_weather":
            city = str(payload.get("city") or "")
            forecast = payload.get("forecast")
            if city and isinstance(forecast, list) and forecast:
                first = forecast[0] if isinstance(forecast[0], dict) else {}
                return (
                    f"{city}{first.get('date') or ''}天气{first.get('weather') or ''}，"
                    f"气温{first.get('min_c')}到{first.get('max_c')}℃。"
                )
        if name == "get_air_quality":
            return f"{payload.get('city') or ''}空气质量{payload.get('category') or ''}，AQI {payload.get('aqi')}。"
        return f"（预演）已取得{name}结果。"


def _preview_route_tools(route) -> list[str]:
    names: list[str] = []
    if getattr(route, "tool_name", None):
        names.append(str(route.tool_name))
    names.extend(str(name) for name in getattr(route, "candidate_tools", ()) or ())
    plan = getattr(route, "query_plan", None)
    if plan is not None:
        names.extend(plan.call_names)
    unique: list[str] = []
    for name in names:
        if name and name not in unique:
            unique.append(name)
    return unique


def _preview_safe_args(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in list(args.items())[:16]:
        if isinstance(value, str):
            cleaned[str(key)] = redact_text(value)[:120]
        elif isinstance(value, (int, float, bool)) or value is None:
            cleaned[str(key)] = value
        elif isinstance(value, list):
            cleaned[str(key)] = [
                redact_text(str(item))[:60]
                for item in value[:8]
            ]
        else:
            cleaned[str(key)] = redact_text(str(value))[:120]
    return cleaned


def _preview_quiz_snapshot(snapshot: dict | None) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict) or not snapshot.get("active"):
        return None
    question = snapshot.get("question") if isinstance(snapshot.get("question"), dict) else {}
    return {
        "index": snapshot.get("index"),
        "total": snapshot.get("total"),
        "level": snapshot.get("level"),
        "topic": snapshot.get("topic"),
        "attempts": snapshot.get("attempts"),
        "correct_count": snapshot.get("correct_count"),
        "paused": bool(snapshot.get("paused")),
        "version": snapshot.get("version"),
        "question": str(question.get("question") or question.get("expression") or ""),
    }


async def run_dialogue_preview_sequence(
    turns: list[Any],
    settings: Settings,
    *,
    stage_id: str | None = None,
    fixture: str = "standard",
    catalog_names: list[str] | None = None,
) -> dict[str, Any]:
    """Run a bounded multi-turn preview in a fresh, fully isolated in-memory session."""
    if not isinstance(turns, list) or not turns:
        raise ValueError("turns 必须是非空数组")
    if len(turns) > _SEQUENCE_MAX_TURNS:
        raise ValueError(f"一次最多预演 {_SEQUENCE_MAX_TURNS} 轮")
    chosen_fixture = str(fixture or "standard").strip()
    if chosen_fixture not in _SEQUENCE_FIXTURES:
        raise ValueError(f"未知的预演场景：{chosen_fixture}")
    fixture_spec = _SEQUENCE_FIXTURES[chosen_fixture]
    chosen_stage = str(stage_id or settings.stage_id or DEFAULT_STAGE_ID).strip()
    if chosen_stage not in STAGE_IDS:
        raise ValueError(f"未知的角色模板：{chosen_stage}")
    stage = get_stage(chosen_stage)
    normalized_turns: list[dict[str, Any]] = []
    for index, raw_item in enumerate(turns, 1):
        if isinstance(raw_item, str):
            raw_text = raw_item
            simulate: dict[str, Any] = {}
        elif isinstance(raw_item, dict):
            raw_text = raw_item.get("text")
            simulate = raw_item.get("simulate") if isinstance(raw_item.get("simulate"), dict) else {}
        else:
            raise ValueError(f"第 {index} 轮输入格式无效")
        text = str(raw_text or "").strip()
        if not text:
            raise ValueError(f"第 {index} 轮文本不能为空")
        if len(text) > 200:
            raise ValueError(f"第 {index} 轮文本不能超过 200 个字符")
        normalized_turns.append({"text": text, "simulate": dict(simulate)})

    preview_id = f"dry-{uuid4().hex[:12]}"
    timezone_name = settings.timezone or "Asia/Shanghai"
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        tz = dt.timezone(dt.timedelta(hours=8))
    clock = {"now": dt.datetime.now(tz).replace(microsecond=0)}

    disabled = list(settings.disabled_tools or ())
    disabled.extend(fixture_spec.get("disabled_tools") or ())
    sim_settings = replace(
        settings,
        stage_id=chosen_stage,
        disabled_tools=tuple(dict.fromkeys(disabled)),
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
        mock_pipeline=True,
        nls_asr_streaming=False,
        nls_tts_streaming=False,
        tts_prebuffer_ms=20,
        tts_buffer_low_ms=0,
        tts_burst_ms=20,
        tts_send_tick_ms=1,
    )
    expected_catalog = (
        list(dict.fromkeys(str(name) for name in catalog_names if name))
        if catalog_names
        else list(_DEFAULT_CATALOG)
    )
    # Make fixture registration deterministic without changing the preview's
    # outward tool set (filtered to expected_catalog below).
    if any(
        name in expected_catalog
        for name in ("get_air_quality", "get_life_index", "get_weather_warning")
    ):
        sim_settings = replace(
            sim_settings,
            qweather_api_key=sim_settings.qweather_api_key or "preview-isolated",
        )
    weather = _PreviewWeather(
        now=clock["now"],
        default_city=sim_settings.default_city,
        air_mode=str(fixture_spec.get("air_mode") or ""),
        city_override=fixture_spec.get("weather_city_override"),
        date_offset_days=int(fixture_spec.get("weather_date_offset_days") or 0),
    )
    tools = ToolRegistry(sim_settings, weather=weather, search=_PreviewSearch())
    allowed_set = set(expected_catalog)
    tools._specs = [
        spec
        for spec in tools._specs
        if spec["function"]["name"] in allowed_set
    ]
    tools._handlers = {
        name: handler
        for name, handler in tools._handlers.items()
        if name in allowed_set
    }
    tools.now = lambda settings=None: clock["now"]  # type: ignore[method-assign]

    websocket = _PreviewWS()
    asr = _PreviewASR()
    llm = _PreviewLLM()
    control_mode = str(fixture_spec.get("control_mode") or "success")
    fixture_air_mode = str(fixture_spec.get("air_mode") or "")
    fixture_city_override = fixture_spec.get("weather_city_override")
    fixture_date_offset = int(fixture_spec.get("weather_date_offset_days") or 0)
    pipeline = AgentPipeline(
        sim_settings,
        asr,
        llm,
        _PreviewTTS(),
        tools=tools,
    )
    session = ConnectionSession(
        websocket=websocket,
        pipeline=pipeline,
        capabilities=frozenset({"turn_v1", "control_v1"}),
    )
    session.control_features = frozenset(SERVER_CONTROL_FEATURES)
    session.control_revision = 17
    session.control_channel = _PreviewControl(mode=control_mode)

    def quiz_snapshot() -> dict[str, Any] | None:
        peek = getattr(tools, "peek_quiz", None)
        if peek is None:
            return None
        try:
            return _preview_quiz_snapshot(peek(session.session_key))
        except Exception:
            return None

    def calc_snapshot() -> dict[str, Any] | None:
        if not session._calc_ctx:
            return None
        return {
            "value": session._calc_ctx.get("value"),
            "unit": session._calc_ctx.get("unit", ""),
        }

    started = time.monotonic()
    results: list[dict[str, Any]] = []
    try:
        for index, item in enumerate(normalized_turns, 1):
            if time.monotonic() - started > _SEQUENCE_MAX_TOTAL_S:
                raise ValueError("预演总耗时超过上限")
            raw_text = item["text"]
            simulate = item["simulate"]
            weather.reset_turn(
                air_mode=fixture_air_mode,
                city_override=fixture_city_override,
                date_offset_days=fixture_date_offset,
            )
            session.control_channel.mode = control_mode
            if simulate.get("person_switch"):
                session._begin_new_user()
            if simulate.get("advance_clock_s") is not None:
                try:
                    seconds = max(0.0, min(float(simulate["advance_clock_s"]), 3600.0))
                except (TypeError, ValueError):
                    seconds = 0.0
                clock["now"] = clock["now"] + dt.timedelta(seconds=seconds)
                weather.now = clock["now"]
                session._clock_offset += seconds
            if simulate.get("weather_wrong_city"):
                weather.city_override = str(simulate["weather_wrong_city"])[:20]
            if simulate.get("weather_date_offset_days") is not None:
                try:
                    weather.date_offset_days = int(simulate["weather_date_offset_days"])
                except (TypeError, ValueError):
                    pass
            if simulate.get("air_timeout"):
                weather.air_mode = "timeout"
            if simulate.get("device_timeout"):
                session.control_channel.mode = "timeout"
            if simulate.get("device_reject"):
                session.control_channel.mode = "reject"

            available = (
                {
                    spec["function"]["name"]
                    for spec in tools.specs(settings=sim_settings)
                }
                if sim_settings.tools_enabled
                else set()
            )
            routing_ctx = session._active_routing_context(tools)
            raw_route = decide_route(
                raw_text,
                set(expected_catalog),
                now=clock["now"],
                context=routing_ctx,
            )
            effective_route = decide_route(
                raw_text,
                available,
                query_plan_enabled=sim_settings.query_plan_enabled,
                now=clock["now"],
                context=routing_ctx,
            )
            before_quiz = quiz_snapshot()
            before_calc = calc_snapshot()
            before_history = len(session.history)
            before_pending = session._pending_action is not None
            before_event = len(websocket.events)
            llm.reset_turn()
            turn = TurnState(
                id=index,
                owner_key=session.session_key,
                committed_at=time.monotonic(),
            )
            asr.text = raw_text
            remaining = max(
                0.1,
                _SEQUENCE_MAX_TOTAL_S - (time.monotonic() - started),
            )
            try:
                await asyncio.wait_for(
                    session.process_utterance(
                        bytes(640) * 4,
                        turn=turn,
                    ),
                    timeout=remaining,
                )
            except asyncio.TimeoutError as exc:
                raise ValueError("预演总耗时超过上限") from exc
            after_quiz = quiz_snapshot()
            after_calc = calc_snapshot()
            after_pending = session._pending_action is not None
            events = websocket.events[before_event:]
            reply_text = ""
            for event in reversed(events):
                if event.get("type") == "reply_text" and event.get("text"):
                    reply_text = str(event["text"])
                    break
            if not reply_text:
                for event in reversed(events):
                    if event.get("type") == "control.complete" and event.get("notice"):
                        reply_text = str(event["notice"])
                        break
            if not reply_text:
                reply_text = str(turn.pending_assistant_text or "")

            route_kind = str(turn.route_kind or "")
            model_pending = bool(llm.needs_model)
            if route_kind == "safety":
                decision = "blocked" if turn.risk_level in {"S2", "S3"} else "safety_notice"
                intent = "safety"
            elif route_kind == "control":
                decision = "device_plan"
                intent = "device_control"
            elif route_kind == "mixed":
                decision = "mixed_plan"
                intent = "mixed"
            elif route_kind in {"plan", "model"} and not model_pending and turn.tool_calls:
                decision = "query_plan"
                intent = "tool"
            elif route_kind == "model":
                decision = "model"
                intent = "tool" if llm.last_offered_tools else "chat"
            elif route_kind == "direct":
                decision = "direct_tool"
                intent = "tool"
            elif route_kind == "clarify":
                decision = "clarify"
                intent = "clarify"
            elif route_kind == "blocked":
                decision = "blocked"
                intent = "tool"
            elif route_kind in {"exit", "show_display"}:
                decision = route_kind
                intent = "control"
            else:
                decision = "model" if model_pending else "chat"
                intent = "chat"

            def tools_of(route) -> list[str]:
                return _preview_route_tools(route)

            planned_calls = []
            route_plan = getattr(effective_route, "query_plan", None)
            if route_plan is not None:
                planned_calls = [
                    {
                        "name": call.name,
                        "arguments": _preview_safe_args(call.arguments),
                        "needs": list(call.needs),
                    }
                    for call in route_plan.calls
                ]
            planned_arguments = _preview_safe_args(
                dict(getattr(effective_route, "arguments", None) or {})
            )
            executed_names = [
                str(call.get("tool_name") or "")
                for call in turn.tool_calls
                if call.get("tool_name")
            ]
            effective_tools = list(dict.fromkeys(executed_names))
            if not effective_tools and llm.last_offered_tools:
                effective_tools = list(dict.fromkeys(llm.last_offered_tools))
            if not effective_tools:
                effective_tools = [
                    name for name in tools_of(effective_route) if name in available
                ]
            original_candidates = tools_of(raw_route)
            rejected = [
                {
                    "tool": name,
                    "reason": "tools_globally_disabled"
                    if not sim_settings.tools_enabled
                    else "tool_disabled",
                }
                for name in original_candidates
                if name not in available
            ]

            turn_result: dict[str, Any] = {
                "index": index,
                "text": redact_text(raw_text)[:200],
                "decision": decision,
                "intent": intent,
                "reason_code": str(turn.route_reason or effective_route.reason or ""),
                "candidates": original_candidates,
                "effective_tools": effective_tools,
                "effective_candidates": tools_of(effective_route),
                "arguments": planned_arguments,
                "planned_calls": planned_calls,
                "rejected": rejected,
                "rejected_reasons": rejected,
                "needs": list(turn.plan_needs),
                "tool_calls": [
                    {
                        "call_id": str(call.get("call_id") or ""),
                        "tool_name": str(call.get("tool_name") or ""),
                        "status": str(call.get("status") or ""),
                        "duration_ms": call.get("duration_ms"),
                        "argument_keys": list(call.get("argument_keys") or []),
                    }
                    for call in turn.tool_calls
                ],
                "tool_calls_count": len(turn.tool_calls),
                "version_before": before_quiz.get("version") if before_quiz else None,
                "version_after": after_quiz.get("version") if after_quiz else None,
                "quiz_before": before_quiz,
                "quiz_after": after_quiz,
                "calc_before": before_calc,
                "calc_after": after_calc,
                "pending_confirmation_before": before_pending,
                "pending_confirmation_after": after_pending,
                "committed": len(session.history) > before_history,
                "device_commit": {
                    "simulated_commands": turn.device_commands_sent,
                    "ack_status": turn.device_ack_status,
                },
                "simulated": {
                    "status": "pending_model" if model_pending else "simulated",
                    "message": reply_text,
                    "tool_calls": len(turn.tool_calls),
                    "simulated_device_commands": turn.device_commands_sent,
                    "committed": len(session.history) > before_history,
                },
                "reply": reply_text,
                "side_effects": dict(_ZERO_SIDE_EFFECTS),
            }
            results.append(turn_result)
    finally:
        try:
            await session.cancel_tasks()
        except Exception:
            pass
        try:
            await tools.aclose()
        except Exception:
            pass

    pending_turns = [
        item["index"]
        for item in results
        if item["simulated"]["status"] == "pending_model"
    ]
    device_timeouts = [
        item["index"]
        for item in results
        if item["device_commit"]["ack_status"] == "unconfirmed"
    ]
    return {
        "preview_id": preview_id,
        "dry_run": True,
        "stage_id": stage.id,
        "stage_name": stage.name,
        "fixture": chosen_fixture,
        "isolated": True,
        "clock": clock["now"].isoformat(timespec="seconds"),
        "turns": results,
        "side_effects": dict(_ZERO_SIDE_EFFECTS),
        "summary": {
            "turn_count": len(results),
            "model_pending_turns": pending_turns,
            "device_timeout_turns": device_timeouts,
            "committed_turns": sum(1 for item in results if item["committed"]),
        },
    }
