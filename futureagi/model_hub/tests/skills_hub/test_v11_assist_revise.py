"""Revise from failures: synthetic coverage. Provider transport is always mocked."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.services.skills_hub.v11.assist import (
    MAX_OUTPUT_BYTES,
    _outbound_findings,
    _request_input,
    validate_assist_output,
)
from model_hub.services.skills_hub.v11.revise import (
    capped_expiry,
    changed_paths,
    merge_revision,
)

ROOT = (
    "---\nname: help-desk\n"
    "description: Use when a support request needs a clear and verifiable next step.\n"
    "---\n\n# Instructions\n\nRead the request and explain the next safe step.\n"
)
RENAMED = ROOT.replace("help-desk", "other-name")
PROMPT = "Return the approved refund amount for the supplied order."
EXPECTED_TEXT = "the approved refund amount is forty dollars"
REQUIREMENT = "Names the policy section that supports the refund amount."
# Intentionally fake detector fixture, assembled rather than a credential literal.
FAKE_CREDENTIAL = "ghp_" + "syntheticfixture0123456789"
MODEL = {"model_id": "fixture-model", "temperature": 0, "max_output_tokens": 4096}
NEW_FILE = {
    "path": "references/refunds.md",
    "content": "Ask for the order number before answering refund questions.\n",
}


@pytest.fixture
def base_files():
    return [
        {"path": "SKILL.md", "content": ROOT},
        {"path": "references/policy.md", "content": "Refunds need an order number.\n"},
    ]


def failing_case(**changes):
    case = {
        "id": str(uuid4()),
        "title": "Refund amount",
        "source_group_id": "refund-amount",
        "prompt": PROMPT,
        "fixtures": [{"id": str(uuid4()), "name": "Order", "text": "Order total 40."}],
        "expected_trigger": True,
        "checks": [
            {
                "id": str(uuid4()),
                "kind": "contains",
                "critical": True,
                "config": {"text": EXPECTED_TEXT, "case_sensitive": False},
            },
            {
                "id": str(uuid4()),
                "kind": "semantic",
                "critical": False,
                "config": {"requirement": REQUIREMENT},
            },
        ],
        "reviewed": True,
    }
    return {**case, **changes}


def revision(files, **changes):
    output = {
        "files": files,
        "reason": "Ask for the order number first.",
        "missing_information": [],
    }
    return json.dumps({**output, **changes})


def test_merge_overlays_changed_and_added_files_without_mutation(base_files):
    before = deepcopy(base_files)
    changed = [
        {"path": "references/policy.md", "content": "Refunds need a reason.\n"},
        NEW_FILE,
    ]
    merged = merge_revision(base_files, changed)
    assert base_files == before
    assert [item["path"] for item in merged] == [
        "SKILL.md",
        "references/policy.md",
        "references/refunds.md",
    ]
    assert merged[0] == base_files[0]
    assert changed_paths(base_files, merged) == [
        "references/policy.md",
        "references/refunds.md",
    ]


def test_revision_output_is_the_server_merge(base_files):
    changed = [{"path": "references/policy.md", "content": "Refunds need a reason.\n"}]
    output = validate_assist_output(
        kind="revise",
        content=revision(changed, missing_information=["Who approves refunds?"]),
        name="help-desk",
        files=base_files,
        cases=[failing_case()],
    )
    proposal = output["proposal"]
    assert proposal["files"] == merge_revision(base_files, changed)
    assert proposal["changed_paths"] == ["references/policy.md"]
    assert proposal["reason"] == "Ask for the order number first."
    assert proposal["description"] is None and proposal["summary"] is None
    assert output["missing_information"] == ["Who approves refunds?"]
    assert output["checks"]["summary"]["errors"] == 0


def test_existing_overlap_in_an_unchanged_file_does_not_block(base_files):
    base_files[1]["content"] += PROMPT + "\n"
    output = validate_assist_output(
        kind="revise",
        content=revision([NEW_FILE]),
        name="help-desk",
        files=base_files,
        cases=[failing_case()],
    )
    assert output["proposal"]["changed_paths"] == ["references/refunds.md"]


def test_revision_checks_known_credentials_only_on_changed_paths(base_files):
    value = "fixture-0123456789abcdef"
    base_files[1]["content"] += f"token: {value}\n"
    args = {"kind": "revise", "name": "help-desk", "files": base_files}

    allowed = validate_assist_output(content=revision([NEW_FILE]), **args)
    assert allowed["proposal"]["changed_paths"] == [NEW_FILE["path"]]

    copied = {**NEW_FILE, "content": f"Reference value: {value}\n"}
    with pytest.raises(SkillsHubError) as error:
        validate_assist_output(content=revision([copied]), **args)
    assert error.value.code == "assist_output_invalid"


def test_changed_file_with_a_prior_overlap_cannot_copy_another_answer(base_files):
    base_files[1]["content"] += PROMPT
    policy = base_files[1]
    changed = {**policy, "content": policy["content"] + "\n" + EXPECTED_TEXT}
    with pytest.raises(SkillsHubError) as error:
        validate_assist_output(
            kind="revise",
            content=revision([changed]),
            name="help-desk",
            files=base_files,
            cases=[failing_case()],
        )
    assert error.value.code == "assist_output_invalid"


@pytest.mark.parametrize(
    "files,changes",
    [
        ([{"path": f"references/{i}.md", "content": "Text\n"} for i in range(4)], {}),
        ([], {}),
        ([{"path": ".notes.md", "content": "Hidden\n"}], {}),
        ([{"path": "references/.hidden/a.md", "content": "Hidden\n"}], {}),
        ([{"path": "scripts/run.py", "content": "print('x')\n"}], {}),
        ([{"path": "references/run.js", "content": "run()\n"}], {}),
        ([{"path": "tests/answers.md", "content": "Answers\n"}], {}),
        ([{"path": "../policy.md", "content": "Escape\n"}], {}),
        ([{"path": "references/keys.md", "content": f"token {FAKE_CREDENTIAL}\n"}], {}),
        ([{"path": f"references/{FAKE_CREDENTIAL}.md", "content": "Plain text"}], {}),
        ([{"path": f"references/{FAKE_CREDENTIAL}.js", "content": "Text"}], {}),
        ([{"path": f"{FAKE_CREDENTIAL}.md", "content": FAKE_CREDENTIAL}], {}),
        ([{"path": "SKILL.md", "content": RENAMED}], {}),
        ([{"path": "SKILL.md", "content": ROOT}], {}),
        ([{"path": "references/copy.md", "content": f"Example: {PROMPT}\n"}], {}),
        ([{"path": "references/copy.md", "content": f"Say: {EXPECTED_TEXT}.\n"}], {}),
        ([NEW_FILE, NEW_FILE], {}),
        ([{"path": "references/big.md", "content": "a" * MAX_OUTPUT_BYTES}], {}),
        ([NEW_FILE], {"summary": "Not part of a revision"}),
        ([NEW_FILE], {"reason": ""}),
        ([NEW_FILE], {"missing_information": "not a list"}),
        ([{"path": "references/a.md", "content": "a", "mode": "0755"}], {}),
    ],
)
def test_revision_rejects_unsafe_or_noop_output(base_files, files, changes):
    with pytest.raises(SkillsHubError) as error:
        validate_assist_output(
            kind="revise",
            content=revision(files, **changes),
            name="help-desk",
            files=base_files,
            cases=[failing_case()],
        )
    assert error.value.code == "assist_output_invalid"
    assert FAKE_CREDENTIAL not in error.value.message
    assert error.value.detail == {}


@pytest.mark.parametrize(
    "content",
    [
        "```json\n" + revision([NEW_FILE]) + "\n```",
        revision([NEW_FILE]).replace('"reason"', '"reason":"x","reason"', 1),
        "[]",
    ],
)
def test_revision_requires_exact_json_and_never_repairs(base_files, content):
    with pytest.raises(SkillsHubError) as error:
        validate_assist_output(
            kind="revise", content=content, name="help-desk", files=base_files
        )
    assert error.value.code == "assist_output_invalid"


def revise_input(**changes):
    request = {
        "kind": "revise",
        "revision": 1,
        "expected_digest": "sha256:" + "a" * 64,
        "source_run_id": str(uuid4()),
        "case_ids": [str(uuid4())],
        "model": MODEL,
        "max_estimated_cost_usd": "1.00",
    }
    return {**request, **changes}


def test_revise_request_has_exact_fields_and_bounded_failing_cases():
    request = revise_input()
    assert _request_input(request) == request
    ten = [str(uuid4()) for _ in range(10)]
    assert _request_input({**request, "case_ids": ten})["case_ids"] == ten
    repeated = str(uuid4())
    for change in [
        {"case_ids": []},
        {"case_ids": [str(uuid4()) for _ in range(11)]},
        {"case_ids": [repeated, repeated.upper()]},
        {"case_ids": ["not-a-case"]},
        {"case_ids": "one"},
        {"source_run_id": "not-a-run"},
        {"revision": 0},
        {"instruction": "Extra field"},
    ]:
        with pytest.raises(SkillsHubError) as error:
            _request_input({**request, **change})
        assert error.value.code == "invalid_test_config"
    missing = {key: value for key, value in request.items() if key != "case_ids"}
    with pytest.raises(SkillsHubError):
        _request_input(missing)


def test_revise_serializer_bounds_case_selection():
    from model_hub.serializers.skills_hub_v11 import AssistInput

    request = revise_input()
    assert AssistInput(data=request).is_valid()
    eleven = {**request, "case_ids": [str(uuid4()) for _ in range(11)]}
    assert not AssistInput(data=eleven).is_valid()
    assert not AssistInput(data={**request, "instruction": "x"}).is_valid()


def test_failure_findings_use_case_coordinates():
    from model_hub.serializers.skills_hub_v11 import OutboundFinding

    case_id, fixture_id, check_id = str(uuid4()), str(uuid4()), str(uuid4())
    payload = {
        "name": "help-desk",
        "files": [{"path": "SKILL.md", "content": ROOT}],
        "failures": [
            {
                "id": case_id,
                "prompt": FAKE_CREDENTIAL,
                "fixtures": [
                    {"id": fixture_id, "name": "Order", "text": FAKE_CREDENTIAL}
                ],
                "expected_trigger": True,
                "observed": {"answer_verdict": "fail"},
                "answer": FAKE_CREDENTIAL,
                "failed_checks": [
                    {
                        "check_id": check_id,
                        "kind": "semantic",
                        "category": "answer",
                        "verdict": "fail",
                        "reason": None,
                        "requirement": FAKE_CREDENTIAL,
                    }
                ],
            }
        ],
    }
    findings = _outbound_findings(payload, "plan-one")
    assert FAKE_CREDENTIAL not in json.dumps(findings)
    locations = {
        json.dumps(
            {k: v for k, v in item["location"].items() if k != "line"}, sort_keys=True
        )
        for item in findings
    }
    assert locations == {
        json.dumps(value, sort_keys=True)
        for value in [
            {"kind": "case_prompt", "case_id": case_id},
            {"kind": "fixture", "case_id": case_id, "fixture_id": fixture_id},
            {"kind": "check", "case_id": case_id, "check_id": check_id},
            {"kind": "assist_input", "pointer": "/failures/0/answer"},
        ]
    }
    for finding in findings:
        serializer = OutboundFinding(data=finding)
        assert serializer.is_valid(), serializer.errors


def test_expiry_is_capped_by_the_source_run():
    now = timezone.now()
    cap = now + timedelta(days=2)
    assert capped_expiry(now + timedelta(days=30), cap.isoformat()) == cap
    assert capped_expiry(now, (now + timedelta(days=5)).isoformat()) == now
    assert capped_expiry(now, None) == now


@pytest.fixture
def revise_principal(organization, workspace, user):
    from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope

    return SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )


@pytest.fixture
def assist_connection(
    monkeypatch, organization, workspace, user, workspace_spend_policy
):
    from model_hub.models.api_key import ApiKey
    from model_hub.services.skills_hub.v11 import model_calls

    monkeypatch.setattr(
        model_calls,
        "_model_spec",
        lambda model_id, at=None: {
            "provider": "openai",
            "context_limit": 128000,
            "input_price": Decimal("0.000001"),
            "output_price": Decimal("0.000002"),
            "pricing_source": "synthetic-fixture-v1",
        },
    )
    return ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        provider="openai",
        key="synthetic-offline-transport",
    )


@pytest.fixture
def no_dispatch(monkeypatch):
    from model_hub.services.skills_hub.v11 import jobs

    dispatch = Mock()
    monkeypatch.setattr(jobs, "dispatch_job", dispatch)
    return dispatch


@pytest.fixture
def make_source_run(revise_principal, hub_skill, user):
    """A finished saved-suite run of the author's current draft: one failing case."""
    from model_hub.models.skills_hub_v11 import (
        HubSkillJob,
        HubSkillTestAttempt,
        HubSkillTestRun,
    )

    def make(
        *,
        owner=None,
        status="completed",
        visibility="private",
        selection="saved",
        digest=None,
        expires_in=timedelta(days=10),
    ):
        files = hub_skill.drafts.get(user=user).files
        failing, passing = failing_case(), failing_case(title="Passes")
        job_id = uuid4()
        job = HubSkillJob.objects.create(
            id=job_id,
            organization_id=revise_principal.scope.organization_id,
            workspace_id=revise_principal.scope.workspace_id,
            owner_user_id=(owner or user).pk,
            skill=hub_skill,
            kind="test",
            idempotency_key=uuid4(),
            request_digest="synthetic",
            workflow_id=f"offline-{job_id}",
            status=status,
            reservation_released_at=timezone.now(),
            deadline_at=timezone.now() + timedelta(seconds=60),
        )
        run = HubSkillTestRun.objects.create(
            job=job,
            profile="quick",
            visibility=visibility,
            candidate_digest=digest or manifest_digest(files),
            selected_case_ids=[failing["id"], passing["id"]],
            snapshot={
                "cases": [failing, passing],
                "configuration": {
                    "cases": {"kind": selection},
                    "baselines": ["without_target"],
                },
            },
            validity="reviewed",
            payload_expires_at=timezone.now() + expires_in,
        )
        contains, semantic = failing["checks"]
        HubSkillTestAttempt.objects.create(
            run=run,
            case_id=failing["id"],
            variant="candidate",
            repeat_index=0,
            schedule_index=0,
            status="completed",
            answer="I cannot tell from the order.",
            routing_verdict="pass",
            delivery_verdict="not_graded",
            answer_verdict="fail",
            check_results=[
                {
                    "check_id": contains["id"],
                    "category": "answer",
                    "verdict": "fail",
                    "expected": contains["config"],
                    "actual": False,
                    "evidence": None,
                    "reason": None,
                },
                {
                    "check_id": semantic["id"],
                    "category": "answer",
                    "verdict": "fail",
                    "expected": semantic["config"],
                    "actual": None,
                    "evidence": None,
                    "reason": "No policy section was named.",
                },
            ],
        )
        HubSkillTestAttempt.objects.create(
            run=run,
            case_id=passing["id"],
            variant="candidate",
            repeat_index=0,
            schedule_index=1,
            status="completed",
            answer="The refund is approved.",
            routing_verdict="pass",
            delivery_verdict="not_graded",
            answer_verdict="pass",
        )
        return run, failing, passing

    return make


@pytest.fixture
def revise_request(hub_skill, user):
    def make(run, case_ids, **changes):
        draft = hub_skill.drafts.get(user=user)
        request = {
            "kind": "revise",
            "revision": draft.revision,
            "expected_digest": manifest_digest(draft.files),
            "source_run_id": str(run.pk),
            "case_ids": case_ids,
            "model": MODEL,
            "max_estimated_cost_usd": "1.00",
        }
        return {**request, **changes}

    return make


@pytest.fixture
def accept_revision(revise_principal, hub_skill, assist_connection, no_dispatch):
    from model_hub.services.skills_hub.v11.assist import (
        create_assist_proposal,
        preview_assist_proposal,
    )

    def accept(request, *, key=None):
        plan = preview_assist_proposal(
            principal=revise_principal, skill_id=hub_skill.pk, request=request
        )
        submission = {
            **request,
            "expected_input_fingerprint": plan["input_fingerprint"],
            "acknowledge_provider_processing": True,
            "outbound_review": {
                "fingerprint": plan["input_fingerprint"],
                "false_positive_secret_findings": [],
            },
        }
        key = key or uuid4()
        proposal = create_assist_proposal(
            principal=revise_principal,
            skill_id=hub_skill.pk,
            idempotency_key=key,
            request=submission,
        )
        return proposal, submission, key

    return accept


@pytest.fixture
def provider_stub(monkeypatch):
    import litellm

    message = {
        "role": "assistant",
        "content": revision([NEW_FILE]),
        "tool_calls": None,
    }
    response = SimpleNamespace(
        id="offline-request",
        model="fixture-model-returned",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(model_dump=lambda **kwargs: message),
            )
        ],
        usage=SimpleNamespace(
            model_dump=lambda: {"prompt_tokens": 100, "completion_tokens": 200}
        ),
    )
    transport = AsyncMock(return_value=response)
    monkeypatch.setattr(litellm, "acompletion", transport)
    return transport


def preview(principal, skill, request):
    from model_hub.services.skills_hub.v11.assist import preview_assist_proposal

    return preview_assist_proposal(
        principal=principal, skill_id=skill.pk, request=request
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("flag", ["SKILLS_ASSIST_ENABLED", "SKILLS_TESTING_ENABLED"])
def test_each_assist_flag_blocks_revision(
    settings,
    flag,
    revise_principal,
    hub_skill,
    make_source_run,
    revise_request,
    assist_connection,
):
    run, failing, _ = make_source_run()
    setattr(settings, flag, False)
    with pytest.raises(SkillsHubError) as error:
        preview(revise_principal, hub_skill, revise_request(run, [failing["id"]]))
    assert (error.value.code, error.value.status) == ("skills_unavailable", 503)


@pytest.mark.django_db(transaction=True)
def test_another_users_private_run_is_not_found(
    revise_principal,
    hub_skill,
    hub_other_user,
    make_source_run,
    revise_request,
    assist_connection,
):
    run, failing, _ = make_source_run(owner=hub_other_user)
    with pytest.raises(SkillsHubError) as error:
        preview(revise_principal, hub_skill, revise_request(run, [failing["id"]]))
    assert (error.value.code, error.value.status) == ("resource_not_found", 404)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "options,code,status",
    [
        ({"status": "running"}, "invalid_test_config", 400),
        ({"selection": "ad_hoc"}, "invalid_test_config", 400),
        ({"expires_in": timedelta(seconds=-1)}, "evidence_expired", 410),
        ({"digest": "sha256:" + "f" * 64}, "candidate_changed", 409),
    ],
)
def test_source_run_must_be_finished_saved_current_and_retained(
    revise_principal,
    hub_skill,
    make_source_run,
    revise_request,
    assist_connection,
    options,
    code,
    status,
):
    run, failing, _ = make_source_run(**options)
    with pytest.raises(SkillsHubError) as error:
        preview(revise_principal, hub_skill, revise_request(run, [failing["id"]]))
    assert (error.value.code, error.value.status) == (code, status)


@pytest.mark.django_db(transaction=True)
def test_only_cases_that_failed_can_be_selected(
    revise_principal, hub_skill, make_source_run, revise_request, assist_connection
):
    run, failing, passing = make_source_run()
    for case_ids in ([passing["id"]], [failing["id"], passing["id"]], [str(uuid4())]):
        with pytest.raises(SkillsHubError) as error:
            preview(revise_principal, hub_skill, revise_request(run, case_ids))
        assert (error.value.code, error.value.status) == ("invalid_test_config", 400)
    plan = preview(revise_principal, hub_skill, revise_request(run, [failing["id"]]))
    assert plan["input_fingerprint"] and plan["allowance"]["max_files"] == 3


@pytest.mark.django_db(transaction=True)
def test_outbound_failures_omit_deterministic_expectations_and_record_exposure(
    hub_skill, make_source_run, revise_request, accept_revision
):
    run, failing, _ = make_source_run()
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    assert proposal.kind == "revise"
    # The proposal is built from the request's string id; compare as text.
    assert str(proposal.source_run_id) == str(run.pk)
    assert proposal.selected_case_ids == [failing["id"]]
    assert proposal.exposed_source_group_ids == ["refund-amount"]
    messages = json.dumps(proposal.input["messages"])
    assert EXPECTED_TEXT not in messages
    sent = json.loads(proposal.input["messages"][1]["content"])
    assert sent["name"] == hub_skill.name
    (failure,) = sent["failures"]
    assert failure["prompt"] == PROMPT
    assert failure["answer"] == "I cannot tell from the order."
    assert failure["observed"]["answer_verdict"] == "fail"
    kinds = {item["kind"]: item for item in failure["failed_checks"]}
    assert set(kinds) == {"contains", "semantic"}
    assert all(
        "expected" not in item and "actual" not in item
        for item in failure["failed_checks"]
    )
    assert "requirement" not in kinds["contains"]
    assert kinds["semantic"]["requirement"] == REQUIREMENT
    assert kinds["semantic"]["reason"] == "No policy section was named."
    assert "overlap_cases" not in sent
    resolved = proposal.input["resolved"]
    assert [case["id"] for case in resolved["overlap_cases"]] == [failing["id"]]
    assert resolved["source_payload_expires_at"] == run.payload_expires_at.isoformat()


@pytest.mark.django_db(transaction=True)
def test_spend_stop_is_enforced_before_any_job(
    make_source_run, revise_request, accept_revision, no_dispatch
):
    from model_hub.models.skills_hub_v11 import HubSkillAssistProposal

    run, failing, _ = make_source_run()
    request = revise_request(run, [failing["id"]], max_estimated_cost_usd="0.00000001")
    with pytest.raises(SkillsHubError) as error:
        accept_revision(request)
    assert (error.value.code, error.value.status) == ("budget_exhausted", 422)
    assert not HubSkillAssistProposal.objects.exists()
    no_dispatch.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_disabled_workspace_allowance_blocks_revision(
    revise_principal,
    workspace_spend_policy,
    make_source_run,
    revise_request,
    accept_revision,
):
    from model_hub.models.skills_hub_v11 import HubSkillAssistProposal
    from model_hub.services.skills_hub.r3.spend_policy import update_spend_policy

    update_spend_policy(
        principal=revise_principal,
        revision=workspace_spend_policy.revision,
        enabled=False,
        period_limit_usd="100",
        idempotency_key=uuid4(),
    )
    run, failing, _ = make_source_run()
    with pytest.raises(SkillsHubError) as error:
        accept_revision(revise_request(run, [failing["id"]]))
    assert error.value.code == "spend_policy_required"
    assert not HubSkillAssistProposal.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_retry_with_same_key_returns_the_same_proposal(
    revise_principal, hub_skill, make_source_run, revise_request, accept_revision
):
    from model_hub.services.skills_hub.v11.assist import create_assist_proposal

    run, failing, _ = make_source_run()
    proposal, submission, key = accept_revision(revise_request(run, [failing["id"]]))
    again = create_assist_proposal(
        principal=revise_principal,
        skill_id=hub_skill.pk,
        idempotency_key=key,
        request=submission,
    )
    assert again.pk == proposal.pk
    with pytest.raises(SkillsHubError) as error:
        create_assist_proposal(
            principal=revise_principal,
            skill_id=hub_skill.pk,
            idempotency_key=key,
            request={**submission, "max_estimated_cost_usd": "2.00"},
        )
    assert error.value.code == "idempotency_conflict"


def generate(principal, proposal):
    from asgiref.sync import async_to_sync

    from model_hub.services.skills_hub.v11.assist import generate_assist_proposal

    return async_to_sync(generate_assist_proposal)(
        scope=principal.scope, proposal_id=proposal.pk
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("while_queued", [True, False])
def test_expired_failure_evidence_is_never_sent(
    monkeypatch,
    revise_principal,
    make_source_run,
    revise_request,
    accept_revision,
    provider_stub,
    while_queued,
):
    from model_hub.services.skills_hub.r3.spend_policy import spend_summary
    from model_hub.services.skills_hub.v11 import jobs

    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    run, failing, _ = make_source_run(expires_in=timedelta(seconds=10))
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    if while_queued:
        now = run.payload_expires_at
        with pytest.raises(SkillsHubError) as error:
            generate(revise_principal, proposal)
        assert error.value.code == "evidence_expired"
    else:
        mark = jobs.mark_in_flight

        def advance_after_claim(**kwargs):
            nonlocal now
            mark(**kwargs)
            now = run.payload_expires_at

        monkeypatch.setattr(jobs, "mark_in_flight", advance_after_claim)
        assert generate(revise_principal, proposal)["status"] == "failed"
        proposal.job.refresh_from_db()
        assert proposal.job.failure_code == "evidence_expired"
        summary = spend_summary(principal=revise_principal)
        assert Decimal(summary["remaining_usd"]) == Decimal(summary["period_limit_usd"])
        assert Decimal(summary["unknown_reserved_usd"]) == 0
    provider_stub.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_purge_clears_queued_revision_at_source_expiry(
    monkeypatch, make_source_run, revise_request, accept_revision
):
    from model_hub.services.skills_hub.v11.jobs import purge_expired_payloads

    run, failing, _ = make_source_run()
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    proposal.refresh_from_db()
    assert proposal.payload_expires_at == run.payload_expires_at
    assert proposal.input["messages"]

    monkeypatch.setattr(timezone, "now", lambda: run.payload_expires_at)
    purge_expired_payloads()
    proposal.refresh_from_db()
    assert proposal.job.status == "queued"
    assert proposal.input is None
    assert proposal.payload_purged_at == run.payload_expires_at


@pytest.mark.django_db(transaction=True)
def test_generation_stores_the_merge_and_caps_retention(
    revise_principal,
    hub_skill,
    user,
    make_source_run,
    revise_request,
    accept_revision,
    provider_stub,
):
    run, failing, _ = make_source_run(expires_in=timedelta(days=3))
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    before = hub_skill.drafts.get(user=user).files
    assert generate(revise_principal, proposal)["status"] == "completed"
    proposal.refresh_from_db()
    assert proposal.proposal["files"] == [*before, NEW_FILE]
    assert proposal.proposal["changed_paths"] == [NEW_FILE["path"]]
    assert proposal.payload_expires_at == run.payload_expires_at
    assert hub_skill.drafts.get(user=user).files == before
    provider_stub.assert_awaited_once()
    assert not provider_stub.call_args.kwargs.get("tools")


@pytest.mark.django_db(transaction=True)
def test_save_as_draft_never_publishes_and_is_scoped(
    revise_principal,
    hub_skill,
    user,
    hub_other_workspace,
    make_source_run,
    revise_request,
    accept_revision,
    provider_stub,
):
    from model_hub.models.skills_hub import HubSkillLabelEvent, HubSkillVersion
    from model_hub.services.skills_hub.v11.assist import apply_assist_proposal
    from model_hub.services.skills_hub.v11.types import SkillScope

    run, failing, _ = make_source_run()
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    generate(revise_principal, proposal)
    proposal.refresh_from_db()
    versions = HubSkillVersion.objects.filter(skill=hub_skill).count()
    events = HubSkillLabelEvent.objects.filter(skill=hub_skill).count()
    args = {
        "proposal_id": proposal.pk,
        "revision": proposal.base_revision,
        "expected_digest": proposal.base_digest,
    }
    organization_id = revise_principal.scope.organization_id
    foreign = replace(
        revise_principal, scope=SkillScope(organization_id, hub_other_workspace.pk)
    )
    with pytest.raises(SkillsHubError) as error:
        apply_assist_proposal(principal=foreign, **args)
    assert (error.value.code, error.value.status) == ("resource_not_found", 404)
    saved = apply_assist_proposal(principal=revise_principal, **args)
    assert saved.revision == proposal.base_revision + 1
    assert saved.files == proposal.proposal["files"]
    assert HubSkillVersion.objects.filter(skill=hub_skill).count() == versions
    assert HubSkillLabelEvent.objects.filter(skill=hub_skill).count() == events


@pytest.mark.django_db(transaction=True)
def test_stale_save_never_overwrites_later_edits(
    revise_principal,
    hub_skill,
    user,
    make_source_run,
    revise_request,
    accept_revision,
    provider_stub,
):
    from model_hub.services.skills_hub.v11.assist import apply_assist_proposal

    run, failing, _ = make_source_run()
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    generate(revise_principal, proposal)
    hub_skill.drafts.filter(user=user).update(revision=10)
    with pytest.raises(SkillsHubError) as error:
        apply_assist_proposal(
            principal=revise_principal,
            proposal_id=proposal.pk,
            revision=proposal.base_revision,
            expected_digest=proposal.base_digest,
        )
    assert (error.value.code, error.value.status) == ("draft_conflict", 409)
    assert hub_skill.drafts.get(user=user).revision == 10
