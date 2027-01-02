"""Unit tests for optimiser_type and configuration validation on run updates."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rest_framework.exceptions import ValidationError

from simulate.serializers.agent_prompt_optimiser import (
    AgentPromptOptimiserRunSerializer,
)


def _run_instance(
    *,
    optimiser_type: str = "random_search",
    configuration: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        optimiser_type=optimiser_type,
        configuration=(
            {"num_variations": 3} if configuration is None else configuration
        ),
    )


def test_update_rejects_missing_required_configuration_keys() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(optimiser_type="random_search"),
        partial=True,
    )
    with pytest.raises(ValidationError) as exc_info:
        serializer.validate({"configuration": {}})
    assert "configuration" in exc_info.value.detail
    assert "Missing required keys" in str(exc_info.value.detail["configuration"])


def test_update_rejects_unexpected_configuration_keys() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(optimiser_type="gepa"),
        partial=True,
    )
    with pytest.raises(ValidationError) as exc_info:
        serializer.validate({"configuration": {"max_metric_calls": 10, "bogus_key": 1}})
    assert "configuration" in exc_info.value.detail
    assert "Unexpected keys" in str(exc_info.value.detail["configuration"])


def test_update_rejects_switching_optimiser_type_without_matching_configuration() -> (
    None
):
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(
            optimiser_type="random_search",
            configuration={"num_variations": 5},
        ),
        partial=True,
    )
    with pytest.raises(ValidationError) as exc_info:
        serializer.validate({"optimiser_type": "gepa"})
    assert "configuration" in exc_info.value.detail
    assert "max_metric_calls" in str(exc_info.value.detail["configuration"])


def test_update_accepts_valid_type_and_configuration_with_optional_key() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(optimiser_type="random_search"),
        partial=True,
    )
    attrs = {
        "optimiser_type": "gepa",
        "configuration": {
            "max_metric_calls": 12,
            "task_description": "Improve clarity",
        },
    }
    assert serializer.validate(attrs) == attrs


def test_update_of_unrelated_field_preserves_existing_legacy_configuration() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(
            optimiser_type="random_search",
            configuration={"legacy_key": True},
        ),
        partial=True,
    )
    attrs = {"model": "gpt-4o"}
    assert serializer.validate(attrs) == attrs


def test_put_with_unchanged_type_and_missing_configuration_succeeds() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=SimpleNamespace(
            optimiser_type="random_search",
            configuration=None,
        ),
        partial=False,
    )
    attrs = {"optimiser_type": "random_search", "model": "gpt-4o"}
    assert serializer.validate(attrs) == attrs


@pytest.mark.parametrize(
    "attrs",
    [
        {"model": "gpt-4o"},
        {"optimiser_type": "random_search"},
        {"configuration": {"num_variations": 10**15}},
    ],
)
def test_update_rejects_unchanged_stored_settings_outside_limits(attrs: dict) -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(configuration={"num_variations": 10**15}),
        partial=True,
    )
    with pytest.raises(ValidationError) as exc_info:
        serializer.validate(attrs)
    assert "num_variations must be a whole number from 1 to 100." in str(
        exc_info.value.detail["configuration"]
    )


def test_update_rejects_unchanged_stored_settings_with_too_large_total() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(
            optimiser_type="promptwizard",
            configuration={
                "mutate_rounds": 50,
                "refine_iterations": 8,
                "beam_size": 1,
            },
        ),
        partial=True,
    )
    with pytest.raises(ValidationError) as exc_info:
        serializer.validate({"model": "gpt-4o"})
    assert "prompt candidates" in str(exc_info.value.detail["configuration"])


def test_update_replaces_stored_settings_outside_limits() -> None:
    serializer = AgentPromptOptimiserRunSerializer(
        instance=_run_instance(configuration={"num_variations": 10**15}),
        partial=True,
    )
    attrs = {"configuration": {"num_variations": 3}}
    assert serializer.validate(attrs) == attrs
