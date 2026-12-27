"""Validation tests for per-key model and provider access pattern rules."""

import pytest

from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeyUpdateSerializer,
)


@pytest.mark.parametrize(
    "patterns,expected",
    [
        (["gpt-4o", "claude-3-5-sonnet"], ["gpt-4o", "claude-3-5-sonnet"]),
        (["gpt-4*", "-gpt-4-vision*"], ["gpt-4*", "-gpt-4-vision*"]),
        (["*", "-o1*"], ["*", "-o1*"]),
        (["-openai", "-azure*"], ["-openai", "-azure*"]),
        ([" gpt-4* ", "gpt-4*"], ["gpt-4*"]),
        (["openai/*-4*-mini"], ["openai/*-4*-mini"]),
    ],
)
def test_api_key_serializers_accept_valid_access_patterns(patterns, expected):
    create = AgentccAPIKeyCreateSerializer(
        data={
            "name": "pattern-key",
            "allowed_models": patterns,
            "allowed_providers": patterns,
        }
    )
    assert create.is_valid(), create.errors
    assert create.validated_data["allowed_models"] == expected
    assert create.validated_data["allowed_providers"] == expected

    update = AgentccAPIKeyUpdateSerializer(
        data={
            "allowed_models": patterns,
            "allowed_providers": patterns,
        }
    )
    assert update.is_valid(), update.errors
    assert update.validated_data["allowed_models"] == expected
    assert update.validated_data["allowed_providers"] == expected


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "-",
        "   ",
        "--gpt-4*",
        "- gpt-4",
        "gpt 4",
        "gpt-4,claude-3",
        "gpt-4\x00",
        "gpt-4\n",
        "a" * 257,
        "a*b*c*d*e*f*g*h*i*j",
    ],
)
def test_api_key_serializers_reject_malformed_access_patterns(bad_pattern):
    for field in ("allowed_models", "allowed_providers"):
        create = AgentccAPIKeyCreateSerializer(
            data={"name": "bad-pattern-key", field: [bad_pattern]}
        )
        assert not create.is_valid()
        assert field in create.errors

        update = AgentccAPIKeyUpdateSerializer(data={field: [bad_pattern]})
        assert not update.is_valid()
        assert field in update.errors
