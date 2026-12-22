"""
Google OAuth2 认证模块
"""

import asyncio
import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from config import (
    get_googleapis_proxy_url,
    get_oauth_proxy_url,
)
from log import log

from src.httpx_client import get_async, post_async
from src.upstream_errors import classify_upstream_error, truncate_error_body

_OAUTH_REQUEST_TIMEOUT = 30.0


class TokenError(Exception):
    """Token相关错误"""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        response_body: str = "",
        content_type: str = "",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self.content_type = content_type


class Credentials:
    """凭证类"""

    def __init__(
        self,
        access_token: str,
        refresh_token: str = None,
        client_id: str = None,
        client_secret: str = None,
        expires_at: datetime = None,
        project_id: str = None,
    ):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.client_secret = client_secret
        self.expires_at = expires_at
        self.project_id = project_id

    def is_expired(self) -> bool:
        """检查token是否过期"""
        if not self.expires_at:
            return True

        expires_at = self.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        # 提前3分钟认为过期
        buffer = timedelta(minutes=3)
        return (expires_at - buffer) <= datetime.now(timezone.utc)

    async def refresh_if_needed(self) -> bool:
        """如果需要则刷新token"""
        if not self.is_expired():
            return False

        if not self.refresh_token:
            raise TokenError("需要刷新令牌但未提供")

        await self.refresh()
        return True

    async def refresh(self):
        """刷新访问令牌"""
        if not self.refresh_token:
            raise TokenError("无刷新令牌")

        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
        }

        try:
            oauth_base_url = await get_oauth_proxy_url()
            token_url = f"{oauth_base_url.rstrip('/')}/token"
            response = await post_async(
                token_url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=_OAUTH_REQUEST_TIMEOUT,
            )
            response.raise_for_status()

            token_data = response.json()
            if not isinstance(token_data, dict) or not isinstance(token_data.get("access_token"), str) or not token_data["access_token"]:
                raise TokenError("OAuth 响应缺少有效的 access_token", status_code=response.status_code)

            new_access_token = token_data["access_token"]
            new_expires_at = self.expires_at
            if "expires_in" in token_data:
                expires_in = int(token_data["expires_in"])
                current_utc = datetime.now(timezone.utc)
                new_expires_at = current_utc + timedelta(seconds=expires_in)
                log.debug(
                    f"Token刷新: 当前UTC时间={current_utc.isoformat()}, "
                    f"有效期={expires_in}秒, "
                    f"过期时间={new_expires_at.isoformat()}"
                )

            self.access_token = new_access_token
            self.expires_at = new_expires_at

            if isinstance(token_data.get("refresh_token"), str) and token_data["refresh_token"]:
                self.refresh_token = token_data["refresh_token"]

            log.debug(f"Token刷新成功，过期时间: {self.expires_at}")

        except TokenError:
            raise
        except Exception as e:
            status_code = None
            response_body = ""
            content_type = ""
            resp = getattr(e, "response", None)
            if resp is not None:
                status_code = getattr(resp, "status_code", None)
                content_type = resp.headers.get("content-type", "") if getattr(resp, "headers", None) else ""
                try:
                    response_body = resp.text or ""
                except Exception:
                    response_body = ""

            if status_code is not None:
                classified = classify_upstream_error(
                    status_code, response_body, {"content-type": content_type}
                )
                error_msg = f"Token刷新失败 (HTTP {status_code}): {classified['summary']}"
            else:
                error_msg = f"Token刷新失败: {str(e)}"

            log.error(error_msg)
            raise TokenError(
                error_msg,
                status_code=status_code,
                response_body=truncate_error_body(response_body),
                content_type=content_type,
            )

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Credentials":
        """从字典创建凭证"""
        # 处理过期时间（兼容 Z、+HH:MM、-HH:MM 与无时区 ISO 字符串）
        expires_at = None
        if "expiry" in data and data["expiry"]:
            expiry_str = data["expiry"]
            try:
                if isinstance(expiry_str, str):
                    normalized = expiry_str.strip()
                    if normalized.endswith("Z"):
                        normalized = normalized[:-1] + "+00:00"
                    parsed = datetime.fromisoformat(normalized)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    expires_at = parsed
            except ValueError:
                log.warning(f"无法解析过期时间: {expiry_str}")

        return cls(
            access_token=data.get("token") or data.get("access_token", ""),
            refresh_token=data.get("refresh_token"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            expires_at=expires_at,
            project_id=data.get("project_id"),
        )

    def to_dict(self) -> Dict[str, Any]:
        """转为字典"""
        result = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "project_id": self.project_id,
        }

        if self.expires_at:
            result["expiry"] = self.expires_at.isoformat()

        return result


class Flow:
    """OAuth流程类"""

    def __init__(
        self, client_id: str, client_secret: str, scopes: List[str], redirect_uri: str = None
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.scopes = scopes
        self.redirect_uri = redirect_uri

        self.auth_endpoint = "https://accounts.google.com/o/oauth2/auth"

        self.credentials: Optional[Credentials] = None
        # PKCE（对齐官方 CLI 授权请求：code_challenge_method=S256）
        self.code_verifier: Optional[str] = None

    def _generate_pkce_pair(self) -> Tuple[str, str]:
        """生成 PKCE code_verifier / S256 code_challenge"""
        verifier = secrets.token_urlsafe(64)[:128]
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        return verifier, challenge

    def get_auth_url(self, state: str = None, **kwargs) -> str:
        """生成授权URL（含 PKCE S256，对齐官方 CLI 的授权请求参数集）"""
        # 每次生成授权 URL 都重新生成 PKCE 配对（换取时使用最新一份）
        verifier, challenge = self._generate_pkce_pair()
        self.code_verifier = verifier

        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }

        if state:
            params["state"] = state

        params.update(kwargs)
        return f"{self.auth_endpoint}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> Credentials:
        """用授权码换取token"""
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "code": code,
            "grant_type": "authorization_code",
        }
        if self.code_verifier:
            data["code_verifier"] = self.code_verifier

        try:
            oauth_base_url = await get_oauth_proxy_url()
            token_url = f"{oauth_base_url.rstrip('/')}/token"
            response = await post_async(
                token_url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=_OAUTH_REQUEST_TIMEOUT,
            )
            response.raise_for_status()

            token_data = response.json()
            if not isinstance(token_data, dict) or not isinstance(token_data.get("access_token"), str) or not token_data["access_token"]:
                raise TokenError("OAuth 响应缺少有效的 access_token", status_code=response.status_code)

            # 计算过期时间
            expires_at = None
            if "expires_in" in token_data:
                expires_in = int(token_data["expires_in"])
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

            # 创建凭证对象
            self.credentials = Credentials(
                access_token=token_data["access_token"],
                refresh_token=token_data.get("refresh_token"),
                client_id=self.client_id,
                client_secret=self.client_secret,
                expires_at=expires_at,
            )

            return self.credentials

        except TokenError:
            raise
        except Exception as e:
            status_code = None
            response_body = ""
            content_type = ""
            resp = getattr(e, "response", None)
            if resp is not None:
                status_code = getattr(resp, "status_code", None)
                content_type = resp.headers.get("content-type", "") if getattr(resp, "headers", None) else ""
                try:
                    response_body = resp.text or ""
                except Exception:
                    response_body = ""
            if status_code is not None:
                classified = classify_upstream_error(
                    status_code, response_body, {"content-type": content_type}
                )
                error_msg = f"获取token失败 (HTTP {status_code}): {classified['summary']}"
            else:
                error_msg = f"获取token失败: {str(e)}"
            log.error(error_msg)
            raise TokenError(
                error_msg,
                status_code=status_code,
                response_body=truncate_error_body(response_body),
                content_type=content_type,
            )


# 工具函数
async def get_user_info(credentials: Credentials) -> Optional[Dict[str, Any]]:
    """获取用户信息"""
    await credentials.refresh_if_needed()

    try:
        googleapis_base_url = await get_googleapis_proxy_url()
        userinfo_url = f"{googleapis_base_url.rstrip('/')}/oauth2/v2/userinfo"
        response = await get_async(
            userinfo_url,
            headers={"Authorization": f"Bearer {credentials.access_token}"},
            timeout=_OAUTH_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception as e:
        log.error(f"获取用户信息失败: {e}")
        return None


async def get_user_email(credentials: Credentials) -> Optional[str]:
    """获取用户邮箱地址"""
    try:
        # 调用Google userinfo API获取邮箱（内部会按需刷新凭证）
        user_info = await get_user_info(credentials)
        if user_info:
            email = user_info.get("email")
            if email:
                log.info(f"成功获取邮箱地址: {email}")
                return email
            else:
                log.warning(f"userinfo响应中没有邮箱信息: {user_info}")
                return None
        else:
            log.warning("获取用户信息失败")
            return None

    except Exception as e:
        log.error(f"获取用户邮箱失败: {e}")
        return None


def _map_raw_tier(raw_tier: Optional[str]) -> Optional[str]:
    """将 loadCodeAssist 返回的 raw tier 按关键词映射为统一 tier（小写）。"""
    if not raw_tier or not isinstance(raw_tier, str):
        return None

    lowered = raw_tier.lower()
    if "ultra" in lowered:
        return "ultra"
    if "pro" in lowered:
        return "pro"
    if "free" in lowered:
        return "free"

    return "free"


async def fetch_project_id_and_tier_with_status(
    access_token: str,
    user_agent: str,
    api_base_url: str,
) -> Tuple[Optional[str], Optional[str], bool, Optional[str]]:
    """
    从 API 获取 project_id 和订阅等级，同时返回真实调用状态。

    Returns:
        (project_id, subscription_tier, ok, error_summary)
        subscription_tier 可能是 "free", "pro", "ultra" 或 None
    """
    headers = {
        'User-Agent': user_agent,
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'Accept-Encoding': 'gzip'
    }

    try:
        project_id, raw_tier = await _try_load_code_assist(api_base_url, headers)
        subscription_tier = _map_raw_tier(raw_tier)

        if raw_tier:
            log.info(
                f"[fetch_project_id_and_tier] Raw tier '{raw_tier}' mapped to '{subscription_tier}'"
            )

        if project_id:
            return project_id, subscription_tier, True, None

        log.warning("[fetch_project_id_and_tier] loadCodeAssist did not return project_id")
        return "aicode-consumers", subscription_tier, False, "loadCodeAssist 未返回 project_id（账号可能未激活）"

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        log.warning(f"[fetch_project_id_and_tier] loadCodeAssist failed: {error_msg}")
        return "aicode-consumers", None, False, str(e)


async def fetch_project_id_and_tier(
    access_token: str,
    user_agent: str,
    api_base_url: str,
) -> Tuple[Optional[str], Optional[str]]:
    """
    从 API 获取 project_id 和订阅等级（兼容旧签名）。

    Returns:
        (project_id, subscription_tier)
        subscription_tier 可能是 "free", "pro", "ultra" 或 None（获取失败时回退 project_id 为 "aicode-consumers"）
    """
    project_id, subscription_tier, ok, _ = await fetch_project_id_and_tier_with_status(
        access_token, user_agent, api_base_url
    )
    if not ok:
        log.warning("[fetch_project_id_and_tier] 使用回退 project_id: aicode-consumers")
    return project_id, subscription_tier


async def _try_load_code_assist(
    api_base_url: str,
    headers: dict
) -> Tuple[Optional[str], Optional[str]]:
    """
    尝试通过 loadCodeAssist 获取 project_id 和订阅等级

    Returns:
        (project_id, subscription_tier) 元组
    """
    request_url = f"{api_base_url.rstrip('/')}/v1internal:loadCodeAssist"
    request_body = {
        "metadata": {
            "ideType": "ANTIGRAVITY"
        }
    }

    log.debug(f"[loadCodeAssist] Fetching project_id from: {request_url}")
    log.debug(f"[loadCodeAssist] Request body: {request_body}")

    response = await post_async(
        request_url,
        json=request_body,
        headers=headers,
        timeout=_OAUTH_REQUEST_TIMEOUT,
    )

    log.debug(f"[loadCodeAssist] Response status: {response.status_code}")

    if response.status_code == 200:
        response_text = response.text
        log.debug(f"[loadCodeAssist] Response body: {response_text[:1000]}")

        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("loadCodeAssist 响应不是 JSON 对象")
        log.debug(f"[loadCodeAssist] Response JSON keys: {list(data.keys())}")

        # 提取订阅等级 - 优先使用 paidTier（更准确反映实际权益）
        paid_tier = data.get("paidTier") if isinstance(data.get("paidTier"), dict) else {}
        current_tier = data.get("currentTier") if isinstance(data.get("currentTier"), dict) else {}

        # paidTier.id 优先，然后是 currentTier.id
        subscription_tier = None
        if paid_tier.get("id"):
            subscription_tier = paid_tier.get("id")
            log.info(f"[loadCodeAssist] Found paidTier: {subscription_tier}")
        elif current_tier.get("id"):
            subscription_tier = current_tier.get("id")
            log.info(f"[loadCodeAssist] Found currentTier: {subscription_tier}")

        # 检查是否有 currentTier（表示用户已激活）
        if current_tier:
            log.info("[loadCodeAssist] User is already activated")

            # 使用服务器返回的 project_id（兼容字符串或对象形态）
            raw_project = data.get("cloudaicompanionProject")
            project_id = None
            if isinstance(raw_project, str) and raw_project.strip():
                project_id = raw_project.strip()
            elif isinstance(raw_project, dict):
                nested = raw_project.get("id") or raw_project.get("projectId")
                if isinstance(nested, str) and nested.strip():
                    project_id = nested.strip()

            if project_id:
                log.info(f"[loadCodeAssist] Successfully fetched project_id: {project_id}, tier: {subscription_tier}")
                return project_id, subscription_tier

            log.warning("[loadCodeAssist] No project_id in response")
            return None, subscription_tier
        else:
            log.info("[loadCodeAssist] User not activated yet (no currentTier)")
            return None, subscription_tier
    else:
        classified = classify_upstream_error(
            response.status_code, response.text or "", dict(response.headers)
        )
        log.warning(f"[loadCodeAssist] Failed: HTTP {response.status_code} - {classified['summary']}")
        raise Exception(f"HTTP {response.status_code}: {classified['summary']}")
