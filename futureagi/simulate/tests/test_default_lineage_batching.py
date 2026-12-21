"""Unit tests for bounded-query ancestry loading in _default_lineage (#5056)."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization
from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from simulate.models.harness_versioning import HarnessAgentVersionRuntime
from simulate.services.harness_agent_versions import _default_lineage


@pytest.mark.django_db
def test_default_lineage_reads_ancestry_in_constant_queries():
    org = Organization.objects.create(name="Lineage Org")
    agent = AgentDefinition.objects.create(
        organization=org,
        name="Shared Agent",
        agent_type="text",
    )
    env = HostedHarnessJob.objects.create(
        organization=org,
        agent_name="Shared Agent",
        status="ready",
    )

    prev_runtime = None
    versions = []
    for idx in range(1, 9):
        version = AgentVersion.objects.create(
            organization=org,
            agent_definition=agent,
            version_number=idx,
            config={},
        )
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=org,
            agent_definition=agent,
            agent_version=version,
            parent=prev_runtime,
            source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
            agent_payload={
                "created_for_environment": str(env.id),
                "requested_by_environments": [str(env.id)],
            },
        )
        versions.append(version)
        prev_runtime = runtime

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
    agent = AgentDefinition.objects.create(
        organization=org,
        name="Boundary Agent",
        agent_type="text",
    )
    env_a = HostedHarnessJob.objects.create(
        organization=org,
        agent_name="Boundary Agent",
        status="ready",
    )
    other_env_id = str(uuid.uuid4())

    v1 = AgentVersion.objects.create(
        organization=org, agent_definition=agent, version_number=1, config={}
    )
    r1 = HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=agent,
        agent_version=v1,
        source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        agent_payload={"created_for_environment": other_env_id},
    )
    v2 = AgentVersion.objects.create(
        organization=org, agent_definition=agent, version_number=2, config={}
    )
    r2 = HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=agent,
        agent_version=v2,
        parent=r1,
        source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        agent_payload={"created_for_environment": other_env_id},
    )
    v3 = AgentVersion.objects.create(
        organization=org, agent_definition=agent, version_number=3, config={}
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=agent,
        agent_version=v3,
        parent=r2,
        source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        agent_payload={"created_for_environment": str(env_a.id)},
    )
    env_a.agent_version = v3
    env_a.save(update_fields=["agent_version"])

    lineage = _default_lineage(env_a)
    assert lineage == {v3.id, v2.id}
    assert v1.id not in lineage
