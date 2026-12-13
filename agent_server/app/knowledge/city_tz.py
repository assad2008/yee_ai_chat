"""Resolve common city names to IANA time zones for the datetime tool."""
from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Chinese and English aliases for cities children are likely to ask about.
_CITY_TIMEZONES: dict[str, str] = {
    # Mainland China (all use Beijing time)
    "北京": "Asia/Shanghai",
    "上海": "Asia/Shanghai",
    "广州": "Asia/Shanghai",
    "深圳": "Asia/Shanghai",
    "西安": "Asia/Shanghai",
    "成都": "Asia/Shanghai",
    "重庆": "Asia/Shanghai",
    "杭州": "Asia/Shanghai",
    "南京": "Asia/Shanghai",
    "武汉": "Asia/Shanghai",
    "天津": "Asia/Shanghai",
    "苏州": "Asia/Shanghai",
    "青岛": "Asia/Shanghai",
    "大连": "Asia/Shanghai",
    "厦门": "Asia/Shanghai",
    "长沙": "Asia/Shanghai",
    "郑州": "Asia/Shanghai",
    "昆明": "Asia/Shanghai",
    "哈尔滨": "Asia/Shanghai",
    "沈阳": "Asia/Shanghai",
    "长春": "Asia/Shanghai",
    "石家庄": "Asia/Shanghai",
    "太原": "Asia/Shanghai",
    "合肥": "Asia/Shanghai",
    "福州": "Asia/Shanghai",
    "南昌": "Asia/Shanghai",
    "贵阳": "Asia/Shanghai",
    "南宁": "Asia/Shanghai",
    "海口": "Asia/Shanghai",
    "兰州": "Asia/Shanghai",
    "西宁": "Asia/Shanghai",
    "银川": "Asia/Shanghai",
    "乌鲁木齐": "Asia/Shanghai",
    "拉萨": "Asia/Shanghai",
    "北京时间": "Asia/Shanghai",
    "beijing": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai",
    "guangzhou": "Asia/Shanghai",
    "shenzhen": "Asia/Shanghai",
    "xian": "Asia/Shanghai",
    "xi'an": "Asia/Shanghai",
    # Greater China
    "香港": "Asia/Hong_Kong",
    "hongkong": "Asia/Hong_Kong",
    "澳门": "Asia/Macau",
    "macau": "Asia/Macau",
    "台北": "Asia/Taipei",
    "台湾": "Asia/Taipei",
    "taipei": "Asia/Taipei",
    # Asia
    "东京": "Asia/Tokyo",
    "tokyo": "Asia/Tokyo",
    "大阪": "Asia/Tokyo",
    "首尔": "Asia/Seoul",
    "seoul": "Asia/Seoul",
    "新加坡": "Asia/Singapore",
    "singapore": "Asia/Singapore",
    "曼谷": "Asia/Bangkok",
    "bangkok": "Asia/Bangkok",
    "吉隆坡": "Asia/Kuala_Lumpur",
    "kualalumpur": "Asia/Kuala_Lumpur",
    "雅加达": "Asia/Jakarta",
    "jakarta": "Asia/Jakarta",
    "马尼拉": "Asia/Manila",
    "manila": "Asia/Manila",
    "河内": "Asia/Ho_Chi_Minh",
    "胡志明市": "Asia/Ho_Chi_Minh",
    "新德里": "Asia/Kolkata",
    "孟买": "Asia/Kolkata",
    "迪拜": "Asia/Dubai",
    "dubai": "Asia/Dubai",
    "伊斯坦布尔": "Europe/Istanbul",
    # Europe
    "伦敦": "Europe/London",
    "london": "Europe/London",
    "巴黎": "Europe/Paris",
    "paris": "Europe/Paris",
    "柏林": "Europe/Berlin",
    "berlin": "Europe/Berlin",
    "罗马": "Europe/Rome",
    "rome": "Europe/Rome",
    "马德里": "Europe/Madrid",
    "madrid": "Europe/Madrid",
    "莫斯科": "Europe/Moscow",
    "moscow": "Europe/Moscow",
    # Americas
    "纽约": "America/New_York",
    "newyork": "America/New_York",
    "华盛顿": "America/New_York",
    "washington": "America/New_York",
    "波士顿": "America/New_York",
    "boston": "America/New_York",
    "芝加哥": "America/Chicago",
    "chicago": "America/Chicago",
    "洛杉矶": "America/Los_Angeles",
    "losangeles": "America/Los_Angeles",
    "旧金山": "America/Los_Angeles",
    "sanfrancisco": "America/Los_Angeles",
    "西雅图": "America/Los_Angeles",
    "seattle": "America/Los_Angeles",
    "多伦多": "America/Toronto",
    "toronto": "America/Toronto",
    "温哥华": "America/Vancouver",
    "vancouver": "America/Vancouver",
    "墨西哥城": "America/Mexico_City",
    "圣保罗": "America/Sao_Paulo",
    "里约热内卢": "America/Sao_Paulo",
    # Oceania / Africa
    "悉尼": "Australia/Sydney",
    "sydney": "Australia/Sydney",
    "墨尔本": "Australia/Melbourne",
    "melbourne": "Australia/Melbourne",
    "奥克兰": "Pacific/Auckland",
    "auckland": "Pacific/Auckland",
    "檀香山": "Pacific/Honolulu",
    "honolulu": "Pacific/Honolulu",
    "开罗": "Africa/Cairo",
    "约翰内斯堡": "Africa/Johannesburg",
}

# Chinese-only names, longest first, used to spot a city in a spoken sentence.
# "北京时间" is a time phrase, not a city, so it is left out.
_CN_CITY_NAMES: tuple[str, ...] = tuple(
    sorted(
        (
            name
            for name in _CITY_TIMEZONES
            if name != "北京时间" and all("\u4e00" <= char <= "\u9fff" for char in name)
        ),
        key=len,
        reverse=True,
    )
)


def _valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def _lookup_city(city: str) -> str | None:
    text = city.strip()
    compact = text.replace(" ", "")
    candidates = [text, compact]
    if text.endswith("市") and len(text) > 2:
        candidates.append(text[:-1])
    if compact.endswith("市") and len(compact) > 2:
        candidates.append(compact[:-1])
    for candidate in list(candidates):
        candidates.append(candidate.lower())
    for candidate in candidates:
        timezone = _CITY_TIMEZONES.get(candidate)
        if timezone is not None:
            return timezone
    return None


def find_city(text: str) -> str | None:
    """Return the first known Chinese city name mentioned in ``text``."""
    compact = (text or "").replace(" ", "")
    for name in _CN_CITY_NAMES:
        if name in compact:
            return name
    return None


def resolve_city_timezone(
    city: str | None,
    timezone: str | None,
    default: str,
) -> tuple[str, str | None]:
    """Return ``(iana_name, matched_city)``.

    An explicit ``timezone`` wins over ``city``.  A city that is not in the
    alias table is accepted only if it looks like an IANA name.
    """
    if timezone:
        name = timezone.strip()
        if not _valid_timezone(name):
            raise ValueError(f"不支持的时区：{timezone}")
        return name, None

    if not city:
        return default, None

    matched_city = city.strip()
    timezone_name = _lookup_city(matched_city)
    if timezone_name is not None:
        return timezone_name, matched_city

    # Allow the model to pass an IANA name in the city field.
    if "/" in matched_city and _valid_timezone(matched_city):
        return matched_city, None

    raise ValueError(
        f"不知道 {city} 的时区，请改用 timezone 参数（例如 Asia/Tokyo）"
    )
