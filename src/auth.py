"""
认证API模块（仅支持 Antigravity 凭证模式）
"""

import asyncio
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from datetime import timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

import oauthlib.oauth2.rfc6749.parameters

from config import get_config_value, get_antigravity_api_url, verify_panel_password
from log import log

from .google_oauth_api import (
    Credentials,
    Flow,
    fetch_project_id_and_tier_with_status,
    get_user_email,
)
from .storage.database import get_database
from .utils import (
    ANTIGRAVITY_CLIENT_ID,
    ANTIGRAVITY_CLIENT_SECRET,
    ANTIGRAVITY_SCOPES,
    CALLBACK_HOST,
    get_antigravity_user_agent,
)


async def get_callback_port():
    """获取OAuth回调端口"""
    return int(await get_config_value("oauth_callback_port", "11451", "OAUTH_CALLBACK_PORT"))


def _prepare_credentials_data(credentials: Credentials, project_id: str, subscription_tier: str = None) -> Dict[str, Any]:
    """准备凭证数据字典（Antigravity模式）"""
    creds_data = {
        "client_id": ANTIGRAVITY_CLIENT_ID,
        "client_secret": ANTIGRAVITY_CLIENT_SECRET,
        "token": credentials.access_token,
        "refresh_token": credentials.refresh_token,
        "project_id": project_id,
    }
    if subscription_tier:
        creds_data["tier"] = subscription_tier

    if credentials.expires_at:
        if credentials.expires_at.tzinfo is None:
            expiry_utc = credentials.expires_at.replace(tzinfo=timezone.utc)
        else:
            expiry_utc = credentials.expires_at
        creds_data["expiry"] = expiry_utc.isoformat()

    return creds_data


def _cleanup_auth_flow_server(state: str):
    """清理认证流程的服务器资源"""
    with _auth_flows_lock:
        flow_data_to_clean = auth_flows.pop(state, None)
    if flow_data_to_clean:
        try:
            if flow_data_to_clean.get("server"):
                server = flow_data_to_clean["server"]
                port = flow_data_to_clean.get("callback_port")
                async_shutdown_server(server, port)
        except Exception as e:
            log.debug(f"关闭服务器时出错: {e}")


@contextmanager
def _patch_oauthlib_validation():
    """临时放宽 oauthlib 的 token 参数验证（Warning 不再中断），退出时恢复"""
    module = oauthlib.oauth2.rfc6749.parameters
    original_validate = module.validate_token_parameters

    def patched_validate(params):
        try:
            return original_validate(params)
        except Warning:
            pass

    module.validate_token_parameters = patched_validate
    try:
        yield
    finally:
        module.validate_token_parameters = original_validate


# 全局状态管理 - 严格限制大小，使用锁保护跨线程读写
auth_flows: Dict[str, Dict[str, Any]] = {}  # 存储进行中的认证流程
_auth_flows_lock = threading.Lock()
MAX_AUTH_FLOWS = 20  # 严格限制最大认证流程数
DEFAULT_PROJECT_ID = "aicode-consumers"  # 获取不到 project_id 时的回退值


def _mask_state(state: Optional[str]) -> str:
    if not state:
        return "None"
    return f"***{state[-6:]}" if len(state) > 6 else "***"


def cleanup_expired_flows():
    """清理过期的认证流程"""
    current_time = time.time()
    EXPIRY_TIME = 600  # 10分钟过期

    removed_flows = []
    with _auth_flows_lock:
        states_to_remove = [
            state
            for state, flow_data in auth_flows.items()
            if current_time - flow_data.get("created_at", 0) > EXPIRY_TIME
        ]
        for state in states_to_remove:
            flow_data = auth_flows.pop(state, None)
            if flow_data:
                removed_flows.append(flow_data)

    for flow_data in removed_flows:
        try:
            if flow_data.get("server"):
                async_shutdown_server(flow_data["server"], flow_data.get("callback_port"))
        except Exception as e:
            log.debug(f"清理过期流程时启动异步关闭服务器失败: {e}")

    if removed_flows:
        log.info(f"清理了 {len(removed_flows)} 个过期的认证流程")


async def find_available_port(start_port: int = None) -> int:
    """动态查找可用端口（仅绑定回环地址 127.0.0.1）"""
    if start_port is None:
        start_port = await get_callback_port()

    for port in range(start_port, start_port + 100):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("127.0.0.1", port))
                log.info(f"找到可用端口: {port}")
                return port
        except OSError:
            continue

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            log.info(f"系统分配可用端口: {port}")
            return port
    except OSError as e:
        log.error(f"无法找到可用端口: {e}")
        raise RuntimeError("无法找到可用端口")


def create_callback_server(port: int) -> HTTPServer:
    """创建指定端口的回调服务器（仅监听 127.0.0.1），优化快速关闭"""
    try:
        server = HTTPServer(("127.0.0.1", port), AuthCallbackHandler)
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.timeout = 1.0
        log.info(f"创建OAuth回调服务器，监听 127.0.0.1:{port}")
        return server
    except OSError as e:
        log.error(f"创建端口{port}的服务器失败: {e}")
        raise


class AuthCallbackHandler(BaseHTTPRequestHandler):
    """OAuth回调处理器"""

    def do_GET(self):
        query_components = parse_qs(urlparse(self.path).query)
        code = query_components.get("code", [None])[0]
        state = query_components.get("state", [None])[0]
        oauth_error = query_components.get("error", [None])[0]
        oauth_error_desc = query_components.get("error_description", [""])[0]

        log.info(
            f"收到OAuth回调: code={'已获取' if code else '未获取'}, "
            f"error={oauth_error or '无'}, state={_mask_state(state)}"
        )

        if oauth_error and state:
            with _auth_flows_lock:
                flow_data = auth_flows.get(state)
                if flow_data:
                    flow_data["error"] = f"{oauth_error}: {oauth_error_desc}".strip(": ")
                    flow_data["completed"] = True
            self.send_response(400)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<h1>Authentication failed.</h1><p>Authorization was denied or cancelled. Please return to the panel and try again.</p>"
            )
            return

        matched = False
        if code and state:
            with _auth_flows_lock:
                flow_data = auth_flows.get(state)
                if flow_data:
                    flow_data["code"] = code
                    flow_data["completed"] = True
                    matched = True

        if matched:
            log.info(f"OAuth回调成功处理: state={_mask_state(state)}")
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<h1>OAuth authentication successful!</h1><p>You can close this window. Please return to the original page and click 'Get Credentials' button.</p>"
            )
        else:
            self.send_response(400)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<h1>Authentication failed.</h1><p>Please try again.</p>")

    def log_message(self, format, *args):
        pass


async def create_auth_url(
    project_id: Optional[str] = None, user_session: str = None
) -> Dict[str, Any]:
    """创建认证URL，支持动态端口分配（Antigravity模式）"""
    callback_server = None
    callback_port = None
    try:
        # 先清理过期流程，避免误淘汰活跃流程
        cleanup_expired_flows()

        callback_port = await find_available_port()
        callback_url = f"http://{CALLBACK_HOST}:{callback_port}"

        try:
            callback_server = create_callback_server(callback_port)
            server_thread = threading.Thread(
                target=callback_server.serve_forever,
                daemon=True,
                name=f"OAuth-Server-{callback_port}",
            )
            server_thread.start()
            log.info(f"OAuth回调服务器已启动，端口: {callback_port}")
        except Exception as e:
            log.error(f"启动回调服务器失败: {e}")
            return {
                "success": False,
                "error": f"无法启动OAuth回调服务器，端口{callback_port}: {str(e)}",
            }

        flow = Flow(
            client_id=ANTIGRAVITY_CLIENT_ID,
            client_secret=ANTIGRAVITY_CLIENT_SECRET,
            scopes=ANTIGRAVITY_SCOPES,
            redirect_uri=callback_url,
        )

        # state 仅使用随机不透明令牌，绝不嵌入面板会话令牌或明文密码
        state = secrets.token_urlsafe(32)
        auth_url = flow.get_auth_url(state=state)

        evicted_flow = None
        with _auth_flows_lock:
            if len(auth_flows) >= MAX_AUTH_FLOWS:
                oldest_state = min(auth_flows.keys(), key=lambda k: auth_flows[k].get("created_at", 0))
                evicted_flow = auth_flows.pop(oldest_state, None)
                log.debug(f"Removed oldest auth flow: {_mask_state(oldest_state)}")

            auth_flows[state] = {
                "flow": flow,
                "project_id": project_id,
                "user_session": user_session,
                "callback_port": callback_port,
                "callback_url": callback_url,
                "server": callback_server,
                "server_thread": server_thread,
                "code": None,
                "error": None,
                "completed": False,
                "created_at": time.time(),
                "auto_project_detection": project_id is None,
            }

        if evicted_flow and evicted_flow.get("server"):
            try:
                async_shutdown_server(evicted_flow["server"], evicted_flow.get("callback_port"))
            except Exception as e:
                log.warning(f"Failed to cleanup old auth flow server: {e}")

        log.info(f"OAuth流程已创建: state={_mask_state(state)}, project_id={project_id}")
        log.info(f"用户需要访问认证URL，然后OAuth会回调到 {callback_url}")
        log.info(f"为此认证流程分配的端口: {callback_port}")

        return {
            "auth_url": auth_url,
            "state": state,
            "callback_port": callback_port,
            "success": True,
            "auto_project_detection": project_id is None,
            "detected_project_id": project_id,
        }

    except Exception as e:
        if callback_server is not None:
            async_shutdown_server(callback_server, callback_port)
        log.error(f"创建认证URL失败: {e}")
        return {"success": False, "error": str(e)}


async def _save_antigravity_credential(
    credentials: Credentials,
    state: str,
    flow_data: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Antigravity模式：自动获取 email / project_id / tier 并保存凭证（email 为唯一键）

    Returns:
        认证成功的结果字典
    """
    email = None
    try:
        email = await get_user_email(credentials)
    except Exception as e:
        log.warning(f"自动获取邮箱失败: {e}")

    if not email:
        _cleanup_auth_flow_server(state)
        log.error("Antigravity OAuth认证失败：无法获取邮箱")
        return {"success": False, "error": "无法获取账户邮箱，认证失败"}

    email = email.strip().lower()

    log.info("Antigravity模式：从API获取project_id/tier...")
    antigravity_url = await get_antigravity_api_url()
    project_id, subscription_tier, project_ok, project_err = await fetch_project_id_and_tier_with_status(
        credentials.access_token,
        get_antigravity_user_agent(),
        antigravity_url,
    )
    if project_ok and project_id:
        log.info(f"成功从API获取project_id: {project_id}, tier: {subscription_tier}")
    else:
        project_id = project_id or DEFAULT_PROJECT_ID
        log.warning(f"无法从API获取project_id ({project_err})，使用默认project_id: {project_id}")

    if not subscription_tier:
        subscription_tier = "free"
        log.warning("无法从API获取订阅等级，tier 兜底为 free")

    database = await get_database()
    creds_data = _prepare_credentials_data(
        credentials, project_id, subscription_tier=subscription_tier
    )
    stored = await database.store_credential(email, creds_data)
    if not stored:
        _cleanup_auth_flow_server(state)
        log.error(f"Antigravity OAuth认证失败：凭证写入数据库失败 {email}")
        return {
            "success": False,
            "error": (
                "凭证写入数据库失败，凭证未保存！请查看服务日志中的"
                "「写入凭证失败」记录定位数据库错误（常见原因：POSTGRESQL_URI "
                "未配置或不可达、数据库连接数/权限问题）。"
            ),
        }

    saved = await database.get_credential(email)
    if not saved or not (saved.get("refresh_token") or saved.get("access_token")):
        _cleanup_auth_flow_server(state)
        log.error(f"Antigravity OAuth认证失败：凭证写入后回读不到 {email}")
        return {
            "success": False,
            "error": "凭证写入数据库后回读失败，凭证未真正入库。请查看服务日志。",
        }

    try:
        default_state = {
            "error_codes": [],
            "error_messages": {},
            "model_cooldowns": {},
            "disabled": False,
            "last_success": time.time(),
            "tier": subscription_tier,
            "project_id": project_id,
        }
        state_ok = await database.update_credential_state(email, default_state)
        if state_ok:
            log.info(f"凭证已保存: {email} (tier={subscription_tier})")
        else:
            log.warning(f"创建默认状态记录未生效 {email}（凭证行本身已写入）")
    except Exception as e:
        log.warning(f"创建默认状态记录失败 {email}: {e}")

    _cleanup_auth_flow_server(state)

    log.info("Antigravity OAuth认证成功，凭证已保存")
    return {
        "success": True,
        "credentials": creds_data,
        "email": email,
        "tier": subscription_tier,
        "auto_detected_project": bool(project_ok and project_id),
        "storage_backend": database.backend_type,
        "storage_persistent": database.backend_type == "postgresql",
        "storage_warning": _storage_persistence_warning(database.backend_type),
    }


def _storage_persistence_warning(backend: str) -> str:
    """临时存储（SQLite）时返回持久化警示文案；持久化后端返回空串。"""
    if backend == "postgresql":
        return ""
    return (
        "。⚠️ 注意：当前使用临时 SQLite 存储，服务重启/重新部署/休眠唤醒后"
        "新增凭证会丢失！请配置 POSTGRESQL_URI（外部 PostgreSQL）持久化，"
        "或把此凭据加入 CREDENTIALS_JSON 环境变量以随启动自动恢复。"
    )


async def asyncio_complete_auth_flow(
    project_id: Optional[str] = None, user_session: str = None
) -> Dict[str, Any]:
    """异步完成认证流程（Antigravity模式）"""
    state = None
    try:
        log.info(f"asyncio_complete_auth_flow开始执行: project_id={project_id}")

        flow_data = None
        with _auth_flows_lock:
            snapshot = list(auth_flows.items())

        if project_id:
            log.info(f"尝试匹配指定的项目ID: {project_id}")
            for s, data in snapshot:
                if data["project_id"] == project_id:
                    if user_session and data.get("user_session") == user_session:
                        state = s
                        flow_data = dict(data)
                        break
                    elif not state and not user_session:
                        state = s
                        flow_data = dict(data)

        if not state:
            log.info("没有找到指定项目的流程，查找自动检测流程")
            completed_flows = []
            pending_flows = []
            for s, data in snapshot:
                if not data.get("auto_project_detection", False):
                    continue
                if user_session and data.get("user_session") != user_session:
                    continue
                if data.get("code") or data.get("error"):
                    completed_flows.append((s, dict(data), data.get("created_at", 0)))
                else:
                    pending_flows.append((s, dict(data), data.get("created_at", 0)))

            if completed_flows:
                completed_flows.sort(key=lambda x: x[2], reverse=True)
                state, flow_data, _ = completed_flows[0]
            elif pending_flows:
                pending_flows.sort(key=lambda x: x[2], reverse=True)
                state, flow_data, _ = pending_flows[0]

        if not state or not flow_data:
            log.error("未找到对应的认证流程")
            return {"success": False, "error": "未找到对应的认证流程，请先点击获取认证链接"}

        log.info(f"找到认证流程: state={_mask_state(state)}")

        max_wait_time = 60
        wait_interval = 1
        waited = 0

        while waited < max_wait_time:
            with _auth_flows_lock:
                current = auth_flows.get(state)
                if current is None:
                    return {"success": False, "error": "认证流程已过期或被清理，请重新发起认证"}
                flow_data = dict(current)

            if flow_data.get("error"):
                _cleanup_auth_flow_server(state)
                return {"success": False, "error": f"OAuth 授权失败: {flow_data['error']}"}

            if flow_data.get("code"):
                log.info(f"检测到OAuth授权码，开始处理凭证 (等待时间: {waited}秒)")
                break

            if waited % 5 == 0 and waited > 0:
                log.info(f"仍在等待OAuth授权... ({waited}/{max_wait_time}秒)")

            await asyncio.sleep(wait_interval)
            waited += wait_interval

        if not flow_data.get("code"):
            log.error(f"等待OAuth回调超时，等待了{waited}秒")
            _cleanup_auth_flow_server(state)
            return {
                "success": False,
                "error": "等待OAuth回调超时，请确保完成了浏览器中的认证并看到成功页面",
            }

        flow = flow_data["flow"]
        auth_code = flow_data["code"]

        log.info("开始使用授权码换取凭证")

        with _patch_oauthlib_validation():
            try:
                credentials = await flow.exchange_code(auth_code)
                log.info("成功获取访问令牌")
                return await _save_antigravity_credential(credentials, state, flow_data)
            except Exception as e:
                _cleanup_auth_flow_server(state)
                log.error(f"获取凭证失败: {e}")
                return {"success": False, "error": f"获取凭证失败: {str(e)}"}

    except Exception as e:
        if state:
            _cleanup_auth_flow_server(state)
        log.error(f"异步完成认证流程失败: {e}")
        return {"success": False, "error": str(e)}


async def complete_auth_flow_from_callback_url(
    callback_url: str,
    project_id: Optional[str] = None,
    user_session: Optional[str] = None,
) -> Dict[str, Any]:
    """从回调URL直接完成认证流程，无需启动本地服务器（Antigravity模式）"""
    state = None
    try:
        parsed_url = urlparse(callback_url)
        query_params = parse_qs(parsed_url.query)

        if "error" in query_params:
            err = query_params["error"][0]
            desc = query_params.get("error_description", [""])[0]
            return {"success": False, "error": f"OAuth 授权失败: {err} {desc}".strip()}

        if "state" not in query_params or "code" not in query_params:
            return {"success": False, "error": "回调URL缺少必要参数 (state 或 code)"}

        state = query_params["state"][0]
        code = query_params["code"][0]

        log.info(f"从回调URL解析到OAuth参数: state={_mask_state(state)}")

        with _auth_flows_lock:
            raw_flow = auth_flows.get(state)
            flow_data = dict(raw_flow) if raw_flow else None

        if not flow_data:
            return {
                "success": False,
                "error": "未找到对应的认证流程，请先启动认证",
            }

        expected_session = flow_data.get("user_session")
        if user_session and expected_session and expected_session != user_session:
            return {
                "success": False,
                "error": "认证流程会话不匹配，请重新启动认证",
            }

        flow = flow_data["flow"]

        with _patch_oauthlib_validation():
            try:
                credentials = await flow.exchange_code(code)
                log.info("成功获取访问令牌")
                return await _save_antigravity_credential(credentials, state, flow_data)
            except Exception as e:
                _cleanup_auth_flow_server(state)
                log.error(f"从回调URL获取凭证失败: {e}")
                return {"success": False, "error": f"获取凭证失败: {str(e)}"}

    except Exception as e:
        log.error(f"从回调URL完成认证流程失败: {e}")
        return {"success": False, "error": str(e)}


def async_shutdown_server(server, port):
    """异步关闭OAuth回调服务器，避免阻塞主流程"""

    def shutdown_server_async():
        try:
            # 设置一个标志来跟踪关闭状态
            shutdown_completed = threading.Event()

            def do_shutdown():
                try:
                    server.shutdown()
                    server.server_close()
                except Exception:
                    pass
                finally:
                    shutdown_completed.set()

            # 在单独的线程中执行shutdown，避免死锁
            shutdown_thread = threading.Thread(target=do_shutdown, daemon=True)
            shutdown_thread.start()

            # 最多等待2秒
            shutdown_completed.wait(timeout=2.0)

            # 如果没有完成，尝试强制关闭socket
            if not shutdown_completed.is_set():
                try:
                    server.socket.close()
                except Exception:
                    pass

            log.info(f"OAuth回调服务器已关闭 (端口: {port})")

        except Exception as e:
            log.debug(f"关闭服务器时出错: {e}")

    # 在新线程中执行关闭操作
    shutdown_thread = threading.Thread(target=shutdown_server_async, daemon=True)
    shutdown_thread.start()


def get_auth_status(project_id: str) -> Dict[str, Any]:
    """获取认证状态"""
    for state, flow_data in auth_flows.items():
        if flow_data["project_id"] == project_id:
            return {
                "status": "completed" if flow_data["completed"] else "pending",
                "state": state,
                "created_at": flow_data["created_at"],
            }

    return {"status": "not_found"}


async def verify_password(password: str) -> bool:
    """验证密码（面板登录使用；哈希存储与旧明文均兼容，常量时间比较）"""
    return await verify_panel_password(password)
