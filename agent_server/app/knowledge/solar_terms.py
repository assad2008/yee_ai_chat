"""Approximate 24 solar terms (二十四节气) calculation.

The Sun's apparent ecliptic longitude is computed with Meeus' low-precision
formula (accuracy on the order of minutes), then each 15° crossing is found by
scanning the year and bisecting the crossing time.  Times are expressed in
China Standard Time (UTC+8), which is how solar terms are officially dated.

节气时刻由太阳视黄经推算：先用 Meeus 低精度公式求黄经（误差约几分钟），
再以 6 小时步长扫描全年、40 次二分逼近每个 15° 交点。所有时间按东八区
（CST）给出，与官方节气日期口径一致。
"""
from __future__ import annotations

import datetime as dt
import math
from functools import lru_cache

# 中国标准时间 UTC+8；节气日期按北京时间划分。
CST = dt.timezone(dt.timedelta(hours=8), "UTC+08:00")

# Traditional order within a Gregorian year: 小寒 (285°) ... 冬至 (270°).
# 角度为太阳视黄经：春分 0°、夏至 90°，按公历年内出现顺序排列。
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

# 24 个节气名，供报错提示列出可用名称。
TERM_NAMES: tuple[str, ...] = tuple(name for name, _ in _TERMS)


def _solar_longitude(timestamp: float) -> float:
    """Apparent geocentric ecliptic longitude of the Sun, in degrees.

    采用 Meeus《Astronomical Algorithms》低精度太阳位置公式，误差在几分钟
    量级，足以确定节气所在日期。
    """
    # 儒略日与 J2000 起算的儒略世纪数。
    julian_day = timestamp / 86400.0 + 2440587.5
    t = (julian_day - 2451545.0) / 36525.0
    # 平黄经与平近点角。
    mean_longitude = 280.46646 + 36000.76983 * t + 0.0003032 * t * t
    mean_anomaly = math.radians(
        357.52911 + 35999.05029 * t - 0.0001537 * t * t
    )
    # 中心差：由平近点角展开的前三项，修正地球轨道偏心率的影响。
    equation = (
        (1.914602 - 0.004817 * t - 0.000014 * t * t) * math.sin(mean_anomaly)
        + (0.019993 - 0.000101 * t) * math.sin(2 * mean_anomaly)
        + 0.000289 * math.sin(3 * mean_anomaly)
    )
    # 章动修正，使平黄经更接近视黄经。
    omega = math.radians(125.04 - 1934.136 * t)
    longitude = mean_longitude + equation - 0.00569 - 0.00478 * math.sin(omega)
    return longitude % 360.0


def _signed_difference(longitude: float, target: float) -> float:
    """把角度差归一化到 (-180, 180]，用于判断是否跨过目标黄经。"""
    return ((longitude - target + 180.0) % 360.0) - 180.0


def _crossing(year: int, target: float) -> float:
    """Find the UTC timestamp when the solar longitude crosses ``target``.

    以 6 小时步长扫描全年，找到由负变正的区间后再二分 40 次，时间精度约
    6 小时 × 2^-40，远小于一秒。
    """
    start = dt.datetime(year, 1, 1, tzinfo=CST).timestamp()
    end = dt.datetime(year + 1, 1, 1, tzinfo=CST).timestamp()
    # 6 小时步长足以保证每个节气区间内黄经单调，不会漏掉交点。
    step = 6 * 3600.0
    previous = start
    previous_diff = _signed_difference(_solar_longitude(start), target)
    current = start + step
    while current <= end:
        diff = _signed_difference(_solar_longitude(current), target)
        if previous_diff < 0.0 <= diff:
            low, high = previous, current
            # 40 次二分把区间压缩到秒级以下，足够给出分钟级时刻。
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
    """计算某年 24 个节气的日期与时刻，按时间排序并缓存。"""
    result: list[tuple[str, str, str]] = []
    for name, angle in _TERMS:
        timestamp = _crossing(year, angle)
        local = dt.datetime.fromtimestamp(timestamp, CST)
        result.append((name, local.date().isoformat(), local.strftime("%H:%M")))
    result.sort(key=lambda item: (item[1], item[2]))
    return tuple(result)


def solar_terms(year: int) -> list[dict]:
    """All 24 solar terms of ``year`` sorted by date.

    返回 ``{"name", "date", "time"}`` 列表，按日期和时刻升序排列。
    """
    return [
        {"name": name, "date": date, "time": time}
        for name, date, time in _terms_of_year(year)
    ]


def named_term(year: int, name: str) -> dict:
    """Look up one solar term by name for ``year``.

    允许名称末尾带“节气”二字；名字为空或不在 24 节气内时抛 ``ValueError``。
    """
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
    """Return the current term (latest on/before ``day``) and the next one.

    同时取前一年、当年和后一年的节气，保证年初、年末也能找到相邻节气；
    ``days_until_next`` 只在解析出下一个节气日期时给出。
    """
    # 前后各取一年，避免年初/年末时缺少上一个或下一个节气。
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
