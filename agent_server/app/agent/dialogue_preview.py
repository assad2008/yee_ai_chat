"""Isolated dry-run dialogue preview evaluator for the admin console.

中文职责：只使用纯规则路由、设备意图解析、安全评估与本地安全算术预演单句
请求；绝不访问真实设备、外部网络、大模型 API、会话库或运行配置。
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from ..core.privacy import redact_text
from ..core.prompt_stages import DEFAULT_STAGE_ID, STAGE_IDS, get_stage
from ..core.settings import Settings
from ..knowledge.calc import convert_units, evaluate_expression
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
    unfiltered_route = decide_route(raw, set(all_tools))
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
