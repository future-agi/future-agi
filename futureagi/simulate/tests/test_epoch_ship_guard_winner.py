"""Winner grading/active-run guard in refuse_outside_the_epoch and set_production."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import EvalGrading
from simulate.services.agent_fix_runs import refuse_outside_the_epoch
from simulate.services.agent_versions import set_production
from simulate.services.hosted_harness import HostedHarnessError


def _make_winner(
    organization,
    workspace,
    *,
    state: str = AgentFixRun.State.READY,
    request: dict | None = None,
) -> tuple[AgentVersion, AgentFixRun, AgentFixCandidate]:
    definition = AgentDefinition.objects.create(
        agent_name=f"agent-{uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    base_version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        description="base",
        commit_message="base",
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
        state=state,
        request=request or {},
    )
    winner_version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        description="winner",
        commit_message="winner",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=winner_version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash=f"sha256:{uuid4().hex}",
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        source={"kind": "archive", "archive_artifact_id": str(uuid4())},
        source_fingerprint="b" * 64,
        trigger=HarnessAgentVersionRuntime.Trigger.FIX,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )
    candidate = AgentFixCandidate.no_workspace_objects.create(
        fix_run=fix_run,
        attempt=1,
        agent_version=winner_version,
        patch_object_key=f"agent-fix/{fix_run.id}/candidate-1.patch",
        outcome=AgentFixCandidate.Outcome.WINNER,
    )
    return winner_version, fix_run, candidate


@pytest.mark.django_db
class TestEpochShipGuardWinner:
    def test_refuses_winner_while_epoch_is_active(self, organization, workspace):
        winner_version, _, _ = _make_winner(
            organization, workspace, state=AgentFixRun.State.RUNNING
        )

        with pytest.raises(HostedHarnessError) as refused:
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=winner_version.id,
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_still_checking"

    def test_refuses_winner_while_eval_grading_is_pending(
        self, organization, workspace
    ):
        winner_version, _, _ = _make_winner(
            organization, workspace, state=AgentFixRun.State.READY
        )

        with (
            patch(
                "simulate.services.agent_fix_runs.eval_review",
                return_value=SimpleNamespace(grading=EvalGrading.PENDING),
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=winner_version.id,
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_grading_pending"

    def test_refuses_outside_attempt_winner_when_run_not_ready(
        self, organization, workspace
    ):
        winner_version, _, _ = _make_winner(
            organization,
            workspace,
            state=AgentFixRun.State.FAILED,
            request={"outside_candidate": {"number": 1}},
        )

        with (
            patch(
                "simulate.services.agent_fix_runs.eval_review",
                return_value=SimpleNamespace(grading=EvalGrading.DONE),
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=winner_version.id,
            )

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_candidate_not_proven"

    def test_allows_proven_graded_winner(self, organization, workspace):
        winner_version, _, _ = _make_winner(
            organization, workspace, state=AgentFixRun.State.READY
        )

        with patch(
            "simulate.services.agent_fix_runs.eval_review",
            return_value=SimpleNamespace(grading=EvalGrading.DONE),
        ):
            refuse_outside_the_epoch(
                organization_id=organization.id,
                agent_version_id=winner_version.id,
            )

    def test_set_production_enforces_winner_grading_gate(
        self, organization, workspace
    ):
        winner_version, _, _ = _make_winner(
            organization, workspace, state=AgentFixRun.State.READY
        )

        with (
            patch(
                "simulate.services.agent_versions.environment_owned",
                return_value=False,
            ),
            patch(
                "simulate.services.agent_fix_runs.eval_review",
                return_value=SimpleNamespace(grading=EvalGrading.PENDING),
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            set_production(winner_version)

        assert refused.value.status_code == 409
        assert refused.value.code == "fix_grading_pending"
