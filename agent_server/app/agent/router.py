"""Cheap routing between direct tool calls and the model's own judgement.

A hit on a high-confidence phrase lets the server execute the matching tool
itself, so the answer no longer waits for a tool-selection round.  Only
patterns whose tool and parameters can be derived safely are routed; an
ambiguous hit or no hit at all is handed to the model with the full tool list,
because a wrong direct call is worse than a slower correct one.

The router is pure: it never performs I/O and never validates tool results.
``pipeline`` executes the returned call and falls back to the model path when
the tool reports an error.

中文职责：用任务优先的规则把高置信度请求直接映射成工具调用，结合会话摘要
处理天气追问、算术追问和口算游戏；存在歧义、多地点、复合请求或未知城市
时保留候选工具交由模型处理。
"""
from __future__ import annotations

import datetime as dt
import functools
import re
from dataclasses import dataclass, replace
from typing import Any

from ..knowledge import calc, culture
from ..knowledge.city_tz import _CITY_TIMEZONES, find_city
from ..knowledge.math_quiz import parse_answer as parse_quiz_answer
from ..knowledge.solar_terms import TERM_NAMES
from .intent import normalize
from .query_plan import MultiCityPlan, WEATHER_ALL_NEEDS, build_query_plan, single_call_plan

# ---------------------------------------------------------------------------
# Public route decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Structured routing output for one S0 utterance."""

    kind: str  # "direct" | "model" | "clarify" | "chat"
    reason: str = ""
    tool_name: str | None = None
    arguments: dict | None = None
    candidate_tools: tuple[str, ...] = ()
    reply: str = ""
    context_source: str = ""
    # A clarify decision may bind one specific tool action that only becomes
    # executable after the user confirms it (for example restarting a quiz).
    pending_tool: str | None = None
    pending_arguments: dict | None = None
    # Read-only multi-item plans are attached by decide_route and executed by
    # the pipeline with per-need validation.
    query_plan: object | None = None


@dataclass(frozen=True, slots=True)
class CalcParse:
    """Structured result of parsing one arithmetic or unit-conversion request."""

    args: dict[str, Any] | None = None
    label: str = ""
    reason: str = ""
    clarify_reply: str = ""


_ACTIVITY_CONTEXT_SOURCES = frozenset(
    {"quiz", "poetry", "idiom", "english", "story", "riddle", "knowledge"}
)


def select_turn_decision(route_decision: RouteDecision, control_decision) -> tuple[str, str]:
    """Single arbitration rule shared by pipeline, preview and evaluation."""
    if control_decision.decision == "chat":
        return route_decision.kind, route_decision.reason
    if (
        route_decision.context_source in {"quiz", "calc", "weather"}
        and route_decision.kind in {"direct", "clarify"}
    ):
        return route_decision.kind, route_decision.reason
    if (
        control_decision.action == "repeat_last_reply"
        and route_decision.context_source in _ACTIVITY_CONTEXT_SOURCES
        and route_decision.kind == "direct"
    ):
        return route_decision.kind, route_decision.reason
    return "control", control_decision.action or control_decision.decision


# ---------------------------------------------------------------------------
# Date and time
# ---------------------------------------------------------------------------
_DATETIME_RE = re.compile(
    r"^(?:请问|帮我查一下|查一下|查查|查询|查|告诉我)?(?:现在|当前|目前|此刻|这会儿)(?:是)?(?:几点钟?|多少点|什么时间|时间是多少)(?:了|呢|啊|吗)?$"
    r"|^(?:请问|帮我查一下|查一下|查查|查询|查|告诉我)?(?:今天|明天|昨天|后天|现在)(?:是)?(?:几月几[号日]|几号|几日|多少号|星期几|周几|礼拜几|什么日子)(?:了|呢|啊|吗)?$"
    r"|^(?:请问|帮我查一下|查一下|查查|查询|查|告诉我)?(?:今天|现在)(?:的)?(?:日期|时间)(?:是|为)?(?:多少|什么|几)(?:呢|啊|吗)?$"
    r"|^(?:请问|帮我查一下|查一下|查查|查询|查)?(?:今天|现在)(?:的)?日期(?:呢|啊|吗)?$"
    r"|^(?:请问)?(?:现在)?(?:是)?(?:几点|几点了|几点钟|几号|几日|星期几|周几|礼拜几)(?:了|呢|啊|吗)?$"
)

# ---------------------------------------------------------------------------
# Weather and environment
# ---------------------------------------------------------------------------
_WEATHER_WORDS = (
    "天气",
    "气温",
    "温度",
    "下雨",
    "降雨",
    "有雨",
    "下雪",
    "降雪",
    "雪天",
    "风力",
    "刮风",
    "刮不刮风",
    "风大不大",
    "风速",
    "湿度",
    "带伞",
    "冷不冷",
    "热不热",
    "冷吗",
    "热吗",
    "几度",
)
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
    "笑话",
    "写",
    "作文",
    "加油稿",
    "讲个",
    "讲一个",
    "故事",
    "编个",
    "编一",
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
    "大不大",
    "冷不冷",
    "热不热",
    "刮不刮",
    "潮不潮",
    "干不干",
    "要带",
    "需要带",
    "查",
    "看看",
)
_NON_CITY_WEATHER_RE = re.compile(
    r"(?:教室|房间|屋里|家里|室内|客厅|卧室|空调|加湿器|电脑|手机|你|我|他|她)(?:今天|明天|现在)?(?:的)?(?:湿度|温度|冷吗|热吗|冷不冷|热不热)"
)
_GENERIC_RAIN_ADVICE_RE = re.compile(
    r"(?:下雨天|雨天|下雪天)(?:可以|能|适合|应该)?(?:做什么|干什么|干嘛|玩什么|吃什么|去哪|怎么办)"
)
_WEATHER_STATEMENT_RE = re.compile(
    r"(?:我有|我带了|我买了|忘记带|忘了带)(?:雨伞|伞)|"
    r"天气(?:真|很|挺|太|非常)?(?:好|棒|不错|糟糕|差|冷|热)(?!不(?:冷|热)|吗|么|呢)"
)
_GEOMETRY_RE = re.compile(
    r"(?:三角形|四边形|五边形|六边形|多边形|直角|钝角|锐角|平角|周角|内角|外角|圆|扇形|正方形|长方形)"
)
_TEMP_CONVERT_RE = re.compile(
    r"(?P<value>-?\d+(?:\.\d+)?)\s*(?P<from>摄氏度|华氏度|开尔文|℃|℉)"
    r"\s*(?:等于|换成|换算成|是多少|转成|是)\s*"
    r"(?P<to>华氏几度|摄氏几度|几华氏度|几摄氏度|摄氏度|华氏度|开尔文|℃|℉)"
)

_AIR_WORDS = ("空气质量", "雾霾", "霾", "pm2", "pm25", "aqi", "能见度")
_AIR_MASK_RE = re.compile(r"(?:今天|明天|现在|外面|当地)?.*(?:要不要|需不需要|用不用|应该).*戴口罩")

_CITY_PREFIX_RE = re.compile(
    r"(?:^|(?:请问|帮我|查一下|查查|看看|查))([\u4e00-\u9fff]{2,4})"
    r"(?:(?:的)?(?:天气|气温)|(?:今天|明天|后天|现在)?(?:会不会|会|要)?(?:下雨|降雨|下雪|冷不冷|热不热|几度|带伞|刮风))"
    r"|([\u4e00-\u9fff]{2,4})(?:的)?(?:天气|气温)"
)
_CITY_PREFIX_GENERIC = {
    "今天", "明天", "后天", "昨天", "现在", "当前", "目前", "最近", "未来",
    "这几", "这段", "几天", "这里", "那里", "当地", "外面", "这边", "那边",
    "一下", "请问", "帮我", "查查", "看看", "这个", "那个", "城市", "本地",
    "查下", "查一下", "查看", "查查", "查找", "请帮我", "麻烦", "麻烦你", "告诉我",
    "想知道", "我想知道", "了解一下", "请问一下", "今天天气", "明天天气", "后天天气",
    "室外", "室内", "不错", "很好", "真好", "不好", "挺好", "太好", "怎么样",
    "那明天", "那后天", "那今天", "上海和", "北京和", "会不会", "要不要", "需要",
}

_LIFE_WORDS = (
    "穿衣",
    "穿什么",
    "穿啥",
    "运动指数",
    "适合运动",
    "防晒",
    "紫外线",
    "洗车",
    "晾晒",
    "感冒指数",
    "舒适度",
    "花粉",
    "空调指数",
    "太阳镜",
)
_LIFE_NEGATIVE = ("颜色", "好看", "搭配", "牌子", "品牌", "运动会", "加油稿", "作文", "第一名", "获奖", "得了", "赢了", "输了", "故事", "写")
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
_ISO_DATE_CN_RE = re.compile(r"((?:19|20|21)\d{2})年(\d{1,2})月(\d{1,2})[日号]?")
_ISO_DATE_RE = re.compile(r"((?:19|20|21)\d{2})-(\d{1,2})-(\d{1,2})")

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
_AMBIGUOUS_CN_NUM_RE = re.compile(r"[一二两三四五六七八九][百千][一二两三四五六七八九](?![十百千零〇一二两三四五六七八九])")
_OPERAND = r"(?:\d+(?:\.\d+)?|\(\d+(?:\.\d+)?/100\))"
_BARE_EXPR_RE = re.compile(r"[0-9().+\-*/]+")
_MATH_TRANSLATION = str.maketrans("０１２３４５６７８９．（）＝％＋－×÷", "0123456789.()=%+-*/")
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
    ("再加上", "+"),
    ("再减去", "-"),
    ("再加", "+"),
    ("再减", "-"),
    ("加上", "+"),
    ("加", "+"),
    ("减去", "-"),
    ("减", "-"),
    ("等于", "="),
)
_CALC_FILLERS = (
    "帮我",
    "查一下",
    "查一查",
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
    "得多少",
    "多少呢",
    "多少",
    "得几",
    "是几",
    "的",
    "呢",
    "吗",
    "啊",
    "吧",
    "呀",
    "几",
)
_UNIT_ALIASES = {
    "℃": "摄氏度",
    "℉": "华氏度",
    "华氏几度": "华氏度",
    "几华氏度": "华氏度",
    "摄氏几度": "摄氏度",
    "几摄氏度": "摄氏度",
}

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
_QUERY_LEAD_RE = re.compile(
    r"^(?:(?:你好)?小[艾爱][，,]?)?"
    r"(?:(?:帮我|请|麻烦|我想知道|我想了解|告诉我|联网搜索|搜索一下|搜索|搜一下|搜一搜|搜搜|查一下|查一查|查查|查询|上网|网上|一下|查|搜)\s*)+"
)
_QUERY_TAIL_RE = re.compile(r"(?:\s*(?:的资料|是什么|是啥|怎么样|如何|呢|吗|吧|啊|呀|的)|[。！？.!?])+$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pick(
    name: str,
    args: dict,
    available: set[str] | None,
    *,
    reason: str = "",
    context_source: str = "",
) -> RouteDecision | None:
    if available is not None and name not in available:
        return None
    return RouteDecision(
        kind="direct",
        reason=reason or name,
        tool_name=name,
        arguments=args,
        candidate_tools=(name,),
        context_source=context_source,
    )


def _find_cities(text: str) -> list[str]:
    """Return distinct canonical city names from the timezone table, longest first."""
    found: list[str] = []
    # Check Chinese aliases sorted by length descending so 乌鲁木齐 wins over shorter prefixes.
    cn_keys = sorted(
        (k for k in _CITY_TIMEZONES if any("\u4e00" <= c <= "\u9fff" for c in k) and k != "北京时间"),
        key=len,
        reverse=True,
    )
    remaining = text
    for key in cn_keys:
        if key in remaining:
            if key not in found:
                found.append(key)
            remaining = remaining.replace(key, " ")
    return found


def _has_unknown_city(text: str) -> bool:
    for match in _CITY_PREFIX_RE.finditer(text):
        prefix = match.group(1) or match.group(2) or ""
        if not prefix or prefix in _CITY_PREFIX_GENERIC:
            continue
        # Strip temporal and modal fillers attached to a prefix, e.g.
        # "那明天会" -> "明天", "榆林今天" -> "榆林".
        trimmed = re.sub(
            r"^(?:那|那么|请问|麻烦|帮我|请|再|然后|顺便|还有)+",
            "",
            prefix,
        )
        previous = ""
        while previous != trimmed:
            previous = trimmed
            trimmed = re.sub(
                r"(?<=..)(?:今天|明天|后天|现在|最近|这周|周末|白天|晚上|早上|下午|夜里|null)$",
                "",
                trimmed,
            )
            trimmed = re.sub(
                r"(?<=..)(?:会不会|会|要|可能|是不是|应该)+$",
                "",
                trimmed,
            )
            trimmed = re.sub(
                r"^(?:(?:今天|明天|后天|现在|最近|这周|周末|白天|晚上|早上|下午|夜里|null)+(?=..))",
                "",
                trimmed,
            )
        candidate = trimmed or prefix
        if candidate in _CITY_PREFIX_GENERIC:
            continue
        if find_city(candidate) is None:
            return True
    return False


def _year(text: str, now: dt.datetime | None = None) -> int | None:
    match = _YEAR_RE.search(text)
    if match is not None:
        year = int(match.group())
        return year if 1900 <= year <= 2100 else None
    if now is not None:
        if "明年" in text:
            return now.year + 1
        if "后年" in text:
            return now.year + 2
        if "去年" in text:
            return now.year - 1
    return None


def _iso_date(text: str) -> str | None:
    match = _ISO_DATE_CN_RE.search(text) or _ISO_DATE_RE.search(text)
    if not match:
        return None
    try:
        d = dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    return d.isoformat()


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


def _cn_points_to_decimal(text: str) -> str:
    """Convert '三点五' -> '3.5' for decimal numbers inside arithmetic text."""
    def repl(match: re.Match[str]) -> str:
        left = _chinese_number(match.group(1))
        right_str = match.group(2)
        if left is None:
            return match.group(0)
        digits = []
        for ch in right_str:
            if ch in _CN_DIGITS:
                digits.append(str(_CN_DIGITS[ch]))
            else:
                return match.group(0)
        return f"{left}.{''.join(digits)}"

    return re.sub(
        r"([零〇一二两三四五六七八九十百千]+)点([零〇一二两三四五六七八九]+)",
        repl,
        text,
    )


def _convert_percentages(text: str) -> str:
    """Convert spoken/written percentages like 百分之五十 / 50% -> (50/100)."""
    # 百分之 + Chinese/Arabic number
    def repl_cn(match: re.Match[str]) -> str:
        raw_num = match.group(1)
        if any(ch.isdigit() for ch in raw_num):
            return f"({raw_num}/100)"
        val = _chinese_number(raw_num)
        return f"({val}/100)" if val is not None else match.group(0)

    value = re.sub(
        r"百分之(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)",
        repl_cn,
        text,
    )
    # 50% -> (50/100)
    value = re.sub(r"(\d+(?:\.\d+)?)%", r"(\1/100)", value)
    return value


def _detect_ambiguous_cn_number(text: str) -> str | None:
    """Detect colloquial omissions like '一百二加三' (120 vs 102)."""
    match = _AMBIGUOUS_CN_NUM_RE.search(text)
    if match:
        return match.group(0)
    return None


def _parse_relative_pct_change(raw: str) -> str | None:
    """Match '200 增加 10%' or '200减少百分之十' -> '200*(1+10/100)'."""
    cleaned = re.sub(r"\s+", "", raw.translate(_MATH_TRANSLATION)).rstrip("。！？.!?")
    cleaned = re.sub(r"^(?:你好)?小[艾爱][，,]?", "", cleaned)
    for filler in ("帮我", "算一下", "算一算", "计算", "请问", "一下", "等于多少", "是多少", "等于几", "多少"):
        cleaned = cleaned.replace(filler, "")
    match = re.fullmatch(
        r"(?P<base>\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)"
        r"(?P<op>增加|减少|上涨|下降|涨了|降了|涨|降|加|减)"
        r"(?:了)?"
        r"(?:百分之(?P<cn>\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)|(?P<num>\d+(?:\.\d+)?)%)",
        cleaned,
    )
    if not match:
        return None
    base_raw = match.group("base")
    base = base_raw if any(ch.isdigit() for ch in base_raw) else str(_chinese_number(base_raw))
    if base == "None":
        return None
    pct_raw = match.group("cn") or match.group("num") or ""
    pct = pct_raw if any(ch.isdigit() for ch in pct_raw) else str(_chinese_number(pct_raw))
    if pct == "None":
        return None
    sign = "+" if match.group("op") in {"增加", "上涨", "涨了", "涨", "加"} else "-"
    return f"{base}*(1{sign}{pct}/100)"


def _parse_modulo(raw: str) -> str | None:
    """Match explicit remainder queries such as '10 除以 3 的余数' -> '10%3'."""
    cleaned = re.sub(r"\s+", "", raw.translate(_MATH_TRANSLATION)).rstrip("。！？.!?")
    match = re.fullmatch(
        r"(?:帮我算一下|算一下|求|请问)?(?P<a>\d+|[零〇一二两三四五六七八九十百千]+)"
        r"(?:除以|除)(?P<b>\d+|[零〇一二两三四五六七八九十百千]+)的余数(?:是多少|是几|多少)?",
        cleaned,
    )
    if not match:
        return None
    a_raw, b_raw = match.group("a"), match.group("b")
    a = a_raw if a_raw.isdigit() else str(_chinese_number(a_raw))
    b = b_raw if b_raw.isdigit() else str(_chinese_number(b_raw))
    if a == "None" or b == "None":
        return None
    return f"{a}%{b}"


_SAFE_CALC_IDENTIFIERS = frozenset({
    "abs", "round", "min", "max", "sqrt", "sin", "cos", "tan",
    "asin", "acos", "atan", "log", "log10", "exp", "floor", "ceil",
    "factorial", "pi", "e",
})
_CALC_DEVICE_WORDS = ("音量", "声音", "喇叭", "亮度", "屏幕", "小灯", "彩灯", "灯光")
_UNIT_VERB_RE = r"(?:等于|换成|换算成|转成|是多少|是|为|换)"
_UNIT_NUM_RE = r"-?(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+(?:点[零〇一二两三四五六七八九]+)?)"
_SIMPLE_NUM_RE = r"-?(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)"
_PCT_NUM_RE = r"(?:百分之(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)|(?:\d+(?:\.\d+)?)%)"
_CALC_LEAD_RE = re.compile(
    r"^(?:(?:你好)?小[艾爱][，,]?)?"
    r"(?:请问|麻烦你|麻烦|帮我|给我|请|查一下|查一查|查查|计算一下|算一下|算一算|算算|计算|口算|求|算)+"
)
_CALC_TAIL_RE = re.compile(
    r"(?:的结果是多少|的结果是几|的结果|等于多少|是多少呢|是多少|得多少|等于几|是几|得几|为多少|有多少|多少呢|多少|呢|吗|啊|吧|呀|[。！？.!?=])+$"
)


@functools.lru_cache(maxsize=1)
def _unit_pattern() -> re.Pattern[str]:
    names = [re.escape(name) for name in calc.unit_aliases_longest_first()]
    alt = "|".join(names)
    return re.compile(
        rf"^(?P<num>{_UNIT_NUM_RE})\s*(?P<from>{alt})\s*"
        rf"(?P<verb>{_UNIT_VERB_RE})\s*(?:多少|几)?\s*(?P<to>{alt}|华氏几度|摄氏几度|几华氏度|几摄氏度)$",
        re.IGNORECASE,
    )


def _num_token_to_str(token: str) -> str | None:
    raw = (token or "").strip().translate(_MATH_TRANSLATION)
    if not raw:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", raw):
        return raw
    neg = ""
    if raw.startswith("-"):
        neg = "-"
        raw = raw[1:]
    raw = _cn_points_to_decimal(raw)
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return neg + raw
    val = _chinese_number(raw)
    if val is None:
        return None
    return f"{neg}{val}"


def _pct_value_str(token: str) -> str | None:
    raw = (token or "").strip().translate(_MATH_TRANSLATION)
    if raw.startswith("百分之"):
        return _num_token_to_str(raw[3:])
    if raw.endswith("%"):
        return _num_token_to_str(raw[:-1])
    return None


def _strip_calc_wrappers(raw: str) -> str:
    value = re.sub(r"\s+", "", raw.translate(_MATH_TRANSLATION))
    value = value.rstrip("。！？.!?")
    # Iteratively trim polite leads and question tails without deleting internal '的'.
    previous = ""
    while previous != value:
        previous = value
        value = _CALC_LEAD_RE.sub("", value)
        value = _CALC_TAIL_RE.sub("", value)
    return value


def _parse_unit_conversion(raw: str) -> CalcParse | None:
    cleaned = _strip_calc_wrappers(raw)
    if not cleaned:
        return None
    # Special temperature phrases like "3摄氏度等于华氏几度".
    temp_conv = _TEMP_CONVERT_RE.search(cleaned)
    if temp_conv and temp_conv.span() == (0, len(cleaned)):
        from_u = _UNIT_ALIASES.get(temp_conv.group("from"), temp_conv.group("from"))
        to_u = _UNIT_ALIASES.get(temp_conv.group("to"), temp_conv.group("to"))
        num = temp_conv.group("value")
        return CalcParse(
            args={"value": float(num), "from_unit": from_u, "to_unit": to_u},
            label=f"{num}{from_u}换算为{to_u}",
            reason="unit_conversion",
        )
    # Match full unit conversion clauses across all categories from calc.py.
    pattern = _unit_pattern()
    match = pattern.fullmatch(cleaned)
    if not match:
        return None
    num_str = _num_token_to_str(match.group("num"))
    if num_str is None:
        return None
    from_raw = match.group("from")
    to_raw = match.group("to")
    from_u = _UNIT_ALIASES.get(from_raw, from_raw)
    to_u = _UNIT_ALIASES.get(to_raw, to_raw)
    # Guard against bare English single-letter false positives like "1a是2b".
    from_cat = calc.resolve_unit_category(from_u)
    to_cat = calc.resolve_unit_category(to_u)
    if from_cat is None or to_cat is None:
        return None
    if from_cat != to_cat:
        return CalcParse(
            reason="unit_dimension_mismatch",
            clarify_reply=f"{from_u}和{to_u}不是同一类单位，不能直接换算。",
        )
    if from_u.lower() == to_u.lower():
        return None
    # Avoid matching colloquial "一点是" / "两是" / "一里" non-conversion phrases unless verb is unambiguous.
    if len(from_u) == 1 and from_u in {"里", "两", "杯", "节", "天", "周"} and match.group("verb") in {"是", "为"}:
        return None
    return CalcParse(
        args={"value": float(num_str), "from_unit": from_u, "to_unit": to_u},
        label=f"{num_str}{from_u}换算为{to_u}",
        reason="unit_conversion",
    )


def _parse_percentage_mul(cleaned: str) -> CalcParse | None:
    # Case A: "15的30%" / "10的百分之二十"
    match = re.fullmatch(
        rf"(?P<base>{_SIMPLE_NUM_RE})的(?P<pct>{_PCT_NUM_RE})",
        cleaned,
    )
    if match:
        base = _num_token_to_str(match.group("base"))
        pct = _pct_value_str(match.group("pct"))
        if base is not None and pct is not None:
            return CalcParse(
                args={"expression": f"{base}*({pct}/100)"},
                label=f"{base}的{pct}%",
                reason="calculate",
            )
    # Case B: "20%的80" / "百分之二十的80"
    match = re.fullmatch(
        rf"(?P<pct>{_PCT_NUM_RE})的(?P<base>{_SIMPLE_NUM_RE})",
        cleaned,
    )
    if match:
        pct = _pct_value_str(match.group("pct"))
        base = _num_token_to_str(match.group("base"))
        if base is not None and pct is not None:
            return CalcParse(
                args={"expression": f"({pct}/100)*{base}"},
                label=f"{pct}%的{base}",
                reason="calculate",
            )
    return None


def _parse_power_root_ratio(cleaned: str) -> CalcParse | None:
    # Square root: "16的平方根", "16的算术平方根", "根号16", "根号下16"
    m = re.fullmatch(rf"(?P<num>{_SIMPLE_NUM_RE})的(?:算术)?平方根", cleaned)
    if not m:
        m = re.fullmatch(rf"根号下?(?P<num>{_SIMPLE_NUM_RE})", cleaned)
    if m:
        num = _num_token_to_str(m.group("num"))
        if num is not None:
            return CalcParse(
                args={"expression": f"sqrt({num})"},
                label=f"{num}的算术平方根",
                reason="calculate",
            )
    # Power: "2的10次方", "9的平方", "3的立方"
    m = re.fullmatch(rf"(?P<base>{_SIMPLE_NUM_RE})的平方", cleaned)
    if m:
        base = _num_token_to_str(m.group("base"))
        if base is not None:
            expr = f"({base})**2" if base.startswith("-") else f"{base}**2"
            return CalcParse(args={"expression": expr}, label=f"{base}的平方", reason="calculate")
    m = re.fullmatch(rf"(?P<base>{_SIMPLE_NUM_RE})的立方", cleaned)
    if m:
        base = _num_token_to_str(m.group("base"))
        if base is not None:
            expr = f"({base})**3" if base.startswith("-") else f"{base}**3"
            return CalcParse(args={"expression": expr}, label=f"{base}的立方", reason="calculate")
    m = re.fullmatch(rf"(?P<base>{_SIMPLE_NUM_RE})的(?P<exp>{_SIMPLE_NUM_RE})次方", cleaned)
    if m:
        base = _num_token_to_str(m.group("base"))
        exp = _num_token_to_str(m.group("exp"))
        if base is not None and exp is not None:
            expr = f"({base})**({exp})" if (base.startswith("-") or exp.startswith("-")) else f"{base}**{exp}"
            return CalcParse(args={"expression": expr}, label=f"{base}的{exp}次方", reason="calculate")
    # Half / multiple: "50的一半", "12的3倍"
    m = re.fullmatch(rf"(?P<num>{_SIMPLE_NUM_RE})的一半", cleaned)
    if m:
        num = _num_token_to_str(m.group("num"))
        if num is not None:
            return CalcParse(args={"expression": f"{num}/2"}, label=f"{num}的一半", reason="calculate")
    m = re.fullmatch(rf"(?P<num>{_SIMPLE_NUM_RE})的(?P<k>{_SIMPLE_NUM_RE})倍", cleaned)
    if m:
        num = _num_token_to_str(m.group("num"))
        k = _num_token_to_str(m.group("k"))
        if num is not None and k is not None:
            return CalcParse(args={"expression": f"{num}*{k}"}, label=f"{num}的{k}倍", reason="calculate")
    return None


def _parse_math_func_expr(raw: str) -> CalcParse | None:
    cleaned = _strip_calc_wrappers(raw)
    if not cleaned or len(cleaned) > 200:
        return None
    if not re.search(r"[A-Za-z]", cleaned):
        return None
    # Reject anything outside safe AST expression characters.
    if not re.fullmatch(r"[A-Za-z0-9_().+\-*/,]+", cleaned):
        return None
    idents = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned)
    if not idents or any(name not in _SAFE_CALC_IDENTIFIERS for name in idents):
        return None
    if "(" not in cleaned and not any(op in cleaned for op in "+-*/"):
        return None
    return CalcParse(
        args={"expression": cleaned},
        label=cleaned,
        reason="calculate",
    )


def _expression_basic(raw: str) -> str | None:
    """Turn spoken or written arithmetic (without '的' constructs) into a safe expression."""
    raw = (raw or "").strip()
    if not raw:
        return None
    # Explicit remainder request (true modulo).
    mod_expr = _parse_modulo(raw)
    if mod_expr:
        return mod_expr
    # Relative percentage change: "200 增加 10%".
    rel_expr = _parse_relative_pct_change(raw)
    if rel_expr:
        return rel_expr

    value = re.sub(r"\s+", "", raw.translate(_MATH_TRANSLATION)).rstrip("。！？.!?")
    value = re.sub(r"^(?:你好)?小[艾爱][，,]?", "", value)
    # Never rewrite dates or hardware model names like 2026-12-22 / ESP32-C3.
    if re.fullmatch(r"\d{4}-\d{1,2}(?:-\d{1,2})?", value):
        return None
    if re.search(r"[A-Za-z]", value):
        return None
    # Judge statements like "1+1等于3吗" are true/false questions, not pure calc.
    if re.search(r"等于\s*\d+(?:\.\d+)?\s*(?:吗|对吗|不对|是吗|对不对|错了吗)", value):
        return None
    if re.search(r"等于[零〇一二两三四五六七八九十百千]+(?:吗|对吗|对不对)", value):
        return None

    has_percent = "%" in value or "百分之" in value
    question = any(word in value for word in _CALC_QUESTION)
    has_explicit_op = any(op in value for op in ("加", "减", "乘", "除", "+", "-", "*", "/"))
    if not question and not has_explicit_op:
        return None
    if re.search(r"[一二两三四五六七八九][零〇一二两三四五六七八九]", value):
        return None
    # Convert Chinese decimal points before fillers/symbol replacement.
    value = _cn_points_to_decimal(value)
    if question:
        value = value.replace("，", "").replace(",", "")
        for filler in _CALC_FILLERS:
            if filler == "的":
                continue
            value = value.replace(filler, "")
    # Protect percentage tokens before replacing words like '除'.
    value = _convert_percentages(value)
    # Only strip trailing '的' after removing '结果/是多少', never an internal '的'.
    value = value.rstrip("的")
    for word, symbol in _CALC_SYMBOLS:
        value = value.replace(word, symbol)
    value = _CN_NUMBER_RE.sub(
        lambda match: str(_chinese_number(match.group())), value
    )
    value = value.removesuffix("=")

    if not value or any(char not in "0123456789+-*/()." for char in value):
        return None
    if value[0] in "+*/":
        return None
    if not any(op in value for op in "+-*/"):
        return None
    if len(re.findall(r"[0-9]+", value)) < 2:
        return None
    # Require either a question word, percent expression, or a clean full arithmetic expression.
    if not question and not has_percent:
        if not re.fullmatch(r"[0-9().+\-*/]+", value):
            return None
        if not re.search(r"\d(?:\.\d+)?[+\-*/]|\)[+\-*/]|[+\-*/]\(", value):
            return None
    return value


def parse_calculation(raw: str) -> CalcParse | None:
    """Parse one standalone arithmetic, function, percentage, or unit-conversion request."""
    text = (raw or "").strip()
    if not text:
        return None
    if any(word in text for word in _CALC_DEVICE_WORDS):
        return None
    if any(q in text for q in ("“", "”", "‘", "’", '"', "'", "「", "」", "『", "』")):
        return None
    if re.search(r"等于\s*\d+(?:\.\d+)?\s*(?:吗|对吗|不对|是吗|对不对|错了吗)", text):
        return None
    if re.search(r"等于[零〇一二两三四五六七八九十百千]+(?:吗|对吗|对不对)", text):
        return None
    if re.search(r"怎么说|什么意思|翻译|为什么", text):
        return None
    # Follow-up phrases like "再加百分之十" / "再加四" lack a left operand and
    # must be resolved by _route_calc_followup against confirmed calc context.
    if re.match(r"^\s*再(?:加|加上|增加|减|减去|减少|乘|乘以|除|除以)", text):
        return None

    # 1. Ambiguous colloquial omitted Chinese numbers (e.g. "一百二加三", "一百二的百分之十").
    ambig = _detect_ambiguous_cn_number(text)
    if ambig and (
        any(op in text for op in ("加", "减", "乘", "除", "+", "-", "*", "/"))
        or "%" in text
        or "百分之" in text
    ):
        return CalcParse(
            reason="ambiguous_number",
            clarify_reply=f"你说的“{ambig}”不太明确，是指整十还是中间带零的数呢？请再说完整一点。",
        )

    # 2. Unit conversion (all categories from calc.py, longest alias first).
    unit_hit = _parse_unit_conversion(text)
    if unit_hit is not None:
        return unit_hit

    cleaned = _strip_calc_wrappers(text)
    # 3. Explicit remainder (modulo) and relative percentage change.
    mod_expr = _parse_modulo(text)
    if mod_expr:
        return CalcParse(args={"expression": mod_expr}, label=mod_expr.replace("%", "除以") + "的余数", reason="calculate")
    rel_expr = _parse_relative_pct_change(text)
    if rel_expr:
        return CalcParse(args={"expression": rel_expr}, label=_expr_label(rel_expr), reason="calculate")

    # 4. Percentage multiplication (fixes "15的30%", "20%的80", "百分之二十的80").
    pct_hit = _parse_percentage_mul(cleaned)
    if pct_hit is not None:
        return pct_hit

    # 5. Square root, power, square, cube, half, multiple.
    pr_hit = _parse_power_root_ratio(cleaned)
    if pr_hit is not None:
        return pr_hit

    # 6. Whitelisted math function expressions (e.g. "sin(pi/2)").
    func_hit = _parse_math_func_expr(text)
    if func_hit is not None:
        return func_hit

    # 7. Standard four-operation arithmetic (does not delete internal '的').
    expr = _expression_basic(text)
    if expr:
        return CalcParse(args={"expression": expr}, label=_expr_label(expr), reason="calculate")
    return None


def _expression(text: str) -> str | None:
    """Backward-compatible wrapper returning an expression string when applicable."""
    parsed = parse_calculation(text)
    if parsed is None or not parsed.args or "expression" not in parsed.args:
        return None
    return str(parsed.args["expression"])


def _search_query(raw: str) -> str | None:
    """Strip polite prefixes/suffixes while preserving dots, hyphens and spaces."""
    value = (raw or "").strip()
    value = _QUERY_LEAD_RE.sub("", value).strip()
    value = _QUERY_TAIL_RE.sub("", value).strip()
    if not value or value in _SEARCH_WORDS:
        return None
    return value[:128]


# ---------------------------------------------------------------------------
# Content-library lookup and quiz-start parsing
# ---------------------------------------------------------------------------
_CONTENT_KEY_RE = re.compile(r"[^\w]+", re.UNICODE)


def _content_key(text: object) -> str:
    """Normalize a title for exact local-library lookup (case/punctuation-insensitive)."""
    return _CONTENT_KEY_RE.sub("", str(text or "")).lower()


@functools.lru_cache(maxsize=8)
def _culture_title_keys(kind: str) -> frozenset[str]:
    return frozenset(
        _content_key(item.get("title") or item.get("idiom") or "")
        for item in culture.all_items(kind)
    )


def known_culture_title(kind: str, candidate: str) -> bool:
    """True only when ``candidate`` exactly matches a local item, never a random guess."""
    key = _content_key(candidate)
    return bool(key) and key in _culture_title_keys(kind)


@functools.lru_cache(maxsize=1)
def _known_poem_authors() -> frozenset[str]:
    return frozenset(
        str(item.get("author") or "").strip()
        for item in culture.all_items("poem")
        if str(item.get("author") or "").strip()
    )


def parse_quiz_topic(value: str) -> str | None:
    """Return the topic requested by a short quiz phrase, or None."""
    if any(word in value for word in ("混合", "四则运算", "加减", "乘除")):
        return "mixed"
    for word, topic in (
        ("加法", "add"),
        ("减法", "sub"),
        ("乘法", "mul"),
        ("除法", "div"),
    ):
        if word in value:
            return topic
    return None


_QUIZ_TOPIC_LABELS = {
    "add": "加法",
    "sub": "减法",
    "mul": "乘法",
    "div": "除法",
    "mixed": "混合",
}
_QUIZ_UNSUPPORTED_RE = re.compile(
    r"借位|小数|分数|百分数|余数|带余|连加|连减|连乘|连除|"
    r"多位数|解方程|填空|竖式"
)
_QUIZ_COUNT_RE = re.compile(
    r"([0-9]+|[零〇一二两三四五六七八九十百]+)\s*(?:道|题)"
)
_QUIZ_RANGE_RE = re.compile(r"([0-9]+|[十一二两三四五六七八九十百千]+)\s*以内")


def _parse_quiz_count(token: str) -> int | None:
    value = token.strip()
    count = int(value) if value.isdigit() else _chinese_number(value)
    return count if count is not None and 1 <= count <= 10 else None


def parse_quiz_start_request(
    raw: str,
    value: str,
    quiz: dict | None = None,
) -> RouteDecision | None:
    """Parse constrained quiz requests such as ``五道二十以内的加法题``.

    Returns a direct start when no game is active, a version-bound confirmation
    request when a game already exists, or an explicit clarification when the
    requested range/count cannot be represented by the current quiz engine.
    """
    if any(
        cue in value
        for cue in (
            "百科", "知识闯关", "知识问答", "真假判断", "成语", "诗词",
            "背诗", "猜谜", "猜数字", "英语", "单词", "故事", "飞花令",
            "错题复习", "复习错题", "学习计划",
        )
    ):
        return None
    if not any(word in value for word in ("口算", "题", "道", "练习", "口诀")):
        return None
    # A quantity alone is not a request to start a new quiz.
    if re.search(r"语文|物理|化学|历史|地理|生物|政治|阅读理解|作文|脑筋急转弯", value):
        return None
    if re.search(
        r"不要|别给|别出|不想|不用|如果|假如|做了|做完|错了|出了|做过|出过|怎么出|"
        r"想知道|想问|为什么|有什么用|什么意思|能否介绍|讲解|讲讲|怎样|如何", value
    ):
        return None
    request_verb = bool(re.match(
        r"^(?:请|麻烦|帮我|能不能|可以|陪我|只|再)*(?:来|出|做|练|考|开始|玩|给我|我想|我要)", value
    ))
    if not request_verb and not re.match(
        r"^(?:数学|口算|[0-9零〇一二两三四五六七八九十百千]+(?:道|题|以内))", value
    ):
        return None
    if not re.search(r"(?:题|口算|口诀|加法|减法|乘法|除法|加减|乘除|混合|以内|练习|道吧?$)", value):
        return None
    if _QUIZ_UNSUPPORTED_RE.search(value):
        return RouteDecision(
            kind="clarify",
            reason="quiz_constraint_unsupported",
            reply="目前的数学练习只支持二十、一百或一千以内的整数加减乘除，还不能按这个专项条件出题。",
            context_source="quiz",
        )
    count_match = _QUIZ_COUNT_RE.search(value)
    range_match = _QUIZ_RANGE_RE.search(value)
    topic = parse_quiz_topic(value)
    if not (count_match or range_match) and not (topic and request_verb):
        return None
    if not (topic or range_match or count_match):
        return None

    count = 5
    if count_match:
        count_token = count_match.group(1)
        if count_token.isdigit():
            count = int(count_token)
        else:
            parsed = _chinese_number(count_token)
            if parsed is None:
                return RouteDecision(
                    kind="clarify",
                    reason="quiz_count_invalid",
                    reply="我没听清要出几道题，请说三到十道之间的数量。",
                    context_source="quiz",
                )
            count = parsed
        if not 3 <= count <= 10:
            return RouteDecision(
                kind="clarify",
                reason="quiz_count_out_of_range",
                reply="每局口算练习可以先做三到十道题，不能悄悄改掉你说的题数。你想出几道呢？",
                context_source="quiz",
            )

    level = "easy"
    max_result: int | None = None
    if range_match:
        token = range_match.group(1)
        limit = int(token) if token.isdigit() else _chinese_number(token)
        level_by_limit = {20: "easy", 100: "medium", 1000: "hard"}
        if limit not in level_by_limit:
            return RouteDecision(
                kind="clarify",
                reason="quiz_range_unsupported",
                reply="目前的数学练习只支持二十以内、一百以内或一千以内的整数运算，换一个范围可以吗？",
                context_source="quiz",
            )
        level = level_by_limit[limit]
        max_result = limit

    topic = topic or "mixed"
    args: dict = {"action": "start", "level": level, "topic": topic, "count": count}
    if max_result is not None:
        args["max_result"] = max_result
    factor_match = re.search(
        r"([0-9]+|[一二两三四五六七八九])\s*的\s*(?:乘法口诀|乘法)",
        value,
    )
    if factor_match:
        token = factor_match.group(1)
        factor = int(token) if token.isdigit() else _chinese_number(token)
        if factor is None or not 2 <= factor <= 9:
            return RouteDecision(
                kind="clarify",
                reason="quiz_factor_unsupported",
                reply="乘法口诀专项练习的固定因数需要在二到九之间，你想练哪一个数？",
                context_source="quiz",
            )
        topic = "mul"
        args["topic"] = "mul"
        args["fixed_factor"] = factor
    if "不进位" in value:
        args["carry_policy"] = "forbid"
    elif "进位" in value and "不退位" not in value:
        args["carry_policy"] = "require"
    if "不退位" in value:
        args["borrow_policy"] = "forbid"
    elif "退位" in value:
        args["borrow_policy"] = "require"
    if any(word in value for word in ("应用题", "解决问题", "生活题")):
        args["style"] = "word"
    if "四则运算" in value:
        args["topic"] = "mixed"
        args["operations"] = ["add", "sub", "mul", "div"]
    active_quiz = bool(quiz and quiz.get("active"))
    if active_quiz:
        return RouteDecision(
            kind="clarify",
            reason="quiz_restart_confirm",
            reply="重新开始会清掉当前这局口算的成绩，要重新开始吗？",
            context_source="quiz",
            pending_tool="math_quiz",
            pending_arguments=args,
            candidate_tools=("math_quiz",),
        )
    return RouteDecision(
        kind="direct",
        reason="quiz_start_specific",
        tool_name="math_quiz",
        arguments=args,
        candidate_tools=("math_quiz",),
        context_source="quiz",
    )


def _route_quiz_turn(
    raw: str,
    value: str,
    available: set[str] | None,
    quiz: dict,
) -> RouteDecision | None:
    """Handle utterances while a math_quiz session is active."""
    if not quiz.get("active"):
        return None
    paused = bool(quiz.get("paused"))
    # Exit / stop game.
    if re.fullmatch(
        r"(?:结束游戏|停止游戏|退出游戏|不做题了|不做了|不玩了|结束口算|退出口算|停止口算|(?:我)?不想(?:学数学|做题|练口算)了)(?:吧|啦)?",
        value,
    ):
        return _pick("math_quiz", {"action": "stop"}, available, reason="quiz_stop", context_source="quiz")
    # Topic switch: ask before discarding current progress. Bind the complete
    # replacement arguments so confirmation can be checked against this game.
    topic_switch = re.fullmatch(
        r"(?:换成|改成|换个|换成做|改成做)(加法|减法|乘法|除法|混合)(?:题|练习)?(?:吧)?",
        value,
    )
    if topic_switch:
        topic = parse_quiz_topic(topic_switch.group(1)) or "mixed"
        args = {
            "action": "start",
            "level": str(quiz.get("level") or "easy"),
            "topic": topic,
            "count": max(3, min(int(quiz.get("total") or 5), 10)),
        }
        for key in ("max_result", "carry_policy", "borrow_policy", "reveal_policy", "fixed_factor", "style"):
            value_opt = quiz.get(key)
            if value_opt not in (None, "", "any"):
                if key == "fixed_factor" and topic != "mul":
                    continue
                if key == "carry_policy" and topic != "add":
                    continue
                if key == "borrow_policy" and topic != "sub":
                    continue
                if key == "style" and value_opt != "word":
                    continue
                if key == "reveal_policy" and value_opt != "on_request":
                    continue
                args[key] = value_opt
        return RouteDecision(
            kind="clarify",
            reason="quiz_topic_switch",
            reply=f"重新开始{topic_switch.group(1)}练习会清掉当前成绩，要现在重新开始吗？",
            context_source="quiz",
            pending_tool="math_quiz",
            pending_arguments=args,
            candidate_tools=("math_quiz",),
        )
    if re.fullmatch(
        r"(?:先|暂时|以后)?(?:别|不要|不)(?:给我|告诉我|公布|说|透露|给)?(?:答案|答案吧|答案了)(?:吧|哦)?",
        value,
    ) or value in {"先别告诉我答案", "先别公布答案", "先让我自己算", "我想自己算出来"}:
        return _pick(
            "math_quiz",
            {"action": "set_policy", "reveal_policy": "on_request"},
            available,
            reason="quiz_reveal_on_request",
            context_source="quiz",
        )
    if re.fullmatch(
        r"(?:好|那就)?(?:请)?(?:公布|告诉我|给我|说出|揭晓|看)(?:这题的|正确答案|答案)(?:吧|了)?",
        value,
    ) or value in {"公布答案", "告诉我答案", "直接告诉我答案", "正确答案是什么"}:
        return _pick(
            "math_quiz",
            {"action": "reveal_answer"},
            available,
            reason="quiz_reveal_answer",
            context_source="quiz",
        )
    add_match = re.fullmatch(
        r"(?:再|再给我|再出|多)(?:加|来|出)?(?P<num>\d+|[一二两三四五六七八九十]+)道(?:题)?(?:吧)?",
        value,
    )
    if add_match:
        add_count = _parse_quiz_count(add_match.group("num"))
        if add_count is not None:
            return _pick(
                "math_quiz",
                {"action": "add_count", "count": add_count},
                available,
                reason="quiz_add_count",
                context_source="quiz",
            )
    if paused:
        # A paused exercise keeps its position and must not judge a bare number.
        if re.fullmatch(r"(?:继续|继续吧|继续刚才的|继续练习|继续口算|接着做|接着来|恢复|恢复练习)(?:吧)?", value):
            return _pick(
                "math_quiz",
                {"action": "resume"},
                available,
                reason="quiz_resume",
                context_source="quiz",
            )
        if re.search(r"(?:没听清|没听清楚|没听见|再说一遍|再说一次|再念一遍|重说|题目是什么|题面)", value):
            return RouteDecision(
                kind="clarify",
                reason="quiz_paused",
                reply="现在是暂停状态，说“继续”就能接着做刚才的题。",
                context_source="quiz",
            )
        if parse_quiz_answer(raw, strict=True) is not None:
            return RouteDecision(
                kind="clarify",
                reason="quiz_paused",
                reply="现在是暂停状态，先不判题。说“继续”就能接着做刚才的题。",
                context_source="quiz",
            )
        return None
    # Next / skip question.
    if re.fullmatch(r"(?:下一道?题|换一道?题|换题|跳过|跳过这题|来下一道?题)(?:吧)?", value):
        return _pick("math_quiz", {"action": "next"}, available, reason="quiz_next", context_source="quiz")
    # Pause is a state change but does not judge or advance the question.
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下|停一下|先停一下|等一下)(?:吧)?", value):
        return _pick("math_quiz", {"action": "pause"}, available, reason="quiz_pause", context_source="quiz")
    # "没听清" replays the same question; it is read-only, never an answer.
    if re.search(
        r"(?:我没听清|我没听清楚|没听清|没听清楚|没听见|再说一遍|再说一次|"
        r"再念一遍|重说一遍|重复一下题目|念一下题|你刚才问什么|刚才的题)",
        value,
    ):
        return _pick("math_quiz", {"action": "replay"}, available, reason="quiz_replay", context_source="quiz")
    # Resume / check current question (active quizzes stay at the same question).
    if re.fullmatch(
        r"(?:继续|继续口算|继续做题|继续游戏|继续刚才的|回到口算|接着做|接着来|"
        r"刚才那题|题目是什么|第几题了?)(?:吧)?",
        value,
    ):
        return _pick("math_quiz", {"action": "status"}, available, reason="quiz_status", context_source="quiz")
    # Hint without counting a wrong attempt.
    if re.search(r"(?:给个提示|给我提示|提示一下|有什么提示|给点提示|提示我|提示)", value) and not re.search(
        r"别提示|不要提示", value
    ):
        return _pick("math_quiz", {"action": "hint"}, available, reason="quiz_hint", context_source="quiz")
    # Explicit answer only (strict full-sentence match).
    ans = parse_quiz_answer(raw, strict=True)
    if ans is not None:
        return _pick(
            "math_quiz",
            {"action": "answer", "answer": str(ans)},
            available,
            reason="quiz_answer",
            context_source="quiz",
        )
    return None


def _route_calc_followup(
    raw: str,
    value: str,
    available: set[str] | None,
    calc_ctx: dict,
) -> RouteDecision | None:
    """Resolve '再加四' / '再加百分之十' against the last confirmed calc result."""
    if "value" not in calc_ctx:
        return None
    base = calc_ctx["value"]
    cleaned = re.sub(r"\s+", "", raw.translate(_MATH_TRANSLATION)).rstrip("。！？.!?")
    # Relative percentage follow-up: "再加百分之十", "再增加10%", "再减百分之十".
    pct_match = re.fullmatch(
        r"(?:再)?(?P<op>加|加上|增加|减|减去|减少)(?:百分之(?P<cn>\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)|(?P<num>\d+(?:\.\d+)?)%)",
        cleaned,
    )
    if pct_match:
        pct_raw = pct_match.group("cn") or pct_match.group("num") or ""
        pct = pct_raw if any(ch.isdigit() for ch in pct_raw) else str(_chinese_number(pct_raw))
        if pct != "None":
            sign = "+" if pct_match.group("op") in {"加", "加上", "增加"} else "-"
            expr = f"{base}*(1{sign}{pct}/100)"
            return _pick("calculate", {"expression": expr}, available, reason="calc_followup_pct", context_source="calc")
    # Direct numeric follow-up: "再加四", "再减二", "再乘三", "再除以二".
    num_match = re.fullmatch(
        r"再(?P<op>加|加上|减|减去|乘|乘以|除以|除)(?P<num>\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)",
        cleaned,
    )
    if num_match:
        op_map = {"加": "+", "加上": "+", "减": "-", "减去": "-", "乘": "*", "乘以": "*", "除以": "/", "除": "/"}
        op = op_map[num_match.group("op")]
        n_raw = num_match.group("num")
        n = n_raw if any(ch.isdigit() for ch in n_raw) else str(_chinese_number(n_raw))
        if n != "None":
            expr = f"{base}{op}{n}"
            return _pick("calculate", {"expression": expr}, available, reason="calc_followup", context_source="calc")
    return None


def _route_weather_followup(
    value: str,
    available: set[str] | None,
    weather_ctx: dict,
) -> RouteDecision | None:
    """Resolve '那明天会下雨吗' / '上海呢' / '那后天呢' using recent weather context."""
    last_city = str(weather_ctx.get("city") or "").strip()
    if not last_city:
        return None
    last_days = int(weather_ctx.get("days") or 1)
    # Day follow-up: "那明天呢", "明天会下雨吗", "那后天呢", "今天呢".
    day_match = re.fullmatch(
        r"(?:那|那么)?(?P<day>今天|明天|后天)(?:呢|会下雨吗|下雨吗|天气怎么样|怎么样|冷不冷|热不热|几度|要带伞吗)?",
        value,
    )
    if day_match and not _find_cities(value):
        day = day_match.group("day")
        days = 3 if day == "后天" else 2 if day == "明天" else 1
        return _pick(
            "get_weather",
            {"city": last_city, "days": days},
            available,
            reason="weather_followup_day",
            context_source="weather",
        )
    # City follow-up: "上海呢", "那北京呢".
    city_match = re.fullmatch(r"(?:那|那么)?([\u4e00-\u9fff]{2,5})呢", value)
    if city_match:
        candidate = city_match.group(1)
        matched = find_city(candidate)
        if matched:
            return _pick(
                "get_weather",
                {"city": matched, "days": last_days},
                available,
                reason="weather_followup_city",
                context_source="weather",
            )
    return None


_RAIN_NEED_WORDS = ("下雨", "降雨", "有雨", "会不会下", "下雪", "降雪", "带伞")
_HUMIDITY_NEED_WORDS = ("湿度", "潮不潮", "干燥吗", "干不干")
_WIND_NEED_WORDS = ("风力", "刮风", "刮不刮风", "风大不大", "大风吗", "风有多大", "风速")
_WEATHER_NEED_WORDS = ("天气", "气温", "冷不冷", "热不热", "冷吗", "热吗", "几度", "温度", "雪天")
_CLOTHING_NEED_WORDS = ("穿衣", "穿什么", "穿啥", "怎么穿", "穿哪")


def _weather_needs_in_text(value: str) -> tuple[str, ...]:
    """Return requested weather-related needs in the order the user mentioned."""
    found: list[tuple[int, str]] = []

    def add_at_first(words: tuple[str, ...], name: str) -> None:
        positions = [value.find(word) for word in words if word in value]
        if positions:
            found.append((min(positions), name))

    add_at_first(_RAIN_NEED_WORDS, "rain")
    add_at_first(_HUMIDITY_NEED_WORDS, "humidity")
    add_at_first(_WIND_NEED_WORDS, "wind")
    add_at_first(_CLOTHING_NEED_WORDS, "clothing")
    add_at_first(_WEATHER_NEED_WORDS, "weather")
    low = value.lower()
    air_positions = [low.find(word) for word in _AIR_WORDS if word in low]
    if air_positions or _AIR_MASK_RE.search(value):
        found.append((min(air_positions) if air_positions else len(value), "air_quality"))
    ordered: list[str] = []
    for _, name in sorted(found, key=lambda item: item[0]):
        if name not in ordered:
            ordered.append(name)
    return tuple(ordered)


def _is_genuine_weather_request(raw: str, value: str, cities: list[str]) -> bool:
    """Distinguish genuine weather queries from statements, indoor questions, or generic advice."""
    if _NON_CITY_WEATHER_RE.search(value):
        return False
    if _WEATHER_STATEMENT_RE.search(value) and not any(
        cue in value for cue in ("吗", "呢", "多少", "几度", "怎么样", "如何", "查", "看")
    ):
        return False
    # "下雨天可以做什么" (no city, no interrogative rain ask) is chat advice.
    if _GENERIC_RAIN_ADVICE_RE.search(value) and not cities and not re.search(
        r"下雨吗|有雨吗|会不会下|会下雨", value
    ):
        return False
    # Pure "我有雨伞" without asking about weather is a statement.
    if not _weather_needs_in_text(value):
        return False
    if any(word in value for word in _WEATHER_NEGATIVE):
        return False
    # Short explicit query like "西安天气", "西安今日空气质量", or "查天气".
    if cities or any(word in value for word in _WEATHER_QUESTION) or any(
        word in value for word in ("空气质量", "雾霾", "pm2", "aqi")
    ):
        # Even with a city/day word, "今天天气好，我很开心" is a statement.
        if re.search(r"很开心|真开心|好开心|真舒服|太舒服|我喜欢", value) and not re.search(
            r"吗|呢|多少|几|怎么样|如何|查", value
        ):
            return False
        return True
    return False


_DAY_WORD = re.compile(r"大后天|后天|明天|今天")
_UNSUPPORTED_WEATHER_DATE = re.compile(
    r"昨天|昨日|前天|上周|下周|周末|下星期|下个?月|(?:星期|周|礼拜)[一二三四五六日天]|"
    r"[0-9一二三四五六七八九十]+(?:天后|月[0-9一二三四五六七八九十]+[号日])"
)


def normalize_day_words(value: str) -> str:
    return value.replace("明日", "明天").replace("今日", "今天").replace("后日", "后天")


def weather_day_offset(value: str) -> int:
    value = normalize_day_words(value)
    if _UNSUPPORTED_WEATHER_DATE.search(value):
        return -1
    if "大后天" in value:
        return 3
    if "后天" in value:
        return 2
    if "明天" in value:
        return 1
    return 0


def _calc_parse_from_clause(clause: str) -> CalcParse | None:
    cleaned = re.sub(r"^\s*(?:然后|并且|再|顺便|还有|并|而且)+\s*", "", clause).strip()
    cleaned = re.sub(
        r"^(?:帮我|请|麻烦)?(?:再)?(?:计算一下|算一下|算一算|计算|算算|算|求)",
        "",
        cleaned,
    ).strip()
    return parse_calculation(cleaned) or parse_calculation(clause)


def _calc_expression_from_clause(clause: str) -> str | None:
    parsed = _calc_parse_from_clause(clause)
    if parsed and parsed.args and "expression" in parsed.args:
        return str(parsed.args["expression"])
    return None


def _compound_calc_clause(raw: str) -> CalcParse | None:
    """Find one arithmetic, percentage or unit-conversion clause alongside weather."""
    parts = re.split(r"[，,。；;]|然后|并且|顺便|而且|还有|再(?=(?:帮我)?(?:算|计算|求))", raw)
    for part in parts:
        text = part.strip()
        if not text:
            continue
        if not re.search(
            r"(?:算|计算|求|%|百分之|平方根|平方|立方|次方|一半|倍|等于|换算|换成|转成|sin|cos|tan|sqrt|log|"
            r"[0-9零〇一二两三四五六七八九十百千]+\s*[加减乘除+\-*/])",
            text,
            re.IGNORECASE,
        ):
            continue
        parsed = _calc_parse_from_clause(text)
        if parsed and parsed.args:
            return parsed
    return None


def _compound_calc_expression(raw: str) -> str | None:
    """Backward-compatible wrapper returning expression string if present."""
    parsed = _compound_calc_clause(raw)
    if parsed and parsed.args and "expression" in parsed.args:
        return str(parsed.args["expression"])
    return None


def _expr_label(expr: str) -> str:
    label = re.sub(r"\*\*\s*(\d+)", r"的\1次方", expr)
    label = re.sub(r"(\d+(?:\.\d+)?)\*\((\d+(?:\.\d+)?)/100\)", r"\1的\2%", label)
    label = re.sub(r"\((\d+(?:\.\d+)?)/100\)\*(\d+(?:\.\d+)?)", r"\1%的\2", label)
    return label.replace(" * ", "×").replace("*", " × ").replace("/", " ÷ ")


def _plan_weather_or_compound(
    raw: str,
    value: str,
    *,
    cities: list[str],
    available: set[str] | None,
    now: dt.datetime | None,
    ctx: dict,
) -> RouteDecision | None:
    """Route weather combos, date follow-ups and weather-plus-calc requests."""
    today = (now or dt.datetime.now()).date()
    weather_ctx = ctx.get("weather") if isinstance(ctx.get("weather"), dict) else {}
    needs_list = list(_weather_needs_in_text(value))
    if needs_list and not _is_genuine_weather_request(raw, value, cities):
        return None
    if (
        needs_list
        and available is not None
        and not (
            available
            & {"get_weather", "get_air_quality", "get_life_index"}
        )
        and not (available & {"get_current_datetime", "calculate"})
    ):
        # A custom registry containing no recognized product tools cannot
        # receive a fabricated weather plan; preserve the model fallback.
        return None
    calc_clause = _compound_calc_clause(raw) if needs_list else None
    calc_expr = (
        str(calc_clause.args["expression"])
        if calc_clause and calc_clause.args and "expression" in calc_clause.args
        else None
    )
    calc_args = (
        dict(calc_clause.args)
        if calc_clause and calc_clause.args and "expression" not in calc_clause.args
        else None
    )
    calc_label = calc_clause.label if calc_clause else None
    explicit_city = cities[0] if len(cities) == 1 else find_city(value)
    # A known weather word plus a second arithmetic clause is a plan only
    # when weather is genuinely requested (not e.g. a math story).
    if needs_list and any(word in value for word in _WEATHER_NEGATIVE):
        return None
    day_words = set(_DAY_WORD.findall(value))
    if needs_list and (weather_day_offset(value) < 0 or (len(day_words) > 1 and len(cities) < 2)):
        return RouteDecision(
            kind="clarify", reason="weather_date_unsupported",
            reply="目前可以查今天、明天或后天的天气，想查哪一天？",
        )
    if needs_list and len(cities) >= 2:
        multi_plans: list = []
        ordered_cities = sorted(
            dict.fromkeys(cities), key=lambda name: value.find(name)
        )
        clauses = [
            normalize_day_words(normalize(part)) for part in
            re.split(r"[，,。；;、]|以及|还有|和|跟|再查", raw)
        ]
        local_text = {
            name: next((part for part in clauses if name in part), "")
            for name in ordered_cities
        }
        local_needs = {name: _weather_needs_in_text(part) for name, part in local_text.items()}
        separate = all(local_needs.values()) and set(needs_list) == {
            need for group in local_needs.values() for need in group
        }
        for city_name in ordered_cities:
            local = local_text[city_name]
            if len(day_words) > 1 and len(_DAY_WORD.findall(local)) != 1:
                return RouteDecision(
                    kind="clarify", reason="ambiguous_city_date",
                    reply="请分别说一下每个城市要查哪一天的天气。",
                )
            expression = calc_expr if city_name == ordered_cities[-1] else None
            sub_calc_args = calc_args if city_name == ordered_cities[-1] else None
            sub_label = calc_label if city_name == ordered_cities[-1] else None
            subplan = build_query_plan(
                today=today,
                city=city_name,
                day_offset=weather_day_offset(local if len(day_words) > 1 else value),
                needs=local_needs[city_name] if separate else needs_list,
                available=available,
                expression=expression,
                calc_args=sub_calc_args,
                calc_label=sub_label or (_expr_label(expression) if expression else None),
            )
            multi_plans.append(subplan)
        multi = MultiCityPlan(tuple(multi_plans))
        if multi.calls:
            return RouteDecision(
                kind="model",
                reason="multi_city",
                candidate_tools=tuple(
                    name
                    for name in multi.call_names
                    if available is None or name in available
                ),
                query_plan=multi,
            )
        return RouteDecision(
            kind="model",
            reason="multi_city",
            candidate_tools=("get_weather",),
        )
    if needs_list and not cities and _has_unknown_city(value):
        return RouteDecision(
            kind="model",
            reason="unknown_city",
            candidate_tools=("get_weather",),
        )

    followup = False
    if not needs_list and weather_ctx and (day_words or explicit_city):
        # Do not let “明天是星期几呢” or a new city task inherit weather.
        place = re.escape(explicit_city or "")
        day = _DAY_WORD.pattern
        if re.fullmatch(rf"(?:那么|那)?(?:{place}(?:{day})?|(?:{day}){place})(?:呢|吗|怎么样)?", value):
            followup = True
            needs_list = list(weather_ctx.get("needs") or ("weather",))
    if not needs_list:
        return None

    city = explicit_city
    if not city and weather_ctx and (followup or not cities):
        city = str(weather_ctx.get("city") or "").strip() or None
    offset = weather_day_offset(value)
    if followup and not any(word in value for word in ("今天", "明天", "后天", "大后天")):
        try:
            offset = max(0, int(weather_ctx.get("days") or 1) - 1)
        except (TypeError, ValueError):
            offset = 0

    expression = calc_expr if needs_list else None
    plan = build_query_plan(
        today=today,
        city=city,
        day_offset=offset,
        needs=needs_list,
        available=available,
        expression=expression,
        calc_args=calc_args if needs_list else None,
        calc_label=calc_label if needs_list else (_expr_label(expression) if expression else None),
    )
    call_names = plan.call_names
    compound = bool(expression or calc_args)
    if compound:
        kind = "model"
        reason = "compound_request"
        # Preserve the historical compound candidate set where possible.
        candidates = tuple(dict.fromkeys((*call_names, "calculate")))
    elif len(plan.needs) == 1 and len(plan.calls) == 1:
        call = plan.calls[0]
        kind = "direct"
        reason = (
            "weather"
            if call.name == "get_weather"
            else "air_quality"
            if call.name == "get_air_quality"
            else call.name
        )
        candidates = (call.name,)
        return RouteDecision(
            kind=kind,
            reason=reason,
            tool_name=call.name,
            arguments=dict(call.arguments),
            candidate_tools=candidates,
            query_plan=plan,
        )
    else:
        kind = "plan"
        reason = "query_plan"
        candidates = tuple(
            name
            for name in call_names
            if available is None or name in available
        )
    return RouteDecision(
        kind=kind,
        reason=reason,
        candidate_tools=candidates,
        query_plan=plan,
    )


_POETRY_START_RE = re.compile(
    r"^(?:请|帮我|陪我|带我|和我一起|和我|我们一起|一起|我要|我想|来|开始)?"
    r"(?:背诵|背一背|背)(?:一下|一首|首)?(?P<title>.+?)(?:吧)?$"
)
_IDIOM_STOP_RE = re.compile(
    r"(?:结束成语|停止成语|退出成语|不玩成语|成语游戏结束|不玩成语接龙|不猜了|结束猜成语)"
)
_ENGLISH_STOP_RE = re.compile(
    r"(?:结束英语|停止英语|退出英语|不练英语|英语练习结束|不练了|结束练习|退出练习)"
)
_STORY_STOP_RE = re.compile(
    r"(?:结束故事|故事结束|退出故事|不玩故事了|今天到这里|先讲到这里|故事先到这里)"
)


def _looks_like_fact_or_time_query(value: str) -> bool:
    """Queries that must bypass an active learning/story activity and keep it intact."""
    if _weather_needs_in_text(value):
        return True
    if _find_cities(value) and any(
        word in value for word in ("天气", "气温", "温度", "下雨", "空气", "预警")
    ):
        return True
    if any(
        phrase in value
        for phrase in (
            "现在几点",
            "今天几号",
            "今天星期几",
            "今天日期",
            "现在时间",
            "农历几号",
            "什么节气",
            "放假安排",
            "有没有预警",
            "空气质量",
            "最新消息",
            "帮我搜索",
            "联网搜索",
        )
    ):
        return True
    return False


def _poetry_start_args(value: str) -> dict | None:
    match = _POETRY_START_RE.fullmatch(value)
    if not match:
        return None
    title = match.group("title").strip().strip("《》")
    if not title or title in {"诗", "古诗", "唐诗", "诗词", "诗歌", "课文", "单词"}:
        return None
    if title.startswith(("古诗", "唐诗", "诗词", "诗歌")):
        title = re.sub(r"^(?:古诗|唐诗|诗词|诗歌)", "", title).strip()
    if not known_culture_title("poem", title):
        return None
    return {"action": "start", "title": title}


_FEIHUA_CUE_CHARS = set("吧来玩用带含以说的字是关键字开始一个首诗我们请把给要你我有")


def _feihua_start_args(value: str) -> dict | None:
    if "飞花令" not in value:
        return None
    tail = value.split("飞花令", 1)[1]
    explicit = re.search(
        r"(?:带|含|用|以|关键字是?|字是?)([\u4e00-\u9fff])",
        tail,
    )
    if explicit:
        return {"action": "start", "mode": "feihua", "char": explicit.group(1)}
    for char in tail:
        if (
            "\u4e00" <= char <= "\u9fff"
            and char not in _FEIHUA_CUE_CHARS
        ):
            return {"action": "start", "mode": "feihua", "char": char}
    return None


def _idiom_seed_from(value: str) -> str | None:
    match = re.search(
        r"(?:从|用|以)([\u4e00-\u9fff]{4})(?:开始|开头|开局)?",
        value,
    )
    if not match:
        match = re.search(
            r"(?:开局词|第一个成语|以|用)(?:是|为)?([\u4e00-\u9fff]{4})",
            value,
        )
    return match.group(1) if match else None


def _idiom_start_args(value: str) -> dict | None:
    if "猜成语" in value:
        return {"action": "start", "mode": "guess"}
    if any(word in value for word in ("成语接龙", "同音接龙", "同音成语")) or (
        "同音" in value and "接龙" in value
    ):
        args: dict = {"action": "start", "mode": "chain"}
        seed = _idiom_seed_from(value)
        if seed:
            args["seed"] = seed
        if "同音" in value:
            args["homophone"] = True
        return args
    return None


def _english_scenario_from(value: str) -> str | None:
    if any(word in value for word in ("点餐", "餐厅", "饭店")):
        return "restaurant"
    if any(word in value for word in ("买牛奶", "购物", "买东西")):
        return "shopping"
    if any(word in value for word in ("校园",)):
        return "campus"
    if any(word in value for word in ("问路", "指路")):
        return "directions"
    if "自我介绍" in value:
        return "self_intro"
    if "机场" in value or "值机" in value:
        return "airport"
    if "面试" in value:
        return "interview"
    if any(word in value for word in ("单词", "背单词", "练单词")):
        return "vocab"
    return None


def _english_start_args(value: str) -> dict | None:
    scenario = _english_scenario_from(value)
    if scenario is None:
        return None
    if scenario == "vocab":
        if not any(word in value for word in ("练", "背", "学习", "复习", "来", "开始")):
            return None
        args: dict = {"action": "start", "scenario": "vocab"}
        count_match = re.search(
            r"([0-9]{1,2}|[一二两三四五六七八九十]+)\s*(?:个|组)?\s*(?:单词|词)",
            value,
        )
        if count_match:
            token = count_match.group(1)
            count = int(token) if token.isdigit() else _chinese_number(token)
            if count and 1 <= count <= 10:
                args["count"] = count
        if any(word in value for word in ("拼写", "写单词")):
            args["direction"] = "spelling"
        elif any(word in value for word in ("中译英", "中文说英文", "看中文说英文")):
            args["direction"] = "zh_to_en"
        elif any(word in value for word in ("英译中", "英文说中文", "听英文说中文")):
            args["direction"] = "en_to_zh"
        return args
    # Must be a role-play / practice request, not a plain translation question
    # such as “‘音量加四’用英语怎么说”.
    if any(word in value for word in ("怎么翻译", "怎么说", "英文是什么", "英语是什么", "什么意思")):
        return None
    if not (
        any(
            cue in value
            for cue in (
                "用英语", "英文对话", "英语对话", "英语陪练", "英语练习",
                "陪我练英语", "练习英语", "你当", "你来当", "情景对话",
                "模拟", "面试我", "开始英语",
            )
        )
        or "面试" in value
    ):
        return None
    return {"action": "start", "scenario": scenario}


def _story_start_args(raw: str, value: str) -> dict | None:
    if any(word in value for word in ("怎么讲", "怎么编", "什么意思")):
        return None
    if re.search(
        r"(?:开始|来玩|我们玩|进入|陪我玩).{0,12}(?:互动故事|冒险故事|探险故事|故事冒险)|"
        r"(?:互动故事|冒险故事|故事接龙).{0,6}(?:开始|游戏|吧)",
        value,
    ):
        return {"action": "start", "theme": "太空探险"}
    role_match = re.search(
        r"(?:我想当|我要当|让我当|我来当)(?:一个|一名|一位)?(.{1,12}?)(?:队长|船长|机长|宇航员|探险家|侦探|主角|英雄)",
        value,
    )
    if role_match or re.search(
        r"我想当.{0,12}(?:队长|船长|机长|宇航员|探险家|侦探|主角|英雄)", value
    ):
        return {
            "action": "start",
            "theme": "太空探险" if any(w in value for w in ("宇宙", "飞船", "太空", "星际")) else "星际冒险",
            "role": "宇宙飞船队长" if "飞船" in value or "队长" in value else "冒险家",
        }
    return None


def _riddle_start_args(value: str) -> dict | None:
    if "猜数字" in value or "想个数字" in value or "心里想一个数" in value:
        args: dict = {"action": "start", "mode": "number"}
        span = re.search(
            r"([0-9]{1,4})\s*(?:到|至|-|~)\s*([0-9]{1,4})", value
        )
        if span:
            low, high = int(span.group(1)), int(span.group(2))
            if high - low >= 2 and high <= 10000 and low >= 0:
                args["low"], args["high"] = low, high
        return args
    if any(word in value for word in ("猜谜语", "猜谜", "猜个谜", "来个谜语", "出个谜语")):
        return {"action": "start", "mode": "riddle"}
    return None


_PRACTICE_MATH_CUE_RE = re.compile(
    r"口算|四则运算|混合运算|加法|减法|乘法|除法|加减|乘除|口诀|应用题|数学题|数学练习"
)
_ENCYCLOPEDIA_TOPIC_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (("恐龙",), "dinosaur"),
    (("天文", "星球", "太空", "宇宙"), "astronomy"),
    (("历史",), "history"),
    (("科学", "常识"), "general"),
    (("百科", "知识"), "mixed"),
)


def _knowledge_start_args(value: str) -> dict | None:
    if _PRACTICE_MATH_CUE_RE.search(value):
        return None
    if re.search(
        r"不要|别给|别出|不想|不用|如果|假如|做了|做完|错了|出了|做过|出过|"
        r"为什么|灭绝|怎么出|怎么玩|什么意思|怎么说|故事|冒险|讲解|讲讲",
        value,
    ):
        return None
    explicit_cue = any(
        cue in value
        for cue in (
            "百科闯关",
            "知识闯关",
            "百科答题",
            "百科问答",
            "真假判断",
            "知识问答",
            "来道百科题",
            "来一道百科题",
            "出几道百科题",
            "出几道知识题",
        )
    )
    topic: str | None = None
    for words, key in _ENCYCLOPEDIA_TOPIC_MAP:
        if any(word in value for word in words):
            topic = key
            break
    topic_question_cue = bool(
        topic is not None
        and re.search(r"(?:题|道|闯关|问答|答题|真假判断)$|(?:来|出|做|玩|开始).{0,6}(?:恐龙|天文|星球|太空|宇宙|历史|科学|常识|百科|知识).{0,4}(?:题|道)", value)
        and re.search(r"题|道|闯关|问答|答题", value)
    )
    if not explicit_cue and not topic_question_cue:
        return None
    args: dict = {"action": "start", "topic": topic or "mixed"}
    count = re.search(
        r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,2})\s*道", value
    )
    if count:
        token = count.group(1)
        parsed = int(token) if token.isdigit() else _chinese_number(token)
        if parsed is not None:
            args["count"] = max(1, min(10, parsed))
    return args


def parse_practice_request(
    raw: str,
    value: str,
    quiz: dict | None = None,
    available: set[str] | None = None,
) -> RouteDecision | None:
    """Classify quiz/practice requests (encyclopedia vs math vs ambiguous) before count validation."""
    quiz_ctx = quiz or {}
    quiz_active = bool(quiz_ctx.get("active"))

    # Quotes, narratives, negations, and meta questions never open a game.
    if (
        re.search(r'[“”「」『』"]', raw)
        or re.search(
            r"怎么说|什么意思|怎么玩|翻译|如果|假如|假设|别开始|不要|不想|不用|先别|别玩|"
            r"今天做了|昨天做了|做了|做完了|做过|出过|为什么|有什么用|讲解|讲讲",
            value,
        )
    ):
        return None

    # 1. Explicit math practice starts and constrained requests.
    if re.fullmatch(
        r"(?:我要|我想|来|陪我)?(?:玩|做|开始|练)?(?:一下|几道)?(?:数学)?(?:口算|计算)(?:游戏|练习|题)?(?:吧)?|"
        r"(?:数学)?口算练习(?:吧)?",
        value,
    ):
        args = {"action": "start"}
        if available is not None and "math_quiz" not in available:
            return None
        if quiz_active:
            return RouteDecision(
                kind="clarify",
                reason="quiz_restart_confirm",
                reply="重新开始会清掉当前这局口算的成绩，要重新开始吗？",
                context_source="quiz",
                pending_tool="math_quiz",
                pending_arguments=args,
                candidate_tools=("math_quiz",),
            )
        return RouteDecision(
            kind="direct",
            reason="quiz_start",
            tool_name="math_quiz",
            arguments=args,
            candidate_tools=("math_quiz",),
            context_source="quiz",
        )

    if re.fullmatch(
        r"(?:我要|我想|来|陪我|开始)?(?:口算|数学口算|做题)?(?:四则运算)(?:练习|题)?(?:吧)?",
        value,
    ):
        args = {
            "action": "start",
            "level": "easy",
            "topic": "mixed",
            "count": 5,
            "operations": ["add", "sub", "mul", "div"],
        }
        if available is not None and "math_quiz" not in available:
            return None
        if quiz_active:
            return RouteDecision(
                kind="clarify",
                reason="quiz_restart_confirm",
                reply="重新开始会清掉当前这局口算的成绩，要重新开始吗？",
                context_source="quiz",
                pending_tool="math_quiz",
                pending_arguments=args,
                candidate_tools=("math_quiz",),
            )
        return RouteDecision(
            kind="direct",
            reason="quiz_start_specific",
            tool_name="math_quiz",
            arguments=args,
            candidate_tools=("math_quiz",),
            context_source="quiz",
        )

    # Difficulty complaint without explicit level/confirmation.
    if re.search(r"口算.*(?:太简单|太容易|很简单|没难度).*(?:难|加难|升级)|来点难的口算", value):
        reply = (
            "你想换成中等还是困难难度的口算练习？重开会清掉当前这局的成绩。"
            if quiz_active
            else "你想开始中等难度还是困难难度的口算练习？"
        )
        return RouteDecision(
            kind="clarify",
            reason="quiz_difficulty_ambiguous",
            reply=reply,
            context_source="quiz",
        )

    # 2. Encyclopedia quiz requests (before math_quiz count validation).
    knowledge_args = _knowledge_start_args(value)
    if knowledge_args is not None:
        if available is not None and "knowledge_quiz" not in available:
            return RouteDecision(
                kind="blocked",
                reason="tool_disabled",
                reply="百科闯关当前没有开启，暂时不能开始百科题。",
                candidate_tools=("knowledge_quiz",),
                context_source="knowledge",
            )
        return RouteDecision(
            kind="direct",
            reason="knowledge_start",
            tool_name="knowledge_quiz",
            arguments=knowledge_args,
            candidate_tools=("knowledge_quiz",),
            context_source="knowledge",
        )

    # 3. Bare ambiguous practice requests (no math op, no encyclopedia topic).
    if re.fullmatch(
        r"(?:开始做题|做题|来(?:一|两|三|四|五|六|七|八|九|十|\d+)道题|(?:给我|帮我)?出(?:一|两|三|四|五|六|七|八|九|十|\d+)道题)(?:吧)?",
        value,
    ):
        count_m = _QUIZ_COUNT_RE.search(value)
        if count_m:
            token = count_m.group(1)
            cnt = int(token) if token.isdigit() else _chinese_number(token)
            if cnt is not None and (cnt > 10 or cnt == 2):
                return RouteDecision(
                    kind="clarify",
                    reason="quiz_count_out_of_range",
                    reply="每局口算练习可以先做三到十道题；如果想做百科题，也可以说主题和题数。",
                    context_source="quiz",
                )
            return RouteDecision(
                kind="clarify",
                reason="practice_type_ambiguous",
                reply=f"你想练口算，还是做百科题呢？" if cnt in (None, 1) else f"你想出{cnt}道口算题，还是百科题呢？",
            )
        return RouteDecision(
            kind="clarify",
            reason="practice_type_ambiguous",
            reply="你想练口算，还是做百科题呢？",
        )

    # 4. Constrained math quiz requests (including "来一道乘法题" / "来一道恐龙加法题").
    specific_quiz = parse_quiz_start_request(raw, value, quiz_ctx)
    if specific_quiz is not None and (
        available is None or "math_quiz" in available
    ):
        return specific_quiz
    return None


def _route_knowledge_active(
    raw: str, value: str, available: set[str] | None, knowledge: dict
) -> RouteDecision | None:
    if not knowledge.get("active", True):
        return None
    if _looks_like_fact_or_time_query(value):
        return None
    if any(cue in value for cue in ("结束闯关", "退出闯关", "不玩了", "结束百科", "停止百科")):
        return _pick(
            "knowledge_quiz", {"action": "stop"}, available,
            reason="knowledge_stop", context_source="knowledge",
        )
    if bool(knowledge.get("paused")):
        if re.search(r"(?:继续|接着来|恢复|继续闯关)", value):
            return _pick(
                "knowledge_quiz", {"action": "resume"}, available,
                reason="knowledge_resume", context_source="knowledge",
            )
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下)(?:吧)?", value):
        return _pick(
            "knowledge_quiz", {"action": "pause"}, available,
            reason="knowledge_pause", context_source="knowledge",
        )
    if re.search(r"(?:提示|给点提示|想一想)", value):
        return _pick(
            "knowledge_quiz", {"action": "hint"}, available,
            reason="knowledge_hint", context_source="knowledge",
        )
    if re.search(r"(?:公布答案|揭晓|告诉我答案|答案是什么|不会了)", value):
        return _pick(
            "knowledge_quiz", {"action": "reveal"}, available,
            reason="knowledge_reveal", context_source="knowledge",
        )
    if re.search(r"(?:再说一遍|重播|没听清|题目是什么|第几题)", value):
        return _pick(
            "knowledge_quiz", {"action": "replay"}, available,
            reason="knowledge_replay", context_source="knowledge",
        )
    if re.fullmatch(
        r"(?:我选|我觉得|我认为|应该是|答案(?:是)?)?(?:对|错|正确|错误|真的|假的|是|不是|对呀|不对|没错|是的|no|yes|true|false)",
        value,
        re.I,
    ):
        return _pick(
            "knowledge_quiz", {"action": "answer", "text": raw}, available,
            reason="knowledge_answer", context_source="knowledge",
        )
    return None


def _looks_like_poetry_choice(raw: str, value: str, poetry: dict) -> bool:
    if re.search(r"第[一二三四五1-5]首|选[一二三四五1-5]", value):
        return True
    if re.fullmatch(r"[一二三四五1-5]", value):
        return True
    candidates = poetry.get("candidates") or []
    for item in candidates:
        if isinstance(item, dict):
            author = str(item.get("author") or "").strip()
            if author and author in raw:
                return True
    return False


def _route_poetry_active(
    raw: str,
    value: str,
    available: set[str] | None,
    poetry: dict,
    *,
    allow_fallback: bool = True,
) -> RouteDecision | None:
    if not poetry.get("active", True):
        return None
    if _looks_like_fact_or_time_query(value):
        return None
    if _POETRY_START_RE.fullmatch(value):
        start_args = _poetry_start_args(value)
        if start_args is not None:
            picked = _pick("poetry_recite", start_args, available, reason="poetry_restart", context_source="poetry")
            if picked is not None:
                return picked
    if re.search(r"(?:不背了|不想背|停止背诗|结束背诗|退出背诗|结束飞花令|不玩飞花令|不玩了|结束吧)", value):
        return _pick("poetry_recite", {"action": "stop"}, available, reason="poetry_stop", context_source="poetry")
    if poetry.get("awaiting_choice"):
        if allow_fallback or _looks_like_poetry_choice(raw, value, poetry):
            return _pick(
                "poetry_recite",
                {"action": "select", "choice": raw},
                available,
                reason="poetry_select",
                context_source="poetry",
            )
        return None
    paused = bool(poetry.get("paused"))
    if paused:
        if re.search(r"(?:继续|接着背|恢复|回到背诗)", value):
            return _pick("poetry_recite", {"action": "resume"}, available, reason="poetry_resume", context_source="poetry")
        if re.search(r"(?:再说一遍|重播|没听清|题目是什么|背到哪)", value):
            return _pick("poetry_recite", {"action": "replay"}, available, reason="poetry_replay", context_source="poetry")
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下|休息一下)(?:吧)?", value):
        return _pick("poetry_recite", {"action": "pause"}, available, reason="poetry_pause", context_source="poetry")
    if re.search(r"(?:读原句|读一下原文|原文是什么|告诉我这一句|直接告诉我|看答案)", value):
        return _pick("poetry_recite", {"action": "reveal"}, available, reason="poetry_reveal", context_source="poetry")
    if re.search(r"(?:提示|给点提示|开头是什么|第一个字是什么)", value):
        return _pick("poetry_recite", {"action": "hint"}, available, reason="poetry_hint", context_source="poetry")
    if re.search(r"(?:随机抽一句|随机考我|上句接下句|考考我|抽查一句|下一句是什么|上句是什么|上一句是什么)", value):
        if re.search(r"(?:下一句|上句|上一句)", value):
            return _pick("poetry_recite", {"action": "hint"}, available, reason="poetry_hint", context_source="poetry")
        return _pick("poetry_recite", {"action": "random_line"}, available, reason="poetry_random_line", context_source="poetry")
    if re.search(r"(?:讲讲这首诗|讲解这首诗|这首诗什么意思|解释一下这首诗|它讲了什么)", value):
        return _pick("poetry_recite", {"action": "explain"}, available, reason="poetry_explain", context_source="poetry")
    if re.search(r"(?:再说一遍|重播|没听清|没听清楚|要背哪一句|背到哪|第几句了|现在第几行)", value):
        return _pick("poetry_recite", {"action": "replay"}, available, reason="poetry_replay", context_source="poetry")
    if not allow_fallback:
        return None
    return _pick(
        "poetry_recite",
        {"action": "answer", "text": raw},
        available,
        reason="poetry_answer",
        context_source="poetry",
    )


def _route_idiom_active(
    raw: str,
    value: str,
    available: set[str] | None,
    idiom: dict,
    *,
    allow_fallback: bool = True,
) -> RouteDecision | None:
    if _looks_like_fact_or_time_query(value):
        return None
    start_args = _idiom_start_args(value)
    if start_args is not None and not idiom.get("active", True):
        picked = _pick("idiom_game", start_args, available, reason="idiom_start", context_source="idiom")
        if picked is not None:
            return picked
    if _IDIOM_STOP_RE.search(value) or value in {"不玩了", "不猜了", "别玩了"}:
        return _pick("idiom_game", {"action": "stop"}, available, reason="idiom_stop", context_source="idiom")
    paused = bool(idiom.get("paused"))
    if paused:
        if re.search(r"(?:继续|接着来|恢复|继续游戏)", value):
            return _pick("idiom_game", {"action": "resume"}, available, reason="idiom_resume", context_source="idiom")
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下)(?:吧)?", value):
        return _pick("idiom_game", {"action": "pause"}, available, reason="idiom_pause", context_source="idiom")
    if re.search(r"(?:换个开局|换一个开局|换个词|换一轮|重新开局|换一题)", value):
        args: dict = {"action": "change_seed"}
        seed = _idiom_seed_from(value)
        if seed is None:
            match = re.search(r"换成([\u4e00-\u9fff]{4})", value)
            seed = match.group(1) if match else None
        if seed:
            args["seed"] = seed
        return _pick("idiom_game", args, available, reason="idiom_change_seed", context_source="idiom")
    if re.search(r"(?:提示|给点提示|想一想|不知道接什么)", value):
        return _pick("idiom_game", {"action": "hint"}, available, reason="idiom_hint", context_source="idiom")
    if re.search(r"(?:公布答案|揭晓|告诉我答案|答案是什么)", value):
        return _pick("idiom_game", {"action": "reveal"}, available, reason="idiom_reveal", context_source="idiom")
    if re.search(r"(?:跳过|换一个|换一题|不会了|想不起来)", value):
        return _pick("idiom_game", {"action": "skip"}, available, reason="idiom_skip", context_source="idiom")
    if re.search(r"(?:再说一遍|重播|没听清|刚才是什么)", value):
        return _pick("idiom_game", {"action": "replay"}, available, reason="idiom_replay", context_source="idiom")
    if re.fullmatch(r"(?:状态|到哪了|现在什么情况)", value):
        return _pick("idiom_game", {"action": "status"}, available, reason="idiom_status", context_source="idiom")
    if not allow_fallback:
        return None
    text = re.sub(
        r"^(?:我接|接|我猜|猜|答案是|答案|我觉得是|应该是|是)", "", raw.strip()
    ).strip()
    return _pick(
        "idiom_game",
        {"action": "answer", "text": text or raw},
        available,
        reason="idiom_answer",
        context_source="idiom",
    )


def _route_english_active(
    raw: str,
    value: str,
    available: set[str] | None,
    english: dict,
    *,
    allow_fallback: bool = True,
) -> RouteDecision | None:
    if not english.get("active", True):
        return None
    if _looks_like_fact_or_time_query(value):
        return None
    if _ENGLISH_STOP_RE.search(value):
        return _pick("english_roleplay", {"action": "stop"}, available, reason="english_stop", context_source="english")
    paused = bool(english.get("paused"))
    if paused:
        if re.search(r"(?:继续|接着练|恢复|开始吧)", value):
            return _pick("english_roleplay", {"action": "resume"}, available, reason="english_resume", context_source="english")
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下)(?:吧)?", value):
        return _pick("english_roleplay", {"action": "pause"}, available, reason="english_pause", context_source="english")
    if re.fullmatch(
        r"(?:这句什么意思|这句是什么意思|这句话什么意思|什么意思|这句怎么翻译|解释一下|中文解释|没听懂这句话)(?:呀|呢|啊|吗)?",
        value,
    ):
        return _pick("english_roleplay", {"action": "explain"}, available, reason="english_explain", context_source="english")
    if re.search(
        r"(?:还是说英语吧|继续说英语|说英语吧|继续英语吧|回到英语|用英语继续)",
        value,
    ):
        return _pick("english_roleplay", {"action": "resume_english"}, available, reason="english_resume_english", context_source="english")
    if re.search(r"(?:先聊完再纠错|先别纠正我|说完再纠错|最后再纠错)", value):
        return _pick("english_roleplay", {"action": "set_feedback", "timing": "end"}, available, reason="english_feedback_end", context_source="english")
    if re.search(r"(?:现在纠正我|边聊边纠错|马上纠错)", value):
        return _pick("english_roleplay", {"action": "set_feedback", "timing": "immediate"}, available, reason="english_feedback_now", context_source="english")
    if re.search(r"(?:提示|给点提示|帮帮我|想不起来|不知道怎么说)", value):
        return _pick("english_roleplay", {"action": "hint"}, available, reason="english_hint", context_source="english")
    if re.search(r"(?:再说一遍|重播|没听清|慢一点再说|repeat)", value):
        return _pick("english_roleplay", {"action": "replay"}, available, reason="english_replay", context_source="english")
    if re.search(r"(?:跳过|换一个|下一句|下一题)", value) and not re.search(r"[A-Za-z]{2,}", raw):
        return _pick("english_roleplay", {"action": "next"}, available, reason="english_next", context_source="english")
    if re.search(r"(?:公布答案|揭晓|告诉我答案)", value):
        return _pick("english_roleplay", {"action": "reveal"}, available, reason="english_reveal", context_source="english")
    if not allow_fallback:
        return None
    return _pick(
        "english_roleplay",
        {"action": "answer", "text": raw},
        available,
        reason="english_answer",
        context_source="english",
    )


def _route_story_active(
    raw: str,
    value: str,
    available: set[str] | None,
    story: dict,
    *,
    allow_fallback: bool = True,
) -> RouteDecision | None:
    if _looks_like_fact_or_time_query(value):
        return None
    if _STORY_STOP_RE.search(value) or value in {"不玩了", "不玩故事了"}:
        return _pick("story_adventure", {"action": "stop"}, available, reason="story_stop", context_source="story")
    paused = bool(story.get("paused"))
    if paused:
        if re.search(r"(?:继续|接着来|接着讲|恢复)", value):
            return _pick("story_adventure", {"action": "resume"}, available, reason="story_resume", context_source="story")
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下|等会儿再讲)(?:吧)?", value):
        return _pick("story_adventure", {"action": "pause"}, available, reason="story_pause", context_source="story")
    if re.search(r"(?:重听这一段|再说一遍|重播|再讲一遍|没听清)", value):
        return _pick("story_adventure", {"action": "replay"}, available, reason="story_replay", context_source="story")
    if re.search(r"(?:重来|回到上一个选择|换个结局|撤销上一步|退回去)", value):
        return _pick("story_adventure", {"action": "rewind"}, available, reason="story_rewind", context_source="story")
    if re.search(r"(?:继续冒险|继续故事|继续探索|接着来|继续吧|下一步)", value) or value == "继续":
        return _pick("story_adventure", {"action": "continue"}, available, reason="story_continue", context_source="story")
    if re.search(r"(?:状态|前情|回顾|现在在哪里)", value):
        return _pick("story_adventure", {"action": "status"}, available, reason="story_status", context_source="story")
    if not allow_fallback:
        return None
    return _pick(
        "story_adventure",
        {"action": "answer", "text": raw},
        available,
        reason="story_answer",
        context_source="story",
    )


def _route_riddle_active(
    raw: str,
    value: str,
    available: set[str] | None,
    riddle: dict,
    *,
    allow_fallback: bool = True,
) -> RouteDecision | None:
    if _looks_like_fact_or_time_query(value):
        return None
    if re.search(r"(?:不猜了|结束猜谜|结束游戏|退出猜谜|不玩了)", value):
        return _pick("riddle_game", {"action": "stop"}, available, reason="riddle_stop", context_source="riddle")
    paused = bool(riddle.get("paused"))
    if paused:
        if re.search(r"(?:继续|接着猜|恢复)", value):
            return _pick("riddle_game", {"action": "resume"}, available, reason="riddle_resume", context_source="riddle")
        return None
    if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下)(?:吧)?", value):
        return _pick("riddle_game", {"action": "pause"}, available, reason="riddle_pause", context_source="riddle")
    if re.search(r"(?:换一题|换一个|再来一题|再猜一个|下一题|跳过)", value):
        mode = "number" if riddle.get("mode") == "number" else "riddle"
        return _pick("riddle_game", {"action": "start", "mode": mode}, available, reason="riddle_next", context_source="riddle")
    if re.search(r"(?:提示|给点提示|再给点线索)", value):
        return _pick("riddle_game", {"action": "hint"}, available, reason="riddle_hint", context_source="riddle")
    if re.search(r"(?:公布答案|揭晓|告诉我答案|直接告诉我)", value):
        return _pick("riddle_game", {"action": "reveal"}, available, reason="riddle_reveal", context_source="riddle")
    if re.search(r"(?:再说一遍|重播|没听清|题目是什么)", value):
        return _pick("riddle_game", {"action": "status"}, available, reason="riddle_replay", context_source="riddle")
    if not allow_fallback:
        return None
    text = re.sub(r"^(?:我猜是|我猜|猜是|答案是|应该是|是)", "", raw.strip()).strip()
    return _pick(
        "riddle_game",
        {"action": "answer", "text": text or raw},
        available,
        reason="riddle_answer",
        context_source="riddle",
    )


def _route_activity_starts(
    raw: str,
    value: str,
    available: set[str] | None,
) -> RouteDecision | None:
    if "飞花令" in value:
        feihua_args = _feihua_start_args(value)
        if feihua_args is not None:
            picked = _pick(
                "poetry_recite",
                feihua_args,
                available,
                reason="feihua_start",
                context_source="poetry",
            )
            if picked is not None:
                return picked
        elif available is None or "poetry_recite" in available:
            return RouteDecision(
                kind="clarify",
                reason="feihua_missing_char",
                reply="好呀，玩飞花令要先选一个关键字，比如“月”或“花”。你想用哪个字？",
                context_source="poetry",
                candidate_tools=("poetry_recite",),
            )
    start = _poetry_start_args(value)
    if start is not None:
        picked = _pick("poetry_recite", start, available, reason="poetry_start", context_source="poetry")
        if picked is not None:
            return picked
    start = _idiom_start_args(value)
    if start is not None:
        picked = _pick("idiom_game", start, available, reason="idiom_start", context_source="idiom")
        if picked is not None:
            return picked
    start = _english_start_args(value)
    if start is not None:
        picked = _pick("english_roleplay", start, available, reason="english_start", context_source="english")
        if picked is not None:
            return picked
    start = _story_start_args(raw, value)
    if start is not None:
        picked = _pick("story_adventure", start, available, reason="story_start", context_source="story")
        if picked is not None:
            return picked
    start = _riddle_start_args(value)
    if start is not None:
        picked = _pick("riddle_game", start, available, reason="riddle_start", context_source="riddle")
        if picked is not None:
            return picked
    start = _knowledge_start_args(value)
    if start is not None:
        if available is not None and "knowledge_quiz" not in available:
            return RouteDecision(
                kind="blocked",
                reason="tool_disabled",
                reply="百科闯关当前没有开启，暂时不能开始百科题。",
                candidate_tools=("knowledge_quiz",),
                context_source="knowledge",
            )
        return _pick(
            "knowledge_quiz", start, available,
            reason="knowledge_start", context_source="knowledge",
        )
    if re.search(r"(?:错题复习|复习(?:一下|下)?(?:我的)?(?:错题|错题本)|我的错题复习)", value):
        picked = _pick("math_quiz", {"action": "review_wrong"}, available, reason="quiz_review_wrong", context_source="quiz")
        if picked is not None:
            return picked
    return None


def _route_active_activities(
    raw: str,
    value: str,
    available: set[str] | None,
    ctx: dict,
    *,
    allow_fallback: bool,
) -> RouteDecision | None:
    poetry = ctx.get("poetry") if isinstance(ctx.get("poetry"), dict) else None
    if poetry:
        decision = _route_poetry_active(raw, value, available, poetry, allow_fallback=allow_fallback)
        if decision is not None:
            return decision
    idiom = ctx.get("idiom") if isinstance(ctx.get("idiom"), dict) else None
    if idiom:
        decision = _route_idiom_active(raw, value, available, idiom, allow_fallback=allow_fallback)
        if decision is not None:
            return decision
    english = ctx.get("english") if isinstance(ctx.get("english"), dict) else None
    if english:
        decision = _route_english_active(raw, value, available, english, allow_fallback=allow_fallback)
        if decision is not None:
            return decision
    story = ctx.get("story") if isinstance(ctx.get("story"), dict) else None
    if story:
        decision = _route_story_active(raw, value, available, story, allow_fallback=allow_fallback)
        if decision is not None:
            return decision
    riddle = ctx.get("riddle") if isinstance(ctx.get("riddle"), dict) else None
    if riddle:
        decision = _route_riddle_active(raw, value, available, riddle, allow_fallback=allow_fallback)
        if decision is not None:
            return decision
    knowledge = ctx.get("knowledge") if isinstance(ctx.get("knowledge"), dict) else None
    if knowledge:
        decision = _route_knowledge_active(raw, value, available, knowledge)
        if decision is not None:
            return decision
    return None


def _route_learning_activity(
    raw: str,
    value: str,
    available: set[str] | None,
    ctx: dict,
) -> RouteDecision | None:
    """Route active new activities and their explicit start intents."""
    if _looks_like_fact_or_time_query(value):
        return None
    start_hit = _route_activity_starts(raw, value, available)
    if start_hit is not None:
        return start_hit
    return _route_active_activities(raw, value, available, ctx, allow_fallback=True)


def _parse_datetime_request(
    value: str,
    cities: list[str],
    available: set[str] | None,
) -> RouteDecision | None:
    """Match strict time/date questions including '现在巴黎几点' and '今天是几月几号'."""
    if re.search(
        r"^(?:请问|查一下|告诉我)?(?:现在|当前|目前|此刻)?北京时间(?:现在|当前)?(?:是)?(?:几点钟?|多少点|什么时间|时间是多少)(?:了|呢|啊|吗)?$",
        value,
    ):
        return _pick("get_current_datetime", {"timezone": "Asia/Shanghai"}, available, reason="get_current_datetime")
    city_time_match = re.fullmatch(
        r"(?:请问|查一下|告诉我)?(?:(?:现在|当前|目前|此刻)(?P<c1>[\u4e00-\u9fff]{2,5})|(?P<c2>[\u4e00-\u9fff]{2,5})(?:现在|当前|目前|此刻))(?:是)?(?:几点钟?|多少点|什么时间|时间是多少)(?:了|呢|啊|吗)?",
        value,
    )
    if city_time_match:
        cand = (city_time_match.group("c1") or city_time_match.group("c2") or "").strip()
        if cand and cand != "北京时间":
            matched = find_city(cand)
            if matched:
                return _pick("get_current_datetime", {"city": matched}, available, reason="get_current_datetime")
    if _DATETIME_RE.search(value):
        city = cities[0] if len(cities) == 1 else find_city(value)
        return _pick("get_current_datetime", {"city": city} if city else {}, available, reason="get_current_datetime")
    return None


def _parse_read_request(
    raw: str,
    value: str,
    low: str,
    *,
    cities: list[str],
    city: str | None,
    available: set[str] | None,
    now: dt.datetime | None,
    ctx: dict,
    query_plan_enabled: bool,
) -> RouteDecision | None:
    """Pure read-only parser run before any catch-all activity answer branch."""
    # 1. Explicit calculation & unit conversion (including temperature conversion).
    calc_hit = parse_calculation(raw)
    if calc_hit is not None:
        if calc_hit.clarify_reply:
            return RouteDecision(
                kind="clarify",
                reason=calc_hit.reason or "ambiguous_number",
                reply=calc_hit.clarify_reply,
            )
        if calc_hit.args:
            picked = _pick("calculate", calc_hit.args, available, reason=calc_hit.reason or "calculate")
            if picked is not None:
                return picked

    # 2. Geometry questions ("三角形的内角和是几度") must never trigger weather.
    if "几度" in value or "多少度" in value:
        if _GEOMETRY_RE.search(value):
            return RouteDecision(kind="chat", reason="geometry_question")

    # 3. Weather warnings, life-only date checks, combinations and plans.
    if not any(word in value for word in _WEATHER_NEGATIVE):
        warning = any(word in value for word in ("预警", "警报")) and any(
            word in value for word in ("天气", "气象", "今天", "现在", "明天", "有没有", "有", "吗", "呢", "生效", "发布")
        )
        life_only = any(word in value for word in _LIFE_WORDS) and not _weather_needs_in_text(value)
        if (warning or life_only) and weather_day_offset(value) != 0:
            return RouteDecision(
                kind="blocked", reason="current_weather_only",
                reply="预警和生活指数只能查当前数据，不能用来回答其他日期。",
            )
        if warning:
            if len(cities) > 1 or (not city and _has_unknown_city(value)):
                return RouteDecision(kind="clarify", reason="warning_city", reply="请说一个要查预警的城市。")
            return _pick("get_weather_warning", {"city": city} if city else {}, available) or RouteDecision(
                kind="blocked", reason="tool_disabled", reply="当前没有开启天气预警查询。",
                candidate_tools=("get_weather_warning",),
            )
    planned = _plan_weather_or_compound(
        raw,
        value,
        cities=cities,
        available=available,
        now=now,
        ctx=ctx,
    )
    if planned is not None:
        if not query_plan_enabled and planned.query_plan and len(planned.query_plan.calls) > 1:
            limited = single_call_plan(planned.query_plan)
            return replace(planned, query_plan=limited, candidate_tools=limited.call_names, reason="single_query_only")
        return planned

    # 4. Local culture lookups (hanzi, poem by author/title, idiom meaning/story, bedtime story).
    hanzi_query = re.fullmatch(
        r"(?:请问|查一下|告诉我)?([\u4e00-\u9fff])(?:这个)?字?"
        r"(?:怎么读|读什么|(?:的)?(?:读音|拼音)(?:是什么|是多少|怎么读|怎么念)?|"
        r"是什么意思|什么意思|"
        r"怎么组词|可以组什么词|组什么词|能组什么词|怎么造句|能造什么句)"
        r"(?:呀|呢|啊|吗)?",
        value,
    )
    if hanzi_query and known_culture_title("hanzi", hanzi_query.group(1)):
        picked = _pick(
            "get_culture_content",
            {"kind": "hanzi", "title": hanzi_query.group(1)},
            available,
            reason="hanzi_lookup",
        )
        if picked is not None:
            return picked
    if re.fullmatch(r"(?:再)?(?:给我|帮我)?(?:讲|说|来)(?:个|一个)?睡前故事(?:吧)?|(?:我)?(?:要|想)?听(?:个|一个)?睡前故事(?:吧)?", value):
        picked = _pick("get_culture_content", {"kind": "story"}, available, reason="bedtime_story")
        if picked is not None:
            return picked
    # Poem by author ("来一首李白的诗"); exclude style imitation / creative writing.
    author_poem = re.fullmatch(
        r"(?:再)?(?:给我|帮我)?(?:来|念|读|背|推荐|找)(?:一首|首)(?P<author>[\u4e00-\u9fff]{2,3})的(?:古?诗|唐诗|诗词)(?:吧)?",
        value,
    )
    if author_poem and not re.search(r"像|风格|类似|仿写|写一首", value):
        author = author_poem.group("author")
        if author in _known_poem_authors():
            picked = _pick(
                "get_culture_content",
                {"kind": "poem", "author": author},
                available,
                reason="poem_by_author",
            )
            if picked is not None:
                return picked
    explicit_recite = re.fullmatch(
        r"(?:给我|帮我)?(?:背诵|背|念|朗读|朗诵|读)(?:一下|一首|首)?"
        r"(.+?)(?:吧)?",
        value,
    )
    if explicit_recite:
        title = explicit_recite.group(1).strip()
        title = re.sub(r"^(?:古诗|唐诗|诗词|诗歌)", "", title).strip() or title
        if title in {"一下", "一首", "首", "一个", "个", "点"}:
            return RouteDecision(
                kind="clarify",
                reason="poetry_missing_title",
                reply="你想背哪一首诗呢？",
            )
        if title not in {"古诗", "唐诗", "诗歌", "诗词", "成语", "故事", "睡前故事", "笑话"}:
            picked = _pick(
                "get_culture_content",
                {"kind": "poem", "title": title},
                available,
                reason="poem_lookup",
            )
            if picked is not None:
                return picked
    poem_query = re.fullmatch(
        r"(?:请问|帮我|麻烦)?(?:查一下|查一查|查查|查找|查|找一下|找|看看)"
        r"(?:古诗|唐诗|诗词|诗歌)?[《]?([^《》。！？，,]{1,12}?)[》]?"
        r"(?:这首诗|的诗|吧)?",
        value,
    )
    if poem_query and known_culture_title("poem", poem_query.group(1)):
        picked = _pick(
            "get_culture_content",
            {"kind": "poem", "title": poem_query.group(1)},
            available,
            reason="poem_lookup",
        )
        if picked is not None:
            return picked
    if any(
        cue in value
        for cue in ("下一句", "上一句", "全文", "原文", "作者", "是谁写的", "谁写的", "哪首诗", "这首诗")
    ):
        normalized_value = _content_key(value)
        title_candidates = sorted(
            (
                title
                for title in (
                    str(item.get("title") or "")
                    for item in culture.all_items("poem")
                )
                if title and _content_key(title) in normalized_value
            ),
            key=len,
            reverse=True,
        )
        if title_candidates:
            picked = _pick(
                "get_culture_content",
                {"kind": "poem", "title": title_candidates[0]},
                available,
                reason="poem_lookup",
            )
            if picked is not None:
                return picked
    idiom_meaning = re.fullmatch(
        r"(?:请问|查一下|告诉我)?(?P<idiom>[\u4e00-\u9fff]{4})(?:这个成语)?(?:是什么意思|什么意思|的意思是什么|怎么解释|啥意思)(?:呀|呢|啊|吗)?",
        value,
    )
    if idiom_meaning and known_culture_title("idiom", idiom_meaning.group("idiom")):
        picked = _pick(
            "get_culture_content",
            {"kind": "idiom", "title": idiom_meaning.group("idiom")},
            available,
            reason="idiom_meaning",
        )
        if picked is not None:
            return picked
    if re.fullmatch(
        r"(?:再)?(?:给我|帮我)?(?:讲|说|来)(?:一个|个)?成语故事(?:吧)?|"
        r"(?:我)?(?:要|想)?听(?:一个|个)?成语故事(?:吧)?",
        value,
    ):
        picked = _pick(
            "get_culture_content",
            {"kind": "idiom"},
            available,
            reason="idiom_story_random",
        )
        if picked is not None:
            return picked
    story_request = re.fullmatch(
        r"(?:再)?(?:给我|帮我)?(?:讲|说|来)(?:一个|个)?(.+?)(?:的)?故事(?:吧)?",
        value,
    )
    if story_request:
        candidate = story_request.group(1).strip().removesuffix("的")
        if known_culture_title("idiom", candidate):
            picked = _pick(
                "get_culture_content",
                {"kind": "idiom", "title": candidate},
                available,
                reason="idiom_lookup",
            )
            if picked is not None:
                return picked
        return RouteDecision(kind="chat", reason="creative_story")
    if re.fullmatch(
        r"(?:再)?(?:给我|帮我)?(?:讲|说|来)(?:一个|个)?故事(?:吧)?",
        value,
    ):
        return RouteDecision(kind="chat", reason="creative_story")
    if re.search(
        r"(?:编|续编|创作|写)(?:一个|个|一段|段)?.{0,24}故事",
        value,
    ):
        return RouteDecision(kind="chat", reason="creative_story")
    idiom_title_request = re.fullmatch(
        r"(?:再)?(?:给我|帮我)?(?:讲|说|来)(?:一个|个)?(.+?)(?:吧)?",
        value,
    )
    if idiom_title_request and known_culture_title("idiom", idiom_title_request.group(1)):
        picked = _pick(
            "get_culture_content",
            {"kind": "idiom", "title": idiom_title_request.group(1)},
            available,
            reason="idiom_lookup",
        )
        if picked is not None:
            return picked

    # 5. Air quality and life indices.
    if (
        (any(word in low for word in _AIR_WORDS) or _AIR_MASK_RE.search(value))
        and not any(w in value for w in ("如何", "怎么", "正确", "为什么"))
        and not _has_unknown_city(value)
    ):
        picked = _pick("get_air_quality", {"city": city} if city else {}, available)
        if picked is not None:
            return picked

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
            picked = _pick("get_life_index", args, available)
            if picked is not None:
                return picked

    # 6. Calendar: lunar, solar terms, holidays, datetime.
    if "农历" in value or "阴历" in value:
        iso = _iso_date(raw)
        if iso:
            picked = _pick("get_lunar_date", {"date": iso}, available)
            if picked is not None:
                return picked
        if any(word in value for word in ("今天", "现在", "明天", "昨天", "几号", "几月", "日期", "是几")):
            date = "明天" if "明天" in value else "昨天" if "昨天" in value else "今天"
            picked = _pick("get_lunar_date", {"date": date}, available)
            if picked is not None:
                return picked

    term_name = next((name for name in TERM_NAMES if name in value), None)
    if "节气" in value or (
        term_name
        and any(word in value for word in ("哪天", "什么时候", "几号", "日期", "今年", "明年", "去年"))
    ):
        args = {}
        if term_name:
            args["name"] = term_name
        year = _year(value, now)
        if year:
            args["year"] = year
        picked = _pick("get_solar_term", args, available)
        if picked is not None:
            return picked

    holiday_hit = any(
        word in value
        for word in ("放假", "节假日", "调休", "法定假日", "法定节假日", "休息几天")
    ) or (
        "假期" in value
        and any(word in value for word in ("还有", "什么时候", "几天", "安排", "吗", "放"))
    )
    if holiday_hit or (
        "上班" in value and any(word in value for word in ("吗", "要不要", "用不用"))
    ):
        args = {}
        iso = _iso_date(raw)
        if iso:
            args["date"] = iso
        elif "明天" in value and now is not None:
            args["date"] = (now.date() + dt.timedelta(days=1)).isoformat()
        elif "后天" in value and now is not None:
            args["date"] = (now.date() + dt.timedelta(days=2)).isoformat()
        elif "今天" in value and now is not None:
            args["date"] = now.date().isoformat()
        else:
            year = _year(value, now)
            if year:
                args["year"] = year
        picked = _pick("get_holiday", args, available)
        if picked is not None:
            return picked

    dt_hit = _parse_datetime_request(value, cities, available)
    if dt_hit is not None:
        return dt_hit

    # 7. Explicit weather questions (fallback when not already handled by _plan_weather_or_compound).
    if any(word in value for word in _WEATHER_WORDS) and _is_genuine_weather_request(raw, value, cities):
        if len(cities) >= 2:
            return RouteDecision(
                kind="model",
                reason="multi_city",
                candidate_tools=("get_weather",),
            )
        if _has_unknown_city(value):
            return RouteDecision(
                kind="model",
                reason="unknown_city",
                candidate_tools=("get_weather",),
            )
        days = 3 if "后天" in value else 2 if "明天" in value else 1
        args = {"days": days}
        if city:
            args["city"] = city
        picked = _pick("get_weather", args, available, reason="weather")
        if picked is not None:
            return picked

    # 8. Web search (preserve version numbers, dots, hyphens and spaces).
    if any(word in value for word in _SEARCH_WORDS) or re.match(
        r"^(?:帮我|请)?(?:查|搜)\s*\S+.*(?:资料|教程|文档|参数)", raw
    ):
        query = _search_query(raw)
        if query:
            picked = _pick("web_search", {"query": query}, available, reason="web_search")
            if picked is not None:
                return picked
            return RouteDecision(
                kind="blocked",
                reason="tool_disabled",
                reply="联网搜索当前已关闭或尚未配置，暂时查不到最新信息，我不能假装已经联网查询。",
                candidate_tools=("web_search",),
                context_source="tool_config",
            )
    return None


_RESUME_TARGETS = {
    "quiz": ("math_quiz", r"口算|做题|数学练习"),
    "poetry": ("poetry_recite", r"背诗|背古诗|飞花令|背"),
    "idiom": ("idiom_game", r"成语接龙|成语"),
    "english": ("english_roleplay", r"英语(?:点餐|练习)?|点餐"),
    "story": ("story_adventure", r"讲|讲故事|故事|冒险|故事冒险"),
    "riddle": ("riddle_game", r"猜谜语?|猜数字|猜"),
    "knowledge": ("knowledge_quiz", r"闯关|知识闯关|百科问答"),
}


def decide_route(
    text: str,
    available: set[str] | None = None,
    *,
    now: dt.datetime | None = None,
    context: dict | None = None,
    query_plan_enabled: bool = True,
) -> RouteDecision:
    """Task-first router returning a structured ``RouteDecision``."""
    raw = (text or "").strip()
    if not raw:
        return RouteDecision(kind="chat", reason="empty")
    value = normalize(raw)
    if not value:
        return RouteDecision(kind="chat", reason="empty")
    value = normalize_day_words(value)
    low = value.lower()
    ctx = context or {}
    cities = _find_cities(value)
    city = cities[0] if len(cities) == 1 else find_city(value)

    if re.search(
        r"成语接龙|猜成语|飞花令|英语点餐|背诗|猜谜|知识闯关|复习.*错题|错题复习|开始口算|故事冒险|"
        r"恐龙题|天文题|历史题|百科题|科学题|口算题|加法题|减法题|乘法题|除法题|四则运算",
        value,
    ) and (
        re.search(r"如果|假如|假设|怎么说|什么意思|怎么玩|别开始|不要|不想|不用|先别|别玩|不打算|翻译", value)
        or re.search(r'[“”「」『』"]', raw)
    ):
        return RouteDecision(kind="chat", reason="activity_not_requested")

    # Name the suspended activity before matching start phrases such as “成语接龙”.
    paused = {
        key for key in _RESUME_TARGETS
        if isinstance(ctx.get(key), dict) and ctx[key].get("paused")
    }
    for key in paused:
        name, target = _RESUME_TARGETS[key]
        if re.fullmatch(rf"(?:继续|恢复|回到|接着)(?:刚才的)?(?:{target}|刚才的)(?:吧)?", value):
            return _pick(name, {"action": "resume"}, available, reason=f"{key}_resume", context_source=key) or RouteDecision(
                kind="blocked", reason="resume_disabled", reply="这项活动暂时没有开启。"
            )
    if paused and any(ctx.get(k) for k in _RESUME_TARGETS if k not in paused):
        if re.fullmatch(r"(?:先|暂时)?(?:暂停|暂停一下|停一下|等一下)(?:吧)?", value):
            return RouteDecision(kind="clarify", reason="pause_slot_full", reply="已经有一项暂停的活动，请先恢复或结束它。")
        # Only the foreground activity may consume unqualified answers.
        ctx = {k: v for k, v in ctx.items() if k not in paused or k == "quiz"}

    # 1. Explicit commands and strict answers for active math quiz.
    quiz_ctx = ctx.get("quiz") if isinstance(ctx.get("quiz"), dict) else {}
    quiz_active = bool(quiz_ctx.get("active"))
    quiz_foreground = quiz_active and not (
        "quiz" in paused and any(ctx.get(k) for k in _RESUME_TARGETS if k != "quiz")
    )
    if quiz_foreground:
        quiz_hit = _route_quiz_turn(raw, value, available, quiz_ctx)
        if quiz_hit is not None:
            return quiz_hit

    # 2. Explicit commands and strict answers for active Phase-2 activities
    #    (NO catch-all answer here; interruptions fall through to step 4).
    activity_cmd = _route_active_activities(raw, value, available, ctx, allow_fallback=False)
    if activity_cmd is not None:
        return activity_cmd

    # 3. Practice & activity starts (encyclopedia classified before math count checks).
    practice_hit = parse_practice_request(raw, value, quiz_ctx, available)
    if practice_hit is not None:
        if (
            quiz_foreground and paused and practice_hit.tool_name != "math_quiz"
            and (practice_hit.arguments or {}).get("action") == "start"
        ):
            return RouteDecision(kind="clarify", reason="pause_slot_full", reply="请先结束当前口算，或恢复之前暂停的活动。")
        return practice_hit

    activity_start = _route_activity_starts(raw, value, available)
    if activity_start is not None:
        if (
            quiz_foreground and paused and activity_start.tool_name != "math_quiz"
            and (activity_start.arguments or {}).get("action") == "start"
        ):
            return RouteDecision(kind="clarify", reason="pause_slot_full", reply="请先结束当前口算，或恢复之前暂停的活动。")
        if activity_start.reason == "quiz_review_wrong" and quiz_active:
            return RouteDecision(
                kind="clarify", reason="quiz_restart_confirm",
                reply="复习错题会替换当前这局口算，确定要切换吗？",
                context_source="quiz", pending_tool="math_quiz",
                pending_arguments={"action": "review_wrong"}, candidate_tools=("math_quiz",),
            )
        return activity_start

    # 4. Pure read-only requests (time, weather, calc, unit conv, culture, calendar, search)
    #    run BEFORE any catch-all activity answer branch so interruptions preserve activity state.
    read_hit = _parse_read_request(
        raw,
        value,
        low,
        cities=cities,
        city=city,
        available=available,
        now=now,
        ctx=ctx,
        query_plan_enabled=query_plan_enabled,
    )
    if read_hit is not None:
        return read_hit

    # 5. Short follow-ups using fresh calc / weather context.
    calc_ctx = ctx.get("calc") if isinstance(ctx.get("calc"), dict) else {}
    if calc_ctx:
        followup = _route_calc_followup(raw, value, available, calc_ctx)
        if followup is not None:
            return followup

    weather_ctx = ctx.get("weather") if isinstance(ctx.get("weather"), dict) else {}
    if weather_ctx:
        followup = _route_weather_followup(value, available, weather_ctx)
        if followup is not None:
            return followup

    # 6. Catch-all active activity responses (only reached when no start/command/read matched).
    activity_fallback = _route_active_activities(raw, value, available, ctx, allow_fallback=True)
    if activity_fallback is not None:
        return activity_fallback

    # 7. Concise clarifications for incomplete / underspecified phrases.
    if re.fullmatch(r"(?:帮我|请)?查(?:一下|一查|查)?(?:吧|啊|呢)?", value):
        return RouteDecision(kind="clarify", reason="clarify_missing_query", reply="你想查什么呢？")
    if re.fullmatch(r"(?:今天|明天|后天)(?:怎么样|如何)(?:呀|呢|啊|吗)?", value):
        return RouteDecision(kind="clarify", reason="clarify_missing_topic", reply="你想问那天的天气，还是别的事呢？")
    if re.fullmatch(r"(?:这个字|那个字)(?:怎么读|读什么|(?:的)?拼音(?:是什么)?|是什么意思)(?:呀|呢|啊|吗)?", value):
        return RouteDecision(kind="clarify", reason="hanzi_missing_char", reply="你想问哪个字怎么读呢？")
    if re.fullmatch(r"(?:背|背诵)(?:一下|一首|诗)?(?:吧|啊|呢)?", value):
        return RouteDecision(kind="clarify", reason="poetry_missing_title", reply="你想背哪一首诗呢？")
    if re.fullmatch(r"(?:打开|开启|切到|切换到)(?:那个|这个)模式(?:吧)?", value):
        return RouteDecision(kind="clarify", reason="mode_missing_name", reply="你想打开哪个模式？比如安静、夜间、省电、学习或故事模式？")
    if re.fullmatch(r"(?:再来一个|再来一局|再来一次)(?:吧)?", value):
        return RouteDecision(kind="clarify", reason="clarify_missing_target", reply="你想再来一个什么？比如故事、古诗、成语还是口算题？")
    if re.fullmatch(r"(?:回到|继续)(?:刚才|上次)那个(?:吧)?", value):
        return RouteDecision(kind="clarify", reason="clarify_missing_target", reply="你想回到哪一项？目前没有正在暂停的活动。")

    # Keep the quiz intact. Free conversation cannot authorize a mutation.
    if quiz_ctx.get("active"):
        return RouteDecision(
            kind="chat",
            reason="quiz_active_unmatched",
        )

    return RouteDecision(kind="chat", reason="unmatched")


def route_tool(
    text: str,
    available: set[str] | None = None,
    *,
    now: dt.datetime | None = None,
    context: dict | None = None,
) -> tuple[str, dict] | None:
    """Return ``(tool_name, arguments)`` for a high-confidence direct call."""
    decision = decide_route(text, available=available, now=now, context=context)
    if decision.kind == "direct" and decision.tool_name is not None:
        return decision.tool_name, dict(decision.arguments or {})
    return None
