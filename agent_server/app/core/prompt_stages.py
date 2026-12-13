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
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_PATH = Path(__file__).with_name("prompt_stages.json")

MAX_PROMPT_CHARS = 4000
SAFETY_TITLES = (
    "所有学段共同遵守的安全护栏",
    "法律与权益",
    "医疗与用药",
    "心理健康与紧急求助",
    "未成年人、隐私与其他风险",
)


class StagePromptError(ValueError):
    """The reviewed prompt set is missing or inconsistent."""


@dataclass(frozen=True, slots=True)
class StageProfile:
    id: str
    name: str
    description: str
    role: str

    @property
    def prompt(self) -> str:
        return _compose(self.id)

    @property
    def chars(self) -> int:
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
            raise StagePromptError(f"stage {stage_id} role body looks truncated")
        if len(common) + 2 + len(role) > MAX_PROMPT_CHARS:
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


PROMPT_POLICY_VERSION, COMMON_PROMPT, STAGE_PROFILES = _load()
STAGE_IDS = frozenset(profile.id for profile in STAGE_PROFILES)
DEFAULT_STAGE_ID = "stage-general"
if DEFAULT_STAGE_ID not in STAGE_IDS:
    raise StagePromptError("default stage is missing")
_PROFILE_BY_ID = {profile.id: profile for profile in STAGE_PROFILES}
_STAGE_BY_NAME = {profile.name: profile for profile in STAGE_PROFILES}


@lru_cache(maxsize=8)
def _compose(stage_id: str) -> str:
    profile = _PROFILE_BY_ID.get(stage_id)
    if profile is None:
        profile = _PROFILE_BY_ID[DEFAULT_STAGE_ID]
    return COMMON_PROMPT + "\n\n" + profile.role


def get_stage(stage_id: Any) -> StageProfile:
    """Return a profile, falling back to the general stage for unknown input."""
    value = str(stage_id or "").strip()
    return _PROFILE_BY_ID.get(value, _PROFILE_BY_ID[DEFAULT_STAGE_ID])


def require_stage(stage_id: Any) -> StageProfile:
    """Return a profile or raise; used for writes that must not be guessed."""
    value = str(stage_id or "").strip()
    profile = _PROFILE_BY_ID.get(value)
    if profile is None and value in _STAGE_BY_NAME:
        # Accept a display name only at the migration boundary.
        profile = _STAGE_BY_NAME[value]
    if profile is None:
        raise StagePromptError(f"unknown stage id: {value!r}")
    return profile


def normalize_stage_id(stage_id: Any, default: str = DEFAULT_STAGE_ID) -> str:
    value = str(stage_id or "").strip()
    return value if value in STAGE_IDS else default


def compose_stage_prompt(stage_id: Any) -> str:
    return _compose(require_stage(stage_id).id)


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
    """Read-only copies for the admin/device APIs."""
    return [dict(item) for item in _public_stages()]
