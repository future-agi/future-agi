"""Centralized LLM instance creation for graph scenario services.

Each service call creates a fresh LLM instance (no shared mutable state).
"""

from agentic_eval.core.llm.gemini4_policy import classification_max_tokens
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import PLATFORM_GEMINI

CLASSIFICATION_MAX_TOKENS = 400


def create_llm(temperature: float = 0.3, max_tokens: int | None = None) -> LLM:
    """Create a fresh LLM instance (thread-safe — no shared state).

    Uses the platform standard model. Without ``max_tokens`` it is set up for a
    short classification: low thinking and the classification token budget.
    """
    config = PLATFORM_GEMINI.standard
    if max_tokens is not None:
        return LLM(
            model_name=config.model_name,
            provider=config.provider,
            temperature=temperature,
            max_tokens=max_tokens,
        )
    return LLM(
        model_name=config.model_name,
        provider=config.provider,
        temperature=temperature,
        max_tokens=classification_max_tokens(
            config.model_name, CLASSIFICATION_MAX_TOKENS
        ),
        thinking_level="LOW",
    )
