"""
Unified LLM client factory — creates callable(system, user) -> str
for any supported provider.

All endpoints go through AICredits.in (OpenAI-compatible gateway).
One API key, one billing — models from Google, Qwen, DeepSeek, etc.

Usage:
  1. Put your key in vlsi-agents/.env:  AICREDITS_API_KEY=sk-...
  2. The factory auto-loads it on import.

Supports:
  - AICredits.in (primary — all models via OpenAI-compatible endpoint)
  - Native Google Gemini (fallback)
  - OpenAI / Anthropic (if needed)
  - Deterministic fallback (no API key)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

LLMCaller = Callable[[str, str], str]


def _load_dotenv() -> None:
    """Load .env file from project root if it exists."""
    if os.environ.get("GLI_DISABLE_DOTENV", "").strip().lower() in {"1", "true", "yes"}:
        return
    # Search upward from this file for .env
    search = Path(__file__).resolve().parent
    for _ in range(5):
        env_file = search / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = value.strip().strip("'\"")
                    if key and value and key not in os.environ:
                        os.environ[key] = value
                        logger.debug(f"Loaded {key} from {env_file}")
            return
        search = search.parent

# Auto-load on import
_load_dotenv()


@dataclass
class LLMEndpoint:
    """Configuration for a single LLM endpoint."""
    provider: str               # "aicredits", "gemini", "openai", "anthropic"
    model: str
    api_key_env: str            # Environment variable holding the key
    base_url: str = ""          # For OpenAI-compatible endpoints
    temperature: float = 0.3
    max_tokens: int = 4096

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env)

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.api_key.strip())


# =============================================================
# AICredits.in endpoints — all use the same API key
# =============================================================

# Optimizer: Gemini 2.5 Flash — best reasoning/cost ratio for PD optimization
AICREDITS_OPTIMIZER = LLMEndpoint(
    provider="aicredits",
    model="google/gemini-2.5-flash",
    api_key_env="AICREDITS_API_KEY",
    base_url="https://api.aicredits.in/v1",
    temperature=0.3,
    max_tokens=4096,
)

# RTL Feedback: Gemini 2.5 Flash Lite — cheapest for long-context RTL analysis
AICREDITS_RTL = LLMEndpoint(
    provider="aicredits",
    model="google/gemini-2.5-flash-lite",
    api_key_env="AICREDITS_API_KEY",
    base_url="https://api.aicredits.in/v1",
    temperature=0.4,
    max_tokens=8192,
)

# General purpose (legacy compat)
AICREDITS_GEMINI_FLASH = LLMEndpoint(
    provider="aicredits",
    model="google/gemini-2.5-flash",
    api_key_env="AICREDITS_API_KEY",
    base_url="https://api.aicredits.in/v1",
    temperature=0.4,
    max_tokens=8192,
)

# Qwen (kept for backward compat, but Gemini Flash is cheaper)
AICREDITS_QWEN = LLMEndpoint(
    provider="aicredits",
    model="qwen/qwen3-next-80b-a3b-instruct",
    api_key_env="AICREDITS_API_KEY",
    base_url="https://api.aicredits.in/v1",
    temperature=0.3,
    max_tokens=4096,
)

# =============================================================
# Native endpoints (fallback if AICredits is down)
# =============================================================

GEMINI_FLASH = LLMEndpoint(
    provider="gemini",
    model=os.environ.get("GLI_GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash",
    api_key_env="GEMINI_API_KEY",
    base_url="https://generativelanguage.googleapis.com/v1beta",
    temperature=0.4,
    max_tokens=8192,
)


def create_llm_caller(endpoint: LLMEndpoint) -> LLMCaller | None:
    """
    Create a callable(system_prompt, user_prompt) -> response_text
    for the given endpoint. Returns None if no API key is available.
    """
    if not endpoint.available:
        logger.info(
            f"No API key for {endpoint.provider}/{endpoint.model} "
            f"(set {endpoint.api_key_env})"
        )
        return None

    if endpoint.provider in ("aicredits", "openai"):
        return _make_openai_caller(endpoint)
    elif endpoint.provider == "gemini":
        return _make_gemini_caller(endpoint)
    elif endpoint.provider == "anthropic":
        return _make_anthropic_caller(endpoint)
    else:
        logger.warning(f"Unknown provider: {endpoint.provider}")
        return None


def create_best_available_caller(
    preferred: list[LLMEndpoint] | None = None,
) -> tuple[LLMCaller | None, LLMEndpoint | None]:
    """
    Try endpoints in order, return the first one with a valid API key.
    Returns (caller, endpoint) or (None, None).
    """
    if preferred is None:
        preferred = [AICREDITS_OPTIMIZER, AICREDITS_GEMINI_FLASH, GEMINI_FLASH]

    provider_preference = os.environ.get("GLI_LLM_PROVIDER", "auto").strip().lower()
    if provider_preference in {"gemini", "google", "native_gemini"}:
        preferred = [GEMINI_FLASH]
    elif provider_preference in {"aicredits", "aicredits.in"}:
        preferred = [endpoint for endpoint in preferred if endpoint.provider == "aicredits"]
        if not preferred:
            preferred = [AICREDITS_OPTIMIZER, AICREDITS_RTL]

    for ep in preferred:
        caller = create_llm_caller(ep)
        if caller is not None:
            logger.info(f"Using LLM: {ep.provider}/{ep.model}")
            return caller, ep

    logger.info("No LLM endpoint available — will use deterministic fallback")
    return None, None


def _make_openai_caller(ep: LLMEndpoint) -> LLMCaller:
    """OpenAI-compatible caller (works for AICredits.in too)."""

    def call(system_prompt: str, user_prompt: str) -> str:
        import urllib.request

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ep.api_key}",
        }
        body = json.dumps({
            "model": ep.model,
            "temperature": ep.temperature,
            "max_tokens": ep.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }).encode()

        url = f"{ep.base_url}/chat/completions"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())

        return data["choices"][0]["message"]["content"]

    return call


def _make_gemini_caller(ep: LLMEndpoint) -> LLMCaller:
    """Native Google Gemini API caller."""

    def call(system_prompt: str, user_prompt: str) -> str:
        import urllib.request

        url = f"{ep.base_url}/models/{ep.model}:generateContent"
        body = json.dumps({
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": ep.temperature,
                "maxOutputTokens": ep.max_tokens,
            },
        }).encode()

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": ep.api_key,
        }
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        _, response_body = _gemini_request_bytes(req)
        data = json.loads(response_body.decode())

        candidates = data.get("candidates", [])
        if not candidates:
            raise RuntimeError("Gemini API returned no response candidates")

        parts = candidates[0].get("content", {}).get("parts", [])
        text_parts = [part["text"] for part in parts if isinstance(part.get("text"), str)]
        if not text_parts:
            raise RuntimeError("Gemini API returned no text content")
        return "\n".join(text_parts)

    return call


def _gemini_request_bytes(request) -> tuple[int, bytes]:
    """Request Gemini content with one bounded retry for transient outages."""
    import urllib.request

    from urllib.error import HTTPError, URLError

    retryable_http = {429, 500, 502, 503, 504}
    try:
        timeout = float(os.environ.get("GLI_LLM_TIMEOUT_S", "120"))
    except (TypeError, ValueError):
        timeout = 120.0
    timeout = min(300.0, max(10.0, timeout))

    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except HTTPError as error:
            if error.code not in retryable_http or attempt == 1:
                raise
            logger.warning(
                "Gemini returned transient HTTP %d; retrying once after a short delay",
                error.code,
            )
            error.close()
        except (TimeoutError, URLError, OSError):
            if attempt == 1:
                raise
            logger.warning("Gemini request timed out or disconnected; retrying once")
        time.sleep(1.0)
    raise RuntimeError("Gemini request retry ended without a response")


def _make_anthropic_caller(ep: LLMEndpoint) -> LLMCaller:
    """Anthropic API caller."""

    def call(system_prompt: str, user_prompt: str) -> str:
        import urllib.request

        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": ep.api_key,
            "anthropic-version": "2023-06-01",
        }
        body = json.dumps({
            "model": ep.model,
            "max_tokens": ep.max_tokens,
            "temperature": ep.temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }).encode()

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")

        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())

        return data["content"][0]["text"]

    return call


def strip_markdown_fences(text: str) -> str:
    """Strip ```json ... ``` fences from LLM output."""
    match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()
