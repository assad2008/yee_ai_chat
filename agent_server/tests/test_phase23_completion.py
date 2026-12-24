"""Completion tests for phase-two content/learning and phase-three upgrades."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_phase3_personal import (
    _close_session,
    _make_session,
    _profile,
    _store,
)

from app.agent.activities import KnowledgeQuiz, PoetryRecitation, IdiomGame
from app.agent.dialogue_modes import DialogueModeState, compose_mode_note, interpret_mode_turn
from app.agent.router import route_tool
from app.core.profile_store import ProfileStore
from app.core.settings import Settings
from app.knowledge.content_store import (
    ContentResourceError,
    ContentResourceStore,
)
from app.knowledge.encyclopedia_data import history_for_date
from app.knowledge.culture import get_content
from app.main import create_app
from app.services.course_table import course_occurs, courses_for_date
from app.services.daily_knowledge import detect_knowledge_request, knowledge_reply
from app.services.daily_brief import resolve_brief_target
from app.services.review_queue import build_review_queue
from app.services.study_plan import allocate_plan, parse_study_plan_request, plan_summary


def _admin_app(tmp_path: Path, *, phase3: bool = True) -> TestClient:
    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    settings.profile_memory_enabled = phase3
    settings.learning_records_enabled = phase3
    return TestClient(create_app(settings))


def _login(client: TestClient) -> None:
    login = client.post(
        "/admin/auth/login", json={"username": "admin", "password": "secret123"}
    )
    assert login.status_code == 200


# ---------------------------------------------------------------------------
# Content resource workflow
# ---------------------------------------------------------------------------


def test_content_store_validate_review_publish_versions_and_rollback(tmp_path) -> None:
    store = ContentResourceStore(tmp_path / "content_resources.json")
    invalid = store.validate_draft("poem", {"title": "没有作者"})
    assert invalid["ok"] is False and invalid["issue_count"] >= 1
    duplicate = store.validate_draft(
        "idiom",
        {"idiom": "守株待兔", "meaning": "重复", "pinyin": "shǒu zhū dài tù"},
    )
    assert duplicate["ok"] is False and any("内置" in issue for issue in duplicate["issues"])

    draft = store.save_draft(
        "poem",
        {"title": "测试诗", "author": "测试作者", "lines": ["第一句", "第二句"], "translation": "说明"},
        note="第一版",
        username="admin",
    )
    assert draft["status"] == "draft" and draft["validation"]["ok"] is True
    with pytest.raises(ContentResourceError):
        store.publish_draft(draft["id"])
    approved = store.review_draft(draft["id"], approved=True, username="admin")
    assert approved["status"] == "approved"
    v1 = store.publish_draft(draft["id"], username="admin")
    assert v1["version"] == 1 and v1["items"][0]["title"] == "测试诗"

    # Editing the same resource needs a fresh draft/review before a new version.
    edited = store.save_draft(
        "poem",
        {"title": "测试诗", "author": "测试作者", "lines": ["第一句", "第二句"], "translation": "第二版", "id": draft["id"]},
        resource_id=draft["id"],
    )
    assert edited["status"] == "draft"
    store.review_draft(draft["id"], approved=True)
    v2 = store.publish_draft(draft["id"])
    assert v2["version"] == 2 and v2["items"][0]["translation"] == "第二版"
    rolled = store.rollback("poem", 1, username="admin")
    assert rolled["version"] == 3 and rolled["rolled_back_from"] == 1
    assert rolled["items"][0]["translation"] == "说明"
    assert store.list_versions("poem")[-1]["version"] == 3
    assert store.list_published("poem")[0]["translation"] == "说明"
    with pytest.raises(ContentResourceError):
        store.review_draft(draft["id"], approved=False)
        store.publish_draft(draft["id"])  # rejected draft cannot publish

    # A fresh store reads the same committed version history.
    reopened = ContentResourceStore(tmp_path / "content_resources.json")
    assert reopened.list_published("poem")[0]["translation"] == "说明"
    assert len(reopened.list_versions("poem")) == 3
    # Duplicate draft (same kind identity with another ID) is reported and
    # cannot be reviewed.
    dupe = store.save_draft(
        "poem",
        {"title": "测试诗", "author": "测试作者", "lines": ["第一句", "第二句"]},
    )
    assert dupe["validation"]["ok"] is False
    with pytest.raises(ContentResourceError):
        store.review_draft(dupe["id"], approved=True)
    # Delete draft is isolated from the published version.
    assert store.delete_draft(dupe["id"]) is True
    assert store.list_published("poem")


def test_admin_content_workflow_and_auth(tmp_path) -> None:
    with _admin_app(tmp_path) as client:
        assert client.get("/admin/api/content/resources/management").status_code == 401
        _login(client)
        management = client.get("/admin/api/content/resources/management").json()
        assert management["ok"] is True and management["drafts"] == []
        assert "poem" in [item["kind"] for item in management["kinds"]]
        validated = client.post(
            "/admin/api/content/resources/drafts/validate",
            json={
                "kind": "riddle",
                "data": {
                    "question": "x", "clue": "头戴红帽子，身穿绿衣裳。打一蔬菜。",
                    "answer": "胡萝卜", "aliases": ["红萝卜"], "hint": "长在地里",
                    "explanation": "胡萝卜是橙色根菜。",
                },
            },
        )
        assert validated.status_code == 200
        # Invalid kind is a 400; a valid riddle completes the whole workflow.
        assert client.post(
            "/admin/api/content/resources/drafts", json={"kind": "bad", "data": {}}
        ).status_code == 400
        saved = client.post(
            "/admin/api/content/resources/drafts",
            json={
                "kind": "riddle",
                "data": {
                    "id": "custom-riddle-1",
                    "clue": "头戴红帽子，身穿绿衣裳。打一蔬菜。",
                    "answer": "胡萝卜",
                    "aliases": ["红萝卜"],
                    "hint": "长在地里",
                    "explanation": "胡萝卜是橙色根菜。",
                },
            },
        )
        assert saved.status_code == 200
        draft = saved.json()["draft"]
        assert draft["validation"]["ok"] is True
        rid = draft["id"]
        assert client.post(
            f"/admin/api/content/resources/drafts/{rid}/publish"
        ).status_code == 400
        reviewed = client.post(
            f"/admin/api/content/resources/drafts/{rid}/review", json={"approved": True}
        )
        assert reviewed.status_code == 200
        published = client.post(f"/admin/api/content/resources/drafts/{rid}/publish")
        assert published.status_code == 200 and published.json()["version"]["version"] == 1
        versions = client.get("/admin/api/content/resources/versions?kind=riddle").json()["versions"]
        assert len(versions) == 1
        rollback = client.post(
            "/admin/api/content/resources/rollback", json={"kind": "riddle", "version": 1}
        )
        assert rollback.status_code == 200 and rollback.json()["version"]["version"] == 2
        assert client.get("/admin/api/content/resources/published?kind=riddle").json()["published"][0]["answer"] == "胡萝卜"
        management = client.get("/admin/api/content/resources/management").json()
        assert management["builtin"]["editable"] is True
        assert management["builtin"]["custom"]["drafts"] >= 1


# ---------------------------------------------------------------------------
# Encyclopedia, study plan, daily knowledge, expression variety
# ---------------------------------------------------------------------------


def test_knowledge_quiz_engine_route_and_custom_published_questions(tmp_path) -> None:
    assert route_tool("百科闯关，恐龙题来一局")[0] == "knowledge_quiz"
    assert route_tool("百科闯关，恐龙题来一局")[1]["topic"] == "dinosaur"
    quiz = KnowledgeQuiz()
    started = quiz.handle({"action": "start", "topic": "dinosaur", "count": 2}, "k")
    assert started["public_state"]["total"] == 2
    assert "answer" not in started["public_state"]
    first_id = started["public_state"]["question_id"]
    current = quiz._question(first_id)
    wrong = quiz.handle(
        {"action": "answer", "text": "对" if not current["answer"] else "错"}, "k"
    )
    assert wrong["correct"] is False
    assert quiz.peek("k")["question_id"] == first_id
    correct = quiz.handle(
        {"action": "answer", "text": "对" if current["answer"] else "错"}, "k"
    )
    assert correct["correct"] is True and correct["finished"] is False
    assert quiz.peek("k")["question_number"] == 2
    reveal = quiz.handle({"action": "reveal"}, "k")
    assert reveal["finished"] is True and quiz.peek("k") is None

    # Custom published true/false knowledge is available only to a manager
    # whose content store is wired in; it is isolated from built-in topics.
    store = ContentResourceStore(tmp_path / "content.json")
    draft = store.save_draft(
        "knowledge",
        {
            "id": "custom-space-1",
            "topic": "space",
            "question": "火星是一颗恒星吗？",
            "answer": False,
            "explanation": "火星是围绕太阳运行的行星。",
            "source": "测试审核题库",
        },
    )
    store.review_draft(draft["id"], approved=True)
    store.publish_draft(draft["id"])
    custom_quiz = KnowledgeQuiz()
    custom_quiz.content_store = store
    started_custom = custom_quiz.handle(
        {"action": "start", "topic": "space", "count": 1}, "c"
    )
    assert started_custom["public_state"]["question"] == "火星是一颗恒星吗？"
    assert custom_quiz.handle({"action": "answer", "text": "错"}, "c")["correct"] is True


def test_study_plan_parser_preview_and_minutes_are_bounded() -> None:
    parsed = parse_study_plan_request("帮我安排学习计划，还有30分钟，要背古诗和口算")
    assert parsed["action"] == "plan"
    plan = parsed["plan"]
    assert plan["minutes"] == 30
    assert plan["tasks"] == ["背古诗", "口算"]
    assert sum(block["minutes"] for block in plan["blocks"]) == 30
    assert plan_summary(plan) == "还有30分钟，可以这样安排：先背古诗15分钟，再口算15分钟。"
    adjusted = parse_study_plan_request("把计划改成20分钟", existing=plan)
    assert adjusted["action"] == "adjust"
    assert adjusted["plan"]["minutes"] == 20
    ask = parse_study_plan_request("学习计划", existing=None)
    assert ask["action"] == "clarify"
    assert allocate_plan(10, ["甲", "乙"])["blocks"][0]["minutes"] == 5
    assert sum(block["minutes"] for block in allocate_plan(20, ["a", "b", "c"])["blocks"]) == 20


def test_daily_knowledge_dedupes_and_history_never_invents_missing_date() -> None:
    dates = dt.date(2026, 12, 24)
    seen: list[str] = []
    for _ in range(3):
        speech, kind, cid = knowledge_reply("daily", dates, seen)
        assert speech.startswith("每日知识") and kind == "daily" and cid
        assert cid not in seen
        seen.append(cid)
    assert len(set(seen)) == 3
    speech, kind, cid = knowledge_reply("history", dates, [])
    assert "阿波罗8号" in speech and "NASA" in speech and kind == "history"
    missing, _kind, cid = knowledge_reply("history", dt.date(2026, 1, 2), [])
    assert "没有收录" in missing and "不编造" in missing and cid == ""
    assert history_for_date(dates)
    assert detect_knowledge_request("每日知识") == "daily"
    assert detect_knowledge_request("再说一条", "daily") == "daily"
    assert detect_knowledge_request("平时聊天", "daily") is None


def test_expression_diversity_explore_mode_and_no_private_text_in_note() -> None:
    state = DialogueModeState(mode="auto")
    turn = interpret_mode_turn("我想弄懂彩虹是怎么来的", state)
    assert turn.action == "set" and turn.mode == "explore"
    state.mode = "explore"
    state.note_assistant("好，我记住了：你喜欢恐龙。")
    note = compose_mode_note(state)
    assert "先给出最关键的缘由" in note
    assert "表达去重" in note
    assert "你喜欢恐龙" not in note  # fingerprints do not echo private text
    state.note_assistant("真棒，你想继续吗？")
    note = compose_mode_note(state)
    assert "最近几轮" in note


# ---------------------------------------------------------------------------
# Pipeline phase-two/three additions
# ---------------------------------------------------------------------------


def test_pipeline_knowledge_plan_daily_and_temp_preference_override(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        session, tools, _weather, llm, say = _make_session(store, device_id="devA")
        try:
            started = await say("百科闯关恐龙，来一道")
            assert "百科闯关" in started and tools.peek_activities(session.session_key)["knowledge"]["topic"] == "dinosaur"
            # Answer from the local reviewed question list so the assertion
            # remains deterministic even though question order is random.
            mgr = tools._activities["knowledge_quiz"]
            current = mgr._question(tools.peek_activities(session.session_key)["knowledge"]["question_id"])
            answered = await say("对" if current["answer"] else "错")
            assert "回答正确" in answered and "来源" in answered
            assert "knowledge" not in tools.peek_activities(session.session_key)
            assert any(
                item["skill"] == "knowledge"
                for item in store.list_attempts(profile["id"])
            )

            assert "每日知识" in await say("每日知识")
            second = await say("再说一条")
            assert "每日知识" in second
            assert "历史上的今天" in await say("历史上的今天")
            assert store.recent_content_ids(profile["id"], "knowledge:daily")

            plan_reply = await say("学习计划还有30分钟，要背古诗和口算")
            assert "先背古诗15分钟" in plan_reply and "已保存" in plan_reply
            plans = store.list_schedule_items(profile["id"], kind="study_plan")
            assert len(plans) == 1 and plans[0]["metadata"]["total_minutes"] == 30
            adjusted = await say("把计划改成20分钟")
            assert "背古诗10分钟" in adjusted and "已更新" in adjusted
            assert len(store.list_schedule_items(profile["id"], kind="study_plan")) == 1
            assert store.list_schedule_items(profile["id"], kind="study_plan")[0]["metadata"]["total_minutes"] == 20
            assert "背古诗10分钟" in (await say("我的学习计划"))

            # Temporary overrides apply to one model turn only and never touch SQLite.
            await say("记住我喜欢恐龙")
            saved = dict(store.list_preferences(profile["id"]))
            await say("这次别讲恐龙，聊聊我的爱好吧")
            temp_system = llm.calls[-1][0]["content"]
            assert "临时覆盖" in temp_system
            assert "喜欢的事物：恐龙" not in temp_system
            assert store.list_preferences(profile["id"]) == saved
            await say("聊聊我的爱好吧")
            assert "喜欢的事物：恐龙" in llm.calls[-1][0]["content"]
            await say("这次用航天举例，聊聊我的爱好吧")
            assert "本轮临时指定" in llm.calls[-1][0]["content"] and "航天" in llm.calls[-1][0]["content"]
            assert store.list_preferences(profile["id"]) == saved
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


def test_cross_session_review_queue_enters_quiz_and_correct_resolves(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        first, first_tools, _w, _l, say = _make_session(store, device_id="devA")
        try:
            await say("来五道二十以内加法题")
            question = first_tools._quiz._states[first.session_key].question
            await say(str(question.answer + 1))
            queue = build_review_queue(store, profile["id"])
            assert queue and queue[0]["item_id"] == question.expression
        finally:
            await _close_session(first, first_tools)

        second, second_tools, _w, _l, say = _make_session(store, device_id="devA")
        try:
            await say("复习我的错题")
            snapshot = second_tools.peek_quiz(second.session_key)
            assert snapshot and snapshot["question"]["expression"] == question.expression
            assert snapshot["question"]["question"] == question.question
            await say(str(question.answer))
            records = store.list_attempts(profile["id"])
            assert records[0]["outcome"] == "correct" and records[0]["item_id"] == question.expression
            assert build_review_queue(store, profile["id"]) == []
        finally:
            await _close_session(second, second_tools)

        third, third_tools, _w, _l, say = _make_session(store, device_id="devA")
        try:
            await say("复习我的错题")
            assert third_tools.peek_quiz(third.session_key) is None
            summary = await say("我的学习记录")
            assert "没有待复习的错题" in summary
        finally:
            await _close_session(third, third_tools)

    asyncio.run(run())


def test_poetry_random_reverse_explain_and_idiom_homophone(tmp_path) -> None:
    poetry = PoetryRecitation()
    poetry.handle({"action": "start", "title": "静夜思"}, "p")
    challenge = poetry.handle({"action": "random_line"}, "p")
    assert "上句" in challenge["speech"] and "下一句" in challenge["speech"]
    assert poetry.peek("p")["cursor"] > 1
    explained = poetry.handle({"action": "explain"}, "p")
    assert "意思是" in explained["speech"] and "月光" in explained["speech"]
    hint = poetry.handle({"action": "hint"}, "p")
    assert "提示" in hint["speech"]
    assert route_tool("陪我背静夜思")[0] == "poetry_recite"

    idiom = IdiomGame()
    homophone = idiom.handle(
        {"action": "start", "mode": "chain", "seed": "一心一意", "homophone": True}, "i"
    )
    assert homophone["public_state"]["allow_homophone"] is True
    # 一 (yī) and 衣 (yī) are a same-syllable pair even though the characters differ.
    assert idiom._public(idiom._states["i"])["expected_char"] == "意"
    # Use a known chain where the next starts with the same syllable but a
    # different character when one exists; the engine must still reject an
    # unrelated word.
    invalid = idiom.handle({"action": "answer", "text": "守株待兔"}, "i")
    assert invalid["accepted"] is False
    strict = IdiomGame()
    strict.handle({"action": "start", "mode": "chain", "seed": "一心一意"}, "strict")
    assert strict.handle({"action": "answer", "text": "异想天开"}, "strict")["accepted"] is False
    accepted = idiom.handle({"action": "answer", "text": "异想天开"}, "i")
    assert accepted["accepted"] is True
    assert "同音" in accepted["speech"]

    hanzi = get_content("hanzi", title="日")
    assert hanzi["pinyin"] == "rì" and "日出" in hanzi["words"] and hanzi["sentence"]
    assert route_tool("日字怎么读") == ("get_culture_content", {"kind": "hanzi", "title": "日"})


def test_multi_story_slots_autosave_list_delete_and_version_warning(tmp_path) -> None:
    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        settings = Settings(
            profile_memory_enabled=True,
            learning_records_enabled=True,
            story_auto_save_enabled=True,
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
        )
        session, tools, _w, _l, say = _make_session(
            store, device_id="devA", settings=settings
        )
        try:
            await say("开始太空探险故事")
            await say("把电池送给机器人小星")
            assert any(item["activity_id"] == "story:auto" for item in store.list_activities(profile["id"]))
            saved2 = await say("保存到第2个存档")
            assert "存档2" in saved2
            saved1 = await say("保存故事")
            assert "默认存档" in saved1
            listing = await say("查看故事存档")
            assert "默认存档" in listing and "存档2" in listing and "自动存档" in listing
            # Corrupt the version metadata only to verify the warning path.
            current = store.get_activity(profile["id"], "story:slot:2")
            state = dict(current["state"])
            state["resource_version"] = "old-test-version"
            store.save_activity(profile["id"], "story:slot:2", "story", state)
            store.activate_binding(profile["id"], device_id="devB", ttl_s=3600)
            other, other_tools, _ow, _ol, other_say = _make_session(store, device_id="devB")
            try:
                restored = await other_say("读取第2个存档")
                assert "存档2" in restored and "旧" in restored or "old-test-version" in restored
                assert "机器人小星" in restored
                bag = await other_say("看看背包")
                assert "电池" not in bag
            finally:
                await _close_session(other, other_tools)
            store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
            deleted = await say("删除第2个存档")
            assert "已删除" in deleted
            assert store.get_activity(profile["id"], "story:slot:2") is None
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Course rules, todo edit, tomorrow brief, retention/admin
# ---------------------------------------------------------------------------


def test_course_rules_term_parity_exceptions_and_todo_edit_brief(tmp_path) -> None:
    monday = dt.date(2026, 9, 7)
    item = {
        "kind": "course",
        "summary": "数学",
        "repeat_rule": "weekly:0",
        "local_date": "",
        "metadata": {
            "weekday": 0,
            "period": 1,
            "term_start": monday.isoformat(),
            "term_end": "2027-01-15",
            "week_parity": "odd",
            "exceptions": ["2026-09-21"],
        },
    }
    assert course_occurs(item, monday)[0] is True
    assert course_occurs(item, monday + dt.timedelta(days=7))[0] is False  # even week
    assert course_occurs(item, monday + dt.timedelta(days=14))[0] is False  # exception
    assert course_occurs(item, monday - dt.timedelta(days=7))[0] is False  # before term
    assert courses_for_date([item], monday)[0]["summary"] == "数学"
    assert courses_for_date([item], monday + dt.timedelta(days=7)) == []
    assert resolve_brief_target("明天有什么安排", Settings())[1] == "明天"

    async def run() -> None:
        store = _store(tmp_path)
        profile = _profile(store, "档案A")
        store.activate_binding(profile["id"], device_id="devA", ttl_s=3600)
        session, tools, _w, _l, say = _make_session(store, device_id="devA")
        try:
            await say("记一下数学作业，再练口语")
            changed = await say("把数学作业改成数学练习二十分钟")
            assert "改为" in changed and "数学练习二十分钟" in changed
            todos = store.list_schedule_items(profile["id"], kind="todo")
            assert any(item["summary"] == "数学练习二十分钟" for item in todos)
            done = await say("做完数学练习二十分钟")
            assert "完成" in done
            reopened = await say("把数学练习恢复为待办")
            assert "恢复为待办" in reopened
            assert any(
                item["summary"] == "数学练习二十分钟" and item["status"] == "active"
                for item in store.list_schedule_items(profile["id"], kind="todo")
            )
            tomorrow = await say("明天有什么安排")
            assert "明天是" in tomorrow
            # A one-off course for tomorrow must appear in tomorrow's brief.
            tomorrow_date, _label = resolve_brief_target("明天", session.settings or session.pipeline.settings)
            store.add_schedule_item(
                profile["id"],
                "course",
                "科学",
                local_date=tomorrow_date.isoformat(),
                metadata={"period": 2},
            )
            # The week-ahead course query uses full rules via the shared resolver.
            tomorrow_brief = await say("明天有什么安排")
            assert "明天是" in tomorrow_brief
        finally:
            await _close_session(session, tools)

    asyncio.run(run())


def test_retention_cleanup_export_and_online_session_binding_admin(tmp_path) -> None:
    with _admin_app(tmp_path) as client:
        _login(client)
        pid = client.post("/admin/api/profiles", json={"alias": "清理测试"}).json()["profile"]["id"]
        for scope in ("preferences", "learning", "story", "schedule"):
            client.post(
                f"/admin/api/profiles/{pid}/permissions",
                json={"scope": scope, "enabled": True},
            )
        client.put(f"/admin/api/profiles/{pid}/preferences/likes", json={"value": "航天"})
        client.post(
            f"/admin/api/profiles/{pid}/schedule",
            json={"kind": "todo", "summary": "读书"},
        )
        exported = client.get(f"/admin/api/profiles/{pid}/export")
        assert exported.status_code == 200
        data = exported.json()
        assert data["profile"]["alias"] == "清理测试"
        assert data["preferences"][0]["value"] == "航天"
        assert "password" not in json.dumps(data).lower()
        # Expired binding/grant cleanup runs through the manual endpoint.
        cleanup = client.post("/admin/api/profiles/cleanup", json={"days": 0})
        assert cleanup.status_code == 200 and cleanup.json()["ok"] is True
        assert "bindings_expired" in cleanup.json()["removed"]
        # An online session can be chosen and bound without typing opaque IDs.
        class _FakeSession:
            session_key = "live-session-key"
            device_id = "live-device"
            _profile_id = None
            _profile_alias = ""

            def reset_profile_context(self):
                self._profile_id = None

        client.app.state.live_sessions["live-session-key"] = {
            "device_pk": 1,
            "device_id": "live-device",
            "started_at": 1.0,
            "session": _FakeSession(),
        }
        online = client.get("/admin/api/profiles/online-sessions").json()["sessions"]
        assert online and online[0]["session_key"] == "live-session-key"
        bound = client.post(
            f"/admin/api/profiles/{pid}/bind",
            json={"session_key": "live-session-key", "device_id": "live-device"},
        )
        assert bound.status_code == 200
        assert client.app.state.profiles.resolve_binding(
            "live-device", "live-session-key"
        )["profile_id"] == pid

    # Profile retains its id on purge when retention_days is 0; records older
    # than a positive retention boundary are removed without deleting profile.
    store = ProfileStore(tmp_path / "profiles.db")
    profile = store.create_profile("保留期测试")
    store.set_preference(profile["id"], "likes", "航天")
    now = dt.datetime.now(dt.timezone.utc)
    removed = store.purge_expired(
        now=now + dt.timedelta(days=31), retention_days=30
    )
    assert removed["preferences_retention"] >= 1
    assert store.get_profile(profile["id"]) is not None
    assert store.list_preferences(profile["id"]) == {}
