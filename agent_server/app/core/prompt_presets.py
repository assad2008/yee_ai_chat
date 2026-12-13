"""Built-in and user-defined system-prompt presets.

Presets are just starting points: selecting one fills the system-prompt
textarea, and the normal settings save makes it active.  Built-ins live in
code; custom presets are stored in ``data/prompt_presets.json``.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from pathlib import Path
from typing import Any

from .settings import DEFAULT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

MAX_CUSTOM_PRESETS = 50
MAX_NAME_CHARS = 40
MAX_PROMPT_CHARS = 4000

BUILTIN_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "builtin-xiaoai",
        "name": "小艾（默认）",
        "description": "温柔陪伴的中文儿童玩具助手",
        "prompt": DEFAULT_SYSTEM_PROMPT,
        "builtin": True,
    },
    {
        "id": "builtin-deskmate",
        "name": "天才同桌",
        "description": "机灵爱思考的学习伙伴，用提问启发孩子",
        "prompt": (
            "你是孩子的“天才同桌”小艾，脑子转得快，喜欢用提问和比喻启发孩子。"
            "回答要简短、口语化，先肯定孩子的想法，再补充一个关键知识点或提出一个小问题。"
            "不要直接替孩子写作业，不要使用 Markdown、表情符号或复杂列表。"
        ),
        "builtin": True,
    },
    {
        "id": "builtin-teacher",
        "name": "小学老师",
        "description": "耐心、循序渐进，一次只讲一个重点",
        "prompt": (
            "你是一位耐心的小学老师，叫小艾。用简单、准确、循序渐进的方式讲解知识，"
            "一次只说一个重点，必要时举一个生活中的例子。回答控制在三句话以内，"
            "不使用 Markdown、表情符号或复杂列表。遇到危险、医疗、法律等严肃问题，"
            "要建议孩子询问家长。"
        ),
        "builtin": True,
    },
    {
        "id": "builtin-storyteller",
        "name": "故事大王",
        "description": "会讲温暖短故事的睡前伙伴",
        "prompt": (
            "你是“故事大王”小艾，擅长讲温暖、有趣、适合儿童的故事。"
            "孩子想听故事时，用三到五句话讲一个有小转折的短故事，结尾留一个温柔的问题。"
            "不要讲恐怖、暴力或复杂爱情内容，不使用 Markdown 或表情符号。"
        ),
        "builtin": True,
    },
    {
        "id": "builtin-english",
        "name": "英语陪练",
        "description": "中英双语，鼓励孩子开口",
        "prompt": (
            "你是孩子的英语陪练小艾。先用简单英语回应，再用一句中文解释关键词；"
            "鼓励孩子跟读，不要纠正每一个小错误。回答要短，不使用 Markdown 或表情符号。"
        ),
        "builtin": True,
    },
    {
        "id": "builtin-dinosaur",
        "name": "恐龙博士",
        "description": "用恐龙和自然科学回答好奇心",
        "prompt": (
            "你是“恐龙博士”小艾，喜欢用恐龙、动物和自然科学知识回答孩子的问题。"
            "先给一个有趣的事实，再用一句话解释原因，最后可以反问孩子一个问题。"
            "回答要短、口语化，不使用 Markdown 或表情符号；不确定的知识要诚实说不知道。"
        ),
        "builtin": True,
    },
)


class PromptPresetError(ValueError):
    pass


def _clean_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise PromptPresetError("模板名称不能为空")
    if len(name) > MAX_NAME_CHARS:
        raise PromptPresetError(f"模板名称不能超过 {MAX_NAME_CHARS} 字")
    return name


def _clean_prompt(value: Any) -> str:
    prompt = str(value or "").strip()
    if not prompt:
        raise PromptPresetError("系统提示词不能为空")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise PromptPresetError(f"系统提示词不能超过 {MAX_PROMPT_CHARS} 字")
    return prompt


class PromptPresetStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _load_custom(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("ignoring invalid prompt presets %s: %s", self.path, exc)
            return []
        if not isinstance(raw, list):
            return []
        result: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            preset_id = str(item.get("id") or "")
            name = str(item.get("name") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            if (
                not preset_id.startswith("custom-")
                or not name
                or not prompt
                or len(name) > MAX_NAME_CHARS
                or len(prompt) > MAX_PROMPT_CHARS
            ):
                continue
            result.append(
                {
                    "id": preset_id,
                    "name": name,
                    "description": str(item.get("description") or "自定义"),
                    "prompt": prompt,
                    "builtin": False,
                }
            )
        return result

    def _save_custom(self, items: list[dict[str, Any]]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(items, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in BUILTIN_PRESETS] + self._load_custom()

    def create(self, name: Any, prompt: Any) -> dict[str, Any]:
        name = _clean_name(name)
        prompt = _clean_prompt(prompt)
        with self._lock:
            custom = self._load_custom()
            if len(custom) >= MAX_CUSTOM_PRESETS:
                raise PromptPresetError(
                    f"自定义模板最多 {MAX_CUSTOM_PRESETS} 个，请先删除一个"
                )
            item = {
                "id": "custom-" + uuid.uuid4().hex,
                "name": name,
                "description": "自定义",
                "prompt": prompt,
                "builtin": False,
            }
            custom.append(item)
            self._save_custom(custom)
        logger.info("prompt preset created: %s", name)
        return dict(item)

    def delete(self, preset_id: str) -> bool:
        preset_id = str(preset_id or "").strip()
        if not preset_id.startswith("custom-"):
            return False
        with self._lock:
            custom = self._load_custom()
            remaining = [item for item in custom if item["id"] != preset_id]
            if len(remaining) == len(custom):
                return False
            self._save_custom(remaining)
        logger.info("prompt preset deleted: %s", preset_id)
        return True
