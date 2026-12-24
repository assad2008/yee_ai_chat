"""Split one explicit device action plus one independent content request.

中文职责：只识别首版允许的组合控制——“一个明确设备动作 + 一个独立内容
请求”。引用、翻译、假设和否定不拆分；多个设备修改也不在此处执行。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .device_intent import IntentDecision, detect_device_intent
from .intent import normalize

_QUOTE_MARKS = ("“", "”", "‘", "’", '"', "'", "「", "」", "『", "』")
_META_RE = re.compile(
    r"翻译|英语|英文|怎么说|如果|假如|要是|假设|为什么|什么意思|啥意思|解释|会怎样|怎么办"
)
_CONNECTORS = ("然后", "接着", "并且", "而且", "另外", "顺便", "再")
_SEPARATORS_RE = re.compile(r"[，,。；;]\s*")


@dataclass(frozen=True, slots=True)
class MixedRequest:
    """One validated control clause and the independent content clause."""

    control_text: str
    control_decision: IntentDecision
    content_text: str
    requires_control_success: bool = False


def _strip_connector(text: str) -> str:
    value = text.strip()
    changed = True
    while changed and value:
        changed = False
        for connector in _CONNECTORS:
            if value.startswith(connector) and len(value) > len(connector):
                value = value[len(connector) :].lstrip("，, ")
                changed = True
                break
    return value.strip()


def _conditional_lead(raw: str) -> tuple[str, str] | None:
    """Normalize '调小了再讲，别吵醒人' into an executable volume sentence."""
    match = re.match(
        r"^\s*(?:先)?(?P<lead>(?:把|将)?(?:音量|声音|喇叭)?(?:调|开)(?:小|低|轻)(?:了|一点|一点儿|点儿)?)"
        r"\s*(?:然后|再)\s*(?P<rest>.+)$",
        raw,
    )
    if not match:
        return None
    lead = match.group("lead").strip()
    if not any(word in lead for word in ("音量", "声音", "喇叭")):
        lead = "音量" + lead
    # The deterministic parser accepts "降/调小一点"; normalize a bare ...了.
    lead = re.sub(r"了$", "一点", lead)
    if detect_device_intent(lead).decision != "execute":
        lead = "音量调小一点"
    return lead, match.group("rest").strip()


_DEPENDENCY = re.compile(r"^(?:调小了|调低了|调好了|调整好|成功|调节成功|设置成功|确认成功)(?:以后|之后|后)?(?:才|再)?")
_CANCEL = re.compile(r"算了|取消(?:操作|调整)?|不用调|别(?:再)?(?:调|改|开|关|执行)|不要(?:再)?(?:调|改|开|关|执行)|还是不调|先不调")


def mixed_guard_reply(text: str) -> str:
    """Inspect every clause before any command can be sent."""
    raw = (text or "").strip()
    parts = [p.strip() for p in re.split(r"[，,。；;！？!?]|然后|接着|并且|另外|再", raw) if p.strip()]
    if len(parts) < 2:
        return ""
    if detect_device_intent(parts[0].removeprefix("先")).decision != "execute" and not _conditional_lead(raw):
        return ""
    if _CANCEL.search(raw):
        return "好的，这次不调整设备。"
    for clause in parts[1:]:
        rest = _DEPENDENCY.sub("", _strip_connector(clause))
        if rest and detect_device_intent(rest).decision == "execute":
            return "听到了多个设备操作，请一次说一个。这次没有调整。"
    return ""


def _content_suffix(text: str) -> tuple[str, bool]:
    suffix = _strip_connector(text)
    required = bool(_DEPENDENCY.match(suffix) or re.search(r"别吵醒|不要吵醒", suffix))
    suffix = _strip_connector(_DEPENDENCY.sub("", suffix))
    suffix = re.sub(r"[，,]\s*(?:别|不要)吵醒[^，,。]*[。]?$", "", suffix)
    return suffix, required


def split_control_content(text: str) -> MixedRequest | None:
    """Return a mixed request only when the control clause is explicit and safe."""
    raw = (text or "").strip()
    if not raw or mixed_guard_reply(raw):
        return None
    if any(mark in raw for mark in _QUOTE_MARKS):
        return None
    if _META_RE.search(normalize(raw)):
        return None
    # Already handled as a pure executable control.
    if detect_device_intent(raw).decision == "execute":
        return None

    conditional = _conditional_lead(raw)
    if conditional is not None:
        control_text, rest = conditional
        decision = detect_device_intent(control_text)
        if decision.decision != "execute":
            return None
        content, _ = _content_suffix(rest)
        if content in {"讲", "说"}:
            content = content + "故事"
        if not content:
            return None
        return MixedRequest(
            control_text=control_text,
            control_decision=decision,
            content_text=content,
            requires_control_success=True,
        )

    parts = [part.strip() for part in _SEPARATORS_RE.split(raw) if part.strip()]
    if len(parts) < 2:
        # No punctuation: try a connector split after a complete control clause.
        for connector in ("然后", "接着", "并且", "另外", "再"):
            for match in re.finditer(re.escape(connector), raw):
                prefix = raw[: match.start()].strip().removeprefix("先")
                suffix, required = _content_suffix(raw[match.end() :].strip())
                if not prefix or not suffix:
                    continue
                decision = detect_device_intent(prefix)
                if decision.decision != "execute":
                    continue
                if detect_device_intent(suffix).decision != "chat":
                    return None
                return MixedRequest(
                    control_text=prefix,
                    control_decision=decision,
                    content_text=suffix,
                    requires_control_success=required or raw.startswith("先"),
                )
        return None

    control_text = parts[0].removeprefix("先")
    decision = detect_device_intent(control_text)
    if decision.decision != "execute":
        return None
    content_text, required = _content_suffix(_SEPARATORS_RE.split(raw, maxsplit=1)[1])
    if not content_text or detect_device_intent(content_text).decision not in {"chat"}:
        return None
    return MixedRequest(
        control_text=control_text,
        control_decision=decision,
        content_text=content_text,
        requires_control_success=required or raw.startswith("先"),
    )


__all__ = ["MixedRequest", "mixed_guard_reply", "split_control_content"]
