"""Parse voice requests for multiple named/numbered story save slots."""
from __future__ import annotations

import re
from typing import Any

from ..knowledge.math_quiz import _chinese_number

_SLOT_NUMBER_RE = re.compile(
    r"(?:第?([0-9]{1,2}|[一二两三四五六七八九十]{1,2})(?:个)?(?:故事)?(?:存档|档))"
    r"|(?:存档|档)([0-9]{1,2}|[一二两三四五六七八九十]{1,2})"
)


def parse_slot_number(text: object) -> int | None:
    compact = re.sub(r"\s+", "", str(text or ""))
    match = _SLOT_NUMBER_RE.search(compact)
    token = (match.group(1) or match.group(2)) if match else ""
    if not token:
        return None
    value = int(token) if token.isdigit() else _chinese_number(token)
    if value is None or not 1 <= value <= 99:
        return None
    return value


def slot_activity_id(number: int | None) -> str:
    if number is None or number <= 1:
        return "story:default"
    return f"story:slot:{number}"


def slot_label(activity_id: str) -> str:
    if activity_id == "story:default":
        return "默认存档"
    if activity_id == "story:auto":
        return "自动存档"
    match = re.fullmatch(r"story:slot:(\d+)", activity_id)
    if match:
        return f"存档{int(match.group(1))}"
    return activity_id.removeprefix("story:")[:20]


def classify_story_command(text: object) -> dict[str, Any] | None:
    """Return {action, number, activity_id} for save/list/restore/delete."""
    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact or "故事存档" not in compact and "存档" not in compact and not any(
        cue in compact
        for cue in (
            "保存故事", "保存这个故事", "保存当前故事", "把故事存起来",
            "故事存起来", "保存冒险", "继续上次的故事", "继续上次冒险",
            "接着讲上次的故事", "上次的故事讲到哪", "读取故事存档",
            "打开故事存档", "恢复故事存档",
        )
    ):
        return None
    number = parse_slot_number(compact)
    if any(cue in compact for cue in ("删除", "删掉", "清除", "移除")) and (
        "存档" in compact
    ):
        return {
            "action": "delete",
            "number": number,
            "activity_id": slot_activity_id(number),
        }
    if any(cue in compact for cue in ("哪些故事存档", "查看故事存档", "故事存档列表", "列出存档", "存档列表", "有几个故事存档")):
        return {"action": "list", "number": None, "activity_id": ""}
    if (
        any(
            cue in compact
            for cue in (
                "继续上次的故事", "继续上次冒险", "接着讲上次的故事",
                "上次的故事讲到哪", "读取故事存档", "打开故事存档",
                "恢复故事存档", "读故事存档", "继续存档", "恢复存档",
                "读取存档", "打开存档",
            )
        )
        or re.search(
            r"(?:继续|接着讲|读取|打开|恢复|读|打开)(?:第?[0-9一二两三四五六七八九十]{1,2}个?)?(?:故事)?存档",
            compact,
        )
    ):
        return {
            "action": "restore",
            "number": number,
            "activity_id": slot_activity_id(number) if number is not None else "",
        }
    if any(
        cue in compact
        for cue in (
            "保存故事", "保存存档", "保存这个故事", "把故事存起来",
            "故事存起来", "存档这个故事", "保存当前故事", "保存冒险",
            "故事存档", "保存到存档", "存到存档", "保存到第", "存到第",
        )
    ):
        return {
            "action": "save",
            "number": number,
            "activity_id": slot_activity_id(number),
        }
    return None


__all__ = [
    "classify_story_command",
    "parse_slot_number",
    "slot_activity_id",
    "slot_label",
]
