"""Locally sourced daily knowledge and “today in history” delivery."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from ..knowledge.encyclopedia_data import (
    choose_daily_fact,
    history_for_date,
)

_COMPACT_RE = re.compile(r"[\s，,。！？、；;：:]")


def detect_knowledge_request(text: object, last_kind: str = "") -> str | None:
    compact = _COMPACT_RE.sub("", str(text or ""))
    if not compact:
        return None
    if any(
        cue in compact
        for cue in (
            "历史上的今天",
            "历史上的今日",
            "今天历史上发生了什么",
            "今天在历史上发生了什么",
        )
    ):
        return "history"
    if any(
        cue in compact
        for cue in (
            "每日知识",
            "每天一个知识",
            "今天讲个知识",
            "讲一条知识",
            "来个知识卡片",
            "每日一知",
        )
    ):
        return "daily"
    if last_kind and any(
        cue in compact
        for cue in ("再说一条", "再来一条", "再讲一条", "换一条知识", "再听一条")
    ):
        return last_kind
    if any(cue in compact for cue in ("展开讲讲", "详细讲讲", "再详细点")) and last_kind:
        return "expand"
    return None


def knowledge_reply(
    kind: str,
    day: dt.date,
    recent_ids: list[str],
    last_item: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return (speech, content_kind, content_id).  No unsupported facts."""
    if kind == "expand" and last_item:
        return (
            f"再展开一点：{last_item.get('fact') or last_item.get('fact_text')}"
            f"（来源：{last_item.get('source', '本地审核资料')}）。"
            "可以先记住这个核心，再把它讲给身边的人听。",
            str(last_item.get("_content_kind") or "daily"),
            str(last_item.get("id") or ""),
        )
    if kind == "history":
        entries = history_for_date(day)
        if not entries:
            return (
                f"本地审核资料里没有收录{day.month}月{day.day}日的历史事件，"
                "我不编造。可以听一条每日知识。",
                "history",
                "",
            )
        recent = set(recent_ids)
        selected = next((item for item in entries if item.get("title") not in recent), entries[0])
        return (
            f"历史上的今天，{selected.get('year')}年{selected.get('month')}月"
            f"{selected.get('day')}日：{selected.get('title')}。{selected.get('fact')}"
            f"（来源：{selected.get('source')}）",
            "history",
            str(selected.get("title") or ""),
        )
    fact = choose_daily_fact(day, recent_ids)
    if recent_ids and fact["id"] in set(recent_ids):
        # All local facts were seen recently; start a new rotation but say so.
        speech = (
            f"本地审核卡片都听过了，先从第一条再复习：{fact['title']}。"
            f"{fact['fact']}（来源：{fact['source']}）"
        )
    else:
        speech = (
            f"每日知识：{fact['title']}。{fact['fact']}（来源：{fact['source']}）"
        )
    return speech, "daily", str(fact["id"])


__all__ = ["detect_knowledge_request", "knowledge_reply"]
