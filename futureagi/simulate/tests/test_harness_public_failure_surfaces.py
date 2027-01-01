"""Leak-surface tests for PLAT-1: L1–L12 customer vs staff isolation and D2 log policy."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HarnessAssembledBundle,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationMessage,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.selectors.held_back import person_failure_message
from simulate.services.harness_failure_attribution import Attribution
from simulate.services.harness_fit import adaptation_failure
from simulate.services.harness_provider import serialize_job
from simulate.services.harness_readiness.report import _validation
from simulate.services.harness_readiness.rules import _failed_check_excerpt
from simulate.services.harness_versioning.assembly import (
    REPORTED_PREFIX,
    reported_excerpt,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    project_terminal_job_onto_run,
)
from simulate.services.hosted_harness_conversation import serialize_conversation
from simulate.services.hosted_harness_ingestion import _apply_receipt_to_call
from simulate.services.sandbox_logs import build_job_sandbox_logs

pytestmark = pytest.mark.django_db

POISON_SECRET = "sk-my-anthropic-api-key-XXXXXXXX"
POISON_PATH = "/work/source/x.py"
POISON_MODULE = "fi.alk.harness.foo"
POISON_TRACEBACK = "Traceback"
POISON_TOKENS = (POISON_SECRET, POISON_PATH, POISON_MODULE, POISON_TRACEBACK)

POISON_TEXT = (
    "Traceback (most recent call last):\n"
    '  File "/work/source/x.py", line 12, in <module>\n'
    "    from fi.alk.harness.foo import boom\n"
    "RuntimeError: sk-my-anthropic-api-key-XXXXXXXX exploded"
)


def _assert_clean_for_customer(payload):
    dumped = json.dumps(payload, default=str)
    for token in POISON_TOKENS:
        assert token not in dumped, f"Customer payload leaked {token!r}: {dumped}"


def _assert_present_for_staff(payload):
    dumped = json.dumps(payload, default=str)
    for token in POISON_TOKENS:
        assert token in dumped, f"Staff payload missing {token!r}: {dumped}"


def _assert_staff_debug_without_secret(payload):
    """Staff receives internal debugging context while secrets stay redacted at read time."""
    dumped = json.dumps(payload, default=str)
    for token in (POISON_PATH, POISON_MODULE, POISON_TRACEBACK):
        assert token in dumped, f"Staff payload missing {token!r}: {dumped}"
    assert POISON_SECRET not in dumped, f"Staff payload leaked secret: {dumped}"
    assert "[REDACTED]" in dumped, f"Staff payload missing redaction marker: {dumped}"


def _make_failed_job_and_attempt(
    organization, workspace, *, run_test=None, execution=None
):
    deadline = timezone.now() + timedelta(hours=1)
    raw_failure = {
        "domain": "infrastructure",
        "stage": "validating_environment",
        "code": "guest_crashed",
        "message": POISON_TEXT,
        "evidence_source": "platform",
        "public_code": "internal_error",
        "details": {
            "guest_log_tail": POISON_TEXT,
            "harness_failure": {"domain": "harness", "message": POISON_TEXT},
        },
    }
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        test_execution=execution,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.FAILED,
        current_stage="failed",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        failure=raw_failure,
        payload={
            "source": {"kind": "git", "url": "https://github.com/acme/bot"},
            "agent": {"connector": "chat"},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": {},
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        state=HostedHarnessAttempt.State.FAILED,
        provider_ref="e2b-sandbox-internal-id-999",
        diagnostics_object_key="diagnostics/org/job/attempt.json",
        diagnostics_sha256="a" * 64,
        diagnostics_size=512,
        diagnostics_final=True,
        diagnostics_error=POISON_TEXT,
        terminal_stage="failed",
        terminal_failure=raw_failure,
        failure_attribution=Attribution.PLATFORM_INTERNAL,
        failure_signature="0123456789abcdef",
        incident_ref="HX-7Q2M9KDA",
    )
    return job, attempt


# L1: status.failure hidden for customers; public_failure present; staff sees both.
def test_l1_status_failure_isolated_for_customer_and_visible_for_staff(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)

    customer = serialize_job(job, audience="customer")
    staff = serialize_job(job, audience="staff")

    assert customer["status"]["failure"] is None
    assert customer["status"]["public_failure"]["attribution"] == "platform_internal"
    assert customer["status"]["public_failure"]["incident_ref"] == "HX-7Q2M9KDA"
    assert customer["status"]["public_failure"]["charge_waived"] is True
    _assert_clean_for_customer(customer["status"])

    assert staff["status"]["failure"] is not None
    assert staff["status"]["public_failure"] is not None
    _assert_staff_debug_without_secret(staff["status"]["failure"])


# L2: runtime.sandbox_id and diagnostics.{object_key,error,sha256} omitted for customers.
def test_l2_runtime_diagnostics_and_sandbox_id_omitted_for_customer(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)

    customer = serialize_job(job, audience="customer")
    staff = serialize_job(job, audience="staff")

    assert "sandbox_id" not in customer["runtime"]
    diag_c = customer["runtime"].get("diagnostics", {})
    assert "object_key" not in diag_c
    assert "error" not in diag_c
    assert "sha256" not in diag_c
    _assert_clean_for_customer(customer["runtime"])

    assert staff["runtime"]["sandbox_id"] == "e2b-sandbox-internal-id-999"
    assert (
        staff["runtime"]["diagnostics"]["object_key"]
        == "diagnostics/org/job/attempt.json"
    )
    assert staff["runtime"]["diagnostics"]["sha256"] == "a" * 64
    _assert_staff_debug_without_secret(staff["runtime"]["diagnostics"]["error"])


# L3: events[].payload allowlisted; terminal failure replaced; log events sanitized.
def test_l3_events_allowlisted_terminal_replaced_and_logs_sanitized(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, attempt = _make_failed_job_and_attempt(organization, workspace)
    now = timezone.now()
    HostedHarnessEvent.objects.create(
        attempt=attempt,
        event_id="evt-internal",
        sequence=1,
        stage="running",
        event_type="world_unhealthy",
        payload={"message": POISON_TEXT},
        digest="sha256:" + "1" * 64,
        accepted=True,
        emitted_at=now,
    )
    HostedHarnessEvent.objects.create(
        attempt=attempt,
        event_id="evt-log",
        sequence=2,
        stage="running",
        event_type="log",
        payload={"level": "error", "message": POISON_TEXT},
        digest="sha256:" + "2" * 64,
        accepted=True,
        emitted_at=now,
    )
    HostedHarnessEvent.objects.create(
        attempt=attempt,
        event_id="evt-scenario",
        sequence=3,
        stage="running",
        event_type="scenario_started",
        payload={"scenario_key": "case-1", "debug": POISON_TEXT},
        digest="sha256:" + "9" * 64,
        accepted=True,
        emitted_at=now,
    )
    HostedHarnessEvent.objects.create(
        attempt=attempt,
        event_id="evt-terminal",
        sequence=4,
        stage="failed",
        event_type="terminal",
        payload={
            "stage": "failed",
            "failure": job.failure,
            "message": POISON_TEXT,
            "details": {"raw": POISON_TEXT},
        },
        digest="sha256:" + "3" * 64,
        accepted=True,
        emitted_at=now,
    )

    customer = serialize_job(job, audience="customer")
    staff = serialize_job(job, audience="staff")

    customer_types = [e["type"] for e in customer["events"]]
    assert "world_unhealthy" not in customer_types
    assert "log" in customer_types
    assert "scenario_started" in customer_types
    assert "terminal" in customer_types
    scenario_evt = next(
        e for e in customer["events"] if e["type"] == "scenario_started"
    )
    assert set(scenario_evt["payload"]) == {"scenario_key"}
    terminal_evt = next(e for e in customer["events"] if e["type"] == "terminal")
    assert set(terminal_evt["payload"]) <= {"stage", "reason", "failure"}
    _assert_clean_for_customer(customer["events"])

    staff_types = [e["type"] for e in staff["events"]]
    assert "world_unhealthy" in staff_types
    _assert_staff_debug_without_secret(staff["events"])


# L4: receipts[] failure.message replaced by C4 sentence + strict allowlist on failure keys.
def test_l4_receipts_failure_message_replaced_with_c4_sentence(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, attempt = _make_failed_job_and_attempt(organization, workspace)
    job.scenario_count = 2
    job.save(update_fields=["scenario_count", "updated_at"])
    reg = HostedHarnessScenario.objects.create(
        job=job, scenario_key="case-1", name="Case 1"
    )
    reg2 = HostedHarnessScenario.objects.create(
        job=job, scenario_key="case-2", name="Case 2"
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=reg,
        attempt_number=1,
        digest="sha256:" + "4" * 64,
        status="errored",
        body={
            "scenario_key": "case-1",
            "status": "errored",
            "failure": {
                "code": "agent_crashed_on_start",
                "message": POISON_TEXT,
                "details": {"stderr": POISON_TEXT},
                "unexpected_internal_key": POISON_TEXT,
            },
        },
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=reg2,
        attempt_number=1,
        digest="sha256:" + "5" * 64,
        status="errored",
        body={
            "scenario_key": "case-2",
            "status": "errored",
            "failure": {
                "code": "check_broken",
                "message": POISON_TEXT,
            },
        },
    )

    customer = serialize_job(job, audience="customer")
    staff = serialize_job(job, audience="staff")

    by_key = {r["scenario_key"]: r for r in customer["receipts"]}
    assert by_key["case-1"]["failure"]["message"] == (
        "Your agent stopped while starting up."
    )
    assert "unexpected_internal_key" not in by_key["case-1"]["failure"]
    assert by_key["case-2"]["failure"]["message"] == (
        "This scenario can't be graded. Fix the scenario's sub-goals."
    )
    _assert_clean_for_customer(customer["receipts"])
    _assert_staff_debug_without_secret(staff["receipts"])


# L5: Conversation builder payloads (tool_result, authoring_activity, turn_interrupted).
def test_l5_conversation_builder_payloads_sanitized_for_customer(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)
    conv = HostedHarnessConversation.objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
    )
    now = timezone.now()
    for seq, kind in enumerate(
        ("tool_result", "authoring_activity", "turn_interrupted"), start=1
    ):
        HostedHarnessConversationEvent.objects.create(
            conversation=conv,
            event_id=f"cevt-{seq}",
            sequence=seq,
            kind=kind,
            stage="validating_environment",
            payload={"output": POISON_TEXT, "detail": POISON_TEXT},
            digest="sha256:" + str(seq) * 64,
            emitted_at=now,
        )
    HostedHarnessConversationMessage.objects.create(
        conversation=conv,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        kind="tool_result",
        state=HostedHarnessConversationMessage.State.COMPLETED,
        stage="validating_environment",
        content=POISON_TEXT,
        payload={"output": POISON_TEXT},
    )

    customer = serialize_conversation(conv, audience="customer")
    staff = serialize_conversation(conv, audience="staff")

    _assert_clean_for_customer(customer["events"])
    _assert_clean_for_customer(customer["messages"])
    _assert_staff_debug_without_secret(staff["events"])
    _assert_staff_debug_without_secret(staff["messages"])


# L6 + D2: Log endpoints drop harness entrypoint & platform-owned logs, replace job failure entry.
def test_l6_d2_sandbox_logs_drop_entrypoint_and_platform_streams_and_replace_failure(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, attempt = _make_failed_job_and_attempt(organization, workspace)
    fake_diag = {
        "sandbox_id": "e2b-sandbox-internal-id-999",
        "exit_code": 78,
        "entrypoint_log": f"=== Step: Authoring ===\n{POISON_TEXT}\n",
        "process_logs": (
            f"===== build: /work/logs/world-db.log =====\n{POISON_TEXT}\n"
            f"===== build: /work/logs/tool-proxy.log =====\n{POISON_TEXT}\n"
            f"===== build: /work/logs/agent-learning-run.log =====\n{POISON_TEXT}\n"
            f"===== build: /work/logs/agent-report-eval.log =====\n{POISON_TEXT}\n"
            f"===== run: /work/worlds/w1/logs/runner.log =====\n{POISON_TEXT}\n"
            f"===== build: /work/authoring/server.log =====\n{POISON_TEXT}\n"
            f"===== build: /work/logs/agent.log =====\nAgent booted cleanly\n{POISON_TEXT}\n"
        ),
    }

    with patch(
        "simulate.services.sandbox_logs._load_cached_diagnostics",
        return_value=fake_diag,
    ):
        customer = build_job_sandbox_logs(job, scope="build", audience="customer")
        staff = build_job_sandbox_logs(job, scope="build", audience="staff")

    customer_step_names = [s["name"].lower() for s in customer["steps"]]
    assert not any("world-db" in n for n in customer_step_names)
    assert not any("tool-proxy" in n for n in customer_step_names)
    assert not any("agent-learning" in n for n in customer_step_names)
    assert not any("agent-report" in n for n in customer_step_names)
    assert not any("runner.log" in n for n in customer_step_names)
    assert not any("server.log" in n for n in customer_step_names)
    assert not any("authoring" in n for n in customer_step_names)
    assert any("agent.log" in n for n in customer_step_names)
    assert customer["sandbox_id"] == ""
    _assert_clean_for_customer(customer)

    staff_step_names = [s["name"].lower() for s in staff["steps"]]
    assert any("world-db" in n for n in staff_step_names)
    assert any("authoring" in n for n in staff_step_names)
    assert staff["sandbox_id"] == "e2b-sandbox-internal-id-999"
    # Staff sees internal paths, ALK module paths, and tracebacks (secrets are
    # still defense-in-depth redacted by sandbox_logs).
    staff_dumped = json.dumps(staff, default=str)
    for staff_token in (POISON_PATH, POISON_MODULE, POISON_TRACEBACK):
        assert staff_token in staff_dumped

    # P3: Expired-logs path also strips sandbox_id for non-staff viewers.
    attempt.diagnostics_captured_at = timezone.now() - timedelta(days=90)
    attempt.save(update_fields=["diagnostics_captured_at", "updated_at"])
    expired_customer = build_job_sandbox_logs(job, scope="build", audience="customer")
    expired_staff = build_job_sandbox_logs(job, scope="build", audience="staff")
    assert expired_customer["unavailable_reason"] == "expired"
    assert expired_customer["sandbox_id"] == ""
    assert expired_staff["sandbox_id"] == "e2b-sandbox-internal-id-999"


# L7: CallExecution.error_message gets the C4 public sentence.
def test_l7_call_execution_error_message_uses_public_sentence(
    organization, workspace, settings
):
    run_test = RunTest.objects.create(
        name="L7 Run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="S1", source="test", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run_test, status="running")
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    job, _attempt = _make_failed_job_and_attempt(
        organization, workspace, run_test=run_test, execution=execution
    )
    allocation = HostedHarnessScenario.objects.create(
        job=job, scenario_key="case-l7", name="Case L7", call_execution=call
    )
    body = {
        "scenario_key": "case-l7",
        "status": "errored",
        "failure": {"code": "agent_crashed_on_start", "message": POISON_TEXT},
    }

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    _apply_receipt_to_call(allocation, body)
    call.refresh_from_db()
    assert call.error_message == "Your agent stopped while starting up."
    _assert_clean_for_customer(call.error_message)

    # Receipt/grading codes (check_broken, actor_missing) get accurate copy instead of
    # misleading "Something went wrong on our side".
    _apply_receipt_to_call(
        allocation,
        {
            "scenario_key": "case-l7",
            "status": "errored",
            "failure": {"code": "check_broken", "message": POISON_TEXT},
        },
    )
    call.refresh_from_db()
    assert (
        call.error_message
        == "This scenario can't be graded. Fix the scenario's sub-goals."
    )
    _assert_clean_for_customer(call.error_message)

    _apply_receipt_to_call(
        allocation,
        {
            "scenario_key": "case-l7",
            "status": "errored",
            "failure": {"code": "actor_missing", "message": POISON_TEXT},
        },
    )
    call.refresh_from_db()
    assert (
        call.error_message
        == "Inconclusive: an actor required by this scenario couldn't participate."
    )
    _assert_clean_for_customer(call.error_message)

    _apply_receipt_to_call(
        allocation,
        {
            "scenario_key": "case-l7",
            "status": "errored",
            "failure": {
                "domain": "simulator",
                "code": "evidence_missing",
                "message": POISON_TEXT,
            },
        },
    )
    call.refresh_from_db()
    assert (
        call.error_message
        == "This trial couldn't be scored because required tool evidence wasn't captured."
    )
    _assert_clean_for_customer(call.error_message)

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
    _apply_receipt_to_call(allocation, body)
    call.refresh_from_db()
    _assert_present_for_staff(call.error_message)


# L8: CallExecution.ended_reason & TestExecution.error_reason get the public sentence.
def test_l8_ended_reason_and_error_reason_use_public_sentence(
    organization, workspace, settings, auth_client
):
    run_test = RunTest.objects.create(
        name="L8 Run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="S1", source="test", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run_test, status="running")
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    job, _attempt = _make_failed_job_and_attempt(
        organization, workspace, run_test=run_test, execution=execution
    )

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    with patch("simulate.services.harness_versioning.validation.on_terminal"):
        project_terminal_job_onto_run(job, timezone.now())

    call.refresh_from_db()
    execution.refresh_from_db()
    assert "HX-7Q2M9KDA" in (call.ended_reason or "")
    assert "HX-7Q2M9KDA" in (execution.error_reason or "")
    _assert_clean_for_customer(call.ended_reason)
    _assert_clean_for_customer(execution.error_reason)

    # The call's panel shows the outcome reason, so it says why too.
    row = _served_call(auth_client, execution)
    assert row["outcome"] == "error"
    assert row["outcome_reason"] == execution.error_reason


def _served_call(auth_client, execution):
    response = auth_client.get(f"/simulate/v3/test-executions/{execution.id}/calls/")
    assert response.status_code == 200, response.content
    [row] = response.json()["results"]
    return row


def _cut_off_call(organization, workspace, ended_reason, error_reason):
    """A call its run cut off, as the terminal projection stores it."""
    run_test = RunTest.objects.create(
        name="L8 stored run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="S1", source="test", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.FAILED,
        error_reason=error_reason,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        ended_reason=ended_reason,
    )
    return run_test, execution, call


# A run from before public sentences, or with them switched off, kept the raw text.
@pytest.mark.parametrize("raw", [POISON_TEXT, f"The run failed.\n{POISON_PATH}: boom"])
def test_l8_a_stored_raw_reason_is_not_shown_on_the_call(
    organization, workspace, auth_client, raw
):
    _run_test, execution, _call = _cut_off_call(organization, workspace, raw, raw)

    row = _served_call(auth_client, execution)

    assert row["outcome"] == "error"
    assert row["outcome_reason"] is None


# A re-run that fails clears the run's own reason; the call it cut off still has one.
# A provider's code is not a reason.
@pytest.mark.parametrize(
    ("ended_reason", "shown"),
    [
        ("We've logged it as HX-7Q2M9KDA. Retrying usually works.", True),
        ("assistant-ended-call", False),
    ],
)
def test_l8_a_failed_re_run_says_why_on_the_call_it_cut_off(
    organization, workspace, auth_client, ended_reason, shown
):
    run_test, execution, call = _cut_off_call(
        organization, workspace, ended_reason, None
    )
    job, _attempt = _make_failed_job_and_attempt(
        organization, workspace, run_test=run_test, execution=execution
    )
    HostedHarnessScenario.objects.create(
        job=job, scenario_key="case-l8", name="Case L8", call_execution=call
    )

    row = _served_call(auth_client, execution)
    assert row["outcome"] == "error"
    assert row["outcome_reason"] == (ended_reason if shown else None)


# L9: person_failure_message uses public_failure.message (no raw fallback, no guest suffix).
def test_l9_person_failure_message_drops_raw_fallback_and_suffix(settings):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    raw_failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "agent_exited_before_ready",
        "message": f"We couldn't run this agent version in its environment: {POISON_TEXT}",
    }
    customer_msg = person_failure_message(raw_failure, audience="customer")
    staff_msg = person_failure_message(raw_failure, audience="staff")

    assert customer_msg == "Your agent stopped while starting up."
    _assert_clean_for_customer(customer_msg)
    _assert_present_for_staff(staff_msg)


# L10: Environment connect.failure / adaptation_failure returns public_failure for customers.
def test_l10_adaptation_failure_uses_public_failure_for_customer(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)

    customer_fail = adaptation_failure(job, audience="customer")
    staff_fail = adaptation_failure(job, audience="staff")

    assert customer_fail["attribution"] == "platform_internal"
    assert customer_fail["incident_ref"] == "HX-7Q2M9KDA"
    _assert_clean_for_customer(customer_fail)
    _assert_staff_debug_without_secret(staff_fail)


# L11: Readiness excerpt hides REPORTED_PREFIX and raw ALK text from customers.
def test_l11_readiness_excerpt_hides_sandbox_prefix_and_alk_text_from_customer(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)

    customer_excerpt = reported_excerpt(job.failure, audience="customer")
    staff_excerpt = reported_excerpt(job.failure, audience="staff")
    assert REPORTED_PREFIX not in customer_excerpt
    _assert_clean_for_customer(customer_excerpt)
    assert staff_excerpt.startswith(REPORTED_PREFIX)
    _assert_present_for_staff(staff_excerpt)

    bundle = HarnessAssembledBundle(
        state=HarnessAssembledBundle.State.FAILED,
        error={
            "code": "authoring_runtime_validation_failed",
            "source": "validation",
            "message": POISON_TEXT,
            "excerpt": f"{REPORTED_PREFIX}{POISON_TEXT}",
            "public_message": "Your agent stopped while starting up.",
        },
    )
    cust_rule_excerpt = _failed_check_excerpt(bundle, audience="customer")
    staff_rule_excerpt = _failed_check_excerpt(bundle, audience="staff")
    assert cust_rule_excerpt == "Your agent stopped while starting up."
    assert REPORTED_PREFIX not in cust_rule_excerpt
    _assert_clean_for_customer(cust_rule_excerpt)
    assert staff_rule_excerpt.startswith(REPORTED_PREFIX)
    _assert_present_for_staff(staff_rule_excerpt)

    pairing = SimpleNamespace(environment=job, agent_version=None)
    with (
        patch(
            "simulate.services.harness_readiness.report.validation.live_validation",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_readiness.report.certified", return_value=False
        ),
        patch(
            "simulate.services.harness_readiness.report.validation.failed_check",
            return_value=True,
        ),
        patch(
            "simulate.services.harness_readiness.report.pair_failed_fix",
            return_value=None,
        ),
    ):
        cust_val = _validation(pairing, bundle, audience="customer")
        staff_val = _validation(pairing, bundle, audience="staff")

    assert cust_val["error"]["excerpt"] == "Your agent stopped while starting up."
    _assert_clean_for_customer(cust_val)
    assert staff_val["error"]["excerpt"].startswith(REPORTED_PREFIX)
    _assert_present_for_staff(staff_val)


# L12: 4xx HostedHarnessError body spread order prevents details from overriding error/message/retryable.
def test_l12_hosted_harness_error_spread_order():
    exc = HostedHarnessError(
        "invalid_request",
        "Request was rejected.",
        status_code=400,
        retryable=False,
        details={"error": "hijacked", "message": POISON_TEXT, "retryable": True},
    )
    body = exc.as_dict()
    assert body["error"] == "invalid_request"
    assert body["message"] == "Request was rejected."
    assert body["retryable"] is False
    _assert_clean_for_customer(body)


def test_coding_agent_retrieve_keeps_fixed_failure_contract_when_flag_enabled(
    organization, workspace, settings
):
    from simulate.selectors.held_back import coding_agent_run

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)
    raw = serialize_job(job, audience="staff")
    projected = coding_agent_run(raw)
    assert projected["status"]["failure"]["domain"] == "infrastructure"
    assert projected["status"]["failure"]["stage"] == "validating_environment"
    assert projected["status"]["failure"]["code"] == "guest_crashed"
    _assert_clean_for_customer(projected["status"]["failure"])


def test_l10_compose_unsupported_on_completed_adaptation_is_outside_scope_without_retry(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, _attempt = _make_failed_job_and_attempt(organization, workspace)
    job.state = HostedHarnessJob.State.COMPLETED
    job.failure = None
    job.payload = {
        **(job.payload or {}),
        "metadata": {
            **((job.payload or {}).get("metadata") or {}),
            "adaptation_result": {
                "compose": {
                    "code": "compose_unsupported",
                    "message": "the agent reaches no environment tool",
                }
            },
        },
    }
    job.save(update_fields=["state", "failure", "payload"])
    customer_fail = adaptation_failure(job, audience="customer")
    assert customer_fail is not None
    assert customer_fail["attribution"] == "outside_scope"
    assert customer_fail["code"] == "compose_unsupported"
    assert customer_fail["actions"] == ["contact_support"]
    assert customer_fail["retryable"] is False
    assert "Retrying usually works." not in customer_fail["message"]


def test_l4_receipt_sanitizes_unsafe_code_and_stage_values(
    organization, workspace, settings
):
    from simulate.services.harness_provider import _sanitize_customer_receipt

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    sanitized = _sanitize_customer_receipt(
        {
            "scenario_key": "case-1",
            "failure": {
                "domain": "eval",
                "stage": f"bad stage {POISON_TEXT}",
                "code": f"evil prose {POISON_TEXT}",
                "retryable": "not-a-bool",
                "internal_secret": POISON_TEXT,
            },
        }
    )
    assert "stage" not in sanitized["failure"]
    assert "code" not in sanitized["failure"]
    assert "retryable" not in sanitized["failure"]
    assert "internal_secret" not in sanitized["failure"]
    assert sanitized["failure"]["domain"] == "eval"
    _assert_clean_for_customer(sanitized)


def test_l1_stale_attempt_does_not_bleed_into_retried_job_status(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, attempt = _make_failed_job_and_attempt(organization, workspace)
    attempt.failure_attribution = Attribution.PLATFORM_INTERNAL
    attempt.incident_ref = "HX-7Q2M9KDA"
    attempt.terminal_failure = {
        "code": "sandbox_disappeared",
        "public_code": "internal_error",
        "evidence_source": "platform",
    }
    attempt.save(
        update_fields=["failure_attribution", "incident_ref", "terminal_failure"]
    )
    # Simulate retry cycle 2 failing at launch before creating attempt 2
    job.payload = {
        **(job.payload or {}),
        "metadata": {
            **((job.payload or {}).get("metadata") or {}),
            "attempt_cycle_start": 2,
        },
    }
    job.failure = {"code": "github_repo_not_found", "message": "repo gone"}
    job.save(update_fields=["payload", "failure"])

    serialized = serialize_job(job, audience="customer")
    pub = serialized["status"]["public_failure"]
    assert pub is not None
    assert pub["attribution"] == "user_actionable"
    assert pub["code"] == "source_unreachable"
    assert pub["incident_ref"] is None
    assert pub["charge_waived"] is False


def test_gateway_exit_78_tool_not_bound_renders_public_failure_and_summary(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.harness_failure_attribution import (
        parse_guest_failure_record,
        public_failure,
    )
    from simulate.services.hosted_harness_gateway import (
        FailureCause,
        HostedHarnessGateway,
    )

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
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
        payload={
            "source": {"kind": "git", "url": "https://github.com/acme/bot"},
            "agent": {"connector": "chat"},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": {},
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        provider_ref="sbx-tool-not-bound",
    )
    record = parse_guest_failure_record(
        json.dumps(
            {
                "schema_version": 2,
                "cause": "tool_not_bound",
                "reason": {
                    "code": "tool_not_bound",
                    "owner": "source",
                    "candidates": ["src/tools.ts"],
                },
                "tools": [
                    {
                        "name": "verify_requester",
                        "binding": "factory_created",
                        "path": "src/tools.ts",
                        "line": 12,
                    }
                ],
            }
        ).encode("utf-8")
    )
    assert record is not None

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": (
                "RuntimeValidationError: Every tool call stopped before the world ran it. "
                "verify_requester: factory-created (createTools in src/tools.ts:12)"
            ),
            "process_logs": "",
            "failure_cause": record,
        },
    )
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att, **kw: job)
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch("simulate.services.harness_versioning.assembly.mark_failed"),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["cause"] == FailureCause.TOOL_NOT_BOUND
    assert attempt.failure_attribution == Attribution.USER_ACTIONABLE

    job.state = HostedHarnessJob.State.FAILED
    job.failure = attempt.terminal_failure
    job.save(update_fields=["state", "failure"])

    pub = public_failure(job, attempt=attempt)
    assert pub is not None
    assert pub["attribution"] == "user_actionable"
    assert pub["code"] == "tool_not_bound"
    assert "verify_requester" in pub["message"]
    assert "src/tools.ts:12" in pub["message"]
    assert "start the agent on your own machine" not in pub["message"].lower()

    customer_serialized = serialize_job(job, audience="customer")
    assert customer_serialized["status"]["public_failure"]["code"] == "tool_not_bound"
    assert customer_serialized["status"]["failure_summary"] is None

    staff_serialized = serialize_job(job, audience="staff")
    summary = staff_serialized["status"]["failure_summary"]
    assert summary is not None
    assert summary["owner"] == "agent_code"
    assert "Supported agents" in summary["action_hint"]


def test_agent_preflight_failed_exposes_derived_attribution():
    from simulate.services.harness_agent_versions import (
        preflight_failure_attribution,
        refuse_rejected_values,
    )

    assert (
        preflight_failure_attribution({"error": None, "missing": ["OPENAI_API_KEY"]})
        == "user_actionable"
    )
    assert (
        preflight_failure_attribution({"error": "preflight_error"})
        == "platform_internal"
    )
    assert preflight_failure_attribution(None) == "user_actionable"

    runtime = SimpleNamespace(agent_version_id=uuid4())
    with (
        patch(
            "simulate.services.harness_agent_versions.stored_version_values",
            return_value={},
        ),
        patch(
            "simulate.services.harness_agent_versions.rejected_value_names",
            return_value=["OPENAI_API_KEY"],
        ),
        patch(
            "simulate.services.harness_agent_versions.version_definition_id",
            return_value=str(uuid4()),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            refuse_rejected_values(runtime)

    body = exc_info.value.as_dict()
    assert exc_info.value.status_code == 422
    assert body["error"] == "agent_preflight_failed"
    assert body["attribution"] == "user_actionable"


@pytest.mark.parametrize(
    ("run_preflight_side_effect", "expected_attribution"),
    [
        (
            (
                False,
                {
                    "missing": ["OPENAI_API_KEY"],
                    "invalid": [],
                    "rejected": [],
                    "checks": [],
                    "error": None,
                },
            ),
            "user_actionable",
        ),
        (RuntimeError("boom"), "platform_internal"),
    ],
)
def test_creation_preflight_failure_includes_attribution(
    organization, workspace, run_preflight_side_effect, expected_attribution
):
    from simulate.services.harness_agent_versions import check_creation_credentials

    submitted = SimpleNamespace(
        secret_set=SimpleNamespace(env={}),
        provider_secrets={},
    )
    payload = {
        "source": {"kind": "archive", "archive_artifact_id": "src-1"},
        "agent": {"connector": "chat", "config": {}, "secret_refs": {}},
    }
    patch_kw = (
        {"side_effect": run_preflight_side_effect}
        if isinstance(run_preflight_side_effect, Exception)
        else {"return_value": run_preflight_side_effect}
    )
    with (
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=([], []),
        ),
        patch(
            "simulate.services.harness_agent_versions._run_preflight",
            **patch_kw,
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            check_creation_credentials(
                organization,
                payload,
                submitted,
                ([], [], 1, ["OPENAI_API_KEY"], [], []),
                workspace=workspace,
            )

    body = exc_info.value.as_dict()
    assert exc_info.value.status_code == 422
    assert body["error"] == "agent_preflight_failed"
    assert body["attribution"] == expected_attribution
