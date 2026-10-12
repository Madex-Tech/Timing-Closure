#!/usr/bin/env python3
"""Optional manual smoke check for configured LLM integrations.

This file is intentionally inert during pytest collection. Running it directly
may send prompts to the configured external API and incur usage charges.
"""

from __future__ import annotations

import os
import sys


def main() -> int:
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
        try:
            response = create_llm_caller(config)(
                "You are a VLSI timing optimization assistant. Return valid JSON only.",
                prompt,
            )
            print(f"{label}: response received ({len(response)} characters)")
        except Exception as exc:
            print(f"{label}: failed: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
