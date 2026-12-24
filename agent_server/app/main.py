"""FastAPI app: Beken WebSocket audio -> self-hosted ASR/LLM/TTS agent."""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .agent.tools import ToolRegistry
from .api.routes import admin as admin_routes
from .api.routes import admin_auth as admin_auth_routes
from .api.routes import admin_devices as admin_device_routes
from .api.routes import admin_content as admin_content_routes
from .api.routes import admin_profiles as admin_profile_routes
from .api.routes import device as device_routes
from .api.routes import health as health_routes
from .api.routes import websocket as websocket_routes
from .core.admin_auth import AdminAuthError, AdminStore
from .core.devices import DeviceStore
from .core.diagnostics import TurnDiagnosticsStore
from .core.paths import WEB_DIR
from .core.profile_store import ProfileStore
from .knowledge.content_store import ContentResourceStore
from .core.preflight import run_preflight
from .core.prompt_presets import PromptPresetStore
from .core.prompt_stages import PROMPT_POLICY_VERSION, get_stage
from .core.runtime_settings import RuntimeSettingsStore
from .core.settings import Settings
from .core.store import SessionStore
from .core.version import SERVICE_VERSION
from .services.asr import AlibabaASR, MockASR
from .services.llm import MockLLM, OpenAICompatibleLLM
from .services.nls_token import NLSTokenProvider
from .services.pipeline import AgentPipeline
from .services.tts import AlibabaStreamingTTS, AlibabaTTS, MockTTS

logger = logging.getLogger(__name__)

# ES modules are rejected when the server sends a non-JavaScript MIME type.
# Windows maps .js from the registry and can report text/plain, so pin the
# types used by the admin UI.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")


def _origin_hostname(origin: str) -> str:
    """从 Origin/URL 中取出小写主机名；非法或非 http(s) 一律返回空串。"""
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"}:
        return ""
    return (parsed.hostname or "").rstrip(".").lower()


def _request_hostnames(request: Request) -> set[str]:
    """Hostnames the request may legitimately have come from."""
    hosts: set[str] = set()

    def add(value: str) -> None:
        for item in str(value or "").split(","):
            item = item.strip()
            if not item:
                continue
            # Headers may contain a bare host[:port] or a full URL.
            candidate = item if "://" in item else "//" + item
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            host = (parsed.hostname or "").rstrip(".").lower()
            if host:
                hosts.add(host)

    add(request.url.hostname or "")
    add(request.headers.get("host", ""))
    add(request.headers.get("x-forwarded-host", ""))
    add(request.headers.get("x-original-host", ""))
    return hosts


def _admin_origin_allowed(request: Request, origin: str) -> bool:
    """Compare origins by hostname, ignoring scheme/port and proxy rewrites.

    ``Sec-Fetch-Site`` is handled separately: a modern browser's
    ``same-origin`` is trusted because JavaScript cannot forge that header.
    This hostname check is the fallback for older browsers and CLI clients.
    """
    settings = request.app.state.settings
    origin_host = _origin_hostname(origin)
    if not origin_host:
        return False

    for item in settings.admin_allowed_origins:
        value = item.strip().rstrip("/")
        if not value:
            continue
        allowed_host = (
            _origin_hostname(value) if "://" in value else value.lower()
        )
        if allowed_host and allowed_host == origin_host:
            return True

    return origin_host in _request_hostnames(request)


def create_app(settings: Settings | None = None) -> FastAPI:
    """构造 FastAPI 应用：日志、lifespan 资源、静态资源、中间件与路由。

    ``settings`` 为空时从环境变量读取；测试会传入自己的 :class:`Settings`
    以隔离数据目录和数据库。
    """
    settings = settings or Settings.from_env()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if settings.log_file is not None:
        from logging.handlers import RotatingFileHandler

        settings.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                settings.log_file,
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 启动顺序：先做静态预检，再建目录与三套 SQLite/JSON 存储，接着按配置
        # 装配 ASR/LLM/TTS，最后创建唯一一个有状态的 AgentPipeline。任何一步
        # 失败都应阻止启动，并保留当前仍在服务的旧实例。
        try:
            run_preflight()
        except RuntimeError as exc:
            logger.error("startup preflight failed: %s", exc)
            raise
        settings.ensure_dirs()
        runtime = RuntimeSettingsStore(settings.data_dir / "agent_settings.json")
        # defaults() 是"设备未上报时"的兜底值，load() 再叠加持久化的用户设置。
        app.state.runtime_defaults = runtime.defaults(settings)
        runtime.load(settings)
        app.state.runtime = runtime

        store = SessionStore(settings.db_path)
        store.init()
        profiles = ProfileStore(settings.data_dir / "profiles.db")
        app.state.profiles = profiles
        content_store = ContentResourceStore(
            settings.data_dir / "content_resources.json"
        )
        app.state.content_store = content_store
        retention_task = None

        async def _retention_worker() -> None:
            while True:
                try:
                    await asyncio.to_thread(
                        profiles.purge_expired,
                        retention_days=int(settings.profile_retention_days or 0),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("profile retention cleanup failed", exc_info=True)
                await asyncio.sleep(3600)

        retention_task = asyncio.create_task(_retention_worker())

        admin_store = AdminStore(settings.data_dir / "admin.db")
        admin_store.init()
        app.state.admin = admin_store

        devices = DeviceStore(settings.data_dir / "devices.db")
        devices.init()
        # 旧版本用 .env 里的 DEVICE_TOKENS 列表，这里一次性导入以兼容升级。
        for index, legacy_token in enumerate(settings.device_tokens, start=1):
            devices.import_legacy_token(legacy_token, index)
        app.state.devices = devices
        app.state.live_sessions = {}
        if settings.require_device_token and devices.count() == 0:
            logger.warning(
                "device tokens are required but no devices exist yet: "
                "open /admin/devices to add a device and generate its token"
            )

        app.state.prompt_presets = PromptPresetStore(
            settings.data_dir / "prompt_presets.json"
        )
        # NLS Token 由首个 ASR/TTS 请求按需获取，这里只占位。
        app.state.nls_tokens = None
        if bool(settings.admin_username) != bool(settings.admin_password):
            logger.warning(
                "ADMIN_USERNAME and ADMIN_PASSWORD must both be set; "
                "skipping admin bootstrap"
            )
        elif settings.admin_username and settings.admin_password:
            try:
                created = admin_store.bootstrap(
                    settings.admin_username,
                    settings.admin_password,
                )
                if created is not None:
                    logger.warning(
                        "admin account created from ADMIN_USERNAME: %s",
                        created["username"],
                    )
            except AdminAuthError as exc:
                logger.error("ADMIN_USERNAME/ADMIN_PASSWORD bootstrap failed: %s", exc)
        if not admin_store.has_users():
            logger.warning(
                "admin UI is not initialized: open /admin to create the first "
                "account, or set ADMIN_USERNAME/ADMIN_PASSWORD"
            )

        if settings.mock_pipeline:
            # 本地假实现：无需云端凭据，用于设备联调和端到端测试。
            asr = MockASR()
            llm = MockLLM()
            tts = MockTTS(settings.sample_rate)
            logger.warning("MOCK_PIPELINE=1: ASR/LLM/TTS are local fakes")
        else:
            token_provider = NLSTokenProvider(settings)
            app.state.nls_tokens = token_provider
            asr = AlibabaASR(settings, token_provider)
            # 流式 TTS 能在 LLM 出首句后立即合成，延迟更低；配置可回退到整段合成。
            tts = (
                AlibabaStreamingTTS(settings, token_provider)
                if settings.nls_tts_streaming
                else AlibabaTTS(settings, token_provider)
            )
            if settings.llm_provider == "mock":
                llm = MockLLM()
                logger.warning("LLM_PROVIDER=mock: real ASR/TTS + mock LLM")
            else:
                llm = OpenAICompatibleLLM(settings)

        tools = None
        # 非模拟部署启动时创建一次工具注册表（构造过程不发外部请求），
        # 运行期打开/关闭 tools_enabled 或 disabled_tools 可在下一轮立即生效。
        if not settings.mock_pipeline and settings.llm_provider != "mock":
            tools = ToolRegistry(settings)
            tools.content_store = content_store
            knowledge_manager = tools._activities.get("knowledge_quiz")
            if knowledge_manager is not None:
                knowledge_manager.content_store = content_store
            if settings.tools_enabled:
                logger.info(
                    "agent tools enabled: %s",
                    ", ".join(spec["function"]["name"] for spec in tools.specs()),
                )
            else:
                logger.info(
                    "agent tools registry ready (currently disabled via tools_enabled=False)"
                )

        app.state.settings = settings
        app.state.store = store
        diagnostics = None
        if settings.turn_diagnostics_enabled:
            diagnostics = TurnDiagnosticsStore(settings.data_dir / "diagnostics.db")
            diagnostics.init()
            diagnostics.start()
        app.state.diagnostics = diagnostics
        app.state.pipeline = AgentPipeline(
            settings,
            asr,
            llm,
            tts,
            store,
            runtime=runtime,
            runtime_defaults=app.state.runtime_defaults,
            tools=tools,
            devices=devices,
            diagnostics=diagnostics,
            profiles=profiles,
        )
        app.state.active_sessions = 0
        app.state.started_at = time.time()

        if not settings.configured():
            logger.warning(
                "service is not fully configured: nls=%s llm=%s",
                settings.nls_configured(),
                settings.llm_configured(),
            )
        logger.info(
            "wss agent started: mock=%s nls_region=%s llm=%s/%s thinking=%s "
            "voice=%s rate=%s volume=%s tools=%s devices=%s/%s vad=%s "
            "stage=%s stage_name=%s policy=%s",
            settings.mock_pipeline,
            settings.nls_region,
            settings.llm_provider,
            settings.llm_model,
            settings.llm_thinking,
            settings.nls_tts_voice,
            settings.nls_tts_speed,
            settings.nls_tts_volume,
            bool(tools),
            devices.enabled_count(),
            devices.count(),
            settings.vad_provider,
            settings.stage_id,
            get_stage(settings.stage_id).name,
            PROMPT_POLICY_VERSION,
        )
        try:
            yield
        finally:
            if retention_task is not None:
                retention_task.cancel()
                await asyncio.gather(retention_task, return_exceptions=True)
            if diagnostics is not None:
                diagnostics.stop()
            if tools is not None:
                await tools.aclose()
            await asr.aclose()
            await tts.aclose()
            await llm.aclose()

    app = FastAPI(
        title="Yee Agent Server",
        version=SERVICE_VERSION,
        description="Yee Agent Server 设备 WebSocket PCM -> Alibaba ASR -> LLM -> Alibaba TTS.",
        lifespan=lifespan,
    )

    # Static assets for the admin page. The page itself shows the login form;
    # these files only contain HTML/CSS/JS.
    # 只挂载静态资源；/admin 本身由路由返回登录页或仪表盘。
    app.mount(
        "/admin/assets",
        StaticFiles(directory=WEB_DIR / "assets"),
        name="admin-assets",
    )

    @app.middleware("http")
    async def admin_csrf_guard(request: Request, call_next):
        # 管理后台的全部写操作做 CSRF 防护：先拒绝跨站，再校验 Origin 主机名。
        path = request.url.path
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and (
            path == "/admin" or path.startswith("/admin/")
        ):
            site = request.headers.get("sec-fetch-site", "").strip().lower()
            if site == "cross-site":
                return JSONResponse(
                    status_code=403, content={"detail": "拒绝跨站请求"}
                )

            origin = request.headers.get("origin")
            if origin:
                # Browsers set same-origin for genuine fetches from this page.
                # Trust it even when a reverse proxy rewrites Host; cross-site
                # was already rejected above and JS cannot forge this header.
                if site == "same-origin" and _origin_hostname(origin):
                    pass
                elif not _admin_origin_allowed(request, origin):
                    logger.warning(
                        "admin origin rejected: origin=%r host=%r "
                        "forwarded_host=%r path=%s",
                        origin,
                        request.headers.get("host", ""),
                        request.headers.get("x-forwarded-host", ""),
                        path,
                    )
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": "请求来源不匹配，反向代理可设置 "
                            "ADMIN_ALLOWED_ORIGINS"
                        },
                    )
        return await call_next(request)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/admin"):
            # 后台页面包含账号与配置数据，禁止浏览器/代理缓存。
            response.headers.setdefault("Cache-Control", "no-store")
        logger.info("%s %s -> %s", request.method, request.url.path, response.status_code)
        return response

    app.include_router(health_routes.router)
    app.include_router(device_routes.router)
    app.include_router(admin_auth_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(admin_device_routes.router)
    app.include_router(admin_profile_routes.router)
    app.include_router(admin_content_routes.router)
    app.include_router(websocket_routes.router)

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, exc: Exception):
        logger.exception("unhandled error on %s", request.url.path)
        return JSONResponse(status_code=500, content={"detail": "internal server error"})

    return app


app = create_app()
