from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Final

from tfc.utils.model_names import base_model_name


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    model_name: str
    temperature: float
    max_tokens: int
    # Modality support flags
    supports_audio: bool = False
    supports_pdf: bool = False
    # Vertex region for direct calls; litellm defaults to us-central1 otherwise, and some
    # models are served only from the global endpoint.
    vertex_location: str | None = None


# str + Enum, not StrEnum: str() and format() of a member stay as they are for callers.
class LiteLlmProvider(str, Enum):  # noqa: UP042
    VERTEX_AI = "vertex_ai"
    OPENAI = "openai"
    PERPLEXITY = "perplexity"
    ANTHROPIC = "anthropic"
    AWS_BEDROCK_ANTHROPIC = "aws_bedrock_anthropic"
    GROQ = "groq"
    VLLM = "vllm"
    TURING = "turing"
    PROTECT = "protect"
    PROTECT_FLASH = "protect_flash"


class ModelConfigs:
    """
    Single source of truth for model + runtime parameters.

    This is intentionally isolated from `agentic_eval/core/utils/constant.py` so the
    codebase can be refactored without depending on chained constants.
    """

    TURING_LARGE: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.TURING.value,
        model_name="turing_large",
        temperature=0.2,
        max_tokens=50000,
    )
    TURING_LARGE_XL: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.TURING.value,
        model_name="turing_large_xl",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
    )
    TURING_SMALL: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.TURING.value,
        model_name="turing_small",
        temperature=0.2,
        max_tokens=50000,
    )
    TURING_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.TURING.value,
        model_name="turing_flash",
        temperature=0.2,
        max_tokens=50000,
    )
    INTERNET_SEARCH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PERPLEXITY.value,
        model_name="perplexity/sonar-pro",
        temperature=0.2,
        max_tokens=16000,
    )
    # Perplexity Agent API (third-party LLM orchestration with built-in search/tools).
    # Backed by https://api.perplexity.ai/v1/agent; default model is gpt-5.1.
    PERPLEXITY_AGENT_GPT_5_1: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PERPLEXITY.value,
        model_name="perplexity/gpt-5.1",
        temperature=0.2,
        max_tokens=16000,
    )
    OPENAI_GPT_5_1: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.OPENAI.value,
        model_name="gpt-5.1",
        temperature=0.2,
        max_tokens=16000,
    )

    VERTEX_GEMINI_2_5_PRO: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-2.5-pro",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
    )

    VERTEX_GEMINI_2_5_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-2.5-flash",
        temperature=0.2,
        max_tokens=50000,
    )

    VERTEX_GEMINI_2_5_FLASH_LITE: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-2.5-flash-lite",
        temperature=0.2,
        max_tokens=16000,
    )

    # Claude Sonnet (used by EvalTextLLM defaults in constant.py today).
    CLAUDE_3_5_SONNET: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.ANTHROPIC.value,
        model_name="anthropic.claude-3-5-sonnet-20240620-v1:0",
        temperature=0.2,
        max_tokens=8100,
    )

    VERTEX_GEMINI_3_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3-flash-preview",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_PRO: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3-pro-preview",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
    )

    VERTEX_GEMINI_3_5_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.5-flash",
        temperature=0.2,
        max_tokens=8100,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_6_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.6-flash",
        temperature=0.2,
        max_tokens=8100,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_1_FLASH_LITE: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.1-flash-lite",
        temperature=0.2,
        max_tokens=8100,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_5_FLASH_LITE: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.5-flash-lite",
        temperature=0.2,
        max_tokens=8100,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_7_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.7-flash",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    VERTEX_GEMINI_3_8_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.8-flash",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    VERTEX_GEMINI_4_NEON: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-4-neon",
        temperature=0.2,
        max_tokens=50000,
        supports_audio=True,
        supports_pdf=True,
        vertex_location="global",
    )

    CLAUDE_4_5_SONNET_BEDROCK_ARN: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value,
        model_name=os.environ.get("BEDROCK_SONNET_ARN", ""),
        temperature=0.2,
        max_tokens=8100,
    )

    GROQ_LLAMA_3_3_70B: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.GROQ.value,
        model_name="groq/llama-3.3-70b-versatile",
        temperature=0.2,
        max_tokens=16000,
    )

    PROTECT_FLASH: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT_FLASH.value,
        model_name="protect_flash",
        temperature=0.0,
        max_tokens=128,
    )

    PROTECT: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT.value,
        model_name="protect",
        temperature=0.0,
        max_tokens=150,
    )

    PROTECT_TOXICITY: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT.value,
        model_name="protect_toxicity",
        temperature=0.0,
        max_tokens=150,
    )

    PROTECT_BIAS: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT.value,
        model_name="protect_bias",
        temperature=0.0,
        max_tokens=150,
    )

    PROTECT_PRIVACY: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT.value,
        model_name="protect_privacy",
        temperature=0.0,
        max_tokens=150,
    )

    PROTECT_PROMPT_INJECTION: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.PROTECT.value,
        model_name="protect_prompt_injection",
        temperature=0.0,
        max_tokens=150,
    )

    OPUS_4_5_BEDROCK_ARN: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value,
        model_name=os.environ.get("BEDROCK_OPUS_ARN", ""),
        temperature=0.2,
        max_tokens=50000,
    )

    SONNET_4_5_BEDROCK_ARN: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value,
        model_name=os.environ.get("BEDROCK_SONNET_ARN", ""),
        temperature=0.2,
        max_tokens=50000,
    )

    HAIKU_4_5_BEDROCK_ARN: Final[ModelConfig] = ModelConfig(
        provider=LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value,
        model_name=os.environ.get("BEDROCK_HAIKU_ARN", ""),
        temperature=0.2,
        max_tokens=50000,
    )

    @classmethod
    def get_config(cls, model_name: str) -> ModelConfig | None:
        """
        Resolves a ModelConfig given a model name string.
        Attempts exact match first, then checks without provider prefix.
        """
        if not model_name:
            return None

        # 1. Exact match across all configs
        for attr in dir(cls):
            cfg = getattr(cls, attr)
            if isinstance(cfg, ModelConfig):
                if cfg.model_name == model_name:
                    return cfg

        # 2. Match without provider prefix (e.g. "gpt-4o" matches "gpt-4o")
        # and handle common shorthands. Case-sensitive, as it always was.
        clean_name = base_model_name(model_name, lower=False)
        for attr in dir(cls):
            cfg = getattr(cls, attr)
            if isinstance(cfg, ModelConfig):
                if base_model_name(cfg.model_name, lower=False) == clean_name:
                    return cfg

        return None

    @classmethod
    def get_max_tokens(cls, model_name: str) -> int | None:
        """Resolves max tokens for a model name."""
        cfg = cls.get_config(model_name)
        return cfg.max_tokens if cfg else None

    @classmethod
    def get_temperature(cls, model_name: str) -> float | None:
        """Resolves default temperature for a model name."""
        cfg = cls.get_config(model_name)
        return cfg.temperature if cfg else None

    @classmethod
    def get_provider(cls, model_name: str) -> str | None:
        """Resolves provider for a model name."""
        cfg = cls.get_config(model_name)
        return cfg.provider if cfg else None

    @classmethod
    def get_vertex_location(cls, model_name: str) -> str | None:
        """Resolves the Vertex region a model must be called in, if it needs one."""
        cfg = cls.get_config(model_name)
        if cfg and cfg.vertex_location:
            return cfg.vertex_location
        bare = (model_name or "").strip().lower()
        if bare.startswith("vertex_ai/"):
            bare = bare.removeprefix("vertex_ai/")
        if bare.startswith("gemini-4"):
            return "global"
        return None

    @classmethod
    def is_turing(cls, model_name: str) -> bool:
        """Check if the model is a turing model."""
        cfg = cls.get_config(model_name)
        return bool(cfg and cfg.provider == LiteLlmProvider.TURING.value)

    @classmethod
    def is_protect(cls, model_name: str) -> bool:
        """Check if the model is a protect or protect_flash model."""
        cfg = cls.get_config(model_name)
        return bool(
            cfg
            and cfg.provider
            in (LiteLlmProvider.PROTECT.value, LiteLlmProvider.PROTECT_FLASH.value)
        )

    @classmethod
    def supports_audio(cls, model_name: str) -> bool:
        """Check if the model supports audio inputs."""
        cfg = cls.get_config(model_name)
        return bool(cfg and cfg.supports_audio)

    @classmethod
    def supports_pdf(cls, model_name: str) -> bool:
        """Check if the model supports PDF inputs."""
        cfg = cls.get_config(model_name)
        return bool(cfg and cfg.supports_pdf)

    _MULTIMODAL_ROUTED_MODALITIES: Final[frozenset[str]] = frozenset({"audio", "pdf"})

    @classmethod
    def resolve_turing_model_for_modalities(
        cls,
        model_name: str,
        detected_media_types: Mapping[str, str] | None,
    ) -> str:
        """Route audio- and PDF-input Turing evaluations to Turing Large.

        Turing Flash and Turing Small do not support audio or PDF inputs;
        whenever detected media includes audio or PDF, promote those variants
        to ``turing_large`` (which TuringClient upgrades to
        ``turing_large_xl`` as needed). Non-Turing models and inputs without
        audio or PDF are unchanged.
        """
        if not model_name or not cls.is_turing(model_name):
            return model_name
        if not detected_media_types:
            return model_name
        needs_multimodal_large = any(
            str(media_type or "").strip().lower() in cls._MULTIMODAL_ROUTED_MODALITIES
            for media_type in detected_media_types.values()
        )
        if needs_multimodal_large and model_name in (
            cls.TURING_FLASH.model_name,
            cls.TURING_SMALL.model_name,
        ):
            return cls.TURING_LARGE.model_name
        return model_name
