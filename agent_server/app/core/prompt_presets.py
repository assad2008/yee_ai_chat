"""Read-only registry for the six reviewed role templates.

The previous built-in roles and the ``data/prompt_presets.json`` custom
presets are retired.  They are never listed, selected, concatenated or used as
a fallback.  The file may still exist on an upgraded installation; it is left
untouched for the operator to archive, and the store only records that it is
no longer read.

中文说明：本模块保留旧版的 ``PromptPresetStore`` 接口形态，但底层只剩
``prompt_stages`` 提供的六套只读模板；创建/删除等写接口一律抛错，
避免调用方误以为仍可自定义提示词。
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
    """旧版自定义提示词接口已停用；调用创建/删除入口时抛出。"""

    pass


class PromptPresetStore:
    """Compatibility shell around the fixed stage list.

    实例上的 ``path`` 只用于检测遗留文件是否存在，内容不会被读取或合并；
    所有查询直接委托给 ``prompt_stages``。
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else None
        # 模板本身不可变；保留锁是为了让旧版的并发调用方升级后仍能安全共用实例。
        self._lock = threading.Lock()
        self._legacy_noted = False
        self.note_legacy_file()

    def note_legacy_file(self) -> None:
        """遗留的 prompt_presets.json 只告警一次，内容不读取、不参与组装。"""
        if self._legacy_noted:
            return
        self._legacy_noted = True
        if self.path is not None and self.path.exists():
            logger.warning(
                "legacy prompt presets are retired and will not be loaded: %s",
                self.path,
            )

    def list(self) -> list[dict[str, Any]]:
        """返回六套审核模板的公开只读视图（每次返回新列表）。"""
        return stage_public_list()

    def get(self, stage_id: str) -> dict[str, Any] | None:
        """按 stage_id 取单套模板；未知 id 返回 None，供旧接口据此回 404。"""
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
        """旧版“新建/应用自定义提示词”入口，现已禁用并抛错。"""
        raise PromptPresetError(
            "新版只提供六套审核过的角色模板，不再支持创建或应用自由提示词"
        )

    def delete(self, _preset_id: str) -> bool:
        """旧版“删除模板”入口，现已禁用；内置模板只读。"""
        raise PromptPresetError("新版角色模板为只读，不能删除")
