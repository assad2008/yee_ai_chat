"""The six reviewed role templates.

A prompt is assembled from exactly one shared policy body and exactly one
role body: ``common + "\\n\\n" + role``.  The shared part contains the safety
guardrails and is never optional; the six roles differ only in audience,
wording and depth.

``prompt_stages.json`` is generated from ``docs/角色模板提示词方案.md`` by
``scripts/sync_prompt_stages.py``.  This module validates the content again at
import time so a truncated or hand-edited file cannot silently weaken the
policy, and it is the only source the runtime reads.  Legacy free-form prompts
and custom preset files are not consulted anywhere.

中文说明：六套模板共用一份安全护栏正文，角色正文只负责人群、语气与深度，
两者之间以空行分隔后组成最终提示词；长度上限见 ``MAX_PROMPT_CHARS``。
导入时即校验 JSON，坏文件直接抛错，避免被截断的模板静默削弱策略。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_PATH = Path(__file__).with_name("prompt_stages.json")

# 组合后提示词的上限（字符数）；超出说明模板被误扩，导入阶段即失败。
MAX_PROMPT_CHARS = 4000
# 共享正文必须各出现且仅出现一次的安全小节标题。
SAFETY_TITLES = (
    "所有学段共同遵守的安全护栏",
    "法律与权益",
    "医疗与用药",
    "心理健康与紧急求助",
    "未成年人、隐私与其他风险",
)


class StagePromptError(ValueError):
    """The reviewed prompt set is missing or inconsistent.

    审核过的提示词集缺失或不一致时抛出，通常发生在模块导入阶段。
    """


@dataclass(frozen=True, slots=True)
class StageProfile:
    """单套角色模板的元数据；提示词本体由共享正文与 ``role`` 组合得到。"""

    id: str
    name: str
    description: str
    role: str

    @property
    def prompt(self) -> str:
        """最终系统提示词：共享安全正文 + 空行 + 角色正文（按模板缓存）。"""
        return _compose(self.id)

    @property
    def chars(self) -> int:
        """提示词字符数，供管理端展示与模板长度核对。"""
        return len(self.prompt)


def _load() -> tuple[str, str, tuple[StageProfile, ...]]:
    try:
        raw = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StagePromptError(f"cannot read {_DATA_PATH.name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise StagePromptError("prompt data root must be an object")
    version = str(raw.get("version") or "").strip()
    common = str(raw.get("common") or "").strip()
    items = raw.get("stages")
    if not version or not common or not isinstance(items, list) or len(items) != 6:
        raise StagePromptError("prompt data must contain a version, common body and six stages")

    if not common.startswith("【身份与交流对象】"):
        # 共享正文必须以下列身份段落开头，否则视为模板顺序被破坏。
        raise StagePromptError("shared prompt must start with 【身份与交流对象】")
    for title in SAFETY_TITLES:
        if common.count(f"【{title}】") != 1:
            raise StagePromptError(f"shared safety section is missing or duplicated: {title}")

    profiles: list[StageProfile] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise StagePromptError("stage entry must be an object")
        stage_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        description = str(item.get("description") or "").strip()
        role = str(item.get("role") or "").strip()
        if not stage_id.startswith("stage-") or stage_id in seen:
            raise StagePromptError(f"invalid or duplicate stage id: {stage_id!r}")
        if not name or not description or not role:
            raise StagePromptError(f"stage {stage_id} is missing metadata")
        if not role.startswith(f"【{name}】"):
            raise StagePromptError(f"stage {stage_id} role title does not match its name")
        if role.count("【") < 4:
            # 角色正文至少含 4 个【】小节标题，少于此数通常意味着文件被截断。
            raise StagePromptError(f"stage {stage_id} role body looks truncated")
        if len(common) + 2 + len(role) > MAX_PROMPT_CHARS:
            # 加 2 是拼接时插入的空行长度，这里校验的是最终提示词长度。
            raise StagePromptError(f"stage {stage_id} prompt exceeds {MAX_PROMPT_CHARS} chars")
        seen.add(stage_id)
        profiles.append(
            StageProfile(
                id=stage_id,
                name=name,
                description=description,
                role=role,
            )
        )
    return version, common, tuple(profiles)


# 导入即加载并校验模板：配置错误应让服务启动失败，而不是运行中途才发现。
PROMPT_POLICY_VERSION, COMMON_PROMPT, STAGE_PROFILES = _load()
STAGE_IDS = frozenset(profile.id for profile in STAGE_PROFILES)
# 未指定或指定了非法 stage 时的兜底模板。
DEFAULT_STAGE_ID = "stage-general"
if DEFAULT_STAGE_ID not in STAGE_IDS:
    raise StagePromptError("default stage is missing")
_PROFILE_BY_ID = {profile.id: profile for profile in STAGE_PROFILES}
_STAGE_BY_NAME = {profile.name: profile for profile in STAGE_PROFILES}


# 组合结果按 stage_id 缓存（最多 8 条），提示词在进程生命周期内不变。
@lru_cache(maxsize=8)
def _compose(stage_id: str) -> str:
    profile = _PROFILE_BY_ID.get(stage_id)
    if profile is None:
        profile = _PROFILE_BY_ID[DEFAULT_STAGE_ID]
    return COMMON_PROMPT + "\n\n" + profile.role


def get_stage(stage_id: Any) -> StageProfile:
    """Return a profile, falling back to the general stage for unknown input.

    未知输入不抛错，直接回落到默认通用模板，保证运行时始终有提示词可用。
    """
    value = str(stage_id or "").strip()
    return _PROFILE_BY_ID.get(value, _PROFILE_BY_ID[DEFAULT_STAGE_ID])


def require_stage(stage_id: Any) -> StageProfile:
    """Return a profile or raise; used for writes that must not be guessed.

    迁移期额外接受模板显示名（见下方兼容分支）；其余未知输入抛
    ``StagePromptError``，写入路径不做静默猜测。
    """
    value = str(stage_id or "").strip()
    profile = _PROFILE_BY_ID.get(value)
    if profile is None and value in _STAGE_BY_NAME:
        # Accept a display name only at the migration boundary.
        profile = _STAGE_BY_NAME[value]
    if profile is None:
        raise StagePromptError(f"unknown stage id: {value!r}")
    return profile


def normalize_stage_id(stage_id: Any, default: str = DEFAULT_STAGE_ID) -> str:
    """把任意输入归一成合法 stage_id；非法值回落到 ``default``。"""
    value = str(stage_id or "").strip()
    return value if value in STAGE_IDS else default


def compose_stage_prompt(stage_id: Any) -> str:
    """组装指定模板的最终提示词；未知 stage_id 抛 ``StagePromptError``。"""
    return _compose(require_stage(stage_id).id)


# 公开视图只组装一次，避免管理端每次请求都重复拼接提示词。
@lru_cache(maxsize=1)
def _public_stages() -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "id": profile.id,
            "name": profile.name,
            "description": profile.description,
            "prompt": profile.prompt,
            "chars": profile.chars,
            "policy_version": PROMPT_POLICY_VERSION,
            "builtin": True,
            "read_only": True,
            "stage_id": profile.id,
        }
        for profile in STAGE_PROFILES
    )


def stage_public_list() -> list[dict[str, Any]]:
    """Read-only copies for the admin/device APIs.

    每条记录做浅拷贝，调用方修改返回结构不会污染模块级缓存。
    """
    return [dict(item) for item in _public_stages()]
