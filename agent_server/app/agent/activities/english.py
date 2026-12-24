"""English scenario practice and vocabulary review without fake pronunciation scores."""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field

from ...knowledge.english_data import SCENARIOS, VOCABULARY
from .base import ActivityError, StagedActivity

_EN_RE = re.compile(r"[A-Za-z]")
_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_DIRECTIONS = {
    "en_to_zh": "en_to_zh",
    "英译中": "en_to_zh",
    "听英文说中文": "en_to_zh",
    "zh_to_en": "zh_to_en",
    "中译英": "zh_to_en",
    "听中文说英文": "zh_to_en",
    "spelling": "spelling",
    "拼写": "spelling",
}


def _normalize_en(value: object) -> str:
    return _CLEAN_RE.sub("", str(value or "").lower())


def _resolve_scenario(value: object) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in {"vocab", "words", "单词", "背单词", "单词练习"}:
        return "vocab"
    for key, data in SCENARIOS.items():
        if text == key or text == str(data["title"]).lower():
            return key
        if any(str(alias).lower() in text for alias in data.get("aliases", ())):
            return key
    return None


@dataclass(slots=True)
class _EnglishState:
    mode: str
    scenario_id: str = ""
    version: int = 1
    updated_at: float = field(default_factory=time.monotonic)
    paused: bool = False
    index: int = 0
    steps_completed: int = 0
    skipped: int = 0
    attempts: int = 0
    score: int = 0
    last_prompt: str = ""
    last_translation: str = ""
    translation_mode: bool = False
    feedback_timing: str = "end"
    # vocabulary state
    vocab_word: str = ""
    vocab_zh: str = ""
    vocab_example: str = ""
    direction: str = "en_to_zh"
    vocab_total: int = 1
    vocab_completed: int = 0


class EnglishPractice(StagedActivity):
    kind = "english"
    MUTATING_ACTIONS = frozenset(
        {
            "start",
            "new",
            "answer",
            "explain",
            "resume_english",
            "pause",
            "resume",
            "stop",
            "end",
            "next",
            "skip",
            "set_feedback",
            "feedback",
            "reveal",
        }
    )

    def _public(self, state: _EnglishState) -> dict:
        if state.mode == "vocab":
            return {
                "activity_id": "english:vocab",
                "kind": self.kind,
                "mode": "vocab",
                "status": "paused" if state.paused else "active",
                "version": state.version,
                "paused": state.paused,
                "direction": state.direction,
                "completed": state.vocab_completed,
                "total": state.vocab_total,
                "attempts": state.attempts,
                "score": state.score,
            }
        data = SCENARIOS[state.scenario_id]
        return {
            "activity_id": f"english:scenario:{state.scenario_id}",
            "kind": self.kind,
            "mode": "scenario",
            "scenario_id": state.scenario_id,
            "title": data["title"],
            "role": data["role"],
            "goal": data["goal"],
            "status": "paused" if state.paused else "active",
            "version": state.version,
            "paused": state.paused,
            "index": state.index,
            "step_number": min(state.index + 1, len(data["steps"])),
            "total_steps": len(data["steps"]),
            "steps_completed": state.steps_completed,
            "skipped": state.skipped,
            "attempts": state.attempts,
            "translation_mode": state.translation_mode,
            "feedback_timing": state.feedback_timing,
        }

    def _snapshot(self, state: _EnglishState) -> dict:
        return self._public(state)

    def _execute(self, args: dict, key: str, state: _EnglishState | None):
        action = str(args.get("action") or "start").strip().lower()
        if action in {"", "start", "new", "开始"}:
            return self._start(args)
        if state is None:
            raise ActivityError("现在没有正在进行的英语练习，可以说“开始英语点餐”或“练单词”。")
        if action in {"answer", "回答", "reply"}:
            if state.mode == "vocab":
                return self._answer_vocab(args, state)
            return self._answer_scenario(args, state)
        if action in {"explain", "解释", "什么意思", "translate"}:
            return self._explain(args, state)
        if action in {"resume_english", "还是说英语吧", "说英语", "resume_en"}:
            state.translation_mode = False
            prompt = self._current_prompt(state)
            return {
                "ok": True,
                "action": "resume_english",
                "translation_mode": False,
                "public_state": self._public(state),
                "speech": (
                    f"Okay, let's continue in English. {prompt}"
                    if state.mode == "scenario"
                    else prompt
                ),
            }, state
        if action in {"set_feedback", "feedback", "纠错", "纠错方式"}:
            timing = str(args.get("timing") or args.get("value") or "").strip().lower()
            if timing in {"end", "later", "after", "先聊完再纠错", "最后"}:
                timing = "end"
            elif timing in {"immediate", "now", "现在纠正我"}:
                timing = "immediate"
            else:
                raise ActivityError("纠错时机只能是 immediate 或 end。")
            state.feedback_timing = timing
            speech = (
                "好，我会先陪你聊完，结束时再集中纠正。"
                if timing == "end"
                else "好，我会在你说完后及时提醒，但不打断思路。"
            )
            return {
                "ok": True,
                "action": "set_feedback",
                "feedback_timing": timing,
                "public_state": self._public(state),
                "speech": speech,
            }, state
        if action in {"hint", "提示", "clue"}:
            return self._hint(state)
        if action in {"replay", "repeat", "重播", "再说一遍"}:
            return {
                "ok": True,
                "action": "replay",
                "public_state": self._public(state),
                "speech": self._current_prompt(state),
            }, state
        if action in {"pause", "暂停"}:
            state.paused = True
            return {
                "ok": True,
                "action": "pause",
                "paused": True,
                "public_state": self._public(state),
                "speech": "好，英语练习先暂停，当前这一步给你留着。",
            }, state
        if action in {"resume", "继续"}:
            state.paused = False
            return {
                "ok": True,
                "action": "resume",
                "paused": False,
                "public_state": self._public(state),
                "speech": "好，我们继续。",
            }, state
        if action in {"next", "skip", "跳过", "下一步"}:
            if state.paused:
                raise ActivityError("现在是暂停状态，说“继续”再接着练习。")
            state.skipped += 1
            if state.mode == "vocab":
                return self._next_vocab(state, skipped=True)
            return self._advance_scenario(state, skipped=True)
        if action in {"reveal", "公布答案", "揭晓"}:
            if state.mode == "vocab":
                word, zh = state.vocab_word, state.vocab_zh
                return {
                    "ok": True,
                    "action": "reveal",
                    "public_state": self._public(state),
                    "speech": f"这个单词是“{word}”，意思是“{zh}”。这次不计分，可以再练一个。",
                }, None
            raise ActivityError("情景对话可以问“这句什么意思”，没有固定答案要公布。")
        if action in {"stop", "end", "结束", "不玩了", "退出"}:
            return self._stop(state)
        if action in {"status", "状态"}:
            return {
                "ok": True,
                "action": "status",
                "public_state": self._public(state),
                "speech": self._current_prompt(state),
            }, state
        raise ActivityError("英语练习支持 start/answer/explain/resume_english/hint/set_feedback/pause/resume/stop。")

    def _start(self, args: dict):
        requested = args.get("scenario") or args.get("topic") or args.get("text") or ""
        mode = str(args.get("mode") or "").strip().lower()
        scenario = _resolve_scenario(requested)
        if mode in {"vocab", "words", "单词"}:
            scenario = "vocab"
        if scenario is None:
            raise ActivityError("目前有餐厅点餐、购物、校园、问路、自我介绍、机场、面试和单词练习，你想练哪一个？")
        if scenario == "vocab":
            try:
                total = max(1, min(10, int(args.get("count") or 1)))
            except (TypeError, ValueError):
                total = 1
            direction_raw = str(args.get("direction") or "").strip().lower()
            direction = _DIRECTIONS.get(direction_raw) or random.choice(
                ("en_to_zh", "zh_to_en", "spelling")
            )
            level = str(args.get("level") or "").strip().lower()
            state = _EnglishState(
                mode="vocab",
                direction=direction,
                vocab_total=total,
            )
            self._fill_vocab(state, level or "")
            return {
                "ok": True,
                "action": "start",
                "activity_id": "english:vocab",
                "public_state": self._public(state),
                "speech": "好，我们练单词。" + self._vocab_prompt(state),
            }, state
        data = SCENARIOS[scenario]
        timing = "end" if scenario in {"interview", "airport"} else "end"
        if str(args.get("feedback") or "").lower() in {"immediate", "now"}:
            timing = "immediate"
        state = _EnglishState(
            mode="scenario",
            scenario_id=scenario,
            last_prompt=data["steps"][0]["prompt"],
            last_translation=data["steps"][0]["translation"],
            feedback_timing=timing,
        )
        return {
            "ok": True,
            "action": "start",
            "activity_id": f"english:scenario:{scenario}",
            "public_state": self._public(state),
            "speech": (
                f"好，我来当{data['role']}，我们用英语{data['goal']}。"
                f"我先说：{state.last_prompt}"
            ),
        }, state

    def _answer_scenario(self, args: dict, state: _EnglishState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再接着练英语。")
        raw = str(args.get("text") or args.get("answer") or "").strip()
        data = SCENARIOS[state.scenario_id]
        step = data["steps"][state.index]
        if not _EN_RE.search(raw):
            state.attempts += 1
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "english_expected",
                "attempts": state.attempts,
                "public_state": self._public(state),
                "speech": (
                    f"Try saying it in English. 可以试试：{step['hint']}"
                ),
            }, state
        lowered = raw.lower()
        accepted = any(
            str(keyword).lower() in lowered for keyword in step.get("accept", ())
        )
        if not accepted:
            state.attempts += 1
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "reason": "not_matched",
                "attempts": state.attempts,
                "public_state": self._public(state),
                "speech": f"我还没听懂。{step['hint']} 你也可以说“这句什么意思”。",
            }, state
        state.translation_mode = False
        state.attempts = 0
        state.index += 1
        state.steps_completed += 1
        state.score += 1
        return self._advance_scenario(state, skipped=False)

    def _advance_scenario(self, state: _EnglishState, *, skipped: bool):
        data = SCENARIOS[state.scenario_id]
        if state.index >= len(data["steps"]):
            if state.steps_completed >= len(data["steps"]) and state.skipped == 0:
                speech = (
                    f"这一轮{data['title']}完成了，{state.steps_completed}个步骤都表达清楚了。"
                    "我没有做发音评分，只确认了每一步的交流是否完成。"
                )
            else:
                speech = (
                    f"{data['title']}先到这里。你完成了{state.steps_completed}步，"
                    f"跳过了{state.skipped}步。我没有做发音评分。"
                )
            public = self._public(state)
            public["completed"] = True
            return {
                "ok": True,
                "action": "answer" if not skipped else "next",
                "finished": True,
                "steps_completed": state.steps_completed,
                "public_state": public,
                "speech": speech,
            }, None
        step = data["steps"][state.index]
        state.last_prompt = step["prompt"]
        state.last_translation = step["translation"]
        state.translation_mode = False
        prefix = "Okay, let's move on. " if skipped else "Good! "
        return {
            "ok": True,
            "action": "answer" if not skipped else "next",
            "finished": False,
            "steps_completed": state.steps_completed,
            "public_state": self._public(state),
            "speech": f"{prefix}{step['prompt']}",
        }, state

    def _explain(self, args: dict, state: _EnglishState):
        if state.mode != "scenario":
            raise ActivityError("单词练习时可以让我给提示，但不能直接给出答案。")
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再解释。")
        state.translation_mode = True
        step = SCENARIOS[state.scenario_id]["steps"][min(state.index, len(SCENARIOS[state.scenario_id]["steps"]) - 1)]
        return {
            "ok": True,
            "action": "explain",
            "translation_mode": True,
            "public_state": self._public(state),
            "speech": (
                f"我刚才说的是“{state.last_prompt}”，意思是：{state.last_translation}"
                f" 你可以接着回答：{step['example']}"
            ),
        }, state

    def _hint(self, state: _EnglishState):
        if state.mode == "vocab":
            direction = state.direction
            if direction == "en_to_zh":
                speech = f"例句提示：{state.vocab_example}"
            elif direction == "zh_to_en":
                speech = f"英文单词以“{state.vocab_word[:1]}”开头，一共有{len(state.vocab_word)}个字母。"
            else:
                speech = f"拼写以“{state.vocab_word[:1]}”开头，一共有{len(state.vocab_word)}个字母。"
        else:
            step = SCENARIOS[state.scenario_id]["steps"][state.index]
            speech = f"可以试试：{step['hint']}"
        return {
            "ok": True,
            "action": "hint",
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _stop(self, state: _EnglishState):
        if state.mode == "scenario":
            data = SCENARIOS[state.scenario_id]
            speech = (
                f"好，{data['title']}先结束。完成了{state.steps_completed}步。"
                "本轮没有做发音评分。"
            )
        else:
            speech = (
                f"单词练习先结束，完成了{state.vocab_completed}个，共{state.vocab_total}个。"
            )
        return {
            "ok": True,
            "action": "stop",
            "finished": True,
            "public_state": self._public(state),
            "speech": speech,
        }, None

    @staticmethod
    def _current_prompt(state: _EnglishState) -> str:
        if state.mode == "vocab":
            return EnglishPractice._vocab_prompt(state)
        if state.paused:
            return "英语练习先暂停了，说“继续”再接着来。"
        return state.last_prompt

    @staticmethod
    def _fill_vocab(state: _EnglishState, level: str) -> None:
        pool = [
            item
            for item in VOCABULARY
            if (not level or item["level"] == level)
            and item["word"] != state.vocab_word
        ]
        if not pool:
            pool = [item for item in VOCABULARY if item["word"] != state.vocab_word]
        item = random.choice(pool)
        state.vocab_word = item["word"]
        state.vocab_zh = item["zh"]
        state.vocab_example = item["example"]
        state.attempts = 0

    @staticmethod
    def _vocab_prompt(state: _EnglishState) -> str:
        if state.direction == "en_to_zh":
            return f"听英文说中文：“{state.vocab_word}”是什么意思？"
        if state.direction == "zh_to_en":
            return f"听中文说英文：“{state.vocab_zh}”，用英语怎么说？"
        return f"请拼写“{state.vocab_zh}”的英文单词。"

    def _answer_vocab(self, args: dict, state: _EnglishState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再接着练。")
        raw = str(args.get("text") or args.get("answer") or "").strip()
        if state.direction == "en_to_zh":
            correct = state.vocab_zh in raw or raw == state.vocab_zh
        else:
            correct = _normalize_en(raw) == _normalize_en(state.vocab_word)
            if state.direction == "zh_to_en" and not correct:
                # Common short Chinese response cannot satisfy a spoken English task.
                correct = False
        if not correct:
            state.attempts += 1
            return {
                "ok": True,
                "action": "answer",
                "correct": False,
                "attempts": state.attempts,
                "public_state": self._public(state),
                "speech": "还不对，再想一想，也可以说“提示”。",
            }, state
        state.score += 1
        state.vocab_completed += 1
        state.attempts = 0
        feedback = f"答对了！“{state.vocab_word}”就是“{state.vocab_zh}”。例：{state.vocab_example}"
        if state.vocab_completed >= state.vocab_total:
            public = self._public(state)
            public["completed"] = True
            return {
                "ok": True,
                "action": "answer",
                "correct": True,
                "finished": True,
                "public_state": public,
                "speech": (
                    f"{feedback} 这一轮单词练习完成，共{state.vocab_completed}个。"
                    "我没有做发音评分。"
                ),
            }, None
        self._fill_vocab(state, "")
        return {
            "ok": True,
            "action": "answer",
            "correct": True,
            "finished": False,
            "public_state": self._public(state),
            "speech": f"{feedback} {self._vocab_prompt(state)}",
        }, state

    def _next_vocab(self, state: _EnglishState, *, skipped: bool):
        if state.vocab_completed >= state.vocab_total:
            return self._stop(state)
        # A skipped word still counts toward the requested round so progress is bounded.
        state.vocab_total = max(state.vocab_total, state.vocab_completed + 1)
        state.score = max(0, state.score)
        self._fill_vocab(state, "")
        return {
            "ok": True,
            "action": "next",
            "skipped": skipped,
            "public_state": self._public(state),
            "speech": "换一个单词。" + self._vocab_prompt(state),
        }, state
