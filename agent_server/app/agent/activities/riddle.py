"""Guess-a-number and curated riddle games."""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field

from ...knowledge.math_quiz import parse_answer
from .base import ActivityError, StagedActivity

RIDDLES: tuple[dict, ...] = (
    {
        "id": "riddle-001",
        "clue": "身穿绿衣裳，肚里水汪汪，生的子儿多，个个黑脸膛。打一水果。",
        "answer": "西瓜",
        "aliases": ("西瓜", "大西瓜"),
        "hint": "它是夏天常见的大水果，切开是红色的。",
        "explanation": "西瓜外皮绿色，里面多汁，红色的果肉里有很多黑籽。",
    },
    {
        "id": "riddle-002",
        "clue": "麻屋子，红帐子，里面住着白胖子。打一植物果实。",
        "answer": "花生",
        "aliases": ("花生", "落花生"),
        "hint": "它的壳上有花纹，里面是红色的薄皮。",
        "explanation": "花生的壳像麻屋子，红色的种皮像帐子，白色果仁像白胖子。",
    },
    {
        "id": "riddle-003",
        "clue": "一个小姑娘，生在水中央，身穿粉红衫，坐在绿船上。打一花卉。",
        "answer": "荷花",
        "aliases": ("荷花", "莲花"),
        "hint": "它开在夏天池塘里，叶子像绿色的大圆盘。",
        "explanation": "荷花生长在水中，粉红的花瓣和绿色的荷叶让它像坐在绿船上。",
    },
    {
        "id": "riddle-004",
        "clue": "耳朵像蒲扇，身子像小山，鼻子长又长，帮人把活干。打一动物。",
        "answer": "大象",
        "aliases": ("大象", "象"),
        "hint": "它有很长的鼻子，鼻子可以用来吸水、卷东西。",
        "explanation": "大象耳朵大、身体壮实，长长的鼻子能帮它喝水和拿东西。",
    },
    {
        "id": "riddle-005",
        "clue": "有头没有颈，身上冷冰冰，有翅不能飞，无脚也能行。打一动物。",
        "answer": "鱼",
        "aliases": ("鱼", "鱼儿", "小鱼"),
        "hint": "它生活在水里，用鳍游泳、用鳃呼吸。",
        "explanation": "鱼有头没有明显的脖子，身体滑凉，鱼鳍像翅膀，靠游动前进。",
    },
    {
        "id": "riddle-006",
        "clue": "千条线，万条线，掉到水里看不见。打一自然现象。",
        "answer": "雨",
        "aliases": ("雨", "雨水", "下雨"),
        "hint": "它从云里落下来，落到地上会变湿，落进水里就不见了。",
        "explanation": "雨滴从云中落下形成一条条雨线，汇入水面后就看不见单独的线了。",
    },
    {
        "id": "riddle-007",
        "clue": "有时圆，有时弯，有时挂在天边，有时落在水面。打一自然物。",
        "answer": "月亮",
        "aliases": ("月亮", "月儿", "明月"),
        "hint": "它在夜晚很亮，会从弯弯的月牙变成圆圆的满月。",
        "explanation": "月亮本身不发光，我们看到的是反射阳光的明亮部分，所以会呈现圆缺变化。",
    },
    {
        "id": "riddle-008",
        "clue": "白娃娃，爬黑墙，越爬个儿越变小，最后只剩半截长。打一文具。",
        "answer": "粉笔",
        "aliases": ("粉笔", "白色粉笔"),
        "hint": "老师常用它在黑板上写字。",
        "explanation": "白粉笔在黑板上写字会慢慢变短。",
    },
)


@dataclass(slots=True)
class _RiddleState:
    mode: str
    version: int = 1
    updated_at: float = field(default_factory=time.monotonic)
    paused: bool = False
    score: int = 0
    attempts: int = 0
    low: int = 1
    high: int = 100
    target: int = 0
    riddle_id: str = ""
    revealed: bool = False
    finished: bool = False


class RiddleGame(StagedActivity):
    kind = "riddle"
    MUTATING_ACTIONS = frozenset(
        {"start", "new", "answer", "reveal", "pause", "resume", "stop", "end"}
    )

    def _public(self, state: _RiddleState) -> dict:
        if state.mode == "number":
            return {
                "activity_id": f"riddle:number:{state.low}:{state.high}",
                "kind": self.kind,
                "mode": "number",
                "status": "paused" if state.paused else "active",
                "version": state.version,
                "paused": state.paused,
                "low": state.low,
                "high": state.high,
                "attempts": state.attempts,
                "score": state.score,
                "target": state.target if state.revealed else None,
            }
        return {
            "activity_id": f"riddle:riddle:{state.riddle_id}",
            "kind": self.kind,
            "mode": "riddle",
            "status": "paused" if state.paused else "active",
            "version": state.version,
            "paused": state.paused,
            "attempts": state.attempts,
            "score": state.score,
            "target": self._riddle(state.riddle_id)["answer"] if state.revealed else "",
        }

    def _snapshot(self, state: _RiddleState) -> dict:
        return self._public(state)

    @staticmethod
    def _riddle(riddle_id: str) -> dict:
        for item in RIDDLES:
            if item["id"] == riddle_id:
                return item
        raise ActivityError("谜语不存在。")

    def _execute(self, args: dict, key: str, state: _RiddleState | None):
        action = str(args.get("action") or "start").strip().lower()
        if action in {"", "start", "new", "开始", "换一题"}:
            return self._start(args)
        if state is None:
            raise ActivityError("现在没有正在进行的猜谜游戏，可以说“猜谜语”或“猜数字”。")
        if action in {"answer", "回答", "猜", "guess"}:
            if state.mode == "number":
                return self._answer_number(args, state)
            return self._answer_riddle(args, state)
        if action in {"hint", "提示", "clue"}:
            return self._hint(state)
        if action in {"reveal", "公布答案", "揭晓", "告诉我"}:
            return self._reveal(state)
        if action in {"pause", "暂停"}:
            state.paused = True
            return {"ok": True, "action": "pause", "paused": True,
                    "public_state": self._public(state),
                    "speech": "好，猜谜先暂停，进度留着。"}, state
        if action in {"resume", "继续"}:
            state.paused = False
            return {"ok": True, "action": "resume", "paused": False,
                    "public_state": self._public(state),
                    "speech": self._prompt(state)}, state
        if action in {"stop", "end", "结束", "不玩了", "退出"}:
            return {"ok": True, "action": "stop", "finished": True,
                    "public_state": self._public(state),
                    "speech": "好，猜谜先到这里。"}, None
        if action in {"status", "状态", "replay", "repeat", "重播"}:
            return {"ok": True, "action": "status", "public_state": self._public(state),
                    "speech": self._prompt(state)}, state
        raise ActivityError("猜谜支持 start/answer/hint/reveal/pause/resume/stop。")

    def _start(self, args: dict):
        mode = str(args.get("mode") or args.get("kind") or "riddle").strip().lower()
        if mode in {"number", "数字", "猜数字"}:
            try:
                low = int(args.get("low") or 1)
                high = int(args.get("high") or 100)
            except (TypeError, ValueError) as exc:
                raise ActivityError("数字范围要写成整数。") from exc
            if high - low < 2 or high > 10000 or low < 0:
                raise ActivityError("数字范围太小或超出支持范围，请换一个 0 到 10000 内的范围。")
            state = _RiddleState(
                mode="number", low=low, high=high, target=random.randint(low, high)
            )
            return {
                "ok": True,
                "action": "start",
                "activity_id": self._public(state)["activity_id"],
                "public_state": self._public(state),
                "speech": f"我想好了一个{low}到{high}之间的整数。你来猜猜看，每次说一个数字。",
            }, state
        target_id = str(args.get("id") or "").strip()
        if target_id:
            item = self._riddle(target_id)
        else:
            item = random.choice(RIDDLES)
        state = _RiddleState(mode="riddle", riddle_id=item["id"])
        return {
            "ok": True,
            "action": "start",
            "activity_id": self._public(state)["activity_id"],
            "public_state": self._public(state),
            "speech": f"猜个谜语：{item['clue']}",
        }, state

    def _answer_number(self, args: dict, state: _RiddleState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再猜。")
        given = parse_answer(args.get("text") or args.get("answer") or args.get("guess"), strict=True)
        if given is None:
            raise ActivityError("请说一个明确的整数，例如 42。")
        if given < state.low or given > state.high:
            return {
                "ok": True, "action": "answer", "correct": False,
                "in_range": False, "public_state": self._public(state),
                "speech": f"{given}超出了{state.low}到{state.high}的范围，这次不计次数。",
            }, state
        state.attempts += 1
        if given == state.target:
            state.score += 1
            state.revealed = True
            return {
                "ok": True, "action": "answer", "correct": True, "finished": True,
                "guess_count": state.attempts,
                "public_state": {**self._public(state), "target": state.target},
                "speech": f"猜对了！答案就是{state.target}，你一共猜了{state.attempts}次。",
            }, None
        direction = "小了，往大一点想。" if given < state.target else "大了，往小一点想。"
        return {
            "ok": True, "action": "answer", "correct": False,
            "guess_count": state.attempts, "public_state": self._public(state),
            "speech": direction,
        }, state

    def _answer_riddle(self, args: dict, state: _RiddleState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续”再猜。")
        item = self._riddle(state.riddle_id)
        raw = re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", str(args.get("text") or args.get("answer") or args.get("guess") or ""))
        if not raw:
            raise ActivityError("请说出你猜的答案。")
        if raw == item["answer"] or raw in item["aliases"]:
            state.attempts += 1
            state.score += 1
            state.revealed = True
            return {
                "ok": True, "action": "answer", "correct": True, "finished": True,
                "public_state": {**self._public(state), "target": item["answer"]},
                "speech": (
                    f"猜对了，是{item['answer']}！{item['explanation']}"
                ),
            }, None
        state.attempts += 1
        return {
            "ok": True, "action": "answer", "correct": False,
            "public_state": self._public(state),
            "speech": "还不是这个答案，再想一想。需要的话可以说“提示”，或者“公布答案”。",
        }, state

    def _hint(self, state: _RiddleState):
        if state.mode == "number":
            if state.attempts == 0:
                span = state.high - state.low + 1
                speech = f"答案在{state.low}到{state.high}之间，一共{span}个整数。"
            else:
                speech = f"继续缩小范围，答案还在{state.low}到{state.high}之间。"
        else:
            item = self._riddle(state.riddle_id)
            speech = item["hint"]
        return {"ok": True, "action": "hint", "public_state": self._public(state),
                "speech": speech}, state

    def _reveal(self, state: _RiddleState):
        state.revealed = True
        if state.mode == "number":
            target = state.target
            speech = f"答案就是{target}。这次已经公布，不计分；想继续可以再开一局。"
        else:
            item = self._riddle(state.riddle_id)
            speech = f"谜底是{item['answer']}。{item['explanation']}"
        public = self._public(state)
        if state.mode == "number":
            public["target"] = state.target
        return {"ok": True, "action": "reveal", "finished": True,
                "public_state": public, "speech": speech}, None

    @staticmethod
    def _prompt(state: _RiddleState) -> str:
        if state.mode == "number":
            return f"请猜一个{state.low}到{state.high}之间的整数。"
        return RiddleGame._riddle(state.riddle_id)["clue"]
