"""Checking a revision proposal against its frozen base draft. Offline only."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.urls import include, path
from django.utils import timezone

from model_hub.models.api_key import ApiKey
from model_hub.models.skills_hub_v11 import (
    HubSkillAssistProposal,
    HubSkillJob,
    HubSkillTestRun,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.services.skills_hub.v11.test_runs import (
    _configuration,
    create_test_run,
    preview_test_run,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope

urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub_v11"))]
BASE_URL = "/model-hub/skills/"
NEW_FILE = {
    "path": "references/refunds.md",
    "content": "Ask for the order number before answering refund questions.\n",
}
transactional = pytest.mark.django_db(transaction=True)


def run_config(candidate, **changes):
    config = {
        "candidate": candidate,
        "cases": {"kind": "saved", "suite_revision": 1, "case_ids": [str(uuid4())]},
        "baselines": ["base"],
        "competitors": [],
        "model": {
            "model_id": "gpt-4o-mini",
            "temperature": 0,
            "max_output_tokens": 100,
        },
        "judge": None,
        "profile": "quick",
        "repetitions": 1,
        "limits": {"max_total_tokens": 150000, "max_estimated_cost_usd": "2.00000000"},
        "purpose": "diagnostic",
        "parent_run_id": None,
    }
    return {**config, **changes}


PROPOSAL_REF = {
    "kind": "assist_proposal",
    "proposal_id": str(uuid4()),
    "digest": "sha256:" + "a" * 64,
}
DRAFT_REF = {"kind": "draft", "revision": 1, "digest": "sha256:" + "a" * 64}


def test_base_arm_is_accepted_only_with_a_proposal_candidate():
    config = _configuration(run_config(dict(PROPOSAL_REF)))
    assert config["baselines"] == ["base"]
    assert config["candidate"]["proposal_id"] == PROPOSAL_REF["proposal_id"]
    competitor = {"skill_id": str(uuid4()), "version": 1}
    for configuration in [
        run_config(dict(DRAFT_REF)),
        run_config(dict(DRAFT_REF), baselines=["without_target", "base"]),
        run_config(dict(PROPOSAL_REF), baselines=["without_target"]),
        run_config(dict(PROPOSAL_REF), baselines=["base", "without_target"]),
        run_config(dict(PROPOSAL_REF), competitors=[competitor]),
        run_config(dict(PROPOSAL_REF), parent_run_id=str(uuid4())),
        run_config({**PROPOSAL_REF, "revision": 1}),
        run_config({**PROPOSAL_REF, "proposal_id": "not-a-proposal"}),
        run_config({"kind": "assist_proposal", "digest": PROPOSAL_REF["digest"]}),
    ]:
        with pytest.raises(SkillsHubError) as error:
            _configuration(configuration)
        assert error.value.code == "invalid_test_config"


def test_wire_contract_pairs_base_with_the_proposal_and_keeps_contexts_closed():
    from model_hub.serializers import skills_hub_v11 as v11
    from model_hub.serializers import skills_hub_v12 as v12

    assert v11.RunConfig(data=run_config(dict(PROPOSAL_REF))).is_valid()
    for configuration in [
        run_config(dict(DRAFT_REF)),
        run_config(dict(PROPOSAL_REF), baselines=["without_target"]),
        run_config({**PROPOSAL_REF, "version": 1}),
    ]:
        assert not v11.RunConfig(data=configuration).is_valid()
    context_candidate = v12.ContextRunConfig().fields["candidate"]
    assert "assist_proposal" not in context_candidate.fields["kind"].choices
    assert "base" in v11.VariantResult().fields["variant"].choices
    assert "base" in v11.AnswerComparison().fields["baseline"].choices
    assert "reference" not in v11.VariantResult().fields["variant"].choices


@pytest.fixture
def verification(
    settings,
    organization,
    workspace,
    user,
    hub_skill,
    monkeypatch,
    workspace_spend_policy,
):
    """A saved failing case, a completed revision proposal and a verified model."""
    from model_hub.services.skills_hub.v11.suites import save_suite

    settings.SKILLS_VERIFIED_MODELS = ["gpt-4o-mini"]
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="synthetic-test-value",
    )
    principal = SkillPrincipal(
        SkillScope(organization.id, workspace.id), user.id, None, "human"
    )
    dispatch = Mock()
    monkeypatch.setattr(
        "model_hub.services.skills_hub.v11.test_runs.dispatch_job", dispatch
    )
    case = {
        "id": str(uuid4()),
        "title": "Refund amount",
        "source_group_id": "refund-amount",
        "prompt": "Return the refund JSON.",
        "fixtures": [],
        "expected_trigger": True,
        "checks": [
            {
                "id": str(uuid4()),
                "kind": "json_equals",
                "critical": True,
                "config": {"pointer": "/refund", "value": 20},
            }
        ],
        "reviewed": True,
    }
    suite = save_suite(
        principal=principal, skill_id=hub_skill.id, revision=0, cases=[case]
    )
    draft = hub_skill.drafts.get(user=user)
    base_files = deepcopy(draft.files)
    proposed = [*base_files, NEW_FILE]

    def make_proposal(*, owner=None, kind="revise", status="completed", **changes):
        job_id = uuid4()
        job = HubSkillJob.objects.create(
            id=job_id,
            organization_id=organization.id,
            workspace_id=workspace.id,
            owner_user_id=(owner or user).pk,
            skill=hub_skill,
            kind="assist",
            idempotency_key=uuid4(),
            request_digest="synthetic",
            workflow_id=f"offline-{job_id}",
            status=status,
            reservation_released_at=timezone.now(),
            deadline_at=timezone.now() + timedelta(seconds=60),
        )
        values = {
            "job": job,
            "skill": hub_skill,
            "kind": kind,
            "base_revision": draft.revision,
            "base_digest": manifest_digest(base_files),
            "input": {
                "resolved": {"files": base_files, "overlap_cases": suite.cases},
                "retention_days": 30,
            },
            "input_fingerprint": "sha256:" + "1" * 64,
            "prompt_version": "skills-revise-v1.1",
            "model_config": {
                "model_id": "gpt-4o-mini",
                "temperature": 0,
                "max_output_tokens": 100,
            },
            "selected_case_ids": [case["id"]],
            "exposed_source_group_ids": [case["source_group_id"]],
            "proposal": {
                "files": proposed,
                "reason": "Ask for the order number first.",
                "changed_paths": [NEW_FILE["path"]],
                "description": None,
                "summary": None,
            },
            "payload_expires_at": timezone.now() + timedelta(days=5),
        }
        return HubSkillAssistProposal.objects.create(**{**values, **changes})

    def configuration(proposal, **changes):
        candidate = {
            "kind": "assist_proposal",
            "proposal_id": str(proposal.pk),
            "digest": manifest_digest(proposed),
        }
        cases = {
            "kind": "saved",
            "suite_revision": suite.revision,
            "case_ids": [case["id"]],
        }
        return run_config(candidate, cases=cases, **changes)

    return SimpleNamespace(
        principal=principal,
        skill=hub_skill,
        case=case,
        base_files=base_files,
        proposed=proposed,
        dispatch=dispatch,
        make_proposal=make_proposal,
        configuration=configuration,
    )


def plan(state, configuration):
    return preview_test_run(
        principal=state.principal, skill_id=state.skill.id, configuration=configuration
    )


def accept(state, configuration):
    preview = plan(state, configuration)
    request = {
        "configuration": configuration,
        "expected_fingerprint": preview["fingerprint"],
        "acknowledge_provider_processing": True,
        "inventory_review": {
            "fingerprint": preview["fingerprint"],
            "reviewed_all_files": True,
            "no_known_answer_keys": True,
            "classifications": [],
            "false_positive_secret_findings": [],
        },
    }
    run = create_test_run(
        principal=state.principal,
        skill_id=state.skill.id,
        idempotency_key=uuid4(),
        request=request,
    )
    return run, preview


@transactional
def test_preview_uses_the_frozen_base_never_the_current_draft(verification, user):
    proposal = verification.make_proposal()
    verification.skill.drafts.filter(user=user).update(
        revision=9, files=[{"path": "SKILL.md", "content": "Changed later"}]
    )
    preview = plan(verification, verification.configuration(proposal))
    assert preview["assist_proposal_id"] == str(proposal.pk)
    assert preview["base"]["digest"] == proposal.base_digest
    assert preview["base"]["draft_revision"] == proposal.base_revision
    assert preview["candidate"]["digest"] == manifest_digest(verification.proposed)
    assert preview["candidate"]["draft_revision"] is None
    assert preview["variant_count"] == 2 and preview["attempt_count"] == 2
    assert not preview["warnings"]


@transactional
@pytest.mark.parametrize(
    "setup,code,status",
    [
        ({"kind": "description"}, "invalid_test_config", 400),
        ({"status": "running"}, "test_plan_changed", 409),
        ({"proposal": None}, "test_plan_changed", 409),
        ({"payload_expires_at": "past"}, "evidence_expired", 410),
        ({"input": None}, "evidence_expired", 410),
        ({"base_digest": "sha256:" + "e" * 64}, "test_plan_changed", 409),
    ],
)
def test_plan_refuses_unready_expired_or_changed_proposals(
    verification, setup, code, status
):
    if setup.get("payload_expires_at") == "past":
        setup = {"payload_expires_at": timezone.now() - timedelta(seconds=1)}
    proposal = verification.make_proposal(**setup)
    with pytest.raises(SkillsHubError) as error:
        plan(verification, verification.configuration(proposal))
    assert (error.value.code, error.value.status) == (code, status)


@transactional
def test_plan_hides_missing_and_foreign_proposals(verification, hub_other_user):
    foreign = verification.make_proposal(owner=hub_other_user)
    missing = verification.configuration(verification.make_proposal())
    missing["candidate"]["proposal_id"] = str(uuid4())
    for configuration in (verification.configuration(foreign), missing):
        with pytest.raises(SkillsHubError) as error:
            plan(verification, configuration)
        assert (error.value.code, error.value.status) == ("resource_not_found", 404)


@transactional
@pytest.mark.parametrize("change", ["prompt", "checks"])
def test_preview_discloses_changed_and_omitted_original_examples(verification, change):
    from model_hub.services.skills_hub.v11.suites import save_suite

    original = verification.case
    omitted = {**original, "id": str(uuid4()), "title": "Second failure"}
    proposal = verification.make_proposal(
        selected_case_ids=[original["id"], omitted["id"]],
        input={
            "resolved": {
                "files": verification.base_files,
                "overlap_cases": [original, omitted],
            }
        },
    )
    current = deepcopy(original)
    if change == "prompt":
        current["prompt"] = "Return the shipping JSON."
    else:
        current["checks"][0]["config"]["value"] = 25
    configuration = verification.configuration(proposal)
    suite = save_suite(
        principal=verification.principal,
        skill_id=verification.skill.pk,
        revision=configuration["cases"]["suite_revision"],
        cases=[current],
    )
    configuration["cases"]["suite_revision"] = suite.revision
    preview = plan(verification, configuration)
    warnings = {item["code"]: item["message"] for item in preview["warnings"]}
    assert original["id"] in warnings["case_changed"]
    assert omitted["id"] in warnings["case_omitted"]
    verification.dispatch.assert_not_called()


@transactional
def test_missing_original_examples_cannot_be_verified_by_id(verification):
    proposal = verification.make_proposal(
        input={"resolved": {"files": verification.base_files}}
    )
    with pytest.raises(SkillsHubError) as error:
        plan(verification, verification.configuration(proposal))
    assert (error.value.code, error.value.status) == ("evidence_expired", 410)
    verification.dispatch.assert_not_called()


@transactional
def test_plan_requires_the_reviewed_proposal_digest(verification):
    configuration = verification.configuration(verification.make_proposal())
    configuration["candidate"]["digest"] = "sha256:" + "d" * 64
    with pytest.raises(SkillsHubError) as error:
        plan(verification, configuration)
    assert (error.value.code, error.value.status) == ("test_plan_changed", 409)


@transactional
def test_proposal_check_requires_the_assist_switch(verification, settings):
    proposal = verification.make_proposal()
    settings.SKILLS_ASSIST_ENABLED = False
    with pytest.raises(SkillsHubError) as error:
        plan(verification, verification.configuration(proposal))
    assert (error.value.code, error.value.status) == ("skills_unavailable", 503)


@transactional
def test_create_records_the_pair_and_is_diagnostic(verification, user):
    proposal = verification.make_proposal()
    draft_before = verification.skill.drafts.get(user=user).files
    run, preview = accept(verification, verification.configuration(proposal))
    run.refresh_from_db()
    assert run.assist_proposal_id == proposal.pk
    assert run.base == preview["base"]
    assert run.base["digest"] == proposal.base_digest
    assert run.snapshot["assist_proposal_id"] == str(proposal.pk)
    base_paths = [item["path"] for item in run.snapshot["base"]["files"]]
    assert base_paths == sorted(item["path"] for item in verification.base_files)
    assert run.candidate_digest == manifest_digest(verification.proposed)
    assert run.validity == "diagnostic"
    assert "assistance_exposure" in run.validity_reasons
    variants = set(run.hub_skill_attempts.values_list("variant", flat=True))
    assert variants == {"candidate", "base"}
    assert verification.skill.drafts.get(user=user).files == draft_before
    assert verification.dispatch.call_count == 1


@transactional
def test_exposed_cases_cannot_support_a_regression_claim(verification):
    proposal = verification.make_proposal()
    configuration = verification.configuration(proposal, purpose="regression")
    with pytest.raises(SkillsHubError) as error:
        accept(verification, configuration)
    assert error.value.code == "evaluation_material_present"
    assert error.value.status == 422
    assert not HubSkillTestRun.objects.exists()


@transactional
def test_runner_uses_the_base_bundle_under_the_target_identity(verification):
    from model_hub.services.skills_hub.v11.runner import (
        build_task_messages,
        variant_bundles,
    )

    proposal = verification.make_proposal()
    run, _ = accept(verification, verification.configuration(proposal))
    snapshot = run.snapshot
    base = variant_bundles(snapshot=snapshot, variant="base")
    candidate = variant_bundles(snapshot=snapshot, variant="candidate")
    assert list(base) == list(candidate)
    (handle,) = base
    assert base[handle]["digest"] == proposal.base_digest
    assert candidate[handle]["digest"] == run.candidate_digest
    assert base[handle]["skill_id"] == snapshot["candidate"]["skill_id"]
    _, catalog = build_task_messages(
        snapshot=snapshot, case=snapshot["cases"][0], variant="base"
    )
    assert catalog == base
    with pytest.raises(SkillsHubError):
        variant_bundles(snapshot={**snapshot, "base": None}, variant="base")


@transactional
def test_assist_switch_stops_a_queued_check(verification, settings):
    from model_hub.services.skills_hub.v11.jobs import check_job_running

    proposal = verification.make_proposal()
    run, _ = accept(verification, verification.configuration(proposal))
    job = HubSkillJob.objects.get(pk=run.pk)
    check_job_running(job)
    settings.SKILLS_ASSIST_ENABLED = False
    with pytest.raises(SkillsHubError) as error:
        check_job_running(job)
    assert (error.value.code, error.value.status) == ("skills_unavailable", 503)


def settle(run, *, candidate_passes, base_passes):
    from model_hub.services.skills_hub.v11.grading import aggregate_test_run

    for attempt in run.hub_skill_attempts.all():
        passed = candidate_passes if attempt.variant == "candidate" else base_passes
        attempt.status = "completed"
        attempt.answer = "{}"
        attempt.routing_verdict = "pass"
        attempt.delivery_verdict = "not_graded"
        attempt.answer_verdict = "pass" if passed else "fail"
        attempt.save()
    HubSkillJob.objects.filter(pk=run.pk).update(status="completed")
    scope = SkillScope(run.job.organization_id, run.job.workspace_id)
    aggregate_test_run(scope=scope, run_id=run.pk)


@transactional
def test_summary_reports_raw_counts_and_no_diagnostic_delta(
    verification, hub_other_user
):
    from model_hub.selectors.skills_hub_v11 import get_owned_proposal, proposal_summary
    from model_hub.serializers.skills_hub_v11 import AssistProposalOut

    principal = verification.principal
    proposal = verification.make_proposal()
    before = proposal_summary(principal=principal, proposal=proposal)
    assert before["verification"] is None
    run, _ = accept(verification, verification.configuration(proposal))
    settle(run, candidate_passes=True, base_passes=False)
    # Another author's run against the same proposal is never reported.
    other_job = HubSkillJob.objects.create(
        organization_id=run.job.organization_id,
        workspace_id=run.job.workspace_id,
        owner_user=hub_other_user,
        skill=verification.skill,
        kind="test",
        idempotency_key=uuid4(),
        request_digest="synthetic",
        workflow_id=f"offline-{uuid4()}",
        status="completed",
        reservation_released_at=timezone.now(),
        deadline_at=timezone.now() + timedelta(seconds=60),
    )
    HubSkillTestRun.objects.create(
        job=other_job, profile="quick", validity="reviewed", assist_proposal=proposal
    )
    loaded = get_owned_proposal(
        principal=principal, proposal_id=proposal.pk, skill_id=verification.skill.pk
    )
    summary = proposal_summary(principal=principal, proposal=loaded)
    checked = summary["verification"]
    assert checked["run_id"] == run.pk
    assert checked["validity"] == "diagnostic"
    assert checked["proposal"]["answer_passed"] == 1
    assert checked["proposal"]["answer_graded"] == 1
    assert checked["base"]["answer_passed"] == 0
    assert checked["base"]["answer_graded"] == 1
    assert checked["decision"]["improved_cases"] == 1
    assert checked["delta_percentage_points"] is None
    diff = summary["comparison"]["diff"]
    statuses = {item["path"]: item["status"] for item in diff["files"]}
    assert statuses[NEW_FILE["path"]] == "added"
    capabilities = summary["comparison"]["capabilities"]
    assert capabilities["after_digest"] == manifest_digest(verification.proposed)
    wire = AssistProposalOut(summary).data
    assert wire["verification"]["delta_percentage_points"] is None
    assert wire["comparison"]["diff"]["summary"]["added"] == 1


def test_incomplete_reviewed_pair_keeps_counts_without_an_answer_delta():
    from model_hub.services.skills_hub.v11.grading import reduce_results
    from model_hub.services.skills_hub.v11.revise import verification_summary

    cases = [
        {
            "id": str(uuid4()),
            "title": title,
            "expected_trigger": True,
            "checks": [{"kind": "contains"}],
        }
        for title in ("First", "Second")
    ]
    attempts = [
        {
            "id": str(uuid4()),
            "case_id": case["id"],
            "variant": variant,
            "repeat_index": 0,
            "status": "completed",
            "routing_verdict": "pass",
            "delivery_verdict": "not_graded",
            "answer_verdict": "pass" if variant == "candidate" else "fail",
        }
        for case in cases
        for variant in ("candidate", "base")
    ]
    attempts[-1].update(status="incomplete", answer_verdict="unverifiable")
    summary = reduce_results(
        cases=cases, attempts=attempts, baselines=["base"], repetitions=1
    )
    (comparison,) = summary["answer_comparisons"]
    assert comparison["matched_cases"] == 1 and comparison["expected_cases"] == 2
    assert comparison["delta_percentage_points"] is None
    # Previously persisted partial deltas must also be suppressed on read.
    comparison["delta_percentage_points"] = 100
    run = SimpleNamespace(
        pk=uuid4(),
        job=SimpleNamespace(status="completed"),
        selected_case_ids=[case["id"] for case in cases],
        summary=summary,
        validity="reviewed",
        validity_reasons=[],
    )
    checked = verification_summary(run=run, attempts=attempts)
    assert checked["delta_percentage_points"] is None
    assert checked["decision"]["unmatched_cases"] == 1
    assert checked["proposal"]["answer_passed"] == 2
    assert checked["base"]["answer_graded"] == 1
    assert checked["base"]["planned"] == 2


@transactional
def test_expired_proposal_hides_the_comparison(verification):
    from model_hub.selectors.skills_hub_v11 import proposal_summary

    expired = timezone.now() - timedelta(seconds=1)
    proposal = verification.make_proposal(payload_expires_at=expired)
    summary = proposal_summary(principal=verification.principal, proposal=proposal)
    assert summary["payload_expired"] is True
    assert summary["comparison"] is None and summary["proposal"] is None


@pytest.fixture
def skills_client(settings, user, workspace):
    from rest_framework.test import APIClient

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import AuthToken

    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]
    token = AuthToken.objects.create(
        user=user, auth_type="access", last_used_at=timezone.now()
    )
    value = generate_encrypted_message({"user_id": str(user.pk), "id": str(token.pk)})
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {value}", HTTP_X_WORKSPACE_ID=str(workspace.pk)
    )
    return client


@transactional
def test_http_preview_and_proposal_read(verification, skills_client):
    proposal = verification.make_proposal()
    runs = f"{BASE_URL}{verification.skill.pk}/test-runs/preview/"
    response = skills_client.post(
        runs, verification.configuration(proposal), format="json"
    )
    assert response.status_code == 200, response.data
    preview = response.data["result"]
    assert preview["assist_proposal_id"] == str(proposal.pk)
    assert preview["base"]["digest"] == proposal.base_digest
    unpaired = verification.configuration(proposal, baselines=["without_target"])
    response = skills_client.post(runs, unpaired, format="json")
    assert response.status_code == 400
    read = f"{BASE_URL}{verification.skill.pk}/assist/{proposal.pk}/"
    response = skills_client.get(read)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["kind"] == "revise"
    assert result["proposal"]["changed_paths"] == [NEW_FILE["path"]]
    assert result["comparison"]["diff"]["summary"]["added"] == 1
    assert result["verification"] is None
