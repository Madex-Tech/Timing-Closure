#!/usr/bin/env python3
"""Check Gemini credential and model endpoint without generating content."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.llm_client import GEMINI_FLASH


def main() -> int:
    key = GEMINI_FLASH.api_key or ""
    if not key.strip():
        print("Gemini credential is not configured.")
        return 2

    url = f"{GEMINI_FLASH.base_url}/models/{GEMINI_FLASH.model}"
    request = Request(url, headers={"x-goog-api-key": key})
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        print(
            f"Gemini model metadata: HTTP {response.status}; "
            f"model={payload.get('name', 'not returned')}"
        )
        return 0
    except HTTPError as error:
        try:
            payload = json.loads(error.read().decode("utf-8", errors="replace"))
            message = str(payload.get("error", {}).get("message", "request rejected"))
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "request rejected; response body omitted"
        message = message.replace(key, "[redacted]")[:300]
        print(f"Gemini model metadata: HTTP {error.code}; {message}")
        return 1
    except (TimeoutError, URLError, OSError) as error:
        message = str(error).replace(key, "[redacted]")[:300]
        print(f"Gemini model metadata: connection failed; {message}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
