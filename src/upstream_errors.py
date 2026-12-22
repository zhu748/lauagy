"""上游错误分类、HTML 摘要提取与端点 URL 校验工具。"""

import email.utils
import html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

DEFAULT_ANTIGRAVITY_API_URL = "https://daily-cloudcode-pa.googleapis.com"
DEFAULT_OAUTH_PROXY_URL = "https://oauth2.googleapis.com"
DEFAULT_GOOGLEAPIS_PROXY_URL = "https://www.googleapis.com"

# 已知已被 Google 锁定为仅限内部访问的 sandbox 端点主机名
LOCKED_SANDBOX_HOSTS = frozenset({
    "daily-cloudcode-pa.sandbox.googleapis.com",
})

# 入库 / 日志保留的原始错误正文长度上限（防止 HTML 错误页或大响应体撑爆内存与数据库）
MAX_STORED_ERROR_LEN = 2000
MAX_LOG_ERROR_LEN = 600

# OAuth 刷新阶段确认属于凭证永久失效的错误标识
PERMANENT_OAUTH_ERROR_CODES = (
    "invalid_grant",
    "refresh_token_expired",
    "invalid_refresh_token",
    "unauthorized_client",
    "invalid_client",
    "access_denied",
)

_ERROR_CODE_RE = re.compile(r"(Error\s*Code\s*:?\s*\d+)", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_DENY_URL_RE = re.compile(r"url=(https?://[^\s&\"'<>]+)", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\s]")


def normalize_base_url(url: str, *, field_name: str = "URL") -> str:
    """规范化并校验 http(s) 基础端点 URL（去空白、去末尾斜杠）。

    Raises:
        ValueError: URL 为空、含非法字符、协议不是 http/https 或缺少主机名。
    """
    if not isinstance(url, str):
        raise ValueError(f"{field_name} 必须是字符串")
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        raise ValueError(f"{field_name} 不能为空")
    if _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError(f"{field_name} 不能包含空白或控制字符")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field_name} 必须是以 http:// 或 https:// 开头的有效地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} 不应包含内嵌账号密码")
    return cleaned


def is_locked_sandbox_url(url: Optional[str]) -> bool:
    """判断 URL 是否指向已知被锁定的 Google sandbox 端点。"""
    if not url or not isinstance(url, str):
        return False
    try:
        host = (urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCKED_SANDBOX_HOSTS


def _get_header_ci(headers: Optional[Mapping[str, str]], name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return ""


def is_html_body(body: str, content_type: Optional[str] = None) -> bool:
    """判断响应体是否为 HTML 页面（ÜberProxy / 反代网关错误页等）。"""
    if content_type and "text/html" in content_type.lower():
        return True
    if not body:
        return False
    head = body.lstrip()[:256].lower()
    return (
        head.startswith("<!doctype html")
        or head.startswith("<html")
        or "<title>" in head
        or ("<head" in head and "<body" in body[:4096].lower())
    )


class _SimpleHTMLTextExtractor(HTMLParser):
    """安全提取 HTML 中的 title 与正文可见文本（忽略 script/style/img/svg）。"""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_heading = False
        self.title_parts: list[str] = []
        self.heading_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3"):
            self._in_heading = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3"):
            self._in_heading = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = _WHITESPACE_RE.sub(" ", data).strip()
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        elif self._in_heading:
            self.heading_parts.append(cleaned)
            self.text_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned)


def extract_html_error_summary(html_text: str) -> Dict[str, str]:
    """从 HTML 错误页提取标题、错误码、目标 URL 和精简摘要。"""
    parser = _SimpleHTMLTextExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass

    title = html.unescape(" ".join(parser.title_parts)).strip()
    heading = html.unescape(" ".join(parser.heading_parts)).strip()
    full_text = html.unescape(" ".join(parser.text_parts)).strip()

    error_code_match = _ERROR_CODE_RE.search(full_text)
    error_code = error_code_match.group(1) if error_code_match else ""

    deny_url_match = _DENY_URL_RE.search(html_text)
    target_url = html.unescape(deny_url_match.group(1)) if deny_url_match else ""

    summary_parts = [p for p in (title, error_code, heading) if p]
    deduped: list[str] = []
    for part in summary_parts:
        if not any(part in existing for existing in deduped):
            deduped.append(part)
    summary = " | ".join(deduped) if deduped else full_text[:240]
    if len(summary) > 360:
        summary = summary[:357] + "..."

    return {
        "title": title[:160],
        "error_code": error_code[:64],
        "target_url": target_url[:300],
        "summary": summary,
    }


def parse_retry_after_header(headers: Optional[Mapping[str, str]]) -> Optional[float]:
    """解析 HTTP Retry-After 响应头（支持秒数或 HTTP 日期），返回秒数。"""
    raw = _get_header_ci(headers, "retry-after").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return max(0.0, seconds) if seconds >= 0 else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def truncate_error_body(text: str, limit: int = MAX_STORED_ERROR_LEN) -> str:
    """安全截断过长的错误响应体。"""
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, total {len(text)} chars]"


def _safe_http_url(value: Any) -> str:
    """校验并返回合法的 http(s) URL（保留原路径与查询参数，过滤控制字符与危险协议）。"""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or _CONTROL_CHAR_RE.search(cleaned):
        return ""
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return cleaned


def _extract_google_rpc_info(body: str) -> Dict[str, str]:
    """从 Google JSON 错误体提取 message / status / reason 及验证链接信息。"""
    result = {
        "message": "",
        "status": "",
        "reason": "",
        "validation_url": "",
        "validation_url_link_text": "",
        "help_url": "",
        "help_description": "",
    }
    if not body:
        return result
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return result
    if not isinstance(payload, dict):
        return result
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        st = err.get("status")
        if isinstance(msg, str):
            result["message"] = msg.strip()
        if isinstance(st, str):
            result["status"] = st.strip()
        details = err.get("details")
        if isinstance(details, list):
            for item in details:
                if not isinstance(item, dict):
                    continue
                if not result["reason"] and isinstance(item.get("reason"), str):
                    result["reason"] = item["reason"].strip()
                metadata = item.get("metadata")
                if not result["validation_url"] and isinstance(metadata, dict):
                    url = _safe_http_url(metadata.get("validation_url"))
                    if url:
                        result["validation_url"] = url
                        link_text = metadata.get("validation_url_link_text")
                        if isinstance(link_text, str):
                            result["validation_url_link_text"] = link_text.strip()
                links = item.get("links")
                if not result["help_url"] and isinstance(links, list):
                    for link in links:
                        if not isinstance(link, dict):
                            continue
                        url = _safe_http_url(link.get("url"))
                        if url:
                            result["help_url"] = url
                            desc = link.get("description")
                            if isinstance(desc, str):
                                result["help_description"] = desc.strip()
                            break
    elif isinstance(err, str):
        result["message"] = err.strip()
        desc = payload.get("error_description")
        if isinstance(desc, str) and desc.strip():
            result["reason"] = result["message"]
            result["message"] = desc.strip()
    return result


def classify_upstream_error(
    status_code: int,
    body: str,
    headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """对上游 HTTP 错误进行分类，避免 HTML 网关 403 等非账号异常误触发封禁。"""
    content_type = _get_header_ci(headers, "content-type")
    retry_after = parse_retry_after_header(headers)
    html_flag = is_html_body(body, content_type)
    stored_body = truncate_error_body(body, MAX_STORED_ERROR_LEN)

    if html_flag:
        info = extract_html_error_summary(body)
        lower_body = body.lower()
        is_sandbox = (
            "sandbox service lockdown" in lower_body
            or "error code 69" in lower_body
            or is_locked_sandbox_url(info.get("target_url"))
        )
        if is_sandbox:
            summary = (
                "上游请求命中已被 Google 锁定的内部 sandbox 端点"
                "（ÜberProxy Error Code 69），请将 Antigravity API Endpoint "
                f"恢复为 {DEFAULT_ANTIGRAVITY_API_URL}"
            )
            if info.get("target_url"):
                summary += f"（实际目标: {info['target_url']}）"
            return {
                "category": "sandbox_lockdown",
                "is_html": True,
                "reason": "ERROR_CODE_69",
                "summary": summary,
                "allow_auto_ban": False,
                "retry_after_seconds": retry_after,
                "stored_body": summary,
                "log_body": summary,
            }

        title_or_summary = info["summary"] or f"HTML HTTP {status_code}"
        summary = f"上游网关返回 HTML 错误页 (HTTP {status_code}): {title_or_summary}"
        return {
            "category": "html_gateway",
            "is_html": True,
            "reason": info.get("error_code") or "HTML_ERROR",
            "summary": summary,
            "allow_auto_ban": False,
            "retry_after_seconds": retry_after,
            "stored_body": summary,
            "log_body": summary,
        }

    rpc = _extract_google_rpc_info(body)
    reason = rpc["reason"]
    message = rpc["message"]
    upper_blob = f"{reason} {rpc['status']} {message}".upper()

    if status_code == 429:
        summary = message or f"上游限流 (HTTP 429)"
        # 官方 CLI 1.6.x 把以下两类 429 判定为硬配额耗尽，不再按瞬时限流重试：
        # 1) ErrorInfo.reason 为 NON_RETRYABLE_QUOTA_EXCEEDED；
        # 2) 缺少结构化错误元数据，但消息文本为 "third-party quota reached"。
        hard_quota = (
            reason == "NON_RETRYABLE_QUOTA_EXCEEDED"
            or "third-party quota reached" in message.lower()
        )
        return {
            "category": "rate_limited",
            "is_html": False,
            "reason": reason or "RATE_LIMITED",
            "summary": summary[:360],
            "allow_auto_ban": False,
            "retry_after_seconds": retry_after,
            "hard_quota": hard_quota,
            "stored_body": stored_body,
            "log_body": truncate_error_body(summary if message else body, MAX_LOG_ERROR_LEN),
        }

    if status_code >= 500:
        summary = message or f"上游服务异常 (HTTP {status_code})"
        return {
            "category": "server_error",
            "is_html": False,
            "reason": reason or rpc["status"] or f"HTTP_{status_code}",
            "summary": summary[:360],
            "allow_auto_ban": False,
            "retry_after_seconds": retry_after,
            "stored_body": stored_body,
            "log_body": truncate_error_body(body or summary, MAX_LOG_ERROR_LEN),
        }

    if status_code == 403:
        if "VALIDATION_REQUIRED" in upper_blob:
            validation_url = rpc["validation_url"] or rpc["help_url"]
            validation_url_link_text = (
                rpc["validation_url_link_text"]
                if rpc["validation_url"]
                else rpc["help_description"]
            )
            base_summary = message or "账号需要完成 Google 安全验证 (VALIDATION_REQUIRED)"
            summary = (
                f"{base_summary}\n验证链接: {validation_url}"
                if validation_url
                else base_summary
            )
            if validation_url:
                stored_val_body = body if len(body) <= MAX_STORED_ERROR_LEN else summary
                log_val_body = f"{base_summary} | 验证链接: {validation_url}"
            else:
                stored_val_body = stored_body
                log_val_body = truncate_error_body(body, MAX_LOG_ERROR_LEN)
            return {
                "category": "validation_required",
                "is_html": False,
                "reason": reason or "VALIDATION_REQUIRED",
                "summary": summary,
                "validation_url": validation_url,
                "validation_url_link_text": validation_url_link_text,
                "allow_auto_ban": False,
                "retry_after_seconds": retry_after,
                "stored_body": stored_val_body,
                "log_body": log_val_body,
            }
        if "UNSUPPORTED_LOCATION" in upper_blob or "LOCATION_NOT_ELIGIBLE" in upper_blob:
            return {
                "category": "unsupported_location",
                "is_html": False,
                "reason": reason or "UNSUPPORTED_LOCATION",
                "summary": message or "当前账号或出口地区不支持该服务 (UNSUPPORTED_LOCATION)",
                "allow_auto_ban": False,
                "retry_after_seconds": retry_after,
                "stored_body": stored_body,
                "log_body": truncate_error_body(body, MAX_LOG_ERROR_LEN),
            }
        return {
            "category": "permission_denied",
            "is_html": False,
            "reason": reason or rpc["status"] or "PERMISSION_DENIED",
            "summary": (message or f"上游拒绝访问 (HTTP 403)")[:360],
            "allow_auto_ban": True,
            "retry_after_seconds": retry_after,
            "stored_body": stored_body,
            "log_body": truncate_error_body(body, MAX_LOG_ERROR_LEN),
        }

    if status_code == 401:
        return {
            "category": "unauthorized",
            "is_html": False,
            "reason": reason or rpc["status"] or "UNAUTHENTICATED",
            "summary": (message or "凭证未授权或已过期 (HTTP 401)")[:360],
            "allow_auto_ban": True,
            "retry_after_seconds": retry_after,
            "stored_body": stored_body,
            "log_body": truncate_error_body(body, MAX_LOG_ERROR_LEN),
        }

    if status_code == 400:
        return {
            "category": "bad_request",
            "is_html": False,
            "reason": reason or rpc["status"] or "INVALID_ARGUMENT",
            "summary": (message or "请求参数错误 (HTTP 400)")[:360],
            "allow_auto_ban": True,
            "retry_after_seconds": retry_after,
            "stored_body": stored_body,
            "log_body": truncate_error_body(body, MAX_LOG_ERROR_LEN),
        }

    return {
        "category": "upstream_error",
        "is_html": False,
        "reason": reason or rpc["status"] or f"HTTP_{status_code}",
        "summary": (message or f"上游返回 HTTP {status_code}")[:360],
        "allow_auto_ban": True,
        "retry_after_seconds": retry_after,
        "stored_body": stored_body,
        "log_body": truncate_error_body(body, MAX_LOG_ERROR_LEN),
    }


def is_permanent_oauth_error(
    status_code: Optional[int],
    body_text: str,
    content_type: Optional[str] = None,
) -> bool:
    """判断 OAuth token 刷新失败是否确认属于凭证永久失效。

    仅在非 HTML 的明确 OAuth 永久错误标识命中时返回 True，
    避免代理/网关 HTML 403 或瞬态错误误批量禁用健康凭证。
    """
    if not body_text or is_html_body(body_text, content_type):
        return False
    lower_body = body_text.lower()
    if any(code in lower_body for code in PERMANENT_OAUTH_ERROR_CODES):
        return True
    if status_code == 401:
        rpc = _extract_google_rpc_info(body_text)
        err_code = f"{rpc['reason']} {rpc['status']}".lower()
        return any(code in err_code for code in PERMANENT_OAUTH_ERROR_CODES)
    return False


def format_client_error_payload(
    status_code: int,
    body: str,
    headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """将非 JSON/HTML 上游错误转为干净的 JSON 错误响应结构。"""
    classified = classify_upstream_error(status_code, body, headers)
    return {
        "error": {
            "code": status_code,
            "status": classified["reason"],
            "message": classified["summary"],
            "category": classified["category"],
        }
    }
