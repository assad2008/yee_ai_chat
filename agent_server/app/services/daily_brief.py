"""Daily-life record parsing and on-demand brief composition (phase three).

This module is deterministic: it records short user-facing items in the
authorized profile's schedule table, never promises device alarms, and builds
a brief only from the rows visible to that profile.  Actual offline
countdowns/alarms belong to phase four.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from ..core.profile_store import ProfileStore
from ..core.settings import Settings
from ..knowledge.math_quiz import _chinese_number
from .course_table import courses_for_date, resolve_day_phrase

_CLEAN_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACE_RE = re.compile(r"\s+")
_WEEKDAY_CN = "一二三四五六日"
_CN_PERIOD = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10,
}
_PERIOD_START = {
    1: "08:00", 2: "08:50", 3: "09:50", 4: "10:40",
    5: "13:30", 6: "14:20", 7: "15:20", 8: "16:10",
    9: "17:00", 10: "18:00",
}


@dataclass(slots=True)
class ScheduleIntent:
    action: str  # add_todos | add_course | add_countdown | reading | clarify
    items: list[dict[str, Any]] = field(default_factory=list)
    reply: str = ""
    book: str = ""
    page: int = 0
    delta: bool = False


def _zone(settings: Settings) -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone or "Asia/Shanghai")
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def local_now(settings: Settings, now: dt.datetime | None = None) -> dt.datetime:
    zone = _zone(settings)
    if now is None:
        return dt.datetime.now(zone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    return now.astimezone(zone)


def _clean(value: object, limit: int = 120) -> str:
    return _SPACE_RE.sub(" ", _CLEAN_RE.sub("", str(value or ""))).strip()[:limit]


def _number(token: str) -> int | None:
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    return _chinese_number(token)


def _date_from_value(
    text: str, today: dt.date
) -> tuple[dt.date | None, str]:
    """Extract one supported absolute/relative date; return remaining text."""
    match = re.search(
        r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", text
    )
    if match:
        year = int(match.group(1)) if match.group(1) else today.year
        try:
            parsed = dt.date(year, int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None, text
        return parsed, (text[: match.start()] + text[match.end():]).strip()
    if "大后天" in text:
        return today + dt.timedelta(days=3), text.replace("大后天", "", 1)
    if "后天" in text:
        return today + dt.timedelta(days=2), text.replace("后天", "", 1)
    if "明天" in text:
        return today + dt.timedelta(days=1), text.replace("明天", "", 1)
    if "今天" in text:
        return today, text.replace("今天", "", 1)
    return None, text


def _time_from_value(
    text: str,
) -> tuple[str, str, bool]:
    """Return (HH:MM, remaining, ambiguous) for a simple Chinese clock time."""
    match = re.search(
        r"(上午|早上|早晨|中午|下午|晚上)?([零〇一二两三四五六七八九十\d]{1,3})点(半)?",
        text,
    )
    if not match:
        return "", text, False
    period = match.group(1) or ""
    hour = _number(match.group(2))
    if hour is None or not 0 <= hour <= 24:
        return "", text, False
    if not period and 1 <= hour <= 12 and "下午" not in text and "晚上" not in text:
        # Explicitly ask when the day-part is unknown rather than guessing.
        return "", text, True
    if period in {"下午", "晚上"} and hour < 12:
        hour += 12
    if period == "中午" and hour < 11:
        hour += 12
    if hour == 24:
        hour = 0
    minute = "30" if match.group(3) else "00"
    rest = (text[: match.start()] + text[match.end():]).strip()
    return f"{hour:02d}:{minute}", rest, False


def _split_todo_clauses(raw: str) -> list[str]:
    text = _clean(raw, 240)
    text = re.sub(
        r"^(?:请|请帮我|帮我|麻烦)?(?:记一下|记下来|记个待办|记条待办|记个事|记一下待办|"
        r"添加待办|加个待办|加一条待办|提醒我|待办)[，,：:\s]*",
        "",
        text,
    )
    text = text.strip("，,。；; ")
    if not text:
        return []
    # Semicolons, commas and explicit “再/还有/以及/另外” separate short
    # tasks.  A bare comma inside one phrase is preserved when no task cue
    # follows it.
    parts = re.split(
        r"\s*[；;]\s*|\s*[，,]\s*(?=再|还有|以及|另外|然后|接着)\s*|"
        r"\s*(?:还有|以及|另外|然后)\s*",
        text,
    )
    if len(parts) == 1:
        # “记一下数学作业、语文作业” is a compact two-item list.
        parts = re.split(r"[、]\s*", parts[0])
    if len(parts) == 1:
        # Two clauses separated by a plain comma when the second has its own
        # duration/verb are commonly two tasks.
        candidate = re.split(r"[，,]\s*", parts[0])
        if len(candidate) == 2 and all(len(item.strip()) >= 3 for item in candidate):
            if any(
                re.search(r"(?:分钟|页|题|遍|次|作业|口算|阅读|练习|背|读|写|练)", item)
                for item in candidate
            ):
                parts = candidate
    cleaned = [
        re.sub(r"^(?:再|还有|以及|另外|然后|接着)\s*", "", part.strip())
        for part in parts
    ]
    return [_clean(part, 100) for part in cleaned if _clean(part, 100)]


def _schedule_write_blocked(text: str) -> bool:
    from .profile_memory import indirect_change
    return indirect_change(text) or bool(re.search(
        r"什么课|哪[些一门节]*课|几节课|什么科目|上什么|哪一节|第几节|课程表|课表|"
        r"第[一二三四五六七八九十0-9]+节(?:课)?(?:是|上|教)?(?:什么|哪|有课|有啥|有没|是不是|谁)",
        text,
    ))


def parse_schedule_request(
    text: object,
    settings: Settings,
    *,
    now: dt.datetime | None = None,
) -> ScheduleIntent | None:
    raw = _clean(text, 300)
    if not raw or _schedule_write_blocked(raw):
        return None
    compact = re.sub(r"[，,。！？、；;：:\s]", "", raw)
    current = local_now(settings, now)
    today = current.date()

    # Reading progress is phrased conversationally, without a “记一下” cue.
    reading = re.search(
        r"(?:《(?P<title>[^》]{1,30})》)?.*?"
        r"(?P<cue>读到第?|看到第?|又读了|多读了|又看了|读了)(?P<page>[0-9零〇一二两三四五六七八九十百]+)页",
        raw,
    )
    if reading and ("读" in raw or "看" in raw) and not any(
        cue in raw for cue in ("怎么做", "是什么题", "预览")
    ):
        page = _number(reading.group("page"))
        if page is not None and 1 <= page <= 5000:
            cue = reading.group("cue")
            book = (reading.group("title") or "").strip()
            return ScheduleIntent(
                "reading",
                book=book,
                page=page,
                delta=("又" in cue or "多" in cue),
            )

    # Weekly course-table entry.
    course = re.fullmatch(
        r"(?:请|请帮我|帮我)?(?:记一下|记下来|记住|添加|加一下)?(?:每)?(?:周|星期)([一二三四五六日天])"
        r"(?:的)?第?([0-9一二三四五六七八九十]+)节(?:课)?(?:是|上|教)?(?P<subject>.+)",
        compact,
    )
    if course:
        weekday = "一二三四五六日".index(
            "日" if course.group(1) == "天" else course.group(1)
        )
        period = _number(course.group(2))
        subject = _clean(course.group("subject"), 60)
        subject = re.sub(r"(?:课|吧|哦|呀)$", "", subject) or "课程"
        if period is not None and 1 <= period <= 12:
            return ScheduleIntent(
                "add_course",
                items=[
                    {
                        "kind": "course",
                        "summary": subject,
                        "repeat_rule": f"weekly:{weekday}",
                        "local_time": _PERIOD_START.get(period, ""),
                        "metadata": {"period": period, "weekday": weekday},
                    }
                ],
            )

    reminder_cue = any(
        cue in compact
        for cue in (
            "记一下",
            "记下来",
            "帮我记",
            "提醒我",
            "记个待办",
            "记条待办",
            "记一条待办",
            "加个待办",
            "加一条待办",
            "添加待办",
        )
    )
    countdown_cue = reminder_cue or "记住" in compact
    if not countdown_cue:
        # Countdown/date records also require an explicit remember cue.
        return None

    # A date-bearing event is a server-side memory item (not a device alarm).
    date_value, rest = _date_from_value(compact, today)
    if date_value is not None and any(
        word in compact
        for word in ("考试", "比赛", "纪念日", "生日", "开学", "放假", "截止", "活动")
    ):
        summary = re.sub(
            r"^(?:请|请帮我|帮我|麻烦)?(?:记一下|记下来|记住|记个待办|记条待办|记个事|"
            r"添加待办|加个待办|提醒我|待办)",
            "",
            rest,
        )
        summary = re.sub(r"(?:在|是|到)$", "", summary).strip("，,。；; ")
        if not summary:
            return ScheduleIntent(
                "clarify", reply="要记的考试或纪念日名称是什么？"
            )
        return ScheduleIntent(
            "add_countdown",
            items=[
                {
                    "kind": "countdown",
                    "summary": _clean(summary, 100),
                    "local_date": date_value.isoformat(),
                }
            ],
        )
    if not reminder_cue:
        return None

    # Generic todos: one or two short clauses.  Unknown clock periods are
    # clarified instead of recording a guess.
    clauses = _split_todo_clauses(raw)
    if not clauses:
        return ScheduleIntent("clarify", reply="要记什么待办？告诉我具体内容。")
    items: list[dict[str, Any]] = []
    for clause in clauses[:10]:
        if re.search(r"(?:提醒|闹钟).*(?:响铃|叫我起床)|叫我起床", clause):
            # No phase-three promise of an automatic alarm.
            pass
        date_val, remaining = _date_from_value(clause, today)
        time_value, remaining, ambiguous = _time_from_value(remaining)
        if ambiguous:
            return ScheduleIntent(
                "clarify",
                reply="是上午还是晚上？请把时间说完整，我再记下来。",
            )
        summary = remaining.strip("，,。；;：: ")
        summary = re.sub(
            r"^(?:提醒我|请|要|需要|去|把|有个|有)", "", summary
        ).strip()
        if not summary:
            continue
        items.append(
            {
                "kind": "todo",
                "summary": _clean(summary, 100),
                "local_date": (date_val or today).isoformat(),
                "local_time": time_value,
                "metadata": {"explicit_reminder": bool(re.search(r"提醒我|待办", compact))},
            }
        )
    if not items:
        return ScheduleIntent("clarify", reply="要记什么待办？告诉我具体内容。")
    return ScheduleIntent("add_todos", items=items)


def _operation_for(
    profile_id: int, request_text: str, index: int, prefix: str
) -> str:
    if prefix:
        return f"{prefix}:{index}"[:96]
    digest = hashlib.sha256(
        f"{profile_id}|{_clean(request_text, 200)}".encode("utf-8")
    ).hexdigest()[:24]
    return f"voice:{digest}:{index}"


def apply_schedule_intent(
    store: ProfileStore,
    profile_id: int,
    intent: ScheduleIntent,
    *,
    raw_text: str = "",
    operation_prefix: str = "",
    now: dt.datetime | None = None,
    settings: Settings | None = None,
) -> str:
    """Apply a parsed schedule/reading intent and speak only per-item results."""
    if intent.action == "clarify":
        return intent.reply or "请再说具体一点。"
    if intent.action == "reading":
        return _apply_reading(
            store, profile_id, intent, now=now, settings=settings
        )
    items = [dict(item) for item in intent.items]
    for index, item in enumerate(items):
        item["operation_id"] = _operation_for(
            profile_id, raw_text or str(item.get("summary") or ""), index, operation_prefix
        )
    results = store.add_schedule_items(profile_id, items, operation_id_prefix="")
    ok_results = [item for item in results if item.get("ok") and item.get("item")]
    if not ok_results:
        count = len(items)
        return f"这次{count}项都没有保存成功，没有写入记录。请稍后再试。"
    result_by_index = {int(row.get("index", -1)): row for row in results}
    details: list[str] = []
    for index, item in enumerate(items[:10]):
        label = str(item.get("summary") or "这一项")
        outcome = result_by_index.get(index)
        if not outcome or not outcome.get("ok"):
            details.append(f"{label}：没有保存成功，请稍后再试")
        elif outcome.get("duplicate"):
            details.append(f"{label}：之前已经记过，没有重复写入")
        else:
            details.append(f"{label}：已保存")
    prefix = "日程记录结果：" + "；".join(details) + "。"
    if intent.action == "add_course":
        prefix += "这条是课程表记录，需要时可以直接问第一节是什么课。"
    elif intent.action == "add_countdown":
        prefix += "这是服务端日程记录，不会自动响铃；要设备提醒属于后续离线任务能力。"
    else:
        prefix += "只是记录待办，不会自动响铃提醒。"
    return prefix


def _apply_reading(
    store: ProfileStore,
    profile_id: int,
    intent: ScheduleIntent,
    *,
    now: dt.datetime | None = None,
    settings: Settings | None = None,
) -> str:
    items = store.list_schedule_items(profile_id, kind="reading")
    book = intent.book or ""
    existing = None
    if book:
        for item in items:
            if book in str(item.get("summary") or ""):
                existing = item
                break
    else:
        if len(items) == 1:
            existing = items[0]
            book = str(existing.get("summary") or "阅读")
        elif len(items) > 1:
            titles = "、".join(str(item.get("summary") or "") for item in items[:4])
            return f"现在有几本书的阅读记录：{titles}。你想记录哪一本？请带上书名。"
        else:
            book = "阅读"
    name = book or "阅读"
    old_page = int((existing or {}).get("metadata", {}).get("page") or 0)
    if intent.delta:
        if existing is None or old_page <= 0:
            return f"还没有《{name}》读到第几页的起点，先告诉我“读到第几页”，再说“又读了多少页”。"
        new_page = old_page + intent.page
    else:
        new_page = intent.page
    date_value = local_now(
        settings or Settings(timezone="Asia/Shanghai"), now=now
    ).date().isoformat()
    if existing is not None:
        store.update_schedule_item(
            profile_id,
            int(existing["id"]),
            local_date=date_value,
            metadata={**existing.get("metadata", {}), "page": new_page},
            expected_revision=int(existing["revision"]),
        )
    else:
        store.add_schedule_item(
            profile_id,
            "reading",
            name,
            local_date=date_value,
            metadata={"page": new_page},
        )
    if intent.delta:
        return f"记下了，{name}又读了{intent.page}页，现在读到第{new_page}页。"
    return f"记下了，{name}读到第{new_page}页。"


def _weekday(text: str) -> int | None:
    match = re.search(r"(?:星期|周)([一二三四五六日天])", text)
    if not match:
        return None
    return "一二三四五六日".index("日" if match.group(1) == "天" else match.group(1))


def schedule_query_reply(
    text: object,
    store: ProfileStore,
    profile_id: int,
    settings: Settings,
    *,
    now: dt.datetime | None = None,
) -> str | None:
    """Answer deterministic schedule/todo/countdown/reading queries."""
    raw = _clean(text, 200)
    compact = re.sub(r"[，,。！？、；;：:\s]", "", raw)
    if not compact:
        return None
    current = local_now(settings, now)
    today = current.date()

    if "还有吗" in compact:
        return None  # handled by ConnectionSession's bounded brief cache
    if wants_daily_brief(compact):
        return None  # handled by build_brief with optional weather

    if _schedule_write_blocked(raw) and re.search(
        r"改成|改为|换成|修改|更新待办|完成|做完|做好|恢复|重新打开|删掉|取消|撤销|不用提醒", compact
    ):
        return "没有修改待办。"
    # Edit an active todo in place.
    edit = re.match(
        r"^(?:把|将)(?:待办)?(?P<old>.+?)(?:改成|改为|换成|修改为)(?P<new>.+)$",
        compact,
    )
    if edit or any(cue in compact for cue in ("修改待办", "改一下待办", "更新待办")):
        if edit:
            old_text = re.sub(r"^(?:待办)?", "", edit.group("old"))
            new_text = edit.group("new").strip()
        else:
            return "请说“把哪项待办改成什么”，例如“把读书改成读书二十分钟”。"
        if not new_text:
            return "请告诉我改成什么，例如“把读书改成读书二十分钟”。"
        todos = store.list_schedule_items(profile_id, kind="todo", status="active")
        target = _match_item(todos, old_text)
        if target is None:
            return f"待办里没有找到“{old_text}”。"
        updated = store.update_schedule_item(
            profile_id, int(target["id"]), summary=new_text
        )
        return f"好，已把“{target['summary']}”改为“{new_text}”。" if updated else "修改没有保存成功。"

    # Reopen a completed todo.
    if any(cue in compact for cue in ("恢复为待办", "恢复成待办", "重新打开", "撤销完成", "恢复待办")):
        what = re.sub(r"^(?:把|将)?(?:帮我)?", "", compact)
        what = re.sub(
            r"(?:恢复为待办|恢复成待办|恢复待办|重新打开|撤销完成|恢复)$",
            "",
            what,
        ).strip()
        what = re.sub(r"(?:为|成|的)?待办$", "", what).strip()
        done_items = store.list_schedule_items(profile_id, kind="todo", status="done")
        target = _match_item(done_items, what)
        if target is None:
            return "没有找到要恢复的已完成待办。"
        store.update_schedule_item(profile_id, int(target["id"]), status="active")
        return f"好，已把“{target['summary']}”恢复为待办。"

    # Complete/cancel todos.
    done = re.match(r"^(?:我)?(?:已经)?(?:做完|完成|做好)(?P<what>.+?)(?:了|啦)?$", compact)
    if done or ("做完" in compact and any(w in compact for w in ("作业", "读书", "待办"))):
        what = done.group("what") if done else re.sub(r"做完|了|啦", "", compact)
        todos = store.list_schedule_items(profile_id, kind="todo", status="active")
        target = _match_item(todos, what)
        if target is None:
            return f"待办里没有找到“{what}”。可以先说“看看待办”。"
        updated = store.update_schedule_item(
            profile_id, int(target["id"]), status="done"
        )
        return f"好，已把“{target['summary']}”标记为完成。" if updated else "标记没有保存成功。"
    if any(cue in compact for cue in ("删掉待办", "取消待办", "撤销待办", "不用提醒", "删掉")):
        what = re.sub(
            r"^(?:帮我)?(?:删掉待办|取消待办|撤销待办|不用提醒|删掉|取消)", "", compact
        )
        todos = store.list_schedule_items(profile_id, kind="todo", status="active")
        target = _match_item(todos, what)
        if target is None:
            return "待办里没有找到要取消的那一项。"
        store.cancel_schedule_item(profile_id, int(target["id"]))
        return f"好，已取消待办“{target['summary']}”。"

    # Countdown query.
    count_match = re.search(r"(?:离|距离)(?P<name>.+?)(?:还有|还)(?:几|多少)天", compact)
    if count_match:
        name = count_match.group("name")
        events = store.list_schedule_items(profile_id, kind="countdown")
        target_item = _match_item(events, name)
        if target_item is None or not target_item.get("local_date"):
            return f"日程里没有找到“{name}”的日期，先告诉我具体哪一天。"
        try:
            target_day = dt.date.fromisoformat(str(target_item["local_date"]))
        except ValueError:
            return "那条日期的格式不正确，请重新记录。"
        days = (target_day - today).days
        if days > 0:
            return f"离“{target_item['summary']}”还有{days}天。"
        if days == 0:
            return f"“{target_item['summary']}”就是今天。"
        return f"“{target_item['summary']}”已经过去{-days}天，不会自动顺延到下一年。"

    # Course query.
    if any(
        cue in compact
        for cue in ("什么课", "有哪些课", "有哪些课程", "第一节", "第一节课", "课程表", "课表")
    ):
        target_day, day_label = resolve_day_phrase(compact, today)
        courses = store.list_schedule_items(profile_id, kind="course")
        matched = courses_for_date(courses, target_day)
        period_match = re.search(r"第([一二三四五六七八九十\d]+)节", compact)
        if period_match:
            period = _number(period_match.group(1))
            matched = [
                item
                for item in matched
                if int((item.get("metadata") or {}).get("period") or 0) == period
            ]
        if not matched:
            return f"课表里还没有记录{day_label}对应的课程。"
        if period_match and len(matched) == 1:
            item = matched[0]
            period = int((item.get("metadata") or {}).get("period") or 0)
            label = ("第" + str(period) + "节") if period else "这节课"
            return f"{label}是{item['summary']}。"
        rows = []
        for item in matched[:6]:
            period = int((item.get("metadata") or {}).get("period") or 0)
            rows.append(f"第{period}节{item['summary']}" if period else str(item["summary"]))
        return "；".join(rows) + "。"

    # Reading progress.
    if any(cue in compact for cue in ("阅读进度", "读到哪", "读到多少页", "阅读记录")):
        items = store.list_schedule_items(profile_id, kind="reading")
        if not items:
            return "还没有阅读记录。"
        rows = []
        for item in items[:5]:
            page = (item.get("metadata") or {}).get("page")
            rows.append(f"{item['summary']}读到第{page}页" if page else str(item["summary"]))
        return "；".join(rows) + "。"

    # Todo listing.
    if any(cue in compact for cue in ("待办", "作业清单", "有什么任务", "有哪些任务")):
        todos = store.list_schedule_items(profile_id, kind="todo", status="active")
        if not todos:
            return "现在没有待办。"
        rows = [str(item["summary"]) for item in todos[:8]]
        return f"现在有{len(todos)}项待办：{'；'.join(rows)}。"
    return None


def _match_item(items: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    value = _clean(query, 100)
    if not value:
        return None
    for item in items:
        summary = str(item.get("summary") or "")
        if value == summary or value in summary or summary in value:
            return item
    return None


def _today_courses(
    store: ProfileStore, profile_id: int, today: dt.date
) -> list[dict[str, Any]]:
    return courses_for_date(
        store.list_schedule_items(profile_id, kind="course"), today
    )


def brief_parts(
    store: ProfileStore,
    profile_id: int,
    settings: Settings,
    *,
    now: dt.datetime | None = None,
    weather_text: str = "",
    target_date: dt.date | None = None,
    target_label: str = "今天",
) -> list[str]:
    """Build at most six spoken segments; caller reads the first three and can
    resume with “还有吗”."""
    current = local_now(settings, now)
    today = current.date()
    target = target_date or today
    is_today = target == today
    label = target_label or ("今天" if is_today else "那天")
    parts: list[str] = []
    if weather_text:
        parts.append(_clean(weather_text, 100))
    courses = _today_courses(store, profile_id, target)
    if courses:
        names = "、".join(
            f"第{int((item.get('metadata') or {}).get('period') or 0)}节{item['summary']}"
            if (item.get("metadata") or {}).get("period")
            else str(item["summary"])
            for item in courses[:4]
        )
        parts.append(f"{label}有课程：{names}。")
    todos = [
        item
        for item in store.list_schedule_items(profile_id, kind="todo", status="active")
        if not item.get("local_date")
        or item["local_date"] <= max(today, target).isoformat()
    ]
    if todos:
        names = "、".join(str(item["summary"]) for item in todos[:4])
        parts.append(f"待办还有{len(todos)}项：{names}。")
    events = []
    for item in store.list_schedule_items(profile_id, kind="countdown"):
        try:
            days = (dt.date.fromisoformat(str(item["local_date"])) - today).days
        except (TypeError, ValueError):
            continue
        if 0 <= days <= 30:
            events.append(
                f"{item['summary']}"
                + ("就是今天" if days == 0 else f"还有{days}天")
            )
    if events:
        parts.append("、".join(events[:3]) + "。")
    reading = store.list_schedule_items(profile_id, kind="reading")
    if reading and is_today:
        item = reading[0]
        page = (item.get("metadata") or {}).get("page")
        if page:
            parts.append(f"{item['summary']}目前读到第{page}页。")
    if not parts:
        parts.append(f"{label}没有记录课程、待办或纪念日。")
    # Keep the time/date header separate; caller prepends it.
    return parts[:6]


def brief_header(
    settings: Settings,
    *,
    now: dt.datetime | None = None,
    target_date: dt.date | None = None,
    target_label: str = "今天",
) -> str:
    current = local_now(settings, now)
    target = target_date or current.date()
    week = "一二三四五六日"[target.weekday()]
    if target == current.date() and target_label == "今天":
        return f"今天是{target.month}月{target.day}日，星期{week}。"
    label = target_label or "那天"
    return f"{label}是{target.month}月{target.day}日，星期{week}。"


def resolve_brief_target(
    text: object, settings: Settings, *, now: dt.datetime | None = None
) -> tuple[dt.date, str]:
    today = local_now(settings, now).date()
    return resolve_day_phrase(str(text or ""), today)


def wants_daily_brief(text: object) -> bool:
    compact = re.sub(r"[，,。！？、；;：:\s]", "", str(text or ""))
    if any(
        phrase in compact
        for phrase in (
            "播报今天的安排",
            "今天的安排",
            "今天有什么安排",
            "今天有哪些安排",
            "今天总结",
            "晚间回顾",
        )
    ):
        return True
    if any(day in compact for day in ("明天", "后天", "大后天", "下周", "这周", "本周")):
        return bool(re.search(r"(?:安排|总结|回顾|日程|有什么|有哪些)", compact))
    return False


def is_schedule_query(text: object) -> bool:
    compact = re.sub(r"[，,。！？、；;：:\s]", "", str(text or ""))
    if not compact:
        return False
    if any(
        phrase in compact
        for phrase in (
            "待办",
            "作业清单",
            "有什么任务",
            "有哪些任务",
            "课程表",
            "什么课",
            "有哪些课",
            "阅读进度",
            "读到哪",
            "阅读记录",
            "删掉待办",
            "取消待办",
            "撤销待办",
            "不用提醒",
            "修改待办",
            "改一下待办",
            "更新待办",
            "恢复为待办",
            "恢复成待办",
            "恢复待办",
            "撤销完成",
            "做完了",
            "做完了",
        )
    ):
        return True
    return bool(
        re.search(r"(?:离|距离).+(?:还有|还).+(?:几|多少)天", compact)
        or re.search(r"^(?:我)?(?:已经)?(?:做完|完成|做好).+", compact)
        or re.search(r"^(?:把|将)(?:待办)?.+(?:改成|改为|换成|修改为).+", compact)
    )


__all__ = [
    "ScheduleIntent",
    "apply_schedule_intent",
    "brief_header",
    "brief_parts",
    "is_schedule_query",
    "local_now",
    "parse_schedule_request",
    "schedule_query_reply",
    "resolve_brief_target",
    "wants_daily_brief",
]
