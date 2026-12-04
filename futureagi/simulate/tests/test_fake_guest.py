from __future__ import annotations

import hashlib
import io
import json
import threading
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
    HostedHarnessEvent,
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
)
from simulate.temporal.client import (
    cancel_hosted_harness_gateway_workflow,
    start_hosted_harness_gateway_workflow,
)
from simulate.testing.fake_guest import (
    EventType,
    ExpectedJobState,
    FakeGuestDriverForbiddenError,
    FakeGuestReplayError,
    FakeGuestScript,
    GuestDriver,
    HttpTransport,
    ReceiptStatus,
    ScriptValidationError,
    list_scripts,
    load_script,
    parse_script_dict,
    replay_fake_guest,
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
        )

        run_job.refresh_from_db()
        assert report.script_name == script_name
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
            if event.accepted:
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
        report = replay_fake_guest(
            run_job,
            script,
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

    def test_external_cancel_event_stops_running_script_cleanly(
        self, organization, workspace, storage
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="ext-cancel"
        )
        cancel_event = threading.Event()
        sleep_calls = 0

        def _trigger_cancel_after_first_trial(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if (
                HostedHarnessReceipt.no_workspace_objects.filter(job=run_job).count()
                >= 1
            ):
                cancel_event.set()

        report = replay_fake_guest(
            run_job,
            script,
            speed=100.0,
            sleep_fn=_trigger_cancel_after_first_trial,
            cancel_event=cancel_event,
        )
        run_job.refresh_from_db()
        assert report.stopped_externally is True
        assert run_job.state == HostedHarnessJob.State.CANCELED
        assert cancel_status(run_job) == "confirmed"
        statuses = list(
            HostedHarnessReceipt.no_workspace_objects.filter(job=run_job).values_list(
                "status", flat=True
            )
        )
        assert len(statuses) == 4
        assert statuses.count(str(ReceiptStatus.PASSED)) >= 1
        assert statuses.count(str(ReceiptStatus.SKIPPED)) >= 1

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
