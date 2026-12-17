"""Per-connection control channel and deterministic reply formatting.

中文说明：控制器只使用当前连接的 ``send_text``，登记请求编号并等待固件回执；
严格校验回执的编号、轮次、动作和必填字段，超时记为未知结果而不是失败重试。
"""
from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

from ..core.control_policy import ControlPlan
from ..core.protocol import agent_command

logger = logging.getLogger(__name__)

_SUCCESS_CODES = frozenset({"ok", "unchanged", "scheduled"})
_FAILURE_CODES = frozenset(
    {
        "unsupported",
        "invalid_params",
        "forbidden",
        "busy",
        "stale_turn",
        "expired",
        "revision_conflict",
        "duplicate_conflict",
        "hardware_error",
        "partial_failure",
        "storage_error",
        "cancelled",
    }
)
_FAILURE_REPLIES = {
    "unsupported": "这台设备暂时不能执行这个动作。",
    "invalid_params": "这个参数不在允许范围内。",
    "forbidden": "这个设置需要管理员修改。",
    "busy": "设备正忙，请稍后再试。",
    "stale_turn": "",
    "expired": "",
    "revision_conflict": "刚才设置有变化，请再确认一下。",
    "duplicate_conflict": "这次指令没有执行。",
    "hardware_error": "设备执行没有成功，请稍后再试。",
    "partial_failure": "部分设置没有成功，请查看设备状态。",
    "storage_error": "本次已调整，但没有保存下来。",
    "cancelled": "",
    "timeout": "没有收到设备确认，可以问我现在音量多少。",
    "disconnected": "没有收到设备确认。",
    "invalid_result": "没有收到设备确认，可以问我现在音量多少。",
}


def _is_int(value) -> bool:
    return type(value) is int


def _truncate_utf8(text: str, limit: int = 60) -> str:
    data = str(text or "").encode("utf-8")
    if len(data) <= limit:
        return str(text or "")
    data = data[:limit]
    while data:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            data = data[:-1]
    return ""


def validate_result(msg: dict, turn_id: int, action: str) -> dict | None:
    """Strictly validate one ``device.command.result`` message."""
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "device.command.result":
        return None
    if msg.get("turn_id") != turn_id or msg.get("action") != action:
        return None
    success = msg.get("success")
    if type(success) is not bool:
        return None
    code = msg.get("code")
    if not isinstance(code, str) or not code or len(code) > 40:
        return None
    data = msg.get("data", {})
    if not isinstance(data, dict):
        return None
    persistence = msg.get("persistence", "none")
    if persistence not in {"none", "pending", "saved", "failed"}:
        return None
    elapsed = msg.get("elapsed_ms")
    if elapsed is not None and (not _is_int(elapsed) or elapsed < 0):
        return None

    if success:
        if code not in _SUCCESS_CODES:
            return None
        revision = data.get("revision")
        if not _is_int(revision) or revision <= 0:
            return None
        if action in {"set_volume", "adjust_volume", "set_mute", "reset_audio"}:
            if not (
                _is_int(data.get("volume"))
                and 0 <= data["volume"] <= 80
                and _is_int(data.get("percent"))
                and 0 <= data["percent"] <= 100
                and type(data.get("muted")) is bool
            ):
                return None
            if data["muted"]:
                if data.get("resume_percent") is not None and not (
                    _is_int(data["resume_percent"])
                    and 0 <= data["resume_percent"] <= 100
                ):
                    return None
        elif action in {"set_brightness", "adjust_brightness"}:
            if not (
                _is_int(data.get("brightness"))
                and 1 <= data["brightness"] <= 100
                and type(data.get("on")) is bool
            ):
                return None
        elif action in {"set_screen"}:
            if type(data.get("on")) is not bool:
                return None
        elif action in {"set_captions"}:
            if type(data.get("enabled")) is not bool:
                return None
        elif action == "set_display_policy":
            if not (
                _is_int(data.get("dim_s"))
                and _is_int(data.get("off_s"))
                and data["dim_s"] >= 0
                and data["off_s"] >= 0
            ):
                return None
        elif action == "get_status":
            section = data.get("section")
            if section not in {"audio", "display", "network", "system", "summary", "battery"}:
                return None
            if section == "audio":
                if not (
                    _is_int(data.get("volume"))
                    and _is_int(data.get("percent"))
                    and type(data.get("muted")) is bool
                ):
                    return None
            if section == "display":
                if not (
                    type(data.get("on")) is bool
                    and _is_int(data.get("brightness"))
                ):
                    return None
            if section == "battery":
                if not (_is_int(data.get("percent")) and 0 <= data["percent"] <= 100):
                    return None
        elif action == "save_preferences":
            if persistence != "saved":
                return None
            if data.get("section") not in {"audio", "display"}:
                return None
        elif action == "show_page":
            if code not in {"ok", "scheduled"}:
                return None
        elif action == "set_scene":
            if code not in {"ok", "unchanged", "scheduled"}:
                return None
        elif action == "set_led":
            if not (
                type(data.get("led_on")) is bool
                and isinstance(data.get("led_mode"), str)
                and data.get("led_mode")
                in {"off", "solid", "breath", "rainbow", "status", "night"}
                and _is_int(data.get("led_brightness"))
                and 1 <= data.get("led_brightness") <= 100
            ):
                return None
        return {
            "success": True,
            "code": code,
            "data": data,
            "persistence": persistence,
            "elapsed_ms": elapsed,
            "request_id": msg.get("request_id"),
            "turn_id": turn_id,
            "action": action,
        }
    else:
        if code not in _FAILURE_CODES:
            return None
        return {
            "success": False,
            "code": code,
            "data": data,
            "persistence": persistence,
            "elapsed_ms": elapsed,
            "request_id": msg.get("request_id"),
            "turn_id": turn_id,
            "action": action,
        }


class ControlChannel:
    """One in-flight control command per WebSocket connection."""

    def __init__(self, send_text, *, revision: int = 0, muted: bool = False) -> None:
        self.send_text = send_text
        self.pending: dict[str, tuple[int, str, asyncio.Future]] = {}
        self.revision = int(revision or 0)
        self.muted = bool(muted)

    def _remember(self, result: dict) -> None:
        data = result.get("data") or {}
        revision = data.get("revision")
        if _is_int(revision) and revision > 0:
            self.revision = revision
        if result.get("success"):
            if result.get("action") != "get_status" and "muted" in data:
                self.muted = bool(data["muted"])
            elif result.get("action") == "get_status" and "muted" in data:
                self.muted = bool(data["muted"])

    async def execute(self, turn, plan: ControlPlan) -> dict:
        if getattr(turn, "cancelled", False):
            raise asyncio.CancelledError
        if self.pending:
            return {
                "success": False,
                "code": "busy",
                "data": {},
                "persistence": "none",
                "elapsed_ms": 0,
                "request_id": None,
                "turn_id": getattr(turn, "id", 0),
                "action": plan.action,
            }
        loop = asyncio.get_running_loop()
        request_id = "c_" + uuid4().hex
        waiter: asyncio.Future = loop.create_future()
        self.pending[request_id] = (getattr(turn, "id", 0), plan.action, waiter)
        fields: dict = {
            "request_id": request_id,
            "turn_id": getattr(turn, "id", 0),
            "params": plan.params,
            "persist": bool(plan.persist),
            "scope": plan.scope,
            "ttl_ms": int(plan.ttl_ms),
        }
        if plan.if_revision is not None:
            fields["if_revision"] = int(plan.if_revision)
        started = time.monotonic()
        try:
            async with asyncio.timeout(float(plan.timeout_s)):
                await self.send_text(agent_command(plan.action, **fields))
                result = await waiter
            self._remember(result)
            result["roundtrip_ms"] = round((time.monotonic() - started) * 1000)
            return result
        except TimeoutError:
            return {
                "success": False,
                "code": "timeout",
                "data": {},
                "persistence": "none",
                "elapsed_ms": None,
                "request_id": request_id,
                "turn_id": getattr(turn, "id", 0),
                "action": plan.action,
            }
        except (ConnectionError, OSError):
            return {
                "success": False,
                "code": "disconnected",
                "data": {},
                "persistence": "none",
                "elapsed_ms": None,
                "request_id": request_id,
                "turn_id": getattr(turn, "id", 0),
                "action": plan.action,
            }
        finally:
            self.pending.pop(request_id, None)
            if not waiter.done():
                waiter.cancel()

    def receive_result(self, msg: dict) -> bool:
        if not isinstance(msg, dict):
            return False
        request_id = msg.get("request_id")
        if not isinstance(request_id, str) or len(request_id) > 64:
            return False
        item = self.pending.get(request_id)
        if item is None:
            return False
        turn_id, action, waiter = item
        if waiter.done():
            return False
        result = validate_result(msg, turn_id, action)
        if result is None:
            logger.warning(
                "invalid device command result: request=%s action=%s", request_id[:16], action
            )
            return False
        waiter.set_result(result)
        return True

    def cancel(self, turn_id: int | None = None) -> None:
        for request_id, (tid, _action, waiter) in list(self.pending.items()):
            if (turn_id is None or tid == turn_id) and not waiter.done():
                waiter.cancel()
        # Remove cancelled entries eagerly so a subsequent command is not busy.
        for request_id, (tid, _action, waiter) in list(self.pending.items()):
            if (turn_id is None or tid == turn_id) and waiter.done():
                self.pending.pop(request_id, None)


def _percent(data: dict) -> int:
    return int(data.get("percent", 0))


def _duration_text(seconds: int) -> str:
    if seconds <= 0:
        return "关闭"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}小时"
    if seconds % 60 == 0:
        return f"{seconds // 60}分钟"
    return f"{seconds}秒"


def format_result_reply(
    action: str,
    result: dict,
    *,
    decision=None,
) -> tuple[str, str, str]:
    """Return ``(spoken_text, silent_notice, next_state)`` for a control result."""
    success = bool(result.get("success"))
    code = str(result.get("code", ""))
    data = result.get("data") or {}
    battery_query = action == "get_status" and data.get("section") == "battery"
    if not success:
        text = _FAILURE_REPLIES.get(code, "设备执行没有成功。")
        if battery_query and code == "unsupported":
            text = "现在读不到设备电量。"
        elif battery_query and code == "timeout":
            text = "没有收到设备确认，暂时读不到电量。"
        if code == "storage_error" and action == "save_preferences":
            text = "本次已调整，但没有保存下来。"
        if code in {"cancelled", "stale_turn", "expired"}:
            return "", "", ""
        if code == "timeout":
            if action == "save_preferences":
                text = "还没有收到设备确认，音量暂时没有保存。"
        muted = False
        if action in {"set_volume", "adjust_volume", "set_mute", "reset_audio", "get_status"}:
            muted = False
        if muted and text:
            return "", _truncate_utf8(text), "listen"
        return text, _truncate_utf8(text) if muted else "", "listen"

    muted = bool(data.get("muted")) if "muted" in data else False
    unchanged = code == "unchanged"
    scheduled = code == "scheduled"

    if action in {"set_volume", "adjust_volume", "reset_audio"}:
        pct = _percent(data)
        resume = data.get("resume_percent")
        if muted:
            shown = reverse_percent(data.get("volume")) if data.get("volume") else None
            shown = int(resume) if isinstance(resume, int) else (shown if shown is not None else pct)
            if action == "reset_audio":
                notice = _truncate_utf8(f"音量已恢复默认，仍静音，恢复后 {shown}%")
            else:
                notice = _truncate_utf8(f"恢复后 {shown}% · 仍静音")
            return "", notice, "listen"
        if action == "reset_audio":
            return f"音量已恢复到默认，百分之{pct}。", "", "listen"
        prefix = "已经是" if unchanged else "音量已调到"
        return f"{prefix}百分之{pct}。", "", "listen"

    if action == "set_mute":
        enabled = bool((decision.params if decision else {}).get("enabled"))
        if not enabled:
            pct = _percent(data)
            return f"声音已恢复，音量百分之{pct}。", "", "listen"
        if muted:
            return "", "已经是静音了" if unchanged else "已静音", "listen"
        return "已取消静音。", "", "listen"

    if action == "get_status":
        section = data.get("section")
        if section == "audio":
            pct = _percent(data)
            resume = data.get("resume_percent")
            if muted:
                shown = int(resume) if isinstance(resume, int) else pct
                return "", _truncate_utf8(f"现在静音中，恢复后是百分之{shown}"), "listen"
            return f"现在是百分之{pct}，没有静音。", "", "listen"
        if section == "display":
            bri = int(data.get("brightness", 0))
            if not data.get("on"):
                return f"屏幕已关闭，亮度设置是百分之{bri}。", "", "listen"
            dim = "，当前已自动变暗" if data.get("dimmed") else ""
            return f"屏幕亮度是百分之{bri}{dim}。", "", "listen"
        if section == "network":
            text = data.get("summary") or data.get("answer") or "网络状态已读取。"
            return str(text), "", "listen"
        if section == "battery":
            pct = _percent(data)
            return f"现在电量百分之{pct}。", "", "listen"
        if section == "system":
            text = data.get("summary") or data.get("answer") or "设备状态已读取。"
            return str(text), "", "listen"
        text = data.get("summary") or data.get("answer") or "设备状态已读取。"
        return str(text), "", "listen"

    if action in {"set_brightness", "adjust_brightness"}:
        bri = int(data.get("brightness", 0))
        prefix = "已经是" if unchanged else "亮度已调到"
        suffix = "，屏幕仍关闭。" if data.get("on") is False else "。"
        text = f"{prefix}百分之{bri}{suffix}"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "set_screen":
        on = bool(data.get("on"))
        text = "屏幕已打开。" if on else "屏幕已关闭。"
        if unchanged:
            text = "屏幕已经是打开的。" if on else "屏幕已经关闭了。"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "set_captions":
        enabled = bool(data.get("enabled"))
        text = "对话字幕已打开。" if enabled else "对话字幕已关闭。"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "set_display_policy":
        dim_s = int(data.get("dim_s", 0))
        off_s = int(data.get("off_s", 0))
        if dim_s == 0 and off_s == 0:
            text = "屏幕已设置为保持常亮。"
        elif dim_s and off_s:
            text = f"已设置为{_duration_text(dim_s)}后变暗，{_duration_text(off_s)}后息屏。"
        elif dim_s:
            text = f"已设置为{_duration_text(dim_s)}后变暗，不会自动息屏。"
        else:
            text = f"已设置为{_duration_text(off_s)}后自动息屏。"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "save_preferences":
        section = data.get("section")
        if section == "audio":
            resume = data.get("resume_percent")
            pct = int(resume) if muted and isinstance(resume, int) else _percent(data)
            text = f"已记住百分之{pct}。"
        else:
            bri = int(data.get("brightness", 0))
            text = f"已记住亮度百分之{bri}。"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "show_page":
        page = (decision.params if decision else {}).get("page", "clock")
        if scheduled or code == "ok":
            notice = {
                "device": "已显示设备信息",
                "weather": "已显示天气",
                "calendar": "已显示日历",
            }.get(str(page), "")
            return "", notice, "home"
        return "页面没有切换成功。", "", "listen"

    if action == "set_led":
        color_names = {
            "red": "红色", "orange": "橙色", "yellow": "黄色", "green": "绿色",
            "cyan": "青色", "blue": "蓝色", "purple": "紫色", "pink": "粉色",
            "white": "白色", "warm": "暖白色",
        }
        mode = str(data.get("led_mode", "off"))
        led_on = bool(data.get("led_on"))
        brightness = int(data.get("led_brightness", 0))
        params = decision.params if decision else {}
        if mode == "off" or not led_on and mode == "off":
            text = "灯已关闭。"
        elif not led_on:
            text = "当前场景已关闭彩灯。"
        elif mode == "solid":
            color = params.get("color")
            if color:
                text = f"灯已换成{color_names.get(str(color), '这个颜色')}。"
            elif "brightness" in params or "delta" in params:
                text = f"灯光亮度已调到百分之{brightness}。"
            else:
                text = "灯已打开。"
        elif mode == "breath":
            text = "已开启呼吸灯。"
        elif mode == "rainbow":
            text = "已开启彩虹灯。"
        elif mode == "status":
            text = "已开启对话指示灯。"
        elif mode == "night":
            text = "已打开小夜灯。"
        else:
            text = "灯光已调整。"
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    if action == "set_scene":
        name = (decision.params if decision else {}).get("name", "normal")
        if name == "sleep" and scheduled:
            return "", "晚安", "home"
        labels = {
            "normal": "已恢复正常模式。",
            "quiet": "已开启安静模式。",
            "night": "已开启夜间模式。",
            "eco": "已开启省电模式。",
            "sleep": "已进入睡眠模式。",
            "study": "已开启学习模式，音量限制百分之四十。",
            "story": "已开启故事模式。",
        }
        text = labels.get(str(name), "模式已切换。")
        if muted:
            return "", _truncate_utf8(text), "listen"
        return text, "", "listen"

    return "好了。", "", "listen"


def reverse_percent(raw) -> int:
    if not _is_int(raw):
        return 0
    return (int(raw) * 100 + 40) // 80 if raw > 0 else 0
