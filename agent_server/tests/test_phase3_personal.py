"""Phase-three acceptance tests: M01–M03, profiles, memory, schedule, brief."""
from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient

from app.agent.tools import ToolRegistry
from app.core.profile_store import (
    PROFILE_SCOPES,
    ProfileStore,
    ProfileStoreConflict,
    ProfileStoreError,
)
from app.core.runtime_settings import RuntimeSettingsError, RuntimeSettingsStore
from app.core.settings import Settings
from app.main import create_app
from app.services.daily_brief import local_now
from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession


class _WS:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    async def send_bytes(self, _data: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class _ASR:
    def __init__(self) -> None:
        self.text = ""

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class _TTS:
    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class _LLM:
    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **_kwargs) -> str:
        self.calls.append(messages)
        return "好的，我明白。"

    async def chat_with_tools(self, messages, tools=None, runner=None, **_kwargs):
        self.calls.append(messages)
        return LLMAnswer(text="好的，我明白。")

    async def aclose(self) -> None:
        return None


class _Weather:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def get_weather(self, city: str | None, days: int) -> dict:
        self.calls.append(("get_weather", city, days))
        return {
            "city": city or "西安",
            "current": {"weather": "晴", "temperature_c": 8},
            "forecast": [
                {"date": "2026-12-24", "weather": "晴", "min_c": 3, "max_c": 12}
            ],
        }

    async def get_air_quality(self, city=None):
        return {"city": city or "西安", "aqi": 50, "category": "良"}

    async def get_life_indices(self, city=None, types=None):
        return {"city": city or "西安", "indices": []}

    async def get_weather_warning(self, city=None):
        return {"city": city or "西安", "warnings": []}

    async def aclose(self) -> None:
        return None


def _store(tmp_path) -> ProfileStore:
    return ProfileStore(tmp_path / "profiles.db")


def _profile(store: ProfileStore, alias: str, scopes=PROFILE_SCOPES) -> dict:
    profile = store.create_profile(alias)
    for scope in scopes:
        store.set_permission(profile["id"], scope)
    return profile


def _make_session(
    profiles: ProfileStore,
    *,
    device_id: str,
    weather: _Weather | None = None,
    llm: _LLM | None = None,
    settings: Settings | None = None,
):
    settings = settings or Settings(
        profile_memory_enabled=True,
        learning_records_enabled=True,
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
    )
    settings.tts_prebuffer_ms = 20
    settings.tts_buffer_low_ms = 0
    settings.tts_burst_ms = 20
    settings.tts_send_tick_ms = 1
    weather = weather or _Weather()
    asr = _ASR()
    llm = llm or _LLM()
    ws = _WS()
    tools = ToolRegistry(settings, weather=weather, search=None)
    pipeline = AgentPipeline(
        settings,
        asr,
        llm,
        _TTS(),
        tools=tools,
        profiles=profiles,
    )
    session = ConnectionSession(
        websocket=ws,
        pipeline=pipeline,
        device_id=device_id,
    )

    async def say(text: str) -> str:
        asr.text = text
        ws.events.clear()
        await session.process_utterance(bytes(3200))
        replies = [
            str(event.get("text") or "")
            for event in ws.events
            if event.get("type") == "reply_text"
        ]
        return replies[-1] if replies else ""

    return session, tools, weather, llm, say


async def _close_session(session, tools) -> None:
    await session.cancel_tasks()
    await tools.aclose()


# ---------------------------------------------------------------------------
# Storage, permissions, binding and idempotent receipts
# ---------------------------------------------------------------------------


def test_profile_store_permissions_binding_expiry_and_activity_revisions(tmp_path) -> None:
    store = _store(tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    profile = store.create_profile("小明", "primary_1")
    assert store.get_profile(profile["id"])["permissions"] == {}
    store.set_permission(profile["id"], "preferences", expires_at=now - dt.timedelta(seconds=1))
    assert not store.has_permission(profile["id"], "preferences", now=now)
    store.set_permission(profile["id"], "preferences", expires_at=now + dt.timedelta(hours=1))
    assert store.has_permission(profile["id"], "preferences", now=now)
    assert not store.has_permission(profile["id"], "learning", now=now)
    for scope in PROFILE_SCOPES:
        store.set_permission(profile["id"], scope)
    assert store.permissions(profile["id"]) == {scope: True for scope in PROFILE_SCOPES}
    with pytest.raises(ProfileStoreError):
        store.set_permission(profile["id"], "nonsense")
    with pytest.raises(ProfileStoreError):
        store.set_permission(profile["id"], "preferences", expires_at="not-a-date")

    # A binding is scoped to an exact session/device and expires; rebinding the
    # same device replaces the previous identity instead of stacking grants.
    other = store.create_profile("小红")
    binding = store.activate_binding(profile["id"], device_id="dev", ttl_s=60, now=now)
    assert store.resolve_binding("dev", "session-x", now=now)["profile_id"] == profile["id"]
    assert store.resolve_binding("dev", "session-x", now=now + dt.timedelta(seconds=61)) is None
    assert store.resolve_binding("other-device", "session-x", now=now) is None
    store.activate_binding(other["id"], device_id="dev", ttl_s=120, now=now)
    assert store.resolve_binding("dev", "session-x", now=now)["profile_id"] == other["id"]
    assert store.get_profile(profile["id"])["permissions"]["preferences"] is True
    assert store.list_bindings(profile_id=profile["id"], include_inactive=False) == []
    assert binding["id"] in [row["id"] for row in store.list_bindings(include_inactive=True)]
    assert store.resolve_binding("dev", "session-x", now=now + dt.timedelta(seconds=30))["profile_id"] == other["id"]
    assert store.resolve_binding("dev", "session-x", now=now + dt.timedelta(seconds=130)) is None

    # Session-scoped bindings only resolve for that exact session.
    store.activate_binding(profile["id"], device_id="", session_key="s1", ttl_s=120, now=now)
    assert store.resolve_binding("", "s1", now=now)["profile_id"] == profile["id"]
    assert store.resolve_binding("", "s2", now=now) is None

    # Preferences: isolated keys, JSON values, per-key delete and clear.
    store.set_preference(profile["id"], "likes", "航天")
    store.set_preference(profile["id"], "nickname", "小明")
    assert store.list_preferences(profile["id"]) == {"likes": "航天", "nickname": "小明"}
    assert store.delete_preference(profile["id"], "likes") is True
    assert store.delete_preference(profile["id"], "likes") is False
    assert store.clear_preferences(profile["id"]) == 1
    with pytest.raises(ProfileStoreError):
        store.set_preference(profile["id"], "Bad Key", "x")

    # Learning attempts: attempt numbers are per item, outcomes are validated,
    # and lessons only belong to one profile.
    first = store.record_attempt(profile["id"], "math_quiz", "2 + 4", "incorrect", skill="math", hint_count=1)
    second = store.record_attempt(profile["id"], "math_quiz", "2 + 4", "correct", skill="math")
    assert (first["attempt_no"], second["attempt_no"]) == (1, 2)
    assert len(store.list_attempts(profile["id"])) == 2
    assert store.list_attempts(other["id"]) == []
    with pytest.raises(ProfileStoreError):
        store.record_attempt(profile["id"], "math_quiz", "x", "unknown")
    with pytest.raises(ProfileStoreError):
        store.record_attempt(profile["id"], "math_quiz", "2 + 4", "correct", attempt_no=1)
    # Preserve first attempt and auto-number the next one even after an error.
    assert store.record_attempt(profile["id"], "math_quiz", "2 + 4", "correct")["attempt_no"] == 3

    # Activity saves use optimistic revisions and reject stale browser reads.
    saved = store.save_activity(profile["id"], "story:default", "story", {"scene": "forest"}, expected_revision=0)
    assert saved["revision"] == 1
    saved2 = store.save_activity(profile["id"], "story:default", "story", {"scene": "castle"}, expected_revision=1)
    assert saved2["revision"] == 2
    with pytest.raises(ProfileStoreConflict):
        store.save_activity(profile["id"], "story:default", "story", {"scene": "bad"}, expected_revision=1)
    assert store.get_activity(profile["id"], "story:default")["state"] == {"scene": "castle"}
    assert store.delete_activity(profile["id"], "story:default") is True
    assert store.get_activity(profile["id"], "story:default") is None

    # Cascading deletion removes all owned records and their receipts.
    store.set_preference(profile["id"], "likes", "航天")
    store.save_activity(profile["id"], "story:default", "story", {"scene": "forest"})
    store.add_schedule_item(profile["id"], "todo", "读书", operation_id="op1")
    assert store.delete_profile(profile["id"]) is True
    assert store.get_profile(profile["id"]) is None
    assert store.list_preferences(profile["id"]) == {}
    assert store.list_attempts(profile["id"]) == []
    assert store.list_activities(profile["id"]) == []
    assert store.list_schedule_items(profile["id"], status=None) == []
    assert store.get_receipt(profile["id"], "op1") is None


def test_schedule_batch_is_item_atomic_and_retry_is_idempotent(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    profile = _profile(store, "小明", ("schedule",))
    original = store.add_schedule_item
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated storage failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "add_schedule_item", flaky)
    items = [
        {"kind": "todo", "summary": "数学作业", "local_date": "2026-12-24"},
        {"kind": "todo", "summary": "语文作业", "local_date": "2026-12-24"},
    ]
    first = store.add_schedule_items(profile["id"], items, operation_id_prefix="batch:42")
    assert [row["ok"] for row in first] == [True, False]
    assert first[0]["item"]["summary"] == "数学作业"
    assert "error" in first[1]
    assert len(store.list_schedule_items(profile["id"], kind="todo")) == 1
    # The first item's receipt is already durable; a retry must not add it again.
    retry = store.add_schedule_items(profile["id"], items, operation_id_prefix="batch:42")
    assert [row["ok"] for row in retry] == [True, True]
    assert [row["duplicate"] for row in retry] == [True, False]
    assert len(store.list_schedule_items(profile["id"], kind="todo")) == 2
    again = store.add_schedule_items(profile["id"], items, operation_id_prefix="batch:42")
    assert [row["duplicate"] for row in again] == [True, True]
    assert len(store.list_schedule_items(profile["id"], kind="todo")) == 2

    # Single-item operation receipt also deduplicates direct admin calls.
    created = store.add_schedule_item(profile["id"], "todo", "读书", operation_id="direct:1")
    duplicate = store.add_schedule_item(profile["id"], "todo", "读书", operation_id="direct:1")
    assert created["duplicate"] is False and duplicate["duplicate"] is True
    assert created["item"]["id"] == duplicate["item"]["id"]
    assert store.update_schedule_item(profile["id"], created["item"]["id"], status="done")["status"] == "done"
    # Cancel and clear detach the item's visible presence but never resurrect on a
    # stale expected revision.
    with pytest.raises(ProfileStoreConflict):
        store.update_schedule_item(
            profile["id"], created["item"]["id"], summary="x", expected_revision=1
        )
    assert store.clear_schedule(profile["id"]) == 3
    assert store.list_schedule_items(profile["id"], status=None) == []


# ---------------------------------------------------------------------------
# M01: profile vs guest vs other profile; learning record isolation
# ---------------------------------------------------------------------------


def test_phase3_preferences_and_history_isolation() -> None:
    async def run() -> None:
        import tempfile
        from pathlib import Path

        root = Path(tempfile.mkdtemp())
        store = ProfileStore(root / "profiles.db")
        profile_a = _profile(store, "档案A")
        profile_b = _profile(store, "档案B")
        store.activate_binding(profile_a["id"], device_id="devA", ttl_s=3600)
        session, tools, _weather, llm, say = _make_session(store, device_id="devA")
        try:
            assert "记住了" in await say("记住我喜欢航天")
            assert "航天" in await say("我喜欢什么")
            await say("聊聊我的爱好吧")
            assert llm.calls and "航天" in llm.calls[-1][0]["content"]

            # Switch binding on the same live session: old history and tool
            # state are cleared before the next profile is served.
            store.activate_binding(profile_b["id"], device_id="devA", ttl_s=3600)
            reply_b = await say("我喜欢什么")
            assert "航天" not in reply_b
            assert "还没有保存偏好" in reply_b or "还没有" in reply_b
            assert all("航天" not in str(msg.get("content")) for msg in session.history)
            await say("聊聊我的爱好吧")
            system_b = llm.calls[-1][0]["content"]
            assert "航天" not in system_b and "档案A" not in system_b
            assert session._profile_id == profile_b["id"]

            # Another device is a guest with no permission to read A/B.
            guest, guest_tools, _gw, guest_llm, guest_say = _make_session(
                store, device_id="guest-device"
            )
            try:
                guest_reply = await guest_say("我喜欢什么")
                assert "访客" in guest_reply or "未绑定" in guest_reply
                assert "航天" not in guest_reply
                await guest_say("聊聊我的爱好吧")
                assert "航天" not in guest_llm.calls[-1][0]["content"]
                assert guest._profile_id is None
            finally:
                await _close_session(guest, guest_tools)

            # Explicit delete removes from SQLite, and a new session cannot
            # reconstruct it from prior conversation text or caches.
            store.activate_binding(profile_a["id"], device_id="devA", ttl_s=3600)
            await say("我喜欢什么")
            assert "航天" in await say("我喜欢什么")
            assert "忘掉" in await say("忘掉我喜欢航天")
            assert "likes" not in store.list_preferences(profile_a["id"])
            fresh, fresh_tools, _fw, fresh_llm, fresh_say = _make_session(
                store, device_id="devA"
            )
            try:
                after = await fresh_say("我喜欢什么")
                assert "航天" not in after
                assert fresh._profile_id == profile_a["id"]
                await fresh_say("聊聊我的爱好吧")
                assert "航天" not in fresh_llm.calls[-1][0]["content"]
            finally:
                await _close_session(fresh, fresh_tools)
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


def test_phase3_learning_records_persist_and_do_not_leak(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile_a = _profile(store, "档案A")
        profile_b = _profile(store, "档案B", ("preferences", "learning"))
        store.activate_binding(profile_a["id"], device_id="devA", ttl_s=3600)
        session, tools, _weather, _llm, say = _make_session(
            store, device_id="devA"
        )
        try:
            await say("来五道二十以内加法题")
            assert tools.peek_quiz(session.session_key)["active"] is True
            question = tools._quiz._states[session.session_key].question
            await say(str(question.answer + 1))
            wrong_records = store.list_attempts(profile_a["id"])
            assert len(wrong_records) == 1
            assert wrong_records[0]["outcome"] == "incorrect"
            assert wrong_records[0]["hint_count"] == 1
            assert wrong_records[0]["item_id"] == question.expression
            await say(str(question.answer))
            records = store.list_attempts(profile_a["id"])
            assert len(records) == 2
            assert [item["attempt_no"] for item in records] == [2, 1]
            assert records[0]["item_id"] == question.expression
            assert records[0]["outcome"] == "correct"
            assert store.list_attempts(profile_b["id"]) == []

            summary = await say("我的学习记录")
            assert "今天独立答对1道" in summary
            assert "用过提示1次" in summary
            assert "需要复习" not in summary

            store.activate_binding(profile_b["id"], device_id="devB", ttl_s=3600)
            other, other_tools, _ow, _ol, other_say = _make_session(
                store, device_id="devB"
            )
            try:
                other_summary = await other_say("我的学习记录")
                assert "答对0道" in other_summary
                assert "用过提示0次" in other_summary
                assert question.expression not in other_summary
            finally:
                await _close_session(other, other_tools)
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


def test_phase3_story_restore_and_profile_binding_isolation(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile_a = _profile(store, "档案A")
        profile_b = _profile(store, "档案B")
        guest = _profile(store, "无权限档案", ("preferences",))
        store.activate_binding(profile_a["id"], device_id="devA", ttl_s=3600)

        session, tools, _weather, _llm, say = _make_session(store, device_id="devA")
        try:
            await say("开始太空探险故事")
            await say("把电池送给机器人小星")
            saved = await say("保存故事")
            assert "已把《星际冒险》" in saved
            saves = store.list_activities(profile_a["id"], kind="story")
            assert len(saves) == 1
            assert "电池" in saves[0]["state"]["snapshot"]["used_items"]

            # B (even with full permissions) cannot read A's save.
            store.activate_binding(profile_b["id"], device_id="devB", ttl_s=3600)
            b_session, b_tools, _bw, _bl, b_say = _make_session(store, device_id="devB")
            try:
                b_reply = await b_say("继续上次的故事")
                assert "还没有保存的故事存档" in b_reply
                assert "机器人小星" not in b_reply
            finally:
                await _close_session(b_session, b_tools)

            # Guest cannot save/restore or read the story either.
            guest_session, guest_tools, _gw, _gl, guest_say = _make_session(
                store, device_id="guest-dev"
            )
            try:
                assert "访客" in await guest_say("继续上次的故事")
            finally:
                await _close_session(guest_session, guest_tools)

            # A fresh session on the bound device restores the checkpoint.
            store.activate_binding(profile_a["id"], device_id="devA", ttl_s=3600)
            restored_session, restored_tools, _rw, _rl, restored_say = _make_session(
                store, device_id="devA"
            )
            try:
                restored = await restored_say("继续上次的故事")
                assert "《星际冒险》" in restored
                assert "机器人小星" in restored
                bag = await restored_say("看看背包")
                assert "电池" not in bag and "手电筒" in bag
            finally:
                await _close_session(restored_session, restored_tools)

            # Missing story permission blocks both save and restore.
            store.activate_binding(guest["id"], device_id="guest-dev", ttl_s=3600)
            denied_session, denied_tools, _dw, _dl, denied_say = _make_session(
                store, device_id="guest-dev"
            )
            try:
                denied = await denied_say("继续上次的故事")
                assert "没有开放" in denied or "没有" in denied
                assert "档案A" not in denied and "机器人小星" not in denied
            finally:
                await _close_session(denied_session, denied_tools)
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# M02: explicit deletion and cascade
# ---------------------------------------------------------------------------


def test_m02_profile_delete_removes_all_records_and_never_revives(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        session, tools, _w, _l, say = _make_session(store, device_id="devA")
        try:
            await say("记住我喜欢航天")
            await say("开始太空探险故事")
            await say("把电池送给机器人小星")
            await say("保存故事")
            await say("记一下数学作业，再练口语")
            assert store.list_preferences(profile["id"])["likes"] == "航天"
            assert len(store.list_activities(profile["id"])) == 1
            assert len(store.list_schedule_items(profile["id"], kind="todo")) == 2
        finally:
            await _close_session(session, tools)

        assert store.delete_profile(profile["id"]) is True
        assert store.list_preferences(profile["id"]) == {}
        assert store.list_activities(profile["id"]) == []
        assert store.list_schedule_items(profile["id"], status=None) == []
        assert store.list_bindings(profile_id=profile["id"], include_inactive=False) == []

        fresh, fresh_tools, _fw, fresh_llm, fresh_say = _make_session(
            store, device_id="devA"
        )
        try:
            after = await fresh_say("我喜欢什么")
            assert "航天" not in after and "访客" in after
            restore = await fresh_say("继续上次的故事")
            assert "机器人小星" not in restore and "访客" in restore
            await fresh_say("播报今天的安排")
            assert all(
                "航天" not in str(message.get("content"))
                for call in fresh_llm.calls
                for message in call
            )
            assert fresh._profile_id is None
            # Recreating a profile gets a new id and starts empty.
            new_profile = store.create_profile("新档案")
            for scope in PROFILE_SCOPES:
                store.set_permission(new_profile["id"], scope)
            store.activate_binding(new_profile["id"], device_id="devA", ttl_s=3600)
            assert "还没有" in await fresh_say("我喜欢什么")
            assert store.list_activities(new_profile["id"]) == []
        finally:
            await _close_session(fresh, fresh_tools)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# M03: two todos, repeat receipt, partial storage failure, schedule/brief
# ---------------------------------------------------------------------------


def test_m03_todo_batch_repeat_partial_failure_and_daily_features(tmp_path, monkeypatch) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        settings = Settings(
            profile_memory_enabled=True,
            learning_records_enabled=True,
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
        )
        session, tools, weather, _llm, say = _make_session(
            store, device_id="devA", settings=settings
        )
        try:
            first = await say("记一下，今天读书二十分钟，再练五道口算")
            assert "读书二十分钟：已保存" in first
            assert "练五道口算：已保存" in first
            assert "不会自动响铃" in first
            todos = store.list_schedule_items(profile["id"], kind="todo")
            assert [item["summary"] for item in todos] == ["读书二十分钟", "练五道口算"]

            repeated = await say("记一下，今天读书二十分钟，再练五道口算")
            assert repeated.count("之前已经记过，没有重复写入") == 2
            assert len(store.list_schedule_items(profile["id"], kind="todo")) == 2

            # One real storage failure on the second item leaves the first
            # durable and reports each item's actual outcome.
            original = store.add_schedule_item

            def flaky(*args, **kwargs):
                if str(args[2] if len(args) > 2 else kwargs.get("summary")) == "练口语":
                    raise RuntimeError("simulated disk failure")
                return original(*args, **kwargs)

            monkeypatch.setattr(store, "add_schedule_item", flaky)
            partial = await say("记一下数学作业，再练口语")
            assert "数学作业：已保存" in partial
            assert "练口语：没有保存成功" in partial
            summaries = [
                item["summary"]
                for item in store.list_schedule_items(profile["id"], kind="todo")
            ]
            assert "数学作业" in summaries and "练口语" not in summaries
            monkeypatch.setattr(store, "add_schedule_item", original)

            retried = await say("记一下数学作业，再练口语")
            assert "数学作业：之前已经记过，没有重复写入" in retried
            assert "练口语：已保存" in retried
            summaries = [
                item["summary"]
                for item in store.list_schedule_items(profile["id"], kind="todo")
            ]
            assert summaries.count("数学作业") == 1 and summaries.count("练口语") == 1

            todo_reply = await say("看看待办")
            assert "数学作业" in todo_reply and "练口语" in todo_reply
            completed = await say("做完数学作业")
            assert "完成" in completed
            assert "数学作业" not in await say("看看待办")

            # Reading progress distinguishes absolute pages from delta pages.
            assert "第30页" in await say("我今天读到第30页了")
            assert "又读了5页" in await say("又读了5页")
            assert "第35页" in await say("我读到哪了")

            today = local_now(settings).date()
            tomorrow = today + dt.timedelta(days=1)
            store.add_schedule_item(
                profile["id"],
                "course",
                "数学",
                local_date="",
                repeat_rule=f"weekly:{tomorrow.weekday()}",
                metadata={"period": 1, "weekday": tomorrow.weekday()},
            )
            course_reply = await say("明天第一节是什么课")
            assert "数学" in course_reply

            exam_day = today + dt.timedelta(days=5)
            store.add_schedule_item(
                profile["id"],
                "countdown",
                "期末考试",
                local_date=exam_day.isoformat(),
            )
            assert "还有5天" in await say("离期末考试还有几天")
            store.add_schedule_item(
                profile["id"],
                "countdown",
                "运动会",
                local_date=(today - dt.timedelta(days=2)).isoformat(),
            )
            past = await say("离运动会还有几天")
            assert "已经过去2天" in past and "不会自动顺延" in past

            brief = await say("播报今天的安排")
            assert "今天是" in brief and "晴" in brief
            assert "读书二十分钟" in brief
            assert "期末考试" in brief
            assert any(call[0] == "get_weather" for call in weather.calls)
            # Briefs are bounded; remaining segments are available on request.
            if "还有" in brief:
                more = await say("还有吗")
                assert "第35页" in more or "阅读" in more
            # Guest device cannot read even a synopsis of this profile.
            guest, guest_tools, _gw, guest_llm, guest_say = _make_session(
                store, device_id="guest-device"
            )
            try:
                guest_brief = await guest_say("播报今天的安排")
                assert "读书" not in guest_brief and "期末考试" not in guest_brief
                assert "访客" in guest_brief
            finally:
                await _close_session(guest, guest_tools)
            assert guest_llm.calls == []
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Settings/runtime and admin API
# ---------------------------------------------------------------------------


def test_phase3_runtime_settings_flags(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    updated = store.update(
        settings,
        {
            "profile_memory_enabled": True,
            "learning_records_enabled": True,
            "story_saves_enabled": False,
            "daily_assistant_enabled": False,
            "profile_binding_ttl_s": 900,
        },
    )
    assert updated["profile_memory_enabled"] is True
    assert updated["learning_records_enabled"] is True
    assert updated["story_saves_enabled"] is False
    assert updated["daily_assistant_enabled"] is False
    assert updated["profile_binding_ttl_s"] == 900
    assert settings.profile_memory_enabled is True
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"profile_binding_ttl_s": 1})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"profile_memory_enabled": "yes"})


def test_phase3_admin_profiles_api_crud_permissions_and_clear(tmp_path) -> None:
    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    settings.profile_memory_enabled = True
    settings.learning_records_enabled = True
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/admin/api/profiles").status_code == 401
        login = client.post(
            "/admin/auth/login", json={"username": "admin", "password": "secret123"}
        )
        assert login.status_code == 200
        view = client.get("/admin/api/settings").json()
        assert view["settings"]["profile_memory_enabled"] is True
        assert "profile_binding_ttl_s" in view["settings"]
        config = client.get("/admin/api/config").json()
        assert "phase3" in config and config["phase3"]["profile_memory_enabled"] is True
        # Settings can be updated through the existing validated endpoint.
        changed = client.post(
            "/admin/api/settings",
            json={
                "profile_memory_enabled": True,
                "learning_records_enabled": True,
                "profile_binding_ttl_s": 1800,
            },
        )
        assert changed.status_code == 200
        assert changed.json()["settings"]["profile_binding_ttl_s"] == 1800
        assert client.post(
            "/admin/api/settings", json={"profile_binding_ttl_s": 0}
        ).status_code == 400

        created = client.post(
            "/admin/api/profiles",
            json={"alias": " 小明 ", "stage_id": "primary_1"},
        )
        assert created.status_code == 200
        profile = created.json()["profile"]
        pid = profile["id"]
        assert profile["alias"] == "小明"
        assert profile["permissions"] == {}
        listed = client.get("/admin/api/profiles").json()
        assert listed["scopes"] == list(PROFILE_SCOPES)
        assert [p["id"] for p in listed["profiles"]] == [pid]

        for scope in PROFILE_SCOPES:
            granted = client.post(
                f"/admin/api/profiles/{pid}/permissions",
                json={"scope": scope, "enabled": True},
            )
            assert granted.status_code == 200
            assert granted.json()["permissions"][scope] is True
        denied_scope = client.post(
            f"/admin/api/profiles/{pid}/permissions",
            json={"scope": "unknown", "enabled": True},
        )
        assert denied_scope.status_code == 400

        pref = client.put(
            f"/admin/api/profiles/{pid}/preferences/likes", json={"value": "航天"}
        )
        assert pref.status_code == 200
        prefs = client.get(f"/admin/api/profiles/{pid}/memory").json()["preferences"]
        assert prefs == {"likes": "航天"}

        bound = client.post(
            f"/admin/api/profiles/{pid}/bind",
            json={"device_id": "dev-admin", "ttl_s": 600},
        )
        assert bound.status_code == 200
        binding = bound.json()["binding"]
        assert binding["profile_id"] == pid and binding["active"] is True
        assert app.state.profiles.resolve_binding("dev-admin", "")["profile_id"] == pid
        revoked = client.post(
            f"/admin/api/profile-bindings/{binding['id']}/revoke"
        )
        assert revoked.status_code == 200 and revoked.json()["revoked"] == 1
        assert app.state.profiles.resolve_binding("dev-admin", "") is None
        rebound = client.post(
            f"/admin/api/profiles/{pid}/bind", json={"device_id": "dev-admin"}
        )
        assert rebound.status_code == 200
        unbound = client.post(f"/admin/api/profiles/{pid}/unbind")
        assert unbound.status_code == 200 and unbound.json()["revoked"] == 1

        # Schedule: operation receipt works through the admin API too.
        item = client.post(
            f"/admin/api/profiles/{pid}/schedule",
            json={
                "kind": "todo",
                "summary": "读书",
                "local_date": "2026-12-24",
                "operation_id": "admin-op-1",
            },
        )
        assert item.status_code == 200
        item_id = item.json()["item"]["id"]
        assert item.json()["duplicate"] is False
        duplicate = client.post(
            f"/admin/api/profiles/{pid}/schedule",
            json={"kind": "todo", "summary": "读书", "operation_id": "admin-op-1"},
        )
        assert duplicate.json()["duplicate"] is True
        assert duplicate.json()["item"]["id"] == item_id
        listed_items = client.get(f"/admin/api/profiles/{pid}/schedule").json()["items"]
        assert [row["id"] for row in listed_items] == [item_id]
        patched = client.patch(
            f"/admin/api/profiles/{pid}/schedule/{item_id}",
            json={"status": "done", "expected_revision": 1},
        )
        assert patched.status_code == 200 and patched.json()["item"]["status"] == "done"
        cancelled = client.delete(f"/admin/api/profiles/{pid}/schedule/{item_id}")
        assert cancelled.status_code == 200
        assert client.get(
            f"/admin/api/profiles/{pid}/schedule?status=all"
        ).json()["items"][0]["status"] == "cancelled"

        batch = client.post(
            f"/admin/api/profiles/{pid}/schedule/batch",
            json={
                "operation_id_prefix": "api-batch",
                "items": [
                    {"kind": "todo", "summary": "数学作业"},
                    {"kind": "todo", "summary": ""},
                ],
            },
        )
        assert batch.status_code == 200
        rows = batch.json()["results"]
        assert [row["ok"] for row in rows] == [True, False]
        assert "没有保存成功" in rows[1]["error"]

        # Clearing one scope removes only that data; full clear keeps profile.
        cleared = client.delete(
            f"/admin/api/profiles/{pid}/memory?scope=preferences"
        )
        assert cleared.status_code == 200
        memory = client.get(f"/admin/api/profiles/{pid}/memory").json()
        assert memory["preferences"] == {}
        assert len(memory["schedule"]) >= 1
        deleted = client.delete(f"/admin/api/profiles/{pid}")
        assert deleted.status_code == 200 and deleted.json()["ok"] is True
        assert client.get("/admin/api/profiles").json()["profiles"] == []
        assert client.get(f"/admin/api/profiles/{pid}/memory").status_code == 404

    # Persistence on restart: deleted profile stays deleted; fresh store reads empty.
    reopened = ProfileStore(tmp_path / "profiles.db")
    assert reopened.list_profiles() == []


def test_phase3_admin_permission_and_delete_scope_alias(tmp_path) -> None:
    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    app = create_app(settings)
    with TestClient(app) as client:
        client.post(
            "/admin/auth/login", json={"username": "admin", "password": "secret123"}
        )
        pid = client.post("/admin/api/profiles", json={"alias": "A"}).json()["profile"]["id"]
        assert client.post(
            f"/admin/api/profiles/{pid}/permissions",
            json={"scopes": ["偏好", "学习"], "enabled": True},
        ).status_code == 200
        perms = app.state.profiles.permissions(pid)
        assert perms["preferences"] is True and perms["learning"] is True
        assert perms.get("story") is not True
        client.put(
            f"/admin/api/profiles/{pid}/preferences/likes", json={"value": "航天"}
        )
        client.post(
            f"/admin/api/profiles/{pid}/permissions",
            json={"scope": "preferences", "enabled": False},
        )
        assert app.state.profiles.has_permission(pid, "preferences") is False
        # Per-key delete and full memory clear are auditable writer operations.
        deleted = client.delete(f"/admin/api/profiles/{pid}/preferences/likes")
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True
        assert client.delete(f"/admin/api/profiles/{pid}/memory").status_code == 200
        assert client.get(f"/admin/api/profiles/{pid}/memory").json()["preferences"] == {}


def test_phase3_preference_relevance_learning_clear_and_skipped_are_not_wrong(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        session, tools, _w, llm, say = _make_session(store, device_id="devA")
        try:
            await say("记住我喜欢航天")
            # Unrelated model turns do not receive the stored preference.
            await say("随便聊聊吧")
            assert llm.calls and "航天" not in llm.calls[-1][0]["content"]
            await say("聊聊我的爱好吧")
            assert "航天" in llm.calls[-1][0]["content"]
            # The governed SQLite row is the only source; clearing the preview
            # surface does not have to wait for another session.
            assert "清除" in await say("以后不要再记这个")
            assert store.list_preferences(profile["id"]) == {}
            await say("聊聊我的爱好吧")
            assert "航天" not in llm.calls[-1][0]["content"]

            # Skipped/uncertain attempts are not treated as wrong answers.
            store.record_attempt(
                profile["id"], "math_quiz", "2 + 2", "skipped", skill="math"
            )
            skipped_summary = await say("我的学习记录")
            assert "没有待复习的错题" in skipped_summary
            assert "跳过或待确认" in skipped_summary
            assert "没有计为答错" in skipped_summary
            assert "确定" in await say("清除我的学习记录")
            assert store.list_attempts(profile["id"])
            cleared = await say("确认清除")
            assert "已清除" in cleared
            assert store.list_attempts(profile["id"]) == []
        finally:
            await _close_session(session, tools)

    asyncio.run(run())
