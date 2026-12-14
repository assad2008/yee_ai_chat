"""Chinese public holidays and make-up workdays.

Data comes from the State Council notices 国办发明电〔2025〕7号 (2026) and
国办发明电〔2026〕10号 (2027).  The table is static, so a new year must be added
after the annual notice is published (usually early November of the year
before).

内置中国法定节假日与调休上班日（2026—2027 年）。数据表随国务院办公厅年度
通知手工更新，未内置的年份查询时抛 :class:`HolidayError`，不做推算。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

SOURCE = "国务院办公厅"
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


class HolidayError(ValueError):
    """A user-safe holiday lookup error.

    消息直接展示给用户，会列出当前已内置的年份。
    """


@dataclass(frozen=True)
class Holiday:
    """一个节假日区间，``workdays`` 是因调休而需要上班的周末日期。"""
    name: str
    start: dt.date
    end: dt.date
    workdays: tuple[dt.date, ...] = ()


# 年份 -> 该年节假日原始表；日期写成 ISO 字符串，workdays 为调休上班日。
_RAW: dict[int, list[dict]] = {
    2026: [
        {
            "name": "元旦",
            "start": "2026-01-01",
            "end": "2026-01-03",
            "workdays": ["2026-01-04"],
        },
        {
            "name": "春节",
            "start": "2026-02-15",
            "end": "2026-02-23",
            "workdays": ["2026-02-14", "2026-02-28"],
        },
        {"name": "清明节", "start": "2026-04-04", "end": "2026-04-06"},
        {
            "name": "劳动节",
            "start": "2026-05-01",
            "end": "2026-05-05",
            "workdays": ["2026-05-09"],
        },
        {"name": "端午节", "start": "2026-06-19", "end": "2026-06-21"},
        {"name": "中秋节", "start": "2026-09-25", "end": "2026-09-27"},
        {
            "name": "国庆节",
            "start": "2026-10-01",
            "end": "2026-10-07",
            "workdays": ["2026-09-20", "2026-10-10"],
        },
    ],
    2027: [
        {"name": "元旦", "start": "2027-01-01", "end": "2027-01-03"},
        {
            "name": "春节",
            "start": "2027-02-05",
            "end": "2027-02-13",
            "workdays": ["2027-01-31", "2027-02-14"],
        },
        {"name": "清明节", "start": "2027-04-03", "end": "2027-04-05"},
        {
            "name": "劳动节",
            "start": "2027-05-01",
            "end": "2027-05-05",
            "workdays": ["2027-05-08"],
        },
        {"name": "端午节", "start": "2027-06-09", "end": "2027-06-09"},
        {"name": "中秋节", "start": "2027-09-15", "end": "2027-09-15"},
        {
            "name": "国庆节",
            "start": "2027-10-01",
            "end": "2027-10-07",
            "workdays": ["2027-09-26", "2027-10-09"],
        },
    ],
}


def _build(year: int) -> tuple[Holiday, ...]:
    """把 ``_RAW`` 的字典表转成按开始日期排序的 :class:`Holiday` 元组。"""
    items: list[Holiday] = []
    for raw in _RAW[year]:
        items.append(
            Holiday(
                name=str(raw["name"]),
                start=dt.date.fromisoformat(raw["start"]),
                end=dt.date.fromisoformat(raw["end"]),
                workdays=tuple(
                    dt.date.fromisoformat(day) for day in raw.get("workdays", [])
                ),
            )
        )
    items.sort(key=lambda item: item.start)
    return tuple(items)


_HOLIDAYS: dict[int, tuple[Holiday, ...]] = {year: _build(year) for year in _RAW}


def available_years() -> list[int]:
    """返回已内置数据的年份列表（升序）。"""
    return sorted(_HOLIDAYS)


def _year_items(year: int) -> tuple[Holiday, ...]:
    """取某年的节假日；年份未内置时给出可用年份提示。"""
    items = _HOLIDAYS.get(year)
    if items is None:
        years = "、".join(str(item) for item in available_years())
        raise HolidayError(f"暂未内置 {year} 年节假日数据（已内置 {years} 年）")
    return items


def _serialize(holiday: Holiday) -> dict:
    """把 :class:`Holiday` 转成可直接 JSON 序列化的字典，``days`` 为含首尾的天数。"""
    return {
        "name": holiday.name,
        "start": holiday.start.isoformat(),
        "end": holiday.end.isoformat(),
        "days": (holiday.end - holiday.start).days + 1,
        "workdays": [day.isoformat() for day in holiday.workdays],
    }


def holiday_year(year: int) -> dict:
    """All public holidays of ``year``.

    返回该年全部节假日、数据来源和已内置年份，供模型提示数据范围。
    """
    return {
        "year": year,
        "source": SOURCE,
        "available_years": available_years(),
        "holidays": [_serialize(item) for item in _year_items(year)],
    }


def status_for(day: dt.date) -> dict:
    """Whether ``day`` is a holiday, a make-up workday, or a normal day.

    周末默认休息，但落在调休上班日时按工作日处理；法定节假日区间内同样休息。
    """
    if day.year not in _HOLIDAYS:
        years = "、".join(str(item) for item in available_years())
        raise HolidayError(f"暂未内置 {day.year} 年节假日数据（已内置 {years} 年）")

    holiday: Holiday | None = None
    makeup: Holiday | None = None
    for items in _HOLIDAYS.values():
        for item in items:
            if item.start <= day <= item.end:
                holiday = item
            if day in item.workdays:
                makeup = item

    # 调休上班日优先于周末与节假日规则，当天一律按工作日处理。
    is_weekend = day.weekday() >= 5
    return {
        "date": day.isoformat(),
        "weekday": _WEEKDAYS[day.weekday()],
        "is_rest_day": bool((holiday is not None or is_weekend) and makeup is None),
        "is_holiday": holiday is not None,
        "holiday_name": holiday.name if holiday is not None else None,
        "is_makeup_workday": makeup is not None,
        "makeup_for": makeup.name if makeup is not None else None,
    }


def next_holiday(day: dt.date) -> dict | None:
    """The next holiday that starts after ``day``.

    没有更晚的节假日时返回 None；``days_until`` 为距离开放假首日的天数。
    """
    candidates = [
        item for items in _HOLIDAYS.values() for item in items if item.start > day
    ]
    if not candidates:
        return None
    upcoming = min(candidates, key=lambda item: item.start)
    result = _serialize(upcoming)
    result["days_until"] = (upcoming.start - day).days
    return result


def holiday_report(year: int, today: dt.date) -> dict:
    """汇总某年节假日，并附带 ``today`` 的状态与下一个节假日。"""
    report = holiday_year(year)
    report["today"] = today.isoformat()
    report["status"] = status_for(today)
    report["next_holiday"] = next_holiday(today)
    return report


def date_report(day: dt.date) -> dict:
    """汇总 ``day`` 的节假日状态、数据来源与下一个节假日。"""
    return {
        "date": day.isoformat(),
        "source": SOURCE,
        "available_years": available_years(),
        "status": status_for(day),
        "next_holiday": next_holiday(day),
    }
