from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from core.config import get_settings

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """Raised when the LLM request fails or returns unusable output."""


@dataclass(slots=True)
class LLMResponse:
    content: str
    model: str
    latency_ms: int
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    raw: Optional[dict[str, Any]] = None


class LLMClient:
    """Small async OpenAI-compatible chat-completions client.

    Design constraints:
    - async only (no event-loop blocking)
    - timeout on every request
    - exactly one retry for transient/request-shape JSON failures
    - logs latency and token usage
    - never raises secrets into logs
    """

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        enabled: Optional[bool] = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = (api_key if api_key is not None else settings.LLM_API_KEY).strip()
        self.base_url = (
            base_url if base_url is not None else settings.LLM_BASE_URL
        ).rstrip("/")
        self.model = model if model is not None else settings.LLM_MODEL
        self.timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(settings.LLM_TIMEOUT_SECONDS)
        )
        self.enabled = bool(settings.LLM_ENABLED if enabled is None else enabled)
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _endpoint(self) -> str:
        # Accept either ".../v1" or a full ".../v1/chat/completions" base.
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 500,
        temperature: float = 0.2,
    ) -> LLMResponse:
        """Request a JSON object response from the model.

        Works with any OpenAI-compatible chat-completions endpoint, including
        local servers (Ollama, vLLM, LM Studio, llama.cpp). API key is optional
        for local servers that do not require authentication.

        Retries once on transient network/timeout/5xx/invalid-JSON failures.
        Caller is responsible for Pydantic validation and domain-level fallback.
        """
        if not self.enabled:
            raise LLMError("LLM is disabled (LLM_ENABLED=false)")

        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        last_error: Optional[Exception] = None
        for attempt in range(2):  # 1 attempt + 1 retry
            started = time.perf_counter()
            try:
                response = await self._post(payload)
                latency_ms = int((time.perf_counter() - started) * 1000)
                parsed = self._parse_response(response, latency_ms=latency_ms)
                logger.info(
                    "llm.complete ok model=%s latency_ms=%s prompt_tokens=%s completion_tokens=%s total_tokens=%s attempt=%s",
                    parsed.model,
                    parsed.latency_ms,
                    parsed.prompt_tokens,
                    parsed.completion_tokens,
                    parsed.total_tokens,
                    attempt + 1,
                )
                return parsed
            except (
                LLMError,
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.HTTPStatusError,
                json.JSONDecodeError,
            ) as exc:
                last_error = exc
                latency_ms = int((time.perf_counter() - started) * 1000)
                logger.warning(
                    "llm.complete failed attempt=%s latency_ms=%s error=%s",
                    attempt + 1,
                    latency_ms,
                    type(exc).__name__,
                )
                if attempt == 0:
                    await asyncio.sleep(0.25)
                    continue
                break

        assert last_error is not None
        raise LLMError(f"LLM request failed after retry: {type(last_error).__name__}") from last_error

    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        timeout = httpx.Timeout(self.timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            resp = await client.post(self._endpoint(), headers=self._headers(), json=payload)

        # Retry only on transient server/rate-limit responses; fail fast on others.
        if resp.status_code >= 500 or resp.status_code == 429:
            raise httpx.HTTPStatusError(
                f"transient status {resp.status_code}",
                request=resp.request,
                response=resp,
            )
        if resp.status_code >= 400:
            # Do not include response body in exception message (may contain sensitive data).
            raise LLMError(f"LLM request rejected with status {resp.status_code}")
        return resp

    def _parse_response(self, resp: httpx.Response, *, latency_ms: int) -> LLMResponse:
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("LLM response missing choices")

        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMError("LLM response missing message content")

        # Validate it is JSON now so callers get a clean retry/fallback signal.
        json.loads(content)

        usage = data.get("usage") or {}
        model = data.get("model") or self.model
        return LLMResponse(
            content=content,
            model=model,
            latency_ms=latency_ms,
            prompt_tokens=_as_int_or_none(usage.get("prompt_tokens")),
            completion_tokens=_as_int_or_none(usage.get("completion_tokens")),
            total_tokens=_as_int_or_none(usage.get("total_tokens")),
            raw=data,
        )


def _as_int_or_none(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
