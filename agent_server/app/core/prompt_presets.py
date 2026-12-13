"""Read-only registry for the six reviewed role templates.

The previous built-in roles and the ``data/prompt_presets.json`` custom
presets are retired.  They are never listed, selected, concatenated or used as
a fallback.  The file may still exist on an upgraded installation; it is left
untouched for the operator to archive, and the store only records that it is
no longer read.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from .prompt_stages import (
    PROMPT_POLICY_VERSION,
    STAGE_IDS,
    get_stage,
    stage_public_list,
)

logger = logging.getLogger(__name__)


class PromptPresetError(ValueError):
    pass


class PromptPresetStore:
    """Compatibility shell around the fixed stage list."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._legacy_noted = False
        self.note_legacy_file()

    def note_legacy_file(self) -> None:
        if self._legacy_noted:
            return
        self._legacy_noted = True
        if self.path is not None and self.path.exists():
            logger.warning(
                "legacy prompt presets are retired and will not be loaded: %s",
                self.path,
            )

    def list(self) -> list[dict[str, Any]]:
        return stage_public_list()

    def get(self, stage_id: str) -> dict[str, Any] | None:
        value = str(stage_id or "").strip()
        if value not in STAGE_IDS:
            return None
        profile = get_stage(value)
        return {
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

    def create(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise PromptPresetError(
            "新版只提供六套审核过的角色模板，不再支持创建或应用自由提示词"
        )

    def delete(self, _preset_id: str) -> bool:
        raise PromptPresetError("新版角色模板为只读，不能删除")
