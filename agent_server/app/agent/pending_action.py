"""One-turn pending confirmation bound to an owner, object version and clock.

中文职责：把“换成乘法”这类会清空进度的操作收敛为唯一一个可确认动作，
绑定当前使用者、原局版本、完整参数与单调时钟截止时间；确认只能消费一次。
本模块只做内存状态与输入分类，不执行任何工具或设备动作。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .intent import normalize

PENDING_ACTION_TTL_S = 30.0


@dataclass(slots=True)
class PendingAction:
    """The only action the user may confirm during the current short window."""

    id: str
    tool_name: str
    intent: str
    arguments: dict[str, Any]
    owner_key: str
    expected_version: int
    expires_at: float
    prompt: str
    created_at: float = field(default_factory=time.monotonic)

    def valid(
        self,
        *,
        owner_key: str,
        current_version: int | None = None,
        now: float | None = None,
    ) -> bool:
        moment = time.monotonic() if now is None else now
        if not self.owner_key or self.owner_key != owner_key:
            return False
        if moment >= self.expires_at:
            return False
        if current_version is not None and int(current_version) != int(self.expected_version):
            return False
        return True

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool_name": self.tool_name,
            "intent": self.intent,
            "arguments": dict(self.arguments),
            "expected_version": self.expected_version,
            "expires_at": self.expires_at,
            "prompt": self.prompt,
        }


def create_pending_action(
    tool_name: str,
    intent: str,
    arguments: dict[str, Any],
    *,
    owner_key: str,
    expected_version: int,
    prompt: str,
    ttl_s: float = PENDING_ACTION_TTL_S,
    now: float | None = None,
) -> PendingAction:
    moment = time.monotonic() if now is None else now
    return PendingAction(
        id=f"pending-{uuid4().hex[:12]}",
        tool_name=str(tool_name),
        intent=str(intent),
        arguments=dict(arguments),
        owner_key=str(owner_key),
        expected_version=int(expected_version),
        expires_at=moment + max(1.0, float(ttl_s)),
        prompt=str(prompt),
        created_at=moment,
    )


_CONFIRM_RE = re.compile(
    r"(?:好|好的|好吧|好呀|好哒|嗯|嗯嗯|行|行吧|可以|可以的|确定|确认|没问题|对|对的|是的|"
    r"开始吧|重开吧|换吧|重新开始吧|就这样|就这么办|好开始吧|好的开始吧|嗯开始吧|"
    r"可以开始|可以开始吧|确定开始|确定开始吧|对开始吧)(?:吧|呀|啊|啦)?"
)
_DENY_RE = re.compile(
    r"(?:算了|算了吧|不了|先不了|先不要|先不用|不用了|不用|不要了|取消|取消吧|"
    r"不换了|不重开|不开始|不玩了|先别|等等|等一下|等一下再说|好像不对|不对|不对吧|"
    r"还是算了|还是算了吧|别了|不要|不)"
)
_CORRECTION_CUE_RE = re.compile(
    r"^(?:不对|哎呀|哦|噢|嗯|那)?"
    r"(?:(?:不是|别弄成|不要)?(?:加法|减法|乘法|除法|混合)?)?"
    r"(?:我说的是|我是说|我指的是|应该是|换回|换成|改成|改回|(?<!不)是)"
    r"(加法|减法|乘法|除法|混合)(?:题|练习)?(?:吧)?$"
)
_TOPIC_ONLY_RE = re.compile(
    r"^(?:那)?(加法|减法|乘法|除法|混合)(?:题|练习)?(?:吧)?$"
)
_TOPIC_WORDS = {
    "加法": "add",
    "减法": "sub",
    "乘法": "mul",
    "除法": "div",
    "混合": "mixed",
}


def classify_pending_input(text: str) -> str:
    """Classify an utterance while a pending confirmation exists.

    Returns ``confirm``, ``deny``, ``correction`` or ``other``.  Matching is
    intentionally whole-sentence: "好像不对" must never pass as "好".
    """
    value = normalize(text)
    if not value:
        return "other"
    if _CORRECTION_CUE_RE.fullmatch(value) or _TOPIC_ONLY_RE.fullmatch(value):
        return "correction"
    if _DENY_RE.fullmatch(value):
        return "deny"
    if _CONFIRM_RE.fullmatch(value):
        return "confirm"
    return "other"


def parse_quiz_topic_correction(text: str) -> str | None:
    """Return the corrected quiz topic, or None when the phrase is not a correction."""
    value = normalize(text)
    match = _CORRECTION_CUE_RE.fullmatch(value) or _TOPIC_ONLY_RE.fullmatch(value)
    if not match:
        return None
    return _TOPIC_WORDS.get(match.group(1))


__all__ = [
    "PENDING_ACTION_TTL_S",
    "PendingAction",
    "classify_pending_input",
    "create_pending_action",
    "parse_quiz_topic_correction",
]
