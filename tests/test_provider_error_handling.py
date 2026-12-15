"""Unit tests for provider error handling, secret redaction, and fallback behavior."""

from starlette.requests import Request
import httpx
import pytest

from providers.gemini_provider import GeminiProvider
from providers.groq_provider import GroqProvider
from providers.manager import ProviderManager, sanitize_error_message
import main


def test_gemini_uses_header_and_hides_key_on_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyFakeTestKey1234567890")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    provider = GeminiProvider()
    assert provider.model == "gemini-flash-latest"

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        return httpx.Response(
            400,
            json={"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    with pytest.raises(RuntimeError) as exc_info:
        provider.chat_completion([{"role": "user", "content": "hello"}])

    assert "?key=" not in captured["url"]
    assert captured["headers"]["x-goog-api-key"] == "AIzaSyFakeTestKey1234567890"
    assert "AIzaSyFakeTestKey1234567890" not in str(exc_info.value)
    assert "Gemini API error (400): API key not valid" in str(exc_info.value)


def test_groq_default_model(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    provider = GroqProvider()
    assert provider.model == "openai/gpt-oss-120b"


def test_sanitize_error_message_redacts_keys():
    raw = (
        "Failed url='https://example.com?key=AIzaSySecret1234567890' "
        "aq='AQ.Ab8RN6K5Jkl7mikBoHBX5wRh7P-unvbodD7IM' "
        "openai=sk-proj-abcdef1234567890 groq=gsk_1234567890abcdef "
        "grok=xai-1234567890abcdef auth='Bearer mySecretToken123'"
    )
    cleaned = sanitize_error_message(raw)
    assert "AIzaSySecret1234567890" not in cleaned
    assert "AQ.Ab8RN6K5Jkl7mikBoHBX5wRh7P-unvbodD7IM" not in cleaned
    assert "sk-proj-abcdef1234567890" not in cleaned
    assert "gsk_1234567890abcdef" not in cleaned
    assert "xai-1234567890abcdef" not in cleaned
    assert "mySecretToken123" not in cleaned
    assert "[REDACTED]" in cleaned
    assert "[REDACTED_KEY]" in cleaned


def test_manager_skips_auth_and_permission_errors_without_retry(monkeypatch):
    class AuthenticationError(Exception):
        pass

    class PermissionDeniedError(Exception):
        pass

    calls = {"p1": 0, "p2": 0, "p3": 0}

    class P1:
        name = "openai"
        is_free_tier = False

        def is_configured(self):
            return True

        def chat_completion(self, messages, temperature=0.7, max_tokens=4096):
            calls["p1"] += 1
            raise AuthenticationError("Incorrect API key provided: sk-proj-secret1234567890")

    class P2:
        name = "grok"
        is_free_tier = False

        def is_configured(self):
            return True

        def chat_completion(self, messages, temperature=0.7, max_tokens=4096):
            calls["p2"] += 1
            raise PermissionDeniedError("API key is currently blocked")

    class P3:
        name = "gemini"
        is_free_tier = True

        def is_configured(self):
            return True

        def chat_completion(self, messages, temperature=0.7, max_tokens=4096):
            calls["p3"] += 1
            return "ok"

    monkeypatch.setenv("PROVIDER_PRIORITY", "openai,grok,gemini")
    monkeypatch.setattr("providers.manager.PROVIDER_REGISTRY", {"openai": P1, "grok": P2, "gemini": P3})
    monkeypatch.setattr("providers.manager.time.sleep", lambda _: None)

    manager = ProviderManager()
    result = manager.complete([{"role": "user", "content": "hi"}])
    assert result == "ok"
    assert calls == {"p1": 1, "p2": 1, "p3": 1}


def test_manager_all_fail_sanitizes_secrets(monkeypatch):
    class BadProvider:
        name = "gemini"
        is_free_tier = True

        def is_configured(self):
            return True

        def chat_completion(self, messages, temperature=0.7, max_tokens=4096):
            raise RuntimeError("Request failed for https://host/v1?key=AIzaSyLeakyKey1234567890")

    monkeypatch.setenv("PROVIDER_PRIORITY", "gemini")
    monkeypatch.setattr("providers.manager.PROVIDER_REGISTRY", {"gemini": BadProvider})
    monkeypatch.setattr("providers.manager.time.sleep", lambda _: None)

    manager = ProviderManager()
    with pytest.raises(RuntimeError) as exc_info:
        manager.complete([{"role": "user", "content": "hi"}])

    assert "AIzaSyLeakyKey1234567890" not in str(exc_info.value)


def _make_request(path: str) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
        "app": main.app,
    }
    return Request(scope)


def test_api_endpoints_sanitize_errors(monkeypatch):
    def fake_run(keyword):
        raise RuntimeError("Upstream failed with ?key=AIzaSyTopSecret9876543210")

    def fake_run_streaming(keyword):
        raise RuntimeError("Upstream failed with sk-proj-SecretOpenAIKey9876543210")
        yield  # pragma: no cover

    monkeypatch.setattr(main, "API_KEY", "")
    monkeypatch.setattr(main.orchestrator, "run", fake_run)
    monkeypatch.setattr(main.orchestrator, "run_streaming", fake_run_streaming)

    req_body = main.GenerateRequest(keyword="test")

    resp = main.generate_blog(_make_request("/api/generate"), req_body)
    assert resp.status_code == 500
    assert b"AIzaSyTopSecret9876543210" not in resp.body
    assert b"[REDACTED]" in resp.body

    captured_stream = {}

    def fake_streaming_response(content, media_type=None):
        captured_stream["media_type"] = media_type
        captured_stream["chunks"] = list(content)
        return captured_stream

    monkeypatch.setattr(main, "StreamingResponse", fake_streaming_response)

    coro = main.generate_blog_stream(_make_request("/api/generate/stream"), req_body)
    try:
        coro.send(None)
    except StopIteration as stop:
        stream_resp = stop.value

    chunks = "".join(stream_resp["chunks"])
    assert stream_resp["media_type"] == "text/event-stream"
    assert "sk-proj-SecretOpenAIKey9876543210" not in chunks
    assert "[REDACTED_KEY]" in chunks
