from __future__ import annotations

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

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


def make_client(tmp_path, **overrides) -> TestClient:
    return TestClient(create_app(make_settings(tmp_path, **overrides)))


def login(client: TestClient) -> None:
    response = client.post(
        "/admin/auth/login",
        json={"username": "admin", "password": "secret123"},
    )
    assert response.status_code == 200


def create_device(client: TestClient, name: str, device_id: str | None = None) -> dict:
    body = {"name": name}
    if device_id:
        body["device_id"] = device_id
    response = client.post("/admin/api/devices", json=body)
    assert response.status_code == 200, response.text
    return response.json()["device"]


def test_device_crud_and_token_auth(tmp_path) -> None:
    with make_client(tmp_path) as client:
        login(client)
        device = create_device(client, "客厅小艾", "living-room")
        assert device["device_id"] == "living-room"
        assert device["token"].startswith("yxz_")
        assert device["token_masked"].endswith(device["token"][-4:])
        assert device["enabled"] is True
        assert device["online"] is False

        listed = client.get("/admin/api/devices").json()
        assert listed["count"] == 1
        assert listed["devices"][0]["token"] == device["token"]

        token = device["token"]
        config = client.get(
            "/device/agent-config", headers={"Authorization": f"Bearer {token}"}
        )
        assert config.status_code == 200
        assert config.json()["voice"] == "zhixiaobai"

        self_info = client.get(
            "/device/self", headers={"Authorization": f"Bearer {token}"}
        ).json()
        assert self_info["device"]["device_id"] == "living-room"

        duplicate = client.post(
            "/admin/api/devices", json={"name": "重复", "device_id": "living-room"}
        )
        assert duplicate.status_code == 409

        disabled = client.post(
            f"/admin/api/devices/{device['id']}", json={"enabled": False}
        )
        assert disabled.status_code == 200
        denied = client.get(
            "/device/agent-config", headers={"Authorization": f"Bearer {token}"}
        )
        assert denied.status_code == 401

        client.post(f"/admin/api/devices/{device['id']}", json={"enabled": True})
        rotated = client.post(f"/admin/api/devices/{device['id']}/token")
        assert rotated.status_code == 200
        new_token = rotated.json()["device"]["token"]
        assert new_token != token
        assert (
            client.get(
                "/device/agent-config",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/device/agent-config",
                headers={"Authorization": f"Bearer {new_token}"},
            ).status_code
            == 200
        )

        assert client.delete(f"/admin/api/devices/{device['id']}").status_code == 200
        assert (
            client.get(
                "/device/agent-config",
                headers={"Authorization": f"Bearer {new_token}"},
            ).status_code
            == 401
        )


def test_each_device_has_its_own_config(tmp_path) -> None:
    with make_client(tmp_path) as client:
        login(client)
        first = create_device(client, "设备一", "dev-one")
        second = create_device(client, "设备二", "dev-two")
        first_headers = {"Authorization": f"Bearer {first['token']}"}
        second_headers = {"Authorization": f"Bearer {second['token']}"}

        saved = client.post(
            f"/admin/api/devices/{first['id']}/config",
            json={
                "voice": "sitong",
                "speech_rate": 30,
                "volume": 70,
                "system_prompt": "你是设备一的专属角色。",
                "llm_model": "deepseek-chat",
                "thinking": True,
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["device"]["effective"]["voice"] == "sitong"

        first_config = client.get("/device/agent-config", headers=first_headers).json()
        second_config = client.get(
            "/device/agent-config", headers=second_headers
        ).json()
        assert first_config["voice"] == "sitong"
        assert first_config["system_prompt"] == "你是设备一的专属角色。"
        assert first_config["llm_model"] == "deepseek-chat"
        assert second_config["voice"] == "zhixiaobai"
        assert second_config["system_prompt"] != first_config["system_prompt"]
        # The shared defaults are untouched.
        assert client.app.state.settings.nls_tts_voice == "zhixiaobai"

        # The board's own config push only changes the device that sent it.
        pushed = client.post(
            "/device/agent-config",
            headers=second_headers,
            json={"voice": "aixia", "volume": 20},
        )
        assert pushed.status_code == 200
        assert pushed.json()["voice"] == "aixia"
        assert client.get("/device/agent-config", headers=first_headers).json()[
            "voice"
        ] == "sitong"

        detail = client.get(f"/admin/api/devices/{first['id']}").json()
        assert detail["device"]["overrides"]["voice"] == "sitong"
        assert detail["defaults"]["voice"] == "zhixiaobai"
        assert detail["voices"]
        assert detail["presets"]

        # Reset returns the device to the global defaults.
        reset = client.post(
            f"/admin/api/devices/{first['id']}/config", json={"reset": True}
        )
        assert reset.status_code == 200
        assert reset.json()["device"]["overrides"] == {}
        assert client.get("/device/agent-config", headers=first_headers).json()[
            "voice"
        ] == "zhixiaobai"


def test_per_device_config_does_not_change_global_settings(tmp_path) -> None:
    with make_client(tmp_path) as client:
        login(client)
        device = create_device(client, "测试设备")
        headers = {"Authorization": f"Bearer {device['token']}"}
        response = client.post(
            "/device/agent-config",
            headers=headers,
            json={
                "voice": "aibao",
                "thinking": True,
                "llm_model": "deepseek-flash",
            },
        )
        assert response.status_code == 200
        assert client.app.state.settings.nls_tts_voice == "zhixiaobai"
        assert client.app.state.settings.llm_thinking is False
        assert client.app.state.settings.llm_model == "qwen-plus"

        bad = client.post(
            "/device/agent-config",
            headers=headers,
            json={"voice": "not-a-voice"},
        )
        assert bad.status_code == 400


def test_legacy_env_token_is_imported_as_device(tmp_path) -> None:
    with make_client(tmp_path, device_tokens=("legacy-secret",)) as client:
        login(client)
        listed = client.get("/admin/api/devices").json()["devices"]
        assert len(listed) == 1
        assert listed[0]["device_id"].startswith("legacy-")
        assert listed[0]["name"] == "旧版设备 1"
        assert listed[0]["token"] == "legacy-secret"

        response = client.get(
            "/device/agent-config",
            headers={"Authorization": "Bearer legacy-secret"},
        )
        assert response.status_code == 200


def test_websocket_requires_a_registered_token(tmp_path) -> None:
    with make_client(tmp_path) as client:
        login(client)
        device = create_device(client, "语音设备")
        hello = (
            '{"type":"hello","config":{"version":2,"audio":{"to_server":'
            '{"format":"pcm","sample_rate":16000,"channels":1,'
            '"frame_duration":20},"from_server":{"format":"pcm",'
            '"sample_rate":16000,"channels":1,"frame_duration":20}}}}'
        )
        with client.websocket_connect(f"/ws?token={device['token']}") as socket:
            socket.send_text(hello)
            assert '"hello_response"' in socket.receive_text()

        try:
            with client.websocket_connect("/ws?token=wrong-token") as socket:
                socket.receive_text()
        except WebSocketDisconnect:
            pass
        else:  # pragma: no cover - explicit failure
            raise AssertionError("invalid token should be rejected")


def test_standby_presence_and_scoped_settings(tmp_path):
    with make_client(tmp_path) as client:
        assert client.get("/admin/api/devices/presence").status_code == 401
        login(client)
        d = create_device(client, "桌面语音助手")
        h = {"Authorization": "Bearer " + d["token"]}
        base = "/admin/api/devices"
        assert client.post("/device").status_code == 401
        assert client.get("/healthz").json()["devices"]["online"] == 0
        for _ in range(2):
            assert client.post("/device", headers=h).json()["heartbeat"]
        assert client.get("/healthz").json()["devices"]["online"] == 1
        assert client.get("/admin/api/dashboard").json()["devices"]["online"] == 1
        snap = client.get(base + "/presence").json()
        assert snap["online"] == 1 and snap["active"] == 0
        assert str(d["id"]) in snap["seen"] and d["token"] not in str(snap)
        info = client.get(base).json()["devices"][0]
        assert info["online"] and info["connect_count"] == 0
        url = "/device/agent-config?scope=device"
        cfg = client.get(url, headers=h).json()
        assert cfg["scope"] == "device" and cfg["voices"]
        body = {
            "system_prompt": "请简短回答。", "voice": "sitong", "speech_rate": 20,
            "volume": 45, "llm_model": "qwen-plus", "thinking": True,
        }
        saved = client.post(url, headers=h, json=body).json()
        assert saved["ok"] and {key: saved[key] for key in body} == body
        updated = client.get(url, headers=h).json()
        assert {key: updated[key] for key in body} == body
        other = create_device(client, "另一台设备")
        second = client.get(url, headers={"Authorization": "Bearer " + other["token"]}).json()
        assert second["system_prompt"] != body["system_prompt"]
        with client.websocket_connect("/ws", headers=h) as ws:
            ws.send_json({"type":"hello","config":{"version":2}})
            assert ws.receive_json()["code"] == 200
            snap = client.get(base + "/presence").json()
            assert snap["active"] == snap["online"] == 1
        # Wait for the ASGI disconnect handler to persist its final seen time.
        import time
        for _ in range(100):
            if client.get(base + "/presence").json()["active"] == 0:
                break
            time.sleep(0.01)
        assert client.app.state.active_sessions == 0
        store = client.app.state.devices
        with store._connect() as db:
            db.execute("UPDATE devices SET last_seen_at='2000-01-01T00:00:00+00:00'")
        assert client.get(base + "/presence").json()["online"] == 0
        client.post("/device", headers=h)
        client.post(f"{base}/{d['id']}", json={"enabled": False})
        assert client.get(base + "/presence").json()["online"] == 0


def test_anonymous_device_cannot_overwrite_global_via_scoped_url(tmp_path):
    with make_client(tmp_path, require_device_token=False) as client:
        assert not client.post("/device").json()["heartbeat"]
        url = "/device/agent-config?scope=device"
        assert client.get(url).status_code == 403
        assert client.post(url, json={"volume":40}).status_code == 403
