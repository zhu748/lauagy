"""
配置路由模块 - 处理 /config/* 相关的HTTP请求
"""

import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

import config
from log import log
from src.models import ConfigSaveRequest
from src.storage.database import get_database
from src.utils import verify_panel_token
from .utils import get_env_locked_keys


# 创建路由器
router = APIRouter(prefix="/config", tags=["config"])


@router.get("/get")
async def get_config(token: str = Depends(verify_panel_token)):
    """获取当前配置"""
    try:


        # 读取当前配置（包括环境变量和TOML文件中的配置）
        current_config = {}

        # 基础配置
        current_config["credentials_dir"] = await config.get_credentials_dir()
        current_config["proxy"] = await config.get_proxy_config() or ""

        # 代理端点配置
        current_config["oauth_proxy_url"] = await config.get_oauth_proxy_url()
        current_config["googleapis_proxy_url"] = await config.get_googleapis_proxy_url()
        current_config["antigravity_api_url"] = await config.get_antigravity_api_url()
        current_config["antigravity_test_model"] = await config.get_antigravity_test_model()

        # 自动封禁配置
        current_config["auto_ban_enabled"] = await config.get_auto_ban_enabled()
        current_config["auto_ban_error_codes"] = await config.get_auto_ban_error_codes()

        # 429重试配置
        current_config["retry_429_max_retries"] = await config.get_retry_429_max_retries()
        current_config["retry_429_enabled"] = await config.get_retry_429_enabled()
        current_config["retry_429_interval"] = await config.get_retry_429_interval()
        # 抗截断配置
        current_config["anti_truncation_max_attempts"] = await config.get_anti_truncation_max_attempts()

        # 兼容性配置

        # 思维链返回配置
        current_config["return_thoughts_to_frontend"] = await config.get_return_thoughts_to_frontend()

        # 敏感词过滤配置
        current_config["sensitive_words_enabled"] = await config.get_sensitive_words_enabled()
        current_config["sensitive_words"] = await config.get_sensitive_words()

        # IP 白名单配置
        current_config["ip_whitelist_enabled"] = await config.get_ip_whitelist_enabled()
        current_config["ip_whitelist"] = await config.get_ip_whitelist()

        # 模型名复写配置
        current_config["model_rewrite_enabled"] = await config.get_model_rewrite_enabled()
        current_config["model_rewrite_rules"] = await config.get_model_rewrite_rules_config()

        # 请求日志配置
        current_config["usage_log_enabled"] = await config.get_usage_log_enabled()

        # 请求体详细日志配置
        current_config["request_log_enabled"] = await config.get_request_log_enabled()
        current_config["request_log_error_codes"] = await config.get_request_log_error_codes()

        # 凭证选择模式
        current_config["credential_select_mode"] = await config.get_credential_select_mode()

        # 服务器配置
        current_config["host"] = await config.get_server_host()
        current_config["port"] = await config.get_server_port()
        # 密码类字段不回显原文；前端保存时留空表示不修改
        current_config["api_password"] = ""
        current_config["panel_password"] = ""

        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        return JSONResponse(content={"config": current_config, "env_locked": list(env_locked_keys)})

    except Exception as e:
        log.error(f"获取配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


_ALLOWED_CONFIG_KEYS = frozenset({
    "credentials_dir",
    "proxy",
    "oauth_proxy_url",
    "googleapis_proxy_url",
    "antigravity_api_url",
    "antigravity_test_model",
    "auto_ban_enabled",
    "auto_ban_error_codes",
    "retry_429_max_retries",
    "retry_429_enabled",
    "retry_429_interval",
    "anti_truncation_max_attempts",
    "return_thoughts_to_frontend",
    "sensitive_words_enabled",
    "sensitive_words",
    "ip_whitelist_enabled",
    "ip_whitelist",
    "model_rewrite_enabled",
    "model_rewrite_rules",
    "usage_log_enabled",
    "request_log_enabled",
    "request_log_error_codes",
    "credential_select_mode",
    "host",
    "port",
    "api_password",
    "panel_password",
})


def _validate_int_range(value, *, label: str, min_val: int, max_val: Optional[int] = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_val:
        raise HTTPException(status_code=400, detail=f"{label}必须是大于等于 {min_val} 的整数")
    if max_val is not None and value > max_val:
        raise HTTPException(status_code=400, detail=f"{label}必须在 {min_val}-{max_val} 之间")


@router.post("/save")
async def save_config(request: ConfigSaveRequest, token: str = Depends(verify_panel_token)):
    """保存配置"""
    try:

        new_config = dict(request.config)

        log.debug(f"收到的配置数据: {list(new_config.keys())}")

        # 仅允许已知配置键，防止脏键落库
        unknown_keys = [k for k in new_config if k not in _ALLOWED_CONFIG_KEYS]
        for k in unknown_keys:
            new_config.pop(k, None)

        # 代理与端点 URL 校验 + 规范化（去空白与末尾斜杠）
        if "proxy" in new_config:
            proxy_val = new_config["proxy"]
            if not isinstance(proxy_val, str):
                raise HTTPException(status_code=400, detail="代理地址必须是字符串")
            proxy_val = proxy_val.strip()
            if proxy_val:
                scheme = proxy_val.split("://", 1)[0].lower() if "://" in proxy_val else ""
                if scheme not in ("http", "https", "socks5", "socks5h"):
                    raise HTTPException(
                        status_code=400,
                        detail="代理地址必须以 http://、https://、socks5:// 或 socks5h:// 开头",
                    )
            new_config["proxy"] = proxy_val

        for url_key, label in (
            ("oauth_proxy_url", "OAuth 端点 URL"),
            ("googleapis_proxy_url", "Google APIs 端点 URL"),
            ("antigravity_api_url", "Antigravity API Endpoint"),
        ):
            if url_key in new_config:
                raw_url = new_config[url_key]
                if isinstance(raw_url, str) and not raw_url.strip():
                    # 留空还原默认值
                    defaults = {
                        "oauth_proxy_url": "https://oauth2.googleapis.com",
                        "googleapis_proxy_url": "https://www.googleapis.com",
                        "antigravity_api_url": config.DEFAULT_ANTIGRAVITY_API_URL,
                    }
                    new_config[url_key] = defaults[url_key]
                    continue
                try:
                    normalized = config.normalize_base_url(raw_url, field_name=label)
                except ValueError as err:
                    raise HTTPException(status_code=400, detail=str(err))
                if url_key == "antigravity_api_url" and config.is_locked_sandbox_url(normalized):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"{normalized} 已被 Google 锁定为内部端点（ÜberProxy Error Code 69），"
                            f"请使用 {config.DEFAULT_ANTIGRAVITY_API_URL}"
                        ),
                    )
                new_config[url_key] = normalized

        if "antigravity_test_model" in new_config:
            if not isinstance(new_config["antigravity_test_model"], str):
                raise HTTPException(status_code=400, detail="测试模型必须是字符串")
            new_config["antigravity_test_model"] = new_config["antigravity_test_model"].strip()

        if "credentials_dir" in new_config:
            creds_dir = new_config["credentials_dir"]
            if not isinstance(creds_dir, str) or not creds_dir.strip():
                raise HTTPException(status_code=400, detail="凭证目录不能为空")
            new_config["credentials_dir"] = creds_dir.strip()

        # 自动封禁配置
        if "auto_ban_enabled" in new_config:
            if not isinstance(new_config["auto_ban_enabled"], bool):
                raise HTTPException(status_code=400, detail="自动封禁开关必须是布尔值")

        if "auto_ban_error_codes" in new_config:
            raw_codes = new_config["auto_ban_error_codes"]
            if isinstance(raw_codes, str):
                raw_codes = config._parse_int_code_list(raw_codes, [])
            if not isinstance(raw_codes, list):
                raise HTTPException(status_code=400, detail="自动封禁错误码必须是数组，如 [403]")
            cleaned_ban_codes = []
            for code in raw_codes:
                if isinstance(code, bool) or not isinstance(code, int) or code < 100 or code > 599:
                    raise HTTPException(status_code=400, detail=f"错误码必须是 100-599 的整数: {code!r}")
                if code not in cleaned_ban_codes:
                    cleaned_ban_codes.append(code)
            new_config["auto_ban_error_codes"] = sorted(cleaned_ban_codes)

        # 验证重试配置项
        if "retry_429_max_retries" in new_config:
            _validate_int_range(new_config["retry_429_max_retries"], label="最大429重试次数", min_val=0, max_val=50)

        if "retry_429_enabled" in new_config:
            if not isinstance(new_config["retry_429_enabled"], bool):
                raise HTTPException(status_code=400, detail="429重试开关必须是布尔值")

        if "retry_429_interval" in new_config:
            if isinstance(new_config["retry_429_interval"], bool):
                raise HTTPException(status_code=400, detail="429重试间隔必须是有效的数字")
            try:
                interval = float(new_config["retry_429_interval"])
                if interval < 0 or interval > 3600:
                    raise HTTPException(status_code=400, detail="429重试间隔必须在0-3600秒之间")
                new_config["retry_429_interval"] = interval
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="429重试间隔必须是有效的数字")

        if "anti_truncation_max_attempts" in new_config:
            _validate_int_range(
                new_config["anti_truncation_max_attempts"],
                label="抗截断最大重试次数",
                min_val=1,
                max_val=10,
            )

        if "return_thoughts_to_frontend" in new_config:
            if not isinstance(new_config["return_thoughts_to_frontend"], bool):
                raise HTTPException(status_code=400, detail="思维链返回开关必须是布尔值")

        # 验证敏感词过滤配置
        if "sensitive_words_enabled" in new_config:
            if not isinstance(new_config["sensitive_words_enabled"], bool):
                raise HTTPException(status_code=400, detail="敏感词过滤开关必须是布尔值")

        if "sensitive_words" in new_config:
            words = new_config["sensitive_words"]
            if not isinstance(words, list):
                raise HTTPException(status_code=400, detail="敏感词列表必须是数组（每行一个词）")

            cleaned_words = []
            for word in words:
                if not isinstance(word, str):
                    raise HTTPException(status_code=400, detail=f"敏感词必须是字符串: {word!r}")
                word = word.strip()
                if not word:
                    continue
                try:
                    re.compile(re.escape(word), re.IGNORECASE | re.UNICODE)
                except re.error:
                    raise HTTPException(status_code=400, detail=f"无效的敏感词: {word!r}")
                cleaned_words.append(word)
            new_config["sensitive_words"] = cleaned_words

        # 验证 IP 白名单配置（每行一条，支持单 IP / CIDR / 起止范围，IPv4 / IPv6）
        if "ip_whitelist_enabled" in new_config:
            if not isinstance(new_config["ip_whitelist_enabled"], bool):
                raise HTTPException(status_code=400, detail="IP 白名单开关必须是布尔值")

        if "ip_whitelist" in new_config:
            entries = new_config["ip_whitelist"]
            if not isinstance(entries, list):
                raise HTTPException(status_code=400, detail="IP 白名单必须是数组（每行一条）")
            cleaned_entries = []
            for entry in entries:
                if not isinstance(entry, str):
                    raise HTTPException(status_code=400, detail=f"IP 白名单条目必须是字符串: {entry!r}")
                entry = entry.strip()
                if not entry:
                    continue
                try:
                    config.parse_ip_whitelist_line(entry)
                except ValueError:
                    raise HTTPException(status_code=400, detail=f"无效的 IP 白名单条目: {entry!r}")
                cleaned_entries.append(entry)
            new_config["ip_whitelist"] = cleaned_entries

        # 验证模型名复写配置（每条规则 [pattern, replacement]，pattern 支持正则）
        if "model_rewrite_enabled" in new_config:
            if not isinstance(new_config["model_rewrite_enabled"], bool):
                raise HTTPException(status_code=400, detail="模型名复写开关必须是布尔值")

        if "model_rewrite_rules" in new_config:
            rules = new_config["model_rewrite_rules"]
            if not isinstance(rules, list):
                raise HTTPException(status_code=400, detail="模型名复写规则必须是数组（每条 [匹配正则, 替换模型名]）")
            cleaned_rules = []
            for rule in rules:
                if not (isinstance(rule, (list, tuple)) and len(rule) == 2 and all(isinstance(x, str) for x in rule)):
                    raise HTTPException(
                        status_code=400,
                        detail=f"每条规则必须是 [匹配正则, 替换模型名] 的字符串二元组: {rule!r}",
                    )
                pattern, replacement = rule[0].strip(), rule[1].strip()
                if not pattern or not replacement:
                    raise HTTPException(status_code=400, detail=f"规则的正则和替换模型名均不能为空: {rule!r}")
                try:
                    re.compile(pattern)
                except re.error:
                    raise HTTPException(status_code=400, detail=f"无效的正则表达式: {pattern!r}")
                cleaned_rules.append([pattern, replacement])
            new_config["model_rewrite_rules"] = cleaned_rules

        # 验证请求日志配置
        if "usage_log_enabled" in new_config:
            if not isinstance(new_config["usage_log_enabled"], bool):
                raise HTTPException(status_code=400, detail="请求日志开关必须是布尔值")

        # 验证请求体详细日志配置
        if "request_log_enabled" in new_config:
            if not isinstance(new_config["request_log_enabled"], bool):
                raise HTTPException(status_code=400, detail="请求体详细日志开关必须是布尔值")

        if "request_log_error_codes" in new_config:
            codes = new_config["request_log_error_codes"]
            if not isinstance(codes, list):
                raise HTTPException(status_code=400, detail="详细日志错误码必须是数组，如 [400, 429]")
            cleaned_codes = []
            for code in codes:
                if isinstance(code, bool) or not isinstance(code, int) or code < 100 or code > 599:
                    raise HTTPException(status_code=400, detail=f"错误码必须是 100-599 的整数: {code!r}")
                if code not in cleaned_codes:
                    cleaned_codes.append(code)
            new_config["request_log_error_codes"] = sorted(cleaned_codes)

        # 验证凭证选择模式
        if "credential_select_mode" in new_config:
            mode = new_config["credential_select_mode"]
            if mode not in ("random", "cache", "sticky"):
                raise HTTPException(status_code=400, detail="凭证选择模式必须是 random / cache / sticky")

        # 验证服务器配置
        if "host" in new_config:
            if not isinstance(new_config["host"], str) or not new_config["host"].strip():
                raise HTTPException(status_code=400, detail="服务器主机地址不能为空")
            new_config["host"] = new_config["host"].strip()

        if "port" in new_config:
            _validate_int_range(new_config["port"], label="端口号", min_val=1, max_val=65535)

        if "api_password" in new_config:
            if not isinstance(new_config["api_password"], str):
                raise HTTPException(status_code=400, detail="API访问密码必须是字符串")

        if "panel_password" in new_config:
            if not isinstance(new_config["panel_password"], str):
                raise HTTPException(status_code=400, detail="控制面板密码必须是字符串")
        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        # 密码类字段：留空表示不修改
        if "api_password" in new_config and new_config["api_password"] == "":
            new_config.pop("api_password")
        if "panel_password" in new_config and new_config["panel_password"] == "":
            new_config.pop("panel_password")

        if (
            "panel_password" in new_config
            and "panel_password" not in env_locked_keys
        ):
            new_config["panel_password"] = config.hash_panel_password(
                new_config["panel_password"]
            )

        # 直接写入数据库
        database = await get_database()
        for key, value in new_config.items():
            if key not in env_locked_keys:
                await database.set_config(key, value)

        # 重新加载配置缓存（关键！）
        await config.reload_config()
        # 面板密码变更无需集中吊销：会话令牌以存储密码为 HMAC 密钥签名，
        # 密码变更后旧令牌自动失效

        # 构建响应消息（密码类字段不回显原文，统一以掩码表示）
        secret_keys = {"panel_password", "api_password"}
        response_data = {
            "message": "配置保存成功",
            "saved_config": {
                k: ("******" if k in secret_keys else v)
                for k, v in new_config.items()
                if k not in env_locked_keys
            },
        }

        return JSONResponse(content=response_data)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"保存配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))
