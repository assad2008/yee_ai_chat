"""Local children's culture library: poems, idiom stories and bedtime stories.

The corpus lives in ``app/knowledge/culture_data/*.json`` so it can be edited
without touching code.  Poems are public-domain classical Chinese poems; the
idiom retellings and bedtime stories are short original texts written for this
toy.

数据文件位于 ``culture_data/``，按类型懒加载并缓存；查询支持按标题、作者或
关键词模糊匹配，随机抽题时会避开最近几条，避免连续重复。
"""
from __future__ import annotations

import json
import random
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_DIR = Path(__file__).resolve().parent / "culture_data"
# 内部类型 -> 数据文件名，避免调用方直接接触磁盘路径。
_FILES = {
    "poem": "poems.json",
    "idiom": "idioms.json",
    "story": "stories.json",
    "hanzi": "hanzi.json",
}
# kind 的中英文别名，统一转成 poem/idiom/story 三种内部类型。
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
    "hanzi": "hanzi",
    "字": "hanzi",
    "汉字": "hanzi",
    "生字": "hanzi",
}

# 去掉空白与中英文标点，用于标题、作者的宽松匹配。
_PUNCTUATION = re.compile(r"[\s，。！？、；：“”‘’《》（）,.!?;:'\"()]+")
# 每种类型最近展示过的标题，用于随机抽取时去重（见 :func:`_pick`）。
_RECENT: dict[str, list[str]] = {kind: [] for kind in _FILES}


class CultureError(ValueError):
    """A user-safe culture-library error.

    消息面向用户，包含缺失的文件名或可尝试的替代内容。
    """


def _normalize(text: Any) -> str:
    """去掉空白和中英文标点并转小写，用于标题、作者的宽松匹配。"""
    return _PUNCTUATION.sub("", str(text or "")).lower()


def _title_of(item: dict) -> str:
    """取条目标题；成语条目用 ``idiom`` 字段作为标题。"""
    return str(item.get("title") or item.get("idiom") or "")


@lru_cache(maxsize=4)
def _load(kind: str) -> tuple[dict, ...]:
    """读取并校验某类的 JSON 库；按类型缓存，maxsize=3 正好覆盖三类数据。"""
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
    """把中英文别名解析成内部类型，未知类型抛 :class:`CultureError`。"""
    key = str(kind or "").strip().lower()
    resolved = _KIND_ALIASES.get(key)
    if resolved is None:
        raise CultureError(
            "kind 必须是 poem（诗词）、idiom（成语故事）、story（睡前故事）或 hanzi（汉字）"
        )
    return resolved


def _present(item: dict, kind: str) -> dict:
    """复制条目并补充 ``kind`` 字段；诗词额外把分行拼成完整正文。"""
    result = dict(item)
    result["kind"] = kind
    if kind == "poem":
        result["content"] = "".join(str(line) for line in item.get("lines") or [])
    return result


def _suggest(items: tuple[dict, ...]) -> str:
    """从候选条目中随机取最多 3 个标题，组成“可以试试”提示。"""
    titles = [_title_of(item) for item in items if _title_of(item)]
    if not titles:
        return ""
    picked = random.sample(titles, min(3, len(titles)))
    return "可以试试：" + "、".join(picked)


def _pick(kind: str, items: tuple[dict, ...]) -> dict:
    """优先选最近没出现过的条目，每类只保留最近 4 个标题用于去重。"""
    recent = _RECENT[kind]
    fresh = [item for item in items if _title_of(item) not in recent]
    candidates = fresh or list(items)
    item = random.choice(candidates)
    recent.append(_title_of(item))
    # 只保留最近 4 条，控制去重窗口长度。
    del recent[:-4]
    return item


def get_content(
    kind: str,
    *,
    title: str | None = None,
    author: str | None = None,
    keyword: str | None = None,
) -> dict:
    """Return one poem / idiom story / bedtime story as a JSON-ready dict.

    查询优先级为标题、作者、关键词，三者都未提供时随机抽取一条；标题先做
    归一化精确匹配，再退化为包含匹配。``author`` 仅诗词支持。
    """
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
    """Number of entries of ``kind`` (used by tests and diagnostics).

    返回该类型数据条数，供测试和诊断使用。
    """
    return len(_load(_resolve_kind(kind)))


def all_items(kind: str) -> tuple[dict, ...]:
    """All entries of ``kind`` as a read-only tuple.

    以只读元组返回该类型的全部条目，避免调用方修改缓存内容。
    """
    return _load(_resolve_kind(kind))
