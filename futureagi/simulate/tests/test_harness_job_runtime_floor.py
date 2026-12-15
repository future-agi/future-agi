"""A runtime too small for one world is refused at create, not at launch."""

from __future__ import annotations

import pytest

from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.harness_capacity import (
    InsufficientSandboxResourcesError,
    configured_capacity,
)


def _payload(runtime: dict) -> dict:
    return {
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        "metadata": {},
        "artifacts": {"level": "full"},
        "runtime": runtime,
    }


@pytest.fixture
def daytona_without_profiles(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.HARNESS_RESOURCE_PROFILES = []


@pytest.mark.parametrize(
    "runtime",
    [{"cpu_units": 1}, {"memory_mb": 1024}, {"memory_mb": 1996}],
)
def test_runtime_too_small_for_one_world_is_rejected_at_create(
    daytona_without_profiles, runtime
) -> None:
    serializer = HarnessJobCreateSerializer(data=_payload(runtime))
    assert not serializer.is_valid()
    assert "runtime" in serializer.errors
    assert "too small" in str(serializer.errors["runtime"])


@pytest.mark.parametrize(
    "runtime",
    [{}, {"cpu_units": 2, "memory_mb": 1997}, {"cpu_units": 4, "memory_mb": 8192}],
)
def test_runtime_that_fits_one_world_is_accepted_and_has_capacity(
    daytona_without_profiles, runtime
) -> None:
    serializer = HarnessJobCreateSerializer(data=_payload(runtime))
    assert serializer.is_valid(), serializer.errors
    assert configured_capacity(serializer.validated_data).parallelism >= 1


def test_capacity_error_for_undersized_runtime_is_distinguishable(
    daytona_without_profiles,
) -> None:
    with pytest.raises(InsufficientSandboxResourcesError):
        configured_capacity(
            {
                "runtime": {"cpu_units": 1, "memory_mb": 8192},
                "scenario_count": 1,
                "agent": {"connector": "chat"},
            }
        )
