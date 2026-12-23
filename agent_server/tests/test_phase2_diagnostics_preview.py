from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.core.diagnostics import TurnDiagnosticsStore
from app.core.settings import Settings
from app.main import create_app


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
    resp = client.post(
        "/admin/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200


def test_diagnostics_store_stats_dedup_and_queue_drop(tmp_path) -> None:
    store = TurnDiagnosticsStore(tmp_path / "diagnostics.db", queue_max=2)
    store.init()

    # Queue overflow drops non-blockingly and counts drops.
    assert store.enqueue({"turn_id": "q-1"}) is True
    assert store.enqueue({"turn_id": "q-2"}) is True
    assert store.enqueue({"turn_id": "q-3"}) is False
    assert store.dropped_count == 1
    store.stop()

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tz = ZoneInfo("Asia/Shanghai")

    # Turn 1: success calculate 620ms
    store.record_sync(
        {
            "turn_id": "1-1",
            "session_id": 1,
            "turn_seq": 1,
            "device_id": "ESP32-C3-01",
            "stage_id": "stage-primary",
            "committed_at": now_iso,
            "route": "tool",
            "tool_name": "calculate",
            "outcome": "success",
            "user_summary": "二加四等于几？",
            "reply_summary": "二加四等于六。",
            "first_audio_ms": 620,
            "spans": [
                {"name": "asr_tail", "start_ms": 0, "end_ms": 180},
                {"name": "routing", "start_ms": 180, "end_ms": 220},
                {"name": "tool", "start_ms": 220, "end_ms": 240},
                {"name": "tts_first_frame", "start_ms": 240, "end_ms": 620},
            ],
            "tool_calls": [
                {"call_id": "c1", "tool_name": "calculate", "status": "success", "duration_ms": 20}
            ],
        }
    )
    # Turn 2: timeout then fallback + second tool success -> timeout MUST be preserved!
    store.record_sync(
        {
            "turn_id": "1-2",
            "session_id": 1,
            "turn_seq": 2,
            "device_id": "ESP32-C3-01",
            "stage_id": "stage-primary",
            "committed_at": now_iso,
            "route": "tool",
            "tool_name": "get_weather",
            "outcome": "fallback",
            "user_summary": "查一下天气",
            "reply_summary": "暂时没查到天气。",
            "first_audio_ms": 980,
            "spans": [
                {"name": "llm", "start_ms": 100, "end_ms": 700},
                {"name": "tts_first_frame", "start_ms": 400, "end_ms": 980},
            ],
            "tool_calls": [
                {"call_id": "w1", "tool_name": "get_weather", "status": "timeout", "duration_ms": 600},
                {"call_id": "d1", "tool_name": "secret_tool", "status": "denied", "duration_ms": 0},
                # Retry of same logical call w1 keeps final timeout status
                {"call_id": "w1", "tool_name": "get_weather", "status": "timeout", "duration_ms": 600},
            ],
        }
    )
    # Turn 3: cancelled turn excluded from first-audio average and tool rate
    store.record_sync(
        {
            "turn_id": "1-3",
            "session_id": 1,
            "turn_seq": 3,
            "device_id": "ESP32-C3-02",
            "stage_id": "stage-general",
            "committed_at": now_iso,
            "route": "chat",
            "outcome": "cancelled",
            "first_audio_ms": 150,
            "tool_calls": [
                {"call_id": "x1", "tool_name": "web_search", "status": "cancelled", "duration_ms": 10}
            ],
        }
    )

    stats = store.stats_since("2020-01-01T00:00:00+00:00", tz=tz)
    assert stats["first_audio_samples"] == 2
    assert stats["avg_first_audio_ms"] == 800
    assert stats["tool_success_count"] == 1
    assert stats["tool_timeout_count"] == 1
    assert stats["tool_failed_count"] == 0
    # Denied and cancelled calls excluded from denominator: 1 / (1 + 1) = 50.0%
    assert stats["tool_success_rate"] == 50.0

    # Empty future window returns None instead of misleading 0
    empty = store.stats_since("2099-01-01T00:00:00+00:00", tz=tz)
    assert empty["avg_first_audio_ms"] is None
    assert empty["tool_success_rate"] is None

    # Detail preserves overlapping spans verbatim
    detail = store.get_turn("1-2")
    assert detail is not None
    assert detail["energy_envelope"] is None
    assert detail["spans"][0]["end_ms"] > detail["spans"][1]["start_ms"]
    assert {c["status"] for c in detail["tool_calls"]} == {"timeout", "denied"}

    # Device filter + cursor pagination
    only_01, _ = store.list_turns(limit=10, device_id="ESP32-C3-01")
    assert len(only_01) == 2
    page1, cursor = store.list_turns(limit=1)
    assert len(page1) == 1 and cursor
    page2, _ = store.list_turns(limit=1, before=cursor)
    assert len(page2) == 1 and page2[0]["turn_id"] != page1[0]["turn_id"]


def test_phase2_turns_and_capability_toggle(tmp_path) -> None:
    # Disabled toggle cleanly hides turns API and sets capabilities.turns=False
    app_off = create_app(make_settings(tmp_path / "off", turn_diagnostics_enabled=False))
    with TestClient(app_off) as client:
        login(client)
        dash = client.get("/admin/api/dashboard").json()
        assert dash["capabilities"]["turns"] is False
        assert dash["quality"] is None
        assert client.get("/admin/api/turns").status_code == 404

    # Enabled toggle exposes turns API and dialogue page
    app_on = create_app(make_settings(tmp_path / "on", turn_diagnostics_enabled=True))
    with TestClient(app_on) as client:
        assert client.get("/admin/dialogue").status_code == 200
        login(client)
        dash = client.get("/admin/api/dashboard").json()
        assert dash["capabilities"]["turns"] is True
        assert dash["capabilities"]["dialogue_preview"] is True
        assert dash["quality"]["avg_first_audio_ms"] is None

        app_on.state.diagnostics.record_sync(
            {
                "turn_id": "demo-42-1",
                "session_id": 42,
                "turn_seq": 1,
                "device_id": "ESP32-C3-01",
                "stage_id": "stage-primary",
                "committed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "route": "tool",
                "tool_name": "calculate",
                "outcome": "success",
                "user_summary": "二加四等于几？",
                "reply_summary": "二加四等于六。",
                "first_audio_ms": 620,
                "spans": [{"name": "asr_tail", "start_ms": 0, "end_ms": 180}],
            }
        )
        listed = client.get("/admin/api/turns?limit=7").json()
        assert listed["count"] == 1
        assert listed["turns"][0]["turn_id"] == "demo-42-1"

        detail = client.get("/admin/api/turns/demo-42-1")
        assert detail.status_code == 200
        assert detail.json()["turn"]["first_audio_ms"] == 620
        assert client.get("/admin/api/turns/missing").status_code == 404


def test_dialogue_preview_isolation_and_permissions(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        app.state.admin.create_user("viewer1", "secret123", role="viewer")
        login(client)

        # 1. Math calculation (zero side effects, zero sessions written)
        calc = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "二加四等于几？", "stage_id": "stage-primary"},
        )
        assert calc.status_code == 200
        body = calc.json()
        assert body["decision"] == "direct_tool"
        assert body["candidates"] == ["calculate"]
        assert "6" in body["simulated"]["message"]
        assert body["side_effects"] == {
            "device_commands_sent": 0,
            "external_calls": 0,
            "sessions_written": 0,
            "settings_modified": 0,
        }
        assert app.state.store.count() == 0

        # 2. Volume command produces plan only
        vol = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "声音小一点"},
        ).json()
        assert vol["intent"] == "device_control"
        assert vol["decision"] == "device_plan"
        assert vol["side_effects"]["device_commands_sent"] == 0

        # 3. Negated command is denied safely
        neg = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "我没说要调音量"},
        ).json()
        assert neg["reason_code"] == "negated_or_denied"
        assert neg["side_effects"]["device_commands_sent"] == 0

        # 4. Weather query produces plan without external call
        wx = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "今天西安天气怎么样"},
        ).json()
        assert wx["candidates"] == ["get_weather"]
        assert wx["arguments"].get("city") == "西安"
        assert wx["side_effects"]["external_calls"] == 0

        # Non-matched weather phrasing stays truthful (does not fake tool hit)
        wx_plain = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "今天西安冷吗？"},
        ).json()
        assert wx_plain["side_effects"]["external_calls"] == 0

        # 5. Disabled tool reports blocked / tool_disabled
        client.post("/admin/api/settings", json={"disabled_tools": ["calculate"]})
        blocked = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "2 + 4"},
        ).json()
        assert blocked["decision"] == "blocked"
        assert blocked["reason_code"] == "tool_disabled"

        # 6. Globally disabled tools reports tools_globally_disabled
        client.post("/admin/api/settings", json={"tools_enabled": False})
        gblocked = client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "2 + 4"},
        ).json()
        assert gblocked["decision"] == "blocked"
        assert gblocked["reason_code"] == "tools_globally_disabled"

        # 7. Rejects non-dry-run and forbidden fields
        assert client.post(
            "/admin/api/dialogue/preview", json={"dry_run": False, "text": "你好"}
        ).status_code == 400
        assert client.post(
            "/admin/api/dialogue/preview",
            json={"dry_run": True, "text": "你好", "device_id": "real-dev"},
        ).status_code == 400

        # 8. Audit entry does NOT store raw user query text
        entries = client.get("/admin/api/audit?action=dialogue_preview").json()["entries"]
        assert len(entries) >= 1
        assert all("二加四等于几" not in (e.get("detail") or "") for e in entries)

        # 9. Viewer is denied
        client.post("/admin/auth/logout")
        login(client, "viewer1", "secret123")
        assert client.post(
            "/admin/api/dialogue/preview", json={"dry_run": True, "text": "你好"}
        ).status_code == 403


def test_dialogue_preview_disabled_flag(tmp_path) -> None:
    app = create_app(make_settings(tmp_path, dialogue_preview_enabled=False))
    with TestClient(app) as client:
        login(client)
        dash = client.get("/admin/api/dashboard").json()
        assert dash["capabilities"]["dialogue_preview"] is False
        assert client.post(
            "/admin/api/dialogue/preview", json={"dry_run": True, "text": "你好"}
        ).status_code == 403
