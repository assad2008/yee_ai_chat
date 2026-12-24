"""Read-only catalog and validation report for phase-two content resources."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from . import culture
from .english_data import SCENARIOS, VOCABULARY

_CJK4 = re.compile(r"^[\u4e00-\u9fff]{4}$")
RESOURCE_VERSION = "phase2-2026-12-23"


def _preview(items: list[dict], keys: tuple[str, ...], limit: int = 3) -> list[dict]:
    return [
        {key: item.get(key) for key in keys if key in item}
        for item in items[:limit]
    ]


def _validation(issues: list[str]) -> dict[str, Any]:
    return {"ok": not issues, "issue_count": len(issues), "issues": issues[:50]}


def _poem_report() -> tuple[list[str], dict]:
    items = [dict(item) for item in culture.all_items("poem")]
    issues: list[str] = []
    exact: Counter[tuple] = Counter()
    titles: Counter[str] = Counter()
    for index, item in enumerate(items):
        title = str(item.get("title") or "").strip()
        author = str(item.get("author") or "").strip()
        lines = item.get("lines")
        titles[title] += 1
        if not title:
            issues.append(f"poem[{index}] 缺少标题")
        if not author:
            issues.append(f"poem[{index}] 缺少作者")
        if not isinstance(lines, list) or not lines or not all(
            isinstance(line, str) and line.strip() for line in lines
        ):
            issues.append(f"poem[{index}] 正文为空或格式错误")
            lines = lines if isinstance(lines, list) else []
        exact[(title, author, tuple(lines[:1]))] += 1
    for key, count in exact.items():
        if count > 1:
            issues.append(f"诗词重复条目：{key[0]}（{key[1]}）×{count}")
    duplicates = sorted(title for title, count in titles.items() if count > 1)
    report = {
        "kind": "poem",
        "label": "古诗词",
        "status": "builtin_reviewed",
        "count": len(items),
        "same_title_groups": duplicates,
        "duplicate_exact_entries": sum(c - 1 for c in exact.values() if c > 1),
        "validation": _validation(issues),
        "preview": _preview(
            items, ("title", "author", "dynasty"), 5
        ),
    }
    return issues, report


def _idiom_report() -> tuple[list[str], dict]:
    from ..agent.activities.idiom import chain_entries, chain_library_stats

    original = [dict(item) for item in culture.all_items("idiom")]
    chain = [dict(item) for item in chain_entries()]
    issues: list[str] = []
    seen: Counter[str] = Counter()
    for source, items in (("culture", original), ("chain", chain)):
        for index, item in enumerate(items):
            word = str(item.get("idiom") or "").strip()
            seen[word] += 1
            if not _CJK4.fullmatch(word):
                issues.append(f"{source}[{index}] 不是四字成语：{word!r}")
            if not str(item.get("meaning") or "").strip():
                issues.append(f"{source}[{index}] {word} 缺少释义")
            if source == "chain" and not str(item.get("pinyin") or "").strip():
                issues.append(f"{source}[{index}] {word} 缺少拼音")
    duplicates = [word for word, count in seen.items() if not word or count > 1]
    # Keep the original dataset and curated chain separately; overlap is allowed
    # only when the normalized word and meaning are consistent.
    for word in duplicates:
        if word:
            issues.append(f"词库重复条目：{word}")
    stats = chain_library_stats()
    if not stats["ready"]:
        issues.append("接龙词库未达到随机连续开局条件")
    report = {
        "kind": "idiom",
        "label": "成语与接龙词库",
        "status": "builtin_reviewed",
        "count": len(seen),
        "story_count": len(original),
        "chain": stats,
        "idempotent_keys": ["idiom"],
        "validation": _validation(issues),
        "preview": _preview(
            chain or original, ("idiom", "pinyin", "meaning"), 5
        ),
    }
    return issues, report


def _story_report() -> tuple[list[str], dict]:
    items = [dict(item) for item in culture.all_items("story")]
    issues: list[str] = []
    titles: Counter[str] = Counter()
    for index, item in enumerate(items):
        title = str(item.get("title") or "").strip()
        titles[title] += 1
        if not title:
            issues.append(f"story[{index}] 缺少标题")
        for key in ("story", "moral"):
            if not str(item.get(key) or "").strip():
                issues.append(f"story[{index}] 缺少 {key}")
    for title, count in titles.items():
        if title and count > 1:
            issues.append(f"故事重复标题：{title} ×{count}")
    return issues, {
        "kind": "story",
        "label": "睡前故事",
        "status": "builtin_reviewed",
        "count": len(items),
        "validation": _validation(issues),
        "preview": _preview(items, ("title", "tags"), 5),
    }


def _riddle_report() -> tuple[list[str], dict]:
    from ..agent.activities.riddle import RIDDLES

    items = [dict(item) for item in RIDDLES]
    issues: list[str] = []
    ids: Counter[str] = Counter()
    answers: Counter[str] = Counter()
    for item in items:
        rid = str(item.get("id") or "")
        answer = str(item.get("answer") or "")
        ids[rid] += 1
        answers[answer] += 1
        for key in ("clue", "answer", "hint", "explanation"):
            if not str(item.get(key) or "").strip():
                issues.append(f"riddle {rid or '?'} 缺少 {key}")
        if not item.get("aliases"):
            issues.append(f"riddle {rid or '?'} 缺少可接受别名")
    for rid, count in ids.items():
        if not rid or count > 1:
            issues.append(f"谜语 ID 重复或为空：{rid!r}")
    for answer, count in answers.items():
        if answer and count > 1:
            issues.append(f"谜语答案重复：{answer} ×{count}")
    return issues, {
        "kind": "riddle",
        "label": "谜语",
        "status": "builtin_reviewed",
        "count": len(items),
        "validation": _validation(issues),
        "preview": _preview(items, ("id", "clue", "answer"), 5),
    }


def _english_report() -> tuple[list[str], dict]:
    issues: list[str] = []
    for scenario_id, item in SCENARIOS.items():
        for key in ("title", "role", "goal"):
            if not str(item.get(key) or "").strip():
                issues.append(f"english.{scenario_id} 缺少 {key}")
        steps = item.get("steps")
        if not isinstance(steps, list) or not steps:
            issues.append(f"english.{scenario_id} 缺少 steps")
            continue
        for index, step in enumerate(steps):
            for key in ("prompt", "translation", "accept", "hint", "example"):
                if not step.get(key):
                    issues.append(f"english.{scenario_id}.steps[{index}] 缺少 {key}")
    seen_words: Counter[str] = Counter()
    for index, item in enumerate(VOCABULARY):
        word = str(item.get("word") or "").strip().lower()
        seen_words[word] += 1
        if not word or not re.fullmatch(r"[a-z][a-z '-]*", word):
            issues.append(f"vocabulary[{index}] 单词格式错误：{word!r}")
        for key in ("zh", "level", "example"):
            if not str(item.get(key) or "").strip():
                issues.append(f"vocabulary[{index}] 缺少 {key}")
        if item.get("level") not in {"easy", "medium", "hard"}:
            issues.append(f"vocabulary[{index}] level 非法")
    for word, count in seen_words.items():
        if word and count > 1:
            issues.append(f"单词重复：{word} ×{count}")
    report = {
        "kind": "english",
        "label": "英语情景与单词",
        "status": "builtin_reviewed",
        "count": len(SCENARIOS) + len(VOCABULARY),
        "scenarios": [
            {
                "id": key,
                "title": value["title"],
                "role": value["role"],
                "steps": len(value["steps"]),
            }
            for key, value in SCENARIOS.items()
        ],
        "vocabulary_count": len(VOCABULARY),
        "validation": _validation(issues),
        "preview": _preview(
            [dict(item) for item in VOCABULARY], ("word", "zh", "level"), 5
        ),
    }
    return issues, report


def content_resource_catalog() -> dict[str, Any]:
    """Return all reviewed built-in resources with deterministic validation results."""
    reports: list[dict[str, Any]] = []
    all_issues: list[str] = []
    for reporter in (
        _poem_report,
        _idiom_report,
        _story_report,
        _riddle_report,
        _english_report,
    ):
        issues, report = reporter()
        all_issues.extend(issues)
        reports.append(report)
    return {
        "resource_version": RESOURCE_VERSION,
        "status": "builtin_reviewed",
        "editable": False,
        "note": "当前阶段提供内置审核资源的预览、格式校验与重复/同名检查；发布与回退沿用代码版本。",
        "resources": reports,
        "summary": {
            "types": len(reports),
            "items": sum(int(item.get("count") or 0) for item in reports if item.get("kind") != "idiom"),
            "validation_ok": not all_issues,
            "issue_count": len(all_issues),
        },
    }


__all__ = ["RESOURCE_VERSION", "content_resource_catalog"]
