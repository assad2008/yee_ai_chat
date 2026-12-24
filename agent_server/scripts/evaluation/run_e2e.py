"""一～三阶段真实模型 + 真实天气端到端验收（只读验证，不改业务规则）。

用法（在 agent_server/ 目录）：
    python -m scripts.evaluation.run_e2e --out ../docs/acceptance/e2e.json

每条场景最多走几次真实对话；只断言确定的业务结果（工具、日期、状态、
数值），不把模型措辞写死。失败会原样记录在 JSON 的 detail 中。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.evaluation.harness import EvalSession, eval_settings  # noqa: E402
from app.core.profile_store import PROFILE_SCOPES, ProfileStore  # noqa: E402


class EvalControlChannel:
    """记录实际控制报文次数的替身，只用于 E2E；不向硬件发命令。"""

    def __init__(self) -> None:
        self.mode = "success"
        self.revision = 17
        self.muted = False
        self.calls = 0
        self.percent = 40
        self.executed: list[dict[str, Any]] = []

    def cancel(self, _turn_id=None) -> None:
        return None

    async def execute(self, _turn, plan) -> dict:
        self.calls += 1
        self.executed.append(
            {"action": str(getattr(plan, "action", "")), "params": dict(getattr(plan, "params", {}) or {})}
        )
        if self.mode == "timeout":
            return {
                "success": False,
                "code": "timeout",
                "request_id": f"eval-req-{self.calls}",
                "data": {},
                "persistence": "none",
            }
        if self.mode == "reject":
            return {
                "success": False,
                "code": "rejected",
                "request_id": f"eval-req-{self.calls}",
                "data": {},
                "persistence": "none",
            }
        params = dict(getattr(plan, "params", {}) or {})
        if getattr(plan, "action", "") == "set_volume":
            self.percent = int(params.get("percent", self.percent))
        elif getattr(plan, "action", "") == "adjust_volume":
            self.percent = max(0, min(100, self.percent + int(params.get("delta", 0))))
        self.revision += 1
        return {
            "success": True,
            "code": "ok",
            "request_id": f"eval-req-{self.calls}",
            "data": {
                "revision": self.revision,
                "percent": self.percent,
                "volume": round(self.percent * 0.8),
                "muted": self.muted,
                "on": True,
            },
            "persistence": "pending",
        }


def _needs(res) -> list[str]:
    return [str(item.get("name") or "") for item in res.plan_needs]


def _statuses(res) -> list[tuple[str, str]]:
    return [
        (str(item.get("name") or ""), str(item.get("status") or ""))
        for item in res.plan_needs
    ]


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    return any(word in (text or "") for word in words)


async def run_e2e(out: str | None = None) -> dict:
    base = eval_settings()
    now = dt.datetime.now(ZoneInfo(base.timezone))
    today = now.date()
    tomorrow = (today + dt.timedelta(days=1)).isoformat()
    day_after = (today + dt.timedelta(days=2)).isoformat()
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict) -> None:
        results.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"{'PASS' if ok else 'FAIL'} {name}")

    async def r01_calc_followup() -> None:
        ses = EvalSession(base)
        try:
            r1 = await ses.say("二加四等于几")
            r2 = await ses.say("再加四")
            ok = (
                _has_any(r1.reply, ("6", "六"))
                and _has_any(r2.reply, ("10", "十"))
                and getattr(r1.turn, "device_commands_sent", 0) == 0
                and getattr(r2.turn, "device_commands_sent", 0) == 0
            )
            record("R01_calc_followup", ok, {"replies": [r1.reply, r2.reply], "route": [r1.route_reason, r2.route_reason]})
        finally:
            await ses.close()

    async def r02_control_negation() -> None:
        chan = EvalControlChannel()
        ses = EvalSession(base, control_channel=chan)
        try:
            await ses.say("音量加四")
            after_real = chan.calls
            await ses.say("音量不要加四")
            after_negative = chan.calls
            await ses.say("“音量加四”怎么翻译")
            after_quote = chan.calls
            ok = after_real == 1 and after_negative == after_real and after_quote == after_negative
            record("R02_control_negation_and_quote", ok, {"calls": [after_real, after_negative, after_quote], "executed": chan.executed})
        finally:
            await ses.close()

    async def r03_content_routes() -> None:
        ses = EvalSession(base)
        try:
            story = await ses.say("讲一个太空探险的故事")
            idiom = await ses.say("讲个成语故事")
            fixed = await ses.say("讲守株待兔的故事")
            ok = (
                story.route_kind == "chat"
                and "get_culture_content" not in story.tool_names
                and bool(story.reply.strip())
                and "get_culture_content" in idiom.tool_names
                and "get_culture_content" in fixed.tool_names
                and "守株待兔" in fixed.reply
            )
            record(
                "R03_story_and_idiom_routing",
                ok,
                {
                    "story_route": story.route_reason,
                    "story_tools": story.tool_names,
                    "story_reply": story.reply[:160],
                    "idiom_tools": idiom.tool_names,
                    "fixed_tools": fixed.tool_names,
                    "fixed_reply": fixed.reply[:160],
                },
            )
        finally:
            await ses.close()

    async def r04_weather_daily() -> None:
        ses = EvalSession(base)
        try:
            first = await ses.say("明天西安下雨吗，穿什么衣服")
            second = await ses.say("那后天呢")
            ok = (
                ("rain", "ok") in _statuses(first)
                and ("clothing", "ok") in _statuses(first)
                and ("rain", "ok") in _statuses(second)
                and ("clothing", "ok") in _statuses(second)
                and tomorrow in first.reply
                and day_after in second.reply
            )
            record(
                "R04_weather_target_date_and_followup",
                ok,
                {"replies": [first.reply, second.reply], "needs": [_statuses(first), _statuses(second)]},
            )
        finally:
            await ses.close()

    async def r05_weather_and_air() -> None:
        ses = EvalSession(base)
        try:
            r = await ses.say("今天西安天气和空气质量怎么样")
            ok = ("weather", "ok") in _statuses(r) and ("air_quality", "ok") in _statuses(r) and "空气" in r.reply
            record("R05_weather_and_air_quality", ok, {"reply": r.reply, "needs": _statuses(r), "tools": r.tool_names})
        finally:
            await ses.close()

    async def r06_mixed_control_content() -> None:
        chan = EvalControlChannel()
        ses = EvalSession(base, control_channel=chan)
        try:
            r = await ses.say("把音量调到三十，再给我讲个故事")
            ok = (
                chan.calls == 1
                and chan.executed
                and chan.executed[-1]["action"] == "set_volume"
                and chan.executed[-1]["params"].get("percent") == 30
                and bool(r.reply.strip())
            )
            chan.mode = "timeout"
            before = chan.calls
            r2 = await ses.say("把音量调到二十，再给我讲个故事")
            timeout_single = chan.calls - before == 1
            record(
                "R06_control_plus_content",
                ok and timeout_single,
                {"reply": r.reply[:200], "executed": chan.executed, "timeout_calls": chan.calls - before, "timeout_reply": r2.reply[:200]},
            )
        finally:
            await ses.close()

    async def r08_queries_use_right_tools() -> None:
        ses = EvalSession(base)
        try:
            weather = await ses.say("查西安天气")
            date = await ses.say("查今天日期")
            poem = await ses.say("查静夜思")
            ok = (
                "get_weather" in weather.tool_names
                and "get_current_datetime" in date.tool_names
                and "get_culture_content" in poem.tool_names
                and "床前明月光" in poem.reply
            )
            record(
                "R08_weather_date_poem_routes",
                ok,
                {"tools": [weather.tool_names, date.tool_names, poem.tool_names], "poem_reply": poem.reply[:160]},
            )
        finally:
            await ses.close()

    async def r09_weather_and_calc() -> None:
        ses = EvalSession(base)
        try:
            r = await ses.say("查北京明天的天气，再算一下5加6")
            ok = (
                ("weather", "ok") in _statuses(r)
                and ("calculation", "ok") in _statuses(r)
                and _has_any(r.reply, ("11", "十一"))
                and "get_weather" in r.tool_names
                and "calculate" in r.tool_names
            )
            record("R09_weather_plus_calculation", ok, {"reply": r.reply, "needs": _statuses(r), "tools": r.tool_names})
        finally:
            await ses.close()

    async def a01_specific_quiz() -> None:
        ses = EvalSession(base)
        try:
            r = await ses.say("来五道二十以内的加法题")
            snap = ses.tools.peek_quiz(ses.session.session_key) or {}
            question = snap.get("question") or {}
            expression = str(question.get("expression") or "")
            total_ok = False
            try:
                a, b = [int(x.strip()) for x in expression.replace(" ", "").split("+")]
                total_ok = a + b <= 20
            except Exception:
                pass
            ok = (
                snap.get("total") == 5
                and snap.get("level") == "easy"
                and snap.get("topic") == "add"
                and snap.get("max_result") == 20
                and snap.get("index") == 1
                and total_ok
                and getattr(r.turn, "device_commands_sent", 0) == 0
            )
            record("A01_quiz_specific_parameters", ok, {"snapshot": snap, "reply": r.reply[:200]})
        finally:
            await ses.close()

    async def a02_quiz_confirm_once() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("来五道二十以内的加法题")
            before = ses.tools.peek_quiz(ses.session.session_key) or {}
            await ses.say("换成乘法")
            pending = ses.session._pending_action is not None
            await ses.say("好")
            after_one = ses.tools.peek_quiz(ses.session.session_key) or {}
            await ses.say("好")
            after_two = ses.tools.peek_quiz(ses.session.session_key) or {}
            ok = (
                pending
                and after_one.get("topic") == "mul"
                and after_one.get("version") == int(before.get("version") or 0) + 1
                and after_two.get("version") == after_one.get("version")
                and after_two.get("topic") == "mul"
            )
            record(
                "A02_confirm_restart_once",
                ok,
                {"version": [before.get("version"), after_one.get("version"), after_two.get("version")], "topic": [before.get("topic"), after_one.get("topic"), after_two.get("topic")]},
            )
        finally:
            await ses.close()

    async def a04_pause_after_time() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("来五道二十以内的加法题")
            before = ses.tools.peek_quiz(ses.session.session_key) or {}
            await ses.say("现在几点了")
            await ses.say("继续口算")
            after_resume = ses.tools.peek_quiz(ses.session.session_key) or {}
            await ses.say("我没听清")
            after_replay = ses.tools.peek_quiz(ses.session.session_key) or {}
            stable = lambda s: (s.get("index"), s.get("total"), s.get("attempts"), s.get("correct_count"), str(s.get("question")))
            ok = stable(before) == stable(after_resume) == stable(after_replay)
            record("A04_time_interrupt_then_resume_and_replay", ok, {"before": before.get("question"), "after": after_replay.get("question"), "stable": ok})
        finally:
            await ses.close()

    async def l01_poetry_disambiguation() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("背《凉州词》")
            snap = ses.tools.peek_activities(ses.session.session_key).get("poetry") or {}
            awaiting = bool(snap.get("awaiting_choice"))
            candidates = snap.get("candidates") or []
            await ses.say("王之涣")
            chosen = ses.tools.peek_activities(ses.session.session_key).get("poetry") or {}
            ok = awaiting and len(candidates) == 2 and chosen.get("author") == "王之涣" and chosen.get("cursor") == 1
            record("L01_poetry_same_title_disambiguation", ok, {"candidates": candidates, "chosen": {k: chosen.get(k) for k in ("title", "author", "cursor")}})
        finally:
            await ses.close()

    async def l03_story_weather_isolation() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("开始太空探险故事")
            await ses.say("把电池送给小星")
            before = ses.tools.peek_activities(ses.session.session_key).get("story") or {}
            weather = await ses.say("今天西安天气怎么样")
            after = ses.tools.peek_activities(ses.session.session_key).get("story") or {}
            ok = (
                "电池" not in (before.get("backpack") or [])
                and "电池" in (before.get("used_items") or [])
                and before.get("facts") == after.get("facts")
                and before.get("backpack") == after.get("backpack")
                and before.get("scene_id") == after.get("scene_id")
                and "get_weather" in weather.tool_names
            )
            record("L03_story_inventory_and_weather_interrupt", ok, {"before": {k: before.get(k) for k in ("scene_id", "backpack", "used_items", "facts")}, "after_facts": after.get("facts"), "weather_tools": weather.tool_names})
        finally:
            await ses.close()

    async def l04_english_explain_resume() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("开始英语点餐")
            await ses.say("I'd like some noodles, please.")
            before = ses.tools.peek_activities(ses.session.session_key).get("english") or {}
            explain = await ses.say("这句什么意思")
            mid = ses.tools.peek_activities(ses.session.session_key).get("english") or {}
            back = await ses.say("还是说英语吧")
            after = ses.tools.peek_activities(ses.session.session_key).get("english") or {}
            ok = (
                before.get("index") == 1
                and mid.get("index") == before.get("index")
                and after.get("index") == before.get("index")
                and bool(explain.reply.strip())
                and bool(back.reply.strip())
            )
            record("L04_english_explain_and_resume", ok, {"index": [before.get("index"), mid.get("index"), after.get("index")], "explain_reply": explain.reply[:160], "resume_reply": back.reply[:160]})
        finally:
            await ses.close()

    async def l06_reveal_policy() -> None:
        ses = EvalSession(base)
        try:
            await ses.say("来五道二十以内的加法题")
            state = ses.tools._quiz._states[ses.session.session_key]
            answer = int(state.question.answer)
            wrong = 1 if answer != 1 else 2
            await ses.say("先别给答案")
            await ses.say(str(wrong))
            await ses.say(str(wrong))
            after_two = ses.tools.peek_quiz(ses.session.session_key) or {}
            await ses.say("公布答案")
            after_reveal = ses.tools.peek_quiz(ses.session.session_key) or {}
            ok = (
                after_two.get("reveal_policy") == "on_request"
                and after_two.get("index") == 1
                and after_two.get("attempts") == 2
                and after_reveal.get("index") == 2
            )
            record("L06_reveal_on_request_after_two_wrong", ok, {"after_two": {k: after_two.get(k) for k in ("index", "attempts", "reveal_policy")}, "after_reveal_index": after_reveal.get("index")})
        finally:
            await ses.close()

    async def m01_profile_isolation() -> None:
        store = ProfileStore(Path(tempfile.mkdtemp(prefix="yeexiaozhi-e2e-")) / "profiles.db")
        profile_a = store.create_profile("E2E档案A")
        profile_b = store.create_profile("E2E档案B")
        for profile in (profile_a, profile_b):
            for scope in PROFILE_SCOPES:
                store.set_permission(profile["id"], scope)
        store.activate_binding(profile_a["id"], device_id="e2e-dev-a", ttl_s=3600)
        store.activate_binding(profile_b["id"], device_id="e2e-dev-b", ttl_s=3600)
        psettings = replace(
            base,
            profile_memory_enabled=True,
            learning_records_enabled=True,
            story_saves_enabled=True,
            daily_assistant_enabled=True,
        )
        ses_a = EvalSession(psettings, profiles=store, device_id="e2e-dev-a")
        guest = EvalSession(psettings, profiles=store, device_id="e2e-dev-guest")
        ses_b = EvalSession(psettings, profiles=store, device_id="e2e-dev-b")
        try:
            saved = await ses_a.say("记住我喜欢航天")
            recalled = await ses_a.say("我喜欢什么")
            guest_reply = await guest.say("我喜欢什么")
            b_reply = await ses_b.say("我喜欢什么")
            store.clear_preferences(profile_a["id"])
            fresh = EvalSession(psettings, profiles=store, device_id="e2e-dev-a")
            try:
                after_delete = await fresh.say("我喜欢什么")
            finally:
                await fresh.close()
            ok = (
                "航天" in recalled.reply
                and "航天" not in guest_reply.reply
                and "航天" not in b_reply.reply
                and "航天" not in after_delete.reply
            )
            record(
                "M01_cross_profile_and_delete_isolation",
                ok,
                {"saved_reply": saved.reply[:100], "recalled": recalled.reply[:160], "guest": guest_reply.reply[:160], "b": b_reply.reply[:160], "after_delete": after_delete.reply[:160]},
            )
        finally:
            await ses_a.close()
            await guest.close()
            await ses_b.close()

    try:
        await r01_calc_followup()
        await r02_control_negation()
        await r03_content_routes()
        await r04_weather_daily()
        await r05_weather_and_air()
        await r06_mixed_control_content()
        await r08_queries_use_right_tools()
        await r09_weather_and_calc()
        await a01_specific_quiz()
        await a02_quiz_confirm_once()
        await a04_pause_after_time()
        await l01_poetry_disambiguation()
        await l03_story_weather_isolation()
        await l04_english_explain_resume()
        await l06_reveal_policy()
        await m01_profile_isolation()
    except Exception as exc:  # 保留现场，不因单场景异常丢掉已完成的场景
        results.append({"name": "harness_error", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
        print(f"E2E harness error: {exc!r}")

    passed = sum(1 for item in results if item["ok"])
    payload = {
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "第一～三阶段真实模型（deepseek-flash）+ 真实 QWeather 的端到端场景；ASR/TTS 用本地替身注入文本、接收一帧（不是声学/板端验收）。",
        "model_config": {
            "llm_provider": base.llm_provider,
            "llm_model": base.llm_model,
            "weather_host": base.qweather_api_host,
            "default_city": base.default_city,
            "timezone": base.timezone,
        },
        "total": len(results),
        "passed": passed,
        "all_passed": passed == len(results),
        "results": results,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if out:
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"wrote {p}")
    print(f"E2E: {passed}/{len(results)} passed")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out")
    args = parser.parse_args()
    asyncio.run(run_e2e(args.out))


if __name__ == "__main__":
    main()
