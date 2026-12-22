"""Rule-based intent detection for short voice commands.

The offline Wanson wake-word engine on the board only knows a fixed word list
(it has no "屏幕显示"), so commands such as "屏幕显示" and "对话结束" are
recognised here, from the full sentence transcript returned by the cloud ASR.
Only short whole sentences are treated as commands; ordinary chat answers that
merely mention "再见" or "天气" are left to the LLM.

中文职责：在云端 ASR 的整句转写里匹配“结束对话”和“切到屏幕显示”两类短指令；
只认短整句，超长句子交给模型，避免把普通聊天误判成设备指令。
"""
from __future__ import annotations

import re

# pipeline 用这两个返回值区分语音命令分支。
INTENT_END = "end"
INTENT_SHOW_DISPLAY = "show_display"

# Whitespace and Chinese/English punctuation are removed before matching.
_PUNCT_RE = re.compile(
    r"[\s\u3000，。！？、,.!?;；:：\"'“”‘’（）()【】\[\]…~～\-_]+"
)

# Exact phrases (after punctuation removal) that end the conversation.
_END_EXACT = {
    "对话结束",
    "结束对话",
    "结束聊天",
    "聊天结束",
    "不想对话",
    "不想聊了",
    "不想说了",
    "不聊了",
    "别聊了",
    "退出对话",
    "关闭对话",
    "结束吧",
    "就这样吧",
    "再见",
    "再见了",
    "拜拜",
    "拜拜了",
    "下次见",
}

# A short sentence containing one of these phrases also ends the conversation.
_END_KEYWORDS = (
    "对话结束",
    "结束对话",
    "结束聊天",
    "不想对话",
    "不想聊",
    "不聊了",
    "别聊了",
    "退出对话",
    "关闭对话",
)

# 规范化后完全相等的短语才切页，因此不会命中问句里的“显示天气”。
_SHOW_EXACT = {
    "屏幕显示",
    "显示屏幕",
    "显示天气",
    "显示时间",
    "显示日期",
    "显示时钟",
    "打开屏幕",
    "亮屏",
    "回家模式",
}

# Longer sentences that still clearly ask for the weather/clock page.  Keep
# this list narrow: "显示天气" inside a question such as "为什么屏幕会显示天气"
# must reach the LLM, not switch the page.
_SHOW_KEYWORDS = (
    "屏幕显示",
    "显示屏幕",
    "回家模式",
)


def normalize(text: str) -> str:
    """Strip whitespace and punctuation so ASR variants match reliably.

    中文说明：去掉空白和中英文标点，让“再见。”和“再见！”这类识别变体落到
    同一条短语后再比较。
    """
    return _PUNCT_RE.sub("", text or "")


# Words that can require a tool in this turn.  The early-playback split uses
# them as a conservative gate: when any of these appear, the model keeps the
# full tool list.  Missing a tool hint costs latency; wrongly stripping tools
# would change the answer, so the list deliberately over-includes.
_TOOL_HINTS = (
    # weather / environment
    "天气", "气温", "下雨", "下雪", "风力", "刮风", "几度", "带伞", "冷不冷",
    "热不热", "空气", "雾霾", "预警", "警报", "限行", "紫外线", "穿衣", "洗车",
    "感冒", "运动指数", "钓鱼", "晾晒", "黄历", "星座", "运势",
    # date / time
    "几点", "时间", "日期", "几号", "星期", "周几", "礼拜", "农历", "阴历",
    "节气", "放假", "假期", "节假日", "调休", "上班", "上课", "今年", "去年",
    "明年", "今天", "明天", "昨天", "现在", "刚才",
    # calculation
    "加", "减", "乘", "除", "等于", "算", "计算", "数学", "多少", "几",
    # search / fresh facts
    "查", "搜", "搜索", "百度", "新闻", "最新", "最近", "介绍", "是什么",
    "是谁", "在哪", "为什么", "怎么", "如何", "汇率", "股票", "价格",
)


_QUOTES = ("“", "”", "‘", "’", '"', "'", "「", "」", "『", "』")
_META_WORDS = (
    "翻译",
    "英语",
    "英文",
    "怎么",
    "如何",
    "为什么",
    "啥意思",
    "什么意思",
    "解释",
    "什么叫",
    "什么是",
    "如果",
    "要是",
    "假如",
    "假设",
    "会怎样",
    "怎么办",
)
_NEG_WORDS = ("别", "不要", "不用", "不是", "不想结束", "先别", "暂时不")
_END_COMMAND_RE = re.compile(
    r"^(?:你好)?(?:小[艾爱])?(?:好了|好吧|行了|那|嗯)?"
    r"(?:请|帮我|麻烦你?)?"
    r"(?:(?:我)?(?:对话结束|结束对话|结束聊天|聊天结束|不想对话了?|不想聊了?|不想说了?|不聊了|别聊了|退出对话|关闭对话|结束吧|就这样吧|再见了?|拜拜了?|下次见))"
    r"(?:吧|呀|啊|啦|了)?$"
)
_SHOW_COMMAND_RE = re.compile(
    r"^(?:你好)?(?:小[艾爱])?(?:请|帮我|麻烦你?)?"
    r"(?:屏幕显示|显示屏幕|显示天气|显示时间|显示日期|显示时钟|打开屏幕|亮屏|回家模式)"
    r"(?:一下|吧|呀|啊)?$"
)


def is_plain_chat(
    text: str,
    *,
    has_context: bool = False,
    quiz_active: bool = False,
    has_candidates: bool = False,
) -> bool:
    """True only for S0 chat that cannot need a tool in this turn.

    中文说明：早播只对“明确无需工具”的普通闲聊/讲故事生效。命中任何可能
    需要实时信息、计算、日期、联网搜索的词，或存在待延续上下文、活动口算
    对局、候选工具时，都保留工具列表，避免为了首音提前而改变答案。
    """
    if has_context or quiz_active or has_candidates:
        return False
    normalized = normalize(text)
    if not normalized or len(normalized) > 80:
        return False
    return not any(word in normalized for word in _TOOL_HINTS)


def _is_meta_or_quoted(raw: str, normalized: str) -> bool:
    if any(q in (raw or "") for q in _QUOTES):
        return True
    if any(word in normalized for word in _META_WORDS):
        return True
    if any(neg in normalized for neg in _NEG_WORDS):
        return True
    # "我不想聊数学了" / "不想聊这个" is a topic switch, not session exit.
    if re.search(r"不想聊(?!了?$).+", normalized):
        return True
    return False


def detect_intent(text: str) -> str | None:
    """Return ``INTENT_END``, ``INTENT_SHOW_DISPLAY``, or ``None``.

    中文说明：只认独立口令及明确礼貌变体；解释、引用、翻译、条件句、否定
    和指定话题结束均不退出或切页。
    """
    raw = (text or "").strip()
    normalized = normalize(raw)
    if not normalized:
        return None
    if _is_meta_or_quoted(raw, normalized):
        return None

    if normalized in _END_EXACT or _END_COMMAND_RE.fullmatch(normalized):
        return INTENT_END

    if normalized in _SHOW_EXACT or _SHOW_COMMAND_RE.fullmatch(normalized):
        return INTENT_SHOW_DISPLAY

    return None
