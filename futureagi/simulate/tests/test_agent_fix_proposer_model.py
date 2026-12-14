"""Regression tests for Epoch proposer_model validation, exposure, and runtime enforcement."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from django.test import override_settings

from simulate.pydantic_schemas.agent_fix import FixRequest
from simulate.serializers.agent_fix import (
    AgentFixLaunchOptionsSerializer,
    AgentFixLaunchSerializer,
    AgentFixRequestSerializer,
)
from simulate.services.agent_fix_models import _reserve_call
from simulate.services.hosted_harness import HostedHarnessError


@override_settings(
    AGENT_FIX_ENGINE_MODELS=["openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"]
)
def test_launch_serializer_accepts_configured_proposer_model():
    ser = AgentFixLaunchSerializer(
        data={
            "source_run_id": str(uuid.uuid4()),
            "target_scenario_keys": ["case-1"],
            "surfaces": ["prompt"],
            "budget_credits": 100,
            "proposer_model": "openai/gpt-6.1-sol",
        }
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["proposer_model"] == "openai/gpt-6.1-sol"


@override_settings(
    AGENT_FIX_ENGINE_MODELS=["openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"]
)
def test_launch_serializer_rejects_unlisted_proposer_model():
    ser = AgentFixLaunchSerializer(
        data={
            "source_run_id": str(uuid.uuid4()),
            "target_scenario_keys": ["case-1"],
            "surfaces": ["prompt"],
            "budget_credits": 100,
            "proposer_model": "unlisted/rogue-model",
        }
    )
    assert not ser.is_valid()
    assert "proposer_model" in ser.errors


@override_settings(
    AGENT_FIX_ENGINE_MODELS=["openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"]
)
def test_request_and_launch_options_expose_proposer_and_engine_models():
    req = FixRequest(
        target_scenario_keys=["case-1"],
        failing_sub_goals=["goal-1"],
        surfaces=["prompt"],
        budget_usd=1.0,
        max_minutes=30,
        proposer_model="anthropic/claude-opus-5.5",
    )
    serialized = AgentFixRequestSerializer(req.model_dump(mode="json")).data
    assert serialized["proposer_model"] == "anthropic/claude-opus-5.5"

    opts_ser = AgentFixLaunchOptionsSerializer()
    assert opts_ser.get_engine_models(SimpleNamespace()) == [
        "openai/gpt-6.1-sol",
        "anthropic/claude-opus-5.5",
    ]


@override_settings(
    AGENT_FIX_ENGINE_MODELS=["openai/gpt-6.1-sol", "anthropic/claude-opus-5.5"]
)
def test_reserve_call_rejects_different_engine_model_when_proposer_pinned():
    fix_run = SimpleNamespace(
        id=uuid.uuid4(),
        request={"proposer_model": "openai/gpt-6.1-sol", "budget_usd": 5.0},
        engine_notes={},
    )
    body = json.dumps({"model": "anthropic/claude-opus-5.5", "messages": []}).encode()
    with pytest.raises(HostedHarnessError) as exc:
        _reserve_call(fix_run, body)
    assert exc.value.status_code == 403
    assert exc.value.code == "fix_model_not_allowed"
    assert "openai/gpt-6.1-sol" in exc.value.message
