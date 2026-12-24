"""D02/D03: isolated multi-turn preview, opaque diagnostic call IDs and actual time spans."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from fastapi.testclient import TestClient

from app.agent.safety import assess_utterance
from app.agent.tools import ToolRegistry
from app.core.diagnostics import TurnDiagnosticsStore
from app.core.settings import Settings
from app.main import create_app
from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.voice.turn_manager import TurnState


def make_settings(tmp_path, **overrides) -> Settings:
    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_token = ""
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def login(client: TestClient, username: str = "admin", password: str = "secret123") -> None:
    response = client.post(
        "/admin/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200


def test_preview_sequence_two_turns_fresh_batches_and_person_switch(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        login(client)
        settings_before = app.state.settings.disabled_tools, app.state.settings.stage_id
        response = client.post(
            "/admin/api/dialogue/preview-sequence",
            json={
                "dry_run": True,
                "stage_id": "stage-primary",
                "fixture": "standard",
                "turns": [{"text": "二加四等于几"}, {"text": "再加四"}],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] and body["dry_run"] and body["isolated"]
        assert body["fixture"] == "standard" and len(body["turns"]) == 2
        first, second = body["turns"]
        assert first["decision"] == "direct_tool" and first["reason_code"] == "calculate"
        assert first["arguments"] == {"expression": "2+4"}
        assert "6" in first["simulated"]["message"]
        assert first["tool_calls_count"] == 1
        assert second["arguments"] == {"expression": "6+4"}
        assert "10" in second["simulated"]["message"]
        assert second["calc_before"] == {"value": 6, "unit": ""}
        assert second["calc_after"] == {"value": 10, "unit": ""}
        assert second["simulated"]["status"] == "simulated"
        assert body["side_effects"] == {
            "device_commands_sent": 0,
            "external_calls": 0,
            "sessions_written": 0,
            "settings_modified": 0,
        }
        assert app.state.store.count() == 0
        assert (app.state.settings.disabled_tools, app.state.settings.stage_id) == settings_before

        # A new batch cannot inherit the previous batch's calculator memory.
        fresh = client.post(
            "/admin/api/dialogue/preview-sequence",
            json={
                "dry_run": True,
                "fixture": "standard",
                "turns": [{"text": "再加四"}],
            },
        ).json()
        assert "10" not in fresh["turns"][0]["simulated"]["message"]
        assert fresh["turns"][0].get("calc_before") is None

        # Person switch clears the in-memory calculator state inside a batch.
        switched = client.post(
            "/admin/api/dialogue/preview-sequence",
            json={
                "dry_run": True,
                "turns": [
                    {"text": "二加四等于几"},
                    {"text": "换个人使用"},
                    {"text": "再加四"},
                ],
            },
        ).json()
        assert "6" in switched["turns"][0]["simulated"]["message"]
        assert switched["turns"][1]["decision"] == "blocked"
        assert switched["turns"][2].get("calc_before") is None
        assert "10" not in switched["turns"][2]["simulated"]["message"]

        # Raw user text is not copied into the audit log; only counts/decisions are saved.
        entries = client.get("/admin/api/audit?action=dialogue_preview").json()["entries"]
        assert entries
        assert all("二加四等于几" not in str(entry.get("detail") or "") for entry in entries)
        assert app.state.store.count() == 0


def test_preview_sequence_tool_filter_and_device_timeout_are_visible(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        login(client)
        disabled = client.post(
            "/admin/api/dialogue/preview-sequence",
            json={
                "dry_run": True,
                "fixture": "life_disabled",
                "turns": [{"text": "今天西安下雨吗，穿什么衣服"}],
            },
        )
        assert disabled.status_code == 200
        turn = disabled.json()["turns"][0]
        assert "get_life_index" in turn["candidates"]
        assert "get_life_index" not in turn["effective_tools"]
        assert {"tool": "get_life_index", "reason": "tool_disabled"} in turn["rejected_reasons"]
        assert "预报气温" in turn["simulated"]["message"]
        assert "厚外套" not in turn["simulated"]["message"]

        timeout = client.post(
            "/admin/api/dialogue/preview-sequence",
            json={
                "dry_run": True,
                "fixture": "device_timeout",
                "turns": [{"text": "声音小一点"}],
            },
        )
        assert timeout.status_code == 200
        body = timeout.json()
        timeout_turn = body["turns"][0]
        assert timeout_turn["decision"] == "device_plan"
        assert timeout_turn["device_commit"] == {
            "simulated_commands": 1,
            "ack_status": "unconfirmed",
        }
        assert "没有收到设备确认" in timeout_turn["simulated"]["message"]
        assert body["summary"]["device_timeout_turns"] == [1]
        assert body["side_effects"]["device_commands_sent"] == 0
        assert app.state.store.count() == 0


def test_preview_sequence_validation_permissions_and_flag(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        app.state.admin.create_user("viewer1", "secret123", role="viewer")
        login(client)
        base = {"dry_run": True, "turns": [{"text": "你好"}]}
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={**base, "dry_run": False},
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={**base, "device_id": "real-device"},
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={**base, "fixture": "not-a-fixture"},
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={"dry_run": True, "turns": []},
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={"dry_run": True, "turns": [{"text": "x" * 201}]},
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview-sequence",
            json={"dry_run": True, "turns": [{"text": "你好"} for _ in range(13)]},
        ).status_code == 400
        client.post("/admin/auth/logout")
        login(client, "viewer1", "secret123")
        role_denied = client.post("/admin/api/dialogue/preview-sequence", json=base)
        assert role_denied.status_code == 403

    off_app = create_app(make_settings(tmp_path / "off", dialogue_preview_enabled=False))
    with TestClient(off_app) as client:
        login(client)
        assert client.post(
            "/admin/api/dialogue/preview-sequence", json=base
        ).status_code == 403
        assert client.get("/admin/api/dashboard").json()["capabilities"]["dialogue_preview"] is False


class _SearchStub:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query: str, count: int = 3) -> dict:
        self.queries.append(query)
        await asyncio.sleep(0.04)
        return {"query": "truncated", "results": []}

    async def aclose(self) -> None:
        return None


class _LLM:
    async def chat(self, messages, **_kwargs) -> str:
        return "好的。"

    async def chat_with_tools(self, messages, tool_runner=None, **_kwargs) -> LLMAnswer:
        return LLMAnswer(text="好的。")

    async def aclose(self) -> None:
        return None


class _ASR:
    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return "随便聊聊"

    async def aclose(self) -> None:
        return None


class _TTS:
    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class _WS:
    async def send_text(self, _text: str) -> None:
        return None

    async def send_bytes(self, _data: bytes) -> None:
        return None

    async def close(self) -> None:
        return None


class _VoiceTrace:
    first_content_at = 0.0
    tts_request_at = 0.0
    first_block_at = 0.0
    prefetch_at = 0.0


def test_d03_opaque_call_ids_actual_overlapping_spans_and_legacy_schema(tmp_path) -> None:
    async def run() -> None:
        settings = Settings(
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            web_search_api_key="test-key",
            tts_prebuffer_ms=20,
            tts_buffer_low_ms=0,
            tts_burst_ms=20,
            tts_send_tick_ms=1,
        )
        stub = _SearchStub()
        tools = ToolRegistry(settings, weather=object(), search=stub)
        diagnostics = TurnDiagnosticsStore(tmp_path / "diagnostics.db")
        diagnostics.init()
        diagnostics.start()
        ws = _WS()
        pipeline = AgentPipeline(
            settings,
            _ASR(),
            _LLM(),
            _TTS(),
            tools=tools,
            diagnostics=diagnostics,
        )
        session = ConnectionSession(websocket=ws, pipeline=pipeline)
        session._session_row = 7
        turn = TurnState(id=1, owner_key=session.session_key, committed_at=time.monotonic())
        session._turns[1] = turn
        now = time.monotonic()
        turn.asr_at = now
        turn.llm_at = now
        turn.tool_deadline_at = now + 3.0
        turn.pending_user_text = "查两条长资料"
        turn.pending_assistant_text = "查完了。"
        longest_common = "A" * 180
        first_query = longest_common + "-one"
        second_query = longest_common + "-two"
        try:
            first, second = await asyncio.gather(
                session._run_turn_tool(
                    turn,
                    tools,
                    "web_search",
                    {"query": first_query},
                    assessment=assess_utterance("查两条长资料"),
                    transcript="查两条长资料",
                    settings=settings,
                    allowed_names={"web_search"},
                ),
                session._run_turn_tool(
                    turn,
                    tools,
                    "web_search",
                    {"query": second_query},
                    assessment=assess_utterance("查两条长资料"),
                    transcript="查两条长资料",
                    settings=settings,
                    allowed_names={"web_search"},
                ),
            )
            assert first[1] is True and second[1] is True
            # Retrying the first logical query is a cache hit, not another call.
            retry = await session._run_turn_tool(
                turn,
                tools,
                "web_search",
                {"query": first_query},
                assessment=assess_utterance("查两条长资料"),
                transcript="查两条长资料",
                settings=settings,
                allowed_names={"web_search"},
            )
            assert retry[0] == first[0] and retry[1] is True
            assert len(stub.queries) == 2
            records = turn.tool_calls
            assert len(records) == 2
            assert [record["call_id"] for record in records] == ["call-1", "call-2"]
            assert all("A" not in record["call_id"] for record in records)
            assert all(record["argument_keys"] == ["query"] for record in records)
            assert records[0]["arguments_digest"] != records[1]["arguments_digest"]
            first_start, first_end = records[0]["started_at"], records[0]["ended_at"]
            second_start, second_end = records[1]["started_at"], records[1]["ended_at"]
            assert first_start < second_end and second_start < first_end
            assert turn.dedup_hits >= 1
            session._enqueue_turn_diagnostic(turn, _VoiceTrace(), settings)
        finally:
            diagnostics.stop()
            await tools.aclose()

        detail = diagnostics.get_turn("7-1")
        assert detail is not None
        calls = detail["tool_calls"]
        assert [call["call_id"] for call in calls] == ["call-1", "call-2"]
        assert all(call["status"] == "success" for call in calls)
        assert all(call["argument_keys"] == ["query"] for call in calls)
        assert calls[0]["arguments_digest"] and calls[0]["arguments_digest"] != calls[1]["arguments_digest"]
        assert calls[0]["start_ms"] is not None and calls[0]["end_ms"] is not None
        assert calls[0]["start_ms"] < calls[1]["end_ms"]
        assert calls[1]["start_ms"] < calls[0]["end_ms"]
        serialized = json.dumps(detail, ensure_ascii=False)
        assert longest_common not in serialized
        tool_spans = {
            span["name"]: span
            for span in detail["spans"]
            if str(span["name"]).startswith("tool:")
        }
        assert set(tool_spans) == {"tool:call-1", "tool:call-2"}
        a = tool_spans["tool:call-1"]
        b = tool_spans["tool:call-2"]
        assert a["start_ms"] < b["end_ms"] and b["start_ms"] < a["end_ms"]

    asyncio.run(run())

    # Legacy database without the Phase-1 columns remains readable after init().
    legacy_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(legacy_path)
    connection.executescript(
        """
        CREATE TABLE turn_traces (
            turn_id TEXT PRIMARY KEY, session_id INTEGER, turn_seq INTEGER NOT NULL DEFAULT 0,
            device_id TEXT NOT NULL DEFAULT '', stage_id TEXT NOT NULL DEFAULT '',
            committed_at TEXT NOT NULL, route TEXT NOT NULL DEFAULT 'chat',
            route_reason TEXT NOT NULL DEFAULT '', tool_name TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT 'success', user_summary TEXT NOT NULL DEFAULT '',
            reply_summary TEXT NOT NULL DEFAULT '', first_audio_ms INTEGER,
            spans_json TEXT NOT NULL DEFAULT '[]', device_commands_sent INTEGER NOT NULL DEFAULT 0,
            device_ack_status TEXT NOT NULL DEFAULT '', error_kind TEXT NOT NULL DEFAULT '',
            energy_envelope_json TEXT
        );
        CREATE TABLE turn_tool_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL, call_id TEXT NOT NULL,
            tool_name TEXT NOT NULL, status TEXT NOT NULL, duration_ms INTEGER,
            committed_at TEXT NOT NULL, UNIQUE(turn_id, call_id)
        );
        INSERT INTO turn_traces (turn_id, committed_at, route, tool_name, outcome)
        VALUES ('legacy-1', '2026-12-22T00:00:00+00:00', 'tool', 'calculate', 'success');
        INSERT INTO turn_tool_calls (turn_id, call_id, tool_name, status, duration_ms, committed_at)
        VALUES ('legacy-1', 'old-key', 'calculate', 'success', 12, '2026-12-22T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()
    migrated = TurnDiagnosticsStore(legacy_path)
    migrated.init()
    old = migrated.get_turn("legacy-1")
    assert old is not None
    call = old["tool_calls"][0]
    assert call["call_id"] == "old-key" and call["status"] == "success"
    assert call["arguments_digest"] == "" and call["argument_keys"] == []
    assert call["start_ms"] is None and call["end_ms"] is None
