"""Regenerate app/core/prompt_stages.json from the reviewed design document.

Only the seven ```text``` blocks are read.  Nothing is sent to a model and no
runtime configuration is touched.  Run from the repository root:

    python agent_server/scripts/sync_prompt_stages.py

The runtime validates the generated file again at import time, so a hand edit
that drops a safety section fails fast instead of starting with a weaker
prompt.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DOCUMENT = Path(__file__).resolve().parents[2] / "docs" / "角色模板提示词方案.md"
TARGET = Path(__file__).resolve().parents[1] / "app" / "core" / "prompt_stages.json"
VERSION = "1.2"

STAGES = (
    {
        "id": "stage-general",
        "name": "通用版 · 小艾",
        "description": "无需先报年级，按当前问题和反馈调整讲解深度，适合日常聊天、学习和多人共用",
        "title": "通用版 · 小艾",
    },
    {
        "id": "stage-preschool",
        "name": "学前儿童 · 童趣小艾",
        "description": "通过动物、童话、儿歌式节奏和小游戏，陪孩子观察世界、表达需要、认识感受",
        "title": "学前儿童 · 童趣小艾",
    },
    {
        "id": "stage-primary",
        "name": "小学生 · 成长小艾",
        "description": "陪小学生阅读、数感、独立尝试和习惯养成，按年级跨度调整讲法",
        "title": "小学生 · 成长小艾",
    },
    {
        "id": "stage-junior",
        "name": "初中生 · 知心小艾",
        "description": "陪学生梳理学科概念、中考复习、青春期困惑与同伴关系，尊重表达和个人边界",
        "title": "初中生 · 知心小艾",
    },
    {
        "id": "stage-senior",
        "name": "高中生 · 智慧小艾",
        "description": "深入讲解知识，陪学生复盘考试、制定可执行的计划、探索专业和未来",
        "title": "高中生 · 智慧小艾",
    },
    {
        "id": "stage-university",
        "name": "大学生 · 全能小艾",
        "description": "讨论专业学习、科研写作、实习就业、独立生活、关系和重要选择",
        "title": "大学生 · 全能小艾",
    },
)

SAFETY_TITLES = (
    "所有学段共同遵守的安全护栏",
    "法律与权益",
    "医疗与用药",
    "心理健康与紧急求助",
    "未成年人、隐私与其他风险",
)


def extract_blocks(document: str) -> list[str]:
    document = document.replace("\r\n", "\n")
    matches = re.findall(r"(?ms)^```text\n(.*?)^```[ \t]*$", document)
    if len(matches) != len(STAGES) + 1:
        raise SystemExit(f"expected {len(STAGES) + 1} text blocks, found {len(matches)}")
    return [match.strip() for match in matches]


def main() -> int:
    if not DOCUMENT.exists():
        print(f"document not found: {DOCUMENT}", file=sys.stderr)
        return 2
    blocks = extract_blocks(DOCUMENT.read_text(encoding="utf-8"))
    common = blocks[0]
    if not common.startswith("【身份与交流对象】"):
        raise SystemExit("common prompt does not start with 【身份与交流对象】")
    for title in SAFETY_TITLES:
        if common.count(f"【{title}】") != 1:
            raise SystemExit(f"common prompt is missing or repeats 【{title}】")

    stage_roles = {stage["id"]: None for stage in STAGES}
    for block in blocks[1:]:
        for stage in STAGES:
            if block.startswith(f"【{stage['title']}】"):
                if stage_roles[stage["id"]] is not None:
                    raise SystemExit(f"duplicate role text for {stage['id']}")
                stage_roles[stage["id"]] = block
                break
        else:
            raise SystemExit(f"unrecognised role block: {block[:30]!r}")
    if any(role is None for role in stage_roles.values()):
        raise SystemExit("not every stage has exactly one role block")

    payload = {
        "version": VERSION,
        "common": common,
        "stages": [
            {
                "id": stage["id"],
                "name": stage["name"],
                "description": stage["description"],
                "role": stage_roles[stage["id"]],
            }
            for stage in STAGES
        ],
    }
    for stage in payload["stages"]:
        total = len(common) + 2 + len(stage["role"])
        if total > 4000:
            raise SystemExit(f"{stage['id']} exceeds 4000 chars: {total}")

    TARGET.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {TARGET} ({len(payload['stages'])} stages)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
