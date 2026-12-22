"""
凭证管理（无状态函数封装）
以 email 为唯一键管理 Antigravity 凭证：负载均衡选取、自动 token 刷新、错误记录与模型级冷却。

全部函数直接使用全局数据库单例（get_database），无实例状态；
唯一的状态是 sticky 模式的当前粘性凭证指针（进程内模块级变量）。
"""

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from log import log

from config import get_credential_select_mode
from src import session_cache
from src.google_oauth_api import Credentials
from src.storage.database import get_database
from src.tasks import create_background_task
from src.upstream_errors import (
    is_permanent_oauth_error,
    truncate_error_body,
)

# sticky 模式的当前粘性凭证（进程内唯一状态）
_sticky_email: Optional[str] = None
# 按 email 串行化 token 刷新，避免并发请求同时触发多次 refresh
_refresh_locks: Dict[str, asyncio.Lock] = {}
# 记录凭证最近一次失败时间，避免在途较早的 success 任务覆盖更新的失败状态
_last_error_ts: Dict[str, float] = {}


def _get_refresh_lock(email: str) -> asyncio.Lock:
    lock = _refresh_locks.get(email)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[email] = lock
    return lock


# ====================== 凭证选取 ======================

async def get_valid_credential(
    model_name: Optional[str] = None,
    session_key: Optional[str] = None,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """
    获取可用凭证：按凭证选择模式选取，自动跳过禁用/冷却凭证。
    Token 失效时自动刷新；刷新失败（凭证永久失效）自动禁用并尝试下一个。

    凭证选择模式（config: credential_select_mode）:
    - random: 完全随机负载均衡（忽略 session_key）
    - cache:  会话缓存匹配——session_key 命中绑定时复用该凭证（prompt cache 亲和）
    - sticky: 粘性——尽量保持同一凭证直到其进入 CD 或被禁用

    Returns:
        (email, credential_data) 或 None
    """
    global _sticky_email
    database = await get_database()
    mode = await get_credential_select_mode()

    # cache 模式：先查会话绑定
    if mode == "cache" and session_key:
        bound_email = await session_cache.get_session_binding(session_key)
        if bound_email:
            result = await database.get_available_credential_by_email(
                bound_email, model_name=model_name
            )
            if result:
                log.debug(f"会话缓存命中: {bound_email}")
                final = await _validate_or_refresh(result[0], result[1])
                if final is None:
                    # 绑定凭证 token 永久失效等，解绑走正常选取
                    await session_cache.delete_session_binding(session_key)
                else:
                    return final
            else:
                # 绑定凭证不可用（禁用/CD/删除），解绑
                await session_cache.delete_session_binding(session_key)

    # sticky 模式：优先当前粘性凭证
    if mode == "sticky" and _sticky_email:
        result = await database.get_available_credential_by_email(
            _sticky_email, model_name=model_name
        )
        if result:
            final = await _validate_or_refresh(result[0], result[1])
            if final is not None:
                return final
        # 粘性凭证 CD/禁用/失效，清除指针换新
        _sticky_email = None

    # 通用随机选取（random 模式 / cache 未命中 / sticky 无可用粘性凭证）
    max_retries = 5
    tried_emails: set = set()  # 本轮已尝试且刷新失败的凭证，优先不再重复选中
    for attempt in range(max_retries):
        result = await database.get_next_available_credential(
            model_name=model_name, exclude_emails=tried_emails or None
        )

        if not result:
            if attempt == 0:
                log.warning(f"没有可用凭证 (model_name={model_name})")
            return None

        email, credential_data = result
        if email in tried_emails:
            # 排除后回退仍只剩已失败凭证，避免重复刷新死循环
            return None

        if await should_refresh_token(credential_data):
            log.debug(f"Token需要刷新: {email}")
            refreshed = await refresh_token(credential_data, email)
            if refreshed:
                await _after_picked(mode, email, session_key)
                return email, refreshed
            log.warning(
                f"Token刷新失败，尝试下一个凭证: {email} (attempt={attempt + 1}/{max_retries})"
            )
            tried_emails.add(email)
            continue

        await _after_picked(mode, email, session_key)
        return email, credential_data

    log.error(f"重试{max_retries}次后仍无可用凭证 (model_name={model_name})")
    return None


async def _validate_or_refresh(
    email: str, credential_data: Dict[str, Any]
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """对已选中的凭证做 token 校验；需要刷新则刷新并返回，永久失效返回 None"""
    if await should_refresh_token(credential_data):
        refreshed = await refresh_token(credential_data, email)
        if refreshed is None:
            return None
        credential_data = refreshed
    return email, credential_data


async def _after_picked(mode: str, email: str, session_key: Optional[str]) -> None:
    """凭证选取成功后的模式相关处理"""
    global _sticky_email
    try:
        if mode == "cache" and session_key:
            await session_cache.set_session_binding(session_key, email)
        elif mode == "sticky":
            _sticky_email = email
    except Exception as e:
        log.debug(f"记录凭证亲和失败（不影响请求）: {e}")


# ====================== 凭证增删改 ======================

async def add_credential(email: str, credential_data: Dict[str, Any]) -> bool:
    """新增或更新凭证（同 email 覆盖，自动去重）；返回是否写入成功"""
    database = await get_database()
    ok = await database.store_credential(email, credential_data)
    if ok:
        log.info(f"Credential added/updated: {email}")
    else:
        log.error(f"Credential write failed: {email}（数据库写入未生效）")
    return ok


async def remove_credential(email: str) -> bool:
    """删除凭证"""
    database = await get_database()
    try:
        await database.delete_credential(email)
        _refresh_locks.pop(email, None)
        _last_error_ts.pop(email, None)
        log.info(f"Credential removed: {email}")
        return True
    except Exception as e:
        log.error(f"Error removing credential {email}: {e}")
        return False


async def update_credential_state(email: str, state_updates: Dict[str, Any]) -> bool:
    """更新凭证状态字段（disabled/error_codes/tier/project_id 等）"""
    database = await get_database()
    try:
        success = await database.update_credential_state(email, state_updates)
        if not success:
            log.warning(f"Failed to update credential state: {email}")
        return success
    except Exception as e:
        log.error(f"Error updating credential state {email}: {e}")
        return False


async def set_cred_disabled(email: str, disabled: bool):
    """设置凭证的启用/禁用状态"""
    success = await update_credential_state(email, {"disabled": disabled})
    if success:
        log.info(f"Credential {'disabled' if disabled else 'enabled'}: {email}")
    return success


# ====================== API 调用结果记录 ======================

async def _record_success_if_fresh(
    database, email: str, model_name: Optional[str], start_ts: float
) -> None:
    if _last_error_ts.get(email, 0.0) > start_ts:
        return
    await database.record_success(email, model_name=model_name)


async def record_api_call_result(
    email: str,
    success: bool,
    error_code: Optional[int] = None,
    cooldown_until: Optional[float] = None,
    model_name: Optional[str] = None,
    error_message: Optional[str] = None,
):
    """
    记录 API 调用结果：
    - 成功：清除错误状态与该模型的冷却（fire-and-forget）
    - 失败：记录错误码/错误信息（保留有限长度与最近历史），必要时设置模型级冷却
    """
    database = await get_database()
    try:
        if success:
            start_ts = datetime.now(timezone.utc).timestamp()
            create_background_task(
                _record_success_if_fresh(database, email, model_name, start_ts)
            )
        elif error_code:
            _last_error_ts[email] = datetime.now(timezone.utc).timestamp()
            existing = await database.get_credential_errors(email)
            existing_codes = list(existing.get("error_codes") or [])
            existing_msgs = existing.get("error_messages")
            if not isinstance(existing_msgs, dict):
                existing_msgs = {}
            else:
                existing_msgs = dict(existing_msgs)

            if error_code not in existing_codes:
                existing_codes.append(error_code)
            existing_codes = existing_codes[-10:]

            if error_message:
                existing_msgs[str(error_code)] = truncate_error_body(error_message)
            # 清理过旧的 error_messages 键，只保留当前 error_codes 内的记录
            keep_keys = {str(c) for c in existing_codes}
            existing_msgs = {k: v for k, v in existing_msgs.items() if k in keep_keys}

            await update_credential_state(email, {
                "error_codes": existing_codes,
                "error_messages": existing_msgs,
            })

            if cooldown_until is not None and model_name:
                await database.set_model_cooldown(email, model_name, cooldown_until)
                log.info(
                    f"设置模型级冷却: {email}, model={model_name}, "
                    f"冷却至: {datetime.fromtimestamp(cooldown_until, timezone.utc).isoformat()}"
                )
    except Exception as e:
        log.error(f"Error recording API call result for {email}: {e}")


# ====================== Token 刷新 ======================

async def should_refresh_token(credential_data: Dict[str, Any]) -> bool:
    """检查 token 是否需要刷新（剩余有效期不足 5 分钟视为需要刷新）"""
    access_token = credential_data.get("access_token") or credential_data.get("token")
    if not access_token:
        return True

    expiry_str = credential_data.get("expiry")
    if not expiry_str:
        return True

    try:
        if not isinstance(expiry_str, str):
            return True
        normalized = expiry_str.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        expiry = datetime.fromisoformat(normalized)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        time_left = (expiry - datetime.now(timezone.utc)).total_seconds()
        return time_left <= 300  # 5 分钟缓冲

    except Exception as e:
        log.warning(f"解析过期时间失败: {e}，需要刷新")
        return True


async def refresh_token(
    credential_data: Dict[str, Any], email: str
) -> Optional[Dict[str, Any]]:
    """刷新 token 并保存（单飞行锁保护）；仅在确认永久失效时自动禁用，返回 None"""
    database = await get_database()
    lock = _get_refresh_lock(email)
    async with lock:
        # 拿到锁后重读一次数据库，避免并发请求重复刷新同一凭证
        latest = await database.get_credential(email)
        if latest and not await should_refresh_token(latest):
            return latest
        working = dict(latest or credential_data)

        try:
            creds = Credentials.from_dict(working)

            if not creds.refresh_token:
                log.error(f"没有refresh_token，无法刷新: {email}")
                await update_credential_state(email, {"disabled": True})
                log.warning(f"凭证已自动禁用（缺少refresh_token）: {email}")
                return None

            log.debug(f"正在刷新token: {email}")
            await creds.refresh()

            if creds.access_token:
                working["access_token"] = creds.access_token
                working["token"] = creds.access_token
            if creds.refresh_token:
                working["refresh_token"] = creds.refresh_token
            if creds.expires_at:
                working["expiry"] = (
                    creds.expires_at.isoformat()
                    if hasattr(creds.expires_at, "isoformat")
                    else str(creds.expires_at)
                )

            saved = await database.store_credential(email, working)
            if not saved:
                log.error(f"Token刷新成功但写库失败: {email}")
                return None
            log.info(f"Token刷新成功并已保存: {email}")
            return working

        except Exception as e:
            error_msg = str(e)
            log.error(f"Token刷新失败 {email}: {error_msg}")

            status_code = getattr(e, "status_code", None)
            response_body = getattr(e, "response_body", "") or ""
            content_type = getattr(e, "content_type", "") or ""

            if _is_permanent_refresh_failure(error_msg, status_code, response_body, content_type):
                log.warning(f"检测到凭证永久失效 (HTTP {status_code}): {email}")
                await record_api_call_result(
                    email,
                    False,
                    error_code=status_code or 400,
                    error_message=error_msg,
                )
                if await update_credential_state(email, {"disabled": True}):
                    log.warning(f"永久失效凭证已禁用: {email}")
            else:
                log.warning(f"Token刷新失败但非永久性错误 (HTTP {status_code})，不封禁凭证: {email}")

            return None


def _is_permanent_refresh_failure(
    error_msg: str,
    status_code: Optional[int] = None,
    response_body: str = "",
    content_type: str = "",
) -> bool:
    """判断是否是凭证永久失效（仅识别明确 OAuth 永久错误，排除 HTML 网关/瞬态错误）。"""
    if status_code in (429, 500, 502, 503, 504):
        return False
    combined = response_body or error_msg
    return is_permanent_oauth_error(status_code, combined, content_type)
