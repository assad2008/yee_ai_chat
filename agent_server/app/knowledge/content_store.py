"""Versioned, validated draft→review→publish store for phase-two resources.

Built-in reviewed resources stay in the immutable code datasets.  This store
holds administrator-authored additions and their publication history in a
small JSON file.  Publishing is append/replace by a stable resource ID and
creates a full immutable snapshot per kind, so rollback is deterministic and
does not depend on browser state.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RESOURCE_KINDS = ("poem", "idiom", "story", "riddle", "english", "knowledge")
RESOURCE_LABELS = {
    "poem": "古诗词",
    "idiom": "成语",
    "story": "故事",
    "riddle": "谜语",
    "english": "英语单词",
    "knowledge": "百科题库",
}
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 '-]{0,39}$")
_CJK4 = re.compile(r"^[\u4e00-\u9fff]{4}$")


class ContentResourceError(ValueError):
    """A user-safe content workflow error (invalid payload or transition)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value: Any, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def _norm(value: Any) -> str:
    return re.sub(r"[\s，。！？、,.!?;；:：\"“”‘’《》()（）]", "", str(value or "")).lower()


def validate_resource(
    kind: str,
    data: dict[str, Any],
    *,
    resource_id: str = "",
    builtin_keys: set[tuple] | None = None,
    existing_keys: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate one resource against its kind rules and duplicate keys.

    ``existing_keys`` maps a kind-specific stable key to resource ID; the
    current draft's own ID is ignored so editing is not reported as duplicate.
    """
    kind = str(kind or "").strip().lower()
    if kind not in RESOURCE_KINDS:
        raise ContentResourceError("不支持的内容资源类型。")
    if not isinstance(data, dict):
        raise ContentResourceError("资源内容必须是一个对象。")
    data = copy.deepcopy(data)
    issues: list[str] = []
    warnings: list[str] = []
    key: tuple | None = None
    builtin = builtin_keys or set()

    if kind == "poem":
        title = _text(data.get("title"), 80)
        author = _text(data.get("author"), 40)
        lines = data.get("lines")
        if not title:
            issues.append("诗词缺少标题。")
        if not author:
            issues.append("诗词缺少作者。")
        if not isinstance(lines, list) or not lines or any(
            not _text(line) for line in lines
        ):
            issues.append("诗词正文必须是至少一行非空文本。")
            lines = []
        data["title"], data["author"] = title, author
        data["lines"] = [_text(line, 120) for line in lines[:80]]
        if title and author and data["lines"]:
            key = ("poem", _norm(title), _norm(author), _norm(data["lines"][0]))
        if not _text(data.get("translation")):
            warnings.append("尚未填写译文，完成讲解时只能使用原诗。")
    elif kind == "idiom":
        word = _text(data.get("idiom"), 8)
        meaning = _text(data.get("meaning"), 300)
        pinyin = _text(data.get("pinyin"), 100)
        if not _CJK4.fullmatch(word):
            issues.append("成语必须是四个汉字。")
        if not meaning:
            issues.append("成语缺少释义。")
        if not pinyin:
            issues.append("成语缺少拼音。")
        data["idiom"], data["meaning"], data["pinyin"] = word, meaning, pinyin
        if word:
            key = ("idiom", word)
    elif kind == "story":
        title = _text(data.get("title"), 80)
        story = _text(data.get("story"), 4000)
        if not title:
            issues.append("故事缺少标题。")
        if not story:
            issues.append("故事正文不能为空。")
        data["title"], data["story"] = title, story
        data["moral"] = _text(data.get("moral"), 300)
        data["tags"] = [_text(tag, 20) for tag in list(data.get("tags") or [])[:10] if _text(tag)]
        if title:
            key = ("story", _norm(title))
    elif kind == "riddle":
        clue = _text(data.get("clue"), 300)
        answer = _text(data.get("answer"), 50)
        for name in ("hint", "explanation"):
            if not _text(data.get(name)):
                issues.append(f"谜语缺少 {name}。")
        if not clue or not answer:
            issues.append("谜语必须包含谜面和答案。")
        aliases = data.get("aliases")
        if not isinstance(aliases, list) or not [_text(a) for a in aliases if _text(a)]:
            issues.append("谜语缺少可接受别名。")
            aliases = []
        data["clue"], data["answer"] = clue, answer
        data["aliases"] = [_text(item, 30) for item in aliases[:20] if _text(item)]
        if answer:
            key = ("riddle", _norm(answer))
        if data.get("id") is not None and not _RESOURCE_ID_RE.match(str(data["id"])):
            issues.append("谜语 ID 格式不正确。")
    elif kind == "english":
        word = _text(data.get("word"), 40).lower()
        if not _WORD_RE.match(word):
            issues.append("英文单词格式不正确。")
        for name in ("zh", "example"):
            if not _text(data.get(name)):
                issues.append(f"单词缺少 {name}。")
        if data.get("level") not in {"easy", "medium", "hard"}:
            issues.append("单词 level 必须是 easy/medium/hard。")
            data["level"] = "easy"
        data["word"] = word
        data["zh"] = _text(data.get("zh"), 100)
        data["example"] = _text(data.get("example"), 300)
        if word:
            key = ("english", word)
    else:  # knowledge / encyclopedia
        question = _text(data.get("question"), 300)
        answer = data.get("answer")
        explanation = _text(data.get("explanation"), 1000)
        topic = _text(data.get("topic") or "general", 40).lower()
        accepted: list[Any] = []
        if isinstance(answer, bool):
            accepted = [answer]
            data["answer"] = answer
            data["answer_text"] = "对" if answer else "错"
            data["accepted"] = [data["answer_text"]]
            data["question_type"] = "true_false"
        elif isinstance(answer, (list, tuple)):
            accepted = [_text(item, 120) for item in answer if _text(item)]
        else:
            accepted = [_text(answer, 120)] if _text(answer) else []
        if not question:
            issues.append("百科题缺少题干。")
        if not accepted:
            issues.append("百科题缺少答案。")
        if not explanation:
            issues.append("百科题缺少解释。")
        data["question"] = question
        if not isinstance(answer, bool):
            data["answer"] = accepted[0] if accepted else ""
            data["accepted"] = accepted
            data.setdefault("question_type", "short_answer")
        data["explanation"] = explanation
        data["topic"] = topic
        if question:
            key = ("knowledge", _norm(question))

    if key in builtin:
        issues.append("与内置资源重复。")
    if (
        key is not None
        and existing_keys
        and key in existing_keys
        and str(existing_keys[key]) != str(resource_id)
    ):
        issues.append("与已发布或草稿中的资源重复。")
    return {
        "ok": not issues,
        "issue_count": len(issues),
        "issues": issues[:30],
        "warnings": warnings[:20],
        "duplicate_key": list(key) if key else [],
    }


class ContentResourceStore:
    """JSON atomic persistence for custom content drafts, versions, published."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._state = self._read()

    def _read(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("schema_version", 1)
                    raw.setdefault("drafts", {})
                    raw.setdefault("published", {})
                    raw.setdefault("versions", {})
                    return raw
            except (OSError, ValueError):
                pass
        return {
            "schema_version": 1,
            "drafts": {},
            "published": {},
            "versions": {},
        }

    def _write(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)

    # -- immutable built-in duplicate index ---------------------------------
    @staticmethod
    def _builtin_keys(kind: str) -> set[tuple]:
        try:
            if kind == "poem":
                from . import culture

                return {
                    (
                        "poem",
                        _norm(item.get("title")),
                        _norm(item.get("author")),
                        _norm((item.get("lines") or [""])[0]),
                    )
                    for item in culture.all_items("poem")
                }
            if kind == "idiom":
                from . import culture

                return {("idiom", str(item.get("idiom") or "")) for item in culture.all_items("idiom")}
            if kind == "story":
                from . import culture

                return {
                    ("story", _norm(item.get("title")))
                    for item in culture.all_items("story")
                }
            if kind == "riddle":
                from ..agent.activities.riddle import RIDDLES

                return {("riddle", _norm(item.get("answer"))) for item in RIDDLES}
            if kind == "english":
                from .english_data import VOCABULARY

                return {("english", str(item.get("word") or "").lower()) for item in VOCABULARY}
            if kind == "knowledge":
                try:
                    from .encyclopedia_data import all_entries

                    return {("knowledge", _norm(item.get("question"))) for item in all_entries()}
                except Exception:
                    return set()
        except Exception:
            return set()
        return set()

    @staticmethod
    def _identity_key(kind: str, data: dict[str, Any]) -> tuple | None:
        if kind == "poem":
            lines = data.get("lines") or []
            return (
                "poem",
                _norm(data.get("title")),
                _norm(data.get("author")),
                _norm(lines[0] if lines else ""),
            )
        if kind == "idiom":
            return ("idiom", _text(data.get("idiom"), 8))
        if kind == "story":
            return ("story", _norm(data.get("title")))
        if kind == "riddle":
            return ("riddle", _norm(data.get("answer")))
        if kind == "english":
            return ("english", _text(data.get("word"), 40).lower())
        if kind == "knowledge":
            return ("knowledge", _norm(data.get("question")))
        return None

    def _published_keys(self, kind: str, exclude_id: str = "") -> dict[tuple, str]:
        keys: dict[tuple, str] = {}
        for item in self._state.get("published", {}).get(kind, []):
            key = self._identity_key(kind, item)
            if key is not None and str(item.get("id") or "") != exclude_id:
                keys[key] = str(item.get("id") or "")
        return keys

    def _draft_keys(self, kind: str, exclude_id: str = "") -> dict[tuple, str]:
        keys: dict[tuple, str] = {}
        for draft_id, draft in self._state.get("drafts", {}).items():
            if draft.get("kind") != kind or draft_id == exclude_id:
                continue
            key = self._identity_key(kind, draft.get("data") or {})
            if key is not None:
                keys[key] = draft_id
        return keys

    def validate_draft(
        self, kind: str, data: dict[str, Any], resource_id: str = ""
    ) -> dict[str, Any]:
        kind = str(kind or "").strip().lower()
        existing = self._published_keys(kind, resource_id)
        existing.update(self._draft_keys(kind, resource_id))
        return validate_resource(
            kind,
            data,
            resource_id=resource_id,
            builtin_keys=self._builtin_keys(kind),
            existing_keys=existing,
        )

    # -- drafts -------------------------------------------------------------
    def save_draft(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        resource_id: str = "",
        note: str = "",
        username: str = "",
    ) -> dict[str, Any]:
        kind = str(kind or "").strip().lower()
        if kind not in RESOURCE_KINDS:
            raise ContentResourceError("不支持的内容资源类型。")
        if not isinstance(data, dict):
            raise ContentResourceError("资源内容必须是一个对象。")
        rid = _text(resource_id, 80)
        with self._lock:
            if rid:
                if not _RESOURCE_ID_RE.match(rid):
                    raise ContentResourceError("资源 ID 只能包含字母、数字与 . _ : -。")
                existing = self._state["drafts"].get(rid)
                if existing and existing.get("kind") != kind:
                    raise ContentResourceError("同一资源 ID 不能更换资源类型。")
            else:
                rid = "res-" + uuid.uuid4().hex[:12]
            payload = copy.deepcopy(data)
            payload.setdefault("id", rid)
            validation = self.validate_draft(kind, payload, rid)
            now = _now()
            previous = self._state["drafts"].get(rid)
            status = "draft"
            if previous and previous.get("status") in {"approved", "rejected"}:
                status = "draft"
            draft = {
                "id": rid,
                "kind": kind,
                "data": payload,
                "status": status,
                "note": _text(note, 200),
                "validation": validation,
                "updated_at": now,
                "created_at": previous.get("created_at") if previous else now,
                "updated_by": _text(username, 80),
            }
            self._state["drafts"][rid] = draft
            self._write()
            return copy.deepcopy(draft)

    def list_drafts(
        self, *, kind: str = "", status: str = ""
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._state.get("drafts", {}).values())
        if kind:
            items = [item for item in items if item.get("kind") == kind]
        if status:
            items = [item for item in items if item.get("status") == status]
        return copy.deepcopy(sorted(items, key=lambda x: x.get("updated_at", ""), reverse=True))

    def get_draft(self, resource_id: str) -> dict[str, Any] | None:
        with self._lock:
            draft = self._state["drafts"].get(str(resource_id))
            return copy.deepcopy(draft) if draft else None

    def delete_draft(self, resource_id: str) -> bool:
        with self._lock:
            existed = self._state["drafts"].pop(str(resource_id), None)
            if existed is not None:
                self._write()
            return existed is not None

    def review_draft(
        self, resource_id: str, *, approved: bool, username: str = "", note: str = ""
    ) -> dict[str, Any]:
        with self._lock:
            draft = self._state["drafts"].get(str(resource_id))
            if draft is None:
                raise ContentResourceError("草稿不存在。")
            validation = self.validate_draft(
                draft["kind"], draft["data"], draft["id"]
            )
            draft["validation"] = validation
            if not validation["ok"]:
                raise ContentResourceError("资源校验未通过，不能审核通过：" + "；".join(validation["issues"][:3]))
            draft["status"] = "approved" if approved else "rejected"
            draft["reviewed_at"] = _now()
            draft["reviewed_by"] = _text(username, 80)
            if note:
                draft["review_note"] = _text(note, 200)
            draft["updated_at"] = _now()
            self._write()
            return copy.deepcopy(draft)

    def publish_draft(self, resource_id: str, *, username: str = "") -> dict[str, Any]:
        with self._lock:
            draft = self._state["drafts"].get(str(resource_id))
            if draft is None:
                raise ContentResourceError("草稿不存在。")
            if draft.get("status") != "approved":
                raise ContentResourceError("请先审核通过，再发布。")
            validation = self.validate_draft(
                draft["kind"], draft["data"], draft["id"]
            )
            draft["validation"] = validation
            if not validation["ok"]:
                raise ContentResourceError("资源校验未通过，不能发布。")
            kind = draft["kind"]
            item = copy.deepcopy(draft["data"])
            item["id"] = draft["id"]
            published = list(self._state.setdefault("published", {}).get(kind, []))
            published = [row for row in published if str(row.get("id")) != draft["id"]]
            published.append(item)
            self._state["published"][kind] = published
            versions = list(self._state.setdefault("versions", {}).get(kind, []))
            version = (int(versions[-1]["version"]) + 1) if versions else 1
            entry = {
                "version": version,
                "published_at": _now(),
                "published_by": _text(username, 80),
                "note": _text(draft.get("note"), 200),
                "items": copy.deepcopy(published),
            }
            versions.append(entry)
            self._state["versions"][kind] = versions
            draft["status"] = "published"
            draft["published_version"] = version
            draft["published_at"] = _now()
            draft["updated_at"] = _now()
            self._write()
            return copy.deepcopy(entry)

    def list_versions(self, kind: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if kind:
                return copy.deepcopy(self._state.get("versions", {}).get(kind, []))
            return {
                k: copy.deepcopy(v)
                for k, v in self._state.get("versions", {}).items()
            }

    def list_published(self, kind: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if kind:
                return copy.deepcopy(self._state.get("published", {}).get(kind, []))
            return copy.deepcopy(self._state.get("published", {}))

    def rollback(
        self, kind: str, version: int, *, username: str = "", note: str = ""
    ) -> dict[str, Any]:
        kind = str(kind or "").strip().lower()
        with self._lock:
            versions = list(self._state.get("versions", {}).get(kind, []))
            selected = next(
                (row for row in versions if int(row.get("version", -1)) == int(version)),
                None,
            )
            if selected is None:
                raise ContentResourceError("指定版本的发布记录不存在。")
            new_version = (int(versions[-1]["version"]) + 1) if versions else 1
            items = copy.deepcopy(selected.get("items") or [])
            entry = {
                "version": new_version,
                "published_at": _now(),
                "published_by": _text(username, 80),
                "note": f"回退到版本 {int(version)}" + (f"：{_text(note, 100)}" if note else ""),
                "rolled_back_from": int(version),
                "items": items,
            }
            self._state.setdefault("published", {})[kind] = items
            versions.append(entry)
            self._state.setdefault("versions", {})[kind] = versions
            self._write()
            return copy.deepcopy(entry)

    def catalog_overlay(self) -> dict[str, Any]:
        """Summary for the existing /admin/api/content/resources response."""
        with self._lock:
            drafts = list(self._state.get("drafts", {}).values())
            published = self._state.get("published", {})
            versions = self._state.get("versions", {})
        return {
            "editable": True,
            "custom": {
                "published": {k: len(v) for k, v in published.items()},
                "drafts": len(drafts),
                "pending_review": sum(1 for d in drafts if d.get("status") == "draft"),
                "approved": sum(1 for d in drafts if d.get("status") == "approved"),
                "rejected": sum(1 for d in drafts if d.get("status") == "rejected"),
                "versions": {k: len(v) for k, v in versions.items()},
            },
        }

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)


__all__ = [
    "ContentResourceError",
    "ContentResourceStore",
    "RESOURCE_KINDS",
    "RESOURCE_LABELS",
    "validate_resource",
]
