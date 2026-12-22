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
import re
from dataclasses import dataclass

from ..knowledge.city_tz import _CITY_TIMEZONES, find_city
from ..knowledge.math_quiz import parse_answer as parse_quiz_answer
from ..knowledge.solar_terms import TERM_NAMES
from .intent import normalize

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
    "要带",
    "需要带",
    "查",
    "看看",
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
        # Strip trailing temporal/question filler attached to a prefix like "北京今天" -> "北京".
        trimmed = re.sub(r"(?:今天|明天|后天|现在|最近|这周|周末)$", "", prefix)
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


def _expression(text: str) -> str | None:
    """Turn spoken or written arithmetic into a safe calculator expression.

    Distinguishes percentages, relative percentage increases/decreases, and
    explicit modulo requests before replacing Chinese numerals.
    """
    raw = (text or "").strip()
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
    if re.search(r"[A-Za-z]", value) and not re.search(r"\b(?:sqrt|sin|cos|tan|log)\b", value):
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
            value = value.replace(filler, "")
    # Protect percentage tokens before replacing words like '除' or '的'.
    value = _convert_percentages(value)
    for word, symbol in _CALC_SYMBOLS:
        value = value.replace(word, symbol)
    value = _CN_NUMBER_RE.sub(
        lambda match: str(_chinese_number(match.group())), value
    )
    value = value.removesuffix("=")

    if not value or any(char not in "0123456789+-*/()." for char in value):
        return None
    if not any(op in value for op in "+-*/"):
        return None
    if len(re.findall(r"[0-9]+", value)) < 2:
        return None
    # Require either a question word, percent expression, or a clean full arithmetic expression.
    if not question and not has_percent:
        if not re.fullmatch(r"[0-9().+\-*/]+", value):
            return None
        # Bare single-operator or multi-operator numeric expressions only.
        if not re.search(r"\d(?:\.\d+)?[+\-*/]|\)[+\-*/]|[+\-*/]\(", value):
            return None
    return value


def _search_query(raw: str) -> str | None:
    """Strip polite prefixes/suffixes while preserving dots, hyphens and spaces."""
    value = (raw or "").strip()
    value = _QUERY_LEAD_RE.sub("", value).strip()
    value = _QUERY_TAIL_RE.sub("", value).strip()
    if not value or value in _SEARCH_WORDS:
        return None
    return value[:128]


def _route_quiz_turn(
    raw: str,
    value: str,
    available: set[str] | None,
    quiz: dict,
) -> RouteDecision | None:
    """Handle utterances while a math_quiz session is active."""
    if not quiz.get("active"):
        return None
    # Exit / stop game.
    if re.fullmatch(
        r"(?:结束游戏|停止游戏|退出游戏|不做题了|不做了|不玩了|结束口算|退出口算|停止口算)(?:吧|啦)?",
        value,
    ):
        return _pick("math_quiz", {"action": "stop"}, available, reason="quiz_stop", context_source="quiz")
    # Next / skip question.
    if re.fullmatch(r"(?:下一题|换一题|换题|跳过|跳过这题|来下一题)(?:吧)?", value):
        return _pick("math_quiz", {"action": "next"}, available, reason="quiz_next", context_source="quiz")
    # Hint without counting a wrong attempt.
    if re.search(r"(?:给个提示|给我提示|提示一下|有什么提示|给点提示|提示我|提示)", value) and not re.search(
        r"别提示|不要提示", value
    ):
        return _pick("math_quiz", {"action": "hint"}, available, reason="quiz_hint", context_source="quiz")
    # Resume / check current question.
    if re.fullmatch(r"(?:继续口算|继续做题|继续游戏|回到口算|刚才那题|题目是什么|第几题了?)(?:吧)?", value):
        return _pick("math_quiz", {"action": "status"}, available, reason="quiz_status", context_source="quiz")
    # Topic switch: ask before discarding current progress.
    topic_switch = re.fullmatch(
        r"(?:换成|改成|换个|换成做|改成做)(加法|减法|乘法|除法|混合)(?:题|练习)?(?:吧)?",
        value,
    )
    if topic_switch:
        return RouteDecision(
            kind="clarify",
            reason="quiz_topic_switch",
            reply=f"重新开始{topic_switch.group(1)}练习会清掉当前成绩，要现在重新开始吗？",
            context_source="quiz",
        )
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


def decide_route(
    text: str,
    available: set[str] | None = None,
    *,
    now: dt.datetime | None = None,
    context: dict | None = None,
) -> RouteDecision:
    """Task-first router returning a structured ``RouteDecision``."""
    raw = (text or "").strip()
    if not raw:
        return RouteDecision(kind="chat", reason="empty")
    value = normalize(raw)
    if not value:
        return RouteDecision(kind="chat", reason="empty")
    low = value.lower()
    ctx = context or {}
    cities = _find_cities(value)
    city = cities[0] if len(cities) == 1 else find_city(value)

    # 1. Compound request detection (e.g. "查北京明天的天气，再算一下5加6").
    has_weather_part = any(w in value for w in _WEATHER_WORDS) and not any(w in value for w in _WEATHER_NEGATIVE)
    has_calc_part = bool(
        re.search(r"(?:算一下|算一算|计算|\d+\s*[加减乘除+\-*/]\s*\d+)", raw)
    )
    if has_weather_part and has_calc_part:
        return RouteDecision(
            kind="model",
            reason="compound_request",
            candidate_tools=("get_weather", "calculate"),
        )

    # 2. Explicit quiz start (works even with no active game).
    if re.fullmatch(
        r"(?:我要|我想|来|陪我)?(?:玩|做|开始)(?:一下|几道)?(?:数学)?(?:口算|计算)(?:游戏|练习|题)?(?:吧)?",
        value,
    ):
        picked = _pick("math_quiz", {"action": "start"}, available, reason="quiz_start")
        if picked is not None:
            return picked

    # 3. Active math quiz: handle stop/next/hint/status/topic/answer first,
    #    unless the user clearly asked an unrelated tool task (time/weather).
    quiz_ctx = ctx.get("quiz") if isinstance(ctx.get("quiz"), dict) else {}
    if quiz_ctx.get("active"):
        quiz_hit = _route_quiz_turn(raw, value, available, quiz_ctx)
        if quiz_hit is not None:
            return quiz_hit

    # 4. Temperature unit conversion before weather ("3 摄氏度等于华氏几度").
    temp_conv = _TEMP_CONVERT_RE.search(raw.replace(" ", ""))
    if temp_conv:
        from_u = _UNIT_ALIASES.get(temp_conv.group("from"), temp_conv.group("from"))
        to_u = _UNIT_ALIASES.get(temp_conv.group("to"), temp_conv.group("to"))
        picked = _pick(
            "calculate",
            {
                "value": float(temp_conv.group("value")),
                "from_unit": from_u,
                "to_unit": to_u,
            },
            available,
            reason="unit_conversion",
        )
        if picked is not None:
            return picked

    # 5. Geometry questions ("三角形的内角和是几度") must never trigger weather.
    if "几度" in value or "多少度" in value:
        if _GEOMETRY_RE.search(value):
            return RouteDecision(kind="chat", reason="geometry_question")

    # 6. Local culture / bedtime stories (distinguished from creative stories).
    if re.fullmatch(r"(?:给我|帮我)?(?:讲|说|来)(?:个|一个)?睡前故事(?:吧)?|(?:我)?(?:要|想)?听(?:个|一个)?睡前故事(?:吧)?", value):
        picked = _pick("get_culture_content", {"kind": "story"}, available, reason="bedtime_story")
        if picked is not None:
            return picked
    poem_match = re.fullmatch(r"(?:给我)?(?:背|念|读|朗诵|查)(?:一首|首)?([\u4e00-\u9fff]{2,8})(?:吧)?", value)
    if poem_match and poem_match.group(1) not in {"古诗", "唐诗", "诗歌", "诗词", "成语", "故事", "睡前故事", "笑话"}:
        title = poem_match.group(1)
        picked = _pick("get_culture_content", {"kind": "poem", "title": title}, available, reason="poem_lookup")
        if picked is not None:
            return picked
    idiom_match = re.fullmatch(r"(?:给我)?讲(?:一个|个)?([\u4e00-\u9fff]{4})(?:的)?(?:成语)?(?:故事)?(?:吧)?", value)
    if idiom_match and idiom_match.group(1) not in {"睡前故事", "有趣故事", "童话故事", "小熊故事", "恐龙故事"}:
        picked = _pick("get_culture_content", {"kind": "idiom", "title": idiom_match.group(1)}, available, reason="idiom_lookup")
        if picked is not None:
            return picked

    # 7. Arithmetic follow-ups ("再加四", "再加百分之十") when recent calc exists.
    calc_ctx = ctx.get("calc") if isinstance(ctx.get("calc"), dict) else {}
    if calc_ctx:
        followup = _route_calc_followup(raw, value, available, calc_ctx)
        if followup is not None:
            return followup

    # 8. Weather warnings, air quality, life indices.
    if (
        any(word in value for word in ("预警", "警报"))
        and any(word in value for word in ("今天", "现在", "明天", "有没有", "有", "吗", "呢", "生效", "发布"))
        and not _has_unknown_city(value)
    ):
        picked = _pick("get_weather_warning", {"city": city} if city else {}, available)
        if picked is not None:
            return picked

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

    # 9. Calendar: lunar, solar terms, holidays, datetime.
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

    if _DATETIME_RE.search(value):
        picked = _pick("get_current_datetime", {"city": city} if city else {}, available)
        if picked is not None:
            return picked

    # 10. Calculator (must run before web_search so "查一下 1.5 加 2.5 是多少"
    #     calculates locally instead of searching).
    ambig = _detect_ambiguous_cn_number(raw)
    if ambig and any(op in raw for op in ("加", "减", "乘", "除", "+", "-", "*", "/")):
        return RouteDecision(
            kind="clarify",
            reason="ambiguous_number",
            reply=f"你说的“{ambig}”不太明确，是指整十还是中间带零的数呢？请再说完整一点。",
        )
    expression = _expression(raw)
    if expression:
        picked = _pick("calculate", {"expression": expression}, available, reason="calculate")
        if picked is not None:
            return picked

    # 11. Weather follow-ups and explicit weather questions.
    weather_ctx = ctx.get("weather") if isinstance(ctx.get("weather"), dict) else {}
    if weather_ctx:
        followup = _route_weather_followup(value, available, weather_ctx)
        if followup is not None:
            return followup

    if any(word in value for word in _WEATHER_WORDS):
        if any(word in value for word in _WEATHER_NEGATIVE):
            return RouteDecision(kind="chat", reason="weather_negative")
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
        if city or any(word in value for word in _WEATHER_QUESTION):
            days = 3 if "后天" in value else 2 if "明天" in value else 1
            args = {"days": days}
            if city:
                args["city"] = city
            picked = _pick("get_weather", args, available, reason="weather")
            if picked is not None:
                return picked

    # 12. Web search (preserve version numbers, dots, hyphens and spaces).
    if any(word in value for word in _SEARCH_WORDS) or re.match(
        r"^(?:帮我|请)?(?:查|搜)\s*\S+.*(?:资料|教程|文档|参数)", raw
    ):
        query = _search_query(raw)
        if query:
            picked = _pick("web_search", {"query": query}, available, reason="web_search")
            if picked is not None:
                return picked

    # If a quiz is active and this turn was unmatched, keep math_quiz available.
    if quiz_ctx.get("active"):
        return RouteDecision(
            kind="model",
            reason="quiz_active_unmatched",
            candidate_tools=("math_quiz",),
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
