"""Session-scoped interactive adventure with explicit inventory and facts."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .base import ActivityError, StagedActivity

_ITEM_WORDS = ("电池", "手电筒", "急救包", "银色羽毛")


def _has(text: str, *words: str) -> bool:
    return any(word in text for word in words)


@dataclass(slots=True)
class _StoryState:
    theme: str = "太空探险"
    title: str = "星际冒险"
    role: str = "宇宙飞船队长"
    scene_id: str = "arrival"
    scene_text: str = ""
    facts: list[str] = field(default_factory=list)
    backpack: list[str] = field(default_factory=lambda: ["手电筒", "电池", "急救包"])
    used_items: list[str] = field(default_factory=list)
    checkpoints: list[dict] = field(default_factory=list)
    turn_count: int = 0
    version: int = 1
    paused: bool = False
    updated_at: float = field(default_factory=time.monotonic)

    def checkpoint(self) -> dict:
        return {
            "scene_id": self.scene_id,
            "scene_text": self.scene_text,
            "facts": list(self.facts),
            "backpack": list(self.backpack),
            "used_items": list(self.used_items),
            "turn_count": self.turn_count,
        }

    def restore(self, data: dict) -> None:
        self.scene_id = str(data.get("scene_id") or self.scene_id)
        self.scene_text = str(data.get("scene_text") or self.scene_text)
        self.facts = list(data.get("facts") or [])
        self.backpack = list(data.get("backpack") or [])
        self.used_items = list(data.get("used_items") or [])
        self.turn_count = int(data.get("turn_count") or 0)


_INTRO = (
    "飞船降落在一颗蓝色星球上。森林里有一盏灯在闪，城堡门口留着一排脚印。"
    "你的背包里有手电筒、电池和急救包，机器人小星跟在你身边。"
    "队长，你想先去哪儿？可以说去森林、去城堡、查看脚印，或者把物品送给小星。"
)

_SCENES = {
    "arrival": _INTRO,
    "forest": (
        "电量充足的小星举着灯，带你走进森林。原来那盏闪着的灯是一只萤火虫提着小灯笼。"
        "它愿意在前面带路。你们继续往前走，发现了一条通往城堡的小路。"
    ),
    "castle": (
        "你们来到城堡门口，脚印一直延伸到门后。门没有锁，轻轻一推就开了。"
        "大厅中央放着一个空空的机器人底座，墙上画着一颗蓝色星球。"
    ),
    "trail": (
        "机器人小星沿着脚印走了一圈，发现脚印只有左脚的。"
        "它在一棵树下拾起一片银色羽毛，交到了你手里。"
        "城堡方向又传来一阵轻轻的铃声。"
    ),
}


class StoryAdventure(StagedActivity):
    kind = "story"
    MUTATING_ACTIONS = frozenset(
        {
            "start",
            "new",
            "answer",
            "continue",
            "continue_story",
            "rewind",
            "restart",
            "pause",
            "resume",
            "stop",
            "end",
        }
    )

    def _public(self, state: _StoryState) -> dict:
        return {
            "activity_id": f"story:{state.theme}",
            "kind": self.kind,
            "theme": state.theme,
            "title": state.title,
            "role": state.role,
            "status": "paused" if state.paused else "active",
            "version": state.version,
            "scene_id": state.scene_id,
            "scene_text": state.scene_text,
            "facts": list(state.facts),
            "backpack": list(state.backpack),
            "used_items": list(state.used_items),
            "checkpoints": len(state.checkpoints),
            "turn_count": state.turn_count,
        }

    def _snapshot(self, state: _StoryState) -> dict:
        data = self._public(state)
        data["paused"] = state.paused
        return data

    def restore_snapshot(self, session_key: str, snapshot: dict) -> dict:
        """Restore one explicit profile save into a fresh session.

        The caller has already checked profile binding, permission and the
        saved content library version.  Only bounded story fields are copied;
        no transcript or free-form model state is accepted here.
        """
        if not isinstance(snapshot, dict):
            raise ActivityError("故事存档内容不完整，无法恢复。")
        def _clean_checkpoint(raw: dict) -> dict:
            return {
                "scene_id": str(raw.get("scene_id") or "arrival")[:40],
                "scene_text": str(raw.get("scene_text") or "")[:1200],
                "facts": [
                    str(item)[:160]
                    for item in list(raw.get("facts") or [])[:24]
                    if isinstance(item, (str, int, float))
                ],
                "backpack": [
                    str(item)[:40]
                    for item in list(raw.get("backpack") or [])[:20]
                    if isinstance(item, (str, int, float))
                ],
                "used_items": [
                    str(item)[:40]
                    for item in list(raw.get("used_items") or [])[:20]
                    if isinstance(item, (str, int, float))
                ],
                "turn_count": max(0, min(10000, int(raw.get("turn_count") or 0))),
            }

        checkpoints = [
            _clean_checkpoint(item)
            for item in list(snapshot.get("checkpoints") or [])[-8:]
            if isinstance(item, dict)
        ]
        self._states[session_key] = _StoryState(
            theme=str(snapshot.get("theme") or "太空探险")[:40],
            title=str(snapshot.get("title") or "星际冒险")[:60],
            role=str(snapshot.get("role") or "宇宙飞船队长")[:40],
            scene_id=str(snapshot.get("scene_id") or "arrival")[:40],
            scene_text=str(snapshot.get("scene_text") or _INTRO)[:1200],
            facts=[
                str(fact)[:160]
                for fact in list(snapshot.get("facts") or [])[:24]
                if isinstance(fact, (str, int, float))
            ],
            backpack=[
                str(item)[:40]
                for item in list(snapshot.get("backpack") or [])[:20]
                if isinstance(item, (str, int, float))
            ],
            used_items=[
                str(item)[:40]
                for item in list(snapshot.get("used_items") or [])[:20]
                if isinstance(item, (str, int, float))
            ],
            turn_count=max(0, min(10000, int(snapshot.get("turn_count") or 0))),
            checkpoints=checkpoints,
            version=1,
            paused=False,
        )
        return self._public(self._states[session_key])

    def export_snapshot(self, session_key: str) -> dict | None:
        """Export the exact recoverable story state for one authorized save."""
        key = self._key(session_key)
        state = self._states.get(key)
        if state is None:
            return None
        snapshot = self._public(state)
        snapshot["paused"] = state.paused
        snapshot["checkpoints"] = [dict(item) for item in state.checkpoints[-8:]]
        return snapshot

    def _execute(self, args: dict, key: str, state: _StoryState | None):
        action = str(args.get("action") or "start").strip().lower()
        if action in {"", "start", "new", "开始"}:
            return self._start(args)
        if state is None:
            raise ActivityError("现在没有进行中的互动故事，可以说“开始太空探险故事”。")
        if action in {"answer", "回答", "act", "choose"}:
            return self._answer(args, state)
        if action in {"continue", "continue_story", "继续", "继续冒险", "接着"}:
            return self._continue(state)
        if action in {"replay", "repeat", "重播", "重听", "重听这一段"}:
            return {
                "ok": True,
                "action": "replay",
                "public_state": self._public(state),
                "speech": state.scene_text,
            }, state
        if action in {"rewind", "back", "重来", "从上一个选择重来", "换个结局"}:
            if not state.checkpoints:
                return {
                    "ok": True,
                    "action": "rewind",
                    "public_state": self._public(state),
                    "speech": "现在还没有可以退回的上一个选择，我们先按当前剧情继续。",
                }, state
            state.restore(state.checkpoints.pop())
            return {
                "ok": True,
                "action": "rewind",
                "public_state": self._public(state),
                "speech": "好，我们退回到上一个选择之前。" + state.scene_text,
            }, state
        if action in {"restart", "重新开始"}:
            fresh = _StoryState()
            fresh.version = state.version
            return {
                "ok": True,
                "action": "restart",
                "public_state": self._public(fresh),
                "speech": fresh.scene_text,
            }, fresh
        if action in {"pause", "暂停"}:
            state.paused = True
            return {
                "ok": True,
                "action": "pause",
                "paused": True,
                "public_state": self._public(state),
                "speech": "好，故事先暂停在现在这一段，说“继续冒险”我们再接着来。",
            }, state
        if action in {"resume", "继续故事"}:
            state.paused = False
            return {
                "ok": True,
                "action": "resume",
                "paused": False,
                "public_state": self._public(state),
                "speech": "好，我们继续。" + state.scene_text,
            }, state
        if action in {"stop", "end", "结束", "结束故事", "不玩了"}:
            return {
                "ok": True,
                "action": "stop",
                "finished": True,
                "public_state": self._public(state),
                "speech": (
                    f"好，《{state.title}》今天先到这里。你探索了{state.turn_count}个情节，"
                    f"背包里还剩{'、'.join(state.backpack) or '空'}。"
                ),
            }, None
        if action in {"status", "状态", "前情", "回顾"}:
            return {
                "ok": True,
                "action": "status",
                "public_state": self._public(state),
                "speech": state.scene_text,
            }, state
        raise ActivityError("互动故事支持 start/answer/continue/replay/rewind/pause/resume/stop。")

    def _start(self, args: dict):
        theme = str(args.get("theme") or "").strip()
        role = str(args.get("role") or "").strip()
        state = _StoryState(
            theme=theme or "太空探险",
            title="星际冒险",
            role=role or "宇宙飞船队长",
            scene_id="arrival",
            scene_text=_INTRO,
            facts=[
                "飞船降落在蓝色星球",
                "森林里有一盏灯在闪",
                "城堡门口有一排脚印",
                "机器人小星跟着队长",
            ],
        )
        return {
            "ok": True,
            "action": "start",
            "activity_id": self._public(state)["activity_id"],
            "public_state": self._public(state),
            "speech": _INTRO,
        }, state

    def _answer(self, args: dict, state: _StoryState):
        if state.paused:
            raise ActivityError("现在是暂停状态，说“继续冒险”再接着探索。")
        text = str(
            args.get("text") or args.get("answer") or args.get("action_text") or ""
        ).strip()
        if not text:
            raise ActivityError("告诉我队长想做什么，例如“去森林”或“把电池送给小星”。")
        # A question about prior story content is read-only and uses only stored facts.
        if _has(text, "刚才", "之前", "前情", "有什么", "记得") and _has(text, "森林", "城堡", "线索", "物品", "背包"):
            return self._recall(state, text)
        before = state.checkpoint()
        changed = False
        speech = ""
        # Item transfer: only an item still in this story's backpack can be given.
        if _has(text, "送", "交给", "给", "使用", "装") and _has(text, "电池", "手电筒", "急救包", "银色羽毛"):
            item = next(
                (name for name in _ITEM_WORDS if name in text),
                "",
            )
            if item:
                if item in state.backpack:
                    state.backpack.remove(item)
                    state.used_items.append(item)
                    if item == "电池":
                        state.facts.append("已把电池送给机器人小星")
                        state.scene_id = "robot_powered"
                        state.scene_text = (
                            "机器人小星接过电池，胸口的灯亮了起来。它高兴地说：“谢谢你，队长！”"
                            "现在小星电量充足。背包里只剩下手电筒和急救包。"
                        )
                        speech = (
                            "你从背包里拿出电池送给机器人小星。小星胸口的灯亮了起来，"
                            "它说：“谢谢队长！”现在背包里还有手电筒和急救包，小星电量充足。"
                        )
                    else:
                        state.facts.append(f"已把{item}交给同伴")
                        speech = f"你把{item}交给了同伴。背包里现在还剩{'、'.join(state.backpack) or '空'}。"
                    changed = True
                else:
                    speech = (
                        f"背包里现在没有{item}了，不能再次送出。"
                        + (
                            "机器人小星正在用已经送给它的电池。"
                            if item == "电池"
                            else f"现在背包里有{'、'.join(state.backpack) or '空'}。"
                        )
                    )
        elif _has(text, "背包", "装备", "物品", "有什么") and _has(text, "看看", "查看", "还有", "现在", "我"):
            speech = (
                f"你的背包里现在有{'、'.join(state.backpack) or '空'}。"
                "已经送出的物品不会重新出现。"
            )
        elif _has(text, "森林", "萤火虫"):
            state.scene_id = "forest"
            state.scene_text = _SCENES["forest"]
            state.facts.append("队长和小星走进森林，遇见提灯的萤火虫")
            speech = state.scene_text
            changed = True
        elif _has(text, "城堡"):
            state.scene_id = "castle"
            state.scene_text = _SCENES["castle"]
            state.facts.append("队长来到城堡门口并推开门")
            speech = state.scene_text
            changed = True
        elif _has(text, "脚印", "脚印看看", "机器人") and _has(text, "看", "查", "跟", "沿", "让"):
            state.scene_id = "trail"
            state.scene_text = _SCENES["trail"]
            state.facts.append("小星沿脚印查看，发现只有左脚的脚印")
            if "银色羽毛" not in state.backpack and "银色羽毛" not in state.used_items:
                state.backpack.append("银色羽毛")
            speech = state.scene_text + "背包里多了一片银色羽毛。"
            changed = True
        elif _has(text, "继续", "往前走", "出发", "然后"):
            return self._continue(state)
        else:
            speech = (
                "队长，这个想法我记下了。你可以试着说“去森林”“去城堡”“查看脚印”、"
                "“把电池送给小星”，或者“继续冒险”。"
            )
        if changed:
            state.checkpoints.append(before)
            # Keep a short history of branch points for rewind.
            state.checkpoints = state.checkpoints[-8:]
            state.turn_count += 1
        return {
            "ok": True,
            "action": "answer",
            "advanced": changed,
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _recall(self, state: _StoryState, text: str):
        facts = "；".join(state.facts[-6:])
        speech = f"我们只使用已经确认的故事事实：{facts}。"
        if "背包" in text or "物品" in text:
            speech += f" 背包里现在有{'、'.join(state.backpack) or '空'}。"
        return {
            "ok": True,
            "action": "status",
            "public_state": self._public(state),
            "speech": speech,
        }, state

    def _continue(self, state: _StoryState):
        if state.paused:
            raise ActivityError("故事现在是暂停状态，说“继续冒险”要先恢复故事。")
        before = state.checkpoint()
        if state.scene_id in {"arrival", "robot_powered"}:
            state.scene_id = "forest"
            state.scene_text = _SCENES["forest"]
            state.facts.append("小星电量充足，和队长走进森林")
            speech = _SCENES["forest"]
        elif state.scene_id == "forest":
            state.scene_id = "castle"
            state.scene_text = _SCENES["castle"]
            state.facts.append("队长和小星来到城堡")
            speech = _SCENES["castle"]
        elif state.scene_id == "castle":
            state.scene_text = (
                "你把手电筒照向大厅深处，发现墙上有一个需要物品才能打开的圆形机关。"
                "小星提醒你，可以看看背包里还剩下什么。"
            )
            state.facts.append("城堡大厅深处有圆形机关")
            speech = state.scene_text
        else:
            state.scene_text = _SCENES.get(state.scene_id, state.scene_text)
            speech = state.scene_text
        state.checkpoints.append(before)
        state.checkpoints = state.checkpoints[-8:]
        state.turn_count += 1
        return {
            "ok": True,
            "action": "continue",
            "advanced": True,
            "public_state": self._public(state),
            "speech": speech,
        }, state
