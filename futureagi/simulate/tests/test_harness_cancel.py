import json
import threading
import uuid
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
import requests
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.services import harness_cancel
from simulate.services.harness_cancel import (
    Confirmation,
    ProviderCalls,
    ProviderCallsActive,
    cancel_status,
    check_memory,
    confirm_cancel,
    provider_calls,
    provider_connector,
    record_confirmation,
    record_overdue_cleanup_failure,
    run_call_ids,
    stop_summaries,
    stop_summary,
    treated_as_sandbox,
)
from simulate.services.harness_provider import serialize_job
from simulate.services.hosted_harness import canonical_digest
from simulate.services.hosted_harness_ingestion import (
    _event_payload_error,
    ingest_event_batch,
)
from simulate.services.phone_telephony import HostedPhoneRoomCleanupError
from simulate.tasks.hosted_harness_cancel import confirm_hosted_harness_provider_cancel
from simulate.tests.test_cancelled_call_journey import (  # noqa: F401 - fixture
    running_run as running_run,
)
from simulate.tests.test_harness_agent_versions import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_readiness import _certify, _environment, _stopped
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

_VAPI = {"connector": "vapi", "config": {"assistant_id": "asst-1"}}
_RETELL = {"connector": "retell", "config": {"agent_id": "agent-1"}}
_LIVEKIT = {"connector": "livekit", "config": {"agent_name": "front-desk"}}
_PHONE = {"connector": "phone", "config": {"phone_number": "+15550100"}}
_VAPI_PHONE = {
    "connector": "vapi",
    "mode": "connect_only",
    "config": {"assistant_id": "asst-1", "phone_number": "+15550100"},
}
_LIVEKIT_SECRETS = {
    "LIVEKIT_URL": "wss://customer.livekit.example",
    "LIVEKIT_API_KEY": "lk-key",
    "LIVEKIT_API_SECRET": "lk-secret",
}


def _canceled(user, workspace, storage, key, *, agent=None, source=None):
    environment = _environment(user, workspace, storage, key)
    _certify(environment, storage)
    job = _stopped(environment, key="stop")
    payload = dict(job.payload)
    if agent is not None:
        payload["agent"] = {**(payload.get("agent") or {}), **agent}
    if source is not None:
        payload["source"] = {"kind": source}
    else:
        payload.pop("source", None)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload=payload, state=HostedHarnessJob.State.CANCELED
    )
    job.refresh_from_db()
    return job


def _response(body):
    return SimpleNamespace(json=lambda: body, raise_for_status=lambda: None)


def _not_found():
    def raise_for_status():
        raise requests.HTTPError(response=SimpleNamespace(status_code=404))

    return SimpleNamespace(json=lambda: {}, raise_for_status=raise_for_status)


def _job(agent, job_id="12345678-aaaa-bbbb-cccc-1234567890ab"):
    return SimpleNamespace(id=job_id, payload={"agent": agent})


class TestConnector:
    @pytest.mark.parametrize(
        ("agent", "expected"),
        [
            (_VAPI, "vapi"),
            (_RETELL, "retell"),
            (_LIVEKIT, "livekit"),
            (_PHONE, None),
            (_VAPI_PHONE, None),
            ({"connector": "http"}, None),
            ({}, None),
        ],
    )
    def test_only_a_provider_web_call_or_a_livekit_agent_is_checked_with_its_provider(
        self, agent, expected
    ):
        assert provider_connector({"agent": agent}) == expected

    @pytest.mark.parametrize(
        ("connector", "expected"),
        [("livekit", True), (" LiveKit ", True), ("vapi", False), (None, False)],
    )
    def test_only_a_livekit_agent_is_treated_as_a_sandbox_agent(
        self, connector, expected
    ):
        assert treated_as_sandbox(connector) is expected


class TestRunCallIds:
    def _store(self, attempt, event_type, payload, *, accepted=True, sequence=None):
        if sequence is None:
            sequence = (
                HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt).count()
                + 1
            )
        HostedHarnessEvent.no_workspace_objects.create(
            event_id=uuid.uuid4().hex,
            attempt=attempt,
            sequence=sequence,
            stage="running",
            event_type=event_type,
            payload=payload if accepted else None,
            digest="sha256:" + "0" * 64,
            emitted_at=timezone.now(),
            accepted=accepted,
            rejection_code=None if accepted else "digest_mismatch",
        )

    def _event(self, attempt, event_type, key, call_id=None, *, accepted=True):
        payload = {"scenario_key": key}
        if event_type == "scenario_started":
            payload.update(world_index=0, scenario_attempt=1)
        else:
            payload["provider_call_id"] = call_id
        self._store(attempt, event_type, payload, accepted=accepted)

    def _all_arrived(self, attempt):
        self._store(attempt, "terminal", {"stage": "canceled"})
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            terminal_event_received=True,
            event_watermark=HostedHarnessEvent.no_workspace_objects.filter(
                attempt=attempt
            ).count(),
        )
        attempt.refresh_from_db()

    def _receive(self, run, attempt, execution, call_id):
        CallExecution.no_workspace_objects.filter(
            id=execution.call_execution_id
        ).update(customer_call_id=call_id)
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            attempt=attempt,
            scenario=execution.source_scenario,
            execution=execution,
            attempt_number=attempt.attempt_number,
            digest="sha256:" + "0" * 64,
            status="completed",
            body={},
        )

    def _next_attempt(self, run, attempt):
        later = HostedHarnessAttempt.no_workspace_objects.create(
            job=run,
            attempt_number=attempt.attempt_number + 1,
            token_hash="0" * 64,
            fence_hash="1" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            current_attempt_number=later.attempt_number
        )
        run.refresh_from_db()
        return later

    def _keys(self, run):
        first, second = HostedHarnessExecution.no_workspace_objects.filter(job=run)
        return first, second

    def test_the_call_in_flight_at_stop_is_checked_by_the_id_it_sent_when_placed(
        self, running_run
    ):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-live")
        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-live"]

    def test_a_scenario_with_no_event_holds_until_every_event_has_arrived(
        self, running_run
    ):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-a")

        assert run_call_ids(run) is None

        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-a"]

    def test_a_receipt_without_its_start_event_still_has_its_call_checked(
        self, running_run
    ):
        run, attempt = running_run
        first, second = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-a")
        self._receive(run, attempt, second, "call-b")

        assert run_call_ids(run) is None

        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-a", "call-b"]

    @pytest.mark.parametrize("event_type", ["scenario_started", "call_connected"])
    def test_a_rejected_start_or_call_event_falls_back_to_the_time_window(
        self, running_run, event_type
    ):
        run, attempt = running_run
        first, second = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-a")
        self._event(attempt, event_type, second.execution_key, "call-b", accepted=False)
        self._all_arrived(attempt)

        assert run_call_ids(run) is None

    def test_a_gap_in_the_events_falls_back_to_the_time_window(self, running_run):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-a")
        self._all_arrived(attempt)
        self._store(attempt, "log", {"level": "info", "message": "late"}, sequence=9)

        assert run_call_ids(run) is None

        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            event_watermark=9, released_event_gaps=[{"from": 4, "through": 8}]
        )

        assert run_call_ids(run) is None

    def test_a_call_sealed_by_the_stop_is_still_checked_with_its_provider(
        self, running_run
    ):
        run, attempt = running_run
        first, second = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-cut")
        self._receive(run, attempt, first, "call-cut")
        self._event(attempt, "scenario_started", second.execution_key)
        self._event(attempt, "call_connected", second.execution_key, "call-live")
        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-cut", "call-live"]

    def test_a_retried_scenario_with_a_receipt_still_checks_its_first_call(
        self, running_run
    ):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-1")
        self._event(attempt, "scenario_started", first.execution_key)
        self._receive(run, attempt, first, "call-2")
        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-1", "call-2"]

    @pytest.mark.parametrize(
        ("second_id", "expected"), [(None, None), ("call-2", ["call-1", "call-2"])]
    )
    def test_a_retried_scenario_needs_an_id_for_each_try(
        self, running_run, second_id, expected
    ):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-1")
        self._event(attempt, "scenario_started", first.execution_key)
        if second_id:
            self._event(attempt, "call_connected", first.execution_key, second_id)
        self._all_arrived(attempt)

        assert run_call_ids(run) == expected

    def test_a_call_that_named_its_id_is_checked_even_without_a_start(
        self, running_run
    ):
        run, attempt = running_run
        first, second = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-a")
        self._event(attempt, "call_connected", second.execution_key, "call-b")
        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-a", "call-b"]

    def test_an_older_harness_is_checked_by_the_ids_on_its_receipts(self, running_run):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._receive(run, attempt, first, "call-r")
        self._all_arrived(attempt)

        assert run_call_ids(run) == ["call-r"]

    def test_a_receipt_without_a_provider_id_falls_back(self, running_run):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._receive(run, attempt, first, None)
        self._all_arrived(attempt)

        assert run_call_ids(run) is None

    def test_a_started_call_that_never_named_its_id_falls_back_to_the_time_window(
        self, running_run
    ):
        run, attempt = running_run
        first, second = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-1")
        self._event(attempt, "scenario_started", second.execution_key)
        self._all_arrived(attempt)

        assert run_call_ids(run) is None

    def test_a_large_run_is_checked_by_every_id_without_a_cap(self, running_run):
        run, attempt = running_run
        for number in range(30):
            self._event(attempt, "scenario_started", f"s-{number:02}")
            self._event(
                attempt, "call_connected", f"s-{number:02}", f"call-{number:02}"
            )
        self._all_arrived(attempt)

        assert run_call_ids(run) == [f"call-{number:02}" for number in range(30)]

    def test_nothing_started_falls_back_rather_than_reading_stopped(self, running_run):
        run, attempt = running_run
        self._all_arrived(attempt)

        assert run_call_ids(run) is None

    def test_an_earlier_attempt_s_calls_are_not_this_stop_s(self, running_run):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._event(attempt, "scenario_started", first.execution_key)
        self._event(attempt, "call_connected", first.execution_key, "call-old")
        later = self._next_attempt(run, attempt)
        self._all_arrived(later)

        assert run_call_ids(run) is None

    def test_an_earlier_attempt_s_receipt_does_not_stand_in_for_this_try_s_id(
        self, running_run
    ):
        run, attempt = running_run
        first, _ = self._keys(run)
        self._receive(run, attempt, first, "call-old")
        later = self._next_attempt(run, attempt)
        self._event(later, "scenario_started", first.execution_key)
        self._all_arrived(later)

        assert run_call_ids(run) is None


def _wire(attempt, sequence, event_type, payload, stage="running"):
    return {
        "event_id": f"wire-{attempt.id}-{sequence}",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
        "emitted_at": timezone.now(),
    }


class TestCallConnectedEvent:
    @pytest.mark.parametrize(
        ("payload", "error"),
        [
            ({"scenario_key": "s1", "provider_call_id": "call-1"}, None),
            ({"scenario_key": "s1"}, True),
            ({"scenario_key": "s1", "provider_call_id": " "}, True),
            ({"scenario_key": "s1", "provider_call_id": "c" * 256}, True),
            ({"scenario_key": "s1", "provider_call_id": 7}, True),
            ({"scenario_key": "s1", "provider_call_id": "c", "x": 1}, True),
        ],
    )
    def test_a_placed_call_is_accepted_only_with_its_scenario_and_provider_id(
        self, payload, error
    ):
        found = _event_payload_error("call_connected", "running", payload)

        assert (found is not None) is bool(error)

    def test_a_placed_call_is_accepted_only_for_a_scenario_the_run_has(
        self, running_run
    ):
        run, attempt = running_run
        known = HostedHarnessExecution.no_workspace_objects.filter(job=run).first()

        result = ingest_event_batch(
            attempt,
            [
                _wire(
                    attempt,
                    1,
                    "call_connected",
                    {"scenario_key": known.execution_key, "provider_call_id": "c-1"},
                ),
                _wire(
                    attempt,
                    2,
                    "call_connected",
                    {"scenario_key": "not-in-this-run", "provider_call_id": "c-2"},
                ),
            ],
        )

        assert [(r["sequence"], r["code"]) for r in result["rejected"]] == [
            (2, "scenario_unknown")
        ]


class TestConfirmCancel:
    @pytest.mark.parametrize("source", ["github", "archive"])
    def test_a_sandboxed_agent_is_confirmed_by_its_sandbox_being_gone(
        self, user, workspace, storage, source
    ):
        job = _canceled(user, workspace, storage, f"cx-{source}", source=source)

        confirm_cancel(job)

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.SANDBOX_ABSENT
        assert job.cancel_confirmed_at is not None
        assert cancel_status(job) == "confirmed"

    def test_a_phone_agent_is_confirmed_by_its_rooms_being_gone(
        self, user, workspace, storage
    ):
        job = _canceled(user, workspace, storage, "cx-phone", agent=_PHONE)

        confirm_cancel(job)

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_ENDED

    @pytest.mark.parametrize("agent", [_VAPI, _RETELL, _LIVEKIT])
    def test_a_provider_agent_schedules_a_check_after_the_stop_commits(
        self, user, workspace, storage, django_capture_on_commit_callbacks, agent
    ):
        job = _canceled(
            user, workspace, storage, f"cx-{agent['connector']}", agent=agent
        )

        with (
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_provider_call_check"
            ) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirm_cancel(job)

        schedule.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        assert job.cancel_confirmed_at is None
        assert cancel_status(job) == "requested"

    def test_an_agent_at_its_own_url_is_never_confirmed(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        job = _canceled(
            user, workspace, storage, "cx-remote", agent={"connector": "http"}
        )

        with (
            patch(
                "simulate.tasks.hosted_harness_cancel.schedule_provider_call_check"
            ) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirm_cancel(job)

        schedule.assert_not_called()
        job.refresh_from_db()
        assert cancel_status(job) == "requested"

    @pytest.mark.parametrize(
        "state", [HostedHarnessJob.State.COMPLETED, HostedHarnessJob.State.FAILED]
    )
    def test_a_stop_on_a_run_that_then_ended_on_its_own_is_confirmed(
        self, user, workspace, storage, state
    ):
        job = _canceled(user, workspace, storage, f"cx-ended-{state}", source="github")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(state=state)
        job.refresh_from_db()

        confirm_cancel(job)

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.SANDBOX_ABSENT

    def test_a_new_stop_starts_unconfirmed(self, user, workspace, storage):
        from simulate.services.hosted_harness import request_cancellation

        job = _canceled(user, workspace, storage, "cx-new-stop", source="github")
        record_confirmation(job.id, Confirmation.SANDBOX_ABSENT)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        job.refresh_from_db()

        request_cancellation(job, "user_canceled")

        job.refresh_from_db()
        assert (job.cancel_confirmed_at, job.cancel_confirmed_by) == (None, "")
        assert cancel_status(job) == "requested"

    def test_a_job_not_yet_canceled_is_left_alone(self, user, workspace, storage):
        job = _canceled(user, workspace, storage, "cx-running", source="github")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        job.refresh_from_db()

        confirm_cancel(job)

        job.refresh_from_db()
        assert job.cancel_confirmed_at is None


class TestVapiCalls:
    @pytest.fixture
    def job(self, user, workspace, storage):
        return _canceled(user, workspace, storage, "cx-vapi-calls", agent=_VAPI)

    def _read(self, job, calls, secrets=None):
        with (
            patch.object(
                harness_cancel,
                "_job_secrets",
                return_value={"VAPI_API_KEY": "vapi-key"}
                if secrets is None
                else secrets,
            ),
            patch.object(
                harness_cancel.requests, "get", return_value=_response(calls)
            ) as get,
        ):
            return provider_calls(job), get

    def test_a_web_call_still_live_reads_active(self, job):
        outcome, get = self._read(
            job,
            [
                {"type": "vapi.websocketCall", "status": "ended"},
                {"type": "vapi.websocketCall", "status": "in-progress"},
            ],
        )

        assert outcome is ProviderCalls.ACTIVE
        params = get.call_args.kwargs["params"]
        assert params["assistantId"] == "asst-1"
        assert params["createdAtGe"]

    def test_every_web_call_ended_reads_ended(self, job):
        outcome, _ = self._read(
            job,
            [
                {"type": "vapi.websocketCall", "status": "ended"},
                {"type": "inboundPhoneCall", "status": "in-progress"},
            ],
        )

        assert outcome is ProviderCalls.ENDED

    @pytest.mark.parametrize(
        ("calls", "outcome"),
        [
            ([], ProviderCalls.NO_CALLS),
            ([{"type": "inboundPhoneCall", "status": "ended"}], ProviderCalls.NO_CALLS),
            (
                [{"type": "vapi.websocketCall", "status": "ended"}] * 100,
                ProviderCalls.TOO_MANY_CALLS,
            ),
            ({"error": "unexpected"}, ProviderCalls.UNKNOWN),
        ],
    )
    def test_no_web_call_or_a_full_page_proves_nothing_and_says_why(
        self, job, calls, outcome
    ):
        read, _ = self._read(job, calls)

        assert read is outcome

    def test_no_key_proves_nothing_calls_nobody_and_says_so(self, job):
        outcome, get = self._read(job, [], secrets={})

        assert outcome is ProviderCalls.NO_KEY
        get.assert_not_called()

    def test_no_assistant_proves_nothing_and_says_so(self, user, workspace, storage):
        job = _canceled(
            user, workspace, storage, "cx-vapi-none", agent={"connector": "vapi"}
        )

        outcome, get = self._read(job, [])

        assert outcome is ProviderCalls.NO_TARGET
        get.assert_not_called()

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_rejected_key_proves_nothing_and_says_so(self, job, status):
        rejected = requests.HTTPError(response=SimpleNamespace(status_code=status))
        with (
            patch.object(
                harness_cancel, "_job_secrets", return_value={"VAPI_API_KEY": "k"}
            ),
            patch.object(harness_cancel.requests, "get", side_effect=rejected),
        ):
            assert provider_calls(job) is ProviderCalls.KEY_REJECTED

    def test_vapi_unreachable_is_not_an_open_call(self, job):
        with (
            patch.object(
                harness_cancel, "_job_secrets", return_value={"VAPI_API_KEY": "k"}
            ),
            patch.object(
                harness_cancel.requests,
                "get",
                side_effect=requests.ConnectionError("down"),
            ),
        ):
            assert provider_calls(job) is ProviderCalls.UNREACHABLE

    def _known(self, job, listed, by_id=None):
        def get(url, **kwargs):
            if url == "https://api.vapi.ai/call":
                return _response(listed)
            found = (by_id or {}).get(url.rsplit("/", 1)[1])
            if isinstance(found, Exception):
                raise found
            return _not_found() if found is None else _response(found)

        with (
            patch.object(harness_cancel, "run_call_ids", return_value=["c1", "c2"]),
            patch.object(
                harness_cancel, "_job_secrets", return_value={"VAPI_API_KEY": "k"}
            ),
            patch.object(harness_cancel.requests, "get", side_effect=get) as got,
        ):
            return provider_calls(job), [call.args[0] for call in got.call_args_list]

    def test_known_calls_are_read_from_one_listing_and_other_calls_are_ignored(
        self, job
    ):
        outcome, urls = self._known(
            job,
            [
                {"id": "c1", "status": "ended"},
                {"id": "c2", "status": "ended"},
                {"id": "someone-else", "status": "in-progress"},
            ],
        )

        assert outcome is ProviderCalls.ENDED
        assert urls == ["https://api.vapi.ai/call"]

    def test_a_known_call_still_live_reads_active(self, job):
        outcome, _ = self._known(
            job,
            [{"id": "c1", "status": "ended"}, {"id": "c2", "status": "in-progress"}],
        )

        assert outcome is ProviderCalls.ACTIVE

    def test_a_known_call_missing_from_the_listing_is_read_by_its_id(self, job):
        outcome, urls = self._known(
            job, [{"id": "c1", "status": "ended"}], by_id={"c2": {"status": "ended"}}
        )

        assert outcome is ProviderCalls.ENDED
        assert urls == ["https://api.vapi.ai/call", "https://api.vapi.ai/call/c2"]

    def test_a_call_the_listing_still_shows_live_but_has_ended_reads_ended(self, job):
        outcome, urls = self._known(
            job,
            [{"id": "c1", "status": "ended"}, {"id": "c2", "status": "in-progress"}],
            by_id={"c2": {"status": "ended"}},
        )

        assert outcome is ProviderCalls.ENDED
        assert urls == ["https://api.vapi.ai/call", "https://api.vapi.ai/call/c2"]

    def test_a_call_live_in_the_listing_and_by_its_id_reads_active(self, job):
        outcome, urls = self._known(
            job,
            [{"id": "c1", "status": "ended"}, {"id": "c2", "status": "in-progress"}],
            by_id={"c2": {"status": "in-progress"}},
        )

        assert outcome is ProviderCalls.ACTIVE
        assert urls == ["https://api.vapi.ai/call", "https://api.vapi.ai/call/c2"]

    @pytest.mark.parametrize(
        "failure",
        [requests.ConnectionError("down"), requests.Timeout("slow")],
    )
    def test_a_failed_read_by_id_keeps_the_listing_live_call_active(self, job, failure):
        outcome, _ = self._known(
            job,
            [{"id": "c1", "status": "ended"}, {"id": "c2", "status": "in-progress"}],
            by_id={"c2": failure},
        )

        assert outcome is ProviderCalls.ACTIVE

    def test_a_listing_live_call_past_the_time_budget_is_active_unread(self, job):
        with patch.object(harness_cancel, "_CALL_READ_BUDGET_SECONDS", 0):
            outcome, urls = self._known(
                job,
                [
                    {"id": "c1", "status": "ended"},
                    {"id": "c2", "status": "in-progress"},
                ],
                by_id={"c2": {"status": "ended"}},
            )

        assert outcome is ProviderCalls.ACTIVE
        assert urls == ["https://api.vapi.ai/call"]

    @pytest.mark.parametrize(
        ("listed", "by_id"),
        [
            ([{"id": "c1", "status": "ended"}, {"id": "c2"}], None),
            ([{"id": "c1", "status": "ended"}], {"c2": {}}),
        ],
    )
    def test_a_known_call_with_no_status_is_not_read_as_ended(self, job, listed, by_id):
        outcome, _ = self._known(job, listed, by_id=by_id)

        assert outcome is ProviderCalls.ACTIVE

    def test_a_call_vapi_does_not_know_is_unchecked_not_retried(self, job):
        outcome, urls = self._known(job, [{"id": "c1", "status": "ended"}])

        assert outcome is ProviderCalls.CALL_NOT_FOUND
        assert urls == ["https://api.vapi.ai/call", "https://api.vapi.ai/call/c2"]

    def test_a_live_call_outweighs_one_vapi_does_not_know(self, job):
        outcome, _ = self._known(job, [{"id": "c2", "status": "in-progress"}])

        assert outcome is ProviderCalls.ACTIVE

    def test_a_retry_reads_only_the_calls_not_yet_seen_ended(self, job):
        outcome, urls = self._known(
            job,
            [],
            by_id={"c1": {"status": "ended"}, "c2": requests.ConnectionError("down")},
        )

        assert outcome is ProviderCalls.UNREACHABLE
        assert urls[1:] == [
            "https://api.vapi.ai/call/c1",
            "https://api.vapi.ai/call/c2",
        ]

        outcome, urls = self._known(job, [], by_id={"c2": {"status": "ended"}})

        assert outcome is ProviderCalls.ENDED
        assert urls == ["https://api.vapi.ai/call", "https://api.vapi.ai/call/c2"]

    def test_reads_past_the_time_budget_are_unreachable_not_open(self, job):
        with patch.object(harness_cancel, "_CALL_READ_BUDGET_SECONDS", 0):
            outcome, urls = self._known(job, [])

        assert outcome is ProviderCalls.UNREACHABLE
        assert urls == ["https://api.vapi.ai/call"]


class TestRetellCalls:
    @pytest.fixture
    def job(self, user, workspace, storage):
        return _canceled(user, workspace, storage, "cx-retell-calls", agent=_RETELL)

    def _read(self, job, body):
        with (
            patch.object(
                harness_cancel, "_job_secrets", return_value={"RETELL_API_KEY": "k"}
            ),
            patch.object(
                harness_cancel.requests, "post", return_value=_response(body)
            ) as post,
        ):
            return provider_calls(job), post

    @pytest.mark.parametrize("status", ["registered", "ongoing"])
    def test_a_call_not_ended_reads_active(self, job, status):
        outcome, post = self._read(
            job, {"items": [{"call_status": "ended"}, {"call_status": status}]}
        )

        assert outcome is ProviderCalls.ACTIVE
        criteria = post.call_args.kwargs["json"]["filter_criteria"]
        assert criteria["agent"] == [{"agent_id": "agent-1"}]

    def test_every_call_ended_reads_ended(self, job):
        outcome, _ = self._read(
            job,
            {"items": [{"call_status": "ended"}, {"call_status": "not_connected"}]},
        )

        assert outcome is ProviderCalls.ENDED

    @pytest.mark.parametrize(
        ("body", "outcome"),
        [
            ({"items": []}, ProviderCalls.NO_CALLS),
            (
                {"items": [{"call_status": "ended"}], "has_more": True},
                ProviderCalls.TOO_MANY_CALLS,
            ),
            ([], ProviderCalls.UNKNOWN),
        ],
    )
    def test_no_call_or_more_than_a_page_proves_nothing_and_says_why(
        self, job, body, outcome
    ):
        read, _ = self._read(job, body)

        assert read is outcome

    def _listed(self, job, status, by_id_status):
        listed = {
            "items": [
                {"call_id": "call-9", "call_status": status},
                {"call_id": "someone-else", "call_status": "ongoing"},
            ]
        }
        with (
            patch.object(harness_cancel, "run_call_ids", return_value=["call-9"]),
            patch.object(
                harness_cancel, "_job_secrets", return_value={"RETELL_API_KEY": "k"}
            ),
            patch.object(
                harness_cancel.requests, "post", return_value=_response(listed)
            ),
            patch.object(
                harness_cancel.requests,
                "get",
                return_value=_response({"call_status": by_id_status}),
            ) as get,
        ):
            return provider_calls(job), [call.args[0] for call in get.call_args_list]

    def test_a_known_call_the_listing_shows_ended_is_not_read_again(self, job):
        outcome, urls = self._listed(job, "ended", "ongoing")

        assert outcome is ProviderCalls.ENDED
        assert urls == []

    @pytest.mark.parametrize(
        ("by_id_status", "outcome"),
        [("ended", ProviderCalls.ENDED), ("ongoing", ProviderCalls.ACTIVE)],
    )
    def test_a_known_call_the_listing_shows_live_is_settled_by_its_id(
        self, job, by_id_status, outcome
    ):
        read, urls = self._listed(job, "ongoing", by_id_status)

        assert read is outcome
        assert urls == ["https://api.retellai.com/v2/get-call/call-9"]

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [("ended", ProviderCalls.ENDED), ("ongoing", ProviderCalls.ACTIVE)],
    )
    def test_a_known_call_missing_from_the_listing_is_read_by_its_id(
        self, job, status, outcome
    ):
        with (
            patch.object(harness_cancel, "run_call_ids", return_value=["call-9"]),
            patch.object(
                harness_cancel, "_job_secrets", return_value={"RETELL_API_KEY": "k"}
            ),
            patch.object(
                harness_cancel.requests, "post", return_value=_response({"items": []})
            ),
            patch.object(
                harness_cancel.requests,
                "get",
                return_value=_response({"call_status": status}),
            ) as get,
        ):
            assert provider_calls(job) is outcome

        assert get.call_args.args[0] == "https://api.retellai.com/v2/get-call/call-9"


class TestLiveKitRooms:
    def _read(self, secrets, cleanup=None):
        with (
            patch.object(harness_cancel, "_job_secrets", return_value=secrets),
            patch(
                "simulate.services.phone_telephony.cleanup_livekit_rooms",
                side_effect=cleanup,
            ) as cleaned,
        ):
            return provider_calls(_job(_LIVEKIT)), cleaned

    def test_our_rooms_on_the_customers_project_deleted_and_gone_reads_ended(self):
        outcome, cleaned = self._read(_LIVEKIT_SECRETS)

        assert outcome is ProviderCalls.ENDED
        cleaned.assert_called_once_with(
            room_prefixes=("harness-12345678-",),
            url="wss://customer.livekit.example",
            api_key="lk-key",
            api_secret="lk-secret",
            customer_url=True,
        )

    @pytest.mark.parametrize(
        "url",
        [
            "wss://127.0.0.1:7880",
            "https://10.0.0.5",
            "wss://169.254.169.254",
            "ws://customer.livekit.example",
            "http://customer.livekit.example",
        ],
    )
    def test_an_internal_or_plain_livekit_url_is_never_called(self, url):
        # OME-1905: the customer's LiveKit URL is checked before any room call;
        # the unguarded requests.post is never used for it.
        secrets = {**_LIVEKIT_SECRETS, "LIVEKIT_URL": url}
        with (
            patch.object(harness_cancel, "_job_secrets", return_value=secrets),
            patch("simulate.services.phone_telephony.requests.post") as post,
            patch("simulate.services.harness_credential_probes.safe_fetch") as fetch,
        ):
            assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE

        post.assert_not_called()
        fetch.assert_not_called()

    def test_a_livekit_redirect_is_refused_not_followed(self):
        secrets = {**_LIVEKIT_SECRETS, "LIVEKIT_URL": "wss://93.184.215.14"}
        redirect = SimpleNamespace(
            status_code=302, content=b"", headers={"Location": "http://127.0.0.1/"}
        )
        with (
            patch.object(harness_cancel, "_job_secrets", return_value=secrets),
            patch("simulate.services.phone_telephony.requests.post") as post,
            patch(
                "simulate.services.harness_credential_probes.safe_fetch",
                return_value=redirect,
            ) as fetch,
        ):
            assert provider_calls(_job(_LIVEKIT)) is ProviderCalls.UNREACHABLE

        post.assert_not_called()
        assert fetch.call_count == 1
        assert fetch.call_args.kwargs["follow_redirects"] is False
        assert fetch.call_args.args[0] == (
            "https://93.184.215.14/twirp/livekit.RoomService/ListRooms"
        )

    def test_a_room_still_there_reads_active(self):
        outcome, _ = self._read(
            _LIVEKIT_SECRETS, cleanup=HostedPhoneRoomCleanupError("rooms still active")
        )

        assert outcome is ProviderCalls.ACTIVE

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError("down"),
            requests.HTTPError(response=SimpleNamespace(status_code=503)),
        ],
    )
    def test_livekit_unreachable_is_not_a_room_left_open(self, error):
        outcome, _ = self._read(_LIVEKIT_SECRETS, cleanup=error)

        assert outcome is ProviderCalls.UNREACHABLE

    def test_a_rejected_livekit_key_proves_nothing_and_says_so(self):
        rejected = requests.HTTPError(response=SimpleNamespace(status_code=401))

        outcome, _ = self._read(_LIVEKIT_SECRETS, cleanup=rejected)

        assert outcome is ProviderCalls.KEY_REJECTED

    @pytest.mark.parametrize(
        "missing", ["LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"]
    )
    def test_a_missing_livekit_credential_proves_nothing(self, missing):
        secrets = {k: v for k, v in _LIVEKIT_SECRETS.items() if k != missing}

        outcome, cleaned = self._read(secrets)

        assert outcome is ProviderCalls.NO_KEY
        cleaned.assert_not_called()

    def test_the_url_configured_on_the_agent_is_used_without_a_url_secret(self):
        secrets = {k: v for k, v in _LIVEKIT_SECRETS.items() if k != "LIVEKIT_URL"}
        agent = {**_LIVEKIT, "config": {"livekit_url": "wss://configured.example"}}

        with (
            patch.object(harness_cancel, "_job_secrets", return_value=secrets),
            patch("simulate.services.phone_telephony.cleanup_livekit_rooms") as cleaned,
        ):
            assert provider_calls(_job(agent)) is ProviderCalls.ENDED

        assert cleaned.call_args.kwargs["url"] == "wss://configured.example"


class TestProviderCheckTask:
    @pytest.fixture
    def job(self, user, workspace, storage):
        return _canceled(user, workspace, storage, "cx-task", agent=_LIVEKIT)

    def _run(self, job, outcome):
        with patch(
            "simulate.services.harness_cancel.provider_calls", return_value=outcome
        ):
            return confirm_hosted_harness_provider_cancel._original_func(str(job.id))

    def test_a_call_still_live_retries_within_five_minutes(self, job):
        with pytest.raises(ProviderCallsActive):
            self._run(job, ProviderCalls.ACTIVE)

        job.refresh_from_db()
        assert job.cancel_confirmed_at is None
        assert cancel_status(job) == "requested"

    def test_a_call_still_open_after_five_minutes_gives_up_as_not_confirmed(self, job):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now() - timedelta(minutes=5, seconds=1)
        )

        assert self._run(job, ProviderCalls.ACTIVE)["confirmed"] is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_OPEN
        assert job.cancel_confirmed_at is not None
        assert cancel_status(job) == "unconfirmed"

    def test_an_unreachable_provider_retries_within_five_minutes(self, job):
        with pytest.raises(ProviderCallsActive):
            self._run(job, ProviderCalls.UNREACHABLE)

        job.refresh_from_db()
        assert job.cancel_confirmed_at is None

    def test_a_provider_unreachable_for_five_minutes_is_unchecked_not_open(self, job):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now() - timedelta(minutes=5, seconds=1)
        )

        assert self._run(job, ProviderCalls.UNREACHABLE)["confirmed"] is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_UNCHECKED

    def test_a_call_read_live_then_unreachable_is_recorded_open(self, job):
        requested = timezone.now()
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=requested
        )
        job.refresh_from_db()
        with patch(
            "django.utils.timezone.now", return_value=requested + timedelta(minutes=4)
        ):
            with pytest.raises(ProviderCallsActive):
                self._run(job, ProviderCalls.ACTIVE)
        with patch(
            "django.utils.timezone.now", return_value=requested + timedelta(minutes=6)
        ):
            assert self._run(job, ProviderCalls.UNREACHABLE)["confirmed"] is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_OPEN
        assert check_memory(job) == {}

    def test_an_ended_call_confirms_the_stop(self, job):
        assert self._run(job, ProviderCalls.ENDED)["confirmed"] is True

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.PROVIDER_CALL_ENDED

    @pytest.mark.parametrize(
        ("outcome", "recorded", "reason"),
        [
            (ProviderCalls.UNKNOWN, Confirmation.PROVIDER_UNCHECKED, None),
            (ProviderCalls.NO_KEY, Confirmation.UNCHECKED_NO_KEY, "no_key"),
            (
                ProviderCalls.KEY_REJECTED,
                Confirmation.UNCHECKED_KEY_REJECTED,
                "key_rejected",
            ),
            (ProviderCalls.NO_TARGET, Confirmation.UNCHECKED_NO_TARGET, "no_target"),
            (ProviderCalls.NO_CALLS, Confirmation.UNCHECKED_NO_CALLS, "no_calls"),
            (
                ProviderCalls.TOO_MANY_CALLS,
                Confirmation.UNCHECKED_TOO_MANY_CALLS,
                "too_many_calls",
            ),
            (ProviderCalls.CALL_NOT_FOUND, Confirmation.PROVIDER_UNCHECKED, None),
        ],
    )
    def test_calls_that_cannot_be_checked_give_up_as_not_confirmed_and_say_why(
        self, job, outcome, recorded, reason
    ):
        assert self._run(job, outcome)["confirmed"] is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == recorded
        assert cancel_status(job) == "unconfirmed"
        summary = stop_summary(job)
        assert (summary["confirmed_by"], summary["reason"]) == (
            "provider_unchecked",
            reason,
        )

    def test_a_stop_cleared_by_a_resume_is_not_checked_or_confirmed(self, job):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=None, state=HostedHarnessJob.State.RUNNING
        )

        with patch("simulate.services.harness_cancel.provider_calls") as read:
            result = confirm_hosted_harness_provider_cancel._original_func(str(job.id))

        assert result["confirmed"] is False
        read.assert_not_called()
        job.refresh_from_db()
        assert (job.cancel_confirmed_at, job.cancel_confirmed_by) == (None, "")

    def test_an_already_confirmed_stop_asks_the_provider_nothing(self, job):
        record_confirmation(job.id, Confirmation.SANDBOX_ABSENT)

        with patch("simulate.services.harness_cancel.provider_calls") as read:
            result = confirm_hosted_harness_provider_cancel._original_func(str(job.id))

        assert result["confirmed"] is True
        read.assert_not_called()


class TestCleanupFailure:
    @pytest.fixture
    def job(self, user, workspace, storage):
        return _canceled(user, workspace, storage, "cx-overdue", source="github")

    def _requested(self, job, minutes_ago):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now() - timedelta(minutes=minutes_ago)
        )

    def _attempt_id(self, job):
        return job.attempts.get(attempt_number=job.current_attempt_number).id

    def test_cleanup_unverified_under_ten_minutes_records_nothing(self, job):
        self._requested(job, 9)

        assert record_overdue_cleanup_failure(self._attempt_id(job)) is False

        job.refresh_from_db()
        assert cancel_status(job) == "requested"

    def test_cleanup_unverified_over_ten_minutes_records_a_failure_once(self, job):
        self._requested(job, 11)

        assert record_overdue_cleanup_failure(self._attempt_id(job)) is True
        assert record_overdue_cleanup_failure(self._attempt_id(job)) is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.CLEANUP_FAILED
        assert cancel_status(job) == "cleanup_failed"

    def test_a_later_confirmation_replaces_the_failure(self, job):
        self._requested(job, 11)
        record_overdue_cleanup_failure(self._attempt_id(job))

        assert record_confirmation(job.id, Confirmation.SANDBOX_ABSENT) is True

        job.refresh_from_db()
        assert cancel_status(job) == "confirmed"

    def test_a_failure_replaces_a_provider_that_gave_up_but_not_the_reverse(self, job):
        record_confirmation(job.id, Confirmation.PROVIDER_CALL_OPEN)
        self._requested(job, 11)

        assert record_overdue_cleanup_failure(self._attempt_id(job)) is True
        assert record_confirmation(job.id, Confirmation.PROVIDER_UNCHECKED) is False

        job.refresh_from_db()
        assert cancel_status(job) == "cleanup_failed"

    def test_a_later_confirmation_replaces_a_provider_that_gave_up(self, job):
        record_confirmation(job.id, Confirmation.PROVIDER_CALL_OPEN)

        assert record_confirmation(job.id, Confirmation.PROVIDER_CALL_ENDED) is True

        job.refresh_from_db()
        assert cancel_status(job) == "confirmed"

    def test_a_failure_never_replaces_a_confirmation(self, job):
        record_confirmation(job.id, Confirmation.SANDBOX_ABSENT)
        self._requested(job, 11)

        assert record_overdue_cleanup_failure(self._attempt_id(job)) is False

        job.refresh_from_db()
        assert job.cancel_confirmed_by == Confirmation.SANDBOX_ABSENT


class TestReadApi:
    def test_the_job_status_reports_the_stop_and_its_confirmation(
        self, user, workspace, storage
    ):
        job = _canceled(user, workspace, storage, "cx-read", source="github")
        confirm_cancel(job)
        job.refresh_from_db()

        status = serialize_job(job)["status"]

        assert status["cancel_requested_at"] == job.cancel_requested_at.isoformat()
        assert status["cancel_confirmed_at"] == job.cancel_confirmed_at.isoformat()
        assert status["cancel_confirmed_by"] == "sandbox_absent"
        assert status["cancel_status"] == "confirmed"

    def test_a_job_never_stopped_reports_no_cancel_status(
        self, user, workspace, storage
    ):
        job = _canceled(user, workspace, storage, "cx-read-none", source="github")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=None
        )
        job.refresh_from_db()

        status = serialize_job(job)["status"]

        assert status["cancel_status"] is None
        assert status["cancel_confirmed_by"] is None

    def test_runs_read_their_stop_by_run(self, user, workspace, storage):
        job = _canceled(user, workspace, storage, "cx-read-runs", source="github")
        run = str(job.test_execution_id)

        assert stop_summaries([job.test_execution_id])[run]["status"] == "requested"
        confirm_cancel(job)
        job.refresh_from_db()

        assert stop_summaries([job.test_execution_id]) == {
            run: {
                "status": "confirmed",
                "kind": "sandbox",
                "provider": None,
                "requested_at": job.cancel_requested_at.isoformat(),
                "confirmed_at": job.cancel_confirmed_at.isoformat(),
                "confirmed_by": "sandbox_absent",
                "reason": None,
                "check_window_minutes": 5,
                "cleanup_grace_minutes": 10,
            }
        }
        assert stop_summaries([]) == {}

    @pytest.mark.parametrize(
        ("agent", "source", "kind", "provider"),
        [
            (_VAPI, None, "provider", "Vapi"),
            (_RETELL, None, "provider", "Retell"),
            (_LIVEKIT, None, "sandbox", "LiveKit"),
            (_VAPI_PHONE, None, "provider", "Vapi"),
            ({"connector": "http"}, "remote", "endpoint", None),
            (None, "github", "sandbox", None),
        ],
    )
    def test_a_stop_says_how_it_can_be_confirmed_and_by_whom(
        self, user, workspace, storage, agent, source, kind, provider
    ):
        job = _canceled(
            user, workspace, storage, f"cx-kind-{kind}", agent=agent, source=source
        )

        summary = stop_summary(job)

        assert (summary["kind"], summary["provider"], summary["status"]) == (
            kind,
            provider,
            "requested",
        )

    def test_a_run_never_stopped_has_no_stop(self, user, workspace, storage):
        job = _canceled(user, workspace, storage, "cx-kind-none", source="github")
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=None
        )
        job.refresh_from_db()

        assert stop_summary(job) is None
        assert stop_summaries([job.test_execution_id]) == {}


class _FakeVapi:
    """A local stand-in for Vapi's call API: lists an assistant's calls and reads one by id."""

    def __init__(self, calls, listed=None):
        self.calls = dict(calls)
        self.listed = dict(listed or {})
        self.paths = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.paths.append(self.path)
                route = urlparse(self.path)
                if route.path == "/call":
                    body = [
                        {
                            "id": call_id,
                            "status": fake.listed.get(call_id, status),
                            "type": "vapi.websocketCall",
                        }
                        for call_id, status in fake.calls.items()
                    ]
                elif route.path.removeprefix("/call/") in fake.calls:
                    call_id = route.path.removeprefix("/call/")
                    body = {"id": call_id, "status": fake.calls[call_id]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/call"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestFakeVapiStopJourney:
    """A Vapi web run is stopped mid-call; its calls are checked against a local Vapi."""

    def _stopped_vapi_run(self, running_run, *, send_ids, only_first=False):
        run, attempt = running_run
        keys = [
            execution.execution_key
            for execution in HostedHarnessExecution.no_workspace_objects.filter(
                job=run
            ).order_by("execution_key")
        ]
        events = []
        for number, key in enumerate(keys[:1] if only_first else keys):
            events.append(
                _wire(
                    attempt,
                    len(events) + 1,
                    "scenario_started",
                    {"scenario_key": key, "world_index": 0, "scenario_attempt": 1},
                )
            )
            if send_ids:
                events.append(
                    _wire(
                        attempt,
                        len(events) + 1,
                        "call_connected",
                        {"scenario_key": key, "provider_call_id": f"run-call-{number}"},
                    )
                )
        if not only_first:
            counts = {"passed": 0, "failed": 0, "errored": 0, "skipped": 0}
            events.append(
                _wire(
                    attempt,
                    len(events) + 1,
                    "terminal",
                    {
                        "stage": "canceled",
                        "reason": "user_canceled",
                        "failure": None,
                        "scenario_counts": counts,
                    },
                    stage="canceled",
                )
            )
        result = ingest_event_batch(attempt, events)
        assert result["rejected"] == []
        payload = {**run.payload, "agent": _VAPI}
        payload.pop("source", None)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            payload=payload,
            state=HostedHarnessJob.State.CANCELED,
            cancel_requested_at=timezone.now(),
        )
        run.refresh_from_db()
        return run

    def _check(self, run, vapi):
        with (
            patch.object(harness_cancel, "_VAPI_CALLS_URL", vapi.url),
            patch.object(
                harness_cancel, "_job_secrets", return_value={"VAPI_API_KEY": "k"}
            ),
        ):
            return confirm_hosted_harness_provider_cancel._original_func(str(run.id))

    def test_a_live_call_holds_the_stop_until_it_ends_whatever_else_runs_on_the_assistant(
        self, running_run
    ):
        run = self._stopped_vapi_run(running_run, send_ids=True)
        vapi = _FakeVapi(
            {
                "run-call-0": "ended",
                "run-call-1": "in-progress",
                "customers-own-call": "in-progress",
            }
        )
        try:
            with pytest.raises(ProviderCallsActive):
                self._check(run, vapi)
            run.refresh_from_db()
            assert stop_summary(run)["status"] == "requested"

            vapi.calls["run-call-1"] = "ended"
            assert self._check(run, vapi)["confirmed"] is True
        finally:
            vapi.close()

        run.refresh_from_db()
        assert run.cancel_confirmed_by == Confirmation.PROVIDER_CALL_ENDED
        assert stop_summary(run)["status"] == "confirmed"
        assert [path.split("?")[0] for path in vapi.paths] == [
            "/call",
            "/call/run-call-1",
            "/call",
        ]
        assert vapi.paths[0].startswith("/call?assistantId=asst-1")

    def test_a_call_ended_before_the_listing_catches_up_confirms_the_stop(
        self, running_run
    ):
        run = self._stopped_vapi_run(running_run, send_ids=True)
        vapi = _FakeVapi(
            {"run-call-0": "ended", "run-call-1": "ended"},
            listed={"run-call-1": "in-progress"},
        )
        try:
            assert self._check(run, vapi)["confirmed"] is True
        finally:
            vapi.close()

        run.refresh_from_db()
        assert run.cancel_confirmed_by == Confirmation.PROVIDER_CALL_ENDED
        assert [path.split("?")[0] for path in vapi.paths] == [
            "/call",
            "/call/run-call-1",
        ]

    def test_without_the_ids_an_unrelated_call_on_the_assistant_holds_the_stop(
        self, running_run
    ):
        run = self._stopped_vapi_run(running_run, send_ids=False)
        vapi = _FakeVapi(
            {
                "run-call-0": "ended",
                "run-call-1": "ended",
                "customers-own-call": "in-progress",
            }
        )
        try:
            with pytest.raises(ProviderCallsActive):
                self._check(run, vapi)
        finally:
            vapi.close()

    def test_a_call_whose_events_have_not_arrived_holds_the_stop(self, running_run):
        run = self._stopped_vapi_run(running_run, send_ids=True, only_first=True)
        vapi = _FakeVapi({"run-call-0": "ended", "run-call-1": "in-progress"})
        try:
            with pytest.raises(ProviderCallsActive):
                self._check(run, vapi)
        finally:
            vapi.close()

        run.refresh_from_db()
        assert stop_summary(run)["status"] == "requested"
