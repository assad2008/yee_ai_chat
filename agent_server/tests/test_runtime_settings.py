from __future__ import annotations

import json

import pytest

from app.services.llm import _request_body
from app.core.runtime_settings import (
    RuntimeSettingsError,
    RuntimeSettingsStore,
    infer_llm_provider,
)
from app.core.settings import Settings


def test_runtime_settings_roundtrip(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    defaults = store.defaults(settings)

    updated = store.update(
        settings,
        {"voice": "aixia", "speech_rate": -100, "thinking": False},
    )
    assert updated["voice"] == "aixia"
    assert updated["speech_rate"] == -100
    assert (tmp_path / "agent_settings.json").exists()

    reloaded = Settings()
    store.load(reloaded)
    assert reloaded.nls_tts_voice == "aixia"
    assert reloaded.nls_tts_speed == -100
    assert reloaded.llm_thinking is False

    reset = store.update(settings, {"reset": True}, defaults=defaults)
    assert reset == defaults
    assert settings.nls_tts_voice == defaults["voice"]


def test_runtime_settings_validation(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"voice": "not-a-voice"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"speech_rate": 501})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"volume": -1})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"system_prompt": ""})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"llm_model": "bad model"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"idle_timeout_s": 601})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"max_history": 0})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"timezone": "Mars/Olympus"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"llm_temperature": 2.1})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"llm_base_url": "ftp://example.com/v1"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"llm_provider": "unknown"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"nls_region": "BAD REGION"})


def test_runtime_settings_llm_nls_and_tools(tmp_path) -> None:
    settings = Settings()
    settings.aliyun_access_key_id = "LTAI1234567890"
    settings.aliyun_access_key_secret = "secret-value"
    settings.nls_app_key = "appkey-123456"
    settings.llm_api_key = "env-llm-key"
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")

    updated = store.update(
        settings,
        {
            "llm_base_url": "https://api.deepseek.com/chat/completions",
            "llm_model": "deepseek-flash",
            "llm_temperature": 0.9,
            "llm_api_key": "",
            "disabled_tools": ["get_weather", "web_search"],
            "aliyun_access_key_id": "LTAI-new-123456",
            "aliyun_access_key_secret": "",
            "nls_app_key": "",
            "nls_region": "cn-beijing",
            "nls_tts_pitch": 50,
        },
    )
    assert updated["llm_provider"] == "deepseek"
    assert updated["llm_base_url"] == "https://api.deepseek.com/chat/completions"
    assert updated["llm_temperature"] == 0.9
    assert updated["disabled_tools"] == ["get_weather", "web_search"]
    assert updated["nls_tts_pitch"] == 50

    # Blank/masked credential fields keep the current secret.
    assert settings.aliyun_access_key_id == "LTAI-new-123456"
    assert settings.aliyun_access_key_secret == "secret-value"
    assert settings.nls_app_key == "appkey-123456"
    assert settings.llm_api_key == "env-llm-key"

    # Changing the region updates the derived NLS endpoints.
    assert settings.nls_token_domain == "nls-meta.cn-beijing.aliyuncs.com"
    assert settings.nls_token_version == "2019-02-28"
    assert "cn-beijing" in settings.nls_asr_url
    assert "cn-beijing" in settings.nls_tts_url

    public = store.public_snapshot(settings)
    assert public["aliyun_access_key_secret"] == ""
    assert public["aliyun_access_key_secret_set"] is True
    assert public["aliyun_access_key_id_set"] is True
    assert public["aliyun_access_key_id"] == "LTAI...3456"
    assert public["llm_api_key"] == ""
    assert public["llm_api_key_set"] is True
    assert public["disabled_tools"] == ["get_weather", "web_search"]


def test_infer_llm_provider() -> None:
    assert infer_llm_provider("https://api.deepseek.com/chat/completions", "x") == "deepseek"
    assert infer_llm_provider("https://proxy.example/v1", "deepseek-chat") == "deepseek"
    assert infer_llm_provider(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen-plus"
    ) == "dashscope"
    assert infer_llm_provider("http://127.0.0.1:11434/v1/chat/completions", "qwen") == "ollama"
    assert infer_llm_provider("https://api.openai.com/v1/chat/completions", "gpt-4o") == "openai"


def test_runtime_settings_conversation_fields(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    updated = store.update(
        settings,
        {
            "greeting_text": "你好呀",
            "idle_timeout_s": 0,
            "max_history": 6,
            "tools_enabled": False,
            "default_city": "北京",
            "timezone": "Asia/Tokyo",
        },
    )
    assert updated["greeting_text"] == "你好呀"
    assert updated["idle_timeout_s"] == 0
    assert updated["max_history"] == 6
    assert updated["tools_enabled"] is False
    assert updated["default_city"] == "北京"
    assert updated["timezone"] == "Asia/Tokyo"
    assert settings.greeting_text == "你好呀"
    assert settings.idle_timeout_s == 0
    assert settings.tools_enabled is False

    reloaded = Settings()
    store.load(reloaded)
    assert reloaded.greeting_text == "你好呀"
    assert reloaded.timezone == "Asia/Tokyo"
    assert reloaded.default_city == "北京"


def test_env_secrets_not_copied_unless_explicit(tmp_path) -> None:
    settings = Settings()
    settings.aliyun_access_key_id = "env-access-id"
    settings.aliyun_access_key_secret = "env-secret"
    settings.nls_app_key = "env-appkey"
    settings.llm_api_key = "env-llm-key"
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    defaults = store.defaults(settings)

    store.update(settings, {"volume": 60})
    raw = json.loads((tmp_path / "agent_settings.json").read_text(encoding="utf-8"))
    assert "aliyun_access_key_id" not in raw
    assert "aliyun_access_key_secret" not in raw
    assert "nls_app_key" not in raw
    assert "llm_api_key" not in raw

    store.update(settings, {"aliyun_access_key_secret": "ui-secret"})
    raw = json.loads((tmp_path / "agent_settings.json").read_text(encoding="utf-8"))
    assert raw["aliyun_access_key_secret"] == "ui-secret"
    assert "aliyun_access_key_id" not in raw
    assert "nls_app_key" not in raw
    assert "llm_api_key" not in raw

    store.update(settings, {"llm_api_key": "ui-llm-key"})
    raw = json.loads((tmp_path / "agent_settings.json").read_text(encoding="utf-8"))
    assert raw["llm_api_key"] == "ui-llm-key"

    reloaded = Settings()
    reloaded.aliyun_access_key_id = "env-access-id"
    reloaded.aliyun_access_key_secret = "env-secret"
    reloaded.nls_app_key = "env-appkey"
    reloaded.llm_api_key = "env-llm-key"
    store.load(reloaded)
    assert reloaded.aliyun_access_key_secret == "ui-secret"
    assert reloaded.aliyun_access_key_id == "env-access-id"
    assert reloaded.nls_app_key == "env-appkey"
    assert reloaded.llm_api_key == "ui-llm-key"

    store.update(reloaded, {"reset": True}, defaults=defaults)
    raw = json.loads((tmp_path / "agent_settings.json").read_text(encoding="utf-8"))
    assert "aliyun_access_key_secret" not in raw
    assert "llm_api_key" not in raw


def test_deepseek_thinking_toggle() -> None:
    settings = Settings()
    settings.llm_provider = "deepseek"
    settings.llm_model = "deepseek-flash"

    settings.llm_thinking = False
    assert _request_body(settings, [])["thinking"] == {"type": "disabled"}
    settings.llm_thinking = True
    assert _request_body(settings, [])["thinking"] == {"type": "enabled"}


def test_dashscope_qwen3_thinking_toggle() -> None:
    settings = Settings()
    settings.llm_provider = "dashscope"
    settings.llm_model = "qwen3-max"

    settings.llm_thinking = False
    assert _request_body(settings, [])["enable_thinking"] is False
    settings.llm_thinking = True
    assert _request_body(settings, [])["enable_thinking"] is True


def test_runtime_vad_settings_roundtrip(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    updated = store.update(
        settings,
        {
            "vad_provider": "energy",
            "vad_end_ms": 480,
            "vad_short_end_ms": 320,
            "vad_slow_end_ms": 800,
            "vad_min_speech_ms": 200,
            "vad_text_assist": False,
            "stream_reply": False,
            "tool_routing": False,
        },
    )
    assert updated["vad_provider"] == "energy"
    assert updated["vad_end_ms"] == 480
    assert updated["vad_short_end_ms"] == 320
    assert updated["vad_slow_end_ms"] == 800
    assert updated["vad_min_speech_ms"] == 200
    assert updated["vad_text_assist"] is False
    assert updated["stream_reply"] is False
    assert updated["tool_routing"] is False
    assert settings.vad_provider == "energy"
    assert settings.vad_text_assist is False
    assert settings.voice_stream_reply is False
    assert settings.tool_routing is False

    reloaded = Settings()
    store.load(reloaded)
    assert reloaded.vad_provider == "energy"
    assert reloaded.vad_end_ms == 480
    assert reloaded.vad_min_speech_ms == 200
    assert reloaded.vad_text_assist is False
    assert reloaded.voice_stream_reply is False
    assert reloaded.tool_routing is False


def test_runtime_vad_settings_validation(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"vad_provider": "magic"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"vad_end_ms": 100})
    with pytest.raises(RuntimeSettingsError):
        store.update(
            settings,
            {"vad_end_ms": 400, "vad_short_end_ms": 500},
        )
    with pytest.raises(RuntimeSettingsError):
        store.update(
            settings,
            {"vad_end_ms": 400, "vad_slow_end_ms": 300},
        )
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"vad_text_assist": "yes"})

def test_stage_selection_and_free_prompt_rejection(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    updated = store.update(settings, {"stage_id": "stage-preschool"})
    assert updated["stage_id"] == "stage-preschool"
    assert settings.stage_id == "stage-preschool"
    assert settings.system_prompt.startswith("【身份与交流对象】")
    assert "【学前儿童 · 童趣小艾】" in settings.system_prompt
    assert "【小学生 · 成长小艾】" not in settings.system_prompt

    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"stage_id": "builtin-teacher"})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"system_prompt": "你是一个测试角色。"})
    assert settings.stage_id == "stage-preschool"


def test_legacy_prompt_file_migrates_once(tmp_path) -> None:
    settings = Settings()
    settings.stage_id = "stage-general"
    path = tmp_path / "agent_settings.json"
    path.write_text(
        json.dumps({"system_prompt": "旧的儿童玩具助手正文。", "volume": 61}),
        encoding="utf-8",
    )
    store = RuntimeSettingsStore(path)
    store.load(settings)
    assert settings.stage_id == "stage-general"
    assert "旧的儿童玩具助手正文" not in settings.system_prompt
    assert settings.nls_tts_volume == 61
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "system_prompt" not in raw
    assert raw["stage_id"] == "stage-general"

    # Running the migration a second time is a no-op.
    again = Settings()
    store.load(again)
    assert again.stage_id == "stage-general"
    assert again.nls_tts_volume == 61


def test_invalid_stage_in_file_keeps_current_stage(tmp_path) -> None:
    settings = Settings()
    settings.stage_id = "stage-junior"
    path = tmp_path / "agent_settings.json"
    path.write_text(
        json.dumps({"stage_id": "stage-retired", "volume": 33}),
        encoding="utf-8",
    )
    store = RuntimeSettingsStore(path)
    store.load(settings)
    assert settings.stage_id == "stage-junior"
    assert settings.nls_tts_volume == 33
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["stage_id"] == "stage-junior"
