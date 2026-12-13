from __future__ import annotations

import asyncio
import json

from app.core.devices import DeviceStore
from app.core.prompt_stages import compose_stage_prompt
from app.core.runtime_settings import RuntimeSettingsStore
from app.core.settings import Settings
from app.services.asr import MockASR
from app.services.llm import MockLLM
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import MockTTS


class FakeWebSocket:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_bytes(self, _data: bytes) -> None:
        return None


def make_pipeline(tmp_path):
    settings = Settings()
    runtime = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    pipeline = AgentPipeline(
        settings,
        MockASR(),
        MockLLM(),
        MockTTS(settings.sample_rate),
        runtime=runtime,
        runtime_defaults=runtime.defaults(settings),
    )
    return settings, pipeline


def test_anonymous_agent_config_cannot_change_the_role(tmp_path) -> None:
    settings, pipeline = make_pipeline(tmp_path)
    websocket = FakeWebSocket()
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)

    config = {
        "voice": "sitong",
        "speech_rate": -100,
        "volume": 65,
        "stage_id": "stage-senior",
        # Retired free text: acknowledged but never applied.
        "system_prompt": "你是小艾，一个温柔的中文儿童玩具助手。",
        "llm_model": "deepseek-flash",
        "thinking": False,
    }
    asyncio.run(
        session.on_text(json.dumps({"type": "agent.config", "config": config}))
    )

    assert settings.nls_tts_voice == "sitong"
    assert settings.nls_tts_speed == -100
    assert settings.nls_tts_volume == 65
    # No device identity: the global role stays as the admin selected it.
    assert settings.stage_id == "stage-general"
    assert settings.system_prompt == compose_stage_prompt("stage-general")
    assert settings.system_prompt != config["system_prompt"]
    assert settings.llm_model == "deepseek-flash"
    assert settings.llm_thinking is False
    assert session.history[0]["content"] == compose_stage_prompt("stage-general")

    report = json.loads(websocket.texts[-1])
    assert report["type"] == "agent.config.applied"
    assert report["ignored"] == ["stage_id", "system_prompt"]
    assert "voice" in report["applied"]

    saved = json.loads((tmp_path / "agent_settings.json").read_text(encoding="utf-8"))
    assert saved["stage_id"] == "stage-general"
    assert "system_prompt" not in saved


def test_device_agent_config_selects_a_reviewed_stage(tmp_path) -> None:
    settings, pipeline = make_pipeline(tmp_path)
    devices = DeviceStore(tmp_path / "devices.db")
    devices.init()
    device = devices.create("测试设备", base=settings)
    pipeline.devices = devices

    websocket = FakeWebSocket()
    session = ConnectionSession(
        websocket=websocket, pipeline=pipeline, device=device
    )
    asyncio.run(
        session.on_text(
            json.dumps(
                {
                    "type": "agent.config",
                    "config": {
                        "stage_id": "stage-junior",
                        "system_prompt": "覆盖成旧角色。",
                        "voice": "sitong",
                    },
                }
            )
        )
    )

    assert session.settings.stage_id == "stage-junior"
    assert session.settings.system_prompt == compose_stage_prompt("stage-junior")
    assert "【初中生 · 知心小艾】" in session.history[0]["content"]
    report = json.loads(websocket.texts[-1])
    assert report["stage_id"] == "stage-junior"
    assert report["ignored"] == ["system_prompt"]

    # The shared global settings are untouched.
    assert settings.stage_id == "stage-general"
    assert settings.nls_tts_voice != "sitong"
