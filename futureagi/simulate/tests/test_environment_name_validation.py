"""Environment names reject path separators, dot segments, and '@' on create and rename."""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status

from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkImportCreateSerializer,
    HarnessBenchmarkLockRequestSerializer,
)
from simulate.serializers.harness_environment import HarnessEnvironmentRenameSerializer
from simulate.serializers.harness_job import (
    HOSTED_AGENT_MODELS,
    HarnessJobCreateSerializer,
)
from simulate.serializers.harness_release import (
    HarnessDesignRequestSerializer,
    HarnessHostedAgentRequestSerializer,
    HarnessReleaseAgentRequestSerializer,
    HarnessReleaseCustomizeRequestSerializer,
)
from simulate.services.harness_environment import environment_name
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from simulate.tests.test_hosted_harness_parallelism import (
    _create_data_with_secret_refs,
    _secret_ref,
)
from tfc.tests.sign_in import sign_in

INVALID_NAMES = [
    "team/env",
    "/leading",
    "trailing/",
    "a/../b",
    "..",
    ".",
    "env@v1",
    "org@env/test",
    "back\\slash",
    "bad\x00name",
    "line1\nline2",
]

VALID_NAMES = [
    "Support Agent",
    "Order-v1.2",
    "Ticket writer (shared org)",
    "retail_bench_01",
]


@pytest.mark.parametrize("bad_name", INVALID_NAMES)
def test_rename_serializer_rejects_disallowed_characters(bad_name):
    serializer = HarnessEnvironmentRenameSerializer(data={"name": bad_name})
    assert not serializer.is_valid()
    assert "name" in serializer.errors


@pytest.mark.parametrize("good_name", VALID_NAMES)
def test_rename_serializer_accepts_valid_names(good_name):
    serializer = HarnessEnvironmentRenameSerializer(data={"name": good_name})
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize("bad_name", INVALID_NAMES)
def test_harness_job_create_serializer_rejects_bad_metadata_name(bad_name):
    data = _create_data_with_secret_refs({}, {"VAPI_API_KEY": _secret_ref()})
    data["metadata"] = {"name": bad_name}
    serializer = HarnessJobCreateSerializer(data=data)
    assert not serializer.is_valid()
    assert "metadata" in serializer.errors


@pytest.mark.parametrize(
    ("raw_agent_name", "expected"),
    [
        ("Support / Billing", "Support - Billing"),
        ("ops@acme", "ops-acme"),
        ("agent..v2", "agent-v2"),
        (".", "-"),
        ("back\\slash", "back-slash"),
        ("line1\nline2", "line1-line2"),
    ],
)
def test_harness_job_create_serializer_sanitizes_product_filled_agent_name(
    raw_agent_name, expected
):
    data = _create_data_with_secret_refs({}, {"VAPI_API_KEY": _secret_ref()})
    data["metadata"] = {"agent_name": raw_agent_name}
    serializer = HarnessJobCreateSerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["metadata"]["agent_name"] == expected


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("Retail · Support/Billing", "Retail · Support-Billing"),
        ("Retail · ops@acme", "Retail · ops-acme"),
        ("Retail · a..b", "Retail · a-b"),
        (".", "-"),
    ],
)
def test_adaptation_request_sanitizes_product_filled_name(raw_name, expected):
    uid = str(uuid.uuid4())
    serializer = HarnessReleaseAgentRequestSerializer(
        data={
            "suite_id": uid,
            "agent_version_id": uid,
            "name": raw_name,
            "idempotency_key": "k1",
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["name"] == expected


@pytest.mark.parametrize("bad_name", INVALID_NAMES)
def test_release_and_design_serializers_reject_bad_names(bad_name):
    uid = str(uuid.uuid4())
    serializers_to_check = [
        HarnessReleaseCustomizeRequestSerializer(
            data={
                "suite_id": uid,
                "name": bad_name,
                "change": "Adjust tone",
                "idempotency_key": "k2",
            }
        ),
        HarnessHostedAgentRequestSerializer(
            data={
                "suite_id": uid,
                "name": bad_name,
                "instructions": "Be helpful.",
                "model": HOSTED_AGENT_MODELS[0],
                "idempotency_key": "k3",
            }
        ),
        HarnessDesignRequestSerializer(
            data={
                "name": bad_name,
                "requirements": "Support orders.",
                "idempotency_key": "k4",
            }
        ),
        HarnessBenchmarkImportCreateSerializer(
            data={
                "benchmark_id": "tau-bench-retail",
                "name": bad_name,
            }
        ),
        HarnessBenchmarkLockRequestSerializer(data={"name": bad_name}),
    ]
    for serializer in serializers_to_check:
        assert not serializer.is_valid(), type(serializer).__name__
        assert "name" in serializer.errors, (
            type(serializer).__name__,
            serializer.errors,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("bad_name", ["a/b", "..", "env@v1"])
def test_rename_endpoint_returns_400_and_keeps_existing_name(user, workspace, bad_name):
    env = _job(user, workspace, SUITE)
    before = environment_name(env)
    client = sign_in(user, workspace=workspace)

    response = client.patch(
        f"/simulate/api/harness-environments/{env.id}/",
        {"name": bad_name},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    env.refresh_from_db()
    assert environment_name(env) == before


@pytest.mark.django_db
def test_rename_endpoint_accepts_valid_name(user, workspace):
    env = _job(user, workspace, SUITE)
    client = sign_in(user, workspace=workspace)

    response = client.patch(
        f"/simulate/api/harness-environments/{env.id}/",
        {"name": "Retail v1.2"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    env.refresh_from_db()
    assert environment_name(env) == "Retail v1.2"


@pytest.mark.django_db
def test_design_and_benchmark_create_endpoints_reject_bad_names(user, workspace):
    client = sign_in(user, workspace=workspace)

    design_resp = client.post(
        "/simulate/api/harness-environment-designs/",
        {
            "name": "env@v1",
            "requirements": "Support orders.",
            "idempotency_key": f"design-{uuid.uuid4()}",
        },
        format="json",
    )
    assert design_resp.status_code == status.HTTP_400_BAD_REQUEST, design_resp.content

    bench_resp = client.post(
        "/simulate/api/harness-benchmarks/imports/",
        {
            "benchmark_id": "tau-bench-retail",
            "name": "team/env",
        },
        format="json",
    )
    assert bench_resp.status_code == status.HTTP_400_BAD_REQUEST, bench_resp.content
