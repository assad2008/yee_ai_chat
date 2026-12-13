"""Approximate 24 solar terms (二十四节气) calculation.

The Sun's apparent ecliptic longitude is computed with Meeus' low-precision
formula (accuracy on the order of minutes), then each 15° crossing is found by
scanning the year and bisecting the crossing time.  Times are expressed in
China Standard Time (UTC+8), which is how solar terms are officially dated.
"""
from __future__ import annotations

import datetime as dt
import math
from functools import lru_cache

CST = dt.timezone(dt.timedelta(hours=8), "UTC+08:00")

# Traditional order within a Gregorian year: 小寒 (285°) ... 冬至 (270°).
_TERMS: tuple[tuple[str, int], ...] = (
    ("小寒", 285),
    ("大寒", 300),
    ("立春", 315),
    ("雨水", 330),
    ("惊蛰", 345),
    ("春分", 0),
    ("清明", 15),
    ("谷雨", 30),
    ("立夏", 45),
    ("小满", 60),
    ("芒种", 75),
    ("夏至", 90),
    ("小暑", 105),
    ("大暑", 120),
    ("立秋", 135),
    ("处暑", 150),
    ("白露", 165),
    ("秋分", 180),
    ("寒露", 195),
    ("霜降", 210),
    ("立冬", 225),
    ("小雪", 240),
    ("大雪", 255),
    ("冬至", 270),
)

TERM_NAMES: tuple[str, ...] = tuple(name for name, _ in _TERMS)


def _solar_longitude(timestamp: float) -> float:
    """Apparent geocentric ecliptic longitude of the Sun, in degrees."""
    julian_day = timestamp / 86400.0 + 2440587.5
    t = (julian_day - 2451545.0) / 36525.0
    mean_longitude = 280.46646 + 36000.76983 * t + 0.0003032 * t * t
    mean_anomaly = math.radians(
        357.52911 + 35999.05029 * t - 0.0001537 * t * t
    )
    equation = (
        (1.914602 - 0.004817 * t - 0.000014 * t * t) * math.sin(mean_anomaly)
        + (0.019993 - 0.000101 * t) * math.sin(2 * mean_anomaly)
        + 0.000289 * math.sin(3 * mean_anomaly)
    )
    omega = math.radians(125.04 - 1934.136 * t)
    longitude = mean_longitude + equation - 0.00569 - 0.00478 * math.sin(omega)
    return longitude % 360.0


def _signed_difference(longitude: float, target: float) -> float:
    return ((longitude - target + 180.0) % 360.0) - 180.0


def _crossing(year: int, target: float) -> float:
    """Find the UTC timestamp when the solar longitude crosses ``target``."""
    start = dt.datetime(year, 1, 1, tzinfo=CST).timestamp()
    end = dt.datetime(year + 1, 1, 1, tzinfo=CST).timestamp()
    step = 6 * 3600.0
    previous = start
    previous_diff = _signed_difference(_solar_longitude(start), target)
    current = start + step
    while current <= end:
        diff = _signed_difference(_solar_longitude(current), target)
        if previous_diff < 0.0 <= diff:
            low, high = previous, current
            for _ in range(40):
                middle = (low + high) / 2.0
                if _signed_difference(_solar_longitude(middle), target) < 0.0:
                    low = middle
                else:
                    high = middle
            return (low + high) / 2.0
        previous, previous_diff = current, diff
        current += step
    raise ValueError(f"无法计算 {year} 年 {target}° 的节气")


@lru_cache(maxsize=16)
def _terms_of_year(year: int) -> tuple[tuple[str, str, str], ...]:
    result: list[tuple[str, str, str]] = []
    for name, angle in _TERMS:
        timestamp = _crossing(year, angle)
        local = dt.datetime.fromtimestamp(timestamp, CST)
        result.append((name, local.date().isoformat(), local.strftime("%H:%M")))
    result.sort(key=lambda item: (item[1], item[2]))
    return tuple(result)


def solar_terms(year: int) -> list[dict]:
    """All 24 solar terms of ``year`` sorted by date."""
    return [
        {"name": name, "date": date, "time": time}
        for name, date, time in _terms_of_year(year)
    ]


def named_term(year: int, name: str) -> dict:
    """Look up one solar term by name for ``year``."""
    cleaned = str(name or "").strip()
    if cleaned.endswith("节气"):
        cleaned = cleaned[:-2]
    if not cleaned:
        raise ValueError("节气名不能为空")
    for term in solar_terms(year):
        if term["name"] == cleaned:
            return {"year": year, **term}
    raise ValueError(
        f"没有这个节气：{name}（可用：{'、'.join(TERM_NAMES)}）"
    )


def term_context(day: dt.date) -> dict:
    """Return the current term (latest on/before ``day``) and the next one."""
    terms: list[dict] = []
    for year in (day.year - 1, day.year, day.year + 1):
        terms.extend(solar_terms(year))
    terms.sort(key=lambda item: (item["date"], item["time"]))

    today = day.isoformat()
    previous = [term for term in terms if term["date"] <= today]
    upcoming = [term for term in terms if term["date"] > today]
    current = previous[-1] if previous else None
    following = upcoming[0] if upcoming else None
    result: dict = {
        "today": today,
        "current": current,
        "next": following,
    }
    if following is not None:
        try:
            target = dt.date.fromisoformat(following["date"])
            result["days_until_next"] = (target - day).days
        except ValueError:
            pass
    return result
