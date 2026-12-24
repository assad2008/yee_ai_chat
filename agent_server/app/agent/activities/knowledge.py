"""One-question-at-a-time encyclopedia true/false challenge."""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field

from ...knowledge.encyclopedia_data import (
    TOPIC_LABELS,
    questions_for_topic,
)
from .base import ActivityError, StagedActivity


@dataclass(slots=True)
class _KnowledgeState:
    topic: str = "mixed"
    ids: list[str] = field(default_factory=list)
    index: int = 0
    score: int = 0
    answered: int = 0
    attempts: int = 0
    revealed: bool = False
    paused: bool = False
    version: int = 1
    updated_at: float = field(default_factory=time.monotonic)

    @property
    def current_id(self) -> str:
        return self.ids[self.index] if self.index < len(self.ids) else ""


_YES = re.compile(r"^(?:对|正确|真的|是|没错|对的|yes|true|√)$", re.I)
_NO = re.compile(r"^(?:错|错误|假的|不是|不对|no|false|×|错的)$", re.I)


def _answer_bool(raw: object) -> bool | None:
    value = re.sub(r"[\s，,。.!！?？]", "", str(raw or ""))
    value = re.sub(r"^(?:我选|我觉得|答案是|应该是|选)", "", value)
    if _NO.fullmatch(value):
        return False
    if _YES.fullmatch(value):
        return True
    return None


class KnowledgeQuiz(StagedActivity):
    kind = "knowledge"
    MUTATING_ACTIONS = frozenset(
        {
            "start",
            "new",
            "answer",
            "reveal",
            "pause",
            "resume",
            "stop",
            "end",
        }
    )

    def _all_questions(self) -> list[dict]:
        items = questions_for_topic("mixed")
        store = getattr(self, "content_store", None)
        if store is not None:
            try:
                custom = store.list_published("knowledge")
            except Exception:
                custom = []
            for raw in custom:
                if not isinstance(raw, dict):
                    continue
                answer = raw.get("answer")
                if not isinstance(answer, bool):
                    text = str(raw.get("answer_text") or answer).strip()
                    if text in {"对", "正确", "true", "是"}:
                        answer = True
                    elif text in {"错", "错误", "false", "不是"}:
                        answer = False
                    else:
                        continue
                items.append(
                    {
                        "id": str(raw.get("id") or "custom"),
                        "topic": str(raw.get("topic") or "general").lower(),
                        "question": str(raw.get("question") or ""),
                        "answer": answer,
                        "answer_text": "对" if answer else "错",
                        "explanation": str(raw.get("explanation") or ""),
                        "source": str(raw.get("source") or "管理员审核题库"),
                    }
                )
        return items

    def _pool(self, topic: str) -> list[dict]:
        items = self._all_questions()
        if topic in {"mixed", ""}:
            return items
        return [item for item in items if item.get("topic") == topic]

    def _question(self, question_id: str) -> dict:
        for item in self._all_questions():
            if item["id"] == question_id:
                return item
        raise ActivityError("这道百科题暂时找不到，请重新开始一关。")

    def _public(self, state: _KnowledgeState) -> dict:
        item = self._question(state.current_id) if state.current_id else {}
        public = {
            "activity_id": f"knowledge:{state.topic}",
            "kind": self.kind,
            "mode": "true_false",
            "topic": state.topic,
            "topic_label": TOPIC_LABELS.get(state.topic, state.topic),
            "status": "paused" if state.paused else "active",
            "version": state.version,
            "paused": state.paused,
            "question_number": state.index + 1,
            "total": len(state.ids),
            "score": state.score,
            "answered": state.answered,
            "attempts": state.attempts,
            "question_id": state.current_id,
            "question": item.get("question", ""),
            "revealed": state.revealed,
            "source": item.get("source", "") if state.revealed else "",
        }
        if state.revealed:
            public["answer"] = item.get("answer_text", "")
            public["explanation"] = item.get("explanation", "")
        return public

    def _snapshot(self, state: _KnowledgeState) -> dict:
        return self._public(state)

    def _prompt(self, state: _KnowledgeState) -> str:
        if not state.current_id:
            return "这一关已经结束，可以重新开始。"
        item = self._question(state.current_id)
        number = state.index + 1
        return (
            f"第{number}题，判断对错：{item['question']} "
            "请回答“对”或“错”。"
        )

    def _execute(self, args: dict, key: str, state: _KnowledgeState | None):
        action = str(args.get("action") or "start").strip().lower()
        if action in {"", "start", "new", "开始", "换一题", "重启"}:
            return self._start(args)
        if state is None:
            raise ActivityError("现在没有正在进行的百科闯关，可以说“来一局百科闯关”。")
        if action in {"answer", "回答", "回答对错", "判断"}:
            return self._answer(args, state)
        if action in {"hint", "提示"}:
            item = self._question(state.current_id)
            if state.revealed:
                return {
                    "ok": True,
                    "action": "hint",
                    "public_state": self._public(state),
                    "speech": item["explanation"],
                }, state
            return {
                "ok": True,
                "action": "hint",
                "public_state": self._public(state),
                "speech": "想一想题干里的关键词，再从学过的知识里判断它是对还是错。",
            }, state
        if action in {"reveal", "公布答案", "揭晓", "告诉我答案"}:
            return self._reveal(state)
        if action in {"pause", "暂停"}:
            state.paused = True
            return {
                "ok": True,
                "action": "pause",
                "paused": True,
                "public_state": self._public(state),
                "speech": "好，百科闯关先暂停，题目和得分保留。",
            }, state
        if action in {"resume", "继续"}:
            state.paused = False
            return {
                "ok": True,
                "action": "resume",
                "paused": False,
                "public_state": self._public(state),
                "speech": "好，我们继续。" + self._prompt(state),
            }, state
        if action in {"status", "状态", "replay", "repeat", "重播"}:
            return {
                "ok": True,
                "action": "status",
                "public_state": self._public(state),
                "speech": self._prompt(state),
            }, state
        if action in {"stop", "end", "结束", "不玩了", "退出"}:
            return {
                "ok": True,
                "action": "stop",
                "finished": True,
                "public_state": self._public(state),
                "speech": (
                    f"好，百科闯关先到这里。这一轮答对{state.score}题，"
                    f"共回答了{state.answered}题。"
                ),
            }, None
        raise ActivityError("百科闯关支持 start/answer/hint/reveal/pause/resume/stop。")

    def _start(self, args: dict):
        topic = str(args.get("topic") or args.get("theme") or "mixed").strip().lower()
        aliases = {
            "恐龙": "dinosaur",
            "天文": "astronomy",
            "历史": "history",
            "科学": "general",
            "常识": "general",
            "综合": "mixed",
            "百科": "mixed",
        }
        topic = aliases.get(topic, topic)
        pool = self._pool(topic)
        if not pool:
            raise ActivityError("这个主题暂时没有审核过的题目，换一个主题吧。")
        raw_count = args.get("count")
        if raw_count in (None, ""):
            count = min(5, len(pool))
        else:
            try:
                count = int(raw_count)
            except (TypeError, ValueError) as exc:
                raise ActivityError("题量要写成整数。") from exc
            if count < 1 or count > 10:
                raise ActivityError("每轮百科闯关支持 1 到 10 道题。")
            if count > len(pool):
                label = TOPIC_LABELS.get(topic, topic)
                raise ActivityError(
                    f"当前{label}题库只有 {len(pool)} 道已审核的题，要不要先做 {len(pool)} 道？"
                )
        ids = [item["id"] for item in random.sample(pool, count)]
        state = _KnowledgeState(topic=topic, ids=ids)
        return {
            "ok": True,
            "action": "start",
            "activity_id": self._public(state)["activity_id"],
            "public_state": self._public(state),
            "speech": (
                f"好，百科闯关开始，主题是{TOPIC_LABELS.get(topic, topic)}。"
                + self._prompt(state)
            ),
        }, state

    def _answer(self, args: dict, state: _KnowledgeState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再答题。")
        item = self._question(state.current_id)
        given = _answer_bool(
            args.get("text") or args.get("answer") or args.get("judge")
        )
        if given is None:
            return {
                "ok": True,
                "action": "answer",
                "accepted": False,
                "correct": None,
                "public_state": self._public(state),
                "speech": "请明确回答“对”或者“错”。",
            }, state
        correct = given == bool(item["answer"])
        if correct:
            state.score += 1
            state.answered += 1
            state.revealed = True
            speech = (
                f"回答正确！{item['explanation']}（来源：{item['source']}）"
            )
            result = self._finish_or_next(state, speech, action="answer", correct=True)
            return result, None if result.get("finished") else state
        state.attempts += 1
        if state.attempts < 2:
            return {
                "ok": True,
                "action": "answer",
                "accepted": True,
                "correct": False,
                "public_state": self._public(state),
                "speech": "再想一想。可以从题干里找一个关键词来判断。",
            }, state
        state.answered += 1
        state.revealed = True
        speech = (
            f"正确答案是“{item['answer_text']}”。{item['explanation']}"
            f"（来源：{item['source']}）"
        )
        result = self._finish_or_next(state, speech, action="answer", correct=False)
        return result, None if result.get("finished") else state

    def _reveal(self, state: _KnowledgeState):
        item = self._question(state.current_id)
        state.answered += 1
        state.revealed = True
        speech = (
            f"答案是“{item['answer_text']}”。{item['explanation']}"
            f"（来源：{item['source']}）"
        )
        result = self._finish_or_next(state, speech, action="reveal", correct=False)
        result["revealed_answer"] = item["answer_text"]
        return result, None if result.get("finished") else state

    def _finish_or_next(
        self,
        state: _KnowledgeState,
        speech: str,
        *,
        action: str,
        correct: bool,
    ) -> dict:
        revealed_public = self._public(state)
        if state.index + 1 >= len(state.ids):
            public = {**revealed_public, "finished": True}
            return {
                "ok": True,
                "action": action,
                "correct": correct,
                "finished": True,
                "public_state": public,
                "speech": speech + f" 这一轮答对{state.score}题，共回答了{state.answered}题。",
            }
        state.index += 1
        state.attempts = 0
        state.revealed = False
        return {
            "ok": True,
            "action": action,
            "correct": correct,
            "finished": False,
            "previous_explanation": speech,
            "public_state": self._public(state),
            "speech": speech + " 下一题：" + self._prompt(state),
        }


__all__ = ["KnowledgeQuiz"]
