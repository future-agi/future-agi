"""Unit & API tests for eval reasoning_effort round-trip and per-model capabilities."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from agentic_eval.core.utils.reasoning_capabilities import (
    REASONING_EFFORT_LEVELS,
    bedrock_claude_effort_for_model,
    claude_effort_for_model,
    get_model_reasoning_capabilities,
    is_openai_gpt5_chat_model,
    is_openai_reasoning_model,
    openai_chat_tool_route,
    resolve_reasoning_effort_for_model,
    validate_judge_model_params,
    validate_reasoning_effort,
)
from agentic_eval.core_evals.run_prompt.other_services.manager import (
    get_llm_parameters,
    get_model_parameters,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.contracts import (
    EvalTemplateCreateV2RequestSerializer,
    EvalTemplateUpdateV2RequestSerializer,
)
from model_hub.types import EvalCreateRequest, EvalUpdateRequest
from model_hub.utils.eval_list import _RUN_CONFIG_DEFAULTS, build_run_config_view


class TestModelReasoningCapabilities:
    @pytest.mark.parametrize(
        ("model", "provider", "expected_supported", "expected_levels"),
        [
            # Claude (matches agentcc-gateway/internal/models/claude_effort.go)
            ("claude-opus-4-5-20251101", "anthropic", True, ["low", "medium", "high"]),
            ("claude-opus-4-6", "anthropic", True, ["low", "medium", "high", "max"]),
            ("claude-sonnet-4-6", "anthropic", True, ["low", "medium", "high", "max"]),
            (
                "claude-opus-4-7",
                "anthropic",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "claude-sonnet-5",
                "anthropic",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "claude-haiku-5-5",
                "anthropic",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "us.anthropic.claude-opus-4-6-v1:0",
                "bedrock",
                True,
                ["low", "medium", "high", "max"],
            ),
            (
                "claude-mythos-preview",
                "anthropic",
                True,
                ["low", "medium", "high", "max"],
            ),
            (
                "claude-mythos-5-0",
                "anthropic",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            ("claude-3-5-sonnet-20241022", "anthropic", False, []),
            ("claude-sonnet-4-5-20250929", "anthropic", False, []),
            # Gemini (matches agentcc-gateway/internal/providers/gemini/thinking_level.go)
            ("gemini/gemini-2.5-pro", "gemini", True, ["low", "medium", "high"]),
            (
                "gemini/gemini-2.5-flash",
                "gemini",
                True,
                ["none", "minimal", "low", "medium", "high"],
            ),
            (
                "gemini/gemini-2.5-flash-lite",
                "gemini",
                True,
                ["none", "minimal", "low", "medium", "high"],
            ),
            ("gemini/gemini-3-pro-preview", "gemini", True, ["low", "high"]),
            (
                "gemini/gemini-3.1-pro-preview",
                "gemini",
                True,
                ["low", "medium", "high"],
            ),
            (
                "gemini/gemini-3-flash-preview",
                "gemini",
                True,
                ["minimal", "low", "medium", "high"],
            ),
            ("gemini/gemini-3.7-flash", "gemini", True, ["low", "medium", "high"]),
            ("gemini/gemini-3.8-flash", "gemini", True, ["low", "medium", "high"]),
            ("vertex_ai/gemini-4-carbon", "vertex_ai", True, ["low", "medium", "high"]),
            ("vertex_ai/gemini-4-argon", "vertex_ai", True, ["low", "medium", "high"]),
            (
                "vertex_ai/gemini-4-neon",
                "vertex_ai",
                True,
                ["low", "medium", "high", "xhigh"],
            ),
            (
                "vertex_ai/gemini-4-hydrogen",
                "vertex_ai",
                True,
                ["low", "medium", "high", "xhigh"],
            ),
            (
                "gemini/gemini-helium",
                "gemini",
                True,
                ["minimal", "low", "medium", "high", "xhigh"],
            ),
            ("gemini/gemini-2.0-flash", "gemini", False, []),
            ("gemini/gemini-3.1-flash-lite-image", "gemini", False, []),
            # OpenAI (o-series, GPT-5, GPT-6, non-reasoning GPT-4o)
            ("o1", "openai", True, ["low", "medium", "high"]),
            ("o1-2024-12-17", "openai", True, ["low", "medium", "high"]),
            ("o1-pro", "openai", True, ["low", "medium", "high"]),
            ("o1-mini", "openai", False, []),
            ("o1-mini-2024-09-12", "openai", False, []),
            ("openai/o1-mini", "openai", False, []),
            ("o1-preview", "openai", False, []),
            ("o3-mini", "openai", True, ["low", "medium", "high"]),
            ("azure/o3-mini", "azure", True, ["low", "medium", "high"]),
            ("o4-mini", "openai", True, ["low", "medium", "high"]),
            ("gpt-5", "openai", True, ["minimal", "low", "medium", "high"]),
            ("gpt-5-mini", "openai", True, ["minimal", "low", "medium", "high"]),
            ("gpt-5-pro", "openai", True, ["high"]),
            ("gpt-5-pro-2025-10-06", "openai", True, ["high"]),
            ("gpt-5.1", "openai", True, ["none", "low", "medium", "high"]),
            ("gpt-5.2", "openai", True, ["none", "low", "medium", "high", "xhigh"]),
            ("gpt-5.2-pro", "openai", True, ["medium", "high", "xhigh"]),
            ("gpt-5.2-pro-2025-12-11", "openai", True, ["medium", "high", "xhigh"]),
            ("gpt-5.4", "openai", True, ["none", "low", "medium", "high", "xhigh"]),
            ("gpt-5.4-pro", "openai", True, ["medium", "high", "xhigh"]),
            ("gpt-5.5-pro", "openai", True, ["medium", "high", "xhigh"]),
            (
                "gpt-5.6",
                "openai",
                True,
                ["none", "low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-5.6-sol",
                "openai",
                True,
                ["none", "low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-5.6-sol-pro",
                "openai",
                True,
                ["medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6-astra",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6.1-sol",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6-sol",
                "openai",
                True,
                ["none", "low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6-luna",
                "openai",
                True,
                ["none", "low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6.1-terra",
                "openai",
                True,
                ["none", "low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6.2-sol",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6.2-astra",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6.3-astra",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            (
                "gpt-6-rosalind",
                "openai",
                True,
                ["low", "medium", "high", "xhigh", "max"],
            ),
            ("gpt-5-chat", "openai", False, []),
            ("gpt-5-chat-latest", "openai", False, []),
            ("azure/gpt-5-chat-latest", "azure", False, []),
            (
                "gpt-5.1-chat-latest",
                "openai",
                True,
                ["minimal", "low", "medium", "high"],
            ),
            ("gpt-4o", "openai", False, []),
            ("gpt-4o-mini", "openai", False, []),
            ("gpt-4.1", "openai", False, []),
            # Mistral / Groq / xAI
            (
                "mistral/mistral-large-4-0",
                "mistral",
                True,
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/mistral-medium-3-5",
                "mistral",
                True,
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/mistral-small-2603",
                "mistral",
                True,
                ["none", "low", "medium", "high"],
            ),
            (
                "mistral/magistral-medium-latest",
                "mistral",
                True,
                ["none", "low", "medium", "high"],
            ),
            ("mistral/codestral-latest", "mistral", False, []),
            ("mistral/mistral-large-2407", "mistral", False, []),
            ("groq/openai/gpt-oss-120b", "groq", True, ["low", "medium", "high"]),
            ("groq/qwen/qwen3-32b", "groq", True, ["none", "medium"]),
            ("groq/qwen/qwen3.6-27b", "groq", True, ["none", "medium"]),
            (
                "groq/qwen/qwen3.8-27b",
                "groq",
                True,
                ["none", "low", "medium", "high"],
            ),
            ("groq/qwen/qwen3-coder", "groq", False, []),
            ("openrouter/qwen/qwen3-coder-480b-a35b-instruct", "openrouter", False, []),
            ("qwen.qwen3-coder-480b-a35b-v1:0", "bedrock", False, []),
            ("groq/llama-3.3-70b-versatile", "groq", False, []),
            ("deepseek/deepseek-r1", "deepseek", False, []),
            ("xai/grok-3-mini", "xai", True, ["low", "high"]),
            ("xai/grok-4.3", "xai", True, ["low", "medium", "high"]),
            ("xai/grok-4.3-latest", "xai", True, ["low", "medium", "high"]),
            ("xai/grok-4.5", "xai", True, ["low", "medium", "high"]),
            ("xai/grok-4.6", "xai", True, ["low", "medium", "high"]),
            ("xai/grok-4.7", "xai", True, ["low", "medium", "high", "xhigh"]),
            ("xai/grok-4.20-non-reasoning", "xai", False, []),
            ("xai/grok-3", "xai", False, []),
            # Turing / Protect / Decision / Non-chat
            ("turing_large", "turing", False, []),
            ("turing_small", "turing", False, []),
            ("turing_flash", "turing", False, []),
            ("protect", "protect", False, []),
            ("jev-latest", "typesafe", False, []),
            ("decision/foo", None, False, []),
            ("whisper-1", "openai", False, []),
        ],
    )
    def test_per_model_capabilities(
        self, model, provider, expected_supported, expected_levels
    ):
        supported, levels = get_model_reasoning_capabilities(model, provider=provider)
        assert supported is expected_supported
        assert levels == expected_levels

    def test_non_chat_mode_disables_reasoning(self):
        assert get_model_reasoning_capabilities("gpt-5", mode="tts") == (False, [])
        assert get_model_reasoning_capabilities(
            "claude-opus-4-6", mode="embedding"
        ) == (False, [])

    def test_claude_and_bedrock_effort_translation(self):
        assert claude_effort_for_model("claude-opus-4-6", "max") == "max"
        assert claude_effort_for_model("claude-opus-4-6", "minimal") == "low"
        assert claude_effort_for_model("claude-opus-4-6", "xhigh") is None
        assert claude_effort_for_model("claude-opus-4-6", "none") is None
        assert claude_effort_for_model("claude-opus-4-7", "xhigh") == "xhigh"
        assert (
            bedrock_claude_effort_for_model("us.anthropic.claude-opus-4-5-v1:0", "high")
            is None
        )
        assert (
            bedrock_claude_effort_for_model(
                "us.anthropic.claude-sonnet-4-6-v1:0", "max"
            )
            == "max"
        )

    def test_groq_qwen3_and_openai_pro_resolution(self):
        # Direct Groq calls map non-"none" levels on qwen3-32b / qwen3.6-27b to "default"
        assert (
            resolve_reasoning_effort_for_model(
                "groq/qwen/qwen3-32b", "high", provider="groq"
            )
            == "default"
        )
        assert (
            resolve_reasoning_effort_for_model(
                "qwen/qwen3.6-27b", "low", provider="groq"
            )
            == "default"
        )
        assert (
            resolve_reasoning_effort_for_model(
                "groq/qwen/qwen3-32b", "none", provider="groq"
            )
            == "none"
        )
        # Gateway calls keep canonical level so groq_thinking.go normalizes + sets reasoning_format
        assert (
            resolve_reasoning_effort_for_model(
                "groq/qwen/qwen3-32b", "high", provider="groq", for_gateway=True
            )
            == "high"
        )
        # qwen3.8-27b keeps full levels on direct Groq calls
        assert (
            resolve_reasoning_effort_for_model(
                "groq/qwen/qwen3.8-27b", "high", provider="groq"
            )
            == "high"
        )
        # Non-reasoning qwen3-coder* resolves to None
        assert (
            resolve_reasoning_effort_for_model(
                "openrouter/qwen/qwen3-coder-480b-a35b-instruct", "high"
            )
            is None
        )
        # OpenAI strict level validation
        assert resolve_reasoning_effort_for_model("gpt-6-astra", "none") is None
        assert resolve_reasoning_effort_for_model("gpt-6.1-sol", "none") is None
        assert resolve_reasoning_effort_for_model("gpt-6-astra", "max") == "max"
        assert resolve_reasoning_effort_for_model("gpt-5.6", "max") == "max"
        assert resolve_reasoning_effort_for_model("gpt-5-pro", "low") is None
        assert resolve_reasoning_effort_for_model("gpt-5-pro", "high") == "high"
        assert resolve_reasoning_effort_for_model("gpt-5.2-pro", "low") is None
        assert resolve_reasoning_effort_for_model("gpt-5.2-pro", "medium") == "medium"
        assert resolve_reasoning_effort_for_model("xai/grok-4.7", "xhigh") == "xhigh"
        # gpt-5-chat* excluded as non-reasoning (keeps max_completion_tokens flag separate)
        assert resolve_reasoning_effort_for_model("gpt-5-chat", "high") is None
        assert resolve_reasoning_effort_for_model("gpt-5-chat-latest", "low") is None
        assert is_openai_reasoning_model("gpt-5-chat") is False
        assert is_openai_reasoning_model("gpt-5-chat-latest") is False
        assert is_openai_gpt5_chat_model("gpt-5-chat") is True
        assert is_openai_gpt5_chat_model("gpt-5-chat-latest") is True
        assert is_openai_gpt5_chat_model("gpt-5.1-chat-latest") is False
        # gpt-6.2* / gpt-6.3* reject "none" while supporting low..max
        assert resolve_reasoning_effort_for_model("gpt-6.2-sol", "none") is None
        assert resolve_reasoning_effort_for_model("gpt-6.2-astra", "none") is None
        assert resolve_reasoning_effort_for_model("gpt-6.3-astra", "none") is None
        assert resolve_reasoning_effort_for_model("gpt-6.2-sol", "max") == "max"
        assert resolve_reasoning_effort_for_model("gpt-6.3-astra", "high") == "high"
        assert resolve_reasoning_effort_for_model("gpt-6.1-terra", "none") == "none"
        # Managed gateway alias "falcon_ai" forwards canonical effort on gateway only
        assert (
            resolve_reasoning_effort_for_model("falcon_ai", "high", for_gateway=True)
            == "high"
        )
        assert (
            resolve_reasoning_effort_for_model("falcon_ai", "max", for_gateway=True)
            == "max"
        )
        assert resolve_reasoning_effort_for_model("falcon_ai", "high") is None

    def test_openai_chat_tool_route_matches_gateway_table(self):
        assert openai_chat_tool_route("gpt-5") == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.2") == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.60") == "tools_on_chat"
        assert openai_chat_tool_route("o3") == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.4") == "tools_without_effort"
        assert openai_chat_tool_route("gpt-5.4-mini") == "tools_without_effort"
        assert openai_chat_tool_route("gpt-5.5") == "tools_without_effort"
        assert openai_chat_tool_route("gpt-5.6") == "tools_only_with_none"
        assert openai_chat_tool_route("gpt-5.6-sol") == "tools_only_with_none"
        assert openai_chat_tool_route("gpt-6-sol") == "tools_only_with_none"
        assert openai_chat_tool_route("gpt-6-luna") == "tools_only_with_none"
        assert openai_chat_tool_route("openai/gpt-6-sol") == "tools_only_with_none"
        assert openai_chat_tool_route("gpt-6-astra") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.1-sol") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.1-terra") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.2-sol") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.2-astra") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.3-astra") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.4-sol") == "tools_on_responses"
        assert openai_chat_tool_route("gpt-5-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.4-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.5-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.6-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.6-sol-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.6-sol-pro-2026-09-01") == "not_on_chat"
        assert openai_chat_tool_route("gpt-6-sol-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-6-luna-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-6.1-terra-pro") == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.3-codex") == "not_on_chat"
        assert openai_chat_tool_route("o3-pro") == "tools_on_chat"

    def test_openai_chat_tool_route_azure_column_matches_gateway_table(self):
        # Azure allows gpt-5.4/gpt-5.5 with effort, gpt-5.6 without effort,
        # and gpt-6.1-terra with "none".
        assert openai_chat_tool_route("gpt-5.4", azure=True) == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.4-mini", azure=True) == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.5", azure=True) == "tools_on_chat"
        assert openai_chat_tool_route("gpt-5.6", azure=True) == "tools_without_effort"
        assert (
            openai_chat_tool_route("gpt-5.6-sol", azure=True) == "tools_without_effort"
        )
        assert (
            openai_chat_tool_route("gpt-6.1-terra", azure=True)
            == "tools_only_with_none"
        )
        assert openai_chat_tool_route("gpt-6-sol", azure=True) == "tools_only_with_none"
        assert (
            openai_chat_tool_route("gpt-6-luna", azure=True) == "tools_only_with_none"
        )
        assert openai_chat_tool_route("gpt-6-astra", azure=True) == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.1-sol", azure=True) == "tools_on_responses"
        assert openai_chat_tool_route("gpt-6.2-sol", azure=True) == "tools_on_responses"
        # -pro models never match tools_only_with_none on Azure either
        assert openai_chat_tool_route("gpt-5.6-sol-pro", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("gpt-6-sol-pro", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("gpt-6-luna-pro", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("gpt-6.1-terra-pro", azure=True) == "not_on_chat"
        # Azure-only Responses-only models (codex, o3-pro)
        assert openai_chat_tool_route("gpt-5-codex", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.1-codex", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("gpt-5.2-codex", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("codex-mini", azure=True) == "not_on_chat"
        assert openai_chat_tool_route("o3-pro", azure=True) == "not_on_chat"
        # Unlisted Azure deployment names stay on chat completions
        assert (
            openai_chat_tool_route("my-custom-deployment", azure=True)
            == "tools_on_chat"
        )
        assert openai_chat_tool_route("gpt-6.4-custom", azure=True) == "tools_on_chat"


class TestGetLLMParameters:
    def test_claude_opus_4_6_includes_max_level(self):
        params = get_llm_parameters("claude-opus-4-6", provider="anthropic")
        dropdown = params["reasoning"]["dropdowns"][0]
        assert dropdown["label"] == "reasoning_effort"
        assert dropdown["options"] == ["low", "medium", "high", "max"]
        assert dropdown["default"] == "medium"

    def test_gemini_3_pro_returns_exact_levels_and_valid_default(self):
        params = get_model_parameters("gemini", "gemini/gemini-3-pro-preview", "llm")
        dropdown = params["reasoning"]["dropdowns"][0]
        assert dropdown["options"] == ["low", "high"]
        assert dropdown["default"] in dropdown["options"]

    def test_non_reasoning_and_turing_omit_reasoning_section(self):
        assert "reasoning" not in get_llm_parameters("gpt-4o", provider="openai")
        assert "reasoning" not in get_llm_parameters("turing_large", provider="turing")
        assert "reasoning" not in get_llm_parameters("protect", provider="protect")
        assert "reasoning" not in get_llm_parameters("o1-mini", provider="openai")
        assert "reasoning" not in get_llm_parameters("o1-preview", provider="openai")
        assert "reasoning" not in get_llm_parameters("qwen3-coder", provider="groq")

    @pytest.mark.parametrize(
        "model",
        [
            "claude-sonnet-4-5",
            "claude-sonnet-4-5-20250929",
            "claude-haiku-4-5",
            "claude-opus-4-1",
        ],
    )
    def test_litellm_supports_reasoning_fallback_preserves_legacy_claude_controls(
        self, model
    ):
        params = get_llm_parameters(model, provider="anthropic")
        assert "reasoning" in params
        dropdown = params["reasoning"]["dropdowns"][0]
        assert dropdown["label"] == "reasoning_effort"
        assert dropdown["default"] == "medium"

    @pytest.mark.parametrize(
        "model,provider",
        [
            ("turing_large", "turing"),
            ("protect", "protect"),
            ("o1-mini", "openai"),
            ("o1-preview", "openai"),
            ("gpt-4o", "openai"),
            ("gpt-5-chat", "openai"),
            ("gpt-5-chat-latest", "openai"),
            ("whisper-1", "openai"),
            ("openrouter/qwen/qwen3-coder", "openrouter"),
        ],
    )
    def test_explicit_non_reasoning_exclusions_never_fall_back_to_litellm(
        self, model, provider
    ):
        with patch(
            "agentic_eval.core_evals.run_prompt.other_services.manager.litellm.supports_reasoning",
            return_value=True,
        ):
            assert "reasoning" not in get_llm_parameters(model, provider=provider)


class TestEvalRequestSchemasValidation:
    @pytest.mark.parametrize("level", [None, *REASONING_EFFORT_LEVELS])
    def test_create_and_update_pydantic_accept_canonical_levels(self, level):
        create_req = EvalCreateRequest(
            name="reasoning-eval",
            instructions="Grade {{output}}",
            model="claude-opus-4-6",
            reasoning_effort=level,
            model_params={"temperature": 0.2, "reasoning_effort": level},
        )
        assert create_req.reasoning_effort == level

        update_req = EvalUpdateRequest(
            reasoning_effort=level,
            model_params={"max_tokens": 512, "reasoning_effort": level},
        )
        assert update_req.reasoning_effort == level

    @pytest.mark.parametrize("bad_level", ["ultra", "", 123, True])
    def test_pydantic_rejects_invalid_reasoning_effort(self, bad_level):
        with pytest.raises(ValidationError):
            EvalCreateRequest(
                name="bad-eval",
                instructions="Grade {{output}}",
                reasoning_effort=bad_level,
            )
        with pytest.raises(ValidationError):
            EvalUpdateRequest(reasoning_effort=bad_level)
        with pytest.raises(ValidationError):
            EvalCreateRequest(
                name="bad-eval",
                instructions="Grade {{output}}",
                model_params={"reasoning_effort": bad_level},
            )

    def test_pydantic_keeps_extra_forbid_and_rejects_unknown_model_params_key(self):
        with pytest.raises(ValidationError):
            EvalCreateRequest(
                name="extra-field-eval",
                instructions="Grade {{output}}",
                unknown_field="nope",
            )
        with pytest.raises(ValidationError):
            EvalUpdateRequest(unknown_field="nope")
        with pytest.raises(ValueError, match="Unsupported model_params"):
            validate_judge_model_params({"top_p": 0.9})
        with pytest.raises(ValueError, match="Invalid reasoning_effort"):
            validate_reasoning_effort("extreme")

    def test_drf_serializers_validate_and_reject_invalid_levels(self):
        valid = EvalTemplateCreateV2RequestSerializer(
            data={
                "name": "drf-eval",
                "instructions": "Grade {{output}}",
                "model": "claude-opus-4-6",
                "reasoning_effort": "max",
                "model_params": {"temperature": 0.1, "max_tokens": 512},
            }
        )
        assert valid.is_valid(), valid.errors

        bad_level = EvalTemplateCreateV2RequestSerializer(
            data={
                "name": "drf-eval",
                "instructions": "Grade {{output}}",
                "reasoning_effort": "turbo",
            }
        )
        assert not bad_level.is_valid()
        assert "reasoning_effort" in bad_level.errors

        bad_params = EvalTemplateUpdateV2RequestSerializer(
            data={"model_params": {"reasoning_effort": "turbo"}}
        )
        assert not bad_params.is_valid()
        assert "model_params" in bad_params.errors


class TestBuildRunConfigViewRoundTrip:
    def test_preserves_model_params_and_reasoning_effort_when_present(self):
        binding = SimpleNamespace(
            config={
                "run_config": {
                    "model": "claude-opus-4-6",
                    "model_params": {"temperature": 0.1, "reasoning_effort": "max"},
                    "reasoning_effort": "max",
                }
            },
            error_localizer=False,
        )
        view = build_run_config_view(binding)
        assert view["model_params"] == {"temperature": 0.1, "reasoning_effort": "max"}
        assert view["reasoning_effort"] == "max"

    def test_omits_optional_keys_when_absent(self):
        binding = SimpleNamespace(config={"run_config": {}}, error_localizer=False)
        view = build_run_config_view(binding)
        assert set(view.keys()) == set(_RUN_CONFIG_DEFAULTS)


@pytest.mark.django_db
class TestEvalTemplateReasoningEffortAPI:
    CREATE_URL = "/model-hub/eval-templates/create-v2/"

    def test_llm_eval_create_detail_update_clear_round_trip(self, auth_client):
        create_resp = auth_client.post(
            self.CREATE_URL,
            {
                "name": "thinking-judge-llm",
                "eval_type": "llm",
                "instructions": "Judge {{output}}",
                "model": "claude-opus-4-6",
                "output_type": "pass_fail",
                "model_params": {"temperature": 0.2, "max_tokens": 1024},
                "reasoning_effort": "max",
            },
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        template_id = create_resp.data["result"]["id"]

        template = EvalTemplate.objects.get(id=template_id)
        assert template.config["model_params"] == {
            "temperature": 0.2,
            "max_tokens": 1024,
            "reasoning_effort": "max",
        }

        detail_url = f"/model-hub/eval-templates/{template_id}/detail/"
        update_url = f"/model-hub/eval-templates/{template_id}/update/"

        detail_resp = auth_client.get(detail_url)
        assert detail_resp.status_code == 200, detail_resp.data
        detail = detail_resp.data["result"]
        assert detail["reasoning_effort"] == "max"
        assert detail["model_params"] == {
            "temperature": 0.2,
            "max_tokens": 1024,
            "reasoning_effort": "max",
        }

        # Update only reasoning_effort — preserves temperature & max_tokens
        update_resp = auth_client.put(
            update_url,
            {"reasoning_effort": "low"},
            format="json",
        )
        assert update_resp.status_code == 200, update_resp.data
        detail_after = auth_client.get(detail_url).data["result"]
        assert detail_after["reasoning_effort"] == "low"
        assert detail_after["model_params"] == {
            "temperature": 0.2,
            "max_tokens": 1024,
            "reasoning_effort": "low",
        }

        # Clear reasoning_effort back to Auto (None) — keeps temperature & max_tokens
        clear_resp = auth_client.put(
            update_url,
            {"reasoning_effort": None},
            format="json",
        )
        assert clear_resp.status_code == 200, clear_resp.data
        detail_cleared = auth_client.get(detail_url).data["result"]
        assert detail_cleared["reasoning_effort"] is None
        assert detail_cleared["model_params"] == {
            "temperature": 0.2,
            "max_tokens": 1024,
        }

    def test_agent_eval_create_and_detail_round_trip(self, auth_client):
        create_resp = auth_client.post(
            self.CREATE_URL,
            {
                "name": "thinking-judge-agent",
                "eval_type": "agent",
                "instructions": "Inspect {{output}}",
                "model": "gpt-5.2",
                "output_type": "pass_fail",
                "reasoning_effort": "xhigh",
            },
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        template_id = create_resp.data["result"]["id"]

        detail = auth_client.get(
            f"/model-hub/eval-templates/{template_id}/detail/"
        ).data["result"]
        assert detail["reasoning_effort"] == "xhigh"
        assert detail["model_params"] == {"reasoning_effort": "xhigh"}

    def test_invalid_reasoning_effort_and_extra_fields_return_400(self, auth_client):
        bad_create = auth_client.post(
            self.CREATE_URL,
            {
                "name": "bad-thinking-level",
                "eval_type": "llm",
                "instructions": "Judge {{output}}",
                "model": "claude-opus-4-6",
                "reasoning_effort": "ultra",
            },
            format="json",
        )
        assert bad_create.status_code == 400

        bad_model_params = auth_client.post(
            self.CREATE_URL,
            {
                "name": "bad-model-params",
                "eval_type": "llm",
                "instructions": "Judge {{output}}",
                "model": "claude-opus-4-6",
                "model_params": {"reasoning_effort": "invalid_level"},
            },
            format="json",
        )
        assert bad_model_params.status_code == 400

        unknown_field = auth_client.post(
            self.CREATE_URL,
            {
                "name": "unknown-extra-field",
                "eval_type": "llm",
                "instructions": "Judge {{output}}",
                "model": "claude-opus-4-6",
                "bogus_key": "rejected",
            },
            format="json",
        )
        assert unknown_field.status_code == 400

    def test_code_eval_update_ignores_and_drops_model_params_and_reasoning_effort(
        self, auth_client
    ):
        from model_hub.models.evals_metric import EvalTemplate

        create_resp = auth_client.post(
            self.CREATE_URL,
            {
                "name": "code-eval-no-thinking",
                "eval_type": "code",
                "code": "def evaluate(row): return 1.0",
                "output_type": "pass_fail",
                "model_params": {"temperature": 0.2, "reasoning_effort": "high"},
                "reasoning_effort": "high",
            },
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        template_id = create_resp.data["result"]["id"]

        template = EvalTemplate.objects.get(id=template_id)
        assert "model_params" not in (template.config or {})
        assert "reasoning_effort" not in (template.config or {})

        update_resp = auth_client.put(
            f"/model-hub/eval-templates/{template_id}/update/",
            {
                "code": "def evaluate(row): return 0.9",
                "model_params": {"temperature": 0.4, "reasoning_effort": "high"},
                "reasoning_effort": "max",
            },
            format="json",
        )
        assert update_resp.status_code == 200, update_resp.data
        template.refresh_from_db()
        assert "model_params" not in (template.config or {})
        assert "reasoning_effort" not in (template.config or {})

        detail = auth_client.get(
            f"/model-hub/eval-templates/{template_id}/detail/"
        ).data["result"]
        assert detail["model_params"] is None
        assert detail["reasoning_effort"] is None

    def test_resolve_reasoning_effort_for_model_guards_direct_calls(self):
        from agentic_eval.core.utils.reasoning_capabilities import (
            resolve_reasoning_effort_for_model,
        )

        assert (
            resolve_reasoning_effort_for_model("gpt-4o", "high", provider="openai")
            is None
        )
        assert (
            resolve_reasoning_effort_for_model("o1-mini", "high", provider="openai")
            is None
        )
        assert (
            resolve_reasoning_effort_for_model("o3", "max", provider="openai") is None
        )
        assert (
            resolve_reasoning_effort_for_model("gpt-5", "max", provider="openai")
            is None
        )
        assert (
            resolve_reasoning_effort_for_model("o3", "high", provider="openai")
            == "high"
        )
        assert (
            resolve_reasoning_effort_for_model(
                "claude-opus-4-6", "minimal", provider="anthropic"
            )
            == "low"
        )
        assert (
            resolve_reasoning_effort_for_model(
                "claude-opus-4-6", "max", provider="anthropic"
            )
            == "max"
        )

    def test_models_list_exposes_supports_reasoning_and_reasoning_levels(
        self, auth_client
    ):
        sample_models = [
            {"model_name": "claude-opus-4-6", "providers": "anthropic", "mode": "chat"},
            {"model_name": "gpt-4o", "providers": "openai", "mode": "chat"},
            {"model_name": "turing_large", "providers": "turing", "mode": "chat"},
            {
                "model_name": "gemini/gemini-3-pro-preview",
                "providers": "gemini",
                "mode": "chat",
            },
        ]
        with (
            patch(
                "model_hub.views.run_prompt.one_time_model_providers_update",
                return_value=None,
            ),
            patch(
                "model_hub.views.run_prompt.LiteLLMModelManager.get_available_providers",
                return_value={"anthropic", "openai", "gemini"},
            ),
            patch("model_hub.views.run_prompt.LiteLLMModelManager") as mock_manager_cls,
        ):
            mock_manager_cls.return_value.models = sample_models
            resp = auth_client.get("/model-hub/api/models_list/?page_size=20")

        assert resp.status_code == 200, resp.data
        by_name = {row["model_name"]: row for row in resp.data["results"]}
        assert by_name["claude-opus-4-6"]["supports_reasoning"] is True
        assert by_name["claude-opus-4-6"]["reasoning_levels"] == [
            "low",
            "medium",
            "high",
            "max",
        ]
        assert by_name["gemini/gemini-3-pro-preview"]["supports_reasoning"] is True
        assert by_name["gemini/gemini-3-pro-preview"]["reasoning_levels"] == [
            "low",
            "high",
        ]
        assert by_name["gpt-4o"]["supports_reasoning"] is False
        assert by_name["gpt-4o"]["reasoning_levels"] == []
        assert by_name["turing_large"]["supports_reasoning"] is False
        assert by_name["turing_large"]["reasoning_levels"] == []
