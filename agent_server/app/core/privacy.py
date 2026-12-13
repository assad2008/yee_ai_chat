"""Minimal, local redaction for transcripts and tool arguments.

The service keeps only what it needs for the current turn: logs, stored
messages and tool arguments must not carry verification codes, phone numbers,
ID numbers, full addresses or medical records.  The raw audio has already gone
to cloud ASR, which is a separate data flow and cannot be undone here.
"""
from __future__ import annotations

import re

_PLACEHOLDER = "[已隐去]"

_ID_RE = re.compile(r"\b[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx]\b")
_PHONE_RE = re.compile(r"\b(?:1[3-9]\d{9}|0\d{2,3}-?\d{7,8})\b")
_BANK_RE = re.compile(r"\b\d{16,19}\b")
_CODE_RE = re.compile(
    r"((?:验证码|校验码|动态码|短信码|密码|口令|pin)\s*(?:是|为|:|：)?\s*)([0-9A-Za-z]{4,12})",
    re.IGNORECASE,
)
_LABEL_RE = re.compile(
    r"((?:身份证号?|银行卡号?|手机号|电话号码|家庭住址|详细住址|学校班级|班级|病历号?|"
    r"监护人|紧急联系人)\s*(?:是|为|:|：)\s*)([^，。；;！？!?\n]{1,40})"
)


def redact_text(text: str) -> str:
    """Replace high-risk values while keeping the sentence understandable."""
    if not text:
        return ""
    value = _ID_RE.sub("[证件号已隐去]", text)
    value = _PHONE_RE.sub("[号码已隐去]", value)
    value = _BANK_RE.sub("[账号已隐去]", value)
    value = _CODE_RE.sub(lambda match: match.group(1) + _PLACEHOLDER, value)
    value = _LABEL_RE.sub(lambda match: match.group(1) + _PLACEHOLDER, value)
    return value


def redact_for_log(text: str, limit: int = 120) -> str:
    value = redact_text(text).replace("\n", " ").strip()
    return value[:limit]


def sensitive_values(text: str) -> set[str]:
    """Values that must not be echoed back (codes, phones, ID and bank numbers)."""
    values: set[str] = set()
    for pattern in (_ID_RE, _PHONE_RE, _BANK_RE):
        values.update(match.group(0) for match in pattern.finditer(text or ""))
    for match in _CODE_RE.finditer(text or ""):
        values.add(match.group(2))
    return {value for value in values if len(value) >= 4}


def has_personal_identifiers(text: str) -> bool:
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
    """Redact string values in a parsed tool argument object."""
    if isinstance(arguments, str):
        return redact_text(arguments)
    if isinstance(arguments, dict):
        return {key: redact_tool_arguments(value) for key, value in arguments.items()}
    if isinstance(arguments, list):
        return [redact_tool_arguments(value) for value in arguments]
    return arguments
