"""Idiom chain and guess games backed by reviewed local lexicons."""
from __future__ import annotations

import json
import random
import re
import time
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from ...knowledge import culture
from .base import ActivityError, StagedActivity

_CHAIN_PATH = (
    Path(__file__).resolve().parents[2]
    / "knowledge"
    / "culture_data"
    / "idiom_chain.json"
)
_CLEAN_RE = re.compile(r"[^\u4e00-\u9fff]")
_MIN_SAFE_STARTS = 20
_MIN_CHAIN_PATH = 6


def _clean_idiom(value: object) -> str:
    return _CLEAN_RE.sub("", str(value or ""))


@lru_cache(maxsize=1)
def chain_entries() -> tuple[dict, ...]:
    """Load and validate the extra reviewed idiom-chain lexicon."""
    try:
        raw = json.loads(_CHAIN_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ActivityError("成语接龙词库暂时读不到，请稍后再试。") from exc
    if not isinstance(raw, list):
        raise ActivityError("成语接龙词库格式不正确。")
    items: list[dict] = []
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            continue
        word = _clean_idiom(row.get("idiom"))
        if len(word) != 4 or word in seen:
            continue
        seen.add(word)
        items.append({"idiom": word, **{k: v for k, v in row.items() if k != "idiom"}})
    if not items:
        raise ActivityError("成语接龙词库为空。")
    return tuple(items)


@lru_cache(maxsize=1)
def _chain_maps() -> tuple[dict[str, list[str]], dict[str, dict]]:
    items = chain_entries()
    by_first: dict[str, list[str]] = {}
    meta: dict[str, dict] = {}
    for item in items:
        word = item["idiom"]
        meta[word] = item
        by_first.setdefault(word[0], []).append(word)
    successors: dict[str, list[str]] = {}
    for word in meta:
        successors[word] = [
            candidate
            for candidate in by_first.get(word[-1], [])
            if candidate != word
        ]
    return successors, meta


@lru_cache(maxsize=4096)
def _longest_path(word: str, used: frozenset[str] = frozenset()) -> int:
    if word in used:
        return 0
    successors, _ = _chain_maps()
    if word not in successors:
        return 0
    used_next = used | {word}
    return 1 + max(
        (_longest_path(successor, used_next) for successor in successors[word]),
        default=0,
    )


def chain_library_stats() -> dict:
    """Public validation summary: random continuous play opens only when ready."""
    successors, meta = _chain_maps()
    starts = [word for word in meta if _longest_path(word) >= _MIN_CHAIN_PATH]
    max_path = max((_longest_path(word) for word in meta), default=0)
    return {
        "ready": len(starts) >= _MIN_SAFE_STARTS and max_path >= _MIN_CHAIN_PATH,
        "entries": len(meta),
        "safe_starts": len(starts),
        "max_path": max_path,
        "min_required_starts": _MIN_SAFE_STARTS,
        "min_required_path": _MIN_CHAIN_PATH,
        "terminal_examples": [
            word for word in meta if not successors.get(word)
        ][:5],
        "safe_seed_examples": starts[:6],
    }


@lru_cache(maxsize=1)
def _known_meta() -> dict[str, dict]:
    """Chain lexicon plus the original culture idioms (recognition only)."""
    known: dict[str, dict] = {}
    for item in culture.all_items("idiom"):
        word = _clean_idiom(item.get("idiom"))
        if word:
            known[word] = {
                "idiom": word,
                "pinyin": str(item.get("pinyin") or ""),
                "meaning": str(item.get("meaning") or item.get("story") or ""),
                "story": str(item.get("story") or ""),
                "source": "culture-library",
            }
    for item in chain_entries():
        known.setdefault(item["idiom"], dict(item))
    return known


def _successors_for(word: str) -> list[str]:
    successors, _ = _chain_maps()
    return list(successors.get(word, []))


def _syllable(word: str, index: int) -> str:
    """Return a tone-folded pinyin syllable for one character if available."""
    pinyin = str(_known_meta().get(word, {}).get("pinyin") or "")
    pieces = [piece for piece in re.split(r"[\s·'’]+", pinyin.strip()) if piece]
    if len(pieces) != len(word) or not 0 <= index < len(pieces):
        return ""
    folded = "".join(
        char
        for char in unicodedata.normalize("NFD", pieces[index])
        if unicodedata.category(char) != "Mn"
    )
    return re.sub(r"[^a-zü]", "", folded.lower())


def _same_syllable(first: str, first_index: int, second: str, second_index: int) -> bool:
    left = _syllable(first, first_index)
    right = _syllable(second, second_index)
    return bool(left and right and left == right)


def _choose_ai_successor(word: str, used: set[str]) -> str | None:
    candidates = [w for w in _successors_for(word) if w not in used]
    if not candidates:
        return None
    used_frozen = frozenset(used)
    return max(
        candidates,
        key=lambda candidate: (
            _longest_path(candidate, used_frozen | {candidate}),
            random.random(),
        ),
    )


@dataclass(slots=True)
class _IdiomState:
    mode: str
    version: int = 1
    updated_at: float = field(default_factory=time.monotonic)
    paused: bool = False
    score: int = 0
    attempts: int = 0
    # Chain fields
    current: str = ""
    used: list[str] = field(default_factory=list)
    awaiting_seed: bool = False
    last_result: str = ""
    # Guess fields
    target: str = ""
    revealed: bool = False
    guessed: bool = False
    allow_homophone: bool = False


class IdiomGame(StagedActivity):
    kind = "idiom"
    MUTATING_ACTIONS = frozenset(
        {
            "start",
            "new",
            "answer",
            "change_seed",
            "change",
            "skip",
            "next",
            "reveal",
            "pause",
            "resume",
            "stop",
            "end",
        }
    )

    def _public(self, state: _IdiomState) -> dict:
        stats = chain_library_stats()
        if state.mode == "chain":
            return {
                "activity_id": f"idiom:chain:{state.used[0] if state.used else 'seed'}",
                "kind": self.kind,
                "mode": "chain",
                "status": "paused" if state.paused else "active",
                "version": state.version,
                "paused": state.paused,
                "score": state.score,
                "streak": state.score,
                "current": state.current,
                "expected_char": state.current[-1] if state.current else "",
                "used_count": len(state.used),
                "awaiting_seed": state.awaiting_seed,
                "library_ready": stats["ready"],
                "allow_homophone": state.allow_homophone,
            }
        return {
            "activity_id": f"idiom:guess:{state.target}",
            "kind": self.kind,
            "mode": "guess",
            "status": "paused" if state.paused else "active",
            "version": state.version,
            "paused": state.paused,
            "score": state.score,
            "attempts": state.attempts,
            "revealed": state.revealed,
            # Never expose target while guessing; only after a finished reveal.
            "target": state.target if state.revealed else "",
        }

    def _snapshot(self, state: _IdiomState) -> dict:
        return self._public(state)

    def _execute(self, args: dict, key: str, state: _IdiomState | None):
        action = str(args.get("action") or "start").strip().lower()
        if action in {"", "start", "new", "开始", "换一题", "next_round"}:
            return self._start(args, state)
        if state is None:
            raise ActivityError("现在没有正在进行的成语游戏，可以说“开始成语接龙”或“猜成语”。")
        if action in {"answer", "回答", "猜", "guess", "接"}:
            if state.mode == "chain":
                return self._answer_chain(args, state)
            return self._answer_guess(args, state)
        if action in {"hint", "提示", "clue"}:
            return self._hint(state)
        if action in {"change_seed", "change", "换个开局", "换开局", "换个词", "换一题"}:
            return self._change_seed(args, state)
        if action in {"skip", "跳过", "next"}:
            if state.mode == "chain":
                return self._change_seed({}, state, skipped=True)
            return self._new_guess(state, skipped=True)
        if action in {"reveal", "公布答案", "揭晓", "告诉我"}:
            return self._reveal(state)
        if action in {"pause", "暂停"}:
            state.paused = True
            return {
                "ok": True,
                "action": "pause",
                "activity_id": self._public(state)["activity_id"],
                "paused": True,
                "public_state": self._public(state),
                "speech": "好，先暂停成语游戏，当前进度留着。",
            }, state
        if action in {"resume", "继续"}:
            state.paused = False
            return {
                "ok": True,
                "action": "resume",
                "paused": False,
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        if action in {"stop", "end", "结束", "不玩了", "退出"}:
            score = state.score
            return {
                "ok": True,
                "action": "stop",
                "finished": True,
                "public_state": self._public(state),
                "speech": f"好，成语游戏先到这里。这局接对/猜对了{score}次。",
            }, None
        if action in {"status", "状态"}:
            return {
                "ok": True,
                "action": "status",
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        if action in {"replay", "repeat", "重播"}:
            return {
                "ok": True,
                "action": "replay",
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        raise ActivityError("成语游戏支持 start/answer/hint/change_seed/skip/reveal/pause/resume/stop。")

    def _safe_starts(self) -> list[str]:
        _, meta = _chain_maps()
        return [word for word in meta if _longest_path(word) >= _MIN_CHAIN_PATH]

    def _seed_ok(self, word: str) -> bool:
        return word in _known_meta() and _longest_path(word) >= _MIN_CHAIN_PATH

    @staticmethod
    def _new_chain_state(
        seed: str, *, score: int = 0, allow_homophone: bool = False
    ) -> _IdiomState:
        return _IdiomState(
            mode="chain",
            current=seed,
            used=[seed],
            score=score,
            allow_homophone=allow_homophone,
        )

    def _start(self, args: dict, existing: _IdiomState | None = None):
        mode = str(args.get("mode") or "").strip().lower()
        if mode in {"guess", "猜", "猜成语"}:
            target = _clean_idiom(args.get("target") or args.get("idiom") or "")
            return self._new_guess(None, target=target)
        allow_homophone = bool(args.get("homophone")) or mode in {
            "homophone", "同音", "同音接龙",
        } or any(cue in str(args.get("text") or "") for cue in ("可以同音", "允许同音"))
        stats = chain_library_stats()
        if not stats["ready"]:
            return {
                "ok": True,
                "action": "start",
                "started": False,
                "finished": True,
                "reason": "library_not_ready",
                "library": stats,
                "speech": (
                    "成语接龙词库还没达到可以连续开局的条件，暂时先不开长局。"
                    "基础猜成语和成语故事仍然可以玩。"
                ),
            }, existing
        seed = _clean_idiom(args.get("seed") or args.get("word") or args.get("idiom") or "")
        if seed:
            if seed not in _known_meta():
                return {
                    "ok": True,
                    "action": "start",
                    "started": False,
                    "finished": True,
                    "reason": "seed_not_in_library",
                    "speech": (
                        f"“{seed}”不在我们的接龙词库里，不能确认它后面怎么接，暂时不开局。"
                        "可以换一个成语，比如“一心一意”。"
                    ),
                }, existing
            if not self._seed_ok(seed):
                return {
                    "ok": True,
                    "action": "start",
                    "started": False,
                    "finished": True,
                    "reason": "seed_chain_too_short",
                    "seed": seed,
                    "library": stats,
                    "speech": (
                        f"从“{seed}”开始的话，接龙词库还不能保证连续玩到六步，先不开长局，也不扣分。"
                        "可以换个开局词，比如“一心一意”。"
                    ),
                }, existing
            state = self._new_chain_state(seed, allow_homophone=allow_homophone)
        else:
            seed = random.choice(self._safe_starts())
            state = self._new_chain_state(seed, allow_homophone=allow_homophone)
        return {
            "ok": True,
            "action": "start",
            "started": True,
            "activity_id": self._public(state)["activity_id"],
            "public_state": self._public(state),
            "speech": (
                f"好，成语接龙开始了。我先出“{seed}”，"
                f"请你接一个以“{seed[-1]}”开头的成语。"
                + ("这一局也允许同音字，声调不同也可以。" if state.allow_homophone else "")
            ),
        }, state

    def _answer_chain(self, args: dict, state: _IdiomState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”就可以接着接龙。")
        raw = str(args.get("text") or args.get("answer") or args.get("word") or "").strip()
        word = _clean_idiom(raw)
        if state.awaiting_seed:
            # A new opening word is accepted here as a convenient recovery path.
            if self._seed_ok(word):
                restored = self._new_chain_state(
                    word, score=state.score, allow_homophone=state.allow_homophone
                )
                restored.version = state.version
                return {
                    "ok": True,
                    "action": "answer",
                    "accepted": True,
                    "restarted_seed": word,
                    "public_state": self._public(restored),
                    "speech": (
                        f"好，我们换从“{word}”开始，接着接一个以“{word[-1]}”开头的成语。"
                    ),
                }, restored
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "public_state": self._public(state),
                "speech": (
                    f"“{word or raw}”不适合做下一轮开局词，换一个吧，比如“一心一意”。"
                ),
            }, state
        if len(word) != 4 or not word:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "public_state": self._public(state),
                "speech": "先给我一个四字成语吧，比如“意气风发”。",
            }, state
        expected = state.current[-1]
        if word in state.used:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "already_used",
                "public_state": self._public(state),
                "speech": f"“{word}”这局已经用过了，换一个，不扣分。",
            }, state
        homophone_used = False
        if word[0] != expected:
            homophone_used = bool(
                state.allow_homophone
                and _same_syllable(state.current, 3, word, 0)
            )
        if word[0] != expected and not homophone_used:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "wrong_first_char",
                "public_state": self._public(state),
                "speech": (
                    f"接龙要接着上一个成语的最后一个字。现在要从“{expected}”开头，"
                    f"“{word}”还接不上，再想想。"
                ),
            }, state
        if word not in _known_meta():
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "not_in_library",
                "public_state": self._public(state),
                "speech": (
                    f"“{word}”不在我们的审核词库里，我没法确认它，先不扣分。"
                    f"可以换一个“{expected}”开头的成语。"
                ),
            }, state
        state.used.append(word)
        state.last_result = word
        ai_word = _choose_ai_successor(word, set(state.used))
        if ai_word is None:
            state.current = word
            state.awaiting_seed = True
            return {
                "ok": True,
                "action": "answer",
                "accepted": True,
                "score": state.score,
                "streak": state.score,
                "reason": "library_limit",
                "public_state": self._public(state),
                "speech": (
                    f"“{word}”接得对。不过词库里暂时没有能接在“{word[-1]}”后面的成语，"
                    "不是你的错，不扣分。我们换个开局词，比如“一心一意”。"
                ),
            }, state
        state.used.append(ai_word)
        state.score += 1
        state.current = ai_word
        following = _choose_ai_successor(ai_word, set(state.used))
        if following is None:
            return {
                "ok": True,
                "action": "answer",
                "accepted": True,
                "score": state.score,
                "finished": True,
                "public_state": self._public(state),
                "speech": (
                    f"接得对！我接“{ai_word}”。这个词后面暂时没有可接的成语了，"
                    f"这一局自然结束，你一共接对了{state.score}次。"
                ),
            }, None
        return {
            "ok": True,
            "action": "answer",
            "accepted": True,
            "score": state.score,
            "streak": state.score,
            "public_state": self._public(state),
            "speech": (
                f"接得对！{'（同音接龙）' if homophone_used else ''}“{word}”。我接“{ai_word}”，"
                f"请你再接一个以“{ai_word[-1]}”开头的成语。"
            ),
        }, state

    def _change_seed(self, args: dict, state: _IdiomState, *, skipped: bool = False):
        if state.mode == "guess":
            return self._new_guess(state, skipped=skipped)
        seed = _clean_idiom(args.get("seed") or args.get("word") or args.get("idiom") or "")
        if seed:
            if not self._seed_ok(seed):
                raise ActivityError(
                    f"“{seed}”不能作为长局开局词，换一个吧，比如“一心一意”。"
                )
        else:
            used_seed = state.used[0] if state.used else ""
            choices = [w for w in self._safe_starts() if w != used_seed]
            seed = random.choice(choices or self._safe_starts())
        restored = self._new_chain_state(
            seed, score=state.score, allow_homophone=state.allow_homophone
        )
        restored.version = state.version
        prefix = "好，这一轮先跳过。" if skipped else "好，换个开局词。"
        return {
            "ok": True,
            "action": "change_seed",
            "public_state": self._public(restored),
            "speech": (
                f"{prefix}这次从“{seed}”开始，请接一个以“{seed[-1]}”开头的成语。"
            ),
        }, restored

    def _hint(self, state: _IdiomState):
        if state.mode == "chain":
            if state.awaiting_seed:
                return {
                    "ok": True,
                    "action": "hint",
                    "public_state": self._public(state),
                    "speech": "现在需要换个开局词，例如“一心一意”。",
                }, state
            expected = state.current[-1]
            options = [
                w
                for w in _chain_maps()[1]
                if w[0] == expected and w not in state.used
            ]
            if not options:
                speech = f"词库里暂时找不到以“{expected}”开头的成语，换一个开局词吧。"
            else:
                option = max(options, key=lambda w: _longest_path(w, frozenset(state.used)))
                speech = (
                    f"要接“{expected}”开头的成语，可以想想开头两个字是“{option[:2]}”的那个。"
                )
            return {
                "ok": True,
                "action": "hint",
                "public_state": self._public(state),
                "speech": speech,
            }, state
        meta = _known_meta().get(state.target, {})
        if state.attempts <= 0:
            speech = f"提示：这个成语的第一个字是“{state.target[:1]}”。"
        elif state.attempts == 1:
            speech = f"再提示：前两个字是“{state.target[:2]}”，意思是：{meta.get('meaning', '')}"
        else:
            speech = "可以从它的比喻义想一想，也可以说“公布答案”。"
        return {
            "ok": True,
            "action": "hint",
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _new_guess(
        self,
        state: _IdiomState | None,
        *,
        target: str = "",
        skipped: bool = False,
    ):
        meta = _known_meta()
        if target:
            if target not in meta:
                raise ActivityError(f"词库里没有“{target}”，请换一个成语。")
            chosen = target
        else:
            choices = [w for w, item in meta.items() if item.get("meaning")]
            if state is not None and state.target in choices and len(choices) > 1:
                choices.remove(state.target)
            chosen = random.choice(choices)
        state = _IdiomState(mode="guess", target=chosen)
        item = meta[chosen]
        intro = "换一个题目。" if skipped else ""
        return {
            "ok": True,
            "action": "start" if not skipped else "skip",
            "activity_id": self._public(state)["activity_id"],
            "public_state": self._public(state),
            "speech": (
                f"{intro}猜一个成语：{item.get('meaning') or '它常用四字概括一个道理。'}"
                "说“提示”可以得到线索，说“公布答案”才能揭晓。"
            ),
        }, state

    def _answer_guess(self, args: dict, state: _IdiomState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再猜。")
        raw = str(args.get("text") or args.get("answer") or args.get("guess") or "").strip()
        word = _clean_idiom(raw)
        if word == state.target:
            state.score += 1
            state.revealed = True
            state.guessed = True
            public = self._public(state)
            public["completed"] = True
            public["target"] = state.target
            return {
                "ok": True,
                "action": "answer",
                "correct": True,
                "completed": True,
                "public_state": public,
                "speech": (
                    f"猜对了，就是“{state.target}”！"
                    f"{_known_meta().get(state.target, {}).get('meaning', '')}"
                ),
            }, None
        state.attempts += 1
        if state.attempts == 1:
            speech = "还不是这个成语，再想想，也可以说“提示”。"
        else:
            speech = "还不对。可以说“提示”，或者明确说“公布答案”。"
        return {
            "ok": True,
            "action": "answer",
            "correct": False,
            "attempts": state.attempts,
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _reveal(self, state: _IdiomState):
        if state.mode == "chain":
            return {
                "ok": True,
                "action": "reveal",
                "public_state": self._public(state),
                "speech": "接龙没有固定答案，可以从提示里的开头字想一想，或者换个开局词。",
            }, state
        state.revealed = True
        item = _known_meta().get(state.target, {})
        public = self._public(state)
        public["target"] = state.target
        return {
            "ok": True,
            "action": "reveal",
            "public_state": public,
            "speech": (
                f"这个成语是“{state.target}”。{item.get('meaning', '')}"
                "这次先不计分，想继续可以再猜一题。"
            ),
        }, None

    @staticmethod
    def _prompt(state: _IdiomState) -> str:
        if state.mode == "chain":
            if state.paused:
                return f"成语接龙暂停在“{state.current}”，说“继续”再接着来。"
            if state.awaiting_seed:
                return "该换开局词了，可以说“换个开局”，比如“一心一意”。"
            return f"上一词是“{state.current}”，请接一个“{state.current[-1]}”开头的成语。"
        if state.paused:
            return "猜成语先暂停了，说“继续”再猜。"
        return "请猜刚才的成语。"
