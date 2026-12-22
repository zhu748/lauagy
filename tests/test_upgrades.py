import json
import time
from email.utils import formatdate
from unittest.mock import patch

import pytest
from fastapi.responses import Response

import config as app_config
from src import auth, credential_manager, keepalive, token_estimator, upstream_errors, utils
from src.api import antigravity as ag_api
from src.converter import anti_truncation, anthropic2gemini, antigravity_fix, openai2gemini
from src.router import hi_check
from src.storage import database as db_mod


UBERPROXY_403_HTML = """<!DOCTYPE html>
<html lang=en>
<head><title>&Uuml;berProxy: Error 403</title></head>
<body>
  <h1>You do not have access to the requested resource</h1>
  <h3><b>Error Code 69:</b><br/> Access to this sandbox service has been restricted to Google-internal users under Sandbox Service Lockdown.</h3>
  <div id="deny-info">url=https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:generateContent&amp;user=test@gmail.com</div>
</body>
</html>"""


class TestUpstreamErrors:
    def test_uberproxy_error_code_69_classification(self):
        result = upstream_errors.classify_upstream_error(
            403, UBERPROXY_403_HTML, {"content-type": "text/html; charset=utf-8"}
        )
        assert result["is_html"] is True
        assert result["category"] == "sandbox_lockdown"
        assert result["allow_auto_ban"] is False
        assert "daily-cloudcode-pa.googleapis.com" in result["summary"]
        assert "<!DOCTYPE" not in result["summary"]

    def test_generic_html_gateway_error(self):
        html = "<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>"
        result = upstream_errors.classify_upstream_error(502, html, {"content-type": "text/html"})
        assert result["is_html"] is True
        assert result["category"] == "html_gateway"
        assert result["allow_auto_ban"] is False

    def test_validation_required_and_unsupported_location(self):
        vr = json.dumps({"error": {"status": "FAILED_PRECONDITION", "details": [{"reason": "VALIDATION_REQUIRED"}]}})
        r1 = upstream_errors.classify_upstream_error(403, vr, {"content-type": "application/json"})
        assert r1["category"] == "validation_required"
        assert r1["allow_auto_ban"] is False
        assert r1["validation_url"] == ""

        long_token = "A" * 1500
        verify_url = f"https://accounts.google.com/v3/signin/continue?plt={long_token}&continue=https://example.com"
        vr_with_url = json.dumps({
            "error": {
                "code": 403,
                "message": "Verify your account to continue.",
                "status": "PERMISSION_DENIED",
                "details": [{
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "VALIDATION_REQUIRED",
                    "domain": "cloudcode-pa.googleapis.com",
                    "metadata": {
                        "validation_url_link_text": "Verify your account",
                        "validation_url": verify_url,
                    },
                }],
            }
        })
        r_url = upstream_errors.classify_upstream_error(403, vr_with_url, {"content-type": "application/json"})
        assert r_url["category"] == "validation_required"
        assert r_url["validation_url"] == verify_url
        assert r_url["validation_url_link_text"] == "Verify your account"
        assert verify_url in r_url["summary"]
        assert verify_url in r_url["log_body"]
        assert verify_url in r_url["stored_body"]
        assert "truncated" not in r_url["log_body"]

        # 超长响应体 (>MAX_STORED_ERROR_LEN) 下仍保留完整验证链接
        vr_huge = json.dumps({
            "error": {
                "code": 403,
                "message": "Verify your account to continue.",
                "status": "PERMISSION_DENIED",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "VALIDATION_REQUIRED",
                        "metadata": {"validation_url": verify_url},
                    },
                    {"@type": "type.googleapis.com/google.rpc.DebugInfo", "detail": "x" * 1500},
                ],
            }
        })
        assert len(vr_huge) > upstream_errors.MAX_STORED_ERROR_LEN
        r_huge = upstream_errors.classify_upstream_error(403, vr_huge, {"content-type": "application/json"})
        assert r_huge["validation_url"] == verify_url
        assert verify_url in r_huge["stored_body"]

        # 支持 Help.links 回退并过滤非 http(s) 协议
        vr_help = json.dumps({
            "error": {
                "message": "Verify your account.",
                "status": "PERMISSION_DENIED",
                "details": [
                    {"reason": "VALIDATION_REQUIRED"},
                    {"links": [{"description": "Verify", "url": "javascript:alert(1)"}, {"description": "Open verify", "url": "https://accounts.google.com/verify"}]},
                ],
            }
        })
        r_help = upstream_errors.classify_upstream_error(403, vr_help, {"content-type": "application/json"})
        assert r_help["validation_url"] == "https://accounts.google.com/verify"
        assert r_help["validation_url_link_text"] == "Open verify"

        # 非 VALIDATION_REQUIRED 的 403 不应将 Help.links 误当成验证链接
        pd_help = json.dumps({
            "error": {
                "message": "Permission denied.",
                "status": "PERMISSION_DENIED",
                "details": [{"links": [{"description": "Docs", "url": "https://example.com/docs"}]}],
            }
        })
        r_pd = upstream_errors.classify_upstream_error(403, pd_help, {"content-type": "application/json"})
        assert r_pd["category"] == "permission_denied"
        assert "validation_url" not in r_pd

        ul = json.dumps({"error": {"message": "UNSUPPORTED_LOCATION"}})
        r2 = upstream_errors.classify_upstream_error(403, ul, {"content-type": "application/json"})
        assert r2["category"] == "unsupported_location"
        assert r2["allow_auto_ban"] is False

    def test_retry_after_parsing(self):
        assert upstream_errors.parse_retry_after_header({"Retry-After": "12"}) == pytest.approx(12.0)
        future_http_date = formatdate(usegmt=True)
        parsed = upstream_errors.parse_retry_after_header({"retry-after": future_http_date})
        assert parsed is not None and parsed >= 0.0
        assert upstream_errors.parse_retry_after_header({}) is None

    def test_normalize_base_url_and_sandbox_detection(self):
        assert upstream_errors.normalize_base_url("https://daily-cloudcode-pa.googleapis.com///") == (
            "https://daily-cloudcode-pa.googleapis.com"
        )
        assert upstream_errors.is_locked_sandbox_url(
            "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal"
        ) is True
        assert upstream_errors.is_locked_sandbox_url(
            "https://daily-cloudcode-pa.googleapis.com"
        ) is False

    def test_is_permanent_oauth_error(self):
        assert upstream_errors.is_permanent_oauth_error(400, "invalid_grant") is True
        assert upstream_errors.is_permanent_oauth_error(403, UBERPROXY_403_HTML, "text/html") is False
        assert upstream_errors.is_permanent_oauth_error(429, "rate limit exceeded") is False
        assert upstream_errors.is_permanent_oauth_error(503, "server error") is False

    def test_hard_quota_classification(self):
        # 官方 1.6.x：NON_RETRYABLE_QUOTA_EXCEEDED 属于硬配额耗尽
        non_retryable = json.dumps(
            {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED",
                       "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                    "reason": "NON_RETRYABLE_QUOTA_EXCEEDED"}]}}
        )
        r1 = upstream_errors.classify_upstream_error(429, non_retryable, {"content-type": "application/json"})
        assert r1["category"] == "rate_limited"
        assert r1["hard_quota"] is True
        assert r1["allow_auto_ban"] is False

        # 官方 1.6.x：缺少结构化元数据时按消息文本识别 third-party quota reached
        third_party = json.dumps({"error": {"message": "third-party quota reached"}})
        r2 = upstream_errors.classify_upstream_error(429, third_party, {"content-type": "application/json"})
        assert r2["hard_quota"] is True

        # 普通瞬时限流不得被误判为硬配额
        transient = json.dumps(
            {"error": {"message": "Resource has been exhausted", "status": "RESOURCE_EXHAUSTED",
                       "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                    "retryDelay": "30s"}]}}
        )
        r3 = upstream_errors.classify_upstream_error(429, transient, {"content-type": "application/json"})
        assert r3["hard_quota"] is False


class TestUserAgentVersionAndCL:
    def test_latest_version_includes_matching_cl(self, monkeypatch):
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_VERSION", "1.6.2")
        monkeypatch.setattr(utils, "_ENV_CLI_BUILD_CL", "")
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_OS_TYPE", "windows")
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_ARCH", "amd64")
        ua = utils.get_antigravity_user_agent()
        assert ua == (
            "antigravity/cli/1.6.2 (aidev_client; os_type=windows; arch=amd64; "
            "cl=1050352594; auth_method=oauth-personal)"
        )

    def test_unknown_version_omits_stale_cl(self, monkeypatch):
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_VERSION", "9.9.9")
        monkeypatch.setattr(utils, "_ENV_CLI_BUILD_CL", "")
        ua = utils.get_antigravity_user_agent()
        assert ua.startswith("antigravity/cli/9.9.9 ")
        assert "cl=" not in ua
        assert "auth_method=oauth-personal" in ua

    def test_known_version_includes_matching_cl(self, monkeypatch):
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_VERSION", "1.5.16")
        monkeypatch.setattr(utils, "_ENV_CLI_BUILD_CL", "")
        ua = utils.get_antigravity_user_agent()
        assert "antigravity/cli/1.5.16 " in ua
        assert "cl=1028571191" in ua

    def test_env_build_cl_override(self, monkeypatch):
        monkeypatch.setattr(utils, "ANTIGRAVITY_CLI_VERSION", "1.6.2")
        monkeypatch.setattr(utils, "_ENV_CLI_BUILD_CL", "1234567890")
        ua = utils.get_antigravity_user_agent(purpose="probe")
        assert "cl=1234567890" in ua
        assert "purpose=probe" in ua
        assert ua.endswith("; purpose=probe)")


class TestAntigravityHeaders:
    def test_headers_match_official_cli_set(self):
        headers = ag_api.build_antigravity_headers("tok", purpose="antigravity-model-availability-probe")
        assert set(headers) == {"User-Agent", "Authorization", "Content-Type", "Accept-Encoding"}
        assert headers["Authorization"] == "Bearer tok"
        assert headers["Content-Type"] == "application/json"
        assert headers["Accept-Encoding"] == "gzip"
        # 官方 1.6.2 的 SSE 流腿不发送 Accept（SSE 由 ?alt=sse 协商）
        assert "Accept" not in headers
        assert headers["User-Agent"].endswith("; purpose=antigravity-model-availability-probe)")

    def test_forwarded_extra_headers_are_whitelisted(self):
        headers = ag_api.build_antigravity_headers(
            "tok", {"traceparent": "00-abc-def-01", "accept-language": "zh-CN", "X-Custom": "1"}
        )
        assert headers["traceparent"] == "00-abc-def-01"
        assert headers["accept-language"] == "zh-CN"
        assert "X-Custom" not in headers

    def test_hard_quota_fallback_cooldown_is_longer(self):
        before = time.time()
        soft = ag_api._fallback_429_cooldown(1.0, {"hard_quota": False})
        hard = ag_api._fallback_429_cooldown(1.0, {"hard_quota": True})
        after = time.time()
        # 普通瞬时限流：沿用 max(retry_interval, 5s)；硬配额耗尽：至少冷却 1 小时
        assert before + 5.0 <= soft <= after + 5.0
        assert before + ag_api._HARD_QUOTA_FALLBACK_COOLDOWN_SECONDS <= hard
        assert hard - soft >= ag_api._HARD_QUOTA_FALLBACK_COOLDOWN_SECONDS - 5.0


class TestConfigAndDatabase:
    def test_parse_int_code_list(self):
        assert app_config._parse_int_code_list([403, "400", True, 999, 403], [500]) == [403, 400]
        assert app_config._parse_int_code_list("403, 429, bad, 500", [403]) == [403, 429, 500]
        assert app_config._parse_int_code_list("[403, 401]", [403]) == [403, 401]
        assert app_config._parse_int_code_list("", [403]) == [403]

    async def test_database_migrates_legacy_sandbox_url(self, tmp_path, monkeypatch):
        monkeypatch.delenv("POSTGRESQL_URI", raising=False)
        monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
        db = db_mod.Database()
        await db.initialize()
        try:
            assert await db.set_config(
                "antigravity_api_url", "https://daily-cloudcode-pa.sandbox.googleapis.com"
            )
            assert db._config_cache["antigravity_api_url"] == "https://daily-cloudcode-pa.sandbox.googleapis.com"
            async with db._engine.begin() as conn:
                await conn.run_sync(db._migrate_legacy_sandbox_endpoint)
            await db.reload_config_cache()
            assert db._config_cache["antigravity_api_url"] == upstream_errors.DEFAULT_ANTIGRAVITY_API_URL
        finally:
            await db.close()


class TestAuthAndCredentialManager:
    async def test_opaque_state_does_not_leak_session(self):
        secret_session = "super-secret-panel-session-token"

        class FakeServer:
            def serve_forever(self):
                return None

            def shutdown(self):
                return None

            def server_close(self):
                return None

        class FakeFlow:
            def __init__(self, **kwargs):
                pass

            def get_auth_url(self, state):
                assert secret_session not in state
                return f"https://accounts.google.com/o/oauth2/auth?state={state}"

        with patch.object(auth, "create_callback_server", return_value=FakeServer()), patch.object(
            auth, "Flow", FakeFlow
        ):
            result = await auth.create_auth_url(user_session=secret_session)
            assert result["success"] is True
            assert secret_session not in result["state"]
            auth.auth_flows.pop(result["state"], None)

    def test_permanent_refresh_failure_ignores_html_and_transient(self):
        assert credential_manager._is_permanent_refresh_failure(
            UBERPROXY_403_HTML, status_code=403, response_body=UBERPROXY_403_HTML, content_type="text/html"
        ) is False
        assert credential_manager._is_permanent_refresh_failure(
            "invalid_grant: Token has been expired or revoked.", status_code=400
        ) is True


class TestConverters:
    def test_antigravity_fix_claude_46_think_mode_and_budget(self):
        opus = antigravity_fix.resolve_profile("claude-opus-4-6")
        assert opus.upstream == "claude-opus-4-6-thinking"
        assert opus.thinking == "budget"

        sonnet = antigravity_fix.resolve_profile("claude-sonnet-4-6-thinking")
        assert sonnet.upstream == "claude-sonnet-4-6"
        assert sonnet.thinking == "none"

        cfg_zero = {"thinkingConfig": {"thinkingBudget": 0}}
        antigravity_fix._apply_thinking(opus, cfg_zero, True)
        assert cfg_zero["thinkingConfig"]["thinkingBudget"] == 0
        assert cfg_zero["thinkingConfig"]["includeThoughts"] is False

        cfg_custom = {"thinkingConfig": {"thinkingBudget": 4096}}
        antigravity_fix._apply_thinking(opus, cfg_custom, True)
        assert cfg_custom["thinkingConfig"]["thinkingBudget"] == 4096
        assert cfg_custom["thinkingConfig"]["includeThoughts"] is True

    def test_antigravity_fix_schema_backtracks_shared_defs(self):
        shared = {"type": "string", "description": "shared leaf"}
        schema = {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/leaf"}, "b": {"$ref": "#/$defs/leaf"}},
            "$defs": {"leaf": shared},
        }
        cleaned = antigravity_fix._clean_parameters_json_schema(schema)
        assert cleaned["properties"]["a"]["type"] == "string"
        assert cleaned["properties"]["b"]["type"] == "string"
        assert "circular" not in json.dumps(cleaned)

    async def test_antigravity_fix_merges_image_generation_config(self):
        req = {
            "model": "gemini-3.1-flash-image-16x9",
            "contents": [{"role": "user", "parts": [{"text": "draw a cat"}]}],
            "generationConfig": {"temperature": 0.4, "responseModalities": ["TEXT", "IMAGE"]},
        }
        out = await antigravity_fix.normalize_antigravity_request(req)
        assert out["generationConfig"]["temperature"] == 0.4
        assert out["generationConfig"]["responseModalities"] == ["TEXT", "IMAGE"]
        assert out["generationConfig"]["imageConfig"]["aspectRatio"] == "16:9"

    async def test_anthropic_stream_preserves_whitespace_signature_and_error(self):
        async def _stream_ok():
            yield b'data:{"response":{"candidates":[{"content":{"parts":[{"thought":true,"text":"plan","thoughtSignature":"sig1"}]}}]}}\n\n'
            yield b'data: {"response":{"candidates":[{"content":{"parts":[{"text":" "}]}}]}}\n\n'
            yield b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}]}}\n\n'
            yield b'data: {"response":{"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5}}}\n\n'
            yield b"data: [DONE]\n\n"

        events = [chunk.decode("utf-8") async for chunk in anthropic2gemini.gemini_stream_to_anthropic_stream(_stream_ok(), "claude-sonnet-4-6")]
        joined = "".join(events)
        assert '"signature": "sig1"' in joined or '"signature":"sig1"' in joined
        assert "thoughtSignature" not in joined
        assert '"text": " "' in joined or '"text":" "' in joined
        assert '"output_tokens": 5' in joined or '"output_tokens":5' in joined

        async def _stream_err():
            yield b'data: {"error":{"message":"upstream boom"}}\n\n'

        err_events = [chunk.decode("utf-8") async for chunk in anthropic2gemini.gemini_stream_to_anthropic_stream(_stream_err(), "claude-sonnet-4-6")]
        err_joined = "".join(err_events)
        assert "event: error" in err_joined
        assert "upstream boom" in err_joined
        assert "message_stop" not in err_joined

    def test_anthropic_helpers(self):
        text = anthropic2gemini._extract_tool_result_output(
            [{"type": "text", "text": "line1"}, {"type": "text", "text": "line2"}]
        )
        assert text == "line1\nline2"

        contents = [
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "a", "args": {}}}, {"functionCall": {"id": "c2", "name": "b", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "a", "response": {"output": "1"}}}, {"functionResponse": {"id": "c2", "name": "b", "response": {"output": "2"}}}, {"functionResponse": {"id": "orphan", "name": "x", "response": {"output": "3"}}}]},
        ]
        reorg = anthropic2gemini.reorganize_tool_messages(contents)
        assert len(reorg[0]["parts"]) == 2
        assert len(reorg[1]["parts"]) == 2
        assert any(p.get("functionResponse", {}).get("id") == "orphan" for m in reorg for p in m["parts"])

        resp = anthropic2gemini.gemini_to_anthropic_response({"candidates": []}, "claude-sonnet-4-6", 200)
        assert resp["type"] == "message"

    def test_openai_converter_preserves_strings_and_errors(self):
        assert openai2gemini._reverse_transform_value("true") == "true"
        assert openai2gemini._reverse_transform_value("false") == "false"
        assert openai2gemini._reverse_transform_value("null") == "null"

        err_sse = openai2gemini.convert_gemini_to_openai_stream(
            'data: {"error":{"message":"rate limited"}}', "gemini-2.5-flash", "resp_1"
        )
        assert err_sse is not None and "rate limited" in err_sse

        usage_sse = openai2gemini.convert_gemini_to_openai_stream(
            'data: {"usageMetadata":{"promptTokenCount":7,"candidatesTokenCount":3}}',
            "gemini-2.5-flash",
            "resp_2",
        )
        assert usage_sse is not None
        assert json.loads(usage_sse[6:])["usage"]["total_tokens"] == 10

    def test_anti_truncation_extract_skips_thought_and_none(self):
        proc = anti_truncation.AntiTruncationStreamProcessor(lambda _: None, {})
        text = proc._extract_text_from_chunk(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "secret reasoning"},
                                {"text": None},
                                {"text": "visible"},
                            ]
                        }
                    }
                ]
            }
        )
        assert text == "visible"


class TestUtilitiesAndRouters:
    def test_keepalive_validation(self):
        assert keepalive.validate_keepalive_url("https://example.com/healthz") is True
        assert keepalive.validate_keepalive_url("https://user:pass@example.com?a=1") is False
        assert keepalive.validate_keepalive_url("http://localhost:7861/healthz", allow_private=False) is False
        assert keepalive.validate_keepalive_url("http://localhost:7861/healthz", allow_private=True) is True
        assert keepalive.validate_keepalive_url("http://metadata.google.internal/", allow_private=True) is False

    def test_token_estimator_skips_base64(self):
        payload = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hello"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 50000}},
                    ],
                }
            ]
        }
        tokens = token_estimator.estimate_input_tokens(payload)
        assert tokens < 500

    def test_hi_check_gemini_rejects_multipart(self):
        assert hi_check.is_health_check_request(
            {"contents": [{"role": "user", "parts": [{"text": "Hi"}]}]}, format="gemini"
        ) is True
        assert hi_check.is_health_check_request(
            {"contents": [{"role": "user", "parts": [{"text": "Hi"}, {"inlineData": {"data": "x"}}]}]},
            format="gemini",
        ) is False
