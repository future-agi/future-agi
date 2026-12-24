from __future__ import annotations

import hashlib
import io
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from simulate.models import (
    CallExecution,
    CallTranscript,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessManifest,
    HostedHarnessReceipt,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_cancel import cancel_status, stop_summary
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
    request_cancellation,
    resume_run,
)
from simulate.temporal.client import (
    cancel_hosted_harness_gateway_workflow,
    hosted_harness_gateway_workflow_running,
    start_hosted_harness_gateway_workflow,
)
from simulate.testing.fake_guest import (
    DjangoClientTransport,
    EventType,
    ExpectedJobState,
    FakeGuestDriverForbiddenError,
    FakeGuestReplayer,
    FakeGuestReplayError,
    FakeGuestScript,
    GuestDriver,
    HttpTransport,
    ReceiptStatus,
    ScriptValidationError,
    is_fake_guest_workflow_running,
    list_scripts,
    load_script,
    parse_script_dict,
    replay_fake_guest,
    signal_fake_guest_cancel,
    wait_for_fake_guest_workflow,
)
from simulate.testing.fake_guest.driver import (
    _ACTIVE_RUNS,
    _ACTIVE_RUNS_LOCK,
    _ActiveFakeGuestRun,
    _release_active_run,
)
from simulate.testing.fake_guest.schema import TrialStep
from simulate.tests.test_harness_provider import _v1_payload

BASE_URL = "https://platform.example"

EXPECTED_SCRIPTS = (
    "chat_code_agent_happy",
    "endpoint_stop_never_confirmed",
    "infra_failures",
    "legacy_guest_no_turns",
    "mcp_tool_log",
    "multi_agent_handoffs",
    "sandbox_stop_cleanup_failed",
    "sandbox_stop_cleanup_ok",
    "stalled_guest",
    "voice_provider_429",
    "voice_stop_confirmed",
    "voice_stop_unconfirmed",
    "voice_vapi_happy",
)

STOP_SCRIPTS = (
    "endpoint_stop_never_confirmed",
    "sandbox_stop_cleanup_failed",
    "sandbox_stop_cleanup_ok",
    "voice_stop_confirmed",
    "voice_stop_unconfirmed",
)


def _trigger_real_stop(job: HostedHarnessJob, cancel_event: threading.Event) -> None:
    request_cancellation(job, "user_canceled")
    cancel_event.set()


def _ordered_execution_keys(job: HostedHarnessJob) -> list[str]:
    return list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .order_by("created_at", "id")
        .values_list("execution_key", flat=True)
    )


class _RecordingDjangoTransport(DjangoClientTransport):
    def __init__(
        self,
        *,
        on_post_json: Callable[[str, dict[str, object]], None] | None = None,
        on_put_bytes: Callable[[str, dict[str, str]], None] | None = None,
    ) -> None:
        super().__init__()
        self.posted_events: list[dict[str, Any]] = []
        self.posted_results: list[dict[str, Any]] = []
        self.uploaded_transcripts: list[dict[str, Any]] = []
        self.uploaded_transcripts_by_key: dict[str, list[dict[str, Any]]] = {}
        self._on_post_json = on_post_json
        self._on_put_bytes = on_put_bytes

    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        token: str,
        fence: str,
    ):
        if path.endswith("/events/"):
            events = payload.get("events")
            if isinstance(events, list):
                self.posted_events.extend(events)
        elif path.endswith("/results/"):
            self.posted_results.append(dict(payload))
        response = super().post_json(path, payload, token=token, fence=fence)
        if self._on_post_json is not None:
            self._on_post_json(path, payload)
        return response

    def put_bytes(
        self,
        path: str,
        raw_bytes: bytes,
        *,
        token: str,
        fence: str,
        content_type: str,
        headers: dict[str, str] | None = None,
    ):
        hdrs = dict(headers or {})
        if hdrs.get("X-Artifact-Kind") == "transcript":
            parsed = json.loads(raw_bytes.decode("utf-8"))
            self.uploaded_transcripts.append(parsed)
            scenario_key = hdrs.get("X-Scenario-Key")
            if scenario_key:
                self.uploaded_transcripts_by_key.setdefault(scenario_key, []).append(
                    parsed
                )
        response = super().put_bytes(
            path,
            raw_bytes,
            token=token,
            fence=fence,
            content_type=content_type,
            headers=headers,
        )
        if self._on_put_bytes is not None:
            self._on_put_bytes(path, hdrs)
        return response


def _forbid_sleep(seconds: float) -> None:
    raise AssertionError(f"Unexpected real sleep of {seconds}s during unit test")


def _create_run_for_script(
    organization,
    workspace,
    script: FakeGuestScript,
    *,
    key_prefix: str = "fake-guest-test",
    extra_metadata: dict[str, Any] | None = None,
) -> HostedHarnessJob:
    payload = _v1_payload(scenario_count=script.scenario_count)
    payload["source"] = {
        "kind": str(script.source_kind),
        **(
            {"repository": "future-agi/sample-agent", "ref": "main"}
            if str(script.source_kind) == "github"
            else {"endpoint": "https://agent.example.com", "visibility": "public"}
            if str(script.source_kind) == "remote"
            else {"provider": str(script.provider_name or "vapi")}
        ),
    }
    agent_config: dict[str, Any] = {}
    if str(script.agent_connector) == "vapi":
        agent_config["assistant_id"] = "asst-fake-vapi-1"
    payload["agent"] = {
        "connector": str(script.agent_connector),
        "config": agent_config,
        "secret_refs": {},
    }
    payload["artifacts"]["level"] = "full"
    payload["artifacts"]["max_artifact_bytes"] = 64 * 1024 * 1024

    environment, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"{key_prefix}-env-{script.name}",
        workspace=workspace,
    )
    authoring_attempt = register_attempt(
        environment.id, endpoint_base_url=BASE_URL
    ).attempt
    scenario_keys = [f"case-{index + 1:03d}" for index in range(script.scenario_count)]
    provision_scenarios(
        authoring_attempt,
        {
            "operation": "provision",
            "name": f"Suite for {script.name}",
            "modality": str(script.modality),
            "personas": [
                {
                    "scenario_key": key,
                    "name": f"Persona {idx + 1}",
                    "situation": f"Test situation for {key}",
                    "outcome": "Follow policy accurately",
                }
                for idx, key in enumerate(scenario_keys)
            ],
        },
    )
    environment.refresh_from_db()
    environment.payload = {
        **environment.payload,
        "metadata": {
            **(environment.payload.get("metadata") or {}),
            "authoring_object_key": f"harness/environments/{script.name}.tar.gz",
        },
    }
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run_job, _ = create_selected_harness_run(
        environment,
        scenario_keys=scenario_keys,
        trials=1,
        idempotency_key=f"{key_prefix}-run-{script.name}",
    )
    if extra_metadata:
        run_job.payload = {
            **run_job.payload,
            "metadata": {
                **(run_job.payload.get("metadata") or {}),
                **extra_metadata,
            },
        }
        run_job.save(update_fields=["payload", "updated_at"])
    return run_job


class TestScriptCatalogAndSchema:
    def test_all_13_bundled_scripts_are_present_and_valid(self):
        discovered = list_scripts()
        assert tuple(discovered) == EXPECTED_SCRIPTS
        assert len(discovered) == 13
        for name in discovered:
            script = load_script(name)
            assert script.name == name
            assert script.scenario_count >= 1
            assert len(script.steps) > 0

    def test_voice_vapi_happy_expands_to_52_trials(self):
        script = load_script("voice_vapi_happy")
        assert script.scenario_count == 52
        trial_steps = [step for step in script.steps if isinstance(step, TrialStep)]
        assert len(trial_steps) == 52
        assert {step.trial_ref for step in trial_steps} == set(range(52))

    @pytest.mark.parametrize(
        ("mutation", "match"),
        [
            (lambda doc: doc.update({"modality": "hologram"}), "modality"),
            (
                lambda doc: doc["expected_counts"].update({"passed": 99}),
                "must sum to scenario_count",
            ),
            (
                lambda doc: doc["steps"].append(
                    {
                        "action": "event",
                        "stage": "running",
                        "type": "stage_changed",
                        "payload": {"from": "queued", "to": "completed"},
                    }
                ),
                "stage_changed",
            ),
            (
                lambda doc: doc["steps"].append(
                    {
                        "action": "receipt",
                        "trial_ref": 0,
                        "receipt": {"status": "errored", "world_index": 0},
                    }
                ),
                "errored receipt requires failure",
            ),
            (
                lambda doc: doc["steps"].append(
                    {
                        "action": "receipt",
                        "trial_ref": 0,
                        "receipt": {
                            "status": "skipped",
                            "failure": {
                                "domain": "infrastructure",
                                "stage": "running",
                                "code": "boom",
                                "message": "should fail",
                            },
                        },
                    }
                ),
                "skipped receipt must not include",
            ),
            (
                lambda doc: doc["steps"].append(
                    {
                        "action": "trial",
                        "trial_ref": 5,
                        "receipt": {"status": "passed"},
                    }
                ),
                "exceeds maximum",
            ),
        ],
    )
    def test_invalid_script_rejected_at_load_time(self, mutation, match):
        base: dict[str, Any] = {
            "name": "invalid_sample",
            "description": "Validation check",
            "modality": "text",
            "source_kind": "github",
            "agent_connector": "auto",
            "scenario_count": 1,
            "expected_job_state": "completed",
            "expected_cancel_status": None,
            "expected_counts": {
                "total": 1,
                "passed": 1,
                "failed": 0,
                "errored": 0,
                "skipped": 0,
            },
            "steps": [
                {
                    "action": "event",
                    "stage": "running",
                    "type": "stage_changed",
                    "payload": {"from": "queued", "to": "running"},
                }
            ],
        }
        mutation(base)
        with pytest.raises(ScriptValidationError, match=match):
            parse_script_dict(base)


@pytest.mark.django_db
class TestAll13ScriptsEndToEnd:
    @pytest.mark.parametrize("script_name", EXPECTED_SCRIPTS)
    def test_script_drives_real_django_run_to_expected_terminal_state(
        self, organization, workspace, storage, script_name
    ):
        script = load_script(script_name)
        run_job = _create_run_for_script(organization, workspace, script)

        report = replay_fake_guest(
            run_job,
            script,
            speed=0.0,
            sleep_fn=_forbid_sleep,
            start_time=datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC),
            on_await_cancel=_trigger_real_stop if script_name in STOP_SCRIPTS else None,
        )

        run_job.refresh_from_db()
        assert report.script_name == script_name
        assert report.cancel_received is (script_name in STOP_SCRIPTS)
        assert report.final_job_state == str(script.expected_job_state)
        assert run_job.state == str(script.expected_job_state)
        expected_cancel = (
            str(script.expected_cancel_status)
            if script.expected_cancel_status is not None
            else None
        )
        assert report.final_cancel_status == expected_cancel
        assert cancel_status(run_job) == expected_cancel
        assert report.manifest_sent is True
        assert report.receipts_sent == script.expected_counts.total

        receipts = list(
            HostedHarnessReceipt.no_workspace_objects.filter(job=run_job).values_list(
                "status", flat=True
            )
        )
        assert len(receipts) == script.expected_counts.total
        assert (
            receipts.count(str(ReceiptStatus.PASSED)) == script.expected_counts.passed
        )
        assert (
            receipts.count(str(ReceiptStatus.FAILED)) == script.expected_counts.failed
        )
        assert (
            receipts.count(str(ReceiptStatus.ERRORED)) == script.expected_counts.errored
        )
        assert (
            receipts.count(str(ReceiptStatus.SKIPPED)) == script.expected_counts.skipped
        )

        events = list(
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt_id=report.attempt_id
            ).order_by("sequence")
        )
        assert len(events) == report.events_sent
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        for event in events:
            if not event.accepted:
                continue
            if event.event_type == str(EventType.CALL_MONITOR):
                assert event.payload.get("redacted") is True
                assert "listen_url" not in event.payload
                assert "livekit_token" not in event.payload
                assert event.digest != canonical_digest(event.payload)
            else:
                assert event.digest == canonical_digest(event.payload)
        assert HostedHarnessManifest.no_workspace_objects.filter(
            attempt_id=report.attempt_id
        ).exists()

        if script_name == "voice_vapi_happy":
            assert str(EventType.CALL_CONNECTED) in report.emitted_event_types
            assert str(EventType.CALL_MONITOR) in report.emitted_event_types
            assert str(EventType.SCENARIO_TURN) in report.emitted_event_types
            assert str(EventType.SCENARIO_GRADING) in report.emitted_event_types
            assert str(EventType.HEARTBEAT) in report.emitted_event_types
            connected_count = HostedHarnessEvent.no_workspace_objects.filter(
                attempt_id=report.attempt_id,
                event_type=str(EventType.CALL_CONNECTED),
                accepted=True,
            ).count()
            assert connected_count == 52
            assert CallTranscript.objects.filter(
                call_execution__test_execution_id=run_job.test_execution_id
            ).exists()
        elif script_name == "voice_provider_429":
            assert str(EventType.PROVIDER_PAUSED) in report.emitted_event_types
            assert str(EventType.PROVIDER_RESUMED) in report.emitted_event_types
            assert str(EventType.SCENARIO_RETRIED) in report.emitted_event_types
        elif script_name in {
            "voice_stop_confirmed",
            "voice_stop_unconfirmed",
            "sandbox_stop_cleanup_ok",
            "sandbox_stop_cleanup_failed",
            "endpoint_stop_never_confirmed",
        }:
            expected_stop = {
                "voice_stop_confirmed": (
                    "provider",
                    "confirmed",
                    "provider_call_ended",
                ),
                "voice_stop_unconfirmed": (
                    "provider",
                    "unconfirmed",
                    "provider_call_open",
                ),
                "sandbox_stop_cleanup_ok": ("sandbox", "confirmed", "sandbox_absent"),
                "sandbox_stop_cleanup_failed": (
                    "sandbox",
                    "cleanup_failed",
                    "cleanup_failed",
                ),
                "endpoint_stop_never_confirmed": ("endpoint", "requested", None),
            }[script_name]
            summary = stop_summary(run_job)
            assert summary is not None
            assert (
                summary["kind"],
                summary["status"],
                summary["confirmed_by"],
            ) == expected_stop
            cancelled_calls = CallExecution.no_workspace_objects.filter(
                test_execution_id=run_job.test_execution_id,
                status=CallExecution.CallStatus.CANCELLED,
            ).count()
            assert cancelled_calls == 3
        elif script_name in {
            "chat_code_agent_happy",
            "mcp_tool_log",
            "multi_agent_handoffs",
        }:
            assert ChatMessageModel.objects.filter(
                call_execution__test_execution_id=run_job.test_execution_id
            ).exists()
            calls_with_tools = [
                call
                for call in CallExecution.no_workspace_objects.filter(
                    test_execution_id=run_job.test_execution_id
                )
                if ((call.provider_call_data or {}).get("livekit") or {}).get(
                    "tool_calls"
                )
            ]
            assert len(calls_with_tools) >= 2
            all_statuses = {
                tc.get("status")
                for call in calls_with_tools
                for tc in call.provider_call_data["livekit"]["tool_calls"]
            }
            assert "ok" in all_statuses
            assert "error" in all_statuses
        elif script_name == "legacy_guest_no_turns":
            assert report.rejected_events == ()
            assert report.events_accepted == report.events_sent
            v1_4_types = {
                str(EventType.HEARTBEAT),
                str(EventType.SCENARIO_TURN),
                str(EventType.SCENARIO_GRADING),
                str(EventType.PROVIDER_PAUSED),
                str(EventType.PROVIDER_RESUMED),
                str(EventType.CALL_MONITOR),
            }
            assert v1_4_types.isdisjoint(report.emitted_event_types)
        elif script_name == "infra_failures":
            assert (run_job.failure or {}).get("code") == "world_unavailable"
            errored_codes = {
                (receipt.body.get("failure") or {}).get("code")
                for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
                    job=run_job, status=str(ReceiptStatus.ERRORED)
                )
            }
            assert errored_codes == {"agent_not_ready_in_time", "world_unavailable"}

    def test_stalled_guest_simulates_30s_gap_without_real_sleep(
        self, organization, workspace, storage
    ):
        script = load_script("stalled_guest")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="stalled"
        )
        recorded_sleeps: list[float] = []
        transport = _RecordingDjangoTransport()
        report = replay_fake_guest(
            run_job,
            script,
            transport=transport,
            speed=10.0,
            sleep_fn=recorded_sleeps.append,
            start_time=datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC),
        )
        assert report.max_event_gap_s >= 30.0
        assert 3.0 in recorded_sleeps

        events = list(
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt_id=report.attempt_id
            ).order_by("sequence")
        )
        max_persisted_gap = max(
            (events[i].emitted_at - events[i - 1].emitted_at).total_seconds()
            for i in range(1, len(events))
        )
        assert max_persisted_gap >= 30.0

        trial1_key = _ordered_execution_keys(run_job)[1]
        expected_turns = [
            "Hello, let me check your reservation.",
            "Thanks for checking, I can hear you again.",
        ]
        trial1_receipt = HostedHarnessReceipt.no_workspace_objects.get(
            job=run_job, body__scenario_key=trial1_key
        )
        assert trial1_receipt.status == str(ReceiptStatus.PASSED)
        assert trial1_receipt.body["call"]["turns"] == 2
        uploaded_for_trial1 = transport.uploaded_transcripts_by_key[trial1_key]
        assert [msg["content"] for msg in uploaded_for_trial1[-1]["messages"]] == (
            expected_turns
        )
        persisted_messages = [
            msg
            for row in ChatMessageModel.objects.filter(
                call_execution=trial1_receipt.execution.call_execution
            ).order_by("created_at")
            for msg in row.messages
        ]
        assert persisted_messages == expected_turns

    def test_stalled_guest_cancel_after_resumed_turn_retains_both_turns(
        self, organization, workspace, storage
    ):
        script = load_script("stalled_guest")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="stalled-cancel-resumed"
        )
        execution_keys = _ordered_execution_keys(run_job)
        trial1_key = execution_keys[1]
        cancel_event = threading.Event()

        def _cancel_on_resumed_turn(path: str, payload: dict[str, object]) -> None:
            if not path.endswith("/events/"):
                return
            events = payload.get("events")
            if not isinstance(events, list):
                return
            for event in events:
                if (
                    isinstance(event, dict)
                    and event.get("type") == str(EventType.SCENARIO_TURN)
                    and (event.get("payload") or {}).get("scenario_key") == trial1_key
                    and (event.get("payload") or {}).get("turn") == 1
                ):
                    cancel_event.set()

        transport = _RecordingDjangoTransport(on_post_json=_cancel_on_resumed_turn)
        report = replay_fake_guest(
            run_job,
            script,
            transport=transport,
            speed=0.0,
            sleep_fn=_forbid_sleep,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert report.stopped_externally is True
        assert report.cancel_received is True
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert not any(
            event["type"] == str(EventType.SCENARIO_GRADING)
            and event["payload"].get("scenario_key") == trial1_key
            for event in transport.posted_events
        )
        assert not any(
            result["scenario_key"] == trial1_key
            and result["status"] == str(ReceiptStatus.PASSED)
            for result in transport.posted_results
        )

        trial1_receipt = HostedHarnessReceipt.no_workspace_objects.get(
            job=run_job, body__scenario_key=trial1_key
        )
        assert trial1_receipt.status == str(ReceiptStatus.ERRORED)
        assert (trial1_receipt.body.get("failure") or {}).get("code") == "user_canceled"
        assert trial1_receipt.body["call"]["turns"] == 2
        expected_turns = [
            "Hello, let me check your reservation.",
            "Thanks for checking, I can hear you again.",
        ]
        uploaded_for_trial1 = transport.uploaded_transcripts_by_key[trial1_key]
        assert [msg["content"] for msg in uploaded_for_trial1[-1]["messages"]] == (
            expected_turns
        )
        persisted_messages = [
            msg
            for row in ChatMessageModel.objects.filter(
                call_execution=trial1_receipt.execution.call_execution
            ).order_by("created_at")
            for msg in row.messages
        ]
        assert persisted_messages == expected_turns
        trial2_receipt = HostedHarnessReceipt.no_workspace_objects.get(
            job=run_job, body__scenario_key=execution_keys[2]
        )
        assert trial2_receipt.status == str(ReceiptStatus.SKIPPED)

    def test_cancel_during_artifact_upload_aborts_normal_receipt(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cancel-during-put"
        )
        execution_keys = _ordered_execution_keys(run_job)
        trial0_key = execution_keys[0]
        cancel_event = threading.Event()
        put_triggered = False

        def _cancel_during_put(_path: str, headers: dict[str, str]) -> None:
            nonlocal put_triggered
            if (
                headers.get("X-Artifact-Kind") == "transcript"
                and headers.get("X-Scenario-Key") == trial0_key
            ):
                put_triggered = True
                cancel_event.set()

        transport = _RecordingDjangoTransport(on_put_bytes=_cancel_during_put)
        report = replay_fake_guest(
            run_job,
            script,
            transport=transport,
            speed=0.0,
            sleep_fn=_forbid_sleep,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert put_triggered is True
        assert report.stopped_externally is True
        assert report.cancel_received is True
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"
        assert not any(
            result["status"] in {str(ReceiptStatus.PASSED), str(ReceiptStatus.FAILED)}
            for result in transport.posted_results
        )

        receipts_by_key = {
            receipt.body["scenario_key"]: receipt
            for receipt in HostedHarnessReceipt.no_workspace_objects.filter(job=run_job)
        }
        assert len(receipts_by_key) == 4
        trial0_receipt = receipts_by_key[trial0_key]
        assert trial0_receipt.status == str(ReceiptStatus.ERRORED)
        assert (trial0_receipt.body.get("failure") or {}).get("code") == "user_canceled"
        assert trial0_receipt.body["call"]["turns"] == 2
        assert trial0_receipt.body["call"]["transcript_artifact"] is not None
        for skipped_key in execution_keys[1:]:
            assert receipts_by_key[skipped_key].status == str(ReceiptStatus.SKIPPED)

    def test_mid_trial_cancel_during_first_turn_stops_immediately(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="mid-trial-turn0"
        )
        execution_keys = _ordered_execution_keys(run_job)
        trial0_key = execution_keys[0]
        transport = _RecordingDjangoTransport()
        cancel_event = threading.Event()
        sleep_calls = 0

        def _cancel_during_first_turn_delay(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if any(
                event["type"] == str(EventType.SCENARIO_STARTED)
                and event["payload"].get("scenario_key") == trial0_key
                for event in transport.posted_events
            ):
                cancel_event.set()

        report = replay_fake_guest(
            run_job,
            script,
            transport=transport,
            speed=100.0,
            sleep_fn=_cancel_during_first_turn_delay,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert sleep_calls >= 1
        assert report.stopped_externally is True
        assert report.cancel_received is True
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"

        trial0_event_types = [
            event["type"]
            for event in transport.posted_events
            if event["payload"].get("scenario_key") == trial0_key
        ]
        assert str(EventType.SCENARIO_STARTED) in trial0_event_types
        assert str(EventType.SCENARIO_TURN) not in trial0_event_types
        assert str(EventType.SCENARIO_GRADING) not in trial0_event_types
        assert transport.uploaded_transcripts == []

        receipts_by_key = {
            receipt.body["scenario_key"]: receipt
            for receipt in HostedHarnessReceipt.no_workspace_objects.filter(job=run_job)
        }
        assert len(receipts_by_key) == 4
        trial0_receipt = receipts_by_key[trial0_key]
        assert trial0_receipt.status == str(ReceiptStatus.ERRORED)
        assert (trial0_receipt.body.get("failure") or {}).get("code") == "user_canceled"
        assert trial0_receipt.body["call"]["turns"] == 0
        assert trial0_receipt.body["call"]["transcript_artifact"] is None
        for skipped_key in execution_keys[1:]:
            assert receipts_by_key[skipped_key].status == str(ReceiptStatus.SKIPPED)

    def test_mid_trial_cancel_preserves_only_emitted_turns(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="mid-trial-turn1"
        )
        trial0_key = _ordered_execution_keys(run_job)[0]
        transport = _RecordingDjangoTransport()
        cancel_event = threading.Event()

        def _cancel_during_second_turn_delay(_seconds: float) -> None:
            emitted_turns = [
                event
                for event in transport.posted_events
                if event["type"] == str(EventType.SCENARIO_TURN)
                and event["payload"].get("scenario_key") == trial0_key
            ]
            if len(emitted_turns) >= 1:
                cancel_event.set()

        report = replay_fake_guest(
            run_job,
            script,
            transport=transport,
            speed=100.0,
            sleep_fn=_cancel_during_second_turn_delay,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert report.stopped_externally is True
        assert run_job.state == HostedHarnessJob.State.CANCELED

        trial0_turn_events = [
            event
            for event in transport.posted_events
            if event["type"] == str(EventType.SCENARIO_TURN)
            and event["payload"].get("scenario_key") == trial0_key
        ]
        assert len(trial0_turn_events) == 1
        assert trial0_turn_events[0]["payload"]["turn"] == 0
        assert not any(
            event["type"] == str(EventType.SCENARIO_GRADING)
            and event["payload"].get("scenario_key") == trial0_key
            for event in transport.posted_events
        )
        assert len(transport.uploaded_transcripts) == 1
        assert len(transport.uploaded_transcripts[0]["messages"]) == 1
        assert (
            transport.uploaded_transcripts[0]["messages"][0]["content"]
            == trial0_turn_events[0]["payload"]["text"]
        )

        trial0_receipt = HostedHarnessReceipt.no_workspace_objects.get(
            job=run_job, body__scenario_key=trial0_key
        )
        assert trial0_receipt.status == str(ReceiptStatus.ERRORED)
        assert trial0_receipt.body["call"]["turns"] == 1
        assert trial0_receipt.body["call"]["transcript_artifact"] is not None
        chat_rows = list(
            ChatMessageModel.objects.filter(
                call_execution=trial0_receipt.execution.call_execution
            ).order_by("created_at")
        )
        assert len(chat_rows) == 1
        assert chat_rows[0].messages == [trial0_turn_events[0]["payload"]["text"]]

    @pytest.mark.parametrize("script_name", STOP_SCRIPTS)
    def test_stop_scripts_do_not_self_cancel_without_signal(
        self, organization, workspace, storage, script_name
    ):
        script = load_script(script_name)
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix=f"no-self-cancel-{script_name}"
        )

        report = replay_fake_guest(
            run_job,
            script,
            speed=0.0,
            sleep_fn=_forbid_sleep,
        )
        run_job.refresh_from_db()
        assert report.cancel_received is False
        assert report.stopped_externally is False
        assert report.manifest_sent is False
        assert run_job.state == HostedHarnessJob.State.RUNNING
        assert run_job.cancel_requested_at is None
        assert cancel_status(run_job) is None
        receipt_statuses = list(
            HostedHarnessReceipt.no_workspace_objects.filter(job=run_job).values_list(
                "status", flat=True
            )
        )
        assert receipt_statuses == [str(ReceiptStatus.PASSED)]

    @pytest.mark.parametrize(
        ("script_name", "expected_state", "expected_cancel_status"),
        [
            ("voice_stop_unconfirmed", HostedHarnessJob.State.CANCELED, "unconfirmed"),
            (
                "sandbox_stop_cleanup_failed",
                HostedHarnessJob.State.CLEANING_UP,
                "cleanup_failed",
            ),
            (
                "endpoint_stop_never_confirmed",
                HostedHarnessJob.State.CANCELED,
                "requested",
            ),
        ],
    )
    def test_early_external_cancel_on_stop_script_preserves_configured_outcome(
        self,
        organization,
        workspace,
        storage,
        script_name,
        expected_state,
        expected_cancel_status,
    ):
        script = load_script(script_name)
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix=f"early-stop-{script_name}"
        )
        trial1_key = _ordered_execution_keys(run_job)[1]
        cancel_event = threading.Event()

        def _cancel_during_trial1(_seconds: float) -> None:
            if HostedHarnessEvent.no_workspace_objects.filter(
                attempt__job=run_job,
                event_type=str(EventType.SCENARIO_STARTED),
                payload__scenario_key=trial1_key,
            ).exists():
                request_cancellation(run_job, "user_canceled")
                cancel_event.set()

        report = replay_fake_guest(
            run_job,
            script,
            speed=100.0,
            sleep_fn=_cancel_during_trial1,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert report.stopped_externally is True
        assert report.cancel_received is True
        assert run_job.state == expected_state
        assert cancel_status(run_job) == expected_cancel_status

    def test_same_run_stop_then_resume_completes_only_unfinished_trials(
        self, organization, workspace, storage
    ):
        script = load_script("sandbox_stop_cleanup_ok")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix="stop-resume",
            extra_metadata={
                "fake_guest_script": "sandbox_stop_cleanup_ok",
                "fake_guest_speed": 0,
            },
        )
        first_report = replay_fake_guest(
            run_job,
            script,
            speed=0.0,
            sleep_fn=_forbid_sleep,
            on_await_cancel=_trigger_real_stop,
        )
        run_job.refresh_from_db()
        run_job.test_execution.refresh_from_db()
        assert first_report.attempt_number == 1
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"

        execution_keys = _ordered_execution_keys(run_job)
        trial0_key = execution_keys[0]
        trial0_receipt_before = HostedHarnessReceipt.no_workspace_objects.get(
            job=run_job, attempt_number=1, body__scenario_key=trial0_key
        )
        trial0_call_before = CallExecution.no_workspace_objects.get(
            id=trial0_receipt_before.execution.call_execution_id
        )
        trial0_messages_before = list(
            ChatMessageModel.objects.filter(
                call_execution=trial0_call_before
            ).values_list("id", "messages")
        )

        with (
            override_settings(
                HARNESS_PUBLIC_BASE_URL=BASE_URL,
                HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
                TESTING=True,
                ENV_TYPE="test",
                HARNESS_FAKE_GUEST_BASE_URL="",
                HARNESS_FAKE_GUEST_SYNC=True,
            ),
            patch(
                "simulate.temporal.client._start_hosted_harness_gateway_workflow_async"
            ) as temporal_start,
            patch(
                "simulate.temporal.client._hosted_harness_gateway_workflow_running_async"
            ) as temporal_running,
        ):
            resumed_call_ids = resume_run(run_job.test_execution, user=None)

        temporal_start.assert_not_called()
        temporal_running.assert_not_called()
        assert len(resumed_call_ids) == 3

        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.COMPLETED
        assert run_job.current_attempt_number == 2

        assert not HostedHarnessReceipt.no_workspace_objects.filter(
            job=run_job, attempt_number=2, body__scenario_key=trial0_key
        ).exists()
        assert not HostedHarnessEvent.no_workspace_objects.filter(
            attempt__job=run_job,
            attempt__attempt_number=2,
            payload__scenario_key=trial0_key,
        ).exists()
        trial0_call_after = CallExecution.no_workspace_objects.get(
            id=trial0_call_before.id
        )
        assert trial0_call_after.status == trial0_call_before.status
        assert (
            list(
                ChatMessageModel.objects.filter(
                    call_execution=trial0_call_after
                ).values_list("id", "messages")
            )
            == trial0_messages_before
        )

        attempt2_receipts = {
            receipt.body["scenario_key"]: receipt.status
            for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
                job=run_job, attempt_number=2
            )
        }
        assert attempt2_receipts == {
            key: str(ReceiptStatus.PASSED) for key in execution_keys[1:]
        }
        attempt2_manifest = HostedHarnessManifest.no_workspace_objects.get(
            attempt__job=run_job, attempt__attempt_number=2
        )
        assert attempt2_manifest.complete is True

    def test_auto_provision_if_empty_drives_bare_hosted_job(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        payload = _v1_payload(scenario_count=script.scenario_count)
        payload["artifacts"]["level"] = "full"
        payload["artifacts"]["max_artifact_bytes"] = 64 * 1024 * 1024
        bare_job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key="fake-guest-bare-autoprovision",
            workspace=workspace,
        )

        report = replay_fake_guest(
            bare_job,
            script,
            speed=0.0,
            sleep_fn=_forbid_sleep,
            auto_provision_if_empty=True,
        )
        bare_job.refresh_from_db()
        assert report.final_job_state == str(ExpectedJobState.COMPLETED)
        assert bare_job.state == HostedHarnessJob.State.COMPLETED
        assert report.receipts_sent == 3


@pytest.mark.django_db
class TestHttpTransportAndAuth:
    def test_http_transport_sends_exact_headers_digests_and_paths(
        self, organization, workspace
    ):
        captured_requests: list[dict[str, Any]] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                parsed = json.loads(raw.decode("utf-8"))
                captured_requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "fence": self.headers.get("X-Harness-Fence"),
                        "body": parsed,
                    }
                )
                if self.path.endswith("/events/"):
                    max_seq = max(event["sequence"] for event in parsed["events"])
                    response_body = {"acked_through_sequence": max_seq, "rejected": []}
                else:
                    response_body = {"accepted": True, "duplicate": False}
                encoded = json.dumps(response_body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                captured_requests.append(
                    {
                        "method": "PUT",
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "fence": self.headers.get("X-Harness-Fence"),
                        "kind": self.headers.get("X-Artifact-Kind"),
                        "size": self.headers.get("X-Artifact-Size"),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                )
                encoded = json.dumps(
                    {
                        "artifact_id": f"sha256:{hashlib.sha256(raw).hexdigest()}",
                        "duplicate": False,
                    }
                ).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            script = load_script("legacy_guest_no_turns")
            run_job = _create_run_for_script(
                organization, workspace, script, key_prefix="http-wire"
            )
            capability = register_attempt(
                run_job.id, endpoint_base_url=f"http://127.0.0.1:{port}"
            )
            report = replay_fake_guest(
                run_job,
                script,
                base_url=f"http://127.0.0.1:{port}",
                capability=capability,
                speed=0.0,
                sleep_fn=_forbid_sleep,
            )
        finally:
            server.shutdown()
            server.server_close()

        assert report.events_sent > 0
        assert report.receipts_sent == 3
        assert report.manifest_sent is True
        expected_auth = f"Bearer {capability.token}"
        for req in captured_requests:
            assert req["auth"] == expected_auth
            assert req["fence"] == capability.fence
        event_posts = [r for r in captured_requests if r["path"].endswith("/events/")]
        assert event_posts
        for post in event_posts:
            for event in post["body"]["events"]:
                assert event["digest"] == canonical_digest(event["payload"])
        receipt_posts = [
            r for r in captured_requests if r["path"].endswith("/results/")
        ]
        assert len(receipt_posts) == 3
        for post in receipt_posts:
            unsigned = {k: v for k, v in post["body"].items() if k != "digest"}
            assert post["body"]["digest"] == canonical_digest(unsigned)
        artifact_puts = [r for r in captured_requests if r["method"] == "PUT"]
        assert {put["kind"] for put in artifact_puts} >= {"build", "result", "log"}
        for put in artifact_puts:
            assert put["path"].endswith(f"/artifacts/{put['sha256']}/")

    def test_http_transport_rejects_invalid_base_url(self):
        with pytest.raises(ValueError, match="http\\(s\\)"):
            HttpTransport("not-a-url")

    def test_tampered_attempt_token_fails_closed(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="bad-auth"
        )
        capability = register_attempt(run_job.id, endpoint_base_url=BASE_URL)
        bad_capability = type(capability)(
            attempt=capability.attempt,
            token="wrong-token",
            fence=capability.fence,
            document=capability.document,
            admitted_parallelism=capability.admitted_parallelism,
        )
        with pytest.raises(FakeGuestReplayError, match="HTTP 401"):
            replay_fake_guest(
                run_job,
                script,
                capability=bad_capability,
                speed=0.0,
                sleep_fn=_forbid_sleep,
            )


@pytest.mark.django_db
class TestGuestDriverGuardAndSwitch:
    def test_fake_driver_blocked_when_not_in_test_mode(self):
        with override_settings(
            HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
            TESTING=False,
            TEST=False,
            ALLOW_FAKE_HARNESS_GUEST=False,
            ENV_TYPE="local",
        ):
            with pytest.raises(FakeGuestDriverForbiddenError):
                start_hosted_harness_gateway_workflow(
                    "00000000-0000-0000-0000-000000000001",
                    BASE_URL,
                    2,
                    1.0,
                    15.0,
                )

    @pytest.mark.parametrize("env_type", ["prod", "staging", "dev"])
    def test_fake_driver_blocked_in_non_local_environments_even_with_flag(
        self, env_type
    ):
        with override_settings(
            HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
            TESTING=True,
            ALLOW_FAKE_HARNESS_GUEST=True,
            ENV_TYPE=env_type,
        ):
            with pytest.raises(FakeGuestDriverForbiddenError):
                start_hosted_harness_gateway_workflow(
                    "00000000-0000-0000-0000-000000000001",
                    BASE_URL,
                    2,
                    1.0,
                    15.0,
                )

    def test_unsupported_guest_driver_fails_closed(self):
        with override_settings(HARNESS_GUEST_DRIVER="unknown_driver"):
            with pytest.raises(ValueError, match="Unsupported HARNESS_GUEST_DRIVER"):
                start_hosted_harness_gateway_workflow(
                    "00000000-0000-0000-0000-000000000001",
                    BASE_URL,
                    2,
                    1.0,
                    15.0,
                )

    def test_fake_driver_dispatches_in_test_mode_without_temporal(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix="driver-dispatch",
            extra_metadata={
                "fake_guest_script": "legacy_guest_no_turns",
                "fake_guest_speed": 0,
            },
        )
        with (
            override_settings(
                HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
                TESTING=True,
                ENV_TYPE="test",
                HARNESS_FAKE_GUEST_BASE_URL="",
                HARNESS_FAKE_GUEST_SYNC=True,
            ),
            patch(
                "simulate.temporal.client._start_hosted_harness_gateway_workflow_async"
            ) as temporal_start,
        ):
            workflow_id = start_hosted_harness_gateway_workflow(
                str(run_job.id), BASE_URL, 2, 1.0, 15.0
            )

        temporal_start.assert_not_called()
        assert workflow_id == f"fake-guest-{run_job.id}"
        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.COMPLETED

    def test_fake_driver_allowed_via_explicit_e2e_flag_when_testing_false(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="driver-e2e-flag"
        )
        with (
            override_settings(
                HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
                TESTING=False,
                TEST=False,
                ALLOW_FAKE_HARNESS_GUEST=True,
                ENV_TYPE="local",
                HARNESS_FAKE_GUEST_SCRIPT="legacy_guest_no_turns",
                HARNESS_FAKE_GUEST_SPEED=0.0,
                HARNESS_FAKE_GUEST_BASE_URL="",
                HARNESS_FAKE_GUEST_SYNC=True,
            ),
            patch(
                "simulate.temporal.client._start_hosted_harness_gateway_workflow_async"
            ) as temporal_start,
        ):
            workflow_id = start_hosted_harness_gateway_workflow(
                str(run_job.id), BASE_URL, 2, 1.0, 15.0
            )

        temporal_start.assert_not_called()
        assert workflow_id == f"fake-guest-{run_job.id}"
        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.COMPLETED

    def test_cancel_workflow_routes_to_fake_driver_without_temporal(self):
        with (
            override_settings(
                HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
                TESTING=True,
                ENV_TYPE="test",
            ),
            patch(
                "simulate.temporal.client._cancel_hosted_harness_gateway_workflow_async"
            ) as temporal_cancel,
        ):
            cancel_hosted_harness_gateway_workflow(
                "00000000-0000-0000-0000-000000000099"
            )
        temporal_cancel.assert_not_called()

    def test_allow_completed_replay_false_does_not_relaunch_settled_job(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix="no-replay",
            extra_metadata={
                "fake_guest_script": "legacy_guest_no_turns",
                "fake_guest_speed": 0,
            },
        )
        with override_settings(
            HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
            TESTING=True,
            ENV_TYPE="test",
            HARNESS_FAKE_GUEST_BASE_URL="",
            HARNESS_FAKE_GUEST_SYNC=True,
        ):
            first_wf = start_hosted_harness_gateway_workflow(
                str(run_job.id),
                BASE_URL,
                2,
                1.0,
                15.0,
                allow_completed_replay=False,
            )
            second_wf = start_hosted_harness_gateway_workflow(
                str(run_job.id),
                BASE_URL,
                2,
                1.0,
                15.0,
                allow_completed_replay=False,
            )
        assert first_wf == second_wf == f"fake-guest-{run_job.id}"
        assert (
            HostedHarnessAttempt.no_workspace_objects.filter(job=run_job).count() == 1
        )

    def test_owner_checked_cleanup_does_not_remove_newer_active_run(self):
        job_key = "00000000-0000-0000-0000-000000000777"
        newer_run = _ActiveFakeGuestRun(
            run_token="newer-token",
            workflow_id=f"fake-guest-{job_key}",
            cancel_event=threading.Event(),
            done_event=threading.Event(),
        )
        with _ACTIVE_RUNS_LOCK:
            _ACTIVE_RUNS[job_key] = newer_run
        try:
            _release_active_run(job_key, "stale-token")
            assert is_fake_guest_workflow_running(job_key) is True
            assert newer_run.done_event.is_set() is False
            assert signal_fake_guest_cancel(job_key) is True
            assert newer_run.cancel_event.is_set() is True
        finally:
            _release_active_run(job_key, "newer-token")
        assert is_fake_guest_workflow_running(job_key) is False
        assert newer_run.done_event.is_set() is True


@pytest.mark.django_db(transaction=True)
class TestConcurrentFakeGuestDispatch:
    def test_concurrent_duplicate_dispatch_is_idempotent_and_cancellable(
        self, organization, workspace, storage
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix="concurrent-dispatch",
            extra_metadata={
                "fake_guest_script": "voice_stop_confirmed",
                "fake_guest_speed": 0,
            },
        )
        entered_await_cancel = threading.Event()
        original_await_cancel = FakeGuestReplayer._execute_await_cancel

        def _track_await_cancel(replayer_self: FakeGuestReplayer, step: Any) -> bool:
            entered_await_cancel.set()
            return original_await_cancel(replayer_self, step)

        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[BaseException] = []

        def _dispatch_worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                results.append(
                    start_hosted_harness_gateway_workflow(
                        str(run_job.id), BASE_URL, 2, 1.0, 15.0
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with (
            override_settings(
                HARNESS_GUEST_DRIVER=str(GuestDriver.FAKE),
                TESTING=True,
                ENV_TYPE="test",
                HARNESS_FAKE_GUEST_BASE_URL="",
                HARNESS_FAKE_GUEST_SYNC=False,
                HARNESS_FAKE_GUEST_CANCEL_TIMEOUT_SECONDS=10.0,
            ),
            patch.object(
                FakeGuestReplayer, "_execute_await_cancel", _track_await_cancel
            ),
        ):
            threads = [
                threading.Thread(target=_dispatch_worker),
                threading.Thread(target=_dispatch_worker),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)

            try:
                assert errors == []
                assert results == [
                    f"fake-guest-{run_job.id}",
                    f"fake-guest-{run_job.id}",
                ]
                assert entered_await_cancel.wait(timeout=5.0)
                assert hosted_harness_gateway_workflow_running(str(run_job.id)) is True
                assert (
                    HostedHarnessAttempt.no_workspace_objects.filter(
                        job=run_job
                    ).count()
                    == 1
                )
                run_job.refresh_from_db()
                assert run_job.state == HostedHarnessJob.State.RUNNING
                assert cancel_status(run_job) is None

                third_wf = start_hosted_harness_gateway_workflow(
                    str(run_job.id), BASE_URL, 2, 1.0, 15.0
                )
                assert third_wf == f"fake-guest-{run_job.id}"
                assert (
                    HostedHarnessAttempt.no_workspace_objects.filter(
                        job=run_job
                    ).count()
                    == 1
                )

                request_cancellation(run_job, "user_canceled")
                cancel_hosted_harness_gateway_workflow(str(run_job.id))
                assert wait_for_fake_guest_workflow(str(run_job.id), timeout=5.0)
            finally:
                cancel_hosted_harness_gateway_workflow(str(run_job.id))
                wait_for_fake_guest_workflow(str(run_job.id), timeout=5.0)

        assert is_fake_guest_workflow_running(str(run_job.id)) is False
        assert (
            HostedHarnessAttempt.no_workspace_objects.filter(job=run_job).count() == 1
        )
        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"


@pytest.mark.django_db
class TestSimulateFakeGuestCommand:
    def test_list_scripts_outputs_all_13_names(self):
        stdout = io.StringIO()
        call_command("simulate_fake_guest", "--list-scripts", stdout=stdout)
        names = [
            line.strip() for line in stdout.getvalue().splitlines() if line.strip()
        ]
        assert tuple(names) == EXPECTED_SCRIPTS

    def test_command_replays_script_and_outputs_summary_json(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cli-run"
        )
        stdout = io.StringIO()
        call_command(
            "simulate_fake_guest",
            "--job",
            str(run_job.id),
            "--script",
            "chat_code_agent_happy",
            "--speed",
            "0",
            stdout=stdout,
        )
        summary = json.loads(stdout.getvalue())
        assert summary["script"] == "chat_code_agent_happy"
        assert summary["job_id"] == str(run_job.id)
        assert summary["receipts_sent"] == 4
        assert summary["final_job_state"] == str(ExpectedJobState.COMPLETED)
        assert summary["manifest_sent"] is True

    def test_command_without_base_url_honors_db_cancel_during_upload(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cli-db-cancel"
        )
        execution_keys = _ordered_execution_keys(run_job)
        trial0_key = execution_keys[0]
        original_put_bytes = DjangoClientTransport.put_bytes
        cancel_triggered = False

        def _request_db_cancel_on_trial0_upload(
            transport_self: DjangoClientTransport,
            path: str,
            raw_bytes: bytes,
            *,
            token: str,
            fence: str,
            content_type: str,
            headers: dict[str, str] | None = None,
        ):
            nonlocal cancel_triggered
            response = original_put_bytes(
                transport_self,
                path,
                raw_bytes,
                token=token,
                fence=fence,
                content_type=content_type,
                headers=headers,
            )
            if (
                not cancel_triggered
                and (headers or {}).get("X-Artifact-Kind") == "transcript"
                and (headers or {}).get("X-Scenario-Key") == trial0_key
            ):
                cancel_triggered = True
                request_cancellation(run_job, "user_canceled")
            return response

        stdout = io.StringIO()
        with patch.object(
            DjangoClientTransport, "put_bytes", _request_db_cancel_on_trial0_upload
        ):
            call_command(
                "simulate_fake_guest",
                "--job",
                str(run_job.id),
                "--script",
                "chat_code_agent_happy",
                "--speed",
                "0",
                stdout=stdout,
            )

        assert cancel_triggered is True
        summary = json.loads(stdout.getvalue())
        assert summary["final_job_state"] == str(ExpectedJobState.CANCELED)
        assert summary["final_cancel_status"] == "confirmed"
        assert summary["cancel_received"] is True

        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"

        receipts_by_key = {
            receipt.body["scenario_key"]: receipt
            for receipt in HostedHarnessReceipt.no_workspace_objects.filter(job=run_job)
        }
        assert len(receipts_by_key) == 4
        assert not any(
            receipt.status in {str(ReceiptStatus.PASSED), str(ReceiptStatus.FAILED)}
            for receipt in receipts_by_key.values()
        )
        trial0_receipt = receipts_by_key[trial0_key]
        assert trial0_receipt.status == str(ReceiptStatus.ERRORED)
        assert (trial0_receipt.body.get("failure") or {}).get("code") == "user_canceled"
        assert trial0_receipt.body["call"]["turns"] == 2
        for skipped_key in execution_keys[1:]:
            assert receipts_by_key[skipped_key].status == str(ReceiptStatus.SKIPPED)

    def test_command_rejects_invalid_args_and_prod_env(self):
        with pytest.raises(CommandError, match="--job is required"):
            call_command("simulate_fake_guest", "--script", "legacy_guest_no_turns")
        with pytest.raises(CommandError, match="--script is required"):
            call_command(
                "simulate_fake_guest",
                "--job",
                "00000000-0000-0000-0000-000000000001",
            )
        with pytest.raises(CommandError, match="--speed must be >= 0"):
            call_command(
                "simulate_fake_guest",
                "--job",
                "00000000-0000-0000-0000-000000000001",
                "--script",
                "legacy_guest_no_turns",
                "--speed",
                "-1",
            )
        with override_settings(ENV_TYPE="prod"):
            with pytest.raises(CommandError, match="forbidden"):
                call_command(
                    "simulate_fake_guest",
                    "--job",
                    "00000000-0000-0000-0000-000000000001",
                    "--script",
                    "legacy_guest_no_turns",
                    "--speed",
                    "0",
                )

    def test_replayer_timing_and_listen_url_override_hooks(
        self, organization, workspace, storage
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="hook-timing"
        )
        recorded_sleeps: list[float] = []
        sentinel = "wss://monitor.vapi.example/listen/unit-test-sentinel"

        report = replay_fake_guest(
            run_job,
            "voice_provider_429",
            speed=0.0,
            sleep_fn=recorded_sleeps.append,
            pre_terminal_delay_s=2.5,
            listen_url_override=sentinel,
        )

        assert report.final_job_state == HostedHarnessJob.State.COMPLETED
        assert 2.5 in recorded_sleeps
        assert HostedHarnessEvent.objects.filter(
            attempt__job=run_job, event_type="call_monitor"
        ).exists()
        monitor_payloads = list(
            HostedHarnessEvent.objects.filter(
                attempt__job=run_job, event_type="call_monitor"
            ).values_list("payload", flat=True)
        )
        assert all(sentinel not in json.dumps(payload) for payload in monitor_payloads)

    def test_replayer_post_cancel_delay_runs_after_cancel_signal(
        self, organization, workspace, storage
    ):
        script = load_script("voice_stop_confirmed")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="hook-cancel-delay"
        )
        recorded_sleeps: list[float] = []

        def trigger_cancel(job, event):
            request_cancellation(job, "user_canceled")
            event.set()

        report = replay_fake_guest(
            run_job,
            "voice_stop_confirmed",
            speed=0.0,
            sleep_fn=recorded_sleeps.append,
            on_await_cancel=trigger_cancel,
            post_cancel_delay_s=1.75,
        )

        assert report.cancel_received is True
        assert 1.75 in recorded_sleeps

    def test_dispatch_faults_pop_refuse_then_timeout(
        self, organization, workspace, storage
    ):
        from simulate.testing.fake_guest.driver import (
            FakeGuestDispatchFault,
            dispatch_fake_guest_workflow,
        )

        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="hook-dispatch-fault"
        )
        fault_holder = run_job.environment or run_job
        payload = dict(fault_holder.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["fake_guest_script"] = "legacy_guest_no_turns"
        metadata["fake_guest_speed"] = 0.0
        metadata["fake_guest_dispatch_faults"] = [
            FakeGuestDispatchFault.REFUSE.value,
            FakeGuestDispatchFault.TIMEOUT.value,
        ]
        payload["metadata"] = metadata
        fault_holder.payload = payload
        fault_holder.save(update_fields=["payload", "updated_at"])

        with override_settings(
            HARNESS_GUEST_DRIVER="fake",
            ALLOW_FAKE_HARNESS_GUEST=True,
            HARNESS_FAKE_GUEST_SYNC=True,
            HARNESS_FAKE_GUEST_BASE_URL="",
        ):
            with pytest.raises(
                ConnectionRefusedError, match="fake_guest_dispatch_refused"
            ):
                dispatch_fake_guest_workflow(
                    str(run_job.id),
                    endpoint_base_url="https://platform.example",
                )
            with pytest.raises(TimeoutError, match="fake_guest_dispatch_unconfirmed"):
                dispatch_fake_guest_workflow(
                    str(run_job.id),
                    endpoint_base_url="https://platform.example",
                )

        run_job.refresh_from_db()
        assert run_job.state == HostedHarnessJob.State.COMPLETED

    def test_replayer_trial_active_delay_and_usage_report_hooks(
        self, organization, workspace, storage
    ):
        script = load_script("legacy_guest_no_turns")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="hook-usage-delay"
        )
        recorded_sleeps: list[float] = []

        report = replay_fake_guest(
            run_job,
            "legacy_guest_no_turns",
            speed=0.0,
            sleep_fn=recorded_sleeps.append,
            trial_active_delay_s=3.25,
            trial_active_delay_ref=1,
            emit_usage_report=True,
        )

        assert report.final_job_state == HostedHarnessJob.State.COMPLETED
        assert recorded_sleeps.count(3.25) == 1

        grading_script = load_script("chat_code_agent_happy")
        grading_job = _create_run_for_script(
            organization, workspace, grading_script, key_prefix="hook-grading-delay"
        )
        grading_sleeps: list[float] = []
        grading_report = replay_fake_guest(
            grading_job,
            "chat_code_agent_happy",
            speed=0.0,
            sleep_fn=grading_sleeps.append,
            trial_grading_delay_s=2.75,
            trial_grading_delay_ref=1,
        )
        assert grading_report.final_job_state == HostedHarnessJob.State.COMPLETED
        assert grading_sleeps.count(2.75) == 1
        attempt = HostedHarnessAttempt.no_workspace_objects.get(id=report.attempt_id)
        assert isinstance(attempt.usage_report, dict)
        records = attempt.usage_report.get("records") or []
        assert len(records) == 3
        assert all(record["action"] == "text_call" for record in records)
        assert all(record["amount"] == 1000.0 for record in records)

    def test_listen_url_override_resolves_from_cache_without_job_metadata(
        self, organization, workspace, storage
    ):
        from django.core.cache import cache

        from simulate.testing.fake_guest import (
            fake_guest_listen_url_cache_key,
            set_fake_guest_listen_url_override,
        )
        from simulate.testing.fake_guest.driver import (
            _resolve_listen_url_override,
            dispatch_fake_guest_workflow,
        )

        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-listen-url"
        )
        assert run_job.environment_id is not None
        parent_env = HostedHarnessJob.no_workspace_objects.get(
            id=run_job.environment_id
        )
        env_sentinel = "wss://monitor.vapi.example/listen/cache-env-sentinel"
        job_sentinel = "wss://monitor.vapi.example/listen/cache-job-sentinel"

        try:
            set_fake_guest_listen_url_override(parent_env.id, env_sentinel)
            assert (
                cache.get(fake_guest_listen_url_cache_key(parent_env.id))
                == env_sentinel
            )
            assert _resolve_listen_url_override(run_job) == env_sentinel

            # Public job metadata must never contain fake_guest_listen_url or the sentinel.
            assert env_sentinel not in json.dumps(parent_env.payload or {})
            assert env_sentinel not in json.dumps(run_job.payload or {})
            assert "fake_guest_listen_url" not in (
                (parent_env.payload or {}).get("metadata") or {}
            )
            assert "fake_guest_listen_url" not in (
                (run_job.payload or {}).get("metadata") or {}
            )

            # Direct job_id override takes precedence over parent environment_id.
            set_fake_guest_listen_url_override(run_job.id, job_sentinel)
            assert _resolve_listen_url_override(run_job) == job_sentinel
            set_fake_guest_listen_url_override(run_job.id, None)
            assert _resolve_listen_url_override(run_job) == env_sentinel

            # Dispatch passes the cache-backed override to replay_fake_guest.
            captured: dict[str, Any] = {}

            def _capture_replay(*args, **kwargs):
                captured["listen_url_override"] = kwargs.get("listen_url_override")
                return replay_fake_guest(*args, **kwargs)

            with (
                override_settings(
                    ENV_TYPE="test",
                    HARNESS_GUEST_DRIVER="fake",
                    HARNESS_FAKE_GUEST_SCRIPT="voice_provider_429",
                    HARNESS_FAKE_GUEST_SYNC=True,
                    HARNESS_FAKE_GUEST_BASE_URL="",
                ),
                patch(
                    "simulate.testing.fake_guest.driver.replay_fake_guest",
                    side_effect=_capture_replay,
                ),
            ):
                dispatch_fake_guest_workflow(
                    str(run_job.id),
                    endpoint_base_url=BASE_URL,
                )

            assert captured["listen_url_override"] == env_sentinel
            monitor_payloads = list(
                HostedHarnessEvent.objects.filter(
                    attempt__job=run_job, event_type="call_monitor"
                ).values_list("payload", flat=True)
            )
            assert monitor_payloads
            assert all(
                env_sentinel not in json.dumps(payload) for payload in monitor_payloads
            )

            # Fail closed outside test/local environments.
            with override_settings(ENV_TYPE="prod"):
                with pytest.raises(FakeGuestDriverForbiddenError):
                    set_fake_guest_listen_url_override(parent_env.id, env_sentinel)
        finally:
            cache.delete(fake_guest_listen_url_cache_key(parent_env.id))
            cache.delete(fake_guest_listen_url_cache_key(run_job.id))


@pytest.mark.django_db
def test_healthy_await_cancel_and_active_delay_emit_periodic_heartbeats(
    organization, workspace, storage
):
    # Long await_cancel wait (> 10s simulated) must emit periodic heartbeats so the
    # stall banner never flashes during an active live call waiting for user Stop.
    stop_script = load_script("voice_stop_confirmed")
    stop_job = _create_run_for_script(
        organization, workspace, stop_script, key_prefix="vel5-await-hb"
    )
    slept_total = 0.0

    def _sleep_and_cancel_after_12s(seconds: float) -> None:
        nonlocal slept_total
        slept_total += seconds
        if slept_total >= 12.0 and stop_job.cancel_requested_at is None:
            request_cancellation(stop_job, "user_canceled")

    stop_report = replay_fake_guest(
        stop_job,
        stop_script,
        speed=0.0,
        sleep_fn=_sleep_and_cancel_after_12s,
        cancel_wait_timeout_s=30.0,
        cancel_poll_interval_s=1.0,
        start_time=datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC),
    )
    assert stop_report.cancel_received is True
    assert stop_report.emitted_event_types.count(str(EventType.HEARTBEAT)) >= 3
    assert stop_report.max_event_gap_s <= 6.0

    # Long healthy trial_active_delay_s (> 10s) must also keep heartbeats flowing.
    happy_script = load_script("voice_vapi_happy")
    happy_job = _create_run_for_script(
        organization, workspace, happy_script, key_prefix="vel5-active-delay-hb"
    )
    recorded_sleeps: list[float] = []
    happy_report = replay_fake_guest(
        happy_job,
        happy_script,
        speed=0.0,
        sleep_fn=recorded_sleeps.append,
        trial_active_delay_s=11.0,
        trial_active_delay_ref=0,
        start_time=datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC),
    )
    assert happy_report.final_job_state == HostedHarnessJob.State.COMPLETED
    assert sum(recorded_sleeps) == pytest.approx(11.0)
    assert happy_report.emitted_event_types.count(str(EventType.HEARTBEAT)) >= 3
    assert happy_report.max_event_gap_s <= 6.0
