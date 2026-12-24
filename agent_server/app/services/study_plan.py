"""Deterministic study-plan parsing and minute allocation.

Plans are built from the user's remaining time and listed tasks only; the
server never invents extra work.  Persistence is handled by the caller after
checking the authorized profile's schedule permission.  Guests get the same
guidance as a session-only temporary plan.
"""
from __future__ import annotations

import re
from typing import Any

from ..knowledge.math_quiz import _chinese_number

_NUMBER = r"[0-9]{1,3}|[零〇一二两三四五六七八九十百]{1,4}|半"
_ADJUST_RE = re.compile(
    rf"(?:改成|调整成|调整为|缩短到?|减少到?|变成|只剩|只有|剩下|还剩)\s*(?:{_NUMBER})\s*(?:分钟|分|小时)"
)
_TOTAL_RE = re.compile(
    rf"(?:还有|共有|总共|一共|大约|只有|剩下|剩|有)?\s*({_NUMBER})\s*(分钟|分|小时)"
)
_HALF_HOUR_RE = re.compile(r"半(?:个)?小时")
_TASK_SPLIT_RE = re.compile(r"\s*(?:[、，,；;]|以及|然后|再|和)\s*")
_TASK_CUE_RE = re.compile(
    r"(?:想要?|需要|先|任务有|任务是|任务[:：]?|分别是|要做|要完成|要|完成)\s*(.+)$"
)


def _minutes(number: str, unit: str) -> int | None:
    if number == "半":
        return 30 if unit == "小时" else None
    value = int(number) if number.isdigit() else _chinese_number(number)
    if value is None:
        return None
    return value * 60 if unit == "小时" else value


def allocate_plan(minutes: int, tasks: list[str]) -> dict[str, Any]:
    """Split whole minutes in order; every task gets at least one minute."""
    minutes = max(1, min(int(minutes), 480))
    tasks = [str(task).strip()[:40] for task in tasks if str(task).strip()][:8]
    if not tasks:
        tasks = ["自由复习"]
    count = len(tasks)
    # Baseline equal share; earlier tasks receive the remainder.  Short
    # sessions with fewer minutes than tasks ask to merge rather than allocate
    # zero minutes.
    if minutes < count:
        count = max(1, min(count, minutes))
        tasks = tasks[:count]
    base, extra = divmod(minutes, len(tasks))
    blocks: list[dict[str, Any]] = []
    cursor = 0
    for index, task in enumerate(tasks):
        length = base + (1 if index < extra else 0)
        blocks.append(
            {
                "task": task,
                "minutes": length,
                "start_minute": cursor,
                "end_minute": cursor + length,
            }
        )
        cursor += length
    return {"minutes": minutes, "tasks": tasks, "blocks": blocks}


def parse_study_plan_request(
    text: object,
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    raw = re.sub(r"[\x00-\x1f\x7f]", "", str(text or "")).strip()
    compact = re.sub(r"\s+", "", raw)
    if not compact:
        return None
    if existing is not None and any(
        cue in compact
        for cue in (
            "取消学习计划",
            "结束学习计划",
            "完成学习计划",
            "不用学习计划了",
            "计划取消",
        )
    ):
        return {"action": "finish", "reply": "好，学习计划到这里，先记下完成情况。"}
    if any(
        cue in compact
        for cue in ("看看学习计划", "我的学习计划", "学习计划是什么", "计划是什么")
    ) and not re.search(r"\d", compact):
        return {"action": "show"}
    mentioned = "学习计划" in compact or (
        "计划" in compact and existing is not None
    ) or ("安排" in compact and "学习" in compact)
    minute_mentions = list(_TOTAL_RE.finditer(compact))
    if not mentioned:
        # “再缩短到20分钟” after a plan exists.
        if existing is not None and (
            "缩短" in compact
            or ("改成" in compact and any(unit in compact for unit in ("分钟", "小时", "分")))
        ):
            mentioned = True
        else:
            return None
    if existing is not None and (
        "缩短" in compact
        or "调整" in compact
        or "只剩" in compact
        or "时间不够" in compact
        or ("改成" in compact and ("分钟" in compact or "小时" in compact))
        or "改成" in compact
        and "分" in compact
    ):
        match = _TOTAL_RE.search(compact)
        if not match:
            return {"action": "clarify", "reply": "学习计划还剩多少分钟？请说“改成20分钟”这样的时间。"}
        number, unit = match.group(1), match.group(2)
        total = _minutes(number, unit)
        if total is None or total <= 0:
            return {"action": "clarify", "reply": "请用明确的分钟数调整计划，例如“改成20分钟”。"}
        tasks = [str(item.get("task") or "") for item in existing.get("blocks") or []]
        if not tasks:
            tasks = [str(task) for task in existing.get("tasks") or []]
        return {
            "action": "adjust",
            "plan": allocate_plan(total, tasks),
            "reply": "",
        }

    total = None
    if "半小时" in compact or _HALF_HOUR_RE.search(compact):
        total = 30
    if minute_mentions:
        # Prefer the first remaining-time phrase; later mentions usually
        # describe individual task durations only if not prefixed “还有”.
        chosen = minute_mentions[0]
        parsed = _minutes(chosen.group(1), chosen.group(2))
        if parsed is not None:
            total = parsed
    if total is None or total <= 0:
        return {
            "action": "clarify",
            "reply": "学习计划一共还有多少分钟？例如说“学习计划还有30分钟，要背古诗和口算”。",
        }
    if not 1 <= total <= 480:
        return {
            "action": "clarify",
            "reply": "一次学习计划先安排 1 到 480 分钟吧。要分成几段吗？",
        }
    task_part = raw
    # Limit to text following the total-time phrase when possible.
    if minute_mentions:
        last_end = max(
            (match.end() for match in minute_mentions), default=0
        )
        # Do not cut off tasks before a leading “还有...分钟”；find after the
        # first total phrase only when a task cue follows it.
        tail = raw[min(len(raw), last_end):]
        if tail.strip("，,。；; "):
            task_part = tail
    match = _TASK_CUE_RE.search(task_part)
    task_text = match.group(1) if match else task_part
    task_text = re.sub(
        r"^(?:帮我|请|请帮我)?(?:安排|制定|规划)?(?:一下)?(?:学习计划)?[，,：:\s]*",
        "",
        task_text,
    )
    task_text = re.sub(
        r"^(?:还有|只有|总共|一共|大约|剩下|剩)?\s*[0-9零〇一二两三四五六七八九十百半]+\s*(?:分钟|分|小时)[，,。；;\s]*",
        "",
        task_text,
    )
    task_text = re.sub(
        r"^(?:学习计划|计划)[，,：:\s]*", "", task_text
    )
    task_text = re.sub(r"(?:吧|好不好|可以吗)[。！!？?]*$", "", task_text).strip("，,。；;：: ")
    tasks: list[str] = []
    for part in _TASK_SPLIT_RE.split(task_text):
        item = re.sub(r"^(?:我要|我需要|需要|先|再|要|做|完成)", "", part.strip())
        item = item.strip("，,。；;：: ")
        # A bare quantity phrase is not a task label.
        if not item or re.fullmatch(r"[0-9零一二两三四五六七八九十半]+(?:分钟|分|小时)?", item):
            continue
        tasks.append(item[:40])
        if len(tasks) >= 8:
            break
    if not tasks:
        return {
            "action": "clarify",
            "reply": "这些时间想先完成哪些任务？比如“背古诗和口算”。",
        }
    return {
        "action": "plan",
        "plan": allocate_plan(total, tasks),
        "reply": "",
    }


def plan_summary(plan: dict[str, Any]) -> str:
    blocks = plan.get("blocks") or []
    if not blocks:
        return "还没有具体安排。"
    pieces = []
    for index, block in enumerate(blocks):
        prefix = "先" if index == 0 else "再"
        pieces.append(f"{prefix}{block.get('task')}{block.get('minutes')}分钟")
    return f"还有{plan.get('minutes', 0)}分钟，可以这样安排：" + "，".join(pieces) + "。"


def plan_metadata(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "total_minutes": int(plan.get("minutes") or 0),
        "tasks": list(plan.get("tasks") or []),
        "blocks": [dict(block) for block in plan.get("blocks") or []],
    }


__all__ = [
    "allocate_plan",
    "parse_study_plan_request",
    "plan_metadata",
    "plan_summary",
]
