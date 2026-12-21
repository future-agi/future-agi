"""Unit tests for bounded-query ancestry loading in _default_lineage (#5056)."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization
from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from simulate.models.harness_versioning import HarnessAgentVersionRuntime
from simulate.services.harness_agent_versions import _default_lineage


def _make_environment(org: Organization, name: str) -> HostedHarnessJob:
    return HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        run_id=uuid.uuid4(),
        name=name,
        idempotency_key=f"idem-{uuid.uuid4()}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="summary",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
    )


def _make_agent(org: Organization, agent_name: str) -> AgentDefinition:
    return AgentDefinition.no_workspace_objects.create(
        organization=org,
        agent_name=agent_name,
        agent_type="text",
        inbound=False,
    )


def _make_version(
    org: Organization, agent: AgentDefinition, version_number: int
) -> AgentVersion:
    return AgentVersion.no_workspace_objects.create(
        organization=org,
        agent_definition=agent,
        version_number=version_number,
        description=f"v{version_number}",
        commit_message=f"v{version_number}",
    )


def _make_runtime(
    org: Organization,
    agent: AgentDefinition,
    version: AgentVersion,
    *,
    parent: HarnessAgentVersionRuntime | None = None,
    agent_payload: dict | None = None,
) -> HarnessAgentVersionRuntime:
    return HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=agent,
        agent_version=version,
        parent=parent,
        hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        agent_payload=agent_payload or {},
    )


@pytest.mark.django_db
def test_default_lineage_reads_ancestry_in_constant_queries():
    org = Organization.objects.create(name="Lineage Org")
    agent = _make_agent(org, "Shared Agent")
    env = _make_environment(org, "Shared Env")

    prev_runtime = None
    versions = []
    for idx in range(1, 9):
        version = _make_version(org, agent, idx)
        prev_runtime = _make_runtime(
            org,
            agent,
            version,
            parent=prev_runtime,
            agent_payload={
                "created_for_environment": str(env.id),
                "requested_by_environments": [str(env.id)],
            },
        )
        versions.append(version)

    env.agent_version = versions[-1]
    env.save(update_fields=["agent_version"])

    with CaptureQueriesContext(connection) as ctx:
        lineage = _default_lineage(env)

    assert lineage == {v.id for v in versions}
    # 1 query for the start row + 1 batched query for the definition's links
    # (instead of 8+ per-parent queries).
    assert len(ctx.captured_queries) <= 2


@pytest.mark.django_db
def test_default_lineage_stops_at_unrequested_other_environment_version():
    org = Organization.objects.create(name="Lineage Boundary Org")
    agent = _make_agent(org, "Boundary Agent")
    env_a = _make_environment(org, "Boundary Env")
    other_env_id = str(uuid.uuid4())

    v1 = _make_version(org, agent, 1)
    r1 = _make_runtime(
        org, agent, v1, agent_payload={"created_for_environment": other_env_id}
    )
    v2 = _make_version(org, agent, 2)
    r2 = _make_runtime(
        org,
        agent,
        v2,
        parent=r1,
        agent_payload={"created_for_environment": other_env_id},
    )
    v3 = _make_version(org, agent, 3)
    _make_runtime(
        org,
        agent,
        v3,
        parent=r2,
        agent_payload={"created_for_environment": str(env_a.id)},
    )
    env_a.agent_version = v3
    env_a.save(update_fields=["agent_version"])

    lineage = _default_lineage(env_a)
    assert lineage == {v3.id, v2.id}
    assert v1.id not in lineage
