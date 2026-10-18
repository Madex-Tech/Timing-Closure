import json
import urllib.request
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
