from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Final, Optional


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
    vertex_location: Optional[str] = None
    # When set, explicit budgets may exceed max_tokens (the platform default)
    # up to this provider limit. Other models retain their historical cap.
    max_output_tokens: int | None = None
    # Default Gemini thinking level for models that take a level instead of a
    # token budget (Gemini 4). The request policy in core/llm/gemini4_policy.py
    # applies it; other models ignore it.
    thinking_level: str | None = None

    @property
    def bare_model_name(self) -> str:
        return self.model_name.removeprefix(f"{self.provider}/")


class LiteLlmProvider(str, Enum):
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
    def get_config(cls, model_name: str) -> Optional[ModelConfig]:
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
        # and handle common shorthands
        clean_name = model_name.split("/")[-1] if "/" in model_name else model_name
        for attr in dir(cls):
            cfg = getattr(cls, attr)
            if isinstance(cfg, ModelConfig):
                if cfg.model_name.split("/")[-1] == clean_name:
                    return cfg

        # Gemini 4 ids are new, so they resolve here, bare or vertex_ai/-qualified.
        # Every id that existed before resolves exactly as it did: 3.8 Flash, for
        # one, stays unknown to these lookups. A different provider's qualified
        # ID is not a Vertex alias.
        key = model_name if "/" in model_name else f"vertex_ai/{model_name}"
        return _GEMINI_4_MODELS.get(key)

    @classmethod
    def get_max_tokens(cls, model_name: str) -> Optional[int]:
        """Output ceiling used when building a completion payload."""
        cfg = cls.get_config(model_name)
        if cfg is None:
            return None
        return cfg.max_output_tokens or cfg.max_tokens

    @classmethod
    def get_temperature(cls, model_name: str) -> Optional[float]:
        """Resolves default temperature for a model name."""
        cfg = cls.get_config(model_name)
        return cfg.temperature if cfg else None

    @classmethod
    def get_provider(cls, model_name: str) -> Optional[str]:
        """Resolves provider for a model name."""
        cfg = cls.get_config(model_name)
        return cfg.provider if cfg else None

    @classmethod
    def get_vertex_location(cls, model_name: str) -> Optional[str]:
        """Resolves the Vertex region a model must be called in, if it needs one."""
        cfg = cls.get_config(model_name)
        return cfg.vertex_location if cfg else None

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


# Register new platform models separately from the legacy suffix-based lookup:
# gemini/gemini-3.8-flash, for example, is not a Vertex request.
_VERTEX_GEMINI_3_8_FLASH: Final[ModelConfig] = ModelConfig(
    provider=LiteLlmProvider.VERTEX_AI.value,
    model_name="vertex_ai/gemini-3.8-flash",
    temperature=0.2,
    max_tokens=50000,
    max_output_tokens=65536,
    supports_audio=True,
    supports_pdf=True,
    vertex_location="global",
)
# Gemini 4 is served only from the global, us and eu endpoints. It takes a
# thinking level, never a budget; max_output_tokens covers thinking and answer.
_VERTEX_GEMINI_4_HYDROGEN: Final[ModelConfig] = ModelConfig(
    provider=LiteLlmProvider.VERTEX_AI.value,
    model_name="vertex_ai/gemini-4-hydrogen",
    temperature=0.2,
    max_tokens=50000,
    max_output_tokens=65536,
    supports_audio=True,
    supports_pdf=True,
    vertex_location="global",
    thinking_level="MEDIUM",
)
_PLATFORM_MODELS = {
    config.model_name: config
    for config in (
        ModelConfigs.VERTEX_GEMINI_3_7_FLASH,
        _VERTEX_GEMINI_3_8_FLASH,
        _VERTEX_GEMINI_4_HYDROGEN,
        ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE,
        ModelConfigs.VERTEX_GEMINI_3_5_FLASH_LITE,
    )
}
# The only platform models the general ModelConfigs lookups may see. The rest
# of _PLATFORM_MODELS (3.8 Flash) is visible only to PlatformGeminiDefaults.
_GEMINI_4_MODELS = {
    name: config
    for name, config in _PLATFORM_MODELS.items()
    if name.startswith("vertex_ai/gemini-4-")
}
# The frontend has its own Docker build context. Its packaged copy of this
# manifest is checked for parity in the deployment tests.
_POLICY = json.loads(Path(__file__).with_name("platform-gemini.json").read_text())


@dataclass(frozen=True)
class PlatformGeminiDefaults:
    standard: ModelConfig
    lite: ModelConfig
    _lite_overridden: bool

    def lite_for(self, previous: ModelConfig) -> ModelConfig:
        # A standard-only override must not downgrade features already on 3.5
        # Lite, or upgrade the cheaper synthetic prompt path.
        return self.lite if self._lite_overridden else previous

    @classmethod
    def parse(cls, raw: str | None) -> PlatformGeminiDefaults:
        try:
            values = json.loads(raw) if raw else {}
        except ValueError as exc:
            raise ValueError(
                "FI_PLATFORM_GEMINI_DEFAULTS must be a JSON object"
            ) from exc
        if not isinstance(values, dict) or values.keys() - _POLICY.keys():
            raise ValueError(
                "FI_PLATFORM_GEMINI_DEFAULTS accepts only standard and lite"
            )

        def selection(tier: str) -> ModelConfig:
            model = values.get(tier, _POLICY[tier]["default"])
            if model in _POLICY[tier]["allowed"]:
                return _PLATFORM_MODELS[model]
            raise ValueError(f"Unsupported FI_PLATFORM_GEMINI_DEFAULTS {tier} model")

        return cls(selection("standard"), selection("lite"), "lite" in values)


# Django imports the same object during startup; standalone agentic_eval does
# not need to configure Django to use it.
PLATFORM_GEMINI = PlatformGeminiDefaults.parse(os.getenv("FI_PLATFORM_GEMINI_DEFAULTS"))
