"""
Main Web Integration - Integrates all routers and modules
集合router并开启主服务
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager

# 加载项目根目录的 .env（须在导入 src.utils 等读取环境变量的模块之前执行）
from dotenv import load_dotenv

load_dotenv()

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

import config
from log import install_logging_capture, log
from src import session_cache
from src.httpx_client import close_shared_clients
from src.keepalive import keepalive_service
from src.storage.database import close_database, get_database
from src.tasks import create_background_task
from src.usage_log import flush_usage_logs, shutdown_usage_logs

# Import all routers
from src.router.antigravity.openai import router as antigravity_openai_router
from src.router.antigravity.gemini import router as antigravity_gemini_router
from src.router.antigravity.anthropic import router as antigravity_anthropic_router
from src.router.antigravity.model_list import router as antigravity_model_list_router
from src.panel import router as panel_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    try:
        install_logging_capture()
    except Exception as e:
        log.warning(f"运行日志捕获初始化失败（不影响启动）: {e}")

    log.info("启动 AGY2API 主服务")

    # 优先初始化配置缓存与数据库
    try:
        await config.init_config()
        log.info("配置缓存初始化成功")
    except Exception as e:
        log.error(f"配置缓存初始化失败: {e}")

    try:
        await get_database()
        log.info("数据库连接就绪")
    except Exception as e:
        log.error(f"数据库初始化失败: {e}")

    # 启动期安全自检：弱密码/暴露面组合告警（兼容明文与 PBKDF2 哈希）
    try:
        _weak_passwords = ("pwd", "password", "123456", "admin")
        _api_pw = await config.get_api_password()
        _panel_pw = await config.get_panel_password()
        _host = await config.get_server_host()
        _weak_hits = []
        if _api_pw in _weak_passwords or _api_pw == "":
            _weak_hits.append("API_PASSWORD")
        if _panel_pw == "" or any(
            [await config.verify_panel_password(pw) for pw in _weak_passwords]
        ):
            _weak_hits.append("PANEL_PASSWORD")
        if _weak_hits:
            log.warning("=" * 60)
            log.warning("安全告警：检测到弱/默认密码（" + ", ".join(_weak_hits) + "）")
            log.warning(
                "请立即修改 .env 或面板中的密码后再对外使用；"
                "默认密码叠加公网监听会导致面板与 API 完全暴露。"
            )
            if _host not in ("127.0.0.1", "localhost", "::1"):
                log.warning(
                    f"当前 HOST={_host} 正在监听非回环地址，弱密码 + 对外监听"
                    "组合风险极高，请立即改密或将 HOST 改为 127.0.0.1。"
                )
            log.warning("=" * 60)
    except Exception as e:
        log.warning(f"启动期安全自检失败（不影响启动）: {e}")

    # 初始化会话凭证缓存（Redis 可选，未配置时使用内存后端）
    try:
        redis_url = os.getenv("REDIS_URL", "")
        if redis_url:
            await session_cache.init_redis(redis_url)
        else:
            log.info("未配置 REDIS_URL，会话凭证缓存使用内存后端")
    except Exception as e:
        log.warning(f"会话凭证缓存初始化失败（使用内存后端）: {e}")

    # 环境变量凭据注入（后台任务，避免阻塞启动）
    try:
        _inject_credentials_from_env()
    except Exception as e:
        log.warning(f"环境变量凭据注入调度失败（不影响启动）: {e}")

    # 出站保活（KEEPALIVE_URL，未配置时不启动、零开销）
    try:
        await keepalive_service.start()
    except Exception as e:
        log.warning(f"保活服务启动失败（不影响主服务）: {type(e).__name__} - {e}")

    yield

    # 清理资源（先停保活与日志队列，再关闭数据库与 HTTP 连接池）
    log.info("开始关闭 AGY2API 主服务")

    try:
        await keepalive_service.stop()
    except Exception as e:
        log.debug(f"停止保活任务时出错: {e}")

    try:
        await shutdown_usage_logs()
        await flush_usage_logs()
        log.info("请求日志队列已落库")
    except Exception as e:
        log.error(f"落库请求日志时出错: {e}")

    try:
        await close_database()
        log.info("数据库已关闭")
    except Exception as e:
        log.error(f"关闭数据库时出错: {e}")

    try:
        await close_shared_clients()
        log.info("HTTP 客户端已关闭")
    except Exception as e:
        log.error(f"关闭 HTTP 客户端时出错: {e}")

    try:
        await session_cache.close()
    except Exception as e:
        log.debug(f"关闭会话缓存时出错: {e}")

    log.info("AGY2API 主服务已停止")


def _collect_env_credentials() -> list[dict]:
    """收集环境变量中的凭据 JSON（CREDENTIALS_JSON + 编号变量 _2..N）。

    单个变量放 JSON 数组（多条凭据）或 JSON 对象（单条）；编号变量
    CREDENTIALS_JSON_2、CREDENTIALS_JSON_3 ... 逐条追加，适合无法
    传入超长环境变量的平台分批注入。解析失败的变量跳过并记日志。
    """
    payloads: list[dict] = []
    names = ["CREDENTIALS_JSON"] + [
        f"CREDENTIALS_JSON_{i}" for i in range(2, 51)
    ]
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as e:
            log.warning(f"{name} 不是合法 JSON，已跳过: {e}")
            continue
        if isinstance(data, dict):
            payloads.append(data)
        elif isinstance(data, list):
            payloads.extend(item for item in data if isinstance(item, dict))
        else:
            log.warning(f"{name} 必须是 JSON 对象或数组，已跳过")
    return payloads


def _inject_credentials_from_env() -> None:
    """启动期凭据注入调度（fire-and-forget 后台任务，不阻塞启动）。"""
    payloads = _collect_env_credentials()
    if not payloads:
        return

    log.info(f"检测到环境变量凭据注入: {len(payloads)} 条，后台导入中")

    async def _run_import() -> None:
        # 循环依赖（panel.creds -> config -> ... 链上模块在 lifespan 阶段
        # 可能尚未完全就绪），延迟导入
        from src.panel.creds import _import_single_credential

        ok = 0
        for data in payloads:
            try:
                result = await _import_single_credential(data)
                if result.get("status") == "success":
                    ok += 1
                else:
                    log.warning(
                        f"环境变量凭据导入失败 ({result.get('email', 'unknown')}): "
                        f"{result.get('message', '未知原因')}"
                    )
            except Exception as e:
                log.warning(f"环境变量凭据导入异常: {type(e).__name__} - {e}")
        log.info(f"环境变量凭据注入完成: 成功 {ok}/{len(payloads)}")

    create_background_task(_run_import())


class IPWhitelistMiddleware:
    """
    IP 白名单中间件（纯 ASGI，覆盖面板与全部 API 路由）

    配置 ip_whitelist 非空时，仅允许命中白名单的客户端 IP 访问，
    其余请求直接返回 403。白名单为空时不做任何限制（热更新即时生效）。
    """

    _JSON_PREFIXES = (
        "/v1/",
        "/v1beta/",
        "/config/",
        "/creds/",
        "/auth/",
        "/usage-logs/",
        "/logs/",
        "/version/",
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            enabled, rules = await config.get_ip_whitelist_rules()
        except Exception as e:
            log.error(f"读取 IP 白名单配置失败，已放行本次请求: {e}")
            await self.app(scope, receive, send)
            return

        if enabled:
            client_ip = (scope.get("client") or (None, None))[0]
            if not client_ip or not config.ip_in_whitelist(client_ip, rules):
                log.warning(f"IP 白名单拦截请求: {client_ip} -> {scope.get('path', '')}")
                headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
                accept = headers.get("accept", "")
                response: JSONResponse | PlainTextResponse
                if "application/json" in accept or scope.get("path", "").startswith(self._JSON_PREFIXES):
                    response = JSONResponse(
                        status_code=403,
                        content={"error": {"message": "IP not allowed", "code": 403}},
                    )
                else:
                    response = PlainTextResponse("403 Forbidden: IP not allowed", status_code=403)
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


class PathPrefixMiddleware:
    """
    路径前缀剥离中间件（纯 ASGI）
    """

    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = prefix
        self.prefix_bytes = prefix.encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope["path"] = path[len(self.prefix):] or "/"
                raw_path = scope.get("raw_path")
                if isinstance(raw_path, bytes) and raw_path.startswith(self.prefix_bytes):
                    scope["raw_path"] = raw_path[len(self.prefix_bytes):] or b"/"
        await self.app(scope, receive, send)


# 创建FastAPI应用
app = FastAPI(
    title="AGY2API",
    description="Antigravity API proxy with OpenAI / Gemini / Claude compatibility",
    version="2.0.0",
    lifespan=lifespan,
)

# CORS 中间件：默认不启用（仅同源访问）；通配符 * 禁止与 allow_credentials=True 组合
_cors_origins = [
    origin.strip()
    for origin in os.environ.get("CORS_ALLOW_ORIGINS", "").split(",")
    if origin.strip()
]
if _cors_origins:
    allow_creds = "*" not in _cors_origins
    if not allow_creds:
        log.warning("CORS_ALLOW_ORIGINS 含 '*'，已自动禁用 allow_credentials 以避免安全风险")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=allow_creds,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    log.info(f"CORS 已启用，允许来源: {_cors_origins}")
else:
    log.info("CORS 未配置，仅允许同源访问（需跨域时设置 CORS_ALLOW_ORIGINS）")

# IP 白名单中间件（先于 CORS 与所有路由执行）
app.add_middleware(IPWhitelistMiddleware)

# 路径前缀剥离中间件（配置 PATH_PREFIX 时启用，先于白名单与所有路由执行）
path_prefix = os.environ.get("PATH_PREFIX", "").rstrip("/")
if path_prefix:
    app.add_middleware(PathPrefixMiddleware, prefix=path_prefix)
    log.info(f"已启用路径前缀剥离: {path_prefix}")

# 挂载路由器
app.include_router(antigravity_openai_router, prefix="", tags=["Antigravity OpenAI API"])
app.include_router(antigravity_gemini_router, prefix="", tags=["Antigravity Gemini API"])
app.include_router(antigravity_model_list_router, prefix="", tags=["Antigravity Model List"])
app.include_router(antigravity_anthropic_router, prefix="", tags=["Antigravity Anthropic Messages"])
app.include_router(panel_router, prefix="", tags=["Panel Interface"])

# 静态文件路由 - 使用项目根目录绝对路径定位 docs/
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_DOCS_DIR = os.path.join(_PROJECT_ROOT, "docs")
if os.path.isdir(_DOCS_DIR):
    app.mount("/docs", StaticFiles(directory=_DOCS_DIR), name="docs")


async def _resolve_server_bind_address() -> tuple:
    """
    解析服务绑定地址：环境变量优先，其次数据库配置，最后默认值。
    """
    host = port = None
    try:
        host = await config.get_server_host()
        port = await config.get_server_port()
    finally:
        try:
            await close_database()
        except Exception:
            pass
    return host, port


def main():
    """主启动函数：uvicorn 直接运行 ASGI 应用"""
    workers = int(os.environ.get("WORKERS", 1))

    # 绑定地址：环境变量 > 面板(数据库)配置 > 默认值。
    # 此前面板保存的 host/port 仅存库未被使用，重启后始终回落环境变量，
    # 现在让面板配置真正生效。
    try:
        host, port = asyncio.run(_resolve_server_bind_address())
    except Exception as e:
        log.warning(f"读取数据库中的 host/port 配置失败，使用环境变量/默认值: {e}")
        host = os.environ.get("HOST", "127.0.0.1")
        port = int(os.environ.get("PORT", 7861))

    log.info("=" * 60)
    log.info("启动 AGY2API")
    log.info("=" * 60)
    log.info(f"控制面板: http://127.0.0.1:{port}")
    if workers > 1:
        log.info(f"Worker 数量: {workers}")
    log.info("=" * 60)

    uvicorn.run(
        "web:app",
        host=host,
        port=port,
        workers=workers if workers > 1 else None,
        log_level="info",
    )


if __name__ == "__main__":
    main()
