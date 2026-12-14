"""Run verdicts and Debug failures distinguish hosted faults from agent failures."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.eval_config import SimulateEvalConfig

pytestmark = pytest.mark.django_db


@pytest.fixture
def run(organization, workspace):
    run_test = RunTest.objects.create(
        name="Refund run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    return TestExecution.objects.create(run_test=run_test, status="completed"), scenario


@pytest.fixture
def hosted(run, organization, workspace):
    execution, _ = run
    return _hosted_job(execution, organization, workspace)


def _hosted_job(execution, organization, workspace):
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=execution.run_test,
        test_execution=execution,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
    )
    return job, attempt


def _call(run, *, status="completed", metadata=None, eval_outputs=None):
    execution, scenario = run
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=status,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=30,
        call_metadata=metadata or {},
        eval_outputs=eval_outputs or {},
    )


@pytest.mark.parametrize(
    ("receipt_status", "failure", "expected"),
    [
        ("errored", {"domain": "world", "code": "evidence_unmeasured"}, 0),
        ("errored", None, 0),
        ("errored", {"domain": "agent", "code": "agent_stalled"}, 1),
        # Legacy sealed receipts can retain `failed` after their call is graded `errored`.
        ("failed", {"domain": "world", "code": "evidence_unmeasured"}, 0),
    ],
    ids=["world", "unattributed", "agent", "legacy-world-graded-after-seal"],
)
def test_hosted_errors_only_count_against_the_agent_when_attributed(
    auth_client, run, hosted, receipt_status, failure, expected
):
    execution, _ = run
    job, attempt = hosted
    body = {"status": receipt_status}
    if failure is not None:
        body["failure"] = failure
    call = _call(
        run,
        status="failed",
        metadata={"harness_outcome_status": "errored", "hosted_harness_receipt": body},
    )
    registration = HostedHarnessScenario.objects.create(
        job=job, scenario_key="refund", call_execution=call
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=registration,
        attempt_number=1,
        digest="sha256:" + "0" * 64,
        status=receipt_status,
        body=body,
    )

    kpis = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    analytics = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )
    listed = auth_client.get(f"/simulate/run-tests/{execution.run_test_id}/executions/")

    assert kpis.status_code == 200, kpis.content
    assert kpis.json()["failing_calls"] == expected
    assert analytics.status_code == 200, analytics.content
    assert listed.status_code == 200, listed.content
    [row] = listed.json()["results"]
    assert row["outcome_failed"] == row["scored"] == expected
    assert row["outcome_errored"] == 1 - expected
    verdict = "failed" if expected else "no_score"
    assert (
        analytics.json()["summary"]["outcome_status"]
        == row["outcome_status"]
        == verdict
    )


def test_skipped_scenarios_still_count_but_user_stops_do_not(auth_client, run):
    execution, _ = run
    _call(run, status="cancelled", metadata={"harness_outcome_status": "skipped"})
    _call(run, status="cancelled")

    response = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")

    assert response.status_code == 200, response.content
    assert response.json()["failing_calls"] == 1


def test_analytics_summary_keeps_a_plain_failed_call_in_the_run_verdict(
    auth_client, organization, run
):
    execution, _ = run
    template = EvalTemplate.objects.create(
        name="Gate",
        config={"output": "Pass/Fail"},
        organization=organization,
        output_type_normalized="pass_fail",
    )
    gate = SimulateEvalConfig.objects.create(
        name="Gate", eval_template=template, run_test=execution.run_test
    )
    for _ in range(14):
        _call(
            run,
            eval_outputs={str(gate.id): {"status": "completed", "output": "Passed"}},
        )
    _call(run, status="failed")

    kpis = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    analytics = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )

    assert kpis.status_code == 200, kpis.content
    assert analytics.status_code == 200, analytics.content
    summary = analytics.json()["summary"]
    assert summary["outcomes"]["passed"] == 14
    assert summary["outcomes"]["error"] == 1
    assert summary["outcome_status"] == "failed"
    assert kpis.json()["failing_calls"] == 1


def _seal(
    run, hosted, key, domain, *, sealed="errored", allocated=False, scenario=None
):
    job, attempt = hosted
    body = {"status": sealed}
    if domain:
        body["failure"] = {"domain": domain}
    metadata = {
        "harness_outcome_status": "passed" if sealed == "passed" else "errored",
        "hosted_harness_receipt": body,
    }
    call = _call(run, metadata=metadata)
    scenario = scenario or HostedHarnessScenario.objects.create(
        job=job, scenario_key=key, call_execution=None if allocated else call
    )
    allocation = (
        HostedHarnessExecution.objects.create(
            job=job,
            source_scenario=scenario,
            execution_key=key,
            trial_index=1,
            call_execution=call,
        )
        if allocated
        else None
    )
    receipt = HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=scenario,
        execution=allocation,
        attempt_number=attempt.attempt_number,
        digest="sha256:" + "1" * 64,
        status=sealed,
        body=body,
    )
    return call, receipt


def test_persisted_health_and_grading_agree_for_each_call(
    run, hosted, organization, workspace
):
    from django.db.models import F

    from simulate.selectors.debug_failures import failing_call_count
    from simulate.services.run_results_v3_queries import (
        run_calls_queryset,
        trial_calls_queryset,
    )
    from simulate.services.run_results_v3_scan import scan_call_values

    execution, _ = run
    expected = {}
    for domain in (
        "agent",
        "world",
        "environment",
        "simulator",
        "infra",
        None,
        "legacy",
    ):
        call, _ = _seal(
            run,
            hosted,
            str(domain),
            "world" if domain == "legacy" else domain,
            sealed="failed" if domain == "legacy" else "errored",
            allocated=domain in ("infra", "environment"),
        )
        expected[str(call.pk)] = (
            ("failed", False) if domain == "agent" else ("error", True)
        )
        if domain == "world":
            twin = _call(run, metadata=call.call_metadata)
            expected[str(twin.pk)] = ("error", False)
    for status, metadata, raw in [
        ("failed", {}, "error"),
        ("cancelled", {}, "cancelled"),
        ("cancelled", {"harness_outcome_status": "skipped"}, "error"),
    ]:
        expected[str(_call(run, status=status, metadata=metadata).pk)] = (raw, False)
    assert (
        failing_call_count(execution) == 4
    )  # agent, unlinked twin, transport and skipped

    def raw_and_grade(qs):
        return {
            str(pk): (raw, exempt)
            for pk, raw, exempt in qs.annotate(
                exempt=F("result_environment_error")
            ).values_list("pk", "result_outcome", "exempt")
        }

    assert raw_and_grade(run_calls_queryset(execution)) == expected
    other_test = RunTest.objects.create(
        name="Other", organization=organization, workspace=workspace
    )
    other_run = TestExecution.objects.create(run_test=other_test, status="completed")
    other_call = _call((other_run, run[1]), metadata=twin.call_metadata)
    cross_suite = trial_calls_queryset(
        {execution.run_test_id: [execution.pk], other_test.pk: [other_run.pk]}
    )
    assert raw_and_grade(cross_suite) == {
        **expected,
        str(other_call.pk): ("error", False),
    }
    scan = scan_call_values(execution, [], call_ids=list(expected))
    assert {
        row["id"]: (row["result_outcome"], row["result_environment_error"])
        for row in scan
    } == expected


def test_run_analytics_excludes_allocated_environment_error_from_grading(
    auth_client, run, hosted
):
    execution, _ = run
    _seal(run, hosted, "pass", None, sealed="passed")
    _seal(run, hosted, "agent", "agent")
    _seal(run, hosted, "environment", "environment", allocated=True)

    response = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )

    assert response.status_code == 200, response.content
    analytics = response.json()
    summary = analytics["summary"]
    assert summary["total"] == 3
    assert summary["outcomes"]["passed"] == 1
    assert summary["outcomes"]["failed"] == 1
    assert summary["outcomes"]["error"] == 1
    assert summary["measured"] == 2
    assert summary["pass_rate"] == 50
    assert analytics["failure_breakdown"] == [
        {"reason": "Evaluation failure", "failures": 1, "share": 100}
    ]


@pytest.mark.parametrize("mixed", [False, True])
def test_graded_breakdown_keeps_health_buckets(auth_client, run, hosted, mixed):
    execution, _ = run
    _seal(run, hosted, "world", "world")
    if mixed:
        _seal(run, hosted, "agent", "agent")
        _seal(run, hosted, "pass", None, sealed="passed")
    analysis = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    ).json()
    summary = analysis["summary"]
    assert {k: summary["outcomes"][k] for k in ("passed", "failed", "error")} == {
        "passed": int(mixed),
        "failed": int(mixed),
        "error": 1,
    }
    assert analysis["failure_breakdown"] == (
        [{"reason": "Evaluation failure", "failures": 1, "share": 100}] if mixed else []
    )
    assert summary["outcome_status"] == ("failed" if mixed else "no_score")
    assert summary["pass_rate"] == (50 if mixed else None)
    row = auth_client.get(
        f"/simulate/run-tests/{execution.run_test_id}/executions/"
    ).json()["results"][0]
    assert (
        row["outcome_failed"],
        row["outcome_errored"],
        row["scored"],
        row["pass_rate"],
    ) == (int(mixed), 1, 2 * int(mixed), 50 if mixed else None)
    assert auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/").json()[
        "failing_calls"
    ] == int(mixed)


def _conversation(job):
    env = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
    env.pk = uuid4()
    env.run_id = uuid4()
    env.idempotency_key = uuid4().hex
    env.test_execution = None
    env.save(force_insert=True)
    job.environment = env
    job.save(update_fields=["environment"])
    return HostedHarnessConversation.objects.create(
        job=env, organization_id=env.organization_id, workspace_id=env.workspace_id
    )


def test_chat_run_list_grades_only_unlinked_errors(run, hosted):
    from rest_framework.test import APIClient

    from simulate.services.hosted_harness_conversation import (
        issue_conversation_capability,
    )
    from simulate.tests.test_hosted_harness_conversation import BASE, _headers

    job, _ = hosted
    conversation = _conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="http://testserver",
        provider_ref="test",
        attempt=None,
        ttl_seconds=600,
    )
    client = APIClient()

    def graded():
        response = client.post(
            f"{BASE}/{conversation.id}/runs/", {}, format="json", **_headers(capability)
        )
        assert response.status_code == 200, response.content
        [row] = response.json()["runs"]
        return row["pass_rate"], row["measured"]

    for key in ("first", "second"):
        _seal(run, hosted, key, None, sealed="passed")
    assert graded() == (100, 2)
    linked, _ = _seal(run, hosted, "world", "world")
    assert graded() == (100, 2)
    _call(run, metadata=linked.call_metadata)
    assert graded() == (66.67, 3)


def test_run_list_trial_pass_rate_excludes_errors(auth_client, run, hosted):
    execution, _ = run

    def shown_rate():
        response = auth_client.get(
            f"/simulate/run-tests/{execution.run_test_id}/executions/"
        )
        assert response.status_code == 200, response.content
        [row] = response.json()["results"]
        return row["trial_pass_rate"]

    for key in ("first", "second"):
        _seal(run, hosted, key, None, sealed="passed")
    assert shown_rate() == 100
    linked, _ = _seal(run, hosted, "world", "world")
    assert shown_rate() == 100
    _call(run, metadata=linked.call_metadata)
    assert shown_rate() == 100


def test_run_list_shown_pass_rate_exempts_only_linked_world_errors(
    auth_client, run, hosted
):
    # The Runs list shows graded_pass_rate, the run page's rate; trial_pass_rate above stays its reliability field.
    execution, _ = run

    def shown_rate():
        response = auth_client.get(
            f"/simulate/run-tests/{execution.run_test_id}/executions/"
        )
        assert response.status_code == 200, response.content
        [row] = response.json()["results"]
        return row["graded_pass_rate"], row["graded_measured"]

    for key in ("first", "second"):
        _seal(run, hosted, key, None, sealed="passed")
    assert shown_rate() == (100, 2)
    linked, _ = _seal(run, hosted, "world", "world")
    # A linked world error does not lower the shown rate.
    assert shown_rate() == (100, 2)
    # The same error on an unlinked call counts as failed, as the run page counts it.
    _call(run, metadata=linked.call_metadata)
    assert shown_rate() == (66.67, 3)


def test_listed_runs_grade_only_their_own_current_attempt(run, hosted):
    from simulate.services.hosted_harness_conversation import conversation_runs
    from simulate.services.run_outcome import (
        receipt_counts,
        receipt_outcome_counts,
        run_outcome,
    )

    execution, scenario = run
    a, _ = hosted
    conversation = _conversation(a)
    _, stale = _seal(run, hosted, "refund", "agent")
    second = HostedHarnessAttempt.objects.create(
        job=a,
        attempt_number=2,
        token_hash="u" * 64,
        fence_hash="g" * 64,
        expires_at=a.deadline_at,
    )
    _seal(
        run,
        (a, second),
        "refund",
        None,
        sealed="passed",
        allocated=True,
        scenario=stale.scenario,
    )
    a.current_attempt_number = 2
    a.save(update_fields=["current_attempt_number"])

    other = TestExecution.objects.create(
        run_test=execution.run_test, status="completed"
    )
    b, first = _hosted_job(other, a.organization, a.workspace)
    b.environment = conversation.job
    b.save(update_fields=["environment"])
    _seal((other, scenario), (b, first), "refund", "agent")

    def check():
        rows = conversation_runs(conversation)["runs"]
        assert {row["run_id"]: (row["measured"], row["pass_rate"]) for row in rows} == {
            str(a.pk): (1, 100),
            str(b.pk): (1, 0),
        }
        tallies = receipt_outcome_counts([a.pk, b.pk])
        for job, rate in ((a, 100), (b, 0)):
            verdict = run_outcome(
                status="completed", counts=receipt_counts(tallies[job.pk])
            )
            assert (verdict["scored"], verdict["pass_rate"]) == (1, rate)

    check()
    # Legacy jobs at zero still own their attempt-one receipts, but not A's.
    b.current_attempt_number = 0
    b.save(update_fields=["current_attempt_number"])
    check()


def test_conversation_and_list_share_current_graded_failures(
    auth_client, run, hosted, django_assert_num_queries
):
    from simulate.services.hosted_harness import update_execution_counts
    from simulate.services.hosted_harness_conversation import (
        conversation_overview,
        conversation_runs,
    )

    execution, _ = run
    job, _ = hosted
    conversation = _conversation(job)
    env = conversation.job
    _seal(run, hosted, "keep", "agent", allocated=True)
    _, replace = _seal(run, hosted, "replace", "agent", allocated=True)
    _seal(run, hosted, "world", "world", allocated=True)
    update_execution_counts(job)
    job.refresh_from_db()
    assert job.failed_count == 3

    def check(expected):
        [listed] = auth_client.get(
            f"/simulate/run-tests/{execution.run_test_id}/executions/"
        ).json()["results"]
        assert listed["outcome_failed"] == expected
        # failed is the raw harness counter; pass_rate, measured and outcome_failed are graded.
        [row] = conversation_runs(conversation)["runs"]
        assert row["failed"] == job.failed_count
        assert (
            conversation_overview(conversation)["recent_runs"][0]["failed"]
            == job.failed_count
        )
        assert row["measured"] == expected
        assert row["pass_rate"] == 0

    from simulate.services.run_outcome import receipt_outcome_counts

    for ids in ([job.pk], [job.pk, env.pk]):
        with django_assert_num_queries(3):
            assert receipt_outcome_counts(ids)[job.pk]["by_status"]["failed"] == 2
    check(2)
    job.payload["metadata"] = {
        "rerun_execution_keys": ["replace"],
        "attempt_cycle_start": 2,
    }
    job.save(update_fields=["payload"])
    update_execution_counts(job)
    job.refresh_from_db()
    assert job.failed_count == 2
    check(1)
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=2,
        token_hash="u" * 64,
        fence_hash="g" * 64,
        expires_at=job.deadline_at,
    )
    replace.attempt = attempt
    replace.attempt_number = 2
    replace.save(update_fields=["attempt", "attempt_number"])
    job.current_attempt_number = 2
    job.save(update_fields=["current_attempt_number"])
    update_execution_counts(job)
    job.refresh_from_db()
    assert job.failed_count == 3
    check(2)
    call = replace.execution.call_execution
    call.deleted = True
    call.save(update_fields=["deleted"])
    check(1)
