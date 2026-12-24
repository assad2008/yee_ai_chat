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


def test_login_flow_and_dashboard(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        status = client.get("/admin/auth/status").json()
        assert status["initialized"] is True
        assert status["authenticated"] is False
        assert status["setup_requires_token"] is False

        assert client.get("/admin/auth/me").status_code == 401

        wrong = client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "wrong"},
        )
        assert wrong.status_code == 401

        login = client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )
        assert login.status_code == 200
        assert login.json()["user"]["role"] == "superadmin"
        assert client.cookies.get("bk_admin_session")

        assert client.get("/admin/auth/status").json()["authenticated"] is True

        me = client.get("/admin/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["username"] == "admin"

        settings = client.get("/admin/api/settings")
        assert settings.status_code == 200
        assert "greeting_text" in settings.json()["settings"]

        updated = client.post(
            "/admin/api/settings",
            json={
                "greeting_text": "你好呀",
                "idle_timeout_s": 45,
                "max_history": 8,
                "tools_enabled": False,
                "default_city": "北京",
                "timezone": "Asia/Shanghai",
            },
        )
        assert updated.status_code == 200
        assert updated.json()["settings"]["greeting_text"] == "你好呀"
        assert updated.json()["settings"]["idle_timeout_s"] == 45

        dashboard = client.get("/admin/api/dashboard")
        assert dashboard.status_code == 200
        assert dashboard.json()["runtime"]["greeting_text"] == "你好呀"

        audit = client.get("/admin/api/audit")
        assert audit.status_code == 200
        actions = [entry["action"] for entry in audit.json()["entries"]]
        assert "login_success" in actions
        assert "settings_updated" in actions

        logout = client.post("/admin/auth/logout")
        assert logout.status_code == 200
        assert client.get("/admin/auth/me").status_code == 401


def test_first_run_setup(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        status = client.get("/admin/auth/status").json()
        assert status["initialized"] is False
        assert status["setup_requires_token"] is False

        created = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
        )
        assert created.status_code == 200
        assert created.json()["user"]["username"] == "owner"
        assert client.get("/admin/auth/me").status_code == 200

        again = client.post(
            "/admin/auth/setup",
            json={"username": "other", "password": "secret123"},
        )
        assert again.status_code == 409


def test_setup_requires_legacy_token_when_configured(tmp_path) -> None:
    app = create_app(make_settings(tmp_path, admin_token="legacy-token"))
    with TestClient(app) as client:
        status = client.get("/admin/auth/status").json()
        assert status["initialized"] is False
        assert status["setup_requires_token"] is True

        denied = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
        )
        assert denied.status_code == 403

        created = client.post(
            "/admin/auth/setup",
            json={
                "username": "owner",
                "password": "secret123",
                "admin_token": "legacy-token",
            },
        )
        assert created.status_code == 200

        # The old header still works for scripts.
        legacy = client.get(
            "/admin/api/settings", headers={"X-Admin-Token": "legacy-token"}
        )
        assert legacy.status_code == 200


def test_csrf_rejects_foreign_origin(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
            headers={"Origin": "http://evil.example"},
        )
        assert response.status_code == 403


def test_csrf_allows_port_and_case_difference(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
            headers={"Origin": "http://TESTSERVER:9999"},
        )
        assert response.status_code == 200


def test_csrf_trusts_browser_same_origin_behind_proxy(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
            headers={
                "Origin": "https://public.example.com",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert response.status_code == 200


def test_csrf_allows_forwarded_host_and_explicit_origin(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_allowed_origins=("https://admin.example.com",),
        )
    )
    with TestClient(app) as client:
        forwarded = client.post(
            "/admin/auth/login",
            json={"username": "nobody", "password": "wrong"},
            headers={
                "Origin": "http://public.example.com",
                "X-Forwarded-Host": "public.example.com",
            },
        )
        assert forwarded.status_code == 401

        allowed = client.post(
            "/admin/auth/login",
            json={"username": "nobody", "password": "wrong"},
            headers={"Origin": "https://admin.example.com"},
        )
        assert allowed.status_code == 401

        denied = client.post(
            "/admin/auth/login",
            json={"username": "nobody", "password": "wrong"},
            headers={"Origin": "https://evil.example.com"},
        )
        assert denied.status_code == 403


def test_cookie_secure_follows_browser_origin(tmp_path) -> None:
    # A proxy claims HTTPS, but the browser page is HTTP: a Secure cookie would
    # be rejected by the browser, so the login would not stick.
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
            headers={
                "Origin": "http://testserver",
                "X-Forwarded-Proto": "https",
            },
        )
        assert response.status_code == 200
        cookie = response.headers.get("set-cookie", "")
        assert "bk_admin_session=" in cookie
        assert "Secure" not in cookie


def test_cookie_secure_override_and_https(tmp_path) -> None:
    app = create_app(make_settings(tmp_path, admin_cookie_secure="never"))
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
            headers={"Origin": "https://testserver"},
        )
        assert response.status_code == 200
        assert "Secure" not in response.headers.get("set-cookie", "")


def test_settings_mask_and_keep_nls_secrets(tmp_path) -> None:
    settings = make_settings(
        tmp_path,
        admin_username="admin",
        admin_password="secret123",
    )
    settings.aliyun_access_key_id = "LTAI1234567890"
    settings.aliyun_access_key_secret = "very-secret-value"
    settings.nls_app_key = "appkey-123456"
    settings.llm_api_key = "env-llm-key"
    app = create_app(settings)

    class DummyTokens:
        def __init__(self) -> None:
            self.invalidated = 0

        def invalidate(self) -> None:
            self.invalidated += 1

    with TestClient(app) as client:
        client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )
        app.state.nls_tokens = DummyTokens()

        data = client.get("/admin/api/settings").json()
        public = data["settings"]
        assert public["aliyun_access_key_secret"] == ""
        assert public["aliyun_access_key_secret_set"] is True
        assert public["aliyun_access_key_id_set"] is True
        assert public["aliyun_access_key_id"] != "LTAI1234567890"
        assert public["aliyun_access_key_id"].startswith("LTAI")
        assert public["llm_api_key"] == ""
        assert public["llm_api_key_set"] is True
        assert "presets" in data
        assert [item["id"] for item in data["presets"]] == [
            "stage-general",
            "stage-preschool",
            "stage-primary",
            "stage-junior",
            "stage-senior",
            "stage-university",
        ]
        assert data["prompt_editable"] is False
        assert data["tools_available"] is False

        # The form sends the masked ID and blank secret back: keep the secrets.
        response = client.post(
            "/admin/api/settings",
            json={
                "aliyun_access_key_id": public["aliyun_access_key_id"],
                "aliyun_access_key_secret": "",
                "nls_app_key": "",
                "llm_api_key": "",
            },
        )
        assert response.status_code == 200
        assert settings.aliyun_access_key_id == "LTAI1234567890"
        assert settings.aliyun_access_key_secret == "very-secret-value"
        assert settings.nls_app_key == "appkey-123456"
        assert settings.llm_api_key == "env-llm-key"

        response = client.post(
            "/admin/api/settings",
            json={
                "aliyun_access_key_secret": "new-secret-value",
                "nls_region": "cn-beijing",
                "nls_tts_pitch": 30,
                "llm_base_url": "https://api.deepseek.com/chat/completions",
                "llm_model": "deepseek-flash",
                "llm_api_key": "new-llm-key",
                "llm_temperature": 0.85,
                "disabled_tools": ["get_weather"],
            },
        )
        assert response.status_code == 200
        updated = response.json()["settings"]
        assert updated["aliyun_access_key_secret"] == ""
        assert updated["aliyun_access_key_secret_set"] is True
        assert updated["llm_provider"] == "deepseek"
        assert updated["llm_api_key"] == ""
        assert updated["llm_api_key_set"] is True
        assert updated["llm_temperature"] == 0.85
        assert updated["disabled_tools"] == ["get_weather"]
        assert settings.aliyun_access_key_secret == "new-secret-value"
        assert settings.nls_region == "cn-beijing"
        assert settings.nls_tts_pitch == 30
        assert settings.llm_provider == "deepseek"
        assert settings.llm_base_url == "https://api.deepseek.com/chat/completions"
        assert settings.llm_api_key == "new-llm-key"
        assert settings.llm_temperature == 0.85
        assert app.state.nls_tokens.invalidated >= 1


def test_llm_test_endpoint(tmp_path, monkeypatch) -> None:
    from app.api.routes import admin as admin_routes

    class FakeLLM:
        last_settings = None

        def __init__(self, settings) -> None:
            self.settings = settings
            FakeLLM.last_settings = settings

        async def chat(self, messages):
            return "OK"

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(admin_routes, "OpenAICompatibleLLM", FakeLLM)
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )

        response = client.post(
            "/admin/api/llm/test",
            json={
                "llm_base_url": "https://api.deepseek.com/chat/completions",
                "llm_model": "deepseek-flash",
                "llm_api_key": "sk-test-key",
                "llm_temperature": 0.5,
                "thinking": False,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["reply"] == "OK"
        assert body["provider"] == "deepseek"
        assert body["model"] == "deepseek-flash"
        assert FakeLLM.last_settings.llm_api_key == "sk-test-key"

        bad = client.post(
            "/admin/api/llm/test",
            json={"llm_base_url": "ftp://example.com/v1"},
        )
        assert bad.status_code == 400


def test_prompt_preset_api_is_read_only(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )

        listing = client.get("/admin/api/presets").json()
        assert listing["editable"] is False
        assert [item["id"] for item in listing["presets"]] == [
            "stage-general",
            "stage-preschool",
            "stage-primary",
            "stage-junior",
            "stage-senior",
            "stage-university",
        ]
        assert all(item["prompt"] for item in listing["presets"])

        created = client.post(
            "/admin/api/presets",
            json={"name": "测试角色", "prompt": "你是一个测试角色。"},
        )
        assert created.status_code == 403

        deleted = client.delete("/admin/api/presets/stage-general")
        assert deleted.status_code == 403

        # Selecting a reviewed stage is the supported write path.
        selected = client.post(
            "/admin/api/settings", json={"stage_id": "stage-primary"}
        )
        assert selected.status_code == 200
        assert selected.json()["settings"]["stage_id"] == "stage-primary"
        assert client.app.state.settings.stage_id == "stage-primary"

        rejected = client.post(
            "/admin/api/settings", json={"stage_id": "builtin-teacher"}
        )
        assert rejected.status_code == 400

        free_text = client.post(
            "/admin/api/settings",
            json={"system_prompt": "你是一个测试角色。"},
        )
        assert free_text.status_code == 400
        assert "stage_id" in free_text.json()["detail"]


def test_admin_page_and_assets(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        page = client.get("/admin")
        assert page.status_code == 200
        assert "管理员登录" in page.text

        # Each view is a real URL so refresh and deep links work.
        for view in (
            "overview",
            "devices",
            "llm",
            "voice",
            "prompt",
            "content",
            "sessions",
            "audit",
            "account",
        ):
            response = client.get(f"/admin/{view}")
            assert response.status_code == 200
            assert "Yee Agent Server 管理后台" in response.text
        detail = client.get("/admin/sessions/42")
        assert detail.status_code == 200
        assert "Yee Agent Server 管理后台" in detail.text

        # The prompt panel only offers the reviewed templates.
        page = client.get("/admin/prompt").text
        assert 'id="stageSelect"' in page
        assert 'id="stagePreview"' in page
        assert 'id="prompt"' not in page
        assert "保存为模板" not in page

        # Content resources have their own menu entry and page, not the tools panel.
        content_page = client.get("/admin/content").text
        assert 'data-nav="content" href="/admin/content"' in content_page
        assert 'id="panel-content"' in content_page
        tools_panel = content_page.split('id="panel-tools"', 1)[1].split(
            'id="panel-content"', 1
        )[0]
        assert 'id="contentKind"' not in tools_panel

        # Unknown views and non-numeric session ids are not pages.
        assert client.get("/admin/nope").status_code == 404
        assert client.get("/admin/sessions/abc").status_code == 404

        # The JSON API keeps its own namespace and is not shadowed by pages.
        api = client.get("/admin/api/sessions")
        assert api.status_code == 401
        assert api.headers["content-type"].startswith("application/json")

        script = client.get("/admin/assets/js/main.js")
        assert script.status_code == 200
        assert "javascript" in script.headers["content-type"].lower()


def test_admin_session_detail(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="admin",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        assert client.get("/admin/api/sessions/1").status_code == 401
        client.post(
            "/admin/auth/login",
            json={"username": "admin", "password": "secret123"},
        )

        store = app.state.store
        first = store.start("192.0.2.9:1234", "0.3.2")
        store.add_message(first, "user", "你好")
        store.add_message(first, "assistant", "你好呀，我是小艾。")
        store.end(first)

        detail = client.get(f"/admin/api/sessions/{first}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["session"]["device_id"] == "192.0.2.9:1234"
        assert body["session"]["firmware_version"] == "0.3.2"
        assert body["message_count"] == 2
        assert [item["role"] for item in body["messages"]] == ["user", "assistant"]
        assert body["messages"][0]["content"] == "你好"

        listed = client.get("/admin/api/sessions").json()["sessions"]
        assert listed[0]["message_count"] == 2
        assert listed[0]["turns"] == 1
        assert listed[0]["firmware_version"] == "0.3.2"

        legacy = store.start("192.0.2.9:4321")
        legacy_detail = client.get(f"/admin/api/sessions/{legacy}").json()
        assert legacy_detail["session"]["firmware_version"] == ""

        assert client.get("/admin/api/sessions/9999").status_code == 404



def test_password_change_revokes_other_sessions(tmp_path) -> None:
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        client.post(
            "/admin/auth/setup",
            json={"username": "owner", "password": "secret123"},
        )
        client.post("/admin/auth/logout")
        client.post(
            "/admin/auth/login",
            json={"username": "owner", "password": "secret123"},
        )

        changed = client.post(
            "/admin/auth/password",
            json={"old_password": "secret123", "new_password": "newpass123"},
        )
        assert changed.status_code == 200
        assert client.get("/admin/auth/me").status_code == 200

        client.post("/admin/auth/logout")
        old = client.post(
            "/admin/auth/login",
            json={"username": "owner", "password": "secret123"},
        )
        assert old.status_code == 401
        new = client.post(
            "/admin/auth/login",
            json={"username": "owner", "password": "newpass123"},
        )
        assert new.status_code == 200


def test_role_based_permissions_and_token_redaction(tmp_path) -> None:
    app = create_app(
        make_settings(
            tmp_path,
            admin_username="owner",
            admin_password="secret123",
        )
    )
    with TestClient(app) as client:
        store = app.state.admin
        store.create_user("opsuser", "secret123", role="operator")
        store.create_user("viewuser", "secret123", role="viewer")

        # Superadmin creates a device; token is returned once on create.
        assert client.post(
            "/admin/auth/login",
            json={"username": "owner", "password": "secret123"},
        ).status_code == 200
        created = client.post(
            "/admin/api/devices", json={"name": "权限测试机", "device_id": "perm-dev"}
        )
        assert created.status_code == 200
        device = created.json()["device"]
        assert device["token"].startswith("yxz_")

        # Viewer can read redacted views, cannot write, test, reveal or delete.
        client.post("/admin/auth/logout")
        assert client.post(
            "/admin/auth/login",
            json={"username": "viewuser", "password": "secret123"},
        ).status_code == 200
        assert client.get("/admin/api/dashboard").status_code == 200
        devices = client.get("/admin/api/devices").json()["devices"]
        assert "token" not in devices[0]
        detail = client.get(f"/admin/api/devices/{device['id']}").json()["device"]
        assert "token" not in detail
        assert client.post(
            f"/admin/api/devices/{device['id']}/token/reveal"
        ).status_code == 403
        assert client.post(
            "/admin/api/settings", json={"greeting_text": "nope"}
        ).status_code == 403
        assert client.post(
            "/admin/api/llm/test", json={"llm_model": "qwen-plus"}
        ).status_code == 403
        assert client.post(
            "/admin/api/tts/preview", json={"text": "hi"}
        ).status_code == 403
        assert client.post(
            "/admin/api/devices", json={"name": "越权"}
        ).status_code == 403

        # Operator can edit business settings & reveal token, cannot reset or change global secrets.
        client.post("/admin/auth/logout")
        assert client.post(
            "/admin/auth/login",
            json={"username": "opsuser", "password": "secret123"},
        ).status_code == 200
        assert client.post(
            "/admin/api/settings", json={"greeting_text": "运营问候"}
        ).status_code == 200
        assert client.post(
            "/admin/api/settings", json={"reset": True}
        ).status_code == 403
        assert client.post(
            "/admin/api/settings", json={"llm_api_key": "sk-new-secret"}
        ).status_code == 403
        assert client.post(
            "/admin/api/settings", json={"llm_api_key": ""}
        ).status_code == 200
        revealed = client.post(f"/admin/api/devices/{device['id']}/token/reveal")
        assert revealed.status_code == 200
        assert revealed.json()["token"] == device["token"]
