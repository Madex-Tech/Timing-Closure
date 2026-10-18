import json
import urllib.error
import urllib.request
from io import BytesIO
from contextlib import AbstractContextManager

from src.core import llm_client


class _Response(AbstractContextManager):
    def read(self):
        return json.dumps({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}).encode()

    def __exit__(self, exc_type, exc_value, traceback):
        return False


def _request_body_for(monkeypatch, endpoint):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    caller = llm_client.create_llm_caller(endpoint)
    assert caller is not None
    assert caller("system", "user") == "ok"
    return captured["body"]


def test_gemini_3_request_omits_removed_temperature(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "secret")
    endpoint = llm_client.LLMEndpoint(
        provider="gemini",
        model="gemini-3.8-flash",
        api_key_env="TEST_GEMINI_KEY",
        base_url="https://example.invalid/v1beta",
        temperature=0.4,
        max_tokens=256,
    )

    body = _request_body_for(monkeypatch, endpoint)

    assert body["generationConfig"] == {"maxOutputTokens": 256}


def test_older_gemini_request_keeps_temperature(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "secret")
    endpoint = llm_client.LLMEndpoint(
        provider="gemini",
        model="gemini-2.5-flash",
        api_key_env="TEST_GEMINI_KEY",
        base_url="https://example.invalid/v1beta",
        temperature=0.2,
        max_tokens=128,
    )

    body = _request_body_for(monkeypatch, endpoint)

    assert body["generationConfig"] == {
        "maxOutputTokens": 128,
        "temperature": 0.2,
    }


def test_gemini_requests_json_when_system_prompt_requires_it(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "secret")
    endpoint = llm_client.LLMEndpoint(
        provider="gemini",
        model="gemini-3.8-flash",
        api_key_env="TEST_GEMINI_KEY",
        base_url="https://example.invalid/v1beta",
        max_tokens=256,
    )
    captured = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode())
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    caller = llm_client.create_llm_caller(endpoint)
    assert caller is not None
    assert caller("Return valid JSON only", "user") == "ok"
    assert captured["body"]["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_retries_transient_503_without_exposing_key(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "secret")
    endpoint = llm_client.LLMEndpoint(
        provider="gemini",
        model="gemini-3.8-flash",
        api_key_env="TEST_GEMINI_KEY",
        base_url="https://example.invalid/v1beta",
    )
    attempts = []
    delays = []

    def fake_urlopen(request, timeout):
        attempts.append(request)
        if len(attempts) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 503, "Service Unavailable", {}, BytesIO(b"{}")
            )
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(llm_client.time, "sleep", delays.append)
    monkeypatch.setattr(llm_client.random, "uniform", lambda _a, _b: 0.0)

    caller = llm_client.create_llm_caller(endpoint)
    assert caller is not None
    assert caller("system", "user") == "ok"
    assert len(attempts) == 2
    assert delays == [1.0]
    assert "secret" not in attempts[0].full_url
