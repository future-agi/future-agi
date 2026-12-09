"""A hosted rerun accepts call and scenario events only from its own attempt."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization
from simulate.authentication import HarnessAttemptAuthentication, HarnessAttemptUser
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    TestExecution,
)
from simulate.services import harness_usage, hosted_harness_ingestion as ingestion
from simulate.services.hosted_harness import (
    AttemptCapability,
    HostedHarnessError,
    activate_attempt_capability,
    begin_scenarios,
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
    requeue_unscheduled_run,
    rerun_calls_in_run,
)
from simulate.tests.test_harness_usage import _record, _report
from simulate.tests.test_hosted_harness_channels import BASE, _headers, _payload
from simulate.tests.test_rerun_calls_in_run import (
    BASE_URL,
    _finish,
    _persona,
    finished_run_capability as finished_run_capability,
    workflow as workflow,
)
from simulate.tests.test_run_resume import CALL
from simulate.views.hosted_harness import HostedHarnessAttemptViewSet

pytestmark = pytest.mark.django_db
RunCapability = tuple[HostedHarnessJob, AttemptCapability]


@pytest.fixture
def capability(organization: Organization) -> AttemptCapability:
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=uuid4().hex)
    return register_attempt(job.pk, endpoint_base_url=BASE_URL, provider_ref="sandbox")


def _closed(attempt: HostedHarnessAttempt) -> None:
    HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
        credentials_revoked_through=attempt.attempt_number
    )


@pytest.fixture(params=[False, True], ids=["queued", "registered"])
def ended_cycle(
    request: pytest.FixtureRequest,
) -> Callable[[HostedHarnessAttempt], None]:
    def arrange(attempt: HostedHarnessAttempt) -> None:
        HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
            state=HostedHarnessJob.State.QUEUED,
            current_stage="queued",
            credentials_revoked_through=attempt.attempt_number,
        )
        if request.param:
            register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)

    return arrange


@contextmanager
def _superseded() -> Iterator[None]:
    with TestCase.captureOnCommitCallbacks() as callbacks:
        with pytest.raises(HostedHarnessError) as refused:
            yield
    assert refused.value.status_code == 409
    assert refused.value.code == "attempt_superseded"
    assert not callbacks


def _receipt(
    attempt: HostedHarnessAttempt, key: str, scenario_id: object
) -> dict[str, Any]:
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.pk),
        "attempt_number": attempt.attempt_number,
        "scenario_key": key,
        "scenario_id": str(scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": CALL.copy(),
        "failure": None,
    }
    return {**body, "digest": canonical_digest(body)}


def _post_result(capability: AttemptCapability, body: dict[str, Any]) -> Response:
    path = f"{BASE}/{capability.attempt.pk}/results/"
    request = APIRequestFactory().post(
        path, body, format="json", **_headers(capability)
    )
    match = resolve(path)
    request.resolver_match = match
    response: Response = match.func(request, **match.kwargs)
    return response


def _event(
    attempt: HostedHarnessAttempt, sequence: int, *, scenario: str | None = None
) -> dict[str, Any]:
    payload = (
        {"scenario_key": scenario} if scenario else {"from": None, "to": "running"}
    )
    return {
        "event_id": str(uuid4()),
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.pk),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": timezone.now().isoformat(),
        "stage": "running",
        "type": "scenario_started" if scenario else "stage_changed",
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _selected(job: HostedHarnessJob) -> HostedHarnessExecution:
    selected: HostedHarnessExecution = (
        HostedHarnessExecution.no_workspace_objects.select_related(
            "source_scenario", "call_execution"
        )
        .filter(job=job)
        .earliest("execution_key")
    )
    return selected


def _assert_current(attempt: HostedHarnessAttempt) -> None:
    with transaction.atomic():
        assert ingestion.lock_current_attempt(attempt).pk == attempt.pk


@pytest.mark.usefixtures("workflow")
def test_only_the_new_attempt_is_current_across_two_reruns(
    finished_run_capability: RunCapability,
) -> None:
    job, first = finished_run_capability
    allocation = _selected(job)
    body = _receipt(
        first.attempt, allocation.execution_key, allocation.source_scenario.scenario_id
    )
    response = _post_result(first, body)
    assert response.status_code == 200, response.data
    assert response.data == {"accepted": True, "duplicate": False}
    attempts = [first.attempt]
    for number in (1, 2):
        _assert_current(attempts[-1])
        rerun_calls_in_run(job.test_execution, [allocation.call_execution_id])
        job.refresh_from_db()
        assert job.current_stage == "queued"
        assert job.credentials_revoked_through == job.current_attempt_number == number
        for earlier in attempts:
            with _superseded():
                _assert_current(earlier)
        call = allocation.call_execution
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.PENDING
        capability = register_attempt(job.pk, endpoint_base_url=BASE_URL)
        current = capability.attempt
        job.refresh_from_db()
        assert current.attempt_number == number + 1
        assert job.credentials_revoked_through == number
        for earlier in attempts:
            with _superseded():
                _assert_current(earlier)
        start = _event(current, 1, scenario=allocation.execution_key)
        assert ingestion.ingest_event_batch(current, [start]) == {
            "acked_through_sequence": 1,
            "rejected": [],
        }
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.ONGOING
        body = _receipt(
            current, allocation.execution_key, allocation.source_scenario.scenario_id
        )
        response = _post_result(capability, body)
        assert response.status_code == 200, response.data
        assert response.data == {"accepted": True, "duplicate": False}
        receipt = HostedHarnessReceipt.no_workspace_objects.get(execution=allocation)
        assert receipt.attempt_id == current.pk and receipt.digest == body["digest"]
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED
        if number == 1:
            _finish(current, "completed", "rerun-sandbox")
            TestExecution.no_workspace_objects.filter(pk=job.test_execution_id).update(
                status=TestExecution.ExecutionStatus.COMPLETED
            )
        attempts.append(current)


@pytest.mark.parametrize("bulk", [False, True], ids=["save", "bulk_update"])
@pytest.mark.usefixtures("workflow")
def test_a_stale_job_cannot_lower_the_cutoff(
    finished_run_capability: RunCapability, bulk: bool
) -> None:
    job, capability = finished_run_capability
    stale = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
    assert stale.credentials_revoked_through == 0
    rerun_calls_in_run(job.test_execution, [_selected(job).call_execution_id])
    if bulk:
        HostedHarnessJob.no_workspace_objects.bulk_update(
            [stale], ["credentials_revoked_through"]
        )
    else:
        stale.save()
    job.refresh_from_db()
    assert job.credentials_revoked_through == capability.attempt.attempt_number == 1


@pytest.mark.usefixtures("workflow")
def test_rolling_back_a_rerun_keeps_the_attempt_current(
    finished_run_capability: RunCapability,
) -> None:
    job, first = finished_run_capability
    selected = _selected(job)
    with transaction.atomic():
        queued = rerun_calls_in_run(job.test_execution, [selected.call_execution_id])
        assert queued.credentials_revoked_through == 1
        with _superseded():
            _assert_current(first.attempt)
        transaction.set_rollback(True)
    job.refresh_from_db()
    assert job.credentials_revoked_through == 0
    assert job.state == HostedHarnessJob.State.COMPLETED
    assert not selected.call_execution.snapshots.exists()
    _assert_current(first.attempt)


def test_only_an_accepted_unscheduled_requeue_closes_the_attempt(
    finished_run_capability: RunCapability,
) -> None:
    job, first = finished_run_capability
    assert requeue_unscheduled_run(job) is None
    _assert_current(first.attempt)
    job.state = HostedHarnessJob.State.FAILED
    job.failure = {"code": "scheduler_unavailable"}
    job.save(update_fields=["state", "failure"])
    assert requeue_unscheduled_run(job) is not None
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.credentials_revoked_through == 1
    with _superseded():
        _assert_current(first.attempt)
    assert requeue_unscheduled_run(job) is None


def _authenticated(capability: AttemptCapability) -> HostedHarnessAttempt:
    path = f"{BASE}/{capability.attempt.pk}/events/"
    request = RequestFactory().post(path, **_headers(capability))
    request.resolver_match = resolve(path)
    _, attempt = HarnessAttemptAuthentication().authenticate(request)
    assert isinstance(attempt, HostedHarnessAttempt)
    return attempt


def test_authentication_reports_expiry_first(capability: AttemptCapability) -> None:
    attempt = capability.attempt
    assert _authenticated(capability).pk == attempt.pk
    _closed(attempt)
    with _superseded():
        _authenticated(capability)
    attempt.expires_at = timezone.now() - timedelta(seconds=1)
    attempt.save(update_fields=["expires_at"])
    with pytest.raises(HostedHarnessError) as expired:
        _authenticated(capability)
    assert (expired.value.status_code, expired.value.code) == (401, "attempt_expired")
    with _superseded():
        _assert_current(attempt)


def test_activation_only_extends_a_current_attempt(
    capability: AttemptCapability,
) -> None:
    attempt = capability.attempt
    attempt.state = HostedHarnessAttempt.State.PROVISIONING
    attempt.save(update_fields=["state"])
    active = activate_attempt_capability(capability)
    _closed(attempt)
    with pytest.raises(HostedHarnessError) as refused:
        activate_attempt_capability(active)
    assert refused.value.code == "attempt_capability_activation_invalid"
    attempt.refresh_from_db()
    assert attempt.expires_at == active.attempt.expires_at


def test_events_are_scoped_to_one_job(
    organization: Organization,
    capability: AttemptCapability,
    ended_cycle: Callable[[HostedHarnessAttempt], None],
) -> None:
    first = capability.attempt
    other_job, _ = create_hosted_job(organization, _payload(), idempotency_key="other")
    other = register_attempt(other_job.pk, endpoint_base_url=BASE_URL).attempt
    assert first.attempt_number == other.attempt_number
    key = "shared-scenario"
    for attempt in (first, other):
        provision_scenarios(attempt, {"name": "Support", "personas": [_persona(key)]})
    accepted = ingestion.ingest_event_batch(first, [_event(first, 1, scenario=key)])
    assert accepted == {"acked_through_sequence": 1, "rejected": []}
    ended_cycle(first)
    first.job.refresh_from_db()
    stage = first.job.current_stage
    with _superseded():
        ingestion.ingest_event_batch(first, [_event(first, 2, scenario=key)])
    first.job.refresh_from_db()
    assert first.job.current_stage == stage == "queued"
    assert list(first.events.values_list("sequence", flat=True)) == [1]
    event = _event(other, 1, scenario=key)
    assert ingestion.ingest_event_batch(other, [event]) == accepted
    assert other.events.get().accepted


def test_guest_usage_changes_only_for_a_current_attempt(
    capability: AttemptCapability,
    ended_cycle: Callable[[HostedHarnessAttempt], None],
) -> None:
    attempt = capability.attempt
    first, second = _record(), _record()
    check = {"operation": "check", "action": "text_call"}
    view = HostedHarnessAttemptViewSet.as_view({"post": "usage"})

    def usage(payload: dict[str, Any]) -> Response:
        request = APIRequestFactory().post("/", payload, format="json")
        force_authenticate(request, user=HarnessAttemptUser(attempt), token=attempt)
        response: Response = view(request, pk=attempt.pk)
        return response

    with patch.object(harness_usage, "is_oss", return_value=True):
        assert usage(check).data["allowed"]
        with TestCase.captureOnCommitCallbacks() as callbacks:
            response = usage(_report([first]))
        assert response.status_code == 200 and response.data == {"accepted": True}
        assert len(callbacks) == 1
        attempt.refresh_from_db()
        saved = attempt.usage_report
        assert saved["records"][0]["id"] == first["id"]
        job = attempt.job
        job.refresh_from_db()
        job.payload["metadata"]["usage_limit"] = {"allowed": False}
        job.save(update_fields=["payload"])
        ended_cycle(attempt)
        job.refresh_from_db()
        before = (job.payload, job.limit_reached_at)
        for payload in (check, _report([first, second])):
            with TestCase.captureOnCommitCallbacks() as callbacks:
                response = usage(payload)
            assert response.status_code == 409
            assert response.data["error"] == "attempt_superseded"
            assert not callbacks
    job.refresh_from_db()
    attempt.refresh_from_db()
    assert (job.payload, job.limit_reached_at) == before
    assert attempt.usage_report == saved


def test_scenario_services_map_new_rows_with_replica_reads(
    capability: AttemptCapability,
) -> None:
    attempt = capability.attempt
    keys = ["case-a", "case-b"]
    with (
        override_settings(
            DATABASE_ROUTERS=["tfc.routers.ReadReplicaRouter"],
            READ_REPLICA_OPT_IN=["Row", "CallExecution"],
        ),
        patch("tfc.routers._replica_configured", return_value=True),
    ):
        assert CallExecution.no_workspace_objects.all().db == "replica"
        provision = provision_scenarios(
            attempt, {"name": "Support", "personas": [_persona(key) for key in keys]}
        )
        begun = begin_scenarios(
            attempt,
            {"run_test_id": provision["result"]["run_test_id"], "scenario_keys": keys},
        )
    registrations = attempt.job.scenario_registrations.select_related("call_execution")
    assert {r.scenario_key for r in registrations} == set(keys)
    assert len({r.dataset_row_id for r in registrations}) == len(keys)
    for row in registrations:
        assert row.dataset_row_id is not None
        assert row.call_execution.row_id == row.dataset_row_id
    assert {item["call_execution_id"] for item in begun["result"]["scenarios"]} == {
        str(r.call_execution_id) for r in registrations
    }


def test_scenarios_and_receipts_require_a_current_attempt(
    capability: AttemptCapability,
    ended_cycle: Callable[[HostedHarnessAttempt], None],
) -> None:
    attempt = capability.attempt
    job = attempt.job
    folder = "agents/support"
    job.payload["source"]["subfolder"] = folder
    job.save(update_fields=["payload"])
    provision = {
        "operation": "provision",
        "agent": {"agent": {"extension": {"source": {"subfolder": folder}}}},
        "name": "Support",
        "personas": [_persona("case-a"), _persona("case-b")],
    }
    provision_scenarios(attempt, provision)
    job.refresh_from_db()
    begin = {
        "operation": "begin",
        "run_test_id": str(job.run_test_id),
        "scenario_keys": ["case-a", "case-b"],
    }
    begin_scenarios(attempt, begin)
    job.refresh_from_db()
    a, b = job.scenario_registrations.order_by("scenario_key")
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(job=job)
    body = _receipt(attempt, a.scenario_key, a.scenario_id)
    with TestCase.captureOnCommitCallbacks() as positive:
        for duplicate in (False, True):
            response = _post_result(capability, body)
            assert response.status_code == 200, response.data
            assert response.data == {"accepted": True, "duplicate": duplicate}
    assert positive
    new_body = _receipt(attempt, b.scenario_key, b.scenario_id)
    with transaction.atomic():
        response = _post_result(capability, new_body)
        assert response.status_code == 200, response.data
        assert response.data == {"accepted": True, "duplicate": False}
        transaction.set_rollback(True)
    before = receipts.values().get()
    call = a.call_execution
    call.status = CallExecution.CallStatus.PENDING
    call.save(update_fields=["status"])
    ended_cycle(attempt)
    rows = list(job.scenario_registrations.order_by("pk").values())
    calls = CallExecution.no_workspace_objects.filter(
        test_execution_id=job.test_execution_id
    )
    saved_calls = list(calls.order_by("pk").values())
    job_before = HostedHarnessJob.no_workspace_objects.values().get(pk=job.pk)
    with _superseded():
        provision_scenarios(attempt, provision)
    with _superseded():
        provision_scenarios(attempt, {**provision, "agent": {"agent": {}}})
    with _superseded():
        begin_scenarios(attempt, begin)
    for payload in (body, new_body):
        with TestCase.captureOnCommitCallbacks() as callbacks:
            response = _post_result(capability, payload)
        assert response.status_code == 409
        assert response.data["error"] == "attempt_superseded"
        assert not callbacks
        with _superseded():
            ingestion.ingest_result_receipt(attempt, payload)
    assert receipts.values().get() == before
    assert list(job.scenario_registrations.order_by("pk").values()) == rows
    assert list(calls.order_by("pk").values()) == saved_calls
    assert HostedHarnessJob.no_workspace_objects.values().get(pk=job.pk) == job_before
    assert not call.transcripts.exists()
    attempt.refresh_from_db()
    assert not attempt.terminal_failure


def _upload_log(attempt: HostedHarnessAttempt, data: bytes) -> None:
    _, created = ingestion.ingest_artifact(
        attempt,
        digest=hashlib.sha256(data).hexdigest(),
        kind="log",
        size=len(data),
        content_type="text/plain",
        scenario_key=None,
        stream=BytesIO(data),
    )
    assert created


def test_publication_requires_a_current_attempt(
    capability: AttemptCapability,
    ended_cycle: Callable[[HostedHarnessAttempt], None],
) -> None:
    attempt = capability.attempt
    job = attempt.job

    with patch.object(ingestion, "get_storage_client") as storage:
        _upload_log(attempt, b"first log")
        artifact = job.artifacts.get()
        attempt.terminal_stage = "canceled"
        attempt.terminal_event_received = True
        attempt.save(update_fields=["terminal_stage", "terminal_event_received"])
        manifest = {
            "schema_version": "futureagi.harness-manifest.v1",
            "job_id": str(job.pk),
            "attempt_id": str(attempt.pk),
            "attempt_number": attempt.attempt_number,
            "complete": False,
            "entries": [
                {
                    "artifact_id": f"sha256:{artifact.sha256}",
                    "kind": "log",
                    "size": artifact.size,
                    "scenario_key": None,
                }
            ],
        }
        manifest["digest"] = canonical_digest(manifest)
        saved, created = ingestion.ingest_manifest(attempt, manifest)
        assert created
        ended_cycle(attempt)
        job.refresh_from_db()
        before = (job.state, job.uploaded_artifact_bytes)
        with _superseded():
            _upload_log(attempt, b"second log")
        with _superseded():
            ingestion.ingest_manifest(attempt, manifest)
        storage.return_value.put_object.assert_called_once()
        storage.return_value.remove_object.assert_not_called()
    job.refresh_from_db()
    assert (job.state, job.uploaded_artifact_bytes) == before
    assert job.artifacts.get().pk == artifact.pk
    assert attempt.manifests.get().pk == saved.pk
