"""Tests for hosted agent model validation supporting self-hosted gateway models."""

from __future__ import annotations

import uuid

import pytest

from simulate.serializers.harness_job import (
    HOSTED_AGENT_MODELS,
    HarnessAgentSerializer,
    is_valid_hosted_agent_model,
)
from simulate.serializers.harness_release import HarnessHostedAgentRequestSerializer


@pytest.mark.parametrize(
    "model",
    [
        *HOSTED_AGENT_MODELS,
        "openai/gpt-4o-mini",
        "gpt-4o-mini",
        "anthropic/claude-sonnet-4-5",
        "openrouter/openai/gpt-4o-mini",
        "custom-provider/model_v2:latest",
    ],
)
def test_hosted_agent_request_serializer_accepts_gateway_and_curated_models(model):
    serializer = HarnessHostedAgentRequestSerializer(
        data={
            "suite_id": str(uuid.uuid4()),
            "name": "Self-hosted chat agent",
            "instructions": "Help customers resolve order questions.",
            "model": model,
            "idempotency_key": f"hosted-agent-{model}",
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["model"] == model


@pytest.mark.parametrize(
    "bad_model", ["", "   ", "../etc/passwd", "bad model with spaces", "bad;rm"]
)
def test_hosted_agent_request_serializer_rejects_invalid_models(bad_model):
    assert not is_valid_hosted_agent_model(bad_model)
    serializer = HarnessHostedAgentRequestSerializer(
        data={
            "suite_id": str(uuid.uuid4()),
            "name": "Invalid agent",
            "instructions": "Help customers.",
            "model": bad_model,
            "idempotency_key": "hosted-agent-bad",
        }
    )
    assert not serializer.is_valid()
    assert "model" in serializer.errors


def test_harness_agent_serializer_accepts_self_hosted_gateway_model():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "hosted_agent",
            "config": {
                "name": "Support assistant",
                "instructions": "Answer questions concisely.",
                "model": "openai/gpt-4o-mini",
            },
        },
        context={"composition": True},
    )
    assert serializer.is_valid(), serializer.errors
