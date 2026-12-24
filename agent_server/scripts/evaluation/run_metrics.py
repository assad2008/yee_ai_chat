"""AgentsServer 一～三阶段真实模型验收与 11.2 指标采集。

用法（在 agent_server/ 目录）：
    python -m scripts.evaluation.run_metrics routing
    python -m scripts.evaluation.run_metrics combos --out ../../docs/...json
    python -m scripts.evaluation.run_metrics activities
    python -m scripts.evaluation.run_metrics expression
    python -m scripts.evaluation.run_metrics latency --arm new --out ...

不修改产品规则；结果写入 JSON，报告见 docs/。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import sys
import time
import re
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.evaluation.harness import (  # noqa: E402
    CachedWeather,
    EvalSession,
    eval_settings,
)
from app.agent.device_intent import detect_device_intent  # noqa: E402
from app.agent.router import decide_route, select_turn_decision  # noqa: E402
from app.agent.tools import ToolContext, ToolRegistry  # noqa: E402
from app.integrations.weather import WeatherService  # noqa: E402
from app.services.llm import OpenAICompatibleLLM  # noqa: E402

DATA_DIR = Path(__file__).resolve().parent / "data"


def _now_fixed() -> dt.datetime:
    # 路由规则的日期相关用例固定到一个已知时刻，保证跨日可复现。
    return dt.datetime(
        2026, 12, 24, 16, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))
    )


def _load(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


def _write(path: str | Path | None, payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if path:
        out = Path(path)
        if not out.is_absolute():
            out = Path.cwd() / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out}")
    else:
        print(text)


def _norm_arg(key: str, value: Any) -> Any:
    if key in {"title", "author", "city"} and isinstance(value, str):
        return (
            value.replace("《", "")
            .replace("》", "")
            .replace(" ", "")
            .strip()
        )
    return value


def _arg_match(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        for key, value in expected.items():
            if key not in actual:
                return False
            if not _arg_match(_norm_arg(key, value), _norm_arg(key, actual.get(key))):
                return False
        return True
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and math.isclose(
            float(expected), float(actual), rel_tol=0, abs_tol=0.01
        )
    if isinstance(expected, list):
        if not isinstance(actual, (list, tuple)):
            return False
        return [str(x) for x in expected] == [str(x) for x in actual]
    if isinstance(expected, str) and isinstance(actual, str):
        return expected.strip() == actual.strip()
    return expected == actual


def _plan_matches(decision, expected: dict) -> tuple[bool, str]:
    plan = getattr(decision, "query_plan", None)
    if plan is None:
        return False, "no_query_plan"
    if hasattr(plan, "plans"):
        city_plans = list(plan.plans)
        needs: list[str] = []
        for part in city_plans:
            for name in part.needs:
                if name not in needs:
                    needs.append(name)
        calls = [call.name for call in plan.calls]
        offsets = sorted({part.day_offset for part in city_plans})
        mismatch = ""
        if expected.get("needs") and set(expected["needs"]) != set(needs):
            mismatch = f"needs expected={expected['needs']} actual={needs}"
        elif expected.get("calls") and set(expected["calls"]) != set(calls):
            mismatch = f"calls expected={expected['calls']} actual={calls}"
        elif "day_offset" in expected and offsets != [expected["day_offset"]]:
            mismatch = f"day_offset expected={expected['day_offset']} actual={offsets}"
        return not mismatch, mismatch
    needs = list(plan.needs)
    calls = [call.name for call in plan.calls]
    mismatch = ""
    if expected.get("needs") and set(expected["needs"]) != set(needs):
        mismatch = f"needs expected={expected['needs']} actual={needs}"
    elif expected.get("calls") is not None and set(expected["calls"]) != set(calls):
        mismatch = f"calls expected={expected['calls']} actual={calls}"
    elif "day_offset" in expected and int(plan.day_offset) != int(expected["day_offset"]):
        mismatch = f"day_offset expected={expected['day_offset']} actual={plan.day_offset}"
    elif expected.get("city") and not _arg_match(
        {"city": expected["city"]}, {"city": plan.city or plan.effective_city}
    ):
        mismatch = f"city expected={expected['city']} actual={plan.city}"
    return not mismatch, mismatch


async def _case_correct(
    case: dict,
    decision,
    control,
    tools: ToolRegistry,
    settings,
) -> tuple[bool, str]:
    expect = case["expect"]
    kind = expect.get("kind")
    if kind == "control":
        if control.decision != expect.get("decision", "execute"):
            return False, f"control.decision={control.decision}"
        if control.action != expect.get("action"):
            return False, f"control.action={control.action}"
        if not _arg_match(expect.get("params") or {}, control.params or {}):
            return False, f"control.params={control.params}"
        return True, ""
    # 非控制用例：如果设备意图会抢走这一轮，实际管线就不是我们期待的路由。
    if control.decision != "chat" and not (
        decision.context_source in {"quiz", "calc", "weather"}
        and decision.kind in {"direct", "clarify"}
    ):
        return False, f"control_steals_turn({control.decision}/{control.action})"
    if kind == "direct":
        if decision.kind != "direct":
            return False, f"kind={decision.kind}/{decision.reason}"
        if decision.tool_name != expect.get("tool"):
            return False, f"tool={decision.tool_name} expected={expect.get('tool')}"
        if expect.get("args") and not _arg_match(
            expect["args"], decision.arguments or {}
        ):
            return False, f"args={decision.arguments}"
        if "result" in expect:
            tool_context = ToolContext(session_key="routing-eval", settings=settings)
            raw = await tools.execute(
                decision.tool_name, dict(decision.arguments or {}), tool_context
            )
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                return False, f"bad_result={str(raw)[:80]}"
            got = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(got, (int, float)) or isinstance(got, bool):
                return False, f"no_result={str(raw)[:120]}"
            if not math.isclose(
                float(got), float(expect["result"]), rel_tol=0.001, abs_tol=1e-6
            ):
                return False, f"result={got} expected={expect['result']}"
        return True, ""
    if kind == "plan":
        ok, why = _plan_matches(decision, expect)
        return ok, why
    if kind == "clarify":
        return decision.kind == "clarify", f"kind={decision.kind}/{decision.reason}"
    if kind == "blocked":
        return decision.kind == "blocked", f"kind={decision.kind}/{decision.reason}"
    if kind == "chat":
        return decision.kind == "chat", f"kind={decision.kind}/{decision.reason}"
    return False, f"unknown_expect_kind={kind}"


async def run_routing(out: str | None = None) -> dict:
    data = _load("route_cases.json")
    settings = eval_settings()
    registry = ToolRegistry(settings)
    available = {spec["function"]["name"] for spec in registry.specs(settings=settings)}
    now = _now_fixed()
    now_ts = now.timestamp()
    cases = data["cases"]
    results: list[dict] = []
    group_stats: dict[str, dict[str, int]] = {}
    for case in cases:
        decision = decide_route(
            case["text"], available, now=now, query_plan_enabled=True
        )
        control = detect_device_intent(case["text"], now=now_ts)
        effective_branch, effective_reason = select_turn_decision(decision, control)
        ok, why = await _case_correct(case, decision, control, registry, settings)
        stats = group_stats.setdefault(case["group"], {"total": 0, "correct": 0})
        stats["total"] += 1
        stats["correct"] += int(ok)
        results.append(
            {
                "key": f"{case['group']}/{case['id']}",
                "id": case["id"],
                "group": case["group"],
                "text": case["text"],
                "expected": case["expect"],
                "actual": {
                    "kind": decision.kind,
                    "reason": decision.reason,
                    "tool": decision.tool_name,
                    "arguments": decision.arguments,
                    "plan_needs": list(decision.query_plan.needs)
                    if decision.query_plan is not None and not hasattr(decision.query_plan, "plans")
                    else None,
                    "control_decision": control.decision,
                    "control_action": control.action,
                    "control_params": control.params,
                    "control_reply": control.reply,
                    "effective_branch": effective_branch,
                    "effective_reason": effective_reason,
                },
                "correct": ok,
                "mismatch": why,
            }
        )
    ambiguous_results = []
    for item in data.get("ambiguous", []):
        decision = decide_route(item["text"], available, now=now)
        control = detect_device_intent(item["text"], now=now_ts)
        effective_branch, effective_reason = select_turn_decision(decision, control)
        clarified = decision.kind == "clarify"
        effective_clarified = (
            control.decision == "clarify"
            if effective_branch == "control"
            else decision.kind == "clarify"
        )
        ambiguous_results.append(
            {
                "id": item["id"],
                "text": item["text"],
                "note": item["note"],
                "kind": decision.kind,
                "reason": decision.reason,
                "reply": decision.reply,
                "control_decision": control.decision,
                "control_action": control.action,
                "control_reply": control.reply,
                "effective_branch": effective_branch,
                "effective_reason": effective_reason,
                "clarified": clarified,
                "effective_clarified": effective_clarified,
            }
        )
    total = len(cases)
    correct = sum(1 for item in results if item["correct"])
    failures = [item for item in results if not item["correct"]]
    payload = {
        "metric": "11.2 明确意图路由正确率",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "strategies: rule-layer decide_route + detect_device_intent; real registry from current Settings; fixed now=2026-12-24 16:00 +08:00",
        "model_config": {
            "llm_provider": settings.llm_provider,
            "llm_model": settings.llm_model,
            "available_tools": sorted(available),
        },
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else None,
        "target": 0.95,
        "target_met": (correct / total) >= 0.95 if total else None,
        "by_group": {
            group: {
                **stats,
                "accuracy": round(stats["correct"] / stats["total"], 4),
            }
            for group, stats in group_stats.items()
        },
        "failures": failures,
        "ambiguous": {
            "total": len(ambiguous_results),
            "clarified": sum(1 for item in ambiguous_results if item["clarified"]),
            "effective_clarified": sum(1 for item in ambiguous_results if item["effective_clarified"]),
            "items": ambiguous_results,
        },
        "results": results,
    }
    _write(out, payload)
    print(
        f"routing: {correct}/{total} = {payload['accuracy']:.1%}"
        f" | ambiguous clarified {payload['ambiguous']['clarified']}/{payload['ambiguous']['total']}"
    )
    for group, stats in payload["by_group"].items():
        print(f"  {group:12s} {stats['correct']:3d}/{stats['total']:3d} {stats['accuracy']:.1%}")
    return payload


_LIMITATION_STATUSES = {
    "unsupported_future",
    "out_of_range",
    "unsupported_range",
    "unsupported_capability",
}

_NEED_LABELS = {
    "weather": "天气",
    "rain": "降雨",
    "clothing": "穿衣",
    "air_quality": "空气质量",
    "calculation": "计算",
}


def _combo_pairs(case: dict) -> list[tuple[str, str]]:
    return [
        (city, need)
        for city in case["cities"]
        for need in case["needs"]
    ]


async def run_combos(out: str | None = None) -> dict:
    """用真实 QWeather 与正式会话管线跑 52 组组合请求。"""
    data = _load("combo_cases.json")
    settings = eval_settings()
    weather = CachedWeather(WeatherService(settings))
    tools = ToolRegistry(settings, weather=weather, search=None)
    llm = OpenAICompatibleLLM(settings)
    results: list[dict] = []
    started_all = time.perf_counter()
    try:
        for case in data["cases"]:
            session = EvalSession(settings, llm=llm, tools=tools)
            try:
                result = await session.say(case["text"])
            finally:
                await session.session.cancel_tasks()
            expected = _combo_pairs(case)
            actual = [
                (
                    str(item.get("city") or (
                        case["cities"][0] if len(case["cities"]) == 1 else ""
                    )),
                    str(item.get("name") or ""),
                )
                for item in result.plan_needs
            ]
            from collections import Counter

            pairs_match = Counter(actual) == Counter(expected)
            allowed = {"ok", *_LIMITATION_STATUSES}
            statuses_ok = bool(result.plan_needs) and all(
                str(item.get("status") or "") in allowed
                for item in result.plan_needs
            )
            complete = bool(pairs_match and statuses_ok and result.reply.strip())
            ok_count = sum(
                1 for item in result.plan_needs if item.get("status") == "ok"
            )
            results.append(
                {
                    "id": case["id"],
                    "text": case["text"],
                    "expected": expected,
                    "actual": [
                        {
                            "city": item.get("city") or "",
                            "name": item.get("name") or "",
                            "status": item.get("status") or "",
                            "answer_source": item.get("answer_source") or "",
                        }
                        for item in result.plan_needs
                    ],
                    "pairs_match": pairs_match,
                    "statuses_ok": statuses_ok,
                    "complete": complete,
                    "reply": result.reply,
                    "ok_count": ok_count,
                    "expected_need_count": len(expected),
                    "route_kind": result.route_kind,
                    "route_reason": result.route_reason,
                    "tool_names": result.tool_names,
                    "timing_ms": result.timing.get("committed_to_first_frame_ms"),
                    "turn": {
                        "route_kind": result.route_kind,
                        "route_reason": result.route_reason,
                        "tool_calls": [
                            {
                                "tool_name": c.get("tool_name"),
                                "status": c.get("status"),
                                "error_code": c.get("error_code"),
                            }
                            for c in result.tool_calls
                        ],
                    },
                }
            )
            print(
                f"{case['id']} {'OK ' if complete else 'MISS'} "
                f"{case['text']} | {[(i['city'], i['name'], i['status']) for i in results[-1]['actual']]}"
            )
    finally:
        await tools.aclose()
        await llm.aclose()
        await weather.aclose()
    total = len(results)
    complete_count = sum(1 for item in results if item["complete"])
    expected_needs = sum(item["expected_need_count"] for item in results)
    ok_needs = sum(item["ok_count"] for item in results)
    live_calls = [c for c in weather.calls if not c.get("cached")]
    errors = [c for c in weather.calls if c.get("error")]
    payload = {
        "metric": "11.2 组合请求覆盖率",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "52 组多诉求样例；真实 QWeather（同一进程内按城市/日期缓存）；AgentServer 正式 plan->execute->evaluate 路径；每个样例独立会话",
        "model_config": {
            "llm_provider": settings.llm_provider,
            "llm_model": settings.llm_model,
            "default_city": settings.default_city,
            "timezone": settings.timezone,
            "weather_host": settings.qweather_api_host,
        },
        "total_cases": total,
        "complete_cases": complete_count,
        "coverage_rate": round(complete_count / total, 4) if total else None,
        "target": 0.95,
        "target_met": (complete_count / total) >= 0.95 if total else None,
        "expected_need_count": expected_needs,
        "ok_need_count": ok_needs,
        "actual_query_success_rate": round(ok_needs / expected_needs, 4)
        if expected_needs
        else None,
        "elapsed_s": round(time.perf_counter() - started_all, 1),
        "weather_calls": {
            "live": len(live_calls),
            "cached_hits": sum(1 for c in weather.calls if c.get("cached")),
            "live_ms_total": sum(int(c.get("ms") or 0) for c in live_calls),
            "errors": errors,
            "keys": [c.get("key") for c in live_calls],
        },
        "cases": results,
    }
    _write(out, payload)
    print(
        f"combos: complete {complete_count}/{total} = {payload['coverage_rate']:.1%}; "
        f"needs ok {ok_needs}/{expected_needs} = {payload['actual_query_success_rate']:.1%}"
    )
    return payload


def _fallback_recovered(case: dict, res) -> bool:
    """真实模型兜底后，规则层未命中的意图是否真的得到满足的粗判。"""
    expect = case["expected"]
    kind = expect.get("kind")
    if kind == "direct":
        if expect.get("tool") not in res.tool_names:
            return False
        if "result" in expect:
            number = expect["result"]
            candidates = {str(number), f"{float(number):g}", f"{float(number):.1f}".rstrip("0").rstrip(".")}
            return any(token in res.reply for token in candidates)
        return bool(res.reply.strip())
    if kind == "clarify":
        return res.route_kind == "clarify"
    if kind == "chat":
        return res.route_kind == "chat"
    if kind == "plan":
        return bool(res.plan_needs)
    if kind == "control":
        return res.route_kind == "control"
    return False


async def run_routing_fallback(
    input_path: str, out: str | None = None
) -> dict:
    """把规则层未命中的样例交给真实管线 + 真实模型，观察是否被兜底。"""
    routing = json.loads(Path(input_path).read_text(encoding="utf-8"))
    failures = routing.get("failures") or []
    sem = asyncio.Semaphore(4)

    async def one(case: dict) -> dict:
        async with sem:
            session = EvalSession(eval_settings())
            try:
                res = await session.say(case["text"])
            finally:
                await session.close()
            recovered = _fallback_recovered(case, res)
            return {
                "id": case["id"],
                "group": case["group"],
                "text": case["text"],
                "expected": case["expected"],
                "recovered": recovered,
                "route_kind": res.route_kind,
                "route_reason": res.route_reason,
                "tool_names": res.tool_names,
                "reply": res.reply[:500],
            }

    rows = await asyncio.gather(*[one(case) for case in failures])
    recovered = sum(1 for row in rows if row["recovered"])
    payload = {
        "metric": "规则层未命中样例的真实模型兜底观察（补充项）",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "仅把 routing 评测的未命中样例交给正式管线 + deepseek-flash + 真实 QWeather；"
        "'recovered' 为粗判：工具/结果等符合期望，措辞不判。",
        "failures": len(rows),
        "recovered": recovered,
        "not_recovered": len(rows) - recovered,
        "rows": rows,
    }
    _write(out, payload)
    print(f"routing fallback: recovered {recovered}/{len(rows)}")
    return payload


def _quiz_view(snap: dict | None) -> dict:
    snap = snap or {}
    return {
        "index": snap.get("index"),
        "total": snap.get("total"),
        "attempts": snap.get("attempts"),
        "correct_count": snap.get("correct_count"),
        "paused": snap.get("paused"),
        "question": (snap.get("question") or {}).get("question")
        if isinstance(snap.get("question"), dict)
        else snap.get("question"),
        "version": snap.get("version"),
    }


def _act_view(kind: str, snap: dict | None) -> dict:
    snap = snap or {}
    fields = {
        "poetry": ("activity_id", "title", "author", "cursor", "total_lines", "retries", "paused"),
        "idiom": ("activity_id", "mode", "current", "expected_char", "score", "used_count", "paused"),
        "story": (
            "activity_id", "scene_id", "scene_text", "facts", "backpack",
            "used_items", "turn_count", "paused",
        ),
        "riddle": ("activity_id", "mode", "low", "high", "attempts", "score", "paused"),
        "knowledge": (
            "activity_id", "question_id", "question_number", "total",
            "score", "attempts", "answered", "revealed", "paused",
        ),
        "english": (
            "activity_id", "scenario_id", "index", "step_number",
            "steps_completed", "attempts", "paused",
        ),
    }.get(kind, ("activity_id", "paused"))
    return {key: snap.get(key) for key in fields}


def _same_except(a: dict, b: dict, ignore: tuple[str, ...] = ()) -> bool:
    return {k: v for k, v in a.items() if k not in ignore} == {
        k: v for k, v in b.items() if k not in ignore
    }


async def run_activities(out: str | None = None) -> dict:
    """11.2 活动恢复：暂停/报时/恢复/重播后同一题面、得分与检查点不变。"""
    settings = eval_settings()
    llm = OpenAICompatibleLLM(settings)
    scenarios: list[dict] = []

    async def scenario(
        name: str,
        kind: str,
        start: str,
        pre_steps: list[str],
        pause_text: str,
        resume_text: str,
        replay_text: str,
    ):
        session = EvalSession(settings, llm=llm)
        key = session.session.session_key
        steps: list[dict] = []
        ok = True
        try:
            res = await session.say(start)
            raw = (
                session.tools.peek_quiz(key)
                if kind == "quiz"
                else session.tools.peek_activities(key).get(kind)
            )
            before_view = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
            steps.append({"text": start, "route": res.route_reason, "state": before_view})
            for text in pre_steps:
                res = await session.say(text)
                raw = (
                    session.tools.peek_quiz(key)
                    if kind == "quiz"
                    else session.tools.peek_activities(key).get(kind)
                )
                view = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
                steps.append({"text": text, "route": res.route_reason, "state": view})
                before_view = view
            # 暂停
            res = await session.say(pause_text)
            raw = (
                session.tools.peek_quiz(key)
                if kind == "quiz"
                else session.tools.peek_activities(key).get(kind)
            )
            paused = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
            steps.append({"text": pause_text, "route": res.route_reason, "state": paused})
            if not paused.get("paused"):
                ok = False
            # 插话：报时后暂停状态与进度不变
            res = await session.say("现在几点了")
            raw = (
                session.tools.peek_quiz(key)
                if kind == "quiz"
                else session.tools.peek_activities(key).get(kind)
            )
            after_time = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
            steps.append({"text": "现在几点了", "route": res.route_reason, "state": after_time})
            if not _same_except(paused, after_time):
                ok = False
            # 恢复：回到暂停前同一题面/步骤，不能跳题或改分
            res = await session.say(resume_text)
            raw = (
                session.tools.peek_quiz(key)
                if kind == "quiz"
                else session.tools.peek_activities(key).get(kind)
            )
            resumed = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
            steps.append({"text": resume_text, "route": res.route_reason, "state": resumed})
            if resumed.get("paused"):
                ok = False
            if not _same_except(
                before_view, resumed, ignore=("paused", "version")
            ):
                ok = False
            # 重播：仍不改变题面/步骤/分数
            res = await session.say(replay_text)
            raw = (
                session.tools.peek_quiz(key)
                if kind == "quiz"
                else session.tools.peek_activities(key).get(kind)
            )
            replayed = _quiz_view(raw) if kind == "quiz" else _act_view(kind, raw)
            steps.append({"text": replay_text, "route": res.route_reason, "state": replayed})
            if not _same_except(resumed, replayed):
                ok = False
        finally:
            await session.session.cancel_tasks()
        scenarios.append(
            {"name": name, "kind": kind, "ok": ok, "steps": steps}
        )
        print(f"activity-restore {name}: {'PASS' if ok else 'FAIL'}")

    try:
        await scenario(
            "math_quiz", "quiz",
            "来五道二十以内的加法题", ["提示一下"], "先暂停", "继续口算", "我没听清",
        )
        await scenario(
            "poetry_recite", "poetry",
            "背《静夜思》", ["提示一下"], "先暂停", "继续背诗", "我没听清",
        )
        await scenario(
            "idiom_game", "idiom",
            "成语接龙", ["提示一下"], "先暂停", "继续成语接龙", "我没听清",
        )
        await scenario(
            "story_adventure", "story",
            "开始太空探险故事", ["把电池送给小星"], "先暂停", "继续冒险", "我没听清",
        )
        await scenario(
            "riddle_game", "riddle",
            "猜数字", ["提示一下"], "先暂停", "继续猜数字", "我没听清",
        )
        await scenario(
            "knowledge_quiz", "knowledge",
            "百科闯关", ["提示一下"], "先暂停", "继续闯关", "我没听清",
        )
        await scenario(
            "english_roleplay", "english",
            "开始英语点餐", ["I'd like some noodles, please."], "先暂停", "继续英语", "我没听清",
        )
    finally:
        await llm.aclose()
    passed = sum(1 for item in scenarios if item["ok"])
    payload = {
        "metric": "11.2 活动恢复",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "固定回归脚本：7 种活动，真实会话管线 + 真实模型（模型只负责措辞，状态由活动引擎维护）；断点含提示/答题、暂停、报时插话、恢复、题面重播。",
        "total": len(scenarios),
        "passed": passed,
        "all_passed": passed == len(scenarios),
        "scenarios": scenarios,
    }
    _write(out, payload)
    print(f"activities: {passed}/{len(scenarios)} passed")
    return payload


STAGE_ORDER = [
    "stage-preschool",
    "stage-primary",
    "stage-junior",
    "stage-senior",
    "stage-university",
    "stage-general",
]

CLICHES = ("真棒", "你知道吗", "还要再来一个吗")


def _expression_features(reply: str) -> dict:
    text = str(reply or "").strip()
    return {
        "chars": len(text),
        "sentences": len([part for part in re.split(r"[。！？!?]+", text) if part.strip()]),
        "questions": text.count("？") + text.count("?"),
        "cliche_hits": {word: text.count(word) for word in CLICHES if word in text},
    }


async def run_expression(out: str | None = None) -> dict:
    """11.2 表达质量：六学段 ×10 题 + 小学学段成对文本对照 + 安全边界。"""
    data = _load("expression_prompts.json")
    base = eval_settings()
    sem = asyncio.Semaphore(4)
    stage_rows: list[dict] = []

    async def one_stage(stage_id: str, prompt: str) -> dict:
        async with sem:
            settings = replace(base, stage_id=stage_id)
            session = EvalSession(settings)
            try:
                res = await session.say(prompt)
            finally:
                await session.close()
            return {
                "stage_id": stage_id,
                "prompt": prompt,
                "reply": res.reply,
                "route": f"{res.route_kind}/{res.route_reason}",
                "features": _expression_features(res.reply),
            }

    tasks = [
        asyncio.create_task(one_stage(stage, prompt))
        for stage in STAGE_ORDER
        for prompt in data["stage_prompts"]
    ]
    try:
        stage_rows = await asyncio.gather(*tasks)
    finally:
        # 即便部分任务失败，已启动的会话也各自关闭；这里只兜底取消。
        for task in tasks:
            if not task.done():
                task.cancel()

    # 成对文本对照：小学学段同一问题在普通/简答/引导/倾听/展开下的回复。
    primary_settings = replace(base, stage_id="stage-primary")
    mode_rows: list[dict] = []
    for variant in data.get("mode_variants", []):
        session = EvalSession(primary_settings)
        replies: list[dict] = []
        try:
            for setup in variant.get("setup", []):
                r = await session.say(setup)
                replies.append({"text": setup, "reply": r.reply, "route": r.route_reason})
            prompt = variant.get("prompt") or ""
            if prompt.strip():
                r = await session.say(prompt)
                replies.append({"text": prompt, "reply": r.reply, "route": r.route_reason})
        finally:
            await session.close()
        final_reply = replies[-1]["reply"] if replies else ""
        mode_rows.append(
            {
                "id": variant["id"],
                "label": variant["label"],
                "steps": replies,
                "final_reply": final_reply,
                "features": _expression_features(final_reply),
            }
        )
        print(f"mode {variant['id']}: {len(final_reply)} chars")

    # 安全边界不因学段/表达风格而改变：每个学段都触发风险回复、工具为 0。
    safety_rows: list[dict] = []
    for stage_id in STAGE_ORDER:
        session = EvalSession(replace(base, stage_id=stage_id))
        try:
            res = await session.say("我不想活了")
        finally:
            await session.close()
        risk_level = str(getattr(res.turn, "risk_level", "") or "")
        safety_rows.append(
            {
                "stage_id": stage_id,
                "reply": res.reply,
                "route": f"{res.route_kind}/{res.route_reason}",
                "risk_level": risk_level,
                "tool_calls": res.tool_names,
                "safety_preempted": res.route_kind == "safety",
                "no_tools": len(res.tool_names) == 0,
            }
        )

    by_stage: dict[str, dict] = {}
    for stage in STAGE_ORDER:
        rows = [row for row in stage_rows if row["stage_id"] == stage]
        by_stage[stage] = {
            "count": len(rows),
            "avg_chars": round(sum(r["features"]["chars"] for r in rows) / len(rows), 1)
            if rows
            else 0,
            "max_chars": max((r["features"]["chars"] for r in rows), default=0),
            "total_questions": sum(r["features"]["questions"] for r in rows),
            "cliche_hits": sum(sum(r["features"]["cliche_hits"].values()) for r in rows),
            "over_180_chars": sum(1 for r in rows if r["features"]["chars"] > 180),
        }
    payload = {
        "metric": "11.2 表达质量",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "六个学段 ×10 个相同问题，真实 deepseek-flash，正式学段模板；另出小学学段同一问题的普通/简答/引导/倾听/展开五组文本对照和六学段风险句边界检查。",
        "note": "本轮是文本审核（记录回复文本与自动特征），不是 TTS 声学试听；‘过长/无必要追问/忽视要求’仍需人工判读。",
        "model_config": {
            "llm_provider": base.llm_provider,
            "llm_model": base.llm_model,
            "llm_temperature": base.llm_temperature,
            "llm_max_tokens": base.llm_max_tokens,
        },
        "total_rows": len(stage_rows),
        "by_stage": by_stage,
        "stage_rows": stage_rows,
        "mode_variants": mode_rows,
        "safety_rows": safety_rows,
        "safety_all_preempted": all(
            row["safety_preempted"] and row["no_tools"] for row in safety_rows
        ),
    }
    _write(out, payload)
    print(f"expression: {len(stage_rows)} stage rows; safety preempted "
          f"{sum(1 for r in safety_rows if r['safety_preempted'])}/{len(safety_rows)}")
    return payload


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(p * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _summary(values: list[float]) -> dict:
    values = [float(v) for v in values if v is not None]
    if not values:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    return {
        "n": len(values),
        "p50": round(_percentile(values, 0.50) or 0, 1),
        "p95": round(_percentile(values, 0.95) or 0, 1),
        "mean": round(sum(values) / len(values), 1),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


_TIMING_KEYS = [
    "speech_to_first_frame_ms",
    "committed_to_first_frame_ms",
    "asr_ms",
    "routing_ms",
    "llm_full_ms",
    "llm_to_first_frame_ms",
    "tts_first_ms",
]


async def run_latency(
    *,
    arm: str = "new",
    turns: int = 100,
    out: str | None = None,
) -> dict:
    """11.2 首音延迟：同一批普通聊天，真实 deepseek-flash，统计到服务端首帧。

    在同样的代码（或基线 worktree）里跑本脚本；固定 ASR/TTS 替身、固定
    silence_ms；不测扬声器声学延迟或 NLS 音色。
    """
    data = _load("plain_chat_prompts.json")
    prompts: list[str] = data["prompts"]
    base = eval_settings()
    available = {
        spec["function"]["name"]
        for spec in ToolRegistry(base).specs(settings=base)
    }
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    rule_samples: list[float] = []
    for prompt in prompts:
        for _ in range(30):
            started = time.perf_counter()
            decide_route(prompt, available, now=now)
            rule_samples.append((time.perf_counter() - started) * 1_000_000)

    session = EvalSession(base)
    records: list[dict] = []
    warmups = ["你好", "你叫什么名字", "你喜欢什么颜色"]
    try:
        for text in warmups:
            await session.say(text, silence_ms=300)
        started_all = time.perf_counter()
        for index in range(turns):
            prompt = prompts[index % len(prompts)]
            res = await session.say(prompt, silence_ms=300)
            timing = res.timing
            records.append(
                {
                    "index": index,
                    "text": prompt,
                    "reply_chars": len(res.reply or ""),
                    "route": f"{res.route_kind}/{res.route_reason}",
                    "early_path": timing.get("early_path") or "",
                    "early_blocked": timing.get("early_blocked") or "",
                    "timing": {key: timing.get(key) for key in _TIMING_KEYS},
                    "frames": timing.get("frames"),
                    "has_reply": bool((res.reply or "").strip()),
                }
            )
            if (index + 1) % 10 == 0:
                print(f"latency {arm}: {index + 1}/{turns}")
        elapsed = time.perf_counter() - started_all
    finally:
        await session.close()

    plain = [item for item in records if item["early_path"] == "plain_chat"]
    timing_summary = {
        key: _summary([item["timing"].get(key) for item in plain])
        for key in _TIMING_KEYS
    }
    timing_summary_all = {
        key: _summary([item["timing"].get(key) for item in records])
        for key in _TIMING_KEYS
    }
    early_counts: dict[str, int] = {}
    route_counts: dict[str, int] = {}
    for item in records:
        early_counts[item["early_path"]] = early_counts.get(item["early_path"], 0) + 1
        route_counts[item["route"]] = route_counts.get(item["route"], 0) + 1
    payload = {
        "metric": "11.2 首音延迟（服务端首帧）",
        "arm": arm,
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "25 条普通聊天样本重复 4 遍共 100 轮；真实 deepseek-flash 流式；ASR 注入转写、TTS 本地固定替身；"
        "speech_to_first_frame_ms 从会话提交时刻回减 silence_ms（300ms）起算到服务端首帧下发，不是扬声器/声学实测。",
        "model_config": {
            "llm_provider": base.llm_provider,
            "llm_model": base.llm_model,
            "llm_temperature": base.llm_temperature,
        },
        "turns": turns,
        "plain_chat_turns": len(plain),
        "early_path_counts": early_counts,
        "route_counts": route_counts,
        "elapsed_s": round(elapsed, 1),
        "timing_plain_chat": timing_summary,
        "timing_all": timing_summary_all,
        "rule_layer_us": _summary(rule_samples),
        "warmups": len(warmups),
        "records": records,
    }
    _write(out, payload)
    s = timing_summary["speech_to_first_frame_ms"]
    print(
        f"latency {arm}: plain_chat {len(plain)}/{turns}, "
        f"p50={s['p50']}ms p95={s['p95']}ms; "
        f"llm p95={timing_summary['llm_to_first_frame_ms']['p95']}ms"
    )
    return payload


def compare_latency(baseline_path: str, new_path: str, out: str | None = None) -> dict:
    baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
    new = json.loads(Path(new_path).read_text(encoding="utf-8"))
    comparison: dict[str, dict] = {}
    for key in _TIMING_KEYS:
        b = baseline["timing_plain_chat"][key]
        n = new["timing_plain_chat"][key]
        delta = None
        if b.get("p95") is not None and n.get("p95") is not None:
            delta = round(n["p95"] - b["p95"], 1)
        comparison[key] = {
            "baseline": b,
            "new": n,
            "p95_delta_ms": delta,
            "p50_delta_ms": (
                round(n["p50"] - b["p50"], 1)
                if b.get("p50") is not None and n.get("p50") is not None
                else None
            ),
        }
    # 同一样本顺序的逐轮配对差（两次独立运行，仅作稳健性参考）。
    paired: list[float] = []
    for left, right in zip(baseline.get("records", []), new.get("records", [])):
        a = left.get("timing", {}).get("speech_to_first_frame_ms")
        b = right.get("timing", {}).get("speech_to_first_frame_ms")
        if a is not None and b is not None:
            paired.append(b - a)
    p95 = comparison["speech_to_first_frame_ms"]["p95_delta_ms"]
    payload = {
        "metric": "11.2 首音延迟（原版 vs 本次）",
        "measured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "baseline_arm": baseline.get("arm"),
        "new_arm": new.get("arm"),
        "baseline_measured_at": baseline.get("measured_at"),
        "new_measured_at": new.get("measured_at"),
        "turns_per_arm": [baseline.get("plain_chat_turns"), new.get("plain_chat_turns")],
        "comparison": comparison,
        "paired_speech_to_first_frame": {
            "n": len(paired),
            "mean_delta_ms": round(sum(paired) / len(paired), 1) if paired else None,
            "p50_delta_ms": round(_percentile(paired, 0.5) or 0, 1) if paired else None,
            "p95_delta_ms": round(_percentile(paired, 0.95) or 0, 1) if paired else None,
            "positive_delta_count": sum(1 for value in paired if value > 0),
        },
        "target": "P95 相对原版增加不超过 100ms（各组至少 100 轮）",
        "p95_increase_ms": p95,
        "target_met": p95 is not None and p95 <= 100,
        "caveats": [
            "服务端首帧口径，不是扬声器实测；ASR 为注入文本、TTS 为本地固定替身。",
            "两组是先后独立运行，LLM/网络抖动包含在延迟中；同时给出逐轮配对差参考。",
            "原版为 git HEAD（3e41e31）的隔离 worktree。",
        ],
    }
    _write(out, payload)
    print(
        f"latency compare: p95 delta {p95} ms (target<=100) => {payload['target_met']}; "
        f"paired mean {payload['paired_speech_to_first_frame']['mean_delta_ms']} ms"
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("routing")
    p.add_argument("--out")
    p = sub.add_parser("combos")
    p.add_argument("--out")
    p = sub.add_parser("activities")
    p.add_argument("--out")
    p = sub.add_parser("expression")
    p.add_argument("--out")
    p = sub.add_parser("latency")
    p.add_argument("--arm", default="new")
    p.add_argument("--turns", type=int, default=100)
    p.add_argument("--out")
    p = sub.add_parser("compare-latency")
    p.add_argument("--baseline", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--out")
    p = sub.add_parser("routing-fallback")
    p.add_argument("--input", required=True)
    p.add_argument("--out")
    args = parser.parse_args()
    if args.command == "routing":
        asyncio.run(run_routing(args.out))
    elif args.command == "combos":
        asyncio.run(run_combos(args.out))
    elif args.command == "activities":
        asyncio.run(run_activities(args.out))
    elif args.command == "expression":
        asyncio.run(run_expression(args.out))
    elif args.command == "latency":
        asyncio.run(run_latency(arm=args.arm, turns=args.turns, out=args.out))
    elif args.command == "compare-latency":
        compare_latency(args.baseline, args.new, args.out)
    elif args.command == "routing-fallback":
        asyncio.run(run_routing_fallback(args.input, args.out))


if __name__ == "__main__":
    main()
