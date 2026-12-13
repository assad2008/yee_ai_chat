from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.settings import Settings
from app.main import create_app


def make_settings(tmp_path, **overrides) -> Settings:
    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_token = ""
    settings.admin_username = ""
    settings.admin_password = ""
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def test_device_agent_config_requires_token(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            device_tokens=("device-secret",),
            require_device_token=True,
        )
    )
    with TestClient(app) as client:
        assert client.get("/device/agent-config").status_code == 401
        response = client.get(
            "/device/agent-config",
            headers={"Authorization": "Bearer device-secret"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["voice"] == app.state.settings.nls_tts_voice
        assert body["llm_model"] == app.state.settings.llm_model
        assert body["thinking"] is app.state.settings.llm_thinking
        assert body["system_prompt"] == app.state.settings.system_prompt
        assert isinstance(body["speech_rate"], int)
        assert isinstance(body["volume"], int)


def test_device_agent_config_reflects_admin_settings(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
            device_tokens=("device-secret",),
            require_device_token=True,
        )
    )
    with TestClient(app) as client:
        login = client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )
        assert login.status_code == 200
        updated = client.post(
            "/admin/api/settings",
            json={
                "voice": "sitong",
                "speech_rate": 60,
                "volume": 80,
                "system_prompt": "你是测试角色，只回答一句话。",
                "llm_model": "deepseek-chat",
                "thinking": True,
            },
        )
        assert updated.status_code == 200

        response = client.get(
            "/device/agent-config",
            headers={"Authorization": "Bearer device-secret"},
        )
        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "voice": "sitong",
            "speech_rate": 60,
            "volume": 80,
            "system_prompt": "你是测试角色，只回答一句话。",
            "llm_model": "deepseek-chat",
            "thinking": True,
        }


def test_device_agent_config_push(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            device_tokens=("device-secret",),
            require_device_token=True,
        )
    )
    headers = {"Authorization": "Bearer device-secret"}
    with TestClient(app) as client:
        assert (
            client.post("/device/agent-config", json={"voice": "sitong"}).status_code
            == 401
        )

        response = client.post(
            "/device/agent-config",
            headers=headers,
            json={
                "voice": "sitong",
                "speech_rate": 30,
                "volume": 70,
                "system_prompt": "你是测试角色。",
                "llm_model": "deepseek-chat",
                "thinking": True,
                # Admin-only fields must be ignored, not applied.
                "llm_temperature": 1.9,
                "disabled_tools": ["get_weather"],
            },
        )
        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "voice": "sitong",
            "speech_rate": 30,
            "volume": 70,
            "system_prompt": "你是测试角色。",
            "llm_model": "deepseek-chat",
            "thinking": True,
        }
        assert app.state.settings.llm_temperature != 1.9
        assert app.state.settings.disabled_tools == ()

        # Partial push keeps the other values.
        partial = client.post(
            "/device/agent-config",
            headers=headers,
            json={"volume": 20},
        )
        assert partial.status_code == 200
        assert partial.json()["volume"] == 20
        assert partial.json()["voice"] == "sitong"
        assert partial.json()["llm_model"] == "deepseek-chat"

        replay = client.get("/device/agent-config", headers=headers)
        assert replay.json()["volume"] == 20

        assert (
            client.post(
                "/device/agent-config",
                headers=headers,
                json={"voice": "not-a-voice"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/device/agent-config",
                headers=headers,
                json={"unknown": 1},
            ).status_code
            == 400
        )

