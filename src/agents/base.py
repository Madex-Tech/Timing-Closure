"""
Base agent class — all specialist agents inherit from this.

The agent lifecycle:
  1. receive() — gets an AgentMessage with design data
  2. analyze() — processes the data (LLM call or heuristic)
  3. propose() — outputs an AgentMessage with recommendations
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from src.core.config import LLMConfig
from src.core.models import AgentMessage, MessageType

logger = logging.getLogger(__name__)


class BaseAgent(ABC):
    """Abstract base for all agents in the system."""

    def __init__(self, name: str, llm_config: LLMConfig | None = None):
        self.name = name
        self.llm_config = llm_config
        self.history: list[AgentMessage] = []
        self._client = None

    @property
    def client(self):
        """Lazy-init the LLM client."""
        if self._client is None and self.llm_config is not None:
            self._client = self._init_llm_client()
        return self._client

    def _init_llm_client(self):
        """Initialize LLM client based on config."""
        import os

        api_key = os.environ.get(self.llm_config.api_key_env)
        if not api_key:
            logger.warning(f"No API key found in {self.llm_config.api_key_env}")
            return None

        if self.llm_config.provider in ("aicredits", "openai"):
            # AICredits and any OpenAI-compatible provider use the OpenAI SDK
            try:
                from openai import OpenAI
                return OpenAI(
                    api_key=api_key,
                    base_url=self.llm_config.base_url,
                )
            except ImportError:
                logger.warning("openai package not installed — using stubs")
                return None

        elif self.llm_config.provider == "anthropic":
            try:
                import anthropic
                return anthropic.Anthropic(api_key=api_key)
            except ImportError:
                logger.warning("anthropic package not installed — using stubs")
                return None

        else:
            raise ValueError(f"Unsupported LLM provider: {self.llm_config.provider}")

    def call_llm(self, system_prompt: str, user_prompt: str) -> str:
        """Make an LLM call and return the response text."""
        if self.client is None:
            logger.warning(f"[{self.name}] No LLM client — returning stub response")
            return self._stub_response(user_prompt)

        logger.info(f"[{self.name}] Calling LLM ({self.llm_config.model})...")

        try:
            if self.llm_config.provider in ("aicredits", "openai"):
                response = self.client.chat.completions.create(
                    model=self.llm_config.model,
                    max_tokens=self.llm_config.max_tokens,
                    temperature=self.llm_config.temperature,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
                text = response.choices[0].message.content

            elif self.llm_config.provider == "anthropic":
                response = self.client.messages.create(
                    model=self.llm_config.model,
                    max_tokens=self.llm_config.max_tokens,
                    temperature=self.llm_config.temperature,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                )
                text = response.content[0].text

            else:
                return self._stub_response(user_prompt)

        except Exception as e:
            logger.error(f"[{self.name}] LLM call failed: {e} — falling back to stub")
            return self._stub_response(user_prompt)

        logger.info(f"[{self.name}] LLM responded ({len(text)} chars)")
        return text

    @staticmethod
    def _strip_markdown_fences(text: str) -> str:
        """Strip markdown code fences (```json ... ```) from LLM responses."""
        import re
        # Match ```json ... ``` or ``` ... ```
        match = re.search(r'```(?:json)?\s*\n?(.*?)```', text, re.DOTALL)
        if match:
            return match.group(1).strip()
        return text.strip()

    def _stub_response(self, prompt: str) -> str:
        """Override in subclasses to provide meaningful stub responses for testing."""
        return json.dumps({"status": "stub", "agent": self.name, "message": "No LLM configured"})

    def make_message(
        self,
        msg_type: MessageType,
        receiver: str,
        payload: Any,
        iteration: int = 0,
    ) -> AgentMessage:
        """Create a message from this agent."""
        msg = AgentMessage(
            msg_type=msg_type,
            sender=self.name,
            receiver=receiver,
            payload=payload,
            iteration=iteration,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self.history.append(msg)
        return msg

    @abstractmethod
    def system_prompt(self) -> str:
        """Return the system prompt for this agent's LLM calls."""
        ...

    @abstractmethod
    def analyze(self, message: AgentMessage) -> Any:
        """Process incoming data and produce analysis."""
        ...

    @abstractmethod
    def propose(self, analysis: Any, iteration: int = 0) -> AgentMessage:
        """Generate an output message with recommendations."""
        ...
