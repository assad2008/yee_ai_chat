"""Local children's culture library: poems, idiom stories and bedtime stories.

The corpus lives in ``app/knowledge/culture_data/*.json`` so it can be edited
without touching code.  Poems are public-domain classical Chinese poems; the
idiom retellings and bedtime stories are short original texts written for this
toy.
"""
from __future__ import annotations

import json
import random
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_DIR = Path(__file__).resolve().parent / "culture_data"
_FILES = {
    "poem": "poems.json",
    "idiom": "idioms.json",
    "story": "stories.json",
}
_KIND_ALIASES = {
    "poem": "poem",
    "诗": "poem",
    "古诗": "poem",
    "诗词": "poem",
    "唐诗": "poem",
    "idiom": "idiom",
    "成语": "idiom",
    "成语故事": "idiom",
    "story": "story",
    "故事": "story",
    "睡前故事": "story",
}

_PUNCTUATION = re.compile(r"[\s，。！？、；：“”‘’《》（）,.!?;:'\"()]+")
_RECENT: dict[str, list[str]] = {kind: [] for kind in _FILES}


class CultureError(ValueError):
    """A user-safe culture-library error."""


def _normalize(text: Any) -> str:
    return _PUNCTUATION.sub("", str(text or "")).lower()


def _title_of(item: dict) -> str:
    return str(item.get("title") or item.get("idiom") or "")


@lru_cache(maxsize=3)
def _load(kind: str) -> tuple[dict, ...]:
    path = _DATA_DIR / _FILES[kind]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CultureError(f"内容库文件缺失：{path.name}") from exc
    except json.JSONDecodeError as exc:
        raise CultureError(f"内容库文件格式错误：{path.name}") from exc
    if not isinstance(raw, list) or not raw:
        raise CultureError(f"内容库文件为空：{path.name}")
    return tuple(item for item in raw if isinstance(item, dict))


def _resolve_kind(kind: str) -> str:
    key = str(kind or "").strip().lower()
    resolved = _KIND_ALIASES.get(key)
    if resolved is None:
        raise CultureError(
            "kind 必须是 poem（诗词）、idiom（成语故事）或 story（睡前故事）"
        )
    return resolved


def _present(item: dict, kind: str) -> dict:
    result = dict(item)
    result["kind"] = kind
    if kind == "poem":
        result["content"] = "".join(str(line) for line in item.get("lines") or [])
    return result


def _suggest(items: tuple[dict, ...]) -> str:
    titles = [_title_of(item) for item in items if _title_of(item)]
    if not titles:
        return ""
    picked = random.sample(titles, min(3, len(titles)))
    return "可以试试：" + "、".join(picked)


def _pick(kind: str, items: tuple[dict, ...]) -> dict:
    recent = _RECENT[kind]
    fresh = [item for item in items if _title_of(item) not in recent]
    candidates = fresh or list(items)
    item = random.choice(candidates)
    recent.append(_title_of(item))
    del recent[:-4]
    return item


def get_content(
    kind: str,
    *,
    title: str | None = None,
    author: str | None = None,
    keyword: str | None = None,
) -> dict:
    """Return one poem / idiom story / bedtime story as a JSON-ready dict."""
    resolved = _resolve_kind(kind)
    items = _load(resolved)

    if title not in (None, ""):
        query = _normalize(title)
        if not query:
            raise CultureError("标题不能为空")
        exact = [
            item for item in items if _normalize(_title_of(item)) == query
        ]
        if exact:
            return _present(exact[0], resolved)
        partial = [
            item for item in items if query in _normalize(_title_of(item))
        ]
        if partial:
            return _present(random.choice(partial), resolved)
        raise CultureError(f"没有找到《{title}》。{_suggest(items)}")

    if author not in (None, ""):
        if resolved != "poem":
            raise CultureError("只有诗词支持按作者查询")
        query = _normalize(author)
        matches = [
            item
            for item in items
            if query and query in _normalize(item.get("author") or "")
        ]
        if not matches:
            names = sorted(
                {str(item.get("author") or "") for item in items if item.get("author")}
            )
            raise CultureError(
                f"没有收录 {author} 的诗。可以试试：{'、'.join(names[:8])}"
            )
        return _present(_pick(resolved, tuple(matches)), resolved)

    if keyword not in (None, ""):
        query = _normalize(keyword)
        matches = [
            item
            for item in items
            if query and query in _normalize(json.dumps(item, ensure_ascii=False))
        ]
        if not matches:
            raise CultureError(f"没有找到和“{keyword}”相关的内容。{_suggest(items)}")
        return _present(random.choice(matches), resolved)

    return _present(_pick(resolved, items), resolved)


def library_size(kind: str) -> int:
    """Number of entries of ``kind`` (used by tests and diagnostics)."""
    return len(_load(_resolve_kind(kind)))


def all_items(kind: str) -> tuple[dict, ...]:
    """All entries of ``kind`` as a read-only tuple."""
    return _load(_resolve_kind(kind))
