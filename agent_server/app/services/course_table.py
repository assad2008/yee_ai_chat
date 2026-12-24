"""Course-table occurrence rules (weekly, term weeks, parity, exceptions)."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any


def _date(value: object) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def weekday_from_rule(repeat_rule: object, metadata: dict[str, Any]) -> int | None:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = str(repeat_rule or "").strip().lower()
    if raw.startswith("weekly:"):
        value = raw.split(":", 1)[1].strip()
        if value.isdigit():
            number = int(value)
            if 0 <= number <= 6:
                return number
            if 1 <= number <= 7:
                return number - 1
        names = "一二三四五六日天"
        if value in names:
            return names.index(value) % 7
    value = meta.get("weekday")
    if isinstance(value, str):
        value = value.strip().lower().removeprefix("星期").removeprefix("周")
        names = "一二三四五六日天"
        if value in names:
            return names.index(value) % 7
    if isinstance(value, int) and 0 <= value <= 6:
        return value
    return None


def course_occurs(
    item: dict[str, Any], target: dt.date
) -> tuple[bool, str]:
    """Return (occurs, reason_if_not) for one schedule/course item."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    repeat = str(item.get("repeat_rule") or "").strip().lower()
    local_date = _date(item.get("local_date"))
    status = str(item.get("status") or "active")
    if status != "active":
        return False, "inactive"
    if not repeat:
        return (local_date == target, "" if local_date == target else "not_date")
    weekday = weekday_from_rule(repeat, meta)
    if weekday is None or weekday != target.weekday():
        return False, "weekday"
    term_start = _date(meta.get("term_start")) or local_date
    term_end = _date(meta.get("term_end"))
    if term_start is not None and target < term_start:
        return False, "before_term"
    if term_end is not None and target > term_end:
        return False, "after_term"
    exceptions = {
        str(value).strip()
        for value in list(meta.get("exceptions") or [])
        if str(value).strip()
    }
    if target.isoformat() in exceptions:
        return False, "exception"
    parity = str(meta.get("week_parity") or "all").strip().lower()
    if parity in {"odd", "even"}:
        if term_start is None:
            return False, "parity_without_term"
        week_number = ((target - term_start).days // 7) + 1
        if week_number % 2 == 1 and parity == "odd":
            return True, ""
        if week_number % 2 == 0 and parity == "even":
            return True, ""
        return False, "week_parity"
    return True, ""


def courses_for_date(
    items: list[dict[str, Any]], target: dt.date
) -> list[dict[str, Any]]:
    result = [
        item
        for item in items
        if item.get("kind") == "course" and course_occurs(item, target)[0]
    ]
    result.sort(
        key=lambda item: (
            int((item.get("metadata") or {}).get("period") or 99),
            str(item.get("summary") or ""),
        )
    )
    return result


def normalize_course_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    meta = dict(raw)
    weekday = meta.get("weekday")
    if isinstance(weekday, str):
        text = weekday.strip().lower().removeprefix("星期").removeprefix("周")
        names = "一二三四五六日天"
        if text in names:
            meta["weekday"] = names.index(text) % 7
        elif text.isdigit():
            value = int(text)
            meta["weekday"] = value - 1 if 1 <= value <= 7 else max(0, min(6, value))
    try:
        if meta.get("period") is not None:
            meta["period"] = max(1, min(12, int(meta["period"])))
    except (TypeError, ValueError):
        meta.pop("period", None)
    exceptions = meta.get("exceptions")
    if isinstance(exceptions, list):
        meta["exceptions"] = sorted(
            {
                value
                for value in (str(item).strip() for item in exceptions)
                if _date(value) is not None
            }
        )
    parity = str(meta.get("week_parity") or "all").strip().lower()
    meta["week_parity"] = parity if parity in {"odd", "even"} else "all"
    for key in ("term_start", "term_end"):
        if meta.get(key) and _date(meta[key]) is None:
            raise ValueError(f"{key} 应为 YYYY-MM-DD")
    if meta.get("term_start") and meta.get("term_end"):
        if _date(meta["term_end"]) < _date(meta["term_start"]):  # type: ignore[operator]
            raise ValueError("学期结束日期不能早于开始日期")
    return meta


def resolve_day_phrase(text: str, today: dt.date) -> tuple[dt.date, str]:
    """Resolve today/tomorrow/day-after/weekday/next-week expressions."""
    compact = re.sub(r"\s+", "", str(text or ""))
    if "大后天" in compact:
        return today + dt.timedelta(days=3), "大后天"
    if "后天" in compact:
        return today + dt.timedelta(days=2), "后天"
    if "明天" in compact:
        return today + dt.timedelta(days=1), "明天"
    if "今天" in compact:
        return today, "今天"
    match = re.search(r"(下周|这周|本周|下个?星期|这个?星期)?(?:星期|周)([一二三四五六日天])", compact)
    if match:
        names = "一二三四五六日"
        wanted = names.index("日" if match.group(2) == "天" else match.group(2))
        prefix = match.group(1) or ""
        if prefix.startswith("下周") or prefix.startswith("下星期"):
            monday_next = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=7)
            target = monday_next + dt.timedelta(days=wanted)
        else:
            delta = (wanted - today.weekday()) % 7
            if "下周" not in compact and delta == 0 and not prefix:
                delta = 0
            target = today + dt.timedelta(days=delta)
        return target, f"星期{'一二三四五六日'[wanted]}"
    return today, "今天"


__all__ = [
    "course_occurs",
    "courses_for_date",
    "normalize_course_metadata",
    "resolve_day_phrase",
    "weekday_from_rule",
]
