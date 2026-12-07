"""Centralized LLM instance creation for graph scenario services.

Each service call creates a fresh LLM instance (no shared mutable state).
"""

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import PLATFORM_GEMINI


def create_llm(temperature: float = 0.3, max_tokens: int = 400) -> LLM:
    """Create a fresh LLM instance (thread-safe — no shared state).

    Uses the platform standard model with the classification token budget.
    """
    config = PLATFORM_GEMINI.standard
    return LLM(
        model_name=config.model_name,
        provider=config.provider,
        temperature=temperature,
        max_tokens=max_tokens,
    )
