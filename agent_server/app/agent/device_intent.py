"""Deterministic Chinese voice-control intent parser (P0).

中文说明：只解析最终 ASR 整句，规则直达、不经过大模型。输出结构化候选
（execute / clarify / unsupported / deny / chat），服务端仍会做权限、能力和
参数白名单复核后才下发设备命令。本模块不访问设备，也不做硬件 I/O。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from ..core.runtime_settings import VOICES

INHERIT_WINDOW_S = 15.0

_DIGITS = {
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
_UNITS = {"十": 10, "百": 100, "千": 1000}

_PUNCT_RE = re.compile(
    r"[\s\u3000，。！？、,!?;；:：\"'“”‘’（）()【】\[\]…~～_]+"
)
_FULLWIDTH = {ord("０") + i: ord("0") + i for i in range(10)}
_FULLWIDTH.update(
    {
        ord("％"): ord("%"),
        ord("．"): ord("."),
        ord("－"): ord("-"),
        ord("−"): ord("-"),
        ord("–"): ord("-"),
        ord("＋"): ord("+"),
    }
)

# 数词片段：可选负号/“负” + 阿拉伯数字（可带小数，用于识别并拒绝）或中文数词。
_CN_NUM_CORE = r"[零〇一二两三四五六七八九十百千]+"
_NUM_TOKEN = rf"(?:[-负]?(?:[0-9]+(?:\.[0-9]+)?|{_CN_NUM_CORE}))"
_PERCENT_CN_RE = re.compile(rf"百分之({_NUM_TOKEN})")
_PERCENT_SUFFIX_RE = re.compile(rf"({_NUM_TOKEN})(?:%|成)")
_PERCENT_CHENG_RE = re.compile(rf"({_NUM_TOKEN})成")
_ALL_NUM_RE = re.compile(_NUM_TOKEN)
_AMBIGUOUS_CN_RE = re.compile(r"[一二两三四五六七八九][百千][一二两三四五六七八九]$")
_VOICE_NAME_SET = {item["name"] for item in VOICES} | {item["id"] for item in VOICES}
_LED_COLOR_MAP = {
    "红": "red", "红色": "red",
    "橙": "orange", "橙色": "orange",
    "黄": "yellow", "黄色": "yellow",
    "绿": "green", "绿色": "green",
    "青": "cyan", "青色": "cyan",
    "蓝": "blue", "蓝色": "blue",
    "紫": "purple", "紫色": "purple",
    "粉": "pink", "粉色": "pink",
    "白": "white", "白色": "white",
    "暖": "warm", "暖色": "warm", "暖光": "warm",
}


@dataclass(slots=True)
class IntentDecision:
    decision: str = "chat"  # execute | clarify | unsupported | deny | chat
    action: str = ""
    params: dict = field(default_factory=dict)
    reply: str = ""
    target: str = ""  # volume / brightness / speech_rate / voice
    scope: str = ""  # preference / session / scene / boot; empty = policy default
    persist: bool | None = None
    server_only: bool = False


def _strip_non_numeric_punct(text: str) -> str:
    """Strip sentence punctuation while preserving decimal dots and numeric signs."""
    value = (text or "").translate(_FULLWIDTH)
    value = _PUNCT_RE.sub("", value)
    # Remove dots that are NOT between digits (e.g. sentence-ending periods).
    value = re.sub(r"(?<!\d)\.(?!\d)", "", value)
    # Remove standalone trailing/leading dots adjacent to only one digit.
    value = re.sub(r"(?<!\d)\.(?=\d)", "", value)
    value = re.sub(r"(?<=\d)\.(?!\d)", "", value)
    # Keep '-' only when directly before a number (e.g. "-5", "调到-5").
    # Strip '-' elsewhere (e.g. "Wi-Fi").
    value = re.sub(r"-(?!\d|[零〇一二两三四五六七八九十百千])", "", value)
    return value


def normalize(text: str) -> str:
    """Normalize full-width digits and punctuation for deterministic matching."""
    value = _strip_non_numeric_punct(text)
    # Wake-name aliases are only ignored when they explicitly address the device.
    for prefix in ("小艾", "小爱", "你好小艾", "你好小爱"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    for prefix in ("请帮我", "请", "帮我", "麻烦", "麻烦你"):
        if value.startswith(prefix) and len(value) > len(prefix):
            value = value[len(prefix) :]
            break
    value = value.replace("点儿", "点")
    # “声音再大点” is an explicit adjustment, not the bare inheritance form.
    if any(word in value for word in ("音量", "声音", "喇叭", "屏幕", "亮度")):
        value = value.replace("再大", "大").replace("再小", "小").replace("再调", "调")
    return value


def parse_cn_number(token: str) -> float | None:
    """Parse an Arabic or Chinese integer/ordinal-like token.

    Returns ``None`` for malformed, ambiguous colloquial omissions (e.g. 一百二)
    or unsupported decimal Chinese tokens.
    """
    token = (token or "").strip().translate(_FULLWIDTH)
    if not token:
        return None
    negative = False
    if token.startswith(("-", "负")):
        negative = True
        token = token[1:]
        if not token:
            return None
    if any(ch.isdigit() for ch in token):
        try:
            num = float(token)
        except ValueError:
            return None
        return -num if negative else num
    if "点" in token:
        return None
    # "一百二" could mean 120 or 102; reject here so callers clarify instead of
    # silently returning 102.
    if _AMBIGUOUS_CN_RE.fullmatch(token):
        return None
    # Bare unit such as "百" (in "百分之百") or "十" means 100 / 10, never 0.
    if token == "十":
        return -10.0 if negative else 10.0
    if token == "百":
        return -100.0 if negative else 100.0
    if token == "千":
        return -1000.0 if negative else 1000.0
    total = 0
    current = 0
    seen = False
    for ch in token:
        if ch in _DIGITS:
            current = _DIGITS[ch]
            seen = True
        elif ch in _UNITS:
            unit = _UNITS[ch]
            if current == 0:
                if unit == 10 and not seen:
                    current = 1
                elif not seen:
                    current = 1
                else:
                    return None
            total += current * unit
            current = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    result = float(total + current)
    return -result if negative else result


def parse_control_number(token: str) -> tuple[str, int | None]:
    """Classify a numeric token for device control.

    Returns one of ``("ok", int)``, ``("missing", None)``,
    ``("ambiguous", None)``, or ``("invalid", None)``.
    """
    raw = (token or "").strip().translate(_FULLWIDTH)
    if not raw:
        return "missing", None
    if _AMBIGUOUS_CN_RE.fullmatch(raw.lstrip("-负")):
        return "ambiguous", None
    if raw.startswith(("-", "负")):
        return "invalid", None
    if "." in raw:
        return "invalid", None
    parsed = parse_cn_number(raw)
    value = _int_value(parsed)
    if value is None:
        return "invalid", None
    return "ok", value


def _int_value(value: float | None) -> int | None:
    if value is None:
        return None
    if value != int(value):
        return None
    return int(value)


def _extract_values(norm: str) -> list[int | None]:
    """Extract percent/point values in order; ``None`` marks an invalid token."""
    values: list[int | None] = []
    consumed: list[tuple[int, int]] = []
    for match in _PERCENT_CN_RE.finditer(norm):
        values.append(_int_value(parse_cn_number(match.group(1))))
        consumed.append(match.span())
    for match in _PERCENT_SUFFIX_RE.finditer(norm):
        start, end = match.span()
        if any(start < c_end and end > c_start for c_start, c_end in consumed):
            continue
        token = match.group(1)
        value = _int_value(parse_cn_number(token))
        if value is not None and norm[end - 1] == "成":
            value *= 10
        values.append(value)
        consumed.append((start, end))
    for match in _ALL_NUM_RE.finditer(norm):
        start, end = match.span()
        if any(start >= c_start and end <= c_end for c_start, c_end in consumed):
            continue
        if any(norm[max(0, start - 1) : start] in {"百分之"} for _ in [0]):
            continue
        values.append(_int_value(parse_cn_number(match.group(0))))
    return values


def _first_number(norm: str) -> int | None:
    for match in _ALL_NUM_RE.finditer(norm):
        return _int_value(parse_cn_number(match.group(0)))
    return None


def _duration_seconds(norm: str) -> int | None:
    """Parse ``30秒`` / ``半分钟`` / ``十分钟`` / ``一小时`` at the start area."""
    half = re.search(r"(半)(?:分钟|分)", norm)
    if half:
        return 30
    match = re.search(rf"({_NUM_TOKEN})(?:秒钟|秒|分钟|分|小时|钟头)", norm)
    if not match:
        return None
    value = parse_cn_number(match.group(1))
    if value is None or value <= 0:
        return None
    suffix = norm[match.end() - 2 : match.end()]
    if "小时" in norm[match.start() : match.end()] or "钟头" in norm[match.start() : match.end()]:
        seconds = value * 3600
    elif "分" in norm[match.start() : match.end()]:
        seconds = value * 60
    else:
        seconds = value
    if seconds != int(seconds):
        return None
    return int(seconds)


def _is_incomplete_set(norm: str) -> bool:
    return bool(re.search(r"(调到|调成|设为|设置为|改成|改为)$", norm))


def _capability_question(norm: str) -> str | None:
    """Capability questions do not execute an action."""
    if not re.search(r"(吗|么)$", norm):
        return None
    if re.search(r"(大一点|小一点|大点|小点|调高|调低|调到|调成|设为|打开|关闭|关掉|静音|恢复|换|慢点|快点|亮一点|暗一点)", norm):
        return None
    if re.search(r"(能|可以|会|支持).*(调音量|调节音量|调亮度|关屏|控制|变小声|变大声)", norm):
        return "可以，支持语音控制的设备能够调节音量和屏幕，不过具体功能要看这台设备是否支持。"
    return None


def _inherit(
    norm: str,
    *,
    last_target: str,
    last_target_at: float,
    now: float,
) -> IntentDecision | None:
    """Resolve bare "再小一点" using the recent unique successful target."""
    match = re.fullmatch(r"再?(?:把)?它?(大|小|高|低|亮|暗|快|慢)(?:一)?(?:点|些)", norm)
    if not match:
        return None
    direction = match.group(1)
    fresh = bool(last_target) and (
        now <= 0 or last_target_at <= 0 or now - last_target_at <= INHERIT_WINDOW_S
    )
    if not fresh:
        return IntentDecision(
            decision="clarify",
            reply="要调音量、屏幕亮度，还是说话语速呢？",
        )
    if direction in {"大", "高", "小", "低"}:
        if last_target != "volume":
            return IntentDecision(decision="clarify", reply="你想调音量还是屏幕亮度？")
        delta = 10 if direction in {"大", "高"} else -10
        return IntentDecision(
            decision="execute",
            action="adjust_volume",
            params={"delta": delta},
            target="volume",
        )
    if direction in {"亮", "暗"}:
        if last_target != "brightness":
            return IntentDecision(decision="clarify", reply="你想调音量还是屏幕亮度？")
        delta = 10 if direction == "亮" else -10
        return IntentDecision(
            decision="execute",
            action="adjust_brightness",
            params={"delta": delta},
            target="brightness",
        )
    if last_target == "speech_rate":
        delta = 50 if direction == "快" else -50
        return IntentDecision(
            decision="execute",
            action="change_speech_rate",
            params={"delta": delta},
            target="speech_rate",
            server_only=True,
        )
    return IntentDecision(decision="clarify", reply="你想调节音量、屏幕亮度，还是语速？")


def _resolve_absolute_percent(
    token: str | None,
    *,
    is_cheng: bool = False,
    is_half: bool = False,
    label: str,
) -> tuple[str, int | None, str]:
    """Parse a captured numeric fragment for volume/brightness absolute set."""
    if is_half:
        return "ok", 50, ""
    status, value = parse_control_number(token or "")
    if status == "missing":
        return "clarify", None, f"{label}想调到多少？"
    if status == "ambiguous":
        return "clarify", None, f"这个数值不太明确，请说完整的数值，例如一百二十或一百零二。"
    if status != "ok" or value is None:
        return "clarify", None, f"{label}可以设为零到一百的整数，你想设多少？"
    if is_cheng:
        value *= 10
    if value < 0 or value > 100:
        return "clarify", None, f"{label}可以设为零到一百，你想设多少？"
    return "ok", value, ""


def _delta_from_verb(norm: str, target: str, *, allow_shortcuts: bool = False) -> int | None:
    """Only match a complete adjustment command, never the 加四 inside 二加四."""
    match = re.fullmatch(
        rf"(?:帮我|给我)?(?:(?:把|将)?(?P<target>{target}))?再?"
        r"(?:(?P<up>调高|调大|提高|增加|加大|加|升)|(?P<down>调低|调小|降低|减少|减小|减|降))"
        rf"(?P<percent>百分之)?(?P<number>{_NUM_TOKEN})(?P<unit>%|个点|个?百分点)?(?:吧)?",
        norm,
    )
    if not match:
        return None
    if not match["target"]:
        if not allow_shortcuts:
            return None
        # “加四 / 再减二”可能是口算追问。省略目标时需要调节动词或明确的单位。
        verb = match["up"] or match["down"]
        if verb in {"加", "减"} and not (match["percent"] or match["unit"]):
            return None
    status, value = parse_control_number(match["number"])
    if status != "ok" or value is None:
        return None
    return value if match["up"] else -value


def _match_bare_control_verb(norm: str) -> tuple[bool, int | None] | None:
    """Match target-less control verbs like ``调高十`` / ``降二十`` / ``增加百分之十``."""
    match = re.fullmatch(
        r"(?:帮我|给我)?再?"
        r"(?:(?P<up>调高|调大|提高|增加|加大|升)|(?P<down>调低|调小|降低|减少|减小|降))"
        rf"(?P<percent>百分之)?(?P<number>{_NUM_TOKEN})(?P<unit>%|个点|个?百分点)?(?:吧)?",
        norm,
    )
    if not match:
        return None
    verb = match["up"] or match["down"]
    is_device_verb = verb in {"调高", "调大", "提高", "加大", "调低", "调小", "降低", "减小", "升", "降"}
    status, value = parse_control_number(match["number"])
    if status != "ok" or value is None:
        return is_device_verb, None
    return is_device_verb, value if match["up"] else -value


def _is_fresh_target(last_target: str, last_target_at: float, now: float) -> bool:
    return bool(last_target) and (
        last_target_at > 0 and now - last_target_at <= INHERIT_WINDOW_S
    )


def _looks_like_battery_query(norm: str) -> bool:
    return bool(
        re.fullmatch(
            r"(?:"
            r"(?:现在|当前|目前|设备|本机|你的|你)?(?:的)?(?:电池)?(?:电量|剩余电量)"
            r"(?:还)?(?:是)?(?:剩|剩余|有)?(?:多少|几)?(?:怎么样|如何)?(?:了)?"
            r"|(?:现在|当前|目前|设备|本机|你的|你)?(?:的)?(?:电池)?(?:还)?(?:剩|剩余|有)"
            r"(?:多少|几)(?:的)?(?:电|电量)(?:了)?"
            r"|(?:看看|看一下|查一下|查查|查下|读一下|读取|报一下|报报|查看|查询)"
            r"(?:现在|当前)?(?:的)?(?:电池)?(?:电量|还剩多少电|还有多少电|剩余电量|多少电)"
            r"|(?:读|读取|查看|看|查|报|播报)(?:一下)?(?:现在|当前)?(?:的)?(?:电池)?"
            r"(?:电量|多少电|剩余电量)"
            r"|(?:支持|会)(?:读取|读|查看|看|查询)?(?:电池)?(?:电量|多少电|剩余电量)(?:查询|查看)?"
            r"|(?:电池)?(?:还)?(?:有电|有没有电)"
            r"|(?:还)?(?:剩|有)百分之(?:多少|几)(?:的)?电(?:量)?"
            r")",
            norm,
        )
    )


def detect_device_intent(
    text: str,
    *,
    last_target: str = "",
    last_target_at: float = 0.0,
    now: float | None = None,
) -> IntentDecision:
    """Parse one final ASR transcript into a deterministic control decision."""
    current = time.monotonic() if now is None else now
    raw = (text or "").strip()
    norm = normalize(raw)
    if not norm:
        return IntentDecision()

    # Explicit story-mode scene phrases only. "讲个睡前故事" is content, not a
    # mode switch; combined mode+story requests clarify so we never half-apply.
    if re.fullmatch(r"(?:退出|关闭|取消|结束)(?:睡前)?故事模式", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "normal"}, target="scene"
        )
    if re.search(r"(?:开启|打开|开始|进入)(?:睡前)?故事模式", norm) and re.search(
        r"(?:讲|说|来|听)(?:个|一个)?(?:睡前)?故事", norm
    ):
        return IntentDecision(
            decision="clarify",
            reply="你想先开启故事模式，还是直接听一个睡前故事？",
        )
    if re.fullmatch(
        r"(?:开启|打开|开始|进入)(?:睡前)?故事模式|(?:睡前)?故事模式",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "story"}, target="scene"
        )

    # Quotes / translation / explanations / stories / hypothetical questions are ordinary chat.
    if any(word in norm for word in ("翻译", "英语", "英文", "怎么说", "讲故事", "故事")):
        return IntentDecision()
    if any(quote in raw for quote in ("“", "”", "‘", "’", '"', "'", "「", "」", "『", "』")):
        return IntentDecision()
    if any(
        word in norm
        for word in (
            "为什么", "如果", "要是", "假如", "会怎样", "怎么办",
            "啥意思", "什么意思", "解释", "什么叫", "什么是", "合适吗", "合适不",
            "好不好", "行不行", "对不对", "算不算", "是不是", "推荐", "建议",
        )
    ):
        return IntentDecision()
    # Questions about time/date/weather are chat, not page switches.
    if re.fullmatch(r"(现在几点|几点了|今天几号|今天星期几|今天周几|今天天气.*|明天天气.*|天气怎么样.*)", norm):
        return IntentDecision()

    # Secrets must never be read aloud.
    if re.search(r"(密码|令牌|密钥|token)", norm, re.IGNORECASE) and re.search(
        r"(念|读|说|告诉|是什么|多少)", norm
    ):
        return IntentDecision(decision="deny", reply="这个我不能读出来，请到设备管理页查看。")

    # Status queries (network / system / summary) before stripping question
    # particles; these are not capability questions.
    if re.fullmatch(r"(现在)?(网络|信号)(好吗|好不好|怎么样|正常吗)|网络好(吗)?|网络可以吗|wifi信号好吗", norm, re.IGNORECASE):
        return IntentDecision(decision="execute", action="get_status", params={"section": "network"})
    if re.fullmatch(r"(固件|系统)(是什么|什么)?版本|固件版本|运行多久了?|运行多长时间了?|开机多久了?", norm):
        return IntentDecision(decision="execute", action="get_status", params={"section": "system"})
    if re.fullmatch(r"设备(有没有问题|正常吗|状态怎么样)|设备有没有故障|自检结果怎么样", norm):
        return IntentDecision(decision="execute", action="get_status", params={"section": "summary"})
    if re.fullmatch(r"你能连上服务器吗|服务器连接正常吗|连服务器正常吗", norm):
        return IntentDecision(decision="execute", action="get_status", params={"section": "summary"})
    if re.fullmatch(r"(连的是哪个|连接的哪个|你连的)(wi-?fi|网络)|(你的)?ip(地址)?(是)?(多少|是什么)", norm, re.IGNORECASE):
        return IntentDecision(decision="execute", action="show_page", params={"page": "device"})
    if re.fullmatch(r"网络延迟多少|延迟多少|测一下网络|网络测速", norm):
        return IntentDecision(decision="unsupported", reply="暂时没有独立的网络测速数据。")

    # Repeat the last spoken reply without re-executing the previous action.
    if re.fullmatch(
        r"(?:刚才)?(?:没有听清|没有听清楚|没听清|没听清楚|没听见)?(?:你)?(?:再说一遍|再说一次|重复一遍|重复一下|再讲一遍)|"
        r"(?:刚才|你刚才)(?:说|说了|讲|讲了)(?:什么|啥)(?:了)?|"
        r"再说一遍|重复一遍",
        norm,
    ):
        return IntentDecision(
            decision="execute",
            action="repeat_last_reply",
            params={},
            target="",
            server_only=True,
        )

    # Capability-only questions.
    cap = _capability_question(norm)
    if cap:
        return IntentDecision(decision="clarify", reply=cap)
    # Polite request wrappers are not part of the command itself.
    norm = re.sub(r"^(你能|你可以|能不能|可不可以|可以|能)", "", norm)
    norm = re.sub(r"(好吗|可以吗|吗|么|嘛|呢)$", "", norm)
    if norm.startswith(("暂时", "这次", "本次", "一会儿")):
        norm = re.sub(r"^(暂时|这次|本次|一会儿)", "", norm)
    session_scope = bool(re.search(r"(暂时|这次|本次|一会儿)", raw))

    # Battery level queries are local status reads; never estimate a value
    # in the model when the board cannot sample its own battery.
    if _looks_like_battery_query(norm):
        return IntentDecision(
            decision="execute", action="get_status", params={"section": "battery"}
        )

    # Exact ambiguous phrases.
    if re.fullmatch(r"(?:把|将)?(?:音量|声音|喇叭)(?:调到|调成)?减半(?:吧)?", norm):
        return IntentDecision(decision="clarify", reply="首版还不支持把音量减半，请说具体调到多少。")
    if re.fullmatch(
        r"(?:把|将)?(?:音量|声音|喇叭|屏幕亮度|亮度|屏幕)(?:调|调节|调整|改)(?:一下|下)(?:吧|呀|啊)?|"
        r"(?:调|调节|调整)(?:一下|下)(?:音量|声音|喇叭|屏幕亮度|亮度|屏幕)(?:吧|呀|啊)?",
        norm,
    ):
        return IntentDecision(decision="clarify", reply="你想调大一点、调小一点，还是调到具体多少呢？")
    if norm in {"关掉它", "关了它", "恢复默认", "默认", "调一下", "弄一下"}:
        return IntentDecision(decision="clarify", reply="你要调音量还是屏幕亮度？")

    # Negation. Handle "不要再自动关屏" as a real preference first; plain
    # device negations return deny, while ordinary negations ("别告诉我答案")
    # stay chat.
    if re.search(r"(不要|别|不用)(再|在)?自动(关屏|息屏|关闭屏幕)", norm):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"off_s": 0},
            target="brightness",
        )
    if re.search(r"(不要|别|不用)(再|在)?自动(调暗|变暗)", norm):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"dim_s": 0},
            target="brightness",
        )
    if re.search(
        r"(?:别|不要|不用)(?:再|先|帮我|给我)?(?:把|将)?"
        r"(?:音量|声音|喇叭|亮度|屏幕|小灯|彩灯|灯光|灯|对话|字幕|语速|音色|"
        r"静音|关屏|息屏|关灯|开灯|调(?:大|小|高|低|亮|暗|快|慢|到|成)?|"
        r"改(?:成|为|到)?|设(?:成|为|到)?|换(?:成|为)?|关(?:掉|闭)?|开(?:启)?|"
        r"结束(?:对话|聊天)?|退出(?:对话)?|动)",
        norm,
    ):
        return IntentDecision(decision="deny", reply="好的，不操作。")

    # One-operation-at-a-time for clearly compound sentences. "灯亮度" belongs
    # to the LED itself and must not be mistaken for a mixed screen request.
    if ("灯" in norm and any(k in norm for k in ("音量", "声音", "屏幕"))) or (
        "再把" in norm and any(k in norm for k in ("灯", "音量", "声音", "亮度"))
    ) or (
        any(k in norm for k in ("音量", "声音", "喇叭"))
        and any(k in norm for k in ("亮度", "屏幕"))
        and any(sep in norm for sep in ("并", "同时", "而且", "然后", "顺便", "以及", "还有"))
    ):
        return IntentDecision(decision="clarify", reply="请一次只说一个操作。")

    # LED / RGB light control (feature-gated by the device capability set).
    if re.fullmatch(
        r"(?:关灯|关掉小灯|关闭小灯|关掉彩灯|关闭彩灯|关掉灯|关闭灯|把灯关掉|把彩灯关掉|把灯关了|灯关掉|小灯关掉)(?:吧)?",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "off"}, target="led"
        )
    if re.fullmatch(r"(?:打开|开启)?(?:小夜灯|夜灯)(?:模式)?|开启小夜灯模式", norm):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "night"}, target="led"
        )
    if re.fullmatch(r"(?:开启|打开)?(?:呼吸灯|呼吸模式|呼吸灯效果)", norm):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "breath"}, target="led"
        )
    if re.fullmatch(r"(?:开启|打开)?(?:彩虹灯|彩虹模式|彩虹灯效|彩虹灯模式)", norm):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "rainbow"}, target="led"
        )
    if re.fullmatch(r"(?:开启|打开)?(?:对话指示灯|状态指示灯|状态灯|对话灯)(?:模式)?", norm):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "status"}, target="led"
        )
    color_match = re.fullmatch(
        r"(?:把)?(?:小灯|彩灯|灯|灯光)(?:换成|变成|调成|改成|设为|设置成)"
        r"(红色?|橙色?|黄色?|绿色?|青色?|蓝色?|紫色?|粉色?|白色?|暖色|暖光)(?:吧)?",
        norm,
    )
    if color_match:
        color = _LED_COLOR_MAP.get(color_match.group(1), "white")
        return IntentDecision(
            decision="execute",
            action="set_led",
            params={"color": color},
            target="led",
        )
    bare_color = re.fullmatch(
        r"(?:换成|变成|调成|改成|设为|设置成)(红色?|橙色?|黄色?|绿色?|青色?|蓝色?|紫色?|粉色?|白色?|暖色|暖光)(?:吧)?",
        norm,
    )
    if bare_color:
        if _is_fresh_target(last_target, last_target_at, current) and last_target == "led":
            color = _LED_COLOR_MAP.get(bare_color.group(1), "white")
            return IntentDecision(
                decision="execute",
                action="set_led",
                params={"color": color},
                target="led",
            )
        return IntentDecision(
            decision="clarify",
            reply=f"你是想把彩灯换成{bare_color.group(1)}吗？",
        )
    if re.fullmatch(
        r"(?:把)?(?:小灯|彩灯|灯光|灯)(?:调暗|暗一点|调亮|亮一点|调低|调高)(?:一点|点|些)?|"
        r"(?:小灯|彩灯|灯光|灯)(?:暗一点|亮一点|暗点|亮点)|调暗(?:小灯|彩灯|灯光)|调亮(?:小灯|彩灯|灯光)",
        norm,
    ):
        darker = any(word in norm for word in ("暗", "低"))
        return IntentDecision(
            decision="execute",
            action="set_led",
            params={"delta": -10 if darker else 10},
            target="led",
        )
    brightness_match = re.search(
        r"(?:小灯|彩灯|灯光|灯)亮度(?:调到|调成|设为|设置为|设到|调到)?(.+)", norm
    )
    if brightness_match:
        values = _extract_values(brightness_match.group(1))
        if len(values) == 1 and values[0] is not None and 1 <= values[0] <= 100:
            return IntentDecision(
                decision="execute",
                action="set_led",
                params={"brightness": values[0]},
                target="led",
            )
        return IntentDecision(decision="clarify", reply="灯光亮度可以设为一到一百，你想设多少？")
    on_color = re.fullmatch(
        r"(?:打开|开启|开)(红色?|橙色?|黄色?|绿色?|青色?|蓝色?|紫色?|粉色?|白色?|暖色|暖光)(?:的)?(?:小灯|彩灯|灯)?",
        norm,
    )
    if on_color:
        return IntentDecision(
            decision="execute",
            action="set_led",
            params={"mode": "solid", "color": _LED_COLOR_MAP.get(on_color.group(1), "white")},
            target="led",
        )
    if re.fullmatch(
        r"(?:开灯|打开灯|打开小灯|打开彩灯|开启彩灯|开灯吧|把灯打开|小灯打开|亮灯|开启灯光|打开灯光)(?:吧)?",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="set_led", params={"mode": "solid"}, target="led"
        )

    # Weather and calendar pages (P1). Questions about weather/date stay chat.
    if re.fullmatch(r"(?:显示|查看|打开)(?:一下)?(?:今天|今日)?(?:日期|日历|日历页|日历页面)|(?:显示|查看)农历(?:日期)?|打开日历", norm):
        return IntentDecision(
            decision="execute", action="show_page", params={"page": "calendar"}
        )
    weather_page = re.fullmatch(
        r"(?:显示|打开|切到|切换到|看一下)(?:一下)?(?:今天|今日)?(.{0,8}?)(?:的)?天气(?:页|页面)?",
        norm,
    )
    if weather_page:
        city = weather_page.group(1).strip()
        if city.endswith("的"):
            city = city[:-1]
        params = {"page": "weather"}
        if city and city not in {"现在", "今天", "今日"}:
            params["city"] = city
        return IntentDecision(decision="execute", action="show_page", params=params)

    # One-time "X 后关屏/休息/关灯" is a P1b timer; preference forms are below.
    timer_match = re.search(rf"{_NUM_TOKEN}(?:秒钟|秒|分钟|分|小时|钟头)(?:后|以后)(?:关屏|息屏|休息|睡觉|关灯|关闭小灯|关掉小灯)", norm)
    if timer_match and not any(word in norm for word in ("自动", "每次", "闲置", "不用就")):
        return IntentDecision(decision="unsupported", reply="一次性定时任务还没有启用。")

    # Scenes.
    if norm in {"恢复正常模式", "退出夜间模式", "退出省电模式", "退出安静模式", "退出学习模式", "退出故事模式", "退出场景模式", "关闭省电模式", "关闭夜间模式", "关闭安静模式", "关闭学习模式", "关闭故事模式"} or re.fullmatch(r"(退出|关闭|取消|结束)(省电|夜间|安静|睡眠|学习|故事)模式", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "normal"}, target="scene"
        )
    if re.fullmatch(r"(开启)?安静模式|安静模式", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "quiet"}, target="scene"
        )
    if re.fullmatch(r"(开启|打开)?省电模式|省电模式|省点电吧|开启省点电吧", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "eco"}, target="scene"
        )
    if re.fullmatch(r"(开启|打开)?夜间模式|夜间模式", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "night"}, target="scene"
        )
    if re.fullmatch(r"我要开始学习了|开始学习(?:吧|模式)?|(?:开启|打开|进入)?学习模式", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "study"}, target="scene"
        )
    if re.fullmatch(r"(我要睡觉了|你也休息吧|你也去睡觉吧|去睡觉|我要睡觉|开启睡眠模式|睡眠模式|晚安模式)", norm):
        return IntentDecision(
            decision="execute", action="set_scene", params={"name": "sleep"}, target="scene"
        )

    # Save preference phrases.
    if re.search(r"(记住|保存|记下|以后就用)(现在|当前|这个)?(的)?(音量|声音大小|喇叭)", norm) or norm in {"以后就用这个音量", "记住这个音量", "记住现在的音量"}:
        return IntentDecision(
            decision="execute",
            action="save_preferences",
            params={"section": "audio"},
            target="volume",
            scope="preference",
            persist=True,
        )
    if re.search(r"(记住|保存|记下|以后就用)(现在|当前|这个)?(的)?(亮度|屏幕亮度)", norm) or norm in {"以后就用这个亮度", "记住这个亮度", "记住现在的亮度"}:
        return IntentDecision(
            decision="execute",
            action="save_preferences",
            params={"section": "display"},
            target="brightness",
            scope="preference",
            persist=True,
        )
    if re.search(r"(恢复|重置)(默认)?(音量|声音大小)", norm) or norm in {"音量恢复到默认", "把音量恢复到默认", "音量恢复默认"}:
        return IntentDecision(
            decision="execute", action="reset_audio", params={}, target="volume"
        )

    # Audio queries.
    if re.fullmatch(
        r"(现在|当前)?(的)?(音量|声音)(是)?(多少|多大|有多大|有多大声音？)|"
        r"(现在|当前)?(声音|音量)(是)?(多少|多大)|现在声音多大",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="get_status", params={"section": "audio"}
        )

    # Mute / unmute.
    if re.fullmatch(
        r"(?:先|现在|帮我|给我)?(?:取消静音|解除静音|恢复声音|打开声音|把声音打开|声音恢复|恢复外放|把喇叭打开|取消静音状态)(?:一下)?(?:吧|呀|啊)?",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="set_mute", params={"enabled": False}, target="volume"
        )
    if re.fullmatch(
        r"(?:先|把|现在|帮我|给我)?(?:静音|开启静音|打开静音|声音静音|把声音静音|关闭声音|把声音关掉|声音关掉|把喇叭关掉|关掉声音|喇叭关掉)(?:一下)?(?:吧|呀|啊)?",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="set_mute", params={"enabled": True}, target="volume"
        )

    # Display queries.
    if re.fullmatch(r"(现在|当前)?(的)?(屏幕)?亮度(是)?(多少|多大)", norm) or re.fullmatch(
        r"(屏幕|现在|当前)(现在)?(亮度|有多亮|亮度多少)", norm
    ):
        return IntentDecision(
            decision="execute", action="get_status", params={"section": "display"}
        )

    # Captions.
    if re.fullmatch(r"(不显示|关闭|隐藏|关掉|不要)(对话)?字幕|关闭对话字幕|不显示对话字幕", norm):
        return IntentDecision(
            decision="execute", action="set_captions", params={"enabled": False}, target="brightness"
        )
    if re.fullmatch(r"(显示|打开|开启)(对话)?字幕", norm):
        return IntentDecision(
            decision="execute", action="set_captions", params={"enabled": True}, target="brightness"
        )

    # Screen power.
    if re.fullmatch(r"(关屏|关闭屏幕|屏幕关掉|把屏幕关掉|关掉屏幕|息屏|黑屏)", norm):
        return IntentDecision(
            decision="execute", action="set_screen", params={"on": False}, target="brightness"
        )
    if re.fullmatch(r"(亮屏|开屏|打开屏幕|开启屏幕|屏幕打开|把屏幕打开)", norm):
        return IntentDecision(
            decision="execute", action="set_screen", params={"on": True}, target="brightness"
        )

    # Show page.
    if re.fullmatch(
        r"(回到时钟|显示时间|显示时钟|变成桌面时钟|屏幕显示|显示屏幕|回家模式|回到主页|回到桌面)",
        norm,
    ):
        return IntentDecision(
            decision="execute", action="show_page", params={"page": "clock"}
        )
    if re.fullmatch(r"(显示设备信息|显示管理地址|设备信息|设备页面|显示设备页)", norm):
        return IntentDecision(
            decision="execute", action="show_page", params={"page": "device"}
        )

    # Display policy.
    if re.fullmatch(r"(屏幕)?(保持)?常亮|屏幕保持常亮|常亮模式|屏幕不休眠", norm):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"dim_s": 0, "off_s": 0},
            target="brightness",
        )
    if re.fullmatch(r"(不自动关屏|关闭自动关屏|不要关屏|取消自动关屏|不要自动息屏|不自动息屏)", norm):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"off_s": 0},
            target="brightness",
        )
    if re.fullmatch(r"(半分钟|半分钟?|半分钟后|半分钟以后)(自动)?(调暗|变暗)|半分钟后自动调暗", norm):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"dim_s": 30},
            target="brightness",
        )
    dim_match = re.search(rf"({_NUM_TOKEN})(?:秒钟|秒|分钟|分|小时)(?:不用就|闲置|后|以后)?(?:自动)?(调暗|变暗)", norm)
    if dim_match and any(word in norm for word in ("自动", "闲置", "不用就", "后", "以后", "每次", "秒", "分钟")):
        seconds = _duration_seconds(norm)
        if seconds is not None:
            return IntentDecision(
                decision="execute",
                action="set_display_policy",
                params={"dim_s": seconds},
                target="brightness",
            )
    if (re.search(r"(不自动变暗|关闭自动变暗|不要自动变暗)", norm)):
        return IntentDecision(
            decision="execute",
            action="set_display_policy",
            params={"dim_s": 0},
            target="brightness",
        )
    off_match = re.search(rf"({_NUM_TOKEN})(?:秒钟|秒|分钟|分|小时)(?:不用就|闲置|后|以后)?(?:自动)?(关屏|息屏|关闭屏幕)", norm)
    if off_match and any(word in norm for word in ("自动", "每次", "闲置", "不用就")):
        seconds = _duration_seconds(norm)
        if seconds is not None:
            return IntentDecision(
                decision="execute",
                action="set_display_policy",
                params={"off_s": seconds},
                target="brightness",
            )

    # Speech rate.
    if re.fullmatch(r"(恢复默认语速|语速恢复默认|恢复默认说话速度|把语速恢复默认)", norm):
        return IntentDecision(
            decision="execute",
            action="reset_speech_rate",
            params={},
            target="speech_rate",
            server_only=True,
        )
    if re.fullmatch(r"(说|说话|讲|念)?(慢|慢一|快|快一)(点|一点|些|点儿|点吧)?|说慢点|说快点|说快些|说慢些|说慢一点|说快一点|说话慢一点|说话快一点|讲慢一点|讲快一点|调慢语速|调快语速|语速慢一点|语速快一点|把语速调慢|把语速调快", norm):
        slow = "慢" in norm or "降" in norm
        return IntentDecision(
            decision="execute",
            action="change_speech_rate",
            params={"delta": -50 if slow else 50},
            target="speech_rate",
            server_only=True,
        )

    # Voice selection.
    if re.fullmatch(r"(恢复默认音色|恢复默认声音|音色恢复默认|把音色恢复默认|清除音色偏好)", norm):
        return IntentDecision(
            decision="execute",
            action="reset_voice",
            params={},
            target="voice",
            server_only=True,
        )
    voice_match = re.search(r"(?:换成|换一个|换个|切换成|切换为|使用|用|选|音色换成|声音换成)(.+?)(?:的声音|的发音|音色|声音)?$", norm)
    if re.fullmatch(r"(换个声音|换一个声音|换个音色|换一个音色|换声音|换音色|切换音色|更换音色|换个女声|换个男声|换个童声|换成女声|换成男声|换成童声)", norm):
        return IntentDecision(
            decision="clarify",
            reply="可以换成知小白、知小夏、艾夏等已允许的音色，你想换哪一个？",
        )
    if voice_match:
        candidate = voice_match.group(1).strip()
        candidate = re.sub(r"(吧|呀|啊|的)$", "", candidate)
        explicit_voice = any(word in norm for word in ("声音", "音色", "发音"))
        unique_voice_match = [
            item
            for item in VOICES
            if candidate == item["id"] or candidate == item["name"]
        ]
        if explicit_voice or (
            re.fullmatch(r"(?:把音色|把声音)?(?:换成|切换成|切换为).{1,12}", norm)
            and len(unique_voice_match) == 1
        ):
            if candidate and candidate not in {"大", "小", "快", "慢", "大声", "小声"}:
                return IntentDecision(
                    decision="execute",
                    action="select_voice",
                    params={"candidate": candidate},
                    target="voice",
                    server_only=True,
                )
            return IntentDecision(
                decision="clarify",
                reply="可以换成知小白、知小夏、艾夏等已允许的音色，你想换哪一个？",
            )

    # Volume adjustment (inc/dec) before absolute set.
    if re.fullmatch(
        r"(声音|音量)?(大一点|大点|大点声|大声一点|大声点|大声点声|大声些|大些|调大(一点)?|把音量调大(一点)?|音量调大(一点)?|声音调大(一点)?|音量增大|音量提高|调高音量|调高一点|大声)",
        norm,
    ) or re.fullmatch(r"(大一点|大点声|声音大一点|把音量调大一点|声音调大一点)", norm):
        return IntentDecision(
            decision="execute",
            action="adjust_volume",
            params={"delta": 10},
            target="volume",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    if re.fullmatch(
        r"(声音|音量)?(小一点|小点|小点声|小声一点|小声点|小声些|小些|调小(一点)?|把音量调小(一点)?|音量调小(一点)?|声音调小(一点)?|音量减小|音量降低|调低音量|调低一点|安静点|安静一点)",
        norm,
    ) or re.fullmatch(r"(小一点|小点声|声音小一点|把音量调小一点|声音调小一点)", norm):
        return IntentDecision(
            decision="execute",
            action="adjust_volume",
            params={"delta": -10},
            target="volume",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    vol_delta = _delta_from_verb(norm, "音量|声音|喇叭", allow_shortcuts=False)
    if vol_delta is not None:
        if vol_delta == 0:
            return IntentDecision(decision="clarify", reply="你想调多少呢？")
        return IntentDecision(
            decision="execute",
            action="adjust_volume",
            params={"delta": vol_delta},
            target="volume",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    # Volume absolute: match complete object + action + captured value (+ optional unit).
    vol_abs = re.fullmatch(
        r"(?:帮我|给我)?(?:把|将)?(?:音量|声音|喇叭)"
        r"(?:(?:调到|调成|设到|设成|设为|设置为|改为|改成|调至|按|调)?"
        rf"(?P<body1>百分之{_NUM_TOKEN}|{_NUM_TOKEN}(?:%|成)?|一半)|"
        r"(?P<incomplete>调到|调成|设到|设成|设为|设置为|改为|改成|调至))"
        r"(?:吧|呀|啊)?",
        norm,
    )
    if vol_abs:
        if vol_abs["incomplete"]:
            return IntentDecision(decision="clarify", reply="音量想调到多少？")
        body = vol_abs["body1"] or ""
        if body == "一半":
            status, value, msg = _resolve_absolute_percent(None, is_half=True, label="音量")
        elif body.startswith("百分之"):
            status, value, msg = _resolve_absolute_percent(body[3:], label="音量")
        elif body.endswith("成"):
            status, value, msg = _resolve_absolute_percent(body[:-1], is_cheng=True, label="音量")
        elif body.endswith("%"):
            status, value, msg = _resolve_absolute_percent(body[:-1], label="音量")
        else:
            status, value, msg = _resolve_absolute_percent(body, label="音量")
        if status != "ok" or value is None:
            return IntentDecision(decision="clarify", reply=msg)
        if value == 0:
            return IntentDecision(
                decision="execute",
                action="set_mute",
                params={"enabled": True},
                target="volume",
                scope="session" if session_scope else "",
                persist=False if session_scope else None,
            )
        return IntentDecision(
            decision="execute",
            action="set_volume",
            params={"percent": value},
            target="volume",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    # Multi-value self-correction on volume (e.g. "把音量调到十五，不对，五十").
    if re.search(r"(?:把|将)?(?:音量|声音|喇叭)(?:调到|调成|设到|设成|设为|设置为|改为|改成|调至)", norm):
        values = _extract_values(norm)
        if len(values) > 1 or "不对" in norm:
            return IntentDecision(decision="clarify", reply="有多个不一样的数值，请确认要调到多少。")
        return IntentDecision(decision="clarify", reply="音量想调到多少？")
    if ("音量" in norm or "声音" in norm) and ("多少" in norm or "多大" in norm):
        return IntentDecision(decision="execute", action="get_status", params={"section": "audio"})

    # Brightness adjustment.
    if re.fullmatch(
        r"(?:把|将)?(?:屏幕亮度|屏幕|亮度)?(?:亮一点|亮些|调亮|调亮(?:一点|点|些)?|更亮一点)(?:吧|呀|啊)?|"
        r"(?:把|将)?(?:屏幕亮度|屏幕|亮度)(?:调亮|调高)(?:一点|点|些)?(?:吧|呀|啊)?|"
        r"(?:调亮|调高)(?:一下)?(?:屏幕亮度|屏幕|亮度)(?:一点|点|些)?(?:吧|呀|啊)?",
        norm,
    ):
        return IntentDecision(
            decision="execute",
            action="adjust_brightness",
            params={"delta": 10},
            target="brightness",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    if re.fullmatch(
        r"(?:把|将)?(?:屏幕亮度|屏幕|亮度)?(?:暗一点|暗些|调暗|调暗(?:一点|点|些)?|更暗一点)(?:吧|呀|啊)?|"
        r"(?:把|将)?(?:屏幕亮度|屏幕|亮度)(?:调暗|调低)(?:一点|点|些)?(?:吧|呀|啊)?|"
        r"(?:调暗|调低)(?:一下)?(?:屏幕亮度|屏幕|亮度)(?:一点|点|些)?(?:吧|呀|啊)?",
        norm,
    ):
        return IntentDecision(
            decision="execute",
            action="adjust_brightness",
            params={"delta": -10},
            target="brightness",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    bri_delta = _delta_from_verb(norm, "屏幕亮度|亮度|屏幕", allow_shortcuts=False)
    if bri_delta is not None:
        if bri_delta == 0:
            return IntentDecision(decision="clarify", reply="你想调多少呢？")
        return IntentDecision(
            decision="execute",
            action="adjust_brightness",
            params={"delta": bri_delta},
            target="brightness",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    # Brightness absolute: match complete object + action + captured value (+ optional unit).
    bri_abs = re.fullmatch(
        r"(?:帮我|给我)?(?:把|将)?(?:屏幕亮度|亮度|屏幕)"
        r"(?:(?:调到|调成|设到|设成|设为|设置为|改为|改成|调至|按|调)?"
        rf"(?P<body1>百分之{_NUM_TOKEN}|{_NUM_TOKEN}(?:%|成)?|一半)|"
        r"(?P<incomplete>调到|调成|设到|设成|设为|设置为|改为|改成|调至))"
        r"(?:吧|呀|啊)?",
        norm,
    )
    if bri_abs:
        if bri_abs["incomplete"]:
            return IntentDecision(decision="clarify", reply="亮度想调到多少？")
        body = bri_abs["body1"] or ""
        if body == "一半":
            status, value, msg = _resolve_absolute_percent(None, is_half=True, label="亮度")
        elif body.startswith("百分之"):
            status, value, msg = _resolve_absolute_percent(body[3:], label="亮度")
        elif body.endswith("成"):
            status, value, msg = _resolve_absolute_percent(body[:-1], is_cheng=True, label="亮度")
        elif body.endswith("%"):
            status, value, msg = _resolve_absolute_percent(body[:-1], label="亮度")
        else:
            status, value, msg = _resolve_absolute_percent(body, label="亮度")
        if status != "ok" or value is None:
            return IntentDecision(decision="clarify", reply=msg)
        if value == 0:
            return IntentDecision(
                decision="execute",
                action="set_screen",
                params={"on": False},
                target="brightness",
                scope="session" if session_scope else "",
                persist=False if session_scope else None,
            )
        return IntentDecision(
            decision="execute",
            action="set_brightness",
            params={"percent": value},
            target="brightness",
            scope="session" if session_scope else "",
            persist=False if session_scope else None,
        )
    if re.search(r"(?:把|将)?(?:屏幕亮度|亮度|屏幕)(?:调到|调成|设到|设成|设为|设置为|改为|改成|调至)", norm):
        values = _extract_values(norm)
        if len(values) > 1 or "不对" in norm:
            return IntentDecision(decision="clarify", reply="有多个不一样的数值，请确认要调到多少。")
        return IntentDecision(decision="clarify", reply="亮度想调到多少？")
    if "亮度" in norm and ("多少" in norm or "多大" in norm):
        return IntentDecision(decision="execute", action="get_status", params={"section": "display"})

    # Target-less numeric delta ("调高十", "降二十", "增加百分之十").
    # Only inherit when a valid recent control target exists inside the 15 s window.
    bare_delta = _match_bare_control_verb(norm)
    if bare_delta is not None:
        is_device_verb, delta = bare_delta
        if _is_fresh_target(last_target, last_target_at, current) and last_target in {"volume", "brightness"}:
            if delta is None or delta == 0:
                return IntentDecision(decision="clarify", reply="你想调多少呢？")
            action = "adjust_volume" if last_target == "volume" else "adjust_brightness"
            return IntentDecision(
                decision="execute",
                action=action,
                params={"delta": delta},
                target=last_target,
                scope="session" if session_scope else "",
                persist=False if session_scope else None,
            )
        if is_device_verb:
            return IntentDecision(decision="clarify", reply="你想调节音量还是屏幕亮度？")
        return IntentDecision()

    # Bare inheritance ("再小一点") is checked late so explicit commands win.
    inherited = _inherit(
        norm,
        last_target=last_target,
        last_target_at=last_target_at,
        now=current,
    )
    if inherited is not None:
        return inherited

    # A remaining control-sounding sentence without a recognized parameter.
    if re.search(r"(调到|调成|设到|设成|设为|设置为|改为|改成)$", norm):
        return IntentDecision(decision="clarify", reply="你想调到多少？")

    return IntentDecision()
