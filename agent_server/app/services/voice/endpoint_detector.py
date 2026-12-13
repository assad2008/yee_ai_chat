"""Acoustic + transcript endpointing rules.

The VAD owns the acoustic side (voiced milliseconds and trailing silence).
This module only answers "is the current candidate an endpoint?" so the rules
can be unit-tested without audio.  When streaming intermediate results are
disabled the transcript is empty and the normal acoustic timeout applies.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_PUNCT = re.compile(r"[\s，,。.!！?？、…—\-：:；;\"'“”‘’（）()《》]+")
INCOMPLETE_ENDINGS = ("，", ",", "、", "…", "—", "-", "：", ":")
INCOMPLETE_WORDS = (
    "我想",
    "我要",
    "我想说",
    "然后",
    "但是",
    "可是",
    "因为",
    "所以",
    "如果",
    "而且",
    "并且",
    "就是",
    "这个",
    "那个",
    "我们",
    "你们",
    "他们",
    "还有",
    "比如",
    "好像",
    "觉得",
    "感觉",
    "关于",
    "对于",
    "以及",
    # Single-character prefixes are common in an unfinished sentence.  They
    # must not take the 300 ms short-word path.
    "我",
    "你",
    "他",
    "她",
    "它",
    "这",
    "那",
    "就",
    "但",
    "而",
    "和",
    "跟",
    "把",
    "被",
    "让",
    "给",
)
SHORT_WORDS = frozenset(
    {
        "嗯",
        "好",
        "对",
        "停",
        "继续",
        "是",
        "不",
        "行",
        "谢谢",
        "再见",
        "你好",
        "在吗",
        "喂",
        "稍等",
        "不用",
        "没事",
        "啊",
        "哦",
        "噢",
        "额",
        "呃",
        "唉",
        "呀",
    }
)


@dataclass(frozen=True, slots=True)
class EndpointDecision:
    should_end: bool = False
    reason: str = ""


def normalize_text(text: str) -> str:
    return _PUNCT.sub("", text or "")


def is_short_word(text: str) -> bool:
    core = normalize_text(text)
    return bool(core) and core in SHORT_WORDS


def is_incomplete(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.endswith(INCOMPLETE_ENDINGS) or stripped.endswith("..."):
        return True
    core = normalize_text(stripped)
    if not core:
        return False
    return any(core.endswith(word) for word in INCOMPLETE_WORDS)


def decide_end(
    *,
    silence_ms: int,
    voiced_ms: int,
    text: str,
    sentence_end: bool,
    min_speech_ms: int,
    short_end_ms: int,
    end_ms: int,
    slow_end_ms: int,
    text_assist: bool = True,
) -> EndpointDecision:
    """Decide whether the current trailing silence ends the utterance."""
    if voiced_ms < min_speech_ms:
        # The VAD handles an early noise rejection; never submit here.
        return EndpointDecision()

    if silence_ms >= max(slow_end_ms, end_ms):
        return EndpointDecision(True, "silence_slow")

    if text_assist and text:
        if is_short_word(text) and silence_ms >= short_end_ms:
            return EndpointDecision(True, "short_word")
        if is_incomplete(text):
            # Protection expires at slow_end_ms above, so this cannot wait
            # forever.  A resumed voice clears the silence counter first.
            return EndpointDecision()

    if sentence_end and text_assist and is_short_word(text) and silence_ms >= short_end_ms:
        return EndpointDecision(True, "asr_sentence_end")

    if silence_ms >= end_ms:
        return EndpointDecision(True, "silence")
    return EndpointDecision()
