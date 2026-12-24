from unittest.mock import Mock

import pytest

from agentcc.models import AgentccAPIKey, AgentccOrgConfig, AgentccRequestLog
from agentcc.services import log_ingestion
from agentcc.services.log_ingestion import _compute_cost, ingest_request_logs


def test_compute_cost_uses_tts_input_characters():
    entry = {
        "model": "tts-1",
        "metadata": {
            "input_characters": "1000",
        },
    }

    assert _compute_cost(entry) == 0.015


def test_compute_cost_uses_stt_audio_seconds():
    entry = {
        "model": "whisper-1",
        "metadata": {
            "audio_seconds": "30",
        },
    }

    assert _compute_cost(entry) == 0.003


def test_compute_cost_does_not_charge_for_zero_generated_images(monkeypatch):
    captured = {}

    def fake_get_model_info(model):
        return {"mode": "image_generation"}

    def fake_calculate_total_cost(model, usage, at=None, warn_missing=True):
        captured.update(usage)
        return {"total_cost": 0}

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.model_pricing.get_model_info",
        fake_get_model_info,
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
        fake_calculate_total_cost,
    )

    entry = {
        "model": "gpt-image-1",
        "metadata": {
            "images_generated": 0,
        },
    }

    _compute_cost(entry)

    assert captured["images_generated"] == 0


def _price_from_catalogue_at(monkeypatch, price):
    """Stub the catalogue so a re-price is visible and nothing is looked up."""
    calls = []

    def fake_calculate_total_cost(model, usage, at=None, warn_missing=True):
        calls.append((model, dict(usage)))
        return {"total_cost": price}

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.model_pricing.get_model_info",
        lambda model: {"mode": "chat"},
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
        fake_calculate_total_cost,
    )
    return calls


def test_compute_cost_keeps_a_provider_reported_zero(monkeypatch):
    calls = _price_from_catalogue_at(monkeypatch, 0.42)
    entry = {
        "cost": 0,
        "metadata": {"cost_source": "provider_reported"},
        "model": "perplexity/sonar",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }

    assert _compute_cost(entry) == 0
    assert calls == []


def test_compute_cost_keeps_a_provider_reported_cost(monkeypatch):
    calls = _price_from_catalogue_at(monkeypatch, 0.42)
    entry = {
        "cost": 0.04271,
        "metadata": {"cost_source": "provider_reported"},
        "model": "perplexity/sonar",
        "prompt_tokens": 12088,
        "completion_tokens": 2743,
    }

    assert _compute_cost(entry) == 0.04271
    assert calls == []


def test_compute_cost_reprices_a_zero_without_provider_reported(monkeypatch):
    calls = _price_from_catalogue_at(monkeypatch, 0.42)
    for metadata in ({}, {"cost_source": "catalogue"}, {"cost_source": "unpriced"}):
        entry = {
            "cost": 0,
            "metadata": metadata,
            "model": "perplexity/sonar",
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }

        assert _compute_cost(entry) == 0.42, metadata
    assert len(calls) == 3


def test_compute_cost_reprices_an_unusable_provider_reported_cost(monkeypatch):
    _price_from_catalogue_at(monkeypatch, 0.42)
    for cost in (-1, None, "0", True, float("nan")):
        entry = {
            "cost": cost,
            "metadata": {"cost_source": "provider_reported"},
            "model": "perplexity/sonar",
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }

        assert _compute_cost(entry) == 0.42, cost


def test_compute_cost_zeroes_gateway_cache_hits(monkeypatch):
    calls = _price_from_catalogue_at(monkeypatch, 0.42)
    for entry in (
        {
            "cache_hit": True,
            "cost": 0,
            "metadata": {},
            "model": "openai/gpt-4o-mini",
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        },
        {
            "cache_hit": True,
            "cost": 0.000054,
            "metadata": {"cost_source": "catalogue"},
            "model": "openai/gpt-4o-mini",
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        },
        {
            "cache_hit": False,
            "cost": 0.000054,
            "metadata": {"cost_source": "cache_hit"},
            "model": "openai/gpt-4o-mini",
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        },
    ):
        assert _compute_cost(entry) == 0, entry
    assert calls == []


def test_compute_cost_ignores_default_fallback_for_unpriced_speech():
    for metadata in (
        {"cost_source": "unpriced", "input_characters": "1000"},
        {"input_characters": "1000"},
    ):
        entry = {
            "model": "acme/unpriced-tts",
            "cost": 0,
            "metadata": metadata,
        }
        assert _compute_cost(entry) == 0, metadata


def test_compute_cost_ignores_default_fallback_for_unpriced_chat_image_and_stt():
    entries = [
        {
            "model": "acme/unpriced-chat",
            "cost": 0,
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "metadata": {"cost_source": "unpriced"},
        },
        {
            "model": "acme/unpriced-image",
            "cost": 0,
            "metadata": {"cost_source": "unpriced", "images_generated": 2},
        },
        {
            "model": "acme/unpriced-stt",
            "cost": 0,
            "metadata": {"cost_source": "unpriced", "audio_seconds": "30"},
        },
    ]
    for entry in entries:
        assert _compute_cost(entry) == 0, entry["model"]


def test_compute_cost_skips_default_resolved_model_to_price_known_model():
    entry = {
        "resolved_model": "acme/unpriced-tts",
        "model": "tts-1-hd",
        "cost": 0,
        "metadata": {"input_characters": "1000"},
    }

    assert _compute_cost(entry) == 0.03


def test_compute_cost_keeps_positive_gateway_cost_for_custom_speech_model():
    entry = {
        "model": "acme/unpriced-tts",
        "cost": 0.025,
        "metadata": {
            "cost_source": "org_custom",
            "input_characters": "1000",
        },
    }

    assert _compute_cost(entry) == 0.025


@pytest.mark.django_db
def test_ingest_unpriced_speech_matches_unpriced_chat(organization):
    AgentccAPIKey.objects.create(
        gateway_key_id="test-key-unpriced-speech",
        name="unpriced-speech-key",
        organization=organization,
    )
    count = ingest_request_logs(
        [
            {
                "request_id": "ingest-unpriced-speech",
                "model": "acme/unpriced-tts",
                "provider": "openai",
                "cost": 0,
                "status_code": 200,
                "auth_key_id": "test-key-unpriced-speech",
                "metadata": {
                    "org_id": str(organization.id),
                    "cost_source": "unpriced",
                    "input_characters": "1000",
                },
            },
            {
                "request_id": "ingest-unpriced-chat",
                "model": "acme/unpriced-chat",
                "provider": "openai",
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "total_tokens": 1500,
                "cost": 0,
                "status_code": 200,
                "auth_key_id": "test-key-unpriced-speech",
                "metadata": {
                    "org_id": str(organization.id),
                    "cost_source": "unpriced",
                },
            },
        ]
    )

    assert count == 2
    speech_row = AgentccRequestLog.no_workspace_objects.get(
        request_id="ingest-unpriced-speech",
    )
    chat_row = AgentccRequestLog.no_workspace_objects.get(
        request_id="ingest-unpriced-chat",
    )
    assert speech_row.cost == 0
    assert speech_row.metadata["cost_source"] == "unpriced"
    assert chat_row.cost == 0
    assert chat_row.metadata["cost_source"] == "unpriced"


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not_stored"])
def test_a_batch_names_its_unpriced_models_in_one_warning(
    organization, monkeypatch, stored
):
    from agentic_eval.core_evals.fi_utils import token_count_helper

    if not stored:
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"gateway_log_storage_mode": "off"},
        )
    ours, helper = Mock(), Mock()
    monkeypatch.setattr(log_ingestion, "logger", ours)
    monkeypatch.setattr(token_count_helper, "logger", helper)
    usages = [
        {"model": "acme/unpriced-chat", "prompt_tokens": 1000},
        {"model": "acme/unpriced-tts", "metadata": {"input_characters": "1000"}},
        {"model": "gpt-4o-mini", "prompt_tokens": 1000},
    ]

    ingest_request_logs(
        [
            {
                "request_id": f"one-warning-{i}",
                "provider": "openai",
                "status_code": 200,
                "cost": 0,
                **usage,
                "metadata": {
                    "org_id": str(organization.id),
                    **usage.get("metadata", {}),
                },
            }
            for i, usage in enumerate(usages * 10)
        ]
    )

    helper.warning.assert_not_called()
    warnings = [
        call.kwargs
        for call in ours.warning.call_args_list
        if call.args[0] == "gateway_unknown_model_pricing"
    ]
    assert warnings == [
        {
            "org_id": str(organization.id),
            "model_count": 2,
            "models": ["acme/unpriced-chat", "acme/unpriced-tts"],
        }
    ]
