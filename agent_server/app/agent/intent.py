"""Rule-based intent detection for short voice commands.

The offline Wanson wake-word engine on the board only knows a fixed word list
(it has no "屏幕显示"), so commands such as "屏幕显示" and "对话结束" are
recognised here, from the full sentence transcript returned by the cloud ASR.
Only short whole sentences are treated as commands; ordinary chat answers that
merely mention "再见" or "天气" are left to the LLM.
"""
from __future__ import annotations

import re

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
    """Strip whitespace and punctuation so ASR variants match reliably."""
    return _PUNCT_RE.sub("", text or "")


def detect_intent(text: str) -> str | None:
    """Return ``INTENT_END``, ``INTENT_SHOW_DISPLAY``, or ``None``."""
    normalized = normalize(text)
    if not normalized:
        return None

    if normalized in _END_EXACT:
        return INTENT_END
    if len(normalized) <= 16 and any(word in normalized for word in _END_KEYWORDS):
        return INTENT_END

    if normalized in _SHOW_EXACT:
        return INTENT_SHOW_DISPLAY
    if len(normalized) <= 24 and any(word in normalized for word in _SHOW_KEYWORDS):
        return INTENT_SHOW_DISPLAY

    return None
