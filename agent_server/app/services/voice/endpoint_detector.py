"""Acoustic + transcript endpointing rules.

The VAD owns the acoustic side (voiced milliseconds and trailing silence).
This module only answers "is the current candidate an endpoint?" so the rules
can be unit-tested without audio.  When streaming intermediate results are
disabled the transcript is empty and the normal acoustic timeout applies.

本模块只做纯逻辑端点判定：VAD 负责声学侧的语音毫秒数与拖尾静音，这里根据
这些数值和可选的流式 ASR 文本决定“当前候选是否构成端点”，不依赖音频，便于
单元测试。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 归一化时剔除的标点与空白，用于匹配短词和判断句子是否未完。
_PUNCT = re.compile(r"[\s，,。.!！?？、…—\-：:；;\"'“”‘’（）()《》]+")
# 以这些符号结尾通常表示话还没说完，端点应继续等待。
INCOMPLETE_ENDINGS = ("，", ",", "、", "…", "—", "-", "：", ":")
# 以这些词结尾说明句子仍在延续，需要推迟端点判定。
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
    # must not take the short-word path.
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
# 常见短应答词：这类话可以更早收尾，减少用户等待。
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
    """端点判定结果；reason 用于日志与调参。"""

    should_end: bool = False
    reason: str = ""


def normalize_text(text: str) -> str:
    """去掉标点与空白，得到用于匹配的词干。"""
    return _PUNCT.sub("", text or "")


def is_short_word(text: str) -> bool:
    """判断文本是否为一句话即可收尾的短应答。"""
    core = normalize_text(text)
    return bool(core) and core in SHORT_WORDS


def is_incomplete(text: str) -> bool:
    """判断文本是否明显没说完（结尾标点或未完词）。"""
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
    """Decide whether the current trailing silence ends the utterance.

    依据有效语音时长、拖尾静音、ASR 文本证据和句末标记决定是否收尾；返回
    判定结果与原因，供日志和调参使用。
    """
    if voiced_ms < min_speech_ms:
        # The VAD handles an early noise rejection; never submit here.
        # 有效语音太短时由 VAD 走噪声拒绝路径，这里不提交。
        return EndpointDecision()

    # 超过慢速静音阈值无条件收尾，防止文本证据把回合无限拖长。
    if silence_ms >= max(slow_end_ms, end_ms):
        return EndpointDecision(True, "silence_slow")

    if text_assist and text:
<<<<<<< Updated upstream
        # 短应答词用更短的静音阈值，让“嗯/好”这类话快速结束。
        if is_short_word(text) and silence_ms >= short_end_ms:
            return EndpointDecision(True, "short_word")
=======
>>>>>>> Stashed changes
        if is_incomplete(text):
            # Protection expires at slow_end_ms above, so this cannot wait
            # forever.  A resumed voice clears the silence counter first.
            return EndpointDecision()
<<<<<<< Updated upstream

    if sentence_end and text_assist and is_short_word(text) and silence_ms >= short_end_ms:
        # ASR 明确给出句末标记时，短词的结束证据更强。
        return EndpointDecision(True, "asr_sentence_end")
=======
        if silence_ms >= short_end_ms and is_short_word(text):
            return EndpointDecision(True, "asr_sentence_end" if sentence_end else "short_word")
>>>>>>> Stashed changes

    # 普通静音阈值：前面规则都未命中时的声学兜底。
    if silence_ms >= end_ms:
        return EndpointDecision(True, "silence")
    return EndpointDecision()
