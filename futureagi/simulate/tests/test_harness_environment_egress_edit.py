"""Updating allowed egress domains on an existing environment via PATCH."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.services.hosted_harness_gateway import _MAX_EGRESS_DOMAINS
from simulate.tests import test_harness_environment_evals as env_evals

pytestmark = pytest.mark.django_db

environment = env_evals.environment
env_client = env_evals.env_client
ENVIRONMENTS = env_evals.ENVIRONMENTS


def _patch_env(client, job_id, workspace, body):
    return client.patch(
        f"{ENVIRONMENTS}/{job_id}/",
        body,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def test_patch_adds_and_updates_allowed_egress_domains(
    env_client, environment, workspace
):
    response = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": ["API.Acme.com", "turn.acme.com", "api.acme.com"]},
    )

    assert response.status_code == 200
    security = response.data["settings"]["security"]
    assert security["allowed_egress_domains"] == ["api.acme.com", "turn.acme.com"]
    assert security["untrusted_source"] is True
    assert security["read_only_source"] is True
    assert security["allow_privileged"] is False
    assert security["allow_host_runtime_control"] is False

    environment.refresh_from_db()
    assert environment.payload["security"]["allowed_egress_domains"] == [
        "api.acme.com",
        "turn.acme.com",
    ]

    clear_response = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": []},
    )
    assert clear_response.status_code == 200
    assert clear_response.data["settings"]["security"]["allowed_egress_domains"] == []


@pytest.mark.parametrize(
    "bad_domains",
    [
        ["localhost"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.1"],
        ["https://api.acme.com"],
        ["api.acme.com/path"],
    ],
)
def test_patch_rejects_invalid_or_private_egress_domains_without_mutating(
    env_client, environment, workspace, bad_domains
):
    seed = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": ["api.acme.com"]},
    )
    assert seed.status_code == 200

    rejected = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": bad_domains},
    )
    assert rejected.status_code == 400

    environment.refresh_from_db()
    assert environment.payload["security"]["allowed_egress_domains"] == ["api.acme.com"]


def test_patch_rejects_egress_domain_list_over_limit(
    env_client, environment, workspace
):
    too_many = [f"host{i}.example.com" for i in range(_MAX_EGRESS_DOMAINS + 1)]
    response = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": too_many},
    )
    assert response.status_code == 400


@override_settings(
    HARNESS_PROVIDER="daytona",
    ALK_HOSTED_BASE_EGRESS_DOMAINS=["gateway.futureagi.com"],
)
def test_patch_rejects_resolved_egress_over_provider_limit_without_mutating(
    env_client, environment, workspace
):
    seed = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": ["api.acme.com"]},
    )
    assert seed.status_code == 200

    # 20 distinct customer domains pass _validate_egress_domains on their own,
    # but the resolved union also includes the platform base egress domain (21 > 20 on Daytona).
    twenty_domains = [f"host{i}.example.com" for i in range(20)]
    rejected = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": twenty_domains},
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "egress_domain_limit_exceeded"

    environment.refresh_from_db()
    assert environment.payload["security"]["allowed_egress_domains"] == ["api.acme.com"]


def test_rename_preserves_existing_allowed_egress_domains(
    env_client, environment, workspace
):
    first = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"allowed_egress_domains": ["api.acme.com"]},
    )
    assert first.status_code == 200

    renamed = _patch_env(
        env_client,
        environment.id,
        workspace,
        {"name": "Renamed Env"},
    )
    assert renamed.status_code == 200
    assert renamed.data["overview"]["name"] == "Renamed Env"
    assert renamed.data["settings"]["security"]["allowed_egress_domains"] == [
        "api.acme.com"
    ]
