"""Policy and parameter validation for device voice control (P0).

中文说明：服务端与固件共用同一套动作契约；这里只做能力检查、参数白名单、
范围和持久化策略，任何未知字段或非法类型都直接拒绝，不把模型生成内容放入
控制通路。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..agent.device_intent import IntentDecision

DEVICE_ACTIONS = frozenset(
    {
        "set_volume",
        "adjust_volume",
        "set_mute",
        "reset_audio",
        "get_status",
        "set_brightness",
        "adjust_brightness",
        "set_screen",
        "set_display_policy",
        "set_captions",
        "save_preferences",
        "show_page",
        "set_scene",
        "set_led",
    }
)
SERVER_ACTIONS = frozenset(
    {
        "change_speech_rate",
        "reset_speech_rate",
        "select_voice",
        "reset_voice",
        "repeat_last_reply",
    }
)

_ACTION_FEATURE = {
    "set_volume": "audio",
    "adjust_volume": "audio",
    "set_mute": "audio",
    "reset_audio": "audio",
    "get_status": "status",
    "set_brightness": "display",
    "adjust_brightness": "display",
    "set_screen": "display",
    "set_display_policy": "display",
    "set_captions": "display",
    "save_preferences": "display",
    "show_page": "display",
    "set_scene": "scene_basic",
    "set_led": "led",
}

_STATUS_SECTION_FEATURE = {
    "audio": "audio",
    "display": "display",
    "network": "status",
    "system": "status",
    "summary": "status",
    "battery": "battery",
}

_FEATURE_FORBIDDEN = {
    "audio": "这台设备暂时不能语音调节音量。",
    "display": "这台设备暂时不能语音控制屏幕。",
    "status": "这台设备暂时不能语音查询状态。",
    "battery": "这台设备读不到电量。",
    "scene_basic": "这台设备暂时不能语音切换场景模式。",
    "led": "这台设备暂时不能控制彩灯。",
    "weather_page": "这台设备暂时不能显示天气页面。",
    "calendar_page": "这台设备暂时不能显示日历页面。",
}

_SCOPES = frozenset({"preference", "session", "scene", "boot"})
_SCENES = frozenset({"normal", "quiet", "night", "eco", "sleep", "study", "story"})
_PAGES = frozenset({"clock", "device", "weather", "calendar"})
_LED_MODES = frozenset({"off", "solid", "breath", "rainbow", "status", "night"})
_LED_COLORS = frozenset(
    {"red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "white", "warm"}
)


@dataclass(slots=True)
class ControlPlan:
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    persist: bool = False
    scope: str = "boot"
    if_revision: int | None = None
    ttl_ms: int = 1200
    timeout_s: float = 1.5
    target: str = ""


@dataclass(slots=True)
class PolicyFailure:
    code: str
    reply: str


def _is_int(value: Any) -> bool:
    return type(value) is int


def _check_keys(params: dict[str, Any], required: set[str], optional: set[str] = frozenset()) -> bool:
    keys = set(params)
    return required <= keys <= (required | optional)


def validate_action_params(action: str, params: Any) -> PolicyFailure | None:
    """Strict parameter contract shared with the firmware test corpus."""
    if not isinstance(params, dict):
        return PolicyFailure("invalid_params", "这次指令的参数不对。")
    if action in {"set_volume", "set_brightness"}:
        if not _check_keys(params, {"percent"}):
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        value = params["percent"]
        if not _is_int(value) or not 1 <= value <= 100:
            return PolicyFailure("invalid_params", "可以设为零到一百，你想设多少？")
        return None
    if action in {"adjust_volume", "adjust_brightness"}:
        if not _check_keys(params, {"delta"}):
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        value = params["delta"]
        if not _is_int(value) or value == 0 or not -100 <= value <= 100:
            return PolicyFailure("invalid_params", "调整幅度需要在负一百到一百之间。")
        return None
    if action == "set_mute":
        if not _check_keys(params, {"enabled"}) or type(params["enabled"]) is not bool:
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        return None
    if action == "reset_audio":
        if not _check_keys(params, set()):
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        return None
    if action == "get_status":
        if not _check_keys(params, {"section"}) or params["section"] not in _STATUS_SECTION_FEATURE:
            return PolicyFailure("invalid_params", "不支持的状态查询。")
        return None
    if action == "set_screen":
        if not _check_keys(params, {"on"}) or type(params["on"]) is not bool:
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        return None
    if action == "set_captions":
        if not _check_keys(params, {"enabled"}) or type(params["enabled"]) is not bool:
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        return None
    if action == "set_display_policy":
        if not params or not _check_keys(params, set(), {"dim_s", "off_s"}):
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        if "dim_s" in params:
            value = params["dim_s"]
            if not _is_int(value) or not (value == 0 or 5 <= value <= 3600):
                return PolicyFailure(
                    "invalid_params", "自动变暗时间可以设为关闭，或五秒到一小时。"
                )
        if "off_s" in params:
            value = params["off_s"]
            if not _is_int(value) or not (value == 0 or 10 <= value <= 7200):
                return PolicyFailure(
                    "invalid_params", "自动息屏时间可以设为关闭，或十秒到两小时。"
                )
        return None
    if action == "save_preferences":
        if not _check_keys(params, {"section"}) or params["section"] not in {"audio", "display"}:
            return PolicyFailure("invalid_params", "不支持保存这个设置。")
        return None
    if action == "show_page":
        page = params.get("page")
        if not isinstance(page, str) or page not in _PAGES:
            return PolicyFailure("invalid_params", "这个页面还没有启用。")
        if page in {"clock", "device"}:
            if not _check_keys(params, {"page"}):
                return PolicyFailure("invalid_params", "这个页面的参数不对。")
        elif page == "weather":
            if not _check_keys(params, {"page"}, {"city", "temp", "text", "updated"}):
                return PolicyFailure("invalid_params", "天气页面的参数不对。")
            if "city" in params and (
                not isinstance(params["city"], str) or len(params["city"].encode("utf-8")) > 23
            ):
                return PolicyFailure("invalid_params", "城市名称过长。")
            if "text" in params and (
                not isinstance(params["text"], str) or len(params["text"].encode("utf-8")) > 39
            ):
                return PolicyFailure("invalid_params", "天气描述过长。")
            if "updated" in params and (
                not isinstance(params["updated"], str) or len(params["updated"].encode("utf-8")) > 11
            ):
                return PolicyFailure("invalid_params", "更新时间过长。")
            if "temp" in params:
                value = params["temp"]
                if not _is_int(value) or not -50 <= value <= 60:
                    return PolicyFailure("invalid_params", "温度数值不合法。")
        else:
            if not _check_keys(params, {"page"}, {"lunar"}):
                return PolicyFailure("invalid_params", "日历页面的参数不对。")
            if "lunar" in params and (
                not isinstance(params["lunar"], str) or len(params["lunar"].encode("utf-8")) > 47
            ):
                return PolicyFailure("invalid_params", "农历文本过长。")
        return None
    if action == "set_scene":
        if not _check_keys(params, {"name"}):
            return PolicyFailure("invalid_params", "这次指令的参数不对。")
        if params["name"] not in _SCENES:
            return PolicyFailure("invalid_params", "这个场景还没有启用。")
        return None
    if action == "set_led":
        if (
            not params
            or not _check_keys(
                params, set(), {"mode", "color", "brightness", "delta"}
            )
        ):
            return PolicyFailure("invalid_params", "灯光参数不对。")
        if "mode" in params and params["mode"] not in _LED_MODES:
            return PolicyFailure("invalid_params", "这个灯光模式还没有启用。")
        if "color" in params and params["color"] not in _LED_COLORS:
            return PolicyFailure("invalid_params", "不支持这个灯光颜色。")
        if "brightness" in params and "delta" in params:
            return PolicyFailure("invalid_params", "亮度只能指定目标值或增量。")
        if "brightness" in params:
            value = params["brightness"]
            if not _is_int(value) or not 1 <= value <= 100:
                return PolicyFailure("invalid_params", "灯光亮度需要在一到一百之间。")
        if "delta" in params:
            value = params["delta"]
            if not _is_int(value) or value == 0 or not -100 <= value <= 100:
                return PolicyFailure("invalid_params", "灯光调整幅度不对。")
        return None
    return PolicyFailure("unsupported", "这台设备暂时不能执行这个动作。")


def choose_scope_and_persist(decision: IntentDecision, action: str) -> tuple[str, bool]:
    """Resolve default scope/persist semantics.

    普通音量/亮度/字幕/显示策略调整更新日常值并标记待合并写入；用户明确说
    “这次/暂时”时只作用于当前连接。静音、开关屏和场景属于本次开机状态。
    查询、切页、保存动作不使用偏好范围字段。
    """
    if action in {"get_status", "show_page", "save_preferences"}:
        return "boot", False
    if action in {"set_mute", "set_screen", "set_scene", "set_led"}:
        return "boot", False
    if decision.scope == "session":
        return "session", False
    if decision.scope == "scene":
        return "scene", False
    if decision.scope == "preference":
        return "preference", True
    if decision.scope in _SCOPES and decision.persist is not None:
        return decision.scope, bool(decision.persist)
    if action in {
        "set_volume",
        "adjust_volume",
        "reset_audio",
        "set_brightness",
        "adjust_brightness",
        "set_display_policy",
        "set_captions",
    }:
        persist = True if decision.persist is None else bool(decision.persist)
        return ("preference" if persist else "session"), persist
    return "boot", False


def plan_control(
    decision: IntentDecision,
    features: frozenset[str] | set[str],
    *,
    revision: int | None = None,
) -> tuple[ControlPlan | None, PolicyFailure | None]:
    """Validate an execute decision against device capabilities and parameters."""
    action = decision.action
    if action in SERVER_ACTIONS:
        return (
            ControlPlan(
                action=action,
                params=dict(decision.params),
                target=decision.target,
            ),
            None,
        )
    if action not in DEVICE_ACTIONS:
        return None, PolicyFailure("unsupported", "这台设备暂时不能执行这个动作。")

    required = _ACTION_FEATURE.get(action, "status")
    if action == "get_status":
        section = decision.params.get("section") if isinstance(decision.params, dict) else None
        required = _STATUS_SECTION_FEATURE.get(str(section), "status")
    if action == "save_preferences":
        section = decision.params.get("section") if isinstance(decision.params, dict) else None
        required = "audio" if section == "audio" else "display"
    if action == "show_page":
        page = decision.params.get("page") if isinstance(decision.params, dict) else None
        if page == "weather":
            required = "weather_page"
        elif page == "calendar":
            required = "calendar_page"
        else:
            required = "display"

    failure = validate_action_params(action, decision.params)
    if failure is not None:
        return None, failure
    if required not in features:
        return None, PolicyFailure("unsupported", _FEATURE_FORBIDDEN.get(required, "这台设备暂时不能执行这个动作。"))

    scope, persist = choose_scope_and_persist(decision, action)
    if scope == "preference" and not persist:
        return None, PolicyFailure("invalid_params", "保存策略不一致。")
    if scope in {"session", "scene", "boot"} and persist:
        return None, PolicyFailure("invalid_params", "保存策略不一致。")

    if_revision: int | None = None
    ttl_ms = 1200
    timeout_s = 1.5
    if action == "save_preferences":
        if not revision:
            return None, PolicyFailure(
                "revision_unavailable",
                "还没有读取到设备当前状态，请先说现在音量多少。",
            )
        if_revision = int(revision)
        ttl_ms = 2000
        timeout_s = 2.5
    if action in {"set_scene", "show_page"}:
        ttl_ms = 1500
        timeout_s = 2.0
    return (
        ControlPlan(
            action=action,
            params=dict(decision.params),
            persist=persist,
            scope=scope,
            if_revision=if_revision,
            ttl_ms=ttl_ms,
            timeout_s=timeout_s,
            target=decision.target,
        ),
        None,
    )
