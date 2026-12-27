from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from .client import LLMError, LLMResponse


@dataclass
class FakeLLMCall:
    system_prompt: str
    user_prompt: str
    max_tokens: int
    temperature: float


class FakeLLMClient:
    """Deterministic LLM test double.

    Usage:
    - pass `responses=[...]` as strings/dicts/LLMResponse/Exception instances
    - or pass `response_json=...` for a fixed JSON response
    - inspect `calls` for prompt assertions
    """

    def __init__(
        self,
        *,
        responses: Optional[list[Any]] = None,
        response_json: Optional[dict[str, Any]] = None,
        model: str = "fake-llm",
        enabled: bool = True,
    ) -> None:
        self._responses = list(responses or [])
        self._response_json = response_json
        self.model = model
        self.enabled = enabled
        self.calls: list[FakeLLMCall] = []

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 500,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls.append(
            FakeLLMCall(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        )

        if not self.enabled:
            raise LLMError("LLM is disabled (LLM_ENABLED=false)")

        if self._responses:
            next_item = self._responses.pop(0)
            if isinstance(next_item, Exception):
                raise next_item
            if isinstance(next_item, LLMResponse):
                return next_item
            if isinstance(next_item, dict):
                content = json.dumps(next_item)
            else:
                content = str(next_item)
            return LLMResponse(
                content=content,
                model=self.model,
                latency_ms=1,
                prompt_tokens=10,
                completion_tokens=20,
                total_tokens=30,
            )

        if self._response_json is not None:
            return LLMResponse(
                content=json.dumps(self._response_json),
                model=self.model,
                latency_ms=1,
                prompt_tokens=10,
                completion_tokens=20,
                total_tokens=30,
            )

        raise LLMError("FakeLLMClient has no scripted response")
