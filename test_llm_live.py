#!/usr/bin/env python3
"""Optional manual smoke check for configured LLM integrations.

This file is intentionally inert during pytest collection. Running it directly
may send prompts to the configured external API and incur usage charges.
"""

from __future__ import annotations

import os
import sys
import json
import urllib.error
from pathlib import Path


def _dotenv_has_key(name: str) -> bool:
    """Return whether the local .env assigns *name*, without reading its value."""
    env_file = Path(__file__).resolve().parent / ".env"
    if not env_file.is_file():
        return False
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, _value = line.partition("=")
            if key.strip() == name:
                return True
    return False


def _safe_http_error(exc: urllib.error.HTTPError) -> str:
    """Extract Google's status and message without echoing request headers."""
    status = ""
    message = ""
    try:
        payload = json.loads(exc.read().decode("utf-8", errors="replace"))
        error = payload.get("error", {})
        status = str(error.get("status", "")).strip()
        message = str(error.get("message", "")).strip()
    except (json.JSONDecodeError, AttributeError, OSError):
        pass
    details = ": ".join(part for part in (status, message) if part)
    return f"HTTP {exc.code}" + (f" ({details})" if details else "")


def main() -> int:
    inherited_gemini = bool(os.environ.get("GEMINI_API_KEY"))
    dotenv_gemini = _dotenv_has_key("GEMINI_API_KEY")
    sys.path.insert(0, os.path.dirname(__file__))
    from src.core.llm_client import (
        AICREDITS_OPTIMIZER,
        AICREDITS_RTL,
        GEMINI_FLASH,
        create_llm_caller,
    )

    if os.environ.get("GEMINI_API_KEY"):
        checks = [
            (
                "Native Gemini",
                GEMINI_FLASH,
                "Reply with exactly: GLI Gemini API smoke test passed.",
            ),
        ]
    elif os.environ.get("AICREDITS_API_KEY"):
        checks = [
            (
                "Optimizer",
                AICREDITS_OPTIMIZER,
                'Suggest one timing optimization. Return JSON with parameter, value, and rationale.',
            ),
            (
                "RTL feedback",
                AICREDITS_RTL,
                'Suggest one behavior-preserving RTL timing optimization. Return JSON.',
            ),
        ]
    else:
        print("Set GEMINI_API_KEY or AICREDITS_API_KEY before running this manual check.")
        return 1

    print("GLI LLM integration check")
    for label, config, prompt in checks:
        source = "process environment" if inherited_gemini else (
            "project .env" if dotenv_gemini else "unavailable"
        )
        print(
            f"{label}: provider={config.provider} model={config.model} "
            f"endpoint={config.base_url}/models/{config.model}:generateContent "
            f"credential_source={source}"
        )
        try:
            response = create_llm_caller(config)(
                "You are a VLSI timing optimization assistant. Return valid JSON only.",
                prompt,
            )
            print(f"{label}: response received ({len(response)} characters)")
        except urllib.error.HTTPError as exc:
            print(f"{label}: failed: {_safe_http_error(exc)}")
            return 1
        except Exception as exc:
            print(f"{label}: failed: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
