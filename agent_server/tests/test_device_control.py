from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from app.core.control_policy import plan_control
from app.agent.device_intent import IntentDecision, detect_device_intent
from app.agent.tools import ToolRegistry
from app.core.devices import DeviceStore
from app.core.protocol import SERVER_CONTROL_FEATURES, parse_hello
from app.core.runtime_settings import RuntimeSettingsStore
from app.core.settings import Settings
from app.services.asr import MockASR
from app.services.device_control import ControlChannel, format_result_reply, validate_result
from app.services.llm import MockLLM
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import MockTTS

ALL_FEATURES = frozenset(SERVER_CONTROL_FEATURES)


class FakeWebSocket:
    def __init__(self) -> None:
        self.texts: list[dict] = []
        self.bytes = 0
        self.closed = False
        self.hook = None

    async def send_text(self, text: str) -> None:
        message = json.loads(text)
        self.texts.append(message)
        if self.hook is not None:
            await self.hook(message)

    async def send_bytes(self, data: bytes) -> None:
        self.bytes += len(data)

    async def close(self) -> None:
        self.closed = True


class FixedASR:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


def make_session(websocket: FakeWebSocket, text: str, *, control: bool = True) -> ConnectionSession:
    settings = Settings()
    settings.send_greeting = False
    settings.voice_stream_reply = False
    settings.voice_trace = False
    pipeline = AgentPipeline(settings, FixedASR(text), MockLLM(), MockTTS(settings.sample_rate))
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)
    if control:
        session.capabilities = frozenset({"turn_v1", "control_v1"})
        session.control_features = ALL_FEATURES
        session.control_revision = 17
        session.control_channel = ControlChannel(
            session.send_text, revision=17, muted=False
        )
    return session


def volume_result(action: str, request_id: str, turn_id: int, percent: int = 50, raw: int = 40, **extra) -> dict:
    data = {"revision": 18, "volume": raw, "percent": percent, "muted": False}
    data.update(extra)
    return {
        "type": "device.command.result",
        "request_id": request_id,
        "turn_id": turn_id,
        "action": action,
        "success": True,
        "code": "ok",
        "data": data,
        "persistence": "pending",
        "elapsed_ms": 12,
    }


def test_hello_control_parse() -> None:
    hello = parse_hello(
        json.dumps(
            {
                "type": "hello",
                "config": {
                    "version": 2,
                    "capabilities": ["turn_v1", "control_v1"],
                    "control": {
                        "features": ["audio", "display", "status", "scene_basic"],
                        "muted": True,
                        "revision": 17,
                        "scene": "night",
                    },
                },
            }
        )
    )
    assert hello.capabilities == ("turn_v1", "control_v1")
    assert hello.control_features == ("audio", "display", "status", "scene_basic")
    assert hello.control_muted is True
    assert hello.control_revision == 17
    assert hello.control_scene == "night"


def test_policy_requires_capability_and_validates() -> None:
    decision = detect_device_intent("音量调到百分之五十")
    plan, failure = plan_control(decision, ALL_FEATURES, revision=1)
    assert failure is None and plan is not None
    assert plan.action == "set_volume"
    assert plan.params == {"percent": 50}
    assert plan.scope == "preference" and plan.persist is True
    _, failure = plan_control(decision, frozenset({"display"}))
    assert failure is not None and failure.code == "unsupported"

    decision = detect_device_intent("先静音")
    plan, failure = plan_control(decision, ALL_FEATURES, revision=1)
    assert failure is None and plan.scope == "boot" and plan.persist is False

    decision = detect_device_intent("暂时小声一点")
    plan, failure = plan_control(decision, ALL_FEATURES, revision=1)
    assert failure is None and plan.scope == "session" and plan.persist is False

    decision = IntentDecision(decision="execute", action="set_volume", params={"percent": 101})
    _, failure = plan_control(decision, ALL_FEATURES, revision=1)
    assert failure is not None and failure.code == "invalid_params"

    decision = detect_device_intent("记住现在的音量")
    _, failure = plan_control(decision, ALL_FEATURES, revision=0)
    assert failure is not None and failure.code == "revision_unavailable"
    plan, failure = plan_control(decision, ALL_FEATURES, revision=17)
    assert failure is None and plan.if_revision == 17 and plan.timeout_s == 2.5


def test_validate_result_rejects_bad_shapes() -> None:
    good = volume_result("set_volume", "c_1", 3)
    assert validate_result(good, 3, "set_volume") is not None
    assert validate_result({**good, "turn_id": 4}, 3, "set_volume") is None
    assert validate_result({**good, "action": "adjust_volume"}, 3, "set_volume") is None
    assert validate_result({**good, "data": {"revision": 18, "volume": 40, "muted": False}}, 3, "set_volume") is None
    bool_value = {**good, "data": {**good["data"], "volume": True}}
    assert validate_result(bool_value, 3, "set_volume") is None


def test_format_replies() -> None:
    text, notice, nxt = format_result_reply(
        "set_volume", validate_result(volume_result("set_volume", "c_1", 3), 3, "set_volume")
    )
    assert text == "音量已调到百分之50。" and notice == "" and nxt == "listen"
    muted = volume_result(
        "set_volume", "c_2", 3, percent=0, raw=0, muted=True, resume_percent=40
    )
    result = validate_result(muted, 3, "set_volume")
    text, notice, _ = format_result_reply("set_volume", result)
    assert text == "" and "恢复后 40%" in notice
    # Timeout is unknown, never a fake success.
    text, _, _ = format_result_reply(
        "adjust_volume", {"success": False, "code": "timeout", "data": {}, "persistence": "none"}
    )
    assert "没有收到设备确认" in text


def test_pipeline_control_turn_sets_volume_and_continues() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "音量调到百分之五十")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = volume_result(
                message["action"], message["request_id"], message["turn_id"], 50, 40
            )
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
        assert len(commands) == 1
        command = commands[0]
        assert command["action"] == "set_volume"
        assert command["params"] == {"percent": 50}
        assert command["persist"] is True and command["scope"] == "preference"
        assert command["turn_id"] == 1 and command["request_id"].startswith("c_")
        types = [m["type"] for m in websocket.texts]
        assert "response.audio.done" in types
        assert not any(t == "control.complete" for t in types)
        assert any(m.get("type") == "reply_text" and "百分之50" in m.get("text", "") for m in websocket.texts)
        assert session.control_revision == 18
        assert session._last_control_target == "volume"
        await session.cancel_tasks()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("text", "expression", "expected"),
    [
        ("2+4", "2+4", 6),
        ("小艾，帮我算一下二加四是多少？", "2+4", 6),
        ("四十七加十三", "47+13", 60),
        ("６ 加 ８ 等于几？", "6+8", 14),
        ("一加二再加三", "1+2+3", 6),
        ("2.5＋4.5", "2.5+4.5", 7),
        ("八减三得多少", "8-3", 5),
        ("8-4", "8-4", 4),
    ],
)
def test_pipeline_arithmetic_reaches_calculator_without_control(text, expression, expected) -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, text)
    tools = ToolRegistry(session.pipeline.settings)
    session.pipeline.tools = tools

    async def run() -> None:
        try:
            with patch.object(session.pipeline.llm, "chat", return_value=str(expected)) as chat:
                await session.process_utterance(b"\x00\x00" * 16000)
            assert not any(m["type"] == "agent.command" for m in websocket.texts)
            chat.assert_awaited_once()
            system = chat.await_args.args[0][0]["content"]
            assert "calculate" in system
            result = next(line for line in system.splitlines() if line.startswith('{"expression"'))
            assert json.loads(result) == {"expression": expression, "result": expected}
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_battery_status_policy_result_and_reply() -> None:
    decision = detect_device_intent("还剩多少电")
    plan, failure = plan_control(decision, ALL_FEATURES, revision=17)
    assert failure is None and plan is not None
    assert plan.action == "get_status" and plan.params == {"section": "battery"}
    _, failure = plan_control(decision, frozenset({"status"}), revision=17)
    assert failure is not None and failure.code == "unsupported"
    assert "读不到电量" in failure.reply

    battery = {
        "type": "device.command.result",
        "request_id": "c_bat",
        "turn_id": 3,
        "action": "get_status",
        "success": True,
        "code": "ok",
        "data": {"section": "battery", "percent": 85, "revision": 18},
        "persistence": "none",
        "elapsed_ms": 4,
    }
    validated = validate_result(battery, 3, "get_status")
    assert validated is not None
    text, notice, nxt = format_result_reply("get_status", validated)
    assert "百分之85" in text and notice == "" and nxt == "listen"
    bad = {**battery, "data": {**battery["data"], "percent": 101}}
    assert validate_result(bad, 3, "get_status") is None
    missing = {**battery, "data": {"section": "battery", "revision": 18}}
    assert validate_result(missing, 3, "get_status") is None

    unavailable = {
        "success": False,
        "code": "unsupported",
        "data": {"section": "battery", "revision": 18},
        "persistence": "none",
    }
    text, _, _ = format_result_reply("get_status", unavailable)
    assert "读不到设备电量" in text


def test_pipeline_battery_query_speaks_percentage() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "还剩多少电")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": message["action"],
                "success": True,
                "code": "ok",
                "data": {"section": "battery", "percent": 83, "revision": 18},
                "persistence": "none",
                "elapsed_ms": 5,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
        assert len(commands) == 1
        assert commands[0]["action"] == "get_status"
        assert commands[0]["params"] == {"section": "battery"}
        replies = [
            m.get("text", "")
            for m in websocket.texts
            if m.get("type") in {"reply_text", "response.text.delta"}
        ]
        assert any("百分之83" in text for text in replies)
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_muted_control_completes_without_audio() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "先静音")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = volume_result(
                message["action"],
                message["request_id"],
                message["turn_id"],
                percent=0,
                raw=0,
                muted=True,
                resume_percent=75,
            )
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        types = [m["type"] for m in websocket.texts]
        assert "control.complete" in types
        assert "response.audio.done" not in types
        assert websocket.bytes == 0
        complete = [m for m in websocket.texts if m["type"] == "control.complete"][-1]
        assert complete["notice"] == "已静音" and complete["next"] == "listen"
        assert session.control_muted is True
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_legacy_device_reports_unsupported() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "声音大一点", control=False)

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
        assert commands == []
        replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert replies and "暂时不能" in replies[0]
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_timeout_does_not_claim_success() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "声音大一点")
    # Shorten timeout so the test does not wait 1.5 s.
    import app.core.control_policy as policy

    original = policy.plan_control

    def fast_plan(*args, **kwargs):
        plan, failure = original(*args, **kwargs)
        if plan is not None:
            plan.timeout_s = 0.05
        return plan, failure

    policy.plan_control = fast_plan
    import app.services.pipeline as pipeline_module

    pipeline_module.plan_control = fast_plan

    async def run() -> None:
        try:
            await session.process_utterance(b"\x00\x00" * 16000)
            replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
            assert replies and "没有收到设备确认" in replies[0]
            # No automatic retry of the write command.
            commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
            assert len(commands) == 1
            await session.cancel_tasks()
        finally:
            policy.plan_control = original
            pipeline_module.plan_control = original

    asyncio.run(run())


def test_pipeline_show_page_completes_with_home() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "显示设备信息")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": message["action"],
                "success": True,
                "code": "scheduled",
                "data": {"revision": 17, "page": "device"},
                "persistence": "none",
                "elapsed_ms": 4,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
        assert len(commands) == 1 and commands[0]["action"] == "show_page"
        complete = [m for m in websocket.texts if m.get("type") == "control.complete"]
        assert len(complete) == 1
        assert complete[0]["next"] == "home"
        assert complete[0]["request_id"] == commands[0]["request_id"]
        assert "response.audio.done" not in [m["type"] for m in websocket.texts]
        assert session._ending is True
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_sleep_scene_schedules_then_ends() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "我要睡觉了")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": message["action"],
                "success": True,
                "code": "scheduled",
                "data": {"revision": 18, "scene": "sleep"},
                "persistence": "none",
                "elapsed_ms": 3,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        assert session._current_scene == "sleep"
        complete = [m for m in websocket.texts if m.get("type") == "control.complete"][-1]
        assert complete["notice"] == "晚安" and complete["next"] == "home"
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_server_speech_rate_and_voice_override(tmp_path) -> None:
    devices = DeviceStore(tmp_path / "devices.db")
    devices.init()
    settings = Settings()
    settings.send_greeting = False
    settings.voice_stream_reply = False
    settings.voice_trace = False
    runtime = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    pipeline = AgentPipeline(
        settings,
        FixedASR("说慢点"),
        MockLLM(),
        MockTTS(settings.sample_rate),
        devices=devices,
        runtime=runtime,
        runtime_defaults=runtime.defaults(settings),
    )
    device = devices.create("测试机", device_id="test-box")
    websocket = FakeWebSocket()
    session = ConnectionSession(websocket=websocket, pipeline=pipeline, device=device)

    async def run_turn(text: str) -> None:
        session.pipeline.asr.text = text
        websocket.texts.clear()
        await session.process_utterance(b"\x00\x00" * 16000)

    async def run() -> None:
        await run_turn("说慢点")
        row = devices.get(int(device["id"]))
        assert row is not None and row["config"]["speech_rate"] == -50
        assert session.settings.nls_tts_speed == -50
        replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert replies and "慢" in replies[0]
        # Same connection "再快一点" inherits speech rate for 15 seconds.
        await run_turn("再快一点")
        row = devices.get(int(device["id"]))
        assert row is not None and row["config"]["speech_rate"] == 0
        await run_turn("换成思琪")
        row = devices.get(int(device["id"]))
        assert row is not None and row["config"]["voice"] == "siqi"
        await run_turn("换成知小白")
        row = devices.get(int(device["id"]))
        assert row is not None and row["config"]["voice"] == "zhixiaobai"
        await run_turn("恢复默认语速")
        row = devices.get(int(device["id"]))
        assert row is not None and "speech_rate" not in row["config"]
        assert row["config"]["voice"] == "zhixiaobai"
        await run_turn("恢复默认音色")
        row = devices.get(int(device["id"]))
        assert row is not None and "voice" not in row["config"]
        await session.cancel_tasks()

    asyncio.run(run())


class FakeWeather:
    def __init__(self, result=None, error=None) -> None:
        self.result = result
        self.error = error
        self.cities: list[str] = []

    async def get_weather(self, city: str, days: int = 1):
        self.cities.append(city)
        if self.error is not None:
            raise self.error
        return self.result or {
            "city": city,
            "observed_at": "2026-12-15T14:30+08:00",
            "current": {"weather": "晴", "temperature_c": 12},
        }


def _page_hook(websocket: FakeWebSocket, session: ConnectionSession, action: str, code: str, data: dict):
    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": message["action"],
                "success": True,
                "code": code,
                "data": {"revision": 18, **data},
                "persistence": "none",
                "elapsed_ms": 3,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook


def test_pipeline_weather_page_fetches_and_schedules_home() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "显示西安天气")
    session.pipeline.weather = FakeWeather()
    _page_hook(websocket, session, "show_page", "scheduled", {"page": "weather"})

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        commands = [m for m in websocket.texts if m.get("type") == "agent.command"]
        assert len(commands) == 1
        assert commands[0]["action"] == "show_page"
        params = commands[0]["params"]
        assert params["page"] == "weather"
        assert params["city"] == "西安"
        assert params["temp"] == 12 and params["text"] == "晴" and params["updated"] == "14:30"
        complete = [m for m in websocket.texts if m.get("type") == "control.complete"][-1]
        assert complete["next"] == "home"
        assert session.pipeline.weather.cities == ["西安"]
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_weather_page_failure_does_not_fake_data() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "显示天气")
    session.pipeline.weather = FakeWeather(error=RuntimeError("offline"))

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        assert not [m for m in websocket.texts if m.get("type") == "agent.command"]
        replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert replies and "暂时拿不到天气数据" in replies[0]
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_calendar_page_schedules() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "显示今天日期")
    _page_hook(websocket, session, "show_page", "scheduled", {"page": "calendar"})

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        command = [m for m in websocket.texts if m["type"] == "agent.command"][0]
        assert command["params"]["page"] == "calendar"
        complete = [m for m in websocket.texts if m.get("type") == "control.complete"][-1]
        assert complete["next"] == "home"
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_led_action_reply_and_feature_gate() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "开灯")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": "set_led",
                "success": True,
                "code": "ok",
                "data": {
                    "revision": 18,
                    "led_on": True,
                    "led_mode": "solid",
                    "led_brightness": 50,
                    "led_color": "white",
                },
                "persistence": "none",
                "elapsed_ms": 3,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        command = [m for m in websocket.texts if m["type"] == "agent.command"][0]
        assert command["action"] == "set_led"
        assert command["params"] == {"mode": "solid"}
        replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert replies and replies[0] == "灯已打开。"
        await session.cancel_tasks()

    asyncio.run(run())

    websocket2 = FakeWebSocket()
    session2 = make_session(websocket2, "开灯", control=False)

    async def run2() -> None:
        await session2.process_utterance(b"\x00\x00" * 16000)
        assert not [m for m in websocket2.texts if m.get("type") == "agent.command"]
        replies = [m.get("text", "") for m in websocket2.texts if m.get("type") == "reply_text"]
        assert replies and "暂时不能控制彩灯" in replies[0]
        await session2.cancel_tasks()

    asyncio.run(run2())


def test_pipeline_story_scene_applies_temporary_speech_rate() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "开启故事模式")
    session.settings.nls_tts_speed = 0

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            name = message["params"].get("name")
            reply = {
                "type": "device.command.result",
                "request_id": message["request_id"],
                "turn_id": message["turn_id"],
                "action": "set_scene",
                "success": True,
                "code": "scheduled" if name == "sleep" else "ok",
                "data": {"revision": 18, "scene": name},
                "persistence": "none",
                "elapsed_ms": 3,
            }
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        assert session._current_scene == "story"
        assert session._scene_rate_delta == -50
        assert session.refresh_settings().nls_tts_speed == -50
        assert session.pipeline.settings.nls_tts_speed == 0
        # Exit restores the inherited/device rate.
        websocket.texts.clear()
        session.pipeline.asr.text = "退出故事模式"
        await session.process_utterance(b"\x00\x00" * 16000)
        assert session._current_scene == "normal"
        assert session._scene_rate_delta == 0
        assert session.refresh_settings().nls_tts_speed == 0
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_repeat_last_reply_does_not_call_model_again() -> None:
    class CountingLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, _messages, settings=None) -> str:
            self.calls += 1
            return "这是刚才的回答。"

        async def aclose(self) -> None:
            return None

    llm = CountingLLM()
    settings = Settings()
    settings.send_greeting = False
    settings.voice_stream_reply = False
    settings.voice_trace = False
    pipeline = AgentPipeline(settings, FixedASR("你好"), llm, MockTTS(settings.sample_rate))
    websocket = FakeWebSocket()
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        assert llm.calls == 1
        first = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert first and first[0] == "这是刚才的回答。"
        websocket.texts.clear()
        pipeline.asr.text = "刚才没有听清，再说一遍"
        await session.process_utterance(b"\x00\x00" * 16000)
        assert llm.calls == 1
        second = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert second and second[0] == "这是刚才的回答。"
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_cancel_while_waiting_for_device_result() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "声音大一点")

    async def run() -> None:
        task = asyncio.create_task(session.process_utterance(b"\x00\x00" * 16000))
        for _ in range(200):
            if any(m.get("type") == "agent.command" for m in websocket.texts):
                break
            await asyncio.sleep(0.01)
        assert any(m.get("type") == "agent.command" for m in websocket.texts)
        await session.barge_in()
        await asyncio.wait_for(task, timeout=1.0)
        assert not any(
            m.get("type") in {"reply_text", "response.audio.done", "control.complete"}
            for m in websocket.texts
        )
        assert not session.control_channel.pending
        await session.cancel_tasks()

    asyncio.run(run())


def test_pipeline_save_preferences_uses_revision_and_reports_saved() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket, "记住现在的音量")

    async def hook(message: dict) -> None:
        if message.get("type") == "agent.command":
            reply = volume_result(
                message["action"],
                message["request_id"],
                message["turn_id"],
                55,
                44,
                section="audio",
            )
            reply["persistence"] = "saved"
            await session.on_text(json.dumps(reply, ensure_ascii=False))

    websocket.hook = hook

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        command = [m for m in websocket.texts if m["type"] == "agent.command"][0]
        assert command["action"] == "save_preferences"
        assert command["if_revision"] == 17
        replies = [m.get("text", "") for m in websocket.texts if m.get("type") == "reply_text"]
        assert replies and "已记住" in replies[0]
        await session.cancel_tasks()

    asyncio.run(run())


@pytest.mark.parametrize("reason,forced,stall", [
    ("interrupted", False, 2000), ("max_duration", True, 0),
])
def test_review_truncated_voice_cannot_execute_control(reason, forced, stall):
    from app.services.voice.turn_manager import TurnState

    async def run():
        websocket = FakeWebSocket()
        session = make_session(websocket, "音量调到百分之五十")
        async def hook(message):
            if message.get("type") == "agent.command":
                raise AssertionError("truncated utterance executed a hardware command")
        websocket.hook = hook
        turn = TurnState(id=1, reason=reason, forced=forced, stall_ms=stall)
        await session.process_utterance(bytes(32000), turn=turn)
        assert not any(m.get("type") == "agent.command" for m in websocket.texts)
        assert any("重新说一次" in m.get("text", "") for m in websocket.texts)
        await session.cancel_tasks()

    asyncio.run(run())
