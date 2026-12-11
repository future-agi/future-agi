"""Unit tests for migrated tracer, simulate, accounts, agentic_eval, and tfc helpers."""

from __future__ import annotations

import pytest

from accounts.host_events.signing import encode_body, signature, signature_header
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing
from simulate.utils.snapshot_projection import scrub_snapshot_secrets
from tfc.envelope_routes import valid_delegated_route
from tfc.logging.share_paths import redact_share_path
from tracer.constants.provider_icons import provider_icon_path


@pytest.mark.unit
def test_delegated_route_grammar():
    assert valid_delegated_route("chat", "POST", "/-/delegated/v1/chat/completions")
    assert not valid_delegated_route("chat", "GET", "/-/delegated/v1/chat/completions")
    assert valid_delegated_route("batch", "POST", "/-/batches")
    assert valid_delegated_route("batch", "GET", "/-/batches/batch-0123456789ab")
    assert valid_delegated_route(
        "batch", "POST", "/-/batches/batch-0123456789ab/cancel"
    )
    assert not valid_delegated_route("batch", "DELETE", "/-/batches/batch-0123456789ab")


@pytest.mark.unit
def test_host_event_signing_roundtrip():
    secret = b"a" * 32
    body = encode_body("futureagi", [{"id": "evt-1", "kind": "org.updated"}])
    sig = signature(secret, 1700000000, body)
    assert len(sig) == 64
    hdr = signature_header(secret, "k1", body, now=1700000000)
    assert hdr == f"t=1700000000,kid=k1,v1={sig}"

    with pytest.raises(ValueError, match="32 bytes"):
        signature(b"short", 1700000000, body)


@pytest.mark.unit
def test_provider_icon_paths_are_root_relative():
    assert provider_icon_path("openai") == "/icons/settings/openai.png"
    assert provider_icon_path("vapi") == "/assets/providers/vapi.svg"
    assert provider_icon_path(None) is None


@pytest.mark.unit
def test_scrub_snapshot_secrets_removes_nested_secrets_and_preserves_data():
    snap = {
        "name": "agent-1",
        "api_key": "secret-val",
        "nested": {"api_secret": "nested-secret", "safe": 42},
    }
    cleaned = scrub_snapshot_secrets(snap)
    assert cleaned["name"] == "agent-1"
    assert "api_key" not in cleaned
    assert "api_secret" not in cleaned["nested"]
    assert cleaned["nested"]["safe"] == 42


@pytest.mark.unit
def test_share_path_redaction_preserves_non_share_paths():
    assert redact_share_path("/api/v1/projects/") == "/api/v1/projects/"


@pytest.mark.unit
def test_model_catalog_and_pricing_available():
    assert len(AVAILABLE_MODELS) > 0
    pricing = get_model_pricing("gpt-4o")
    assert pricing is not None

    # Retired dev-priced models remain priceable without returning to pickers.
    retired_expected = {
        "claude-3-opus": (15.0, 75.0),
        "claude-3-opus-20240229": (15.0, 75.0),
        "openrouter/anthropic/claude-3-opus": (15.0, 75.0),
        "openrouter/anthropic/claude-3-sonnet": (3.0, 15.0),
        "openrouter/anthropic/claude-3.5-sonnet:beta": (3.0, 15.0),
        "openrouter/anthropic/claude-3-haiku": (0.25, 1.25),
        "openrouter/anthropic/claude-3-haiku-20240307": (0.25, 1.25),
        "openrouter/meta-llama/llama-3-70b-instruct": (0.12, 0.12),
        "openrouter/meta-llama/llama-3-70b-instruct:nitro": (0.12, 0.12),
        "openrouter/meta-llama/llama-3-8b-instruct:extended": (0.06, 0.06),
        "openrouter/meta-llama/llama-3-8b-instruct:free": (0.0, 0.0),
        "openrouter/mistralai/mistral-7b-instruct:free": (0.0, 0.0),
        "gemini-1.5-pro": (1.25, 5.0),
        "gemini-1.5-flash": (0.075, 0.30),
        "openrouter/google/gemini-pro-1.5": (1.25, 5.0),
    }
    picker_names = {m["model_name"] for m in AVAILABLE_MODELS if "model_name" in m}
    for name, (inp, out) in retired_expected.items():
        p = get_model_pricing(name)
        assert p is not None, f"retired model {name} lost pricing"
        assert p["input_per_1M_tokens"] == inp
        assert p["output_per_1M_tokens"] == out
        assert name not in picker_names


@pytest.mark.unit
def test_prompt_optimizer_scope_fails_closed_without_tenant_lineage():
    from types import SimpleNamespace

    from simulate.utils.prompt_optimizer_scope import (
        PromptOptimiserScopeError,
        _validate_prompt_run,
    )

    with pytest.raises(PromptOptimiserScopeError):
        _validate_prompt_run(SimpleNamespace(id="run-1"), using="default")
