"""Content-digest matching for the Epoch candidate default-setting guard."""

from __future__ import annotations

import io
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models import Organization
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.agent_fix_runs import refuse_outside_the_epoch
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import store_source_archive


def _make_version(
    definition: AgentDefinition,
    *,
    archive_id: str,
    source_fingerprint: str | None,
    trigger: str = HarnessAgentVersionRuntime.Trigger.UPLOAD,
) -> AgentVersion:
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=definition.organization,
        workspace=definition.workspace,
        description="agent",
        commit_message="agent",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=definition.organization,
        workspace=definition.workspace,
        hash=f"sha256:{uuid4().hex}",
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        source={"kind": "archive", "archive_artifact_id": archive_id},
        source_fingerprint=source_fingerprint,
        trigger=trigger,
    )
    return version


def _make_refused_candidate(
    organization: Organization,
    workspace,
    *,
    archive_id: str,
    source_fingerprint: str | None,
) -> tuple[AgentDefinition, AgentFixRun, AgentFixCandidate]:
    definition = AgentDefinition.objects.create(
        agent_name=f"agent-{uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    base_version = _make_version(
        definition,
        archive_id=str(uuid4()),
        source_fingerprint="0" * 64,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
    )
    environment = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"env-{uuid4().hex}",
        request_digest=f"sha256:{uuid4().hex}",
        schema_version="1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="minimal",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
    )
    fix_run = AgentFixRun.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        base_agent_version=base_version,
        state=AgentFixRun.State.NO_IMPROVEMENT,
        request={},
    )
    candidate_version = _make_version(
        definition,
        archive_id=archive_id,
        source_fingerprint=source_fingerprint,
        trigger=HarnessAgentVersionRuntime.Trigger.FIX,
    )
    candidate = AgentFixCandidate.no_workspace_objects.create(
        fix_run=fix_run,
        attempt=1,
        agent_version=candidate_version,
        patch_object_key=f"agent-fix/{fix_run.id}/candidate-1.patch",
        outcome=AgentFixCandidate.Outcome.REJECTED,
    )
    return definition, fix_run, candidate


@pytest.mark.django_db
class TestEpochShipGuardContentDigest:
    def test_refused_candidate_matched_by_tree_digest_on_reupload_version(
        self, organization, workspace
    ):
        digest = "a" * 64
        definition, _, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        reupload_version = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )

        with pytest.raises(HostedHarnessError) as refused:
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=reupload_version.id,
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"

    def test_refused_candidate_matched_by_tree_digest_on_reupload_archive_via_metadata(
        self, organization, workspace
    ):
        digest = "b" * 64
        _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        new_archive_id = str(uuid4())

        with (
            patch(
                "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
                return_value=digest,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=new_archive_id,
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"

    def test_refused_candidate_matched_by_archive_digest_without_metadata(
        self, organization, workspace, storage
    ):
        first = store_source_archive(
            organization,
            [io.BytesIO(b"print('candidate')\n")],
            ["agent.py"],
            "candidate-tree",
        )
        second = store_source_archive(
            organization,
            [io.BytesIO(b"print('candidate')\n")],
            ["agent.py"],
            "reupload-tree",
        )
        assert first["source_id"] != second["source_id"]
        assert first["source_fingerprint"] == second["source_fingerprint"]
        _make_refused_candidate(
            organization,
            workspace,
            archive_id=first["source_id"],
            source_fingerprint=first["source_fingerprint"],
        )

        with (
            patch(
                "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
                return_value=None,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=second["source_id"],
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"

    def test_different_tree_digest_is_not_refused(
        self, organization, workspace, storage
    ):
        candidate_upload = store_source_archive(
            organization,
            [io.BytesIO(b"print('candidate')\n")],
            ["agent.py"],
            "candidate-tree",
        )
        other_upload = store_source_archive(
            organization,
            [io.BytesIO(b"print('different')\n")],
            ["agent.py"],
            "different-tree",
        )
        definition, _, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=candidate_upload["source_id"],
            source_fingerprint=candidate_upload["source_fingerprint"],
        )
        other_version = _make_version(
            definition,
            archive_id=other_upload["source_id"],
            source_fingerprint=other_upload["source_fingerprint"],
        )

        refuse_outside_the_epoch(
            organization_id=organization.id,
            archive_artifact_id=other_upload["source_id"],
        )
        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=other_version.id,
        )

    def test_other_organization_same_tree_digest_is_not_matched(
        self, organization, workspace
    ):
        digest = "c" * 64
        _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        other_org = Organization.objects.create(name="Other org")

        refuse_outside_the_epoch(
            organization_id=other_org.id,
            source_fingerprint=digest,
        )

    def test_winner_with_same_tree_digest_is_allowed(self, organization, workspace):
        digest = "d" * 64
        definition, fix_run, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        winner_version = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
            trigger=HarnessAgentVersionRuntime.Trigger.FIX,
        )
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=2,
            agent_version=winner_version,
            patch_object_key=f"agent-fix/{fix_run.id}/candidate-2.patch",
            outcome=AgentFixCandidate.Outcome.WINNER,
        )
        reupload_version = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )

        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=reupload_version.id,
        )
        refuse_outside_the_epoch(
            organization_id=organization.id,
            source_fingerprint=digest,
        )
