"""Service-level tests for certification reconciliation and classification.

``reconcile_case`` is the plan's "job state alone is not success" gate: a
terminal HostedHarnessJob only passes when scenario registrations, terminal
receipts, call executions, transcripts, snapshot identity and the cleanup
receipt are all present.
"""

import asyncio
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from simulate.models import (
    CallExecution,
    CertificationCampaign,
    CertificationCase,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services.certification import (
    CertificationError,
    build_case_job_payload,
    classify_job_failure,
    create_campaign,
    detect_exploratory_failures,
    detect_stable_behavior_failures,
    reconcile_case,
    request_campaign_cancel,
)
from simulate.services.certification_credentials import store_credential_set
from simulate.services.certification_runners import (
    materialize_agent as _materialized_agent,
)
from simulate.temporal.activities.certification import (
    certification_finalize_campaign,
    certification_record_case_result,
    certification_submit_case,
    certification_submit_run,
)
from simulate.temporal.types.certification import (
    CertificationCampaignInput,
    CertificationCaseInput,
    CertificationResultInput,
)

CREDENTIALS = "test-agent-credentials"
SNAPSHOT_NAME = "alk-production"
SNAPSHOT = "build-123"


@pytest.mark.django_db
def test_campaign_uses_at_most_half_the_minimum_runner_capacity(
    organization, workspace
):
    campaign, _case = _campaign(organization, workspace)
    assert campaign.max_active_cases == 2


@pytest.mark.django_db(transaction=True)
def test_new_campaign_reuses_one_previous_environment(organization, workspace):
    store_credential_set(organization, CREDENTIALS, {"VAPI_API_KEY": "vapi-test"})
    normalized = {
        "version": 2,
        "suite_key": "test_agents_v2",
        "lanes": ["voice_providers"],
        "defaults": {"compatibility_case_count": 1},
        "env_presets": {},
        "authorization": {},
        "cases": [
            {
                "case_key": "agent__primary",
                "lane": "voice_providers",
                "name": "Agent",
                "enabled": True,
                "tiers": ["quick", "full"],
                "runner": "hosted_job",
                "verify": "simulate",
                "expect": {"outcome": "completed"},
                "scenario_count": 2,
                "source": {"kind": "provider"},
                "agent": {
                    "connector": "vapi",
                    "mode": "connect_only",
                    "config": {"assistant_id": "agent-123"},
                    "credentials": [CREDENTIALS],
                },
                "simulate": {"run_test_id": "l2_audio_room_speak_l2"},
                "authorization": {
                    "approved_at": "2026-10-01T00:00:00Z",
                    "approved_by": "original-reviewer",
                    "target_ownership": "futureagi",
                },
            }
        ],
    }
    with (
        patch(
            "simulate.services.certification.validated_suite",
            return_value=normalized,
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        previous, _created = create_campaign(
            organization,
            workspace,
            deployment_id="deployment-1",
            deployment_identity={},
            suite_key="test_agents_v1",
        )
        previous_case = previous.cases.get()
        environment = _job(organization, workspace)
        previous_case.hosted_harness_job = environment
        previous_case.state = CertificationCase.State.COMPLETED
        previous_case.save(update_fields=["hosted_harness_job", "state"])
        previous.state = CertificationCampaign.State.COMPLETED
        previous.finished_at = timezone.now()
        previous.save(update_fields=["state", "finished_at"])
        previous.refresh_from_db()
        assert previous.normalized_suite["defaults"]["certification_tier"] == "full"
        assert (
            CertificationCase.no_workspace_objects.filter(
                campaign=previous,
                state=CertificationCase.State.COMPLETED,
                hosted_harness_job__state=HostedHarnessJob.State.COMPLETED,
            ).count()
            == 1
        )
        normalized["cases"][0]["authorization"]["approved_by"] = "renewed-reviewer"

        current, _created = create_campaign(
            organization,
            workspace,
            deployment_id="deployment-2",
            deployment_identity={},
            suite_key="test_agents_v1",
        )
        CertificationCampaign.no_workspace_objects.filter(id=current.id).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )
        quick, _created = create_campaign(
            organization,
            workspace,
            deployment_id="deployment-3",
            deployment_identity={},
            suite_key="test_agents_v1",
            tier="quick",
        )
        CertificationCampaign.no_workspace_objects.filter(id=quick.id).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )
        normalized["cases"][0]["source"] = {
            "kind": "remote",
            "endpoint": "https://replacement-agent.example.test",
        }
        changed_target, _created = create_campaign(
            organization,
            workspace,
            deployment_id="deployment-4",
            deployment_identity={},
            suite_key="test_agents_v1",
        )

    assert current.cases_total == 2, list(
        current.cases.values_list("case_key", flat=True)
    )
    compatibility = current.cases.get(case_key="agent__primary__previous_environment")
    assert current.cases_total == 2
    assert compatibility.hosted_harness_job_id == environment.id
    assert compatibility.spec["reuse_environment"] is True
    assert compatibility.spec["scenario_count"] == 1
    assert compatibility.spec["authorization"]["approved_by"] == "renewed-reviewer"
    assert quick.cases_total == 1
    assert changed_target.cases_total == 1


def _chat_spec(credentials=CREDENTIALS):
    return {
        "case_key": "invalid-chat-direction",
        "agent": {
            "connector": "retell_chat",
            "credentials": [credentials],
            "call_direction": "inbound",
            "config": {},
        },
    }


@pytest.mark.django_db
def test_materialized_agent_uses_the_shared_agent_contract(organization):
    store_credential_set(organization, CREDENTIALS, {"RETELL_API_KEY": "retell"})
    with pytest.raises(CertificationError, match="invalid agent configuration"):
        _materialized_agent(_chat_spec(), organization)


@pytest.mark.django_db
def test_unknown_credential_set_is_refused_before_launch(organization):
    with pytest.raises(CertificationError) as raised:
        _materialized_agent(_chat_spec("no-such-set"), organization)
    assert raised.value.code == "credential_set_missing"
    assert raised.value.status_code == 422


@pytest.mark.django_db
@override_settings(HARNESS_SOURCE_SUBFOLDER_ENABLED=True)
def test_case_payload_materializes_frozen_agent_config(organization):
    store_credential_set(
        organization,
        CREDENTIALS,
        {"VAPI_API_KEY": "vapi-test", "GOOGLE_CLOUD_PROJECT": "cert-test"},
    )
    case = SimpleNamespace(
        case_key="agent_one__primary",
        spec={
            "case_key": "agent_one__primary",
            "source": {
                "kind": "github",
                "repository": "https://github.com/future-agi/agent-one",
                "commit_sha": "a" * 40,
                "subfolder": "agents/agent-one",
            },
            "agent": {
                "connector": "vapi",
                "credentials": [CREDENTIALS],
                "mode": "connect_only",
                "call_direction": "inbound",
                "config": {"assistant_id": "agent-123"},
            },
            "simulate": {"run_test_id": "l2_audio_room_speak_l2"},
            "scenario_count": 2,
            "seed": 1,
            "authorization": {"target_ownership": "futureagi"},
        },
    )
    campaign = SimpleNamespace(
        id=uuid.uuid4(),
        suite_key="test",
        suite_digest="sha256:" + "0" * 64,
        deployment_id="deployment",
        normalized_suite={"defaults": {}},
        organization=organization,
    )

    payload = build_case_job_payload(case, campaign)
    assert payload["agent"]["mode"] == "connect_only"
    assert payload["agent"]["call_direction"] == "inbound"
    assert payload["agent"]["config"] == {"assistant_id": "agent-123"}
    assert payload["source"]["subfolder"] == "agents/agent-one"
    refs = payload["agent"]["secret_refs"]
    assert sorted(refs) == ["GOOGLE_CLOUD_PROJECT", "VAPI_API_KEY"]
    for alias, ref in refs.items():
        assert ref["manager"] == "platform-vault"
        assert ref["key"] != alias
    assert "vapi-test" not in json.dumps(payload)
    certification = payload["metadata"]["certification"]
    assert certification["production_call_authorization"] == {
        "target_ownership": "futureagi"
    }
    assert "authorization" not in certification


def _campaign(organization, workspace):
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-1",
        deployment_identity={
            "alk_snapshot": {"name": SNAPSHOT_NAME, "digest": SNAPSHOT}
        },
        suite_key="test_agents_v2",
        tier="full",
        suite_digest="sha256:" + "0" * 64,
        normalized_suite={
            "cases": [],
            "suite_key": "test_agents_v2",
            "version": 2,
            "defaults": {},
        },
        idempotency_key=f"certification:dep-1:{uuid.uuid4()}",
        cases_total=1,
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="agent_one__primary",
        sequence=0,
        idempotency_key=f"cert:case:{uuid.uuid4()}",
        spec={
            "case_key": "agent_one__primary",
            "verify": "simulate",
            "scenario_count": 2,
            "simulate": {
                "run_test_id": "l1_chat_top_voice",
                "scenario_count": 2,
            },
            "agent": {"connector": "auto"},
            "authorization": {"target_ownership": "futureagi"},
        },
    )
    return campaign, case


def _job(organization, workspace, state=HostedHarnessJob.State.COMPLETED):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"job-{uuid.uuid4()}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1.4",
        payload={},
        state=state,
        seed=1,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        current_attempt_number=1,
    )


@pytest.mark.django_db(transaction=True)
def test_only_one_campaign_per_organization_can_be_active(organization, workspace):
    campaign, _case = _campaign(organization, workspace)
    values = {
        "organization": organization,
        "workspace": workspace,
        "deployment_id": "dep-2",
        "suite_key": "test_agents_v2",
        "tier": "full",
        "suite_digest": "sha256:" + "1" * 64,
        "idempotency_key": f"certification:dep-2:{uuid.uuid4()}",
    }

    with pytest.raises(IntegrityError), transaction.atomic():
        CertificationCampaign.no_workspace_objects.create(**values)

    campaign.state = CertificationCampaign.State.COMPLETED
    campaign.save(update_fields=["state", "updated_at"])
    assert CertificationCampaign.no_workspace_objects.create(**values).id


def _complete_evidence(job, organization, workspace):
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
        terminal_stage="completed",
        terminal_event_received=True,
        manifest_acked=True,
        snapshot_name=SNAPSHOT_NAME,
        snapshot_digest=SNAPSHOT,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="rt",
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        organization=organization,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_calls=2,
        completed_calls=2,
        failed_calls=0,
    )
    scenario_row = Scenarios.objects.create(
        name="s",
        source="test",
        organization=organization,
        workspace=workspace,
    )
    manifest_entries = []
    execution_manifest = []
    for i in range(2):
        hs = HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key=f"k{i}",
            number=i + 1,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario_row,
            simulation_call_type="text",
            status="completed",
        )
        ex = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=hs,
            execution_key=f"e{i}",
            trial_index=0,
            call_execution=call,
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=hs,
            execution=ex,
            attempt_number=1,
            digest=f"sha256:{'1' * 64}",
            status="passed",
            body={
                "call": {
                    "transcript_artifact": "sha256:" + f"{i}" * 64,
                    "recording_artifacts": [],
                }
            },
        )
        HostedHarnessArtifact.no_workspace_objects.create(
            job=job,
            sha256=f"{i}" * 64,
            kind="transcript",
            size=1,
            content_type="application/json",
            object_key=f"k/{i}",
            scenario_key=f"e{i}",
        )
        manifest_entries.append(
            {
                "artifact_id": "sha256:" + f"{i}" * 64,
                "kind": "transcript",
                "size": 1,
                "scenario_key": f"e{i}",
            }
        )
        execution_manifest.append(
            {
                "execution_key": f"e{i}",
                "scenario_key": f"k{i}",
                "trial_index": 1,
            }
        )
    certification = {
        "campaign_id": "campaign-1",
        "case_key": "agent_one__primary",
        "suite_digest": "sha256:" + "0" * 64,
    }
    job.payload = {
        "metadata": {
            "certification": certification,
            "execution_manifest": execution_manifest,
        }
    }
    job.save(update_fields=["payload", "updated_at"])
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"terminal-{attempt.id}",
        attempt=attempt,
        sequence=1,
        stage="completed",
        event_type="terminal",
        payload={"stage": "completed", "certification": certification},
        digest="sha256:" + "8" * 64,
        emitted_at=timezone.now(),
        accepted=True,
    )
    HostedHarnessManifest.no_workspace_objects.create(
        attempt=attempt,
        digest="sha256:" + "9" * 64,
        complete=True,
        body={"entries": manifest_entries},
    )
    return attempt


@pytest.mark.django_db(transaction=True)
def test_reconcile_passes_only_with_complete_evidence(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])

    attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="p",
        verified_absent=True,
    )

    result = reconcile_case(case)
    assert result["ok"], result["missing"]
    assert result["failure_class"] is None


@pytest.mark.django_db(transaction=True)
def test_terminal_certification_provenance_must_match_submitted_job(
    organization, workspace
):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    event = attempt.events.get(event_type="terminal")
    event.payload["certification"]["case_key"] = "another_case"
    event.save(update_fields=["payload", "updated_at"])
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )

    result = reconcile_case(case)

    assert result["ok"] is False
    assert "terminal_provenance" in result["missing"]


@pytest.mark.django_db(transaction=True)
def test_failed_grade_keeps_complete_receipt_evidence(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt=attempt, scenario__scenario_key="k0"
    ).update(status="failed")
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )

    result = reconcile_case(case)

    assert result["ok"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("receipt_status", ("errored", "skipped"))
def test_incomplete_receipt_status_blocks_certification(
    organization, workspace, receipt_status
):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt=attempt, scenario__scenario_key="k0"
    ).update(status=receipt_status)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )

    result = reconcile_case(case)

    assert "scenario:k0:receipt" in result["missing"]


@pytest.mark.django_db(transaction=True)
def test_terminal_job_still_fails_without_evidence(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)  # completed state, zero evidence
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])

    result = reconcile_case(case)
    assert not result["ok"]
    for name in (
        "current_attempt",
        "terminal_event",
        "manifest",
        "cleanup_receipt",
        "snapshot_identity",
    ):
        assert name in result["missing"], name
    assert result["failure_class"] == "cleanup"


@pytest.mark.django_db(transaction=True)
def test_unverified_cleanup_classifies_cleanup(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt,
        provider_ref="p",
        verified_absent=False,
    )
    result = reconcile_case(case)
    assert not result["ok"]
    assert result["failure_class"] == "cleanup"


@pytest.mark.django_db(transaction=True)
def test_forced_cancel_requires_cleanup_but_not_guest_artifacts(
    organization, workspace
):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace, state=HostedHarnessJob.State.CANCELED)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.CANCELED,
        terminal_stage="canceled",
        snapshot_name=SNAPSHOT_NAME,
        snapshot_digest=SNAPSHOT,
    )
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="forced", verified_absent=True
    )

    result = reconcile_case(case, expected_terminal="canceled")

    assert result["ok"] is True
    assert "terminal_event" not in result["checks"]
    assert "manifest" not in result["checks"]


@pytest.mark.django_db(transaction=True)
def test_queued_cancel_with_no_attempt_reconciles_cleanly(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace, state=HostedHarnessJob.State.CANCELED)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])

    result = reconcile_case(case, expected_terminal="canceled")

    assert result["ok"] is True
    assert result["missing"] == []
    assert result["failure_class"] is None
    assert "current_attempt" not in result["checks"]
    assert "cleanup_receipt" not in result["checks"]


@pytest.mark.django_db(transaction=True)
def test_stale_attempt_evidence_cannot_satisfy_current_attempt(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    old_attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=old_attempt, provider_ref="old", verified_absent=True
    )
    job.current_attempt_number = 2
    job.save(update_fields=["current_attempt_number"])
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash="2" * 64,
        fence_hash="3" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
        terminal_stage="completed",
        terminal_event_received=True,
        snapshot_name=SNAPSHOT_NAME,
        snapshot_digest=SNAPSHOT,
    )

    result = reconcile_case(case)
    assert not result["ok"]
    assert "manifest" in result["missing"]
    assert any(name.endswith(":receipt") for name in result["missing"])


@pytest.mark.django_db(transaction=True)
def test_cross_scenario_artifact_cannot_satisfy_interaction(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )
    HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, scenario_key="e0"
    ).update(scenario_key="e1")

    result = reconcile_case(case)
    assert "scenario:k0:transcript" in result["missing"]


@pytest.mark.django_db(transaction=True)
def test_sibling_run_execution_cannot_satisfy_current_manifest(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    current = _job(organization, workspace)
    case.run_job = current
    case.save(update_fields=["run_job"])
    attempt = _complete_evidence(current, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )

    # Remove legacy payload manifest and drop current's k0 execution row; create
    # a matching HostedHarnessExecution row on a sibling job instead.
    sibling = _job(organization, workspace)
    existing = HostedHarnessExecution.no_workspace_objects.get(
        job=current, execution_key="e0"
    )
    sibling_call = CallExecution.objects.create(
        test_execution=existing.call_execution.test_execution,
        scenario=existing.call_execution.scenario,
        simulation_call_type="text",
        status="completed",
    )
    HostedHarnessExecution.no_workspace_objects.create(
        job=sibling,
        source_scenario=existing.source_scenario,
        execution_key="sibling-e0",
        trial_index=1,
        call_execution=sibling_call,
    )
    existing.delete()
    payload = dict(current.payload)
    metadata = dict(payload["metadata"])
    metadata.pop("execution_manifest", None)
    payload["metadata"] = metadata
    current.payload = payload
    current.save(update_fields=["payload", "updated_at"])

    result = reconcile_case(case)

    assert not result["ok"]
    assert "execution_manifest" in result["missing"]


@pytest.mark.django_db(transaction=True)
def test_submit_run_reuses_one_authored_scenario_once(
    organization, workspace, monkeypatch
):
    _campaign_row, case = _campaign(organization, workspace)
    case.spec = {
        **case.spec,
        "reuse_environment": True,
        "scenario_count": 1,
        "simulate": {"run_test_id": "l1_chat_top_voice", "scenario_count": 1},
    }
    environment = _job(organization, workspace)
    case.hosted_harness_job = environment
    case.save(update_fields=["hosted_harness_job", "spec"])
    for index, key in enumerate(("authored-a", "authored-b"), start=1):
        HostedHarnessScenario.no_workspace_objects.create(
            job=environment, scenario_key=key, number=index
        )
    run = _job(organization, workspace, state=HostedHarnessJob.State.QUEUED)
    run.payload = {
        "retry": {
            "max_infrastructure_attempts": 1,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 1,
        }
    }
    run.save(update_fields=["payload", "updated_at"])
    selected = []
    scheduled = []

    def create_selected(
        environment_arg,
        *,
        scenario_keys,
        trials,
        idempotency_key,
        seed,
        extra_metadata,
    ):
        selected.append(
            (
                environment_arg.id,
                scenario_keys,
                trials,
                idempotency_key,
                seed,
                extra_metadata,
            )
        )
        return run, True

    monkeypatch.setattr(
        "simulate.services.hosted_harness.create_selected_harness_run",
        create_selected,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda job_id, *_args, **_kwargs: scheduled.append(job_id),
    )

    value = CertificationCaseInput(case_id=str(case.id))
    asyncio.run(certification_submit_run(value))
    asyncio.run(certification_submit_run(value))

    case.refresh_from_db()
    assert case.run_job_id == run.id
    assert selected == [
        (
            environment.id,
            ["authored-a"],
            1,
            f"{case.idempotency_key}:run",
            None,
            {
                "certification": {
                    "campaign_id": str(_campaign_row.id),
                    "case_key": case.case_key,
                    "suite_key": _campaign_row.suite_key,
                    "suite_digest": _campaign_row.suite_digest,
                    "deployment_id": _campaign_row.deployment_id,
                    "run_test_id": case.spec["simulate"]["run_test_id"],
                    "production_call_authorization": case.spec["authorization"],
                }
            },
        )
    ]
    assert scheduled == [str(run.id), str(run.id)]


@pytest.mark.django_db(transaction=True)
def test_submit_run_marks_child_failed_after_scheduler_retries(
    organization, workspace, monkeypatch
):
    _campaign_row, case = _campaign(organization, workspace)
    environment = _job(organization, workspace)
    run = _job(organization, workspace, state=HostedHarnessJob.State.QUEUED)
    run_test = RunTest.no_workspace_objects.create(
        name="scheduler failure",
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        organization=organization,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
    )
    run.payload = {
        "retry": {
            "max_infrastructure_attempts": 1,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 1,
        }
    }
    run.test_execution = execution
    run.save(update_fields=["payload", "test_execution", "updated_at"])
    case.hosted_harness_job = environment
    case.run_job = run
    case.save(update_fields=["hosted_harness_job", "run_job"])

    def fail_schedule(*_args, **_kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        fail_schedule,
    )
    monkeypatch.setattr(
        "simulate.temporal.activities.certification.activity.info",
        lambda: SimpleNamespace(attempt=3),
    )

    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(certification_submit_run(CertificationCaseInput(str(case.id))))

    run.refresh_from_db()
    execution.refresh_from_db()
    assert run.state == HostedHarnessJob.State.FAILED
    assert run.failure["code"] == "scheduler_unavailable"
    assert execution.status == TestExecution.ExecutionStatus.FAILED
    assert execution.completed_at is not None
    assert execution.error_reason == "Selected harness Run could not be scheduled"


@pytest.mark.django_db(transaction=True)
def test_terminal_case_transition_is_replay_safe(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    value = CertificationResultInput(
        case_id=str(case.id),
        outcome="failed",
        failure_class="evidence",
        failure_detail={"reason": "test"},
    )
    asyncio.run(certification_record_case_result(value))
    asyncio.run(certification_record_case_result(value))

    campaign.refresh_from_db()
    case.refresh_from_db()
    assert case.state == CertificationCase.State.FAILED
    assert campaign.cases_failed == 1
    assert campaign.notifications.count() == 1


@pytest.mark.django_db(transaction=True)
def test_finalizer_turns_incomplete_case_into_explicit_failure(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    result = asyncio.run(
        certification_finalize_campaign(
            CertificationCampaignInput(campaign_id=str(campaign.id))
        )
    )

    campaign.refresh_from_db()
    case.refresh_from_db()
    assert result.state == CertificationCampaign.State.FAILED
    assert campaign.state == CertificationCampaign.State.FAILED
    assert case.state == CertificationCase.State.FAILED
    assert case.failure_detail["reason"] == "orchestration_incomplete_at_finalize"
    assert case.failure_detail["previous_state"] == CertificationCase.State.PENDING


@pytest.mark.django_db(transaction=True)
def test_finalizer_reports_duration_and_harness_cost(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    campaign.started_at = timezone.now() - timedelta(seconds=90)
    campaign.tier = "quick"
    campaign.normalized_suite = {
        **campaign.normalized_suite,
        "defaults": {
            "certification_tier": "quick",
            "expected_duration_seconds": {"quick": 1800},
        },
    }
    campaign.save(update_fields=["started_at", "tier", "normalized_suite"])
    environment = _job(organization, workspace)
    run = _job(organization, workspace)
    for job, cost in ((environment, 1.25), (run, 0.75)):
        job.payload = {
            "metadata": {"harness_spend": {"total_usd": cost, "unpriced_turns": 0}}
        }
        job.save(update_fields=["payload", "updated_at"])
    case.hosted_harness_job = environment
    case.run_job = run
    case.state = CertificationCase.State.COMPLETED
    case.save(update_fields=["hosted_harness_job", "run_job", "state"])

    asyncio.run(
        certification_finalize_campaign(
            CertificationCampaignInput(campaign_id=str(campaign.id))
        )
    )

    campaign.refresh_from_db()
    assert campaign.result["tier"] == "quick"
    assert campaign.result["expected_duration_seconds"] == 1800
    assert campaign.result["duration_seconds"] >= 90
    assert campaign.result["cost_usd"] == 2.0
    assert campaign.result["unpriced_turns"] == 0


@pytest.mark.django_db(transaction=True)
def test_failed_terminal_receipts_are_stable_behavior_failures(
    organization,
    workspace,
):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.spec["simulate"] = {
        **(case.spec.get("simulate") or {}),
        "stable_assertions": ["tone"],
    }
    case.save(update_fields=["hosted_harness_job", "spec"])
    attempt = _complete_evidence(job, organization, workspace)
    hs = HostedHarnessScenario.no_workspace_objects.filter(job=job).first()
    HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=hs,
        attempt_number=1,
        digest="sha256:" + "2" * 64,
        status="failed",
        body={
            "evaluations": [],
            "sub_goals": [{"name": "tone", "held": False, "reason": "tone changed"}],
        },
    )
    failures = detect_stable_behavior_failures(case)
    assert len(failures) == 1
    assert failures[0]["evaluation"] == "tone"
    assert failures[0]["status"] == "failed"


@pytest.mark.django_db(transaction=True)
def test_unreviewed_grade_failure_is_alert_only(organization, workspace):
    campaign, case = _campaign(organization, workspace)
    job = _job(organization, workspace)
    case.hosted_harness_job = job
    case.save(update_fields=["hosted_harness_job"])
    attempt = _complete_evidence(job, organization, workspace)
    receipt = HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt=attempt
    ).first()
    receipt.status = "failed"
    receipt.body = {
        **receipt.body,
        "evaluations": [],
        "sub_goals": [{"name": "tone", "held": False, "reason": "tone changed"}],
    }
    receipt.save(update_fields=["status", "body"])

    assert detect_stable_behavior_failures(case) == []
    assert detect_exploratory_failures(case) == [
        {
            "receipt_id": str(receipt.id),
            "evaluation": "tone",
            "status": "failed",
        }
    ]

    asyncio.run(
        certification_record_case_result(
            CertificationResultInput(case_id=str(case.id), outcome="completed")
        )
    )
    notification = campaign.notifications.get()
    assert notification.event_kind == "exploratory_evaluation_failure"
    assert notification.payload["exploratory"] is True


@pytest.mark.django_db(transaction=True)
def test_cancel_does_not_overwrite_campaign_that_finished_concurrently(
    organization, workspace, monkeypatch
):
    campaign, _case = _campaign(organization, workspace)
    stale = CertificationCampaign.no_workspace_objects.get(id=campaign.id)
    finished_at = timezone.now()
    CertificationCampaign.no_workspace_objects.filter(id=campaign.id).update(
        state=CertificationCampaign.State.COMPLETED,
        finished_at=finished_at,
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_certification_workflow",
        lambda _campaign_id: pytest.fail("finished campaign must not be restarted"),
    )
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_certification_workflow",
        lambda _campaign_id: pytest.fail("finished campaign must not be signaled"),
    )

    with pytest.raises(CertificationError) as exc:
        request_campaign_cancel(stale)

    assert exc.value.status_code == 409
    assert exc.value.code == "campaign_already_terminal"
    campaign.refresh_from_db()
    assert campaign.state == CertificationCampaign.State.COMPLETED
    assert campaign.finished_at == finished_at
    assert campaign.cancel_requested_at is None


@pytest.mark.django_db(transaction=True)
def test_submission_validation_refusal_becomes_configuration_error(
    organization, workspace, monkeypatch
):
    from simulate.services.hosted_harness import HostedHarnessError

    _campaign_row, case = _campaign(organization, workspace)
    monkeypatch.setattr(
        "simulate.services.certification_runners.hosted_job.build_case_job_payload",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider.admit_hosted_job",
        lambda *_args: (_ for _ in ()).throw(
            HostedHarnessError("invalid_target", "invalid target", status_code=422)
        ),
    )

    with pytest.raises(ApplicationError) as raised:
        asyncio.run(
            certification_submit_case(CertificationCaseInput(case_id=str(case.id)))
        )

    assert raised.value.type == "CertificationConfigurationError"
    assert raised.value.non_retryable is True


@pytest.mark.django_db(transaction=True)
def test_retryable_submission_failure_remains_retryable(
    organization, workspace, monkeypatch
):
    from simulate.services.hosted_harness import HostedHarnessError

    _campaign_row, case = _campaign(organization, workspace)
    outage = HostedHarnessError(
        "scheduler_unavailable", "temporal down", status_code=503, retryable=True
    )
    monkeypatch.setattr(
        "simulate.services.certification_runners.hosted_job.build_case_job_payload",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider.admit_hosted_job",
        lambda *_args: (_ for _ in ()).throw(outage),
    )

    with pytest.raises(HostedHarnessError) as raised:
        asyncio.run(
            certification_submit_case(CertificationCaseInput(case_id=str(case.id)))
        )

    assert raised.value is outage


@pytest.mark.django_db(transaction=True)
def test_classify_job_failure_maps_terminal_domain(organization, workspace):
    job = _job(organization, workspace, state=HostedHarnessJob.State.FAILED)
    assert classify_job_failure(job) == "target"  # no attempt -> default
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        terminal_failure={"domain": "infrastructure"},
    )
    assert classify_job_failure(job) == "environment"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("other_org_has_set", [False, True])
def test_campaign_with_an_unknown_credential_set_is_refused_before_any_row(
    organization, workspace, other_org_has_set
):
    if other_org_has_set:
        from accounts.models import Organization

        other = Organization.objects.create(name="Other Certification Org")
        store_credential_set(other, "never-stored", {"VAPI_API_KEY": "other-org-key"})
    normalized = {
        "version": 2,
        "suite_key": "test_agents_v2",
        "lanes": ["voice_providers"],
        "defaults": {},
        "env_presets": {},
        "authorization": {},
        "cases": [
            {
                "case_key": "agent__primary",
                "lane": "voice_providers",
                "name": "Agent",
                "enabled": True,
                "tiers": ["quick", "full"],
                "runner": "hosted_job",
                "verify": "simulate",
                "expect": {"outcome": "completed"},
                "scenario_count": 2,
                "source": {"kind": "provider"},
                "agent": {
                    "connector": "vapi",
                    "mode": "connect_only",
                    "config": {"assistant_id": "a"},
                    "credentials": ["never-stored"],
                },
                "simulate": {"run_test_id": "l2_audio_room_speak_l2"},
                "authorization": {
                    "approved_at": "2026-10-01T00:00:00Z",
                    "approved_by": "reviewer",
                    "target_ownership": "futureagi",
                },
            }
        ],
    }
    with (
        patch(
            "simulate.services.certification.validated_suite",
            return_value=normalized,
        ),
        patch("simulate.temporal.client.start_certification_workflow") as start,
        pytest.raises(CertificationError) as raised,
    ):
        create_campaign(
            organization,
            workspace,
            deployment_id="deployment-1",
            deployment_identity={},
            suite_key="test_agents_v1",
        )

    assert raised.value.code == "credential_set_missing"
    assert not CertificationCampaign.no_workspace_objects.filter(
        organization=organization
    ).exists()
    start.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_environment_parked_for_design_review_fails_as_configuration(
    organization, workspace, monkeypatch
):
    _campaign_row, case = _campaign(organization, workspace)
    parked = _job(organization, workspace, state=HostedHarnessJob.State.RECEIVED)
    monkeypatch.setattr(
        "simulate.services.certification_runners.hosted_job.build_case_job_payload",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider.admit_hosted_job",
        lambda *_args: (parked, True),
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *_args, **_kwargs: pytest.fail("a parked job must not start"),
    )

    with pytest.raises(ApplicationError) as raised:
        asyncio.run(
            certification_submit_case(CertificationCaseInput(case_id=str(case.id)))
        )

    assert raised.value.type == "CertificationConfigurationError"
    assert "design review" in str(raised.value)
    case.refresh_from_db()
    # Linked, so the parked job can be found; never started.
    assert case.hosted_harness_job_id == parked.id


@pytest.mark.django_db(transaction=True)
def test_submit_retry_starts_the_saved_job_once_and_never_restarts_it(
    organization, workspace, monkeypatch
):
    _campaign_row, case = _campaign(organization, workspace)
    environment = _job(organization, workspace, state=HostedHarnessJob.State.QUEUED)
    environment.payload = {
        "retry": {
            "max_infrastructure_attempts": 1,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 1,
        }
    }
    environment.save(update_fields=["payload", "updated_at"])
    case.hosted_harness_job = environment
    case.save(update_fields=["hosted_harness_job"])
    calls = []

    def start(job_id, *_args, allow_completed_replay):
        calls.append((job_id, allow_completed_replay))
        if len(calls) > 1:
            raise WorkflowAlreadyStartedError(f"hosted-harness-{job_id}", "Gateway")

    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow", start
    )

    value = CertificationCaseInput(case_id=str(case.id))
    first = asyncio.run(certification_submit_case(value))
    second = asyncio.run(certification_submit_case(value))

    assert first.hosted_harness_job_id == second.hosted_harness_job_id
    assert calls == [(str(environment.id), False), (str(environment.id), False)]


@pytest.mark.django_db(transaction=True)
@override_settings(HARNESS_SOURCE_SUBFOLDER_ENABLED=True)
def test_case_submits_through_the_real_admission_path(
    organization, workspace, monkeypatch
):
    store_credential_set(organization, CREDENTIALS, {"VAPI_API_KEY": "vapi-test"})
    campaign, case = _campaign(organization, workspace)
    case.spec = {
        **case.spec,
        "source": {
            "kind": "github",
            "repository": "https://github.com/future-agi/agent-one",
            "commit_sha": "a" * 40,
        },
        "agent": {
            "connector": "vapi",
            "credentials": [CREDENTIALS],
            "mode": "connect_only",
            "call_direction": "inbound",
            "config": {"assistant_id": "agent-123"},
        },
        "simulate": {"run_test_id": "l2_audio_room_speak_l2"},
        "scenario_count": 2,
        "seed": 1,
    }
    case.save(update_fields=["spec"])
    started = []
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda job_id, *_args, **_kwargs: started.append(job_id),
    )

    def checkout(_repository, _ref, path, _token):
        # Admission archives the agent's source; no network in tests.
        path.mkdir(parents=True)
        (path / "agent.py").write_text("print('agent')", encoding="utf-8")

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.github_checkout", checkout
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="a" * 40 + "\n"),
    )

    output = asyncio.run(
        certification_submit_case(CertificationCaseInput(case_id=str(case.id)))
    )

    case.refresh_from_db()
    job = case.hosted_harness_job
    assert str(job.id) == output.hosted_harness_job_id
    assert started == [str(job.id)]
    assert sorted(job.payload["agent"]["secret_refs"]) == ["VAPI_API_KEY"]
    assert "vapi-test" not in json.dumps(job.payload)


_VERTEX_ADC = json.dumps(
    {
        "type": "service_account",
        "project_id": "cert-vertex-proj",
        "client_email": "cert@cert-vertex-proj.iam.gserviceaccount.com",
        "private_key": "test-not-a-real-key-material",
    },
    separators=(",", ":"),
)


def _submit_vertex_environment_case(organization, workspace, monkeypatch):
    from simulate.services.certification_credentials import GOOGLE_ADC_ALIAS

    store_credential_set(
        organization,
        CREDENTIALS,
        {
            GOOGLE_ADC_ALIAS: _VERTEX_ADC,
            "GOOGLE_CLOUD_PROJECT": "cert-vertex-proj",
            "LIVEKIT_URL": "wss://lk-cert.example.test",
            "LIVEKIT_API_KEY": "lk-cert-key-value",
            "LIVEKIT_API_SECRET": "lk-cert-secret-value",
        },
    )
    campaign, case = _campaign(organization, workspace)
    case.spec = {
        **case.spec,
        "source": {
            "kind": "github",
            "repository": "https://github.com/future-agi/ride-voice-agent",
            "commit_sha": "a" * 40,
        },
        "agent": {
            "connector": "livekit",
            "credentials": [CREDENTIALS],
            "call_direction": "outbound",
            "config": {},
        },
        "simulate": {"run_test_id": "l2_audio_room_speak_l2"},
        "scenario_count": 2,
        "seed": 412784901,
    }
    case.save(update_fields=["spec"])
    started = []
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda job_id, *_args, **_kwargs: started.append(job_id),
    )

    def checkout(_repository, _ref, path, _token):
        path.mkdir(parents=True)
        (path / "agent.py").write_text("print('agent')", encoding="utf-8")

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.github_checkout", checkout
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="a" * 40 + "\n"),
    )
    monkeypatch.setattr(
        "simulate.services.harness_agent_changes.validate_github_source",
        lambda *_a, **_k: 12345,
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._validate_github_installation",
        lambda *_a, **_k: None,
    )
    from simulate.services.harness_agent_versions import CreationCheck

    monkeypatch.setattr(
        "simulate.services.harness_agent_versions.check_creation_credentials",
        lambda *_a, **_k: CreationCheck(report={}, required_variable_names=None),
    )
    monkeypatch.setattr(
        "simulate.services.code_archives.store_commit_archive",
        lambda *_a, **_k: None,
    )

    asyncio.run(certification_submit_case(CertificationCaseInput(case_id=str(case.id))))
    case.refresh_from_db()
    return campaign, case, started


@pytest.mark.django_db(transaction=True)
@override_settings(
    HARNESS_SOURCE_SUBFOLDER_ENABLED=True,
    HARNESS_VERSIONING_ENABLED=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.example.test",
)
def test_environment_version_holds_the_credential_set(
    organization, workspace, monkeypatch
):
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.certification_credentials import GOOGLE_ADC_ALIAS
    from simulate.services.harness_agent_versions import credential_set

    _campaign_row, case, _started = _submit_vertex_environment_case(
        organization, workspace, monkeypatch
    )
    job = case.hosted_harness_job
    assert job is not None
    assert job.agent_version_id is not None

    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=job.agent_version_id
    )
    decoded = credential_set(runtime)
    assert decoded.files[GOOGLE_ADC_ALIAS].content == _VERTEX_ADC.encode()
    assert decoded.env["GOOGLE_CLOUD_PROJECT"] == "cert-vertex-proj"

    raw_blob = runtime.credential_blob
    assert raw_blob
    for sentinel in (
        "cert-vertex-proj",
        "lk-cert-key-value",
        "test-not-a-real-key-material",
    ):
        assert sentinel not in raw_blob
        assert sentinel not in json.dumps(job.payload)


@pytest.mark.django_db(transaction=True)
@override_settings(
    HARNESS_SOURCE_SUBFOLDER_ENABLED=True,
    HARNESS_VERSIONING_ENABLED=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.example.test",
    HARNESS_MAX_ARTIFACT_BYTES=10_737_418_240,
)
def test_child_run_inherits_the_environment_version_credentials(
    organization, workspace, monkeypatch
):
    from simulate.models import HostedHarnessSecret
    from simulate.services.certification_credentials import GOOGLE_ADC_ALIAS
    from simulate.services.hosted_harness import provision_scenarios, register_attempt
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    _campaign_row, case, _started = _submit_vertex_environment_case(
        organization, workspace, monkeypatch
    )
    environment = case.hosted_harness_job
    assert environment is not None

    # Prove child run resolution reads from HarnessAgentVersionRuntime.credential_blob,
    # not from the original CertificationCredentialSet vault rows.
    HostedHarnessSecret.no_workspace_objects.filter(organization=organization).delete()

    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Ride Booking suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": f"authored-ride-{i}",
                    "name": f"Rider {i}",
                    "role": "customer",
                    "situation": f"Book ride {i}",
                    "outcome": "Ride confirmed",
                    "persona": {"name": f"Rider {i}"},
                }
                for i in (1, 2)
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/ride-booking.tar.gz",
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    asyncio.run(certification_submit_run(CertificationCaseInput(case_id=str(case.id))))
    case.refresh_from_db()
    run = case.run_job
    assert run is not None

    resolved = PlatformSecretResolver().resolve(run)
    assert json.loads(resolved[GOOGLE_ADC_ALIAS]) == json.loads(_VERTEX_ADC)
    assert not resolved[GOOGLE_ADC_ALIAS].startswith("futureagi.credential-file.v1:")
    assert resolved["GOOGLE_CLOUD_PROJECT"] == "cert-vertex-proj"
    assert resolved["LIVEKIT_API_KEY"] == "lk-cert-key-value"
    assert run.payload["metadata"]["certification"]["case_key"] == case.case_key
    assert run.payload["seed"] == 412784901


@pytest.mark.django_db(transaction=True)
def test_reconcile_passes_from_execution_rows(organization, workspace):
    _campaign_row, case = _campaign(organization, workspace)
    run_job = _job(organization, workspace)
    case.run_job = run_job
    case.save(update_fields=["run_job"])
    attempt = _complete_evidence(run_job, organization, workspace)
    HostedHarnessCleanupReceipt.no_workspace_objects.create(
        attempt=attempt, provider_ref="p", verified_absent=True
    )

    payload = dict(run_job.payload)
    metadata = dict(payload["metadata"])
    metadata.pop("execution_manifest", None)
    payload["metadata"] = metadata
    run_job.payload = payload
    run_job.save(update_fields=["payload", "updated_at"])

    result = reconcile_case(case)
    assert result["ok"] is True
    assert result["missing"] == []


@pytest.mark.django_db(transaction=True)
@override_settings(
    PRODUCTION_CERTIFICATION_SLACK_WEBHOOK="https://hooks.slack.com/services/T000/B000/SECRET_TOKEN"
)
def test_failed_delivery_records_no_webhook_detail(
    organization, workspace, monkeypatch
):
    from simulate.models import CertificationNotification
    from simulate.services.certification import (
        deliver_pending_notifications,
        enqueue_notification,
    )

    campaign_row, _case = _campaign(organization, workspace)
    row, _created = enqueue_notification(
        campaign_row,
        None,
        CertificationNotification.EventKind.CAMPAIGN_STARTED,
        {"suite_key": campaign_row.suite_key},
    )

    class _ExplodingClient:
        def __init__(self, url, timeout=None):
            self.url = url
            self.timeout = timeout

        def send(self, **_kwargs):
            raise RuntimeError(f"POST {self.url} failed: connection reset")

    monkeypatch.setattr("slack_sdk.WebhookClient", _ExplodingClient)
    counts = deliver_pending_notifications(campaign_row)

    row.refresh_from_db()
    assert counts["failed"] == 1
    assert row.state == CertificationNotification.State.FAILED
    assert "RuntimeError" in row.last_error
    assert "hooks.slack.com" not in row.last_error
    assert "SECRET_TOKEN" not in row.last_error


@pytest.mark.django_db(transaction=True)
@override_settings(HARNESS_PUBLIC_BASE_URL="https://platform.example.test")
def test_compatibility_case_on_completed_job_never_restarts_gateway(
    organization, workspace, monkeypatch
):
    _campaign_row, case = _campaign(organization, workspace)
    completed_env = _job(
        organization, workspace, state=HostedHarnessJob.State.COMPLETED
    )
    case.hosted_harness_job = completed_env
    case.spec = {**case.spec, "reuse_environment": True}
    case.save(update_fields=["hosted_harness_job", "spec"])

    calls = []
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    output = asyncio.run(
        certification_submit_case(CertificationCaseInput(case_id=str(case.id)))
    )

    assert output.hosted_harness_job_id == str(completed_env.id)
    assert calls == []


@pytest.mark.django_db(transaction=True)
def test_request_campaign_cancel_temporal_failure_returns_retryable_503(
    organization, workspace, monkeypatch
):
    campaign, _case = _campaign(organization, workspace)
    monkeypatch.setattr(
        "simulate.temporal.client.start_certification_workflow",
        lambda _campaign_id: (_ for _ in ()).throw(RuntimeError("temporal down")),
    )

    with pytest.raises(CertificationError) as exc:
        request_campaign_cancel(campaign)

    assert exc.value.status_code == 503
    assert exc.value.code == "workflow_unavailable"
    campaign.refresh_from_db()
    assert campaign.state == CertificationCampaign.State.CANCELING


@pytest.mark.django_db(transaction=True)
def test_create_campaign_capacity_refusal_clamp_per_tier_and_longest_first(
    organization, workspace
):
    normalized = {
        "version": 2,
        "suite_key": "cap_suite_v2",
        "lanes": ["oss_repos", "voice_providers"],
        "defaults": {
            "max_concurrent": {"quick": 4, "full": 6},
            "max_duration_seconds": 3600,
        },
        "env_presets": {},
        "authorization": {},
        "cases": [
            {
                "case_key": "fast_refused",
                "lane": "oss_repos",
                "name": "Fast Refused",
                "enabled": True,
                "tiers": ["quick", "full"],
                "runner": "hosted_job",
                "verify": "build",
                "expect": {"outcome": "refused", "code": "secret_in_repo"},
                "scenario_count": 1,
                "source": {
                    "kind": "github",
                    "repository": "a/b",
                    "commit_sha": "a" * 40,
                },
                "agent": {"connector": "auto", "credentials": []},
                "authorization": {
                    "owner": "sim",
                    "approved_by": "r",
                    "approved_at": "2026-12-22T00:00:00Z",
                    "target_ownership": "futureagi",
                },
            },
            {
                "case_key": "slow_voice_sim",
                "lane": "voice_providers",
                "name": "Slow Voice",
                "enabled": True,
                "tiers": ["quick", "full"],
                "runner": "hosted_job",
                "verify": "simulate",
                "simulate": {
                    "run_test_id": "l2_audio_room_speak_l2",
                    "require": ["recording"],
                },
                "expect": {"outcome": "completed"},
                "scenario_count": 2,
                "source": {
                    "kind": "github",
                    "repository": "a/c",
                    "commit_sha": "b" * 40,
                },
                "agent": {"connector": "auto", "credentials": []},
                "authorization": {
                    "owner": "sim",
                    "approved_by": "r",
                    "approved_at": "2026-12-22T00:00:00Z",
                    "target_ownership": "futureagi",
                },
            },
        ],
    }

    # Org limit 5 < quick(4) + full(6) = 10 -> certification_capacity_insufficient
    with (
        patch(
            "simulate.services.certification.validated_suite", return_value=normalized
        ),
        patch(
            "simulate.services.sandbox_limits.resolve_org_hosted_job_limit",
            return_value=5,
        ),
        pytest.raises(CertificationError) as exc_info,
    ):
        create_campaign(
            organization,
            workspace,
            deployment_id="dep-cap-1",
            deployment_identity={},
            suite_key="cap_suite_v2",
            tier="quick",
        )
    assert exc_info.value.code == "certification_capacity_insufficient"

    # Org limit 10 -> quick and full can both be admitted concurrently; longest-first puts slow_voice_sim at sequence 0
    with (
        patch(
            "simulate.services.certification.validated_suite", return_value=normalized
        ),
        patch(
            "simulate.services.sandbox_limits.resolve_org_hosted_job_limit",
            return_value=10,
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        quick_camp, created_q = create_campaign(
            organization,
            workspace,
            deployment_id="dep-cap-q",
            deployment_identity={},
            suite_key="cap_suite_v2",
            tier="quick",
        )
        full_camp, created_f = create_campaign(
            organization,
            workspace,
            deployment_id="dep-cap-f",
            deployment_identity={},
            suite_key="cap_suite_v2",
            tier="full",
        )
        assert created_q is True
        assert created_f is True
        assert quick_camp.max_active_cases == 4
        assert full_camp.max_active_cases == 6
        ordered = list(
            CertificationCase.no_workspace_objects.filter(campaign=quick_camp)
            .order_by("sequence")
            .values_list("case_key", flat=True)
        )
        assert ordered == ["slow_voice_sim", "fast_refused"]

        # Second quick while quick is active -> 409 campaign_active naming tier
        with pytest.raises(CertificationError) as active_exc:
            create_campaign(
                organization,
                workspace,
                deployment_id="dep-cap-q2",
                deployment_identity={},
                suite_key="cap_suite_v2",
                tier="quick",
            )
        assert active_exc.value.code == "campaign_active"
        assert active_exc.value.status_code == 409
        assert "quick" in active_exc.value.message


@pytest.mark.django_db
def test_cancel_case_job_cancels_parked_job_without_live_workflow(
    organization, workspace
):
    """P1-3: cancel_case_job must transition a PARKED HostedHarnessJob to CANCELED
    via hosted_harness.request_cancellation instead of only signaling Temporal."""
    from simulate.models import HostedHarnessJob
    from simulate.services.certification import cancel_case_job

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-parked-cancel",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "1" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:parked:cancel",
    )
    job = _job(organization, workspace, state=HostedHarnessJob.State.PARKED)
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload = {"metadata": {"build_parked": {"attempt_number": 1}}}
    job.save(update_fields=["current_stage", "payload"])
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="parked_case",
        sequence=0,
        idempotency_key="cert:parked:cancel:case",
        hosted_harness_job=job,
        spec={"case_key": "parked_case"},
    )
    with patch(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
    ) as signal_mock:
        cancel_case_job(str(case.id))

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert job.terminal_at is not None
    assert signal_mock.call_count == 0


@pytest.mark.django_db
def test_quarantined_case_skips_per_case_outbox(organization, workspace):
    from simulate.models import CertificationNotification
    from simulate.services.certification import record_case_result

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-quar-outbox",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "3" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:quar:outbox",
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="quar_case",
        sequence=0,
        idempotency_key="cert:quar:outbox:case",
        quarantined=True,
        spec={
            "case_key": "quar_case",
            "lane": "oss_repos",
            "known_issue": {
                "url": "https://github.com/future-agi/future-agi/issues/14631",
                "reason": "known",
            },
        },
    )
    record_case_result(
        str(case.id),
        outcome=CertificationCase.State.FAILED,
        failure_class=CertificationCase.FailureClass.ENVIRONMENT,
        failure_detail={"reason": "known_timeout"},
    )
    assert (
        CertificationNotification.no_workspace_objects.filter(
            campaign=campaign, case=case
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_org_sandbox_limit_disabled_and_selection_digest_and_integrity_409(
    organization, workspace
):
    from django.db import IntegrityError

    from simulate.services.certification import CertificationError, create_campaign
    from simulate.services.sandbox_limits import OrgSandboxLimitDisabled

    suite_doc = {
        "version": 2,
        "suite_key": "sel_suite_v2",
        "lanes": ["lane_a", "lane_b"],
        "defaults": {"max_concurrent": {"quick": 2, "full": 4}},
        "authorization": {
            "futureagi": {
                "owner": "simulations",
                "automated_production_calls": "approved",
                "approved_by": "futureagi-simulations",
                "approved_at": "2026-12-22T00:00:00Z",
                "target_ownership": "futureagi",
            }
        },
        "cases": [
            {
                "case_key": "case_a",
                "name": "Case A",
                "lane": "lane_a",
                "tiers": ["quick", "full"],
                "runner": "catalog",
                "authorization": "futureagi",
                "expect": {"outcome": "completed"},
            },
            {
                "case_key": "case_b",
                "name": "Case B",
                "lane": "lane_b",
                "tiers": ["quick", "full"],
                "runner": "catalog",
                "authorization": "futureagi",
                "expect": {"outcome": "completed"},
            },
        ],
    }
    with (
        patch("simulate.services.certification.load_suite", return_value=suite_doc),
        patch(
            "simulate.services.sandbox_limits.resolve_org_hosted_job_limit",
            side_effect=OrgSandboxLimitDisabled("disabled"),
        ),
    ):
        with pytest.raises(CertificationError) as exc:
            create_campaign(
                organization,
                workspace,
                deployment_id="dep-dis-1",
                deployment_identity={},
                suite_key="sel_suite_v2",
                tier="quick",
            )
        assert exc.value.code == "certification_capacity_disabled"
        assert exc.value.status_code == 422

    # Selection changes suite_digest vs unselected run.
    with (
        patch("simulate.services.certification.load_suite", return_value=suite_doc),
        patch(
            "simulate.services.sandbox_limits.resolve_org_hosted_job_limit",
            return_value=10,
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        c_all, _ = create_campaign(
            organization,
            workspace,
            deployment_id="dep-sel-same",
            deployment_identity={},
            suite_key="sel_suite_v2",
            tier="quick",
        )
        c_all.state = CertificationCampaign.State.COMPLETED
        c_all.save(update_fields=["state"])

        c_sub, created_sub = create_campaign(
            organization,
            workspace,
            deployment_id="dep-sel-same",
            deployment_identity={},
            suite_key="sel_suite_v2",
            tier="quick",
            lanes=["lane_a"],
        )
        assert created_sub is True
        assert c_sub.id != c_all.id
        assert c_sub.suite_digest != c_all.suite_digest
        c_sub.state = CertificationCampaign.State.COMPLETED
        c_sub.save(update_fields=["state"])

        # IntegrityError on uniq_active_cert_campaign_org_tier translates to 409 campaign_active.
        with patch.object(
            CertificationCampaign.no_workspace_objects,
            "create",
            side_effect=IntegrityError("uniq_active_cert_campaign_org_tier"),
        ):
            with pytest.raises(CertificationError) as ie_exc:
                create_campaign(
                    organization,
                    workspace,
                    deployment_id="dep-sel-race",
                    deployment_identity={},
                    suite_key="sel_suite_v2",
                    tier="quick",
                )
            assert ie_exc.value.code == "campaign_active"
            assert ie_exc.value.status_code == 409


@pytest.mark.django_db(transaction=True)
@override_settings(
    PRODUCTION_CERTIFICATION_SLACK_WEBHOOK="https://hooks.slack.com/services/T000/B000/RETRY"
)
def test_deliver_notifications_activity_retries_transient_summary_failure(
    organization, workspace
):
    """S4: Transient Slack 500 on campaign summary raises retryable error in the
    activity so Temporal retries and succeeds on the next attempt."""
    from simulate.models import CertificationNotification
    from simulate.services.certification import enqueue_notification
    from simulate.temporal.activities.certification import (
        certification_deliver_notifications,
    )

    campaign, _case = _campaign(organization, workspace)
    campaign.state = CertificationCampaign.State.COMPLETED
    campaign.save(update_fields=["state"])
    enqueue_notification(
        campaign,
        None,
        CertificationNotification.EventKind.CAMPAIGN_COMPLETED,
        {"state": "completed", "cases_total": 1, "cases_failed": 0},
    )

    responses = iter(
        [
            SimpleNamespace(status_code=500),
            SimpleNamespace(status_code=200),
        ]
    )

    class _FlakyWebhook:
        def __init__(self, *_a, **_k):
            pass

        def send(self, **_k):
            return next(responses)

    with patch("slack_sdk.WebhookClient", _FlakyWebhook):
        with pytest.raises(
            RuntimeError, match="transient_certification_slack_delivery_failure"
        ):
            asyncio.run(
                certification_deliver_notifications(
                    CertificationCampaignInput(campaign_id=str(campaign.id))
                )
            )
        out = asyncio.run(
            certification_deliver_notifications(
                CertificationCampaignInput(campaign_id=str(campaign.id))
            )
        )

    assert out.delivered == 1
    assert out.failed == 0
    row = CertificationNotification.no_workspace_objects.get(campaign=campaign)
    assert row.state == CertificationNotification.State.DELIVERED
    assert row.attempts == 2


@pytest.mark.django_db
def test_finalize_campaign_with_only_quarantined_failures_completes(
    organization, workspace
):
    from simulate.models import CertificationNotification
    from simulate.services.certification import finalize_campaign, record_case_result

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-quar-only",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "4" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:quar:only",
        cases_total=2,
    )
    ok_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="ok_case",
        sequence=0,
        idempotency_key="cert:quar:only:ok",
        quarantined=False,
        spec={"case_key": "ok_case", "lane": "oss_repos"},
    )
    quar_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="quar_case",
        sequence=1,
        idempotency_key="cert:quar:only:quar",
        quarantined=True,
        spec={
            "case_key": "quar_case",
            "lane": "voice_providers",
            "known_issue": {
                "url": "https://github.com/future-agi/future-agi/issues/14911"
            },
        },
    )
    record_case_result(str(ok_case.id), outcome=CertificationCase.State.COMPLETED)
    record_case_result(
        str(quar_case.id),
        outcome=CertificationCase.State.FAILED,
        failure_class=CertificationCase.FailureClass.TARGET,
        failure_detail={"code": "provider_error"},
    )
    campaign.refresh_from_db()
    assert campaign.cases_completed == 1
    assert campaign.cases_failed == 0

    finalize_campaign(str(campaign.id))
    campaign.refresh_from_db()
    assert campaign.state == CertificationCampaign.State.COMPLETED
    assert campaign.cases_failed == 0
    assert campaign.result["cases_failed"] == 0
    assert campaign.result["cases_quarantined_failed"] == 1
    assert campaign.result["failure_classes"] == []

    notif = CertificationNotification.no_workspace_objects.get(
        campaign=campaign,
        event_kind=CertificationNotification.EventKind.CAMPAIGN_COMPLETED,
    )
    assert notif.payload["state"] == CertificationCampaign.State.COMPLETED
    assert notif.payload["cases_failed"] == 0
    assert notif.payload["cases_quarantined_failed"] == 1


@pytest.mark.django_db
def test_finalize_campaign_with_blocking_and_quarantined_failures(
    organization, workspace
):
    from simulate.services.certification import finalize_campaign, record_case_result

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-quar-mixed",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "5" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:quar:mixed",
        cases_total=2,
    )
    blocking_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="blocking_case",
        sequence=0,
        idempotency_key="cert:quar:mixed:block",
        quarantined=False,
        spec={"case_key": "blocking_case", "lane": "oss_repos"},
    )
    quar_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="quar_case",
        sequence=1,
        idempotency_key="cert:quar:mixed:quar",
        quarantined=True,
        spec={
            "case_key": "quar_case",
            "lane": "voice_providers",
            "known_issue": {
                "url": "https://github.com/future-agi/future-agi/issues/14911"
            },
        },
    )
    record_case_result(
        str(blocking_case.id),
        outcome=CertificationCase.State.FAILED,
        failure_class=CertificationCase.FailureClass.TARGET,
        failure_detail={"code": "target_failed"},
    )
    record_case_result(
        str(quar_case.id),
        outcome=CertificationCase.State.FAILED,
        failure_class=CertificationCase.FailureClass.ENVIRONMENT,
        failure_detail={"code": "known_timeout"},
    )
    finalize_campaign(str(campaign.id))
    campaign.refresh_from_db()
    assert campaign.state == CertificationCampaign.State.COMPLETED_WITH_FAILURES
    assert campaign.cases_failed == 1
    assert campaign.result["cases_failed"] == 1
    assert campaign.result["cases_quarantined_failed"] == 1
    assert campaign.result["failure_classes"] == [CertificationCase.FailureClass.TARGET]
