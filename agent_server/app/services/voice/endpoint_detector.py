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
# 以这些多字词结尾说明句子仍在延续，需要推迟端点判定。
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
    "调到",
    "调至",
    "调成",
    "设为",
    "设置为",
    "设置成",
    "改成",
    "改为",
    "换成",
    "加到",
    "减到",
    "放到",
    "定到",
    "定在",
    "等于",
    "百分之",
)
# 仅在孤立出现时视为未完前缀，避免“这个送给你”“我喜欢你”被当作未完句。
STANDALONE_INCOMPLETE_WORDS = frozenset(
    {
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
    }
)
# 常见犹豫/填充词或否定前缀：先等待 460–600 ms（默认 520 ms），避免 220/300 ms 抢话。
HESITATION_WORDS = frozenset({"嗯", "呃", "额", "啊", "哦", "噢", "唉", "不", "不用", "先别"})
# 常见短应答词：这类话可以更早收尾，减少用户等待。
SHORT_WORDS = frozenset(
    {
        "好",
        "对",
        "停",
        "继续",
        "是",
        "行",
        "谢谢",
        "再见",
        "你好",
        "在吗",
        "喂",
        "稍等",
        "没事",
        "呀",
    }
)
# 未闭合条件句开头。
_CONDITIONAL_PREFIX = ("如果", "要是", "假如", "虽然", "即使", "只要", "既然")
_TERMINAL_PUNCT = ("。", "！", "!", "？", "?")
_CONDITIONAL_CLOSERS = (
    "吗",
    "呢",
    "吧",
    "怎么办",
    "好不好",
    "行不行",
    "怎么样",
    "可以吗",
    "行吗",
    "好吗",
    "对吗",
    "呢",
    "啊",
    "呀",
    "啦",
)
_CONDITIONAL_CONTINUATION = re.compile(r"(?:如果|要是|假如|虽然|即使|只要|既然).+?(?:就|那么|便|但是|却|也|才|否则).+")
# 介词/连词后还缺宾语，区别于句末的人称代词。
_INCOMPLETE_STRUCTURE = re.compile(
    r"(?:(?:我|你|他|她|它|我们|你们|他们|请|帮我|帮你|想|要|能|可以|先|再|别|准备|应该)\s*(?:把|被|和|跟|给))$"
)
# 动作后仅跟裸数字、缺少单位或明确完成词。
_MISSING_UNIT_RE = re.compile(
    r"(?:调到|调至|调成|设为|设置为|设置成|改成|改为|定到|定在)[零一二三四五六七八九十百千万两\d.]+$"
)
# 数字后紧跟未完成的四则运算词或符号（如“二加”“100减去”“二乘以”“一百除以”）。
# 避免把“参加”“增加”“除夕”误判为未完算式。
_INCOMPLETE_MATH_RE = re.compile(
    r"[零〇一二两三四五六七八九十百千\d.]+(?:加上|减去|乘以|乘上|除以|除上|加|减|乘|除|[+\-*/×÷])$"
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


def is_hesitation(text: str) -> bool:
    """判断文本是否为填充词或否定前缀（例如“嗯”“呃”“不”）。"""
    core = normalize_text(text)
    return bool(core) and core in HESITATION_WORDS


def is_incomplete(text: str) -> bool:
    """判断文本是否明显没说完（结尾标点、未完词、未闭合条件句或缺失参数/单位）。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.endswith(INCOMPLETE_ENDINGS) or stripped.endswith("..."):
        return True
    core = normalize_text(stripped)
    if not core:
        return False
    if core in STANDALONE_INCOMPLETE_WORDS:
        return True
    if any(core.endswith(word) for word in INCOMPLETE_WORDS):
        return True
    if _INCOMPLETE_STRUCTURE.search(core) or _MISSING_UNIT_RE.search(core) or _INCOMPLETE_MATH_RE.search(core):
        return True
    if (
        core.startswith(_CONDITIONAL_PREFIX)
        and not stripped.endswith(_TERMINAL_PUNCT)
        and not core.endswith(_CONDITIONAL_CLOSERS)
        and not _CONDITIONAL_CONTINUATION.search(core)
    ):
        return True
    return False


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
    hesitation_end_ms: int = 520,
) -> EndpointDecision:
    """Decide whether the current trailing silence ends the utterance.

    依据有效语音时长、拖尾静音、ASR 文本证据和句末标记决定是否收尾；返回
    判定结果与原因，供日志和调参使用。
    """
    if voiced_ms < min_speech_ms:
        # The VAD handles an early noise rejection; never submit here.
        # 有效语音太短时由 VAD 走噪声拒绝路径，这里不提交。
        return EndpointDecision()

    slow_cap = max(slow_end_ms, end_ms)
    # 超过慢速静音阈值无条件收尾，防止文本证据把回合无限拖长。
    if silence_ms >= slow_cap:
        return EndpointDecision(True, "silence_slow")

    if text_assist and text:
        if is_incomplete(text):
            # Protection expires at slow_end_ms above, so this cannot wait
            # forever.  A resumed voice clears the silence counter first.
            return EndpointDecision()
        if is_hesitation(text):
            target = min(max(hesitation_end_ms, end_ms), slow_cap)
            if silence_ms >= target:
                return EndpointDecision(True, "hesitation")
            return EndpointDecision()
        if silence_ms >= short_end_ms and is_short_word(text):
            # 未完句表达优先保护，独立短词才走更短的静音阈值；句末标记只影响原因。
            return EndpointDecision(True, "asr_sentence_end" if sentence_end else "short_word")

    # 普通静音阈值：前面规则都未命中时的声学兜底。
    if silence_ms >= end_ms:
        return EndpointDecision(True, "silence")
    return EndpointDecision()
