"""Minimal, local redaction for transcripts and tool arguments.

The service keeps only what it needs for the current turn: logs, stored
messages and tool arguments must not carry verification codes, phone numbers,
ID numbers, full addresses or medical records.  The raw audio has already gone
to cloud ASR, which is a separate data flow and cannot be undone here.

中文说明：本模块只处理文本，不处理音频；日志、会话落库与工具参数回显前
统一调用 ``redact_text``，目标是隐去高风险数值同时保留句子可读性。
"""
from __future__ import annotations

import re

# 统一占位符：只抹掉具体取值，保留原句结构与引导词。
_PLACEHOLDER = "[已隐去]"

# 18 位身份证号：6 位地区码 + 8 位出生日期（19xx/20xx）+ 3 位顺序码 + 1 位校验位。
_ID_RE = re.compile(r"\b[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx]\b")
# 手机号（1[3-9] 开头共 11 位）或固话（0 开头区号 2~3 位 + 可选连字符 + 7~8 位号码）。
_PHONE_RE = re.compile(r"\b(?:1[3-9]\d{9}|0\d{2,3}-?\d{7,8})\b")
# 连续 16~19 位数字按银行卡号处理；短于该区间的数字不动，避免误伤订单号等。
_BANK_RE = re.compile(r"\b\d{16,19}\b")
# 验证码类：组 1 是“验证码/密码 是/为/:/：”引导语（原样保留），组 2 是待隐去的取值。
_CODE_RE = re.compile(
    r"((?:验证码|校验码|动态码|短信码|密码|口令|pin)\s*(?:是|为|:|：)?\s*)([0-9A-Za-z]{4,12})",
    re.IGNORECASE,
)
# “字段名 + 是/为/:/：”后的值：排除标点与换行，最多 40 字符，避免吞掉整句。
_LABEL_RE = re.compile(
    r"((?:身份证号?|银行卡号?|手机号|电话号码|家庭住址|详细住址|学校班级|班级|病历号?|"
    r"监护人|紧急联系人)\s*(?:是|为|:|：)\s*)([^，。；;！？!?\n]{1,40})"
)


def redact_text(text: str) -> str:
    """Replace high-risk values while keeping the sentence understandable.

    按“证件号 → 电话/手机号 → 银行卡号 → 验证码/口令 → 带标签的敏感字段”
    的顺序替换，先具体后宽泛，避免后一步把前一步留下的占位符再次改写。
    """
    if not text:
        return ""
    value = _ID_RE.sub("[证件号已隐去]", text)
    value = _PHONE_RE.sub("[号码已隐去]", value)
    value = _BANK_RE.sub("[账号已隐去]", value)
    value = _CODE_RE.sub(lambda match: match.group(1) + _PLACEHOLDER, value)
    value = _LABEL_RE.sub(lambda match: match.group(1) + _PLACEHOLDER, value)
    return value


def redact_for_log(text: str, limit: int = 120) -> str:
    """整理成单行日志片段：先脱敏，再把换行折叠为空格并截断到 ``limit``。"""
    value = redact_text(text).replace("\n", " ").strip()
    return value[:limit]


def sensitive_values(text: str) -> set[str]:
    """Values that must not be echoed back (codes, phones, ID and bank numbers).

    返回长度 ≥4 的命中值集合，供上层检查模型是否复述了敏感信息；
    只收集具体取值，不包含“验证码/密码”这类关键词本身。
    """
    values: set[str] = set()
    for pattern in (_ID_RE, _PHONE_RE, _BANK_RE):
        values.update(match.group(0) for match in pattern.finditer(text or ""))
    for match in _CODE_RE.finditer(text or ""):
        values.add(match.group(2))
    return {value for value in values if len(value) >= 4}


def has_personal_identifiers(text: str) -> bool:
    """粗判文本是否含个人身份信息：任一正则命中即为真，否则按关键词兜底。"""
    value = text or ""
    if _ID_RE.search(value) or _PHONE_RE.search(value) or _BANK_RE.search(value):
        return True
    if _CODE_RE.search(value) or _LABEL_RE.search(value):
        return True
    words = (
        "验证码",
        "身份证",
        "银行卡",
        "密码",
        "家庭住址",
        "详细住址",
        "手机号",
        "病历",
        "学校班级",
    )
    return any(word in value for word in words)


def redact_tool_arguments(arguments: object) -> object:
    """Redact string values in a parsed tool argument object.

    递归处理 dict/list 并返回同构的新对象，原始入参保持不变。
    """
    if isinstance(arguments, str):
        return redact_text(arguments)
    if isinstance(arguments, dict):
        return {key: redact_tool_arguments(value) for key, value in arguments.items()}
    if isinstance(arguments, list):
        return [redact_tool_arguments(value) for value in arguments]
    return arguments
