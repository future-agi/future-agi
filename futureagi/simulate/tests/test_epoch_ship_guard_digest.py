"""Content-digest matching for the Epoch candidate default-setting guard."""

from __future__ import annotations

import io
from datetime import timedelta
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
from simulate.services.harness_agent_changes import change_agent_source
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

    def test_older_version_and_base_agent_version_are_not_refused_by_digest(
        self, organization, workspace
    ):
        digest = "e" * 64
        definition, fix_run, candidate = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        # Base version shares the same tree digest as the refused candidate.
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=fix_run.base_agent_version_id
        ).update(source_fingerprint=digest)
        earlier_version = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        AgentVersion.no_workspace_objects.filter(id=earlier_version.id).update(
            created_at=candidate.created_at - timedelta(minutes=10)
        )
        later_reupload = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        AgentVersion.no_workspace_objects.filter(id=later_reupload.id).update(
            created_at=candidate.created_at + timedelta(minutes=1)
        )

        # Rolling back to the Epoch's base version or an earlier version is allowed.
        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=fix_run.base_agent_version_id,
        )
        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=earlier_version.id,
        )

        # A later re-upload with the same tree digest is still refused.
        with pytest.raises(HostedHarnessError) as refused:
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=later_reupload.id,
            )
        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"

    def test_winner_on_another_agent_does_not_exempt_refused_candidate(
        self, organization, workspace
    ):
        digest = "f" * 64
        _, _, winner_candidate = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        AgentFixCandidate.no_workspace_objects.filter(id=winner_candidate.id).update(
            outcome=AgentFixCandidate.Outcome.WINNER
        )
        other_definition, _, other_refused = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        reupload_other = _make_version(
            other_definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        AgentVersion.no_workspace_objects.filter(id=reupload_other.id).update(
            created_at=other_refused.created_at + timedelta(minutes=1)
        )

        with pytest.raises(HostedHarnessError) as refused_version:
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=reupload_other.id,
            )
        assert refused_version.value.status_code == 409
        assert refused_version.value.code == "fix_candidate_not_shippable"

        with pytest.raises(HostedHarnessError) as refused_digest:
            refuse_outside_the_epoch(
                organization_id=organization.id,
                source_fingerprint=digest,
            )
        assert refused_digest.value.status_code == 409
        assert refused_digest.value.code == "fix_candidate_not_shippable"

    def test_upload_path_scopes_digest_to_target_agent_and_environment(
        self, organization, workspace
    ):
        digest = "1" * 64
        # Agent B has a refused candidate with this tree digest.
        _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        # Agent A is a distinct agent and environment uploading the same tree.
        def_a, fix_run_a, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint="2" * 64,
        )
        new_upload_id = str(uuid4())
        with patch(
            "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
            return_value=digest,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=new_upload_id,
                agent_definition_id=def_a.id,
                environment_id=fix_run_a.environment_id,
            )

    def test_upload_path_allows_same_environment_winner_despite_other_agent_refusal(
        self, organization, workspace
    ):
        digest = "3" * 64
        # Agent B has a refused candidate with this digest in another environment.
        _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        # Agent A has a refused attempt and a WINNER with this digest in its own env.
        def_a, fix_run_a, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        winner_version = _make_version(
            def_a,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
            trigger=HarnessAgentVersionRuntime.Trigger.FIX,
        )
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run_a,
            attempt=2,
            agent_version=winner_version,
            patch_object_key=f"agent-fix/{fix_run_a.id}/candidate-2.patch",
            outcome=AgentFixCandidate.Outcome.WINNER,
        )
        new_upload_id = str(uuid4())
        with patch(
            "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
            return_value=digest,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=new_upload_id,
                agent_definition_id=def_a.id,
                environment_id=fix_run_a.environment_id,
            )

    def test_later_winner_still_exempts_same_tree_version_from_earlier_refusal(
        self, organization, workspace
    ):
        digest = "4" * 64
        definition, fix_run, refused = _make_refused_candidate(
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
        AgentVersion.no_workspace_objects.filter(id=reupload_version.id).update(
            created_at=refused.created_at + timedelta(minutes=1)
        )
        winner_version = _make_version(
            definition,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
            trigger=HarnessAgentVersionRuntime.Trigger.FIX,
        )
        winner = AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=2,
            agent_version=winner_version,
            patch_object_key=f"agent-fix/{fix_run.id}/candidate-2.patch",
            outcome=AgentFixCandidate.Outcome.WINNER,
        )
        AgentFixCandidate.no_workspace_objects.filter(id=winner.id).update(
            created_at=refused.created_at + timedelta(minutes=5)
        )

        # Even though the winner was created after reupload_version, the same-env
        # winner still exempts the tree.
        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=reupload_version.id,
        )

    def test_upload_path_refuses_same_agent_and_environment_reupload_and_scopes_env(
        self, organization, workspace
    ):
        digest = "5" * 64
        def_b, fix_run_b, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        new_upload_id = str(uuid4())
        with (
            patch(
                "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
                return_value=digest,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=new_upload_id,
                agent_definition_id=def_b.id,
                environment_id=fix_run_b.environment_id,
            )
        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"

        # Same agent definition but a different environment does not match the
        # environment-scoped digest refusal.
        with patch(
            "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
            return_value=digest,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                archive_artifact_id=new_upload_id,
                agent_definition_id=def_b.id,
                environment_id=uuid4(),
            )

    def test_change_agent_source_refuses_rezipped_refused_tree_with_scope_args(
        self, organization, workspace
    ):
        digest = "6" * 64
        def_b, fix_run_b, _ = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        environment = fix_run_b.environment
        environment.agent_version = fix_run_b.base_agent_version
        environment.save(update_fields=["agent_version"])

        rezip_id = uuid4()
        with (
            patch(
                "simulate.services.harness_versioning.versions.versioning_enabled",
                return_value=True,
            ),
            patch(
                "simulate.services.harness_versioning.assembly.certify_enabled",
                return_value=True,
            ),
            patch(
                "simulate.services.harness_versioning.archives.archive_exists",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.stored_upload_fingerprint",
                return_value=digest,
            ),
            patch(
                "simulate.services.agent_fix_runs.refuse_outside_the_epoch",
                wraps=refuse_outside_the_epoch,
            ) as guard_spy,
            pytest.raises(HostedHarnessError) as refused,
        ):
            change_agent_source(
                environment,
                archive_artifact_id=rezip_id,
                make_default=True,
            )
        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_shippable"
        guard_spy.assert_called_once_with(
            organization_id=environment.organization_id,
            archive_artifact_id=rezip_id,
            agent_definition_id=def_b.id,
            environment_id=environment.id,
        )

    def test_version_path_scopes_digest_to_target_agent_definition(
        self, organization, workspace
    ):
        digest = "7" * 64
        _, _, refused_b = _make_refused_candidate(
            organization,
            workspace,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        def_a = AgentDefinition.objects.create(
            agent_name=f"agent-{uuid4().hex[:8]}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version_a = _make_version(
            def_a,
            archive_id=str(uuid4()),
            source_fingerprint=digest,
        )
        AgentVersion.no_workspace_objects.filter(id=version_a.id).update(
            created_at=refused_b.created_at + timedelta(minutes=1)
        )

        refuse_outside_the_epoch(
            organization_id=organization.id,
            agent_version_id=version_a.id,
        )
