"""LLM service layer.

Public surface:
- LLMClient: async OpenAI-compatible chat client with timeout + one retry
- FakeLLMClient: deterministic test double
- PROMPT_VERSION: bump when prompts/schema expectations change
"""

from .client import LLMClient, LLMError, LLMResponse
from .fake import FakeLLMClient
from .prompts import PROMPT_VERSION

__all__ = [
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "FakeLLMClient",
    "PROMPT_VERSION",
]
