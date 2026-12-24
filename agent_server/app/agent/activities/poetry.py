"""Poetry recitation activity: disambiguate works, match consecutive lines."""
from __future__ import annotations

import re
import random
import time
from dataclasses import dataclass, field

from ...knowledge import culture
from .base import ActivityError, StagedActivity

_PUNCT_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}


def _normalize(text: object) -> str:
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _poems() -> list[dict]:
    return [dict(item) for item in culture.all_items("poem")]


def _poem_id(index: int) -> str:
    return f"poem-{index + 1:03d}"


def _all_poem_lines() -> list[dict]:
    lines: list[dict] = []
    for poem_index, poem in enumerate(_poems()):
        for line_index, line in enumerate(poem.get("lines") or []):
            lines.append(
                {
                    "id": f"{_poem_id(poem_index)}:{line_index}",
                    "title": str(poem.get("title") or ""),
                    "author": str(poem.get("author") or ""),
                    "text": str(line),
                }
            )
    return lines


@dataclass(slots=True)
class _PoetryState:
    activity_id: str
    title: str
    author: str
    lines: list[str]
    dynasty: str = ""
    awaiting_choice: bool = False
    candidates: list[dict] = field(default_factory=list)
    cursor: int = 0
    retries: dict[int, int] = field(default_factory=dict)
    mode: str = "recite"
    feihua_char: str = ""
    feihua_used: list[str] = field(default_factory=list)
    feihua_unverified: list[str] = field(default_factory=list)
    version: int = 1
    paused: bool = False
    updated_at: float = field(default_factory=time.monotonic)


class PoetryRecitation(StagedActivity):
    kind = "poetry"
    MUTATING_ACTIONS = frozenset(
        {
            "start", "new", "select", "answer", "random_line",
            "pause", "resume", "stop", "end",
        }
    )

    def _action(self, args: dict) -> str:
        return str(args.get("action") or "start").strip().lower()

    def _public(self, state: _PoetryState) -> dict:
        status = "paused" if state.paused else "active"
        if state.awaiting_choice:
            status = "awaiting_choice"
        return {
            "activity_id": state.activity_id,
            "kind": self.kind,
            "mode": state.mode,
            "status": status,
            "version": state.version,
            "title": state.title,
            "author": state.author,
            "awaiting_choice": state.awaiting_choice,
            "candidates": [
                {
                    "index": item["index"],
                    "title": item["title"],
                    "author": item["author"],
                    "first_line": item["first_line"],
                }
                for item in state.candidates
            ],
            "cursor": state.cursor + 1 if state.lines else 0,
            "total_lines": len(state.lines),
            "feihua_char": state.feihua_char,
            "feihua_used_count": len(state.feihua_used),
        }

    def _snapshot(self, state: _PoetryState) -> dict:
        data = self._public(state)
        data.update({"paused": state.paused, "retries": dict(state.retries)})
        return data

    def _execute(self, args: dict, key: str, state: _PoetryState | None):
        action = self._action(args)
        if action in {"", "start", "new", "开始", "背诵", "背", "restart"}:
            return self._start(args)
        if state is None:
            raise ActivityError("现在没有正在进行的背诗练习，可以先说“陪我背《静夜思》”。")
        if action in {"select", "choose", "选", "选择", "第一首", "第二首"}:
            return self._select(args, state)
        if action in {"answer", "回答", "背", "recite"}:
            return self._answer(args, state)
        if action in {"hint", "提示", "clue"}:
            return self._hint(state)
        if action in {"reveal", "读原句", "原文", "公布答案", "告诉我"}:
            return self._reveal(state)
        if action in {"replay", "repeat", "重播", "再说一遍"}:
            return self._replay(state)
        if action in {"random_line", "random", "随机抽一句", "上句接下句", "考考我"}:
            return self._random_line(state)
        if action in {"explain", "讲解", "讲讲这首诗", "解释这首诗"}:
            return self._explain(state)
        if action in {"pause", "暂停"}:
            state.paused = True
            return {
                "ok": True,
                "action": "pause",
                "activity_id": state.activity_id,
                "paused": True,
                "public_state": self._public(state),
                "speech": "好，先暂停背诗，当前这一句给你留着。",
            }, state
        if action in {"resume", "继续"}:
            state.paused = False
            return {
                "ok": True,
                "action": "resume",
                "activity_id": state.activity_id,
                "paused": False,
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        if action in {"stop", "end", "退出", "结束", "不玩了"}:
            if state.mode == "feihua":
                return {
                    "ok": True,
                    "action": "stop",
                    "activity_id": state.activity_id,
                    "finished": True,
                    "public_state": self._public(state),
                    "speech": (
                        f"好，飞花令先到这里，这一轮一共接了 {len(state.feihua_used)} 句带"
                        f"“{state.feihua_char}”的诗。"
                    ),
                }, None
            title = f"《{state.title}》"
            return {
                "ok": True,
                "action": "stop",
                "activity_id": state.activity_id,
                "finished": True,
                "public_state": self._public(state),
                "speech": f"好，{title}的背诵先到这里。下次想背可以再叫我。",
            }, None
        if action in {"status", "状态"}:
            return {
                "ok": True,
                "action": "status",
                "activity_id": state.activity_id,
                "paused": state.paused,
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        raise ActivityError("背诗活动支持 start/select/answer/hint/reveal/replay/random_line/explain/pause/resume/stop/status。")

    def _random_line(self, state: _PoetryState):
        if state.mode == "feihua":
            raise ActivityError("飞花令中请直接接一句带指定字的诗。")
        if state.awaiting_choice:
            raise ActivityError("先选一下要背哪一首同名作品。")
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续背”再抽查。")
        if len(state.lines) < 2:
            return {
                "ok": True,
                "action": "random_line",
                "public_state": self._public(state),
                "speech": "这首诗只有一句，请直接背这一句。",
            }, state
        # Give an upper line, then ask for the following line.  Moving the
        # cursor is the same quiz cursor used by ordinary recitation; no
        # score or completion shortcut is granted.
        upper = random.randrange(0, len(state.lines) - 1)
        state.cursor = upper + 1
        state.retries = {k: v for k, v in state.retries.items() if k >= upper + 1}
        return {
            "ok": True,
            "action": "random_line",
            "public_state": self._public(state),
            "speech": (
                f"我来起上句：“{state.lines[upper].rstrip('，,。！!？?；;')}”。"
                "下一句是什么？"
            ),
        }, state

    def _explain(self, state: _PoetryState):
        item = next(
            (
                poem
                for poem in _poems()
                if _normalize(poem.get("title")) == _normalize(state.title)
                and (
                    not state.author
                    or _normalize(poem.get("author")) == _normalize(state.author)
                )
            ),
            None,
        )
        if item is None:
            raise ActivityError("这首诗的讲解资料暂时没有找到。")
        translation = str(item.get("translation") or "").strip()
        note = str(item.get("note") or "").strip()
        speech = f"《{state.title}》的意思是：{translation}"
        if note:
            speech += f" 小提示：{note}"
        return {
            "ok": True,
            "action": "explain",
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _start(self, args: dict):
        mode = str(args.get("mode") or "recite").strip().lower()
        if mode in {"feihua", "飞花令"}:
            char = _normalize(args.get("char") or args.get("character") or "")[:1]
            if not char or not re.match(r"[\u4e00-\u9fff]", char):
                raise ActivityError("飞花令要先选一个汉字，比如“月”或“花”。")
            state = _PoetryState(
                activity_id=f"poetry:feihua:{char}",
                title=f"飞花令·{char}",
                author="",
                lines=[],
                mode="feihua",
                feihua_char=char,
            )
            return {
                "ok": True,
                "action": "start",
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": (
                    f"好，飞花令开始。请说一句带“{char}”字的诗句，不能重复已经说过的。"
                ),
            }, state
        title_arg = str(args.get("title") or "").strip()
        author_arg = str(args.get("author") or "").strip()
        items = _poems()
        if title_arg:
            query = _normalize(title_arg)
            matches = [
                (index, item)
                for index, item in enumerate(items)
                if _normalize(item.get("title")) == query
            ]
            if not matches:
                raise ActivityError(f"没有找到《{title_arg}》，请换一首已经收录的古诗。")
            if author_arg:
                author_q = _normalize(author_arg)
                matched = [
                    pair
                    for pair in matches
                    if author_q in _normalize(pair[1].get("author"))
                ]
                if not matched:
                    raise ActivityError(f"没有找到{author_arg}的《{title_arg}》，请核对作者。")
                matches = matched
        else:
            raise ActivityError("告诉我你想背哪一首诗，例如“陪我背《静夜思》”。")
        if len(matches) > 1:
            candidates = [
                {
                    "index": number,
                    "poem_index": index,
                    "title": str(item.get("title") or ""),
                    "author": str(item.get("author") or ""),
                    "dynasty": str(item.get("dynasty") or ""),
                    "first_line": str((item.get("lines") or [""])[0]),
                }
                for number, (index, item) in enumerate(matches, 1)
            ]
            state = _PoetryState(
                activity_id=f"poetry:{_poem_id(matches[0][0])}",
                title=str(matches[0][1].get("title") or title_arg),
                author="",
                lines=[],
                awaiting_choice=True,
                candidates=candidates,
            )
            prompt = self._choice_prompt(state)
            return {
                "ok": True,
                "action": "start",
                "activity_id": state.activity_id,
                "awaiting_choice": True,
                "public_state": self._public(state),
                "speech": prompt,
            }, state
        index, item = matches[0]
        state = self._state_for(index, item)
        return {
            "ok": True,
            "action": "start",
            "activity_id": state.activity_id,
            "public_state": self._public(state),
            "speech": self._selected_speech(state),
        }, state

    @staticmethod
    def _state_for(index: int, item: dict) -> _PoetryState:
        lines = [str(line) for line in item.get("lines") or []]
        return _PoetryState(
            activity_id=f"poetry:{_poem_id(index)}",
            title=str(item.get("title") or ""),
            author=str(item.get("author") or ""),
            dynasty=str(item.get("dynasty") or ""),
            lines=lines,
        )

    def _select(self, args: dict, state: _PoetryState):
        if not state.awaiting_choice:
            raise ActivityError("现在不需要选择作品，直接接着背当前这一句就好。")
        choice = _normalize(
            args.get("choice")
            or args.get("text")
            or args.get("index")
            or args.get("value")
            or args.get("author")
        )
        matched = None
        for item in state.candidates:
            for token in (
                f"第{item['index']}首",
                f"第{_cn_number(item['index'])}首",
                str(item["index"]),
                item["author"],
                _normalize(item["first_line"])[:4],
            ):
                norm_token = _normalize(token)
                if norm_token and norm_token in choice:
                    matched = item
                    break
            if matched is not None:
                break
        if matched is None:
            return {
                "ok": True,
                "action": "select",
                "activity_id": state.activity_id,
                "awaiting_choice": True,
                "public_state": self._public(state),
                "speech": "我还没分清是哪一首。" + self._choice_prompt(state),
            }, state
        original = _poems()[matched["poem_index"]]
        selected = self._state_for(matched["poem_index"], original)
        selected.version = state.version
        return {
            "ok": True,
            "action": "select",
            "activity_id": selected.activity_id,
            "public_state": self._public(selected),
            "speech": self._selected_speech(selected),
        }, selected

    @staticmethod
    def _choice_prompt(state: _PoetryState) -> str:
        parts = []
        for item in state.candidates:
            parts.append(
                f"第{item['index']}首是{item.get('dynasty', '')}{item['author']}的，"
                f"开头是“{item['first_line']}”"
            )
        return (
            f"《{state.title}》有同名作品。" + "；".join(parts) +
            "。你想背哪一首？可以说第几首或作者名字。"
        )

    @staticmethod
    def _selected_speech(state: _PoetryState) -> str:
        prefix = f"{state.dynasty}{state.author}的" if state.author else ""
        return (
            f"好，来背{prefix}《{state.title}》。这一首一共{len(state.lines)}句，"
            "你先背第一句，我不直接读原文。"
        )

    def _answer(self, args: dict, state: _PoetryState):
        if state.mode == "feihua":
            return self._answer_feihua(args, state)
        if state.awaiting_choice:
            raise ActivityError("先选一下要背哪一首同名作品。")
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续背”就可以接着来。")
        raw = str(
            args.get("text")
            or args.get("answer")
            or args.get("transcript")
            or ""
        ).strip()
        text = _normalize(raw)
        if not text:
            raise ActivityError("没有听清这一句，请再说一遍。")
        remaining = state.lines[state.cursor :]
        norm_lines = [_normalize(line) for line in remaining]
        # Normalize possible self-correction/cue words without accepting arbitrary text.
        for prefix in ("我来背", "我背", "接下来", "下一句", "接着", "然后"):
            if text.startswith(prefix):
                text = text[len(prefix):]
        matched_count = 0
        for count in range(len(norm_lines), 0, -1):
            if text == "".join(norm_lines[:count]):
                matched_count = count
                break
        if matched_count:
            next_cursor = state.cursor + matched_count
            state.cursor = next_cursor
            if next_cursor >= len(state.lines):
                retried = sum(1 for v in state.retries.values() if v > 0)
                summary = (
                    f"《{state.title}》一共{len(state.lines)}句，你全部背完了，没有漏句。"
                )
                if retried:
                    summary += f"其中{retried}句重试过，最后也都接上了。"
                else:
                    summary += "每一句都很顺。"
                public = self._public(state)
                public["completed"] = True
                return {
                    "ok": True,
                    "action": "answer",
                    "correct": True,
                    "completed": True,
                    "finished": True,
                    "activity_id": state.activity_id,
                    "matched_lines": matched_count,
                    "public_state": public,
                    "speech": summary,
                }, None
            next_number = next_cursor + 1
            return {
                "ok": True,
                "action": "answer",
                "correct": True,
                "completed": False,
                "matched_lines": matched_count,
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": (
                    f"{'这两句' if matched_count > 1 else '这一句'}接对了。"
                    f"接着背第{next_number}句吧。"
                ),
            }, state
        # Check whether the child jumped ahead or read a later line. Never accept it
        # as a completed prompt, and never silently skip a line.
        target = _normalize(state.lines[state.cursor])
        if any(text and text == _normalize(line) for line in state.lines[state.cursor + 1 :]):
            return {
                "ok": True,
                "action": "answer",
                "correct": False,
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": (
                    f"这一句是后面的内容，还没有背到。我们先从第{state.cursor + 1}句继续，"
                    "不跳过中间这一句。"
                ),
            }, state
        state.retries[state.cursor] = state.retries.get(state.cursor, 0) + 1
        count = state.retries[state.cursor]
        if count == 1:
            clue = target[:2] + "……" + target[-1:] if len(target) >= 3 else target[:1] + "……"
            reply = f"这一句还差一点，可能是漏字或识别不清。提示开头是“{clue}”，再说一遍试试。"
        elif count == 2:
            reply = (
                f"不着急，我再提示两个字：“{target[:2]}”。"
                "可以慢慢说，也可以说“提示”或“读原句”。"
            )
        else:
            reply = "这一句我们先保留，不跳过。你可以说得慢一点，或者说“提示”。"
        return {
            "ok": True,
            "action": "answer",
            "correct": False,
            "activity_id": state.activity_id,
            "attempts": count,
            "public_state": self._public(state),
            "speech": reply,
        }, state

    def _answer_feihua(self, args: dict, state: _PoetryState):
        if state.paused:
            raise ActivityError("飞花令暂停中，说“继续”再接着来。")
        raw = str(args.get("text") or args.get("answer") or "").strip()
        text = _normalize(raw)
        if not text:
            raise ActivityError("请说一句含指定字的诗句。")
        if state.feihua_char not in text:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "missing_char",
                "public_state": self._public(state),
                "speech": (
                    f"这句里没有“{state.feihua_char}”字。飞花令要说含这个字的诗句，再想想。"
                ),
            }, state
        all_lines = _all_poem_lines()
        matches = [
            line for line in all_lines
            if _normalize(line["text"]) == text
        ]
        if not matches:
            # Also allow "我说的是……" around a known line.
            matches = [
                line for line in all_lines
                if _normalize(line["text"]) in text and len(_normalize(line["text"])) >= 4
            ]
        if not matches:
            state.feihua_unverified.append(raw[:60])
            del state.feihua_unverified[:-8]
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "unverified": True,
                "public_state": self._public(state),
                "speech": (
                    f"这句带有“{state.feihua_char}”字，但不在我们的本地审核诗库中，"
                    "我先把这句标为待核实，不算错，也不扣分。可以换一句库里的，或说“提示”。"
                ),
            }, state
        line = matches[0]
        if line["id"] in state.feihua_used:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "already_used",
                "public_state": self._public(state),
                "speech": f"《{line['title']}》里的这一句刚才已经用过了，换一句带“{state.feihua_char}”的诗句吧。",
            }, state
        state.feihua_used.append(line["id"])
        remaining = [
            item for item in all_lines
            if state.feihua_char in item["text"] and item["id"] not in state.feihua_used
        ]
        if not remaining:
            return {
                "ok": True,
                "action": "answer",
                "accepted": True,
                "finished": True,
                "public_state": self._public(state),
                "speech": (
                    f"“{line['text']}”来自《{line['title']}》。"
                    f"本地诗库里带“{state.feihua_char}”的诗句都接完了，这一轮共接上"
                    f"{len(state.feihua_used)}句。"
                ),
            }, None
        return {
            "ok": True,
            "action": "answer",
            "accepted": True,
            "public_state": self._public(state),
            "speech": (
                f"收到：“{line['text']}”来自《{line['title']}》。"
                f"还可以继续接带“{state.feihua_char}”的诗句。"
            ),
        }, state

    def _hint(self, state: _PoetryState):
        if state.mode == "recite" and state.lines and not state.awaiting_choice:
            # Progressive hint: keyword → opening character → short phrase.
            if state.paused:
                return {
                    "ok": True, "action": "hint", "public_state": self._public(state),
                    "speech": "现在是暂停状态，说“继续背”再给提示。",
                }, state
            line = state.lines[state.cursor] if state.cursor < len(state.lines) else ""
            clean = line.rstrip("，,。！!？?；;") if line else ""
            attempts = int(state.retries.get(state.cursor, 0))
            if not clean:
                speech = "这一首已经背到最后了。"
            elif attempts == 0:
                speech = f"提示：这一句和“{clean[:2]}……”有关，先从开头两个字想一想。"
            elif attempts == 1:
                speech = f"再提示一个字：这一句从“{clean[:1]}”开头。"
            else:
                speech = f"再给一小段：这一句开头是“{clean[:3]}……”。"
            return {
                "ok": True, "action": "hint", "public_state": self._public(state),
                "speech": speech,
            }, state
        if state.mode == "feihua":
            lines = [
                line for line in _all_poem_lines()
                if state.feihua_char in line["text"]
                and line["id"] not in state.feihua_used
            ]
            if not lines:
                speech = f"本地诗库里带“{state.feihua_char}”的诗句都接过了。"
            else:
                example = lines[0]
                norm_line = _normalize(example["text"])
                speech = (
                    f"本地诗库里还有{len(lines)}句可接。提示一句开头是"
                    f"“{norm_line[:2]}……”"
                )
            return {
                "ok": True,
                "action": "hint",
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": speech,
            }, state
        if state.awaiting_choice:
            return {
                "ok": True,
                "action": "hint",
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": "可以先从作者或开头一句来选。",
            }, state
        if state.cursor >= len(state.lines):
            return {"ok": True, "action": "hint", "speech": "这一首已经背完了。", "public_state": self._public(state)}, state
        line = _normalize(state.lines[state.cursor])
        retries = state.retries.get(state.cursor, 0)
        if retries <= 0:
            speech = f"第{state.cursor + 1}句有{len(line)}个字，开头是“{line[:1]}”。"
        elif retries == 1:
            speech = f"第{state.cursor + 1}句开头两个字是“{line[:2]}”。"
        else:
            speech = f"第{state.cursor + 1}句是“{line[: max(3, len(line) - 2)]}……”"
        return {"ok": True, "action": "hint", "activity_id": state.activity_id,
                "public_state": self._public(state), "speech": speech}, state

    def _reveal(self, state: _PoetryState):
        if state.mode == "feihua":
            lines = [
                line for line in _all_poem_lines()
                if state.feihua_char in line["text"]
                and line["id"] not in state.feihua_used
            ]
            if not lines:
                raise ActivityError("本地诗库里带这个字的诗句都已经接过了。")
            example = lines[0]
            return {
                "ok": True,
                "action": "reveal",
                "activity_id": state.activity_id,
                "public_state": self._public(state),
                "speech": f"例如《{example['title']}》：“{example['text']}”。",
            }, state
        if state.awaiting_choice:
            raise ActivityError("先选择要背哪一首，再读原句。")
        if state.cursor >= len(state.lines):
            raise ActivityError("这一首已经背完了。")
        line = state.lines[state.cursor]
        return {
            "ok": True,
            "action": "reveal",
            "activity_id": state.activity_id,
            "public_state": self._public(state),
            "speech": f"第{state.cursor + 1}句是：{line} 读完后，请你再自己背一遍。",
        }, state

    def _replay(self, state: _PoetryState):
        return {
            "ok": True,
            "action": "replay",
            "activity_id": state.activity_id,
            "public_state": self._public(state),
            "speech": self._prompt(state),
        }, state

    @staticmethod
    def _prompt(state: _PoetryState) -> str:
        if state.mode == "feihua":
            if state.paused:
                return f"飞花令先暂停在“{state.feihua_char}”这个字，说“继续”再接着来。"
            return (
                f"飞花令的关键字是“{state.feihua_char}”，"
                f"请说一句含这个字的诗。已经接过{len(state.feihua_used)}句。"
            )
        if state.awaiting_choice:
            return PoetryRecitation._choice_prompt(state)
        if state.paused:
            return f"《{state.title}》先暂停在第{state.cursor + 1}句。说“继续背”再接着来。"
        return f"《{state.title}》第{state.cursor + 1}句，准备好了就背吧。"


def _cn_number(value: int) -> str:
    return {1: "一", 2: "二", 3: "三", 4: "四", 5: "五"}.get(value, str(value))
