"""Revision boundaries and overlapping requests with synthetic runs and transport."""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection
from django.db.models.signals import post_init
from django.test.utils import CaptureQueriesContext

from model_hub.models.skills_hub_v11 import (
    HubSkillAssistProposal,
    HubSkillJob,
    HubSkillTestAttempt,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.assist import (
    MAX_REVISE_CASES,
    create_assist_proposal,
    validate_assist_output,
)
from model_hub.services.skills_hub.v11.inventory import canonical_json
from model_hub.services.skills_hub.v11.limits import (
    MAX_ASSIST_FILES,
    MAX_ASSIST_INPUT_BYTES,
    MAX_ASSIST_OUTPUT_BYTES,
    MAX_ASSIST_OUTPUT_TOKENS,
    MAX_OUTBOUND_FINDINGS,
)
from model_hub.tests.skills_hub import test_v11_assist_revise as fixtures

transactional = pytest.mark.django_db(transaction=True)
revise_principal = fixtures.revise_principal
assist_connection = fixtures.assist_connection
no_dispatch = fixtures.no_dispatch
make_source_run = fixtures.make_source_run
revise_request = fixtures.revise_request
accept_revision = fixtures.accept_revision
provider_stub = fixtures.provider_stub
base_files = fixtures.base_files


def _source_run(make_source_run, failures, passes=1):
    """Expand the saved snapshot and its candidate attempts outside query budgets."""
    run, first, passing = make_source_run()
    failed = [first]
    attempts = []
    verdicts = ["fail"] * (failures - 1) + ["pass"] * (passes - 1)
    for index, verdict in enumerate(verdicts, start=2):
        case = fixtures.failing_case(
            title=f"Refund {index}",
            source_group_id=f"refund-{index}",
            prompt=f"Explain the refund decision for order {index}.",
        )
        run.snapshot["cases"].append(case)
        run.selected_case_ids.append(case["id"])
        if verdict == "fail":
            failed.append(case)
        attempts.append(
            HubSkillTestAttempt(
                run=run,
                case_id=case["id"],
                variant="candidate",
                repeat_index=0,
                schedule_index=index,
                status="completed",
                routing_verdict="pass",
                answer_verdict=verdict,
                answer=f"Reply for order {index}.",
            )
        )
    run.save(update_fields=["snapshot", "selected_case_ids"])
    HubSkillTestAttempt.objects.bulk_create(attempts)
    return run, failed, passing


def _failures(messages):
    return json.loads(messages[1]["content"])["failures"]


def _response(provider_stub, content):
    response = deepcopy(provider_stub.return_value)
    message = response.choices[0].message
    data = {**message.model_dump(), "content": content}
    message.model_dump = Mock(return_value=data)
    return response


@transactional
def test_ten_failures_reach_the_model_in_run_order(
    make_source_run, revise_request, accept_revision, revise_principal, provider_stub
):
    run, failed, _ = _source_run(make_source_run, MAX_REVISE_CASES)
    in_run_order = [str(case["id"]) for case in failed]
    # The request lists the cases backwards; the run's own case order is kept.
    chosen = list(reversed(in_run_order))
    assert len(set(chosen)) == 10
    proposal, _, _ = accept_revision(revise_request(run, chosen))
    assert fixtures.generate(revise_principal, proposal)["status"] == "completed"
    provider_stub.assert_awaited_once()
    sent = _failures(provider_stub.await_args.kwargs["messages"])
    assert [str(case["id"]) for case in sent] == in_run_order
    assert [str(value) for value in proposal.selected_case_ids] == in_run_order


@transactional
def test_invalid_selections_stop_before_admission(
    make_source_run, revise_request, accept_revision, no_dispatch, provider_stub
):
    run, failed, passing = _source_run(make_source_run, MAX_REVISE_CASES + 1)
    _, foreign, _ = make_source_run()
    ids = [case["id"] for case in failed]
    selection = "Choose 1 to 10 distinct failing examples from a run."
    verdict = "Select examples whose tested draft failed in this run."
    for chosen, message in [
        (ids, selection),
        ([ids[0], ids[0]], selection),
        ([ids[0], ids[0].upper()], selection),
        ([ids[0], foreign["id"]], verdict),
        ([ids[0], passing["id"]], verdict),
    ]:
        with pytest.raises(SkillsHubError) as error:
            accept_revision(revise_request(run, chosen))
        assert (error.value.code, error.value.status) == ("invalid_test_config", 400)
        assert error.value.message == message
    assert not HubSkillJob.objects.filter(kind="assist").exists()
    no_dispatch.assert_not_called()
    provider_stub.assert_not_called()


@transactional
def test_large_run_reads_only_selected_attempts(
    make_source_run,
    revise_request,
    accept_revision,
    revise_principal,
    hub_skill,
    provider_stub,
):
    # A synthetic historical snapshot, not a request to admit a 1,000-case suite.
    run, failed, _ = _source_run(make_source_run, failures=500, passes=500)
    assert len(run.snapshot["cases"]) == 1_000
    assert run.hub_skill_attempts.filter(answer_verdict="fail").count() == 500
    chosen = failed[49::50]
    ids = [case["id"] for case in chosen]
    assert len(ids) == MAX_REVISE_CASES
    request = revise_request(run, ids)
    loaded = []

    def record_attempt(sender, instance, **kwargs):
        loaded.append(str(instance.case_id))

    # The snapshot is one JSON column. Count actual attempt rows as well as queries:
    # one unfiltered SELECT followed by Python filtering must not pass this check.
    post_init.connect(record_attempt, sender=HubSkillTestAttempt)
    try:
        with CaptureQueriesContext(connection) as queries:
            plan = fixtures.preview(revise_principal, hub_skill, request)
    finally:
        post_init.disconnect(record_attempt, sender=HubSkillTestAttempt)
    assert len(queries) <= 18
    table = HubSkillTestAttempt._meta.db_table
    assert sum(table in query["sql"] for query in queries) == 1
    assert sorted(loaded) == sorted(ids)

    proposal, _, _ = accept_revision(request)
    assert proposal.input_fingerprint == plan["input_fingerprint"]
    assert proposal.input["resolved"]["overlap_cases"] == chosen
    assert fixtures.generate(revise_principal, proposal)["status"] == "completed"
    provider_stub.assert_awaited_once()
    sent = _failures(provider_stub.await_args.kwargs["messages"])
    assert [(row["id"], row["prompt"]) for row in sent] == [
        (case["id"], case["prompt"]) for case in chosen
    ]


@transactional
@pytest.mark.parametrize("extra", [0, 1])
def test_complete_revision_input_bytes(
    make_source_run,
    revise_request,
    accept_revision,
    revise_principal,
    hub_skill,
    provider_stub,
    no_dispatch,
    extra,
):
    run, failing, _ = make_source_run()
    request = revise_request(run, [failing["id"]])
    plan = fixtures.preview(revise_principal, hub_skill, request)
    room = MAX_ASSIST_INPUT_BYTES - plan["allowance"]["input_bytes"]
    attempt = run.hub_skill_attempts.get(case_id=failing["id"])
    attempt.answer += "é" * (room // 2) + "x" * (room % 2 + extra)
    attempt.save(update_fields=["answer"])
    if extra:
        with pytest.raises(SkillsHubError) as error:
            accept_revision(request)
        assert (error.value.code, error.value.status) == ("payload_too_large", 413)
        assert not HubSkillJob.objects.filter(kind="assist").exists()
        no_dispatch.assert_not_called()
        provider_stub.assert_not_called()
        return

    proposal, _, _ = accept_revision(request)
    assert fixtures.generate(revise_principal, proposal)["status"] == "completed"
    provider_stub.assert_awaited_once()
    messages = provider_stub.await_args.kwargs["messages"]
    assert len(canonical_json(messages).encode()) == MAX_ASSIST_INPUT_BYTES
    assert _failures(messages)[0]["answer"] == attempt.answer


@transactional
def test_revision_output_token_allowance(
    make_source_run,
    revise_request,
    accept_revision,
    revise_principal,
    provider_stub,
    no_dispatch,
):
    run, failing, _ = make_source_run()
    request = revise_request(run, [failing["id"]])
    model = {**request["model"], "max_output_tokens": MAX_ASSIST_OUTPUT_TOKENS + 1}
    with pytest.raises(SkillsHubError) as error:
        accept_revision({**request, "model": model})
    assert (error.value.code, error.value.status) == ("invalid_test_config", 400)
    assert error.value.message == "Assistance permits at most 8192 output tokens."
    no_dispatch.assert_not_called()
    provider_stub.assert_not_called()

    model["max_output_tokens"] = MAX_ASSIST_OUTPUT_TOKENS
    proposal, _, _ = accept_revision({**request, "model": model})
    assert fixtures.generate(revise_principal, proposal)["status"] == "completed"
    provider_stub.assert_awaited_once()
    assert provider_stub.await_args.kwargs["max_tokens"] == MAX_ASSIST_OUTPUT_TOKENS


def _changes(count):
    return [
        {"path": f"references/step-{i}.md", "content": f"Résumé of step {i}."}
        for i in range(count)
    ]


def _sized_revision(size, *, envelope=False):
    output = json.loads(fixtures.revision(_changes(MAX_ASSIST_FILES)))

    def measured_bytes():
        content = canonical_json(output)
        if envelope:
            content = canonical_json({"role": "assistant", "content": content})
        return len(content.encode())

    output["files"][0]["content"] += "x" * (size - measured_bytes())
    assert measured_bytes() == size
    return canonical_json(output)


def test_revision_content_byte_limit(base_files):
    args = {
        "kind": "revise",
        "name": "help-desk",
        "files": base_files,
        "cases": [fixtures.failing_case()],
    }
    content = _sized_revision(MAX_ASSIST_OUTPUT_BYTES)
    output = validate_assist_output(content=content, **args)
    assert output["proposal"]["files"] == [*base_files, *json.loads(content)["files"]]
    oversized = _sized_revision(MAX_ASSIST_OUTPUT_BYTES + 1)
    with pytest.raises(SkillsHubError) as error:
        validate_assist_output(content=oversized, **args)
    assert (error.value.code, error.value.status) == ("assist_output_invalid", 422)


@transactional
@pytest.mark.parametrize(
    "boundary,extra,failure_code",
    [
        ("files", 0, None),
        ("files", 1, "assist_output_invalid"),
        ("message", 0, None),
        ("message", 1, "evidence_limit"),
        ("content", 0, "evidence_limit"),
        ("content", 1, "evidence_limit"),
    ],
)
def test_generated_revision_limits(
    make_source_run,
    revise_request,
    accept_revision,
    revise_principal,
    provider_stub,
    hub_skill,
    user,
    boundary,
    extra,
    failure_code,
):
    run, failing, _ = make_source_run()
    proposal, _, _ = accept_revision(revise_request(run, [failing["id"]]))
    before = hub_skill.drafts.get(user=user).files
    if boundary == "files":
        content = fixtures.revision(_changes(MAX_ASSIST_FILES + extra))
    else:
        # The adapter caps the whole assistant message before content validation.
        content = _sized_revision(
            MAX_ASSIST_OUTPUT_BYTES + extra, envelope=boundary == "message"
        )
    provider_stub.return_value = _response(provider_stub, content)
    result = fixtures.generate(revise_principal, proposal)
    provider_stub.assert_awaited_once()
    proposal.refresh_from_db()
    assert hub_skill.drafts.get(user=user).files == before
    if failure_code:
        assert result["status"] == "failed"
        assert proposal.job.failure_code == failure_code
        assert proposal.proposal is None and proposal.checks is None
        assert proposal.missing_information == []
    else:
        assert result["status"] == "completed"
        changes = json.loads(content)["files"]
        assert proposal.proposal["files"] == [*before, *changes]
        assert proposal.proposal["changed_paths"] == sorted(f["path"] for f in changes)


@transactional
def test_revision_findings_and_review_at_capacity(
    make_source_run,
    revise_request,
    revise_principal,
    hub_skill,
    assist_connection,
    no_dispatch,
    provider_stub,
):
    run, failing, _ = make_source_run()
    fixture = run.snapshot["cases"][0]["fixtures"][0]
    line = fixtures.FAKE_CREDENTIAL + "\n"
    fixture["text"] = line * MAX_OUTBOUND_FINDINGS
    run.save(update_fields=["snapshot"])
    request = revise_request(run, [failing["id"]])
    plan = fixtures.preview(revise_principal, hub_skill, request)
    findings = plan["outbound_findings"]
    assert len(findings) == MAX_OUTBOUND_FINDINGS
    assert len({item["finding_id"] for item in findings}) == MAX_OUTBOUND_FINDINGS
    assert fixtures.FAKE_CREDENTIAL not in json.dumps(findings)
    for number, item in enumerate(findings, start=1):
        assert item["location"] == {
            "kind": "fixture",
            "case_id": failing["id"],
            "fixture_id": fixture["id"],
            "line": number,
        }

    def submit(decisions):
        return create_assist_proposal(
            principal=revise_principal,
            skill_id=hub_skill.pk,
            idempotency_key=uuid4(),
            request={
                **request,
                "expected_input_fingerprint": plan["input_fingerprint"],
                "acknowledge_provider_processing": True,
                "outbound_review": {
                    "fingerprint": plan["input_fingerprint"],
                    "false_positive_secret_findings": decisions,
                },
            },
        )

    decisions = [
        {"finding_id": item["finding_id"], "reason": "Synthetic fixture."}
        for item in findings
    ]
    with pytest.raises(SkillsHubError) as error:
        submit([*decisions, decisions[0]])
    assert (error.value.code, error.value.status) == ("invalid_inventory_review", 400)
    assert error.value.message == "Invalid outbound review."
    no_dispatch.assert_not_called()
    proposal = submit(decisions)
    review = proposal.input["outbound_review"]
    assert len(review["false_positive_secret_findings"]) == MAX_OUTBOUND_FINDINGS

    fixture["text"] += line
    run.save(update_fields=["snapshot"])
    with pytest.raises(SkillsHubError) as error:
        fixtures.preview(revise_principal, hub_skill, request)
    assert (error.value.code, error.value.status) == ("test_input_unsafe", 422)
    no_dispatch.assert_called_once()
    provider_stub.assert_not_called()


@transactional
def test_concurrent_revisions_keep_cases_and_proposals_separate(
    make_source_run,
    revise_request,
    accept_revision,
    revise_principal,
    provider_stub,
    no_dispatch,
    hub_skill,
    user,
):
    run, failed, _ = _source_run(make_source_run, failures=2)
    before = hub_skill.drafts.get(user=user).files
    requests = [revise_request(run, [case["id"]]) for case in failed]
    changes = {case["id"]: file for case, file in zip(failed, _changes(2), strict=True)}
    barrier = Barrier(2, timeout=10)

    def respond(*, messages, **kwargs):
        (failure,) = _failures(messages)
        return _response(provider_stub, fixtures.revision([changes[failure["id"]]]))

    def revise(request):
        close_old_connections()
        try:
            barrier.wait()
            proposal, _, _ = accept_revision(request)
            barrier.wait()  # Both admissions must coexist before either job finishes.
            result = fixtures.generate(revise_principal, proposal)
            assert result["status"] == "completed"
            return proposal.pk
        finally:
            connection.close()

    provider_stub.side_effect = respond
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(revise, request) for request in requests]
        ids = [future.result(timeout=30) for future in futures]
    assert len(set(ids)) == 2
    assert no_dispatch.call_count == 2
    assert {call.kwargs["job_id"] for call in no_dispatch.call_args_list} == set(ids)
    assert provider_stub.await_count == 2
    sent = [
        _failures(call.kwargs["messages"]) for call in provider_stub.await_args_list
    ]
    assert {row["id"]: row["prompt"] for (row,) in sent} == {
        case["id"]: case["prompt"] for case in failed
    }
    proposals = HubSkillAssistProposal.objects.filter(source_run=run).in_bulk()
    assert set(proposals) == set(ids)
    for job_id, case in zip(ids, failed, strict=True):
        proposal = proposals[job_id]
        assert proposal.job.status == "completed"
        assert proposal.selected_case_ids == [case["id"]]
        assert proposal.exposed_source_group_ids == [case["source_group_id"]]
        assert proposal.input["resolved"]["overlap_cases"] == [case]
        change = changes[case["id"]]
        assert proposal.proposal["files"] == [*before, change]
        assert proposal.proposal["changed_paths"] == [change["path"]]
    assert hub_skill.drafts.get(user=user).files == before
