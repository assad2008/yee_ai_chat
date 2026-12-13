"""Chinese lunar calendar helpers used by the voice-agent tools.

The conversion itself comes from the small pure-Python ``lunardate`` package
(1900-2099).  This module only turns its numeric result into the names a
Chinese speaker expects (``冬月初一``, ``丙午年``, ``属马``) and adds a few
traditional festivals.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

MONTH_NAMES = (
    "正月",
    "二月",
    "三月",
    "四月",
    "五月",
    "六月",
    "七月",
    "八月",
    "九月",
    "十月",
    "冬月",
    "腊月",
)

_DAY_DIGITS = "一二三四五六七八九十"
_HEAVENLY_STEMS = "甲乙丙丁戊己庚辛壬癸"
_EARTHLY_BRANCHES = "子丑寅卯辰巳午未申酉戌亥"
_ZODIACS = "鼠牛虎兔龙蛇马羊猴鸡狗猪"
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# Fixed lunar-date festivals.  Leap months do not celebrate them.
_FESTIVALS: dict[tuple[int, int], str] = {
    (1, 1): "春节",
    (1, 15): "元宵节",
    (2, 2): "龙抬头",
    (5, 5): "端午节",
    (7, 7): "七夕节",
    (7, 15): "中元节",
    (8, 15): "中秋节",
    (9, 9): "重阳节",
    (12, 8): "腊八节",
    (12, 23): "小年",
}


class LunarError(ValueError):
    """Raised when the lunar library is missing or the date is unsupported."""


@dataclass(frozen=True, slots=True)
class LunarInfo:
    solar_date: dt.date
    lunar_year: int
    lunar_month: int
    lunar_day: int
    is_leap_month: bool
    month_name: str
    day_name: str
    ganzhi_year: str
    zodiac: str
    festival: str | None

    @property
    def text(self) -> str:
        return f"农历{self.ganzhi_year}年{self.month_name}{self.day_name}"

    def as_dict(self) -> dict:
        return {
            "solar_date": self.solar_date.isoformat(),
            "weekday": _WEEKDAYS[self.solar_date.weekday()],
            "lunar_date": self.text,
            "lunar_year": self.lunar_year,
            "lunar_month": self.lunar_month,
            "lunar_day": self.lunar_day,
            "is_leap_month": self.is_leap_month,
            "month_name": self.month_name,
            "day_name": self.day_name,
            "ganzhi_year": self.ganzhi_year,
            "zodiac": self.zodiac,
            "festival": self.festival,
        }


def _day_name(day: int) -> str:
    if day <= 10:
        return "初" + _DAY_DIGITS[day - 1]
    if day < 20:
        return "十" + _DAY_DIGITS[day - 11]
    if day == 20:
        return "二十"
    if day < 30:
        return "廿" + _DAY_DIGITS[day - 21]
    return "三十"


def _month_name(month: int, leap: bool) -> str:
    name = MONTH_NAMES[month - 1]
    return f"闰{name}" if leap else name


def _ganzhi(year: int) -> str:
    return _HEAVENLY_STEMS[(year - 4) % 10] + _EARTHLY_BRANCHES[(year - 4) % 12]


def _zodiac(year: int) -> str:
    return _ZODIACS[(year - 4) % 12]


def _lunar_class():
    try:
        from lunardate import LunarDate
    except ImportError as exc:  # pragma: no cover - deployment issue
        raise LunarError("农历库 lunardate 未安装，请先 pip install -r requirements.txt") from exc
    return LunarDate


def lunar_info(date: dt.date | None = None) -> LunarInfo:
    """Return the lunar date for ``date`` (defaults to today)."""
    date = date or dt.date.today()
    LunarDate = _lunar_class()
    try:
        lunar = LunarDate.fromSolarDate(date.year, date.month, date.day)
    except (ValueError, IndexError) as exc:
        raise LunarError(f"无法换算 {date.isoformat()} 的农历日期") from exc

    leap = bool(lunar.isLeapMonth)
    festival = None
    if not leap:
        festival = _FESTIVALS.get((lunar.month, lunar.day))
        if festival is None:
            # The last day of the 12th lunar month is 除夕; checking the next
            # day's lunar date handles both 29- and 30-day months.
            next_date = date + dt.timedelta(days=1)
            try:
                next_lunar = LunarDate.fromSolarDate(
                    next_date.year, next_date.month, next_date.day
                )
            except (ValueError, IndexError):
                next_lunar = None
            if (
                next_lunar is not None
                and next_lunar.month == 1
                and next_lunar.day == 1
                and not next_lunar.isLeapMonth
            ):
                festival = "除夕"

    return LunarInfo(
        solar_date=date,
        lunar_year=int(lunar.year),
        lunar_month=int(lunar.month),
        lunar_day=int(lunar.day),
        is_leap_month=leap,
        month_name=_month_name(int(lunar.month), leap),
        day_name=_day_name(int(lunar.day)),
        ganzhi_year=_ganzhi(int(lunar.year)),
        zodiac=_zodiac(int(lunar.year)),
        festival=festival,
    )
