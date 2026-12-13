"""Cheap routing between direct tool calls and the model's own judgement.

A hit on a high-confidence phrase lets the server execute the matching tool
itself, so the answer no longer waits for a tool-selection round.  Only
patterns whose tool and parameters can be derived safely are routed; an
ambiguous hit or no hit at all is handed to the model with the full tool list,
because a wrong direct call is worse than a slower correct one.

The router is pure: it never performs I/O and never validates tool results.
``pipeline`` executes the returned call and falls back to the model path when
the tool reports an error.
"""
from __future__ import annotations

import re

from ..knowledge.city_tz import find_city
from ..knowledge.solar_terms import TERM_NAMES
from .intent import normalize

# ---------------------------------------------------------------------------
# Date and time
# ---------------------------------------------------------------------------
_DATETIME_RE = re.compile(
    r"(现在|当前|目前|此刻|这会儿)(是)?(几点|几点钟|多少点|什么时间|时间是多少)"
    r"|(今天|明天|昨天|现在)(是)?(几号|几日|多少号|星期几|周几|礼拜几|什么日子)"
    r"|(今天|现在)(的)?(日期|时间)(是|为)?(多少|什么|几)"
    r"|(今天|现在)(的)?日期"
    r"|^(请问)?(现在)?(是)?(几点|几点了|几点钟|几号|几日|星期几|周几|礼拜几)$"
)

# ---------------------------------------------------------------------------
# Weather and environment
# ---------------------------------------------------------------------------
_WEATHER_WORDS = (
    "天气",
    "气温",
    "下雨",
    "降雨",
    "下雪",
    "雪天",
    "风力",
    "刮风",
    "带伞",
    "冷不冷",
    "热不热",
    "几度",
)
# "为什么屏幕会显示天气" must reach the model, not switch to a weather call.
_WEATHER_NEGATIVE = (
    "为什么",
    "显示",
    "电影",
    "歌曲",
    "小说",
    "好看",
    "好听",
    "怎么设置",
    "英文",
    "翻译",
)
_WEATHER_QUESTION = (
    "今天",
    "明天",
    "后天",
    "现在",
    "外面",
    "当地",
    "这周",
    "周末",
    "吗",
    "呢",
    "怎么样",
    "如何",
    "多少",
    "几度",
    "会不会",
    "要带",
    "需要带",
    "查",
    "看看",
)

_AIR_WORDS = ("空气质量", "雾霾", "霾", "pm2", "pm25", "aqi", "戴口罩", "能见度")

# A city outside the built-in table cannot be passed to a direct weather call;
# the model can still extract it and let the weather service geocode it.
_CITY_PREFIX_RE = re.compile(r"([\u4e00-\u9fff]{2,4})(?:的)?(?:天气|气温)")
_CITY_PREFIX_GENERIC = (
    "今天",
    "明天",
    "后天",
    "昨天",
    "现在",
    "当前",
    "目前",
    "最近",
    "未来",
    "这几",
    "这段",
    "几天",
    "这里",
    "那里",
    "当地",
    "外面",
    "这边",
    "那边",
    "一下",
    "请问",
    "帮我",
    "查查",
    "看看",
    "这个",
    "那个",
    "城市",
    "本地",
    "室外",
    "室内",
)

_LIFE_WORDS = (
    "穿衣",
    "穿什么",
    "穿啥",
    "运动",
    "防晒",
    "紫外线",
    "洗车",
    "晾晒",
    "感冒指数",
    "舒适度",
    "花粉",
    "空调",
    "太阳镜",
)
_LIFE_NEGATIVE = ("颜色", "好看", "搭配", "牌子", "品牌")
_LIFE_QUESTION = ("今天", "现在", "明天", "指数", "适合", "要不要", "能不能", "怎么样", "建议")
_LIFE_TYPES: tuple[tuple[str, int], ...] = (
    ("穿衣", 3),
    ("穿什么", 3),
    ("穿啥", 3),
    ("防晒", 16),
    ("紫外线", 5),
    ("运动", 1),
    ("洗车", 2),
    ("晾晒", 14),
    ("感冒", 9),
    ("花粉", 7),
    ("舒适度", 8),
    ("空调", 11),
    ("太阳镜", 12),
    ("旅游", 6),
    ("钓鱼", 4),
    ("化妆", 13),
    ("交通", 15),
)

# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------
_YEAR_RE = re.compile(r"(?:19|20|21)\d{2}")

# ---------------------------------------------------------------------------
# Calculator
# ---------------------------------------------------------------------------
_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMBER_RE = re.compile(r"[零〇一二两三四五六七八九十百千]+")
_CALC_QUESTION = (
    "等于",
    "多少",
    "得几",
    "是几",
    "计算",
    "算一下",
    "算一算",
    "算算",
    "帮我算",
    "求",
)
_CALC_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("乘以", "*"),
    ("乘上", "*"),
    ("乘", "*"),
    ("除以", "/"),
    ("除上", "/"),
    ("除", "/"),
    ("加上", "+"),
    ("加", "+"),
    ("减去", "-"),
    ("减", "-"),
    ("等于", "="),
    ("×", "*"),
    ("÷", "/"),
    ("＋", "+"),
    ("－", "-"),
)
_CALC_FILLERS = (
    "帮我",
    "请问",
    "请",
    "计算一下",
    "计算",
    "算一下",
    "算一算",
    "算算",
    "口算",
    "一下",
    "结果",
    "是多少",
    "多少",
    "得几",
    "是几",
    "多少呢",
    "的",
    "呢",
    "吗",
    "啊",
    "吧",
    "呀",
    "几",
)

# ---------------------------------------------------------------------------
# Web search
# ---------------------------------------------------------------------------
_SEARCH_WORDS = (
    "搜索",
    "搜一下",
    "搜一搜",
    "搜搜",
    "查一下",
    "查一查",
    "查查",
    "查询",
    "新闻",
    "资讯",
    "联网",
    "最新消息",
    "实时",
)
_QUERY_LEAD = (
    "帮我",
    "请",
    "麻烦",
    "我想知道",
    "我想了解",
    "告诉我",
    "搜索一下",
    "搜索",
    "搜一下",
    "搜一搜",
    "搜搜",
    "查一下",
    "查一查",
    "查查",
    "查询",
    "联网搜索",
    "上网",
    "网上",
    "一下",
    "查",
    "搜",
)
_QUERY_TAIL = ("是什么", "是啥", "怎么样", "如何", "呢", "吗", "吧", "啊", "呀", "的")


def _pick(
    name: str,
    args: dict,
    available: set[str] | None,
) -> tuple[str, dict] | None:
    if available is not None and name not in available:
        return None
    return name, args


def _has_unknown_city(text: str) -> bool:
    """True when a weather question names a city we cannot pass on directly."""
    for match in _CITY_PREFIX_RE.finditer(text):
        prefix = match.group(1)
        if prefix in _CITY_PREFIX_GENERIC:
            continue
        if find_city(prefix) is None:
            return True
    return False


def _year(text: str) -> int | None:
    match = _YEAR_RE.search(text)
    if match is None:
        return None
    year = int(match.group())
    return year if 1900 <= year <= 2100 else None


def _chinese_number(text: str) -> int | None:
    section = 0
    number = 0
    seen = False
    for char in text:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return section + number


def _expression(text: str) -> str | None:
    """Turn "一加一等于几" into "1+1", or return ``None`` when unsure."""
    if not any(word in text for word in _CALC_QUESTION):
        return None

    value = text
    for word, symbol in _CALC_SYMBOLS:
        value = value.replace(word, symbol)
    value = _CN_NUMBER_RE.sub(
        lambda match: str(_chinese_number(match.group())), value
    )
    for filler in _CALC_FILLERS:
        value = value.replace(filler, "")
    value = value.replace("=", "").replace(" ", "").strip()

    if not value or any(char not in "0123456789+-*/().%" for char in value):
        return None
    if not any(op in value for op in "+-*/"):
        return None
    if len(re.findall(r"[0-9]+", value)) < 2:
        return None
    return value


def _search_query(text: str) -> str | None:
    value = text
    for lead in _QUERY_LEAD:
        if value.startswith(lead):
            value = value[len(lead) :]
    for tail in _QUERY_TAIL:
        if value.endswith(tail):
            value = value[: -len(tail)]
    value = value.strip()
    if not value or value in _SEARCH_WORDS:
        return None
    return value[:128]


def route_tool(
    text: str,
    available: set[str] | None = None,
) -> tuple[str, dict] | None:
    """Return ``(tool_name, arguments)`` for a high-confidence request.

    ``available`` holds the tool names currently registered and enabled; a
    call for any other tool is not returned so the model path can handle it.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    value = normalize(raw)
    if not value:
        return None
    low = value.lower()
    city = find_city(value)

    # Weather warnings first: "预警" must not be answered with daily weather.
    if (
        any(word in value for word in ("预警", "警报"))
        and any(
            word in value
            for word in ("今天", "现在", "明天", "有没有", "有", "吗", "呢", "生效", "发布")
        )
        and not _has_unknown_city(value)
    ):
        return _pick(
            "get_weather_warning",
            {"city": city} if city else {},
            available,
        )

    if any(word in low for word in _AIR_WORDS) and not _has_unknown_city(value):
        return _pick(
            "get_air_quality",
            {"city": city} if city else {},
            available,
        )

    if (
        any(word in value for word in _LIFE_WORDS)
        and not any(word in value for word in _LIFE_NEGATIVE)
        and not _has_unknown_city(value)
    ):
        if any(word in value for word in _LIFE_QUESTION):
            types = [index for word, index in _LIFE_TYPES if word in value]
            args: dict = {}
            if city:
                args["city"] = city
            if types:
                args["types"] = sorted({index for index in types})[:8]
            return _pick("get_life_index", args, available)

    if "农历" in value or "阴历" in value:
        if any(
            word in value
            for word in ("今天", "现在", "明天", "昨天", "几号", "几月", "日期", "是几")
        ):
            date = "明天" if "明天" in value else "昨天" if "昨天" in value else "今天"
            return _pick("get_lunar_date", {"date": date}, available)

    term_name = next((name for name in TERM_NAMES if name in value), None)
    if "节气" in value or (
        term_name
        and any(
            word in value for word in ("哪天", "什么时候", "几号", "日期", "今年", "明年")
        )
    ):
        args = {}
        if term_name:
            args["name"] = term_name
        year = _year(value)
        if year:
            args["year"] = year
        return _pick("get_solar_term", args, available)

    holiday_hit = any(
        word in value
        for word in ("放假", "节假日", "调休", "法定假日", "法定节假日", "休息几天")
    ) or (
        "假期" in value
        and any(
            word in value for word in ("还有", "什么时候", "几天", "安排", "吗", "放")
        )
    )
    if holiday_hit or (
        "上班" in value and any(word in value for word in ("吗", "要不要", "用不用"))
    ):
        args = {}
        year = _year(value)
        if year:
            args["year"] = year
        return _pick("get_holiday", args, available)

    if _DATETIME_RE.search(value):
        return _pick(
            "get_current_datetime",
            {"city": city} if city else {},
            available,
        )

    expression = _expression(value)
    if expression:
        return _pick("calculate", {"expression": expression}, available)

    if any(word in value for word in _WEATHER_WORDS):
        if any(word in value for word in _WEATHER_NEGATIVE) or _has_unknown_city(value):
            return None
        if city or any(word in value for word in _WEATHER_QUESTION):
            days = 3 if "后天" in value else 2 if "明天" in value else 1
            args = {"days": days}
            if city:
                args["city"] = city
            return _pick("get_weather", args, available)

    if any(word in value for word in _SEARCH_WORDS):
        query = _search_query(value)
        if query:
            return _pick("web_search", {"query": query}, available)

    return None
