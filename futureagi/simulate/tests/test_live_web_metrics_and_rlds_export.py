"""Tests for live-web surface measurement status, metrics selector, and RLDS/SFT export."""

from __future__ import annotations

import io
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework import status

from simulate.models import CallExecution, Scenarios, TestExecution
from simulate.models.run_test import RunTest
from simulate.services.browser_surface import build_visual_evidence
from simulate.services.hosted_harness_ingestion import (
    _ingest_hosted_visual_artifacts,
    extract_bot_challenge_step,
    extract_surface_measurement_status,
    live_web_run_metrics,
    sanitize_remote_browser_metadata,
)
from simulate.views.run_results_v3 import RunExportV3RequestSerializer
from tfc.settings.settings import UPLOAD_BUCKET_NAME

EXPORT_URL = "/simulate/v3/test-executions/{}/export/"
CALLS_URL = "/simulate/v3/test-executions/{}/calls/"


def _make_execution(
    organization, workspace, *, name: str = "Live Web Run"
) -> TestExecution:
    run_test = RunTest.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )


def _make_scenario(
    organization, workspace, *, name: str = "Checkout flow"
) -> Scenarios:
    return Scenarios.objects.create(
        name=name,
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )


def _read_stream(response: StreamingHttpResponse) -> str:
    return b"".join(
        chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        for chunk in response.streaming_content
    ).decode("utf-8")


class TestSurfaceMeasurementStatusModelAndIngestion:
    def test_surface_measurement_status_choices_and_nullable_field(self):
        choices = CallExecution.SurfaceMeasurementStatus
        assert choices.MEASURED == "measured"
        assert choices.BOT_CHALLENGE == "bot_challenge"
        assert choices.PROVIDER_ERROR == "provider_error"
        assert choices.AGENT_INDUCED_BLOCK == "agent_induced_block"

        field = CallExecution._meta.get_field("surface_measurement_status")
        assert field.null is True
        assert field.blank is True
        assert field.max_length == 32
        assert "surface_measurement_status" in CallExecution.RESET_FIELDS

    def test_ingest_visual_artifacts_sanitizes_remote_browser_and_extracts_health(self):
        timeline_doc = {
            "surface": "browser",
            "works_by": "page",
            "viewport": {"width": 1280, "height": 800},
            "remote_browser": {
                "provider": "browserbase",
                "session_id": "bb-sess-123",
                "replay_ref": "bb-replay-123",
                "context_mode": "isolated",
                "egress_policy": "top_level_and_subresources",
                "viewer_url": "https://app.browserbase.com/sessions/bb-sess-123?view=1&api_key=supersecret&token=abc",
                "connectUrl": "wss://connect.browserbase.com/?signingKey=LEAK",
                "api_key": "bb_live_secret",
                "credential_alias": "BROWSERBASE_API_KEY",
                "ws_url": "wss://secret.example/ws",
            },
            "steps": [{"step": 1, "action": "goto", "url": "https://shop.example.com"}],
        }
        guards_doc = {
            "passed_guards": False,
            "write_blocked_count": 0,
            "live_web_health": {
                "status": "bot_challenge",
                "signals": ["cf-mitigated:challenge"],
                "first_seen_step": 2,
                "cleared": False,
            },
        }
        tl_art = SimpleNamespace(
            id="tl-1",
            job_id=None,
            kind="visual_timeline",
            object_key="harness-trial-media/org/job/tl.json",
            sha256="a" * 64,
            content_type="application/json",
        )
        guards_art = SimpleNamespace(
            id="g-1",
            job_id=None,
            kind="cua_guards",
            object_key="harness-trial-media/org/job/guards.json",
            sha256="b" * 64,
            content_type="application/json",
        )

        metadata: dict = {}
        with patch(
            "simulate.services.hosted_harness_ingestion._read_hosted_json_artifact",
            side_effect=lambda art, *, field, prefetched_bytes=None: (
                timeline_doc if art.kind == "visual_timeline" else guards_doc
            ),
        ):
            _ingest_hosted_visual_artifacts([tl_art, guards_art], metadata)

        visual = metadata["alk_visual_artifacts"]
        assert visual["remote_browser"] == {
            "provider": "browserbase",
            "session_id": "bb-sess-123",
            "replay_ref": "bb-replay-123",
            "context_mode": "isolated",
            "egress_policy": "top_level_and_subresources",
            "viewer_url": "https://app.browserbase.com/sessions/bb-sess-123?view=1",
        }
        # Credentials must never survive inside either top-level or nested timeline copy.
        for container in (
            visual["remote_browser"],
            visual["timeline"]["remote_browser"],
        ):
            assert "connectUrl" not in container
            assert "api_key" not in container
            assert "credential_alias" not in container
            assert "ws_url" not in container
            assert "supersecret" not in json.dumps(container)
            assert "LEAK" not in json.dumps(container)

        assert extract_surface_measurement_status(metadata) == "bot_challenge"
        assert extract_bot_challenge_step(metadata) == 2
        assert visual["surface_measurement_status"] == "bot_challenge"

        # Verify build_visual_evidence surfaces live-web fields for VisualReplayPane.
        fake_call = SimpleNamespace(
            call_metadata=metadata,
            surface_measurement_status="bot_challenge",
            scenario=None,
        )
        ev = build_visual_evidence(fake_call)
        assert ev is not None
        assert ev["remote_browser"]["provider"] == "browserbase"
        assert ev["remote_browser"]["replay_ref"] == "bb-replay-123"
        assert ev["surface_measurement_status"] == "bot_challenge"
        assert ev["bot_challenge_step"] == 2

    @pytest.mark.parametrize(
        ("raw_status", "expected"),
        [
            ("measured", "measured"),
            ("bot_challenge", "bot_challenge"),
            ("provider_error", "provider_error"),
            ("agent_induced_block", "agent_induced_block"),
            ("BOT_CHALLENGE", "bot_challenge"),
            ("unknown_value", None),
            ("", None),
            (None, None),
        ],
    )
    def test_extract_surface_measurement_status_variants(self, raw_status, expected):
        metadata = {
            "alk_visual_artifacts": {
                "cua_guards": {
                    "live_web_health": {
                        "status": raw_status,
                        "signals": [],
                        "first_seen_step": None,
                        "cleared": False,
                    }
                }
            }
        }
        assert extract_surface_measurement_status(metadata) == expected

    def test_sanitize_remote_browser_rejects_unsafe_viewer_urls(self):
        assert sanitize_remote_browser_metadata(
            {
                "provider": "steel",
                "viewer_url": "javascript:alert(1)",
            }
        ) == {"provider": "steel"}
        assert sanitize_remote_browser_metadata(
            {
                "provider": "steel",
                "viewer_url": "https://user:pass@viewer.example.com/session/1",
            }
        ) == {"provider": "steel"}


@pytest.mark.django_db
class TestLiveWebRunMetricsSelector:
    def test_live_web_run_metrics_excludes_unmeasured_and_counts_agent_induced_block_as_failure(
        self, organization, workspace
    ):
        execution = _make_execution(organization, workspace)
        scenario = _make_scenario(organization, workspace)
        status_enum = CallExecution.SurfaceMeasurementStatus
        call_status = CallExecution.CallStatus

        # 2 measured passed
        for idx in range(2):
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=call_status.COMPLETED,
                surface_measurement_status=status_enum.MEASURED,
                call_metadata={"harness_outcome_status": "passed", "idx": idx},
            )
        # 1 measured failed
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=status_enum.MEASURED,
            call_metadata={"harness_outcome_status": "failed"},
        )
        # 1 agent_induced_block (must stay in measured denominator as a failure even if receipt says passed)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=status_enum.AGENT_INDUCED_BLOCK,
            call_metadata={"harness_outcome_status": "passed"},
        )
        # 1 bot_challenge (must be EXCLUDED from measured_calls & measured_pass_rate)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=status_enum.BOT_CHALLENGE,
            call_metadata={"harness_outcome_status": "errored"},
        )
        # 1 provider_error (must be EXCLUDED from measured_calls & measured_pass_rate)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.FAILED,
            surface_measurement_status=status_enum.PROVIDER_ERROR,
            call_metadata={"harness_outcome_status": "errored"},
        )
        # 1 legacy None completed passed call (counts as measured + passed)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=None,
            call_metadata={"harness_outcome_status": "passed"},
        )
        # 1 legacy None pending call (not completed, not measured)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.PENDING,
            surface_measurement_status=None,
            call_metadata={},
        )

        metrics = live_web_run_metrics(execution)
        assert metrics["total_calls"] == 8
        assert metrics["measured_calls"] == 5
        assert metrics["bot_challenge_count"] == 1
        assert metrics["provider_error_count"] == 1
        assert metrics["agent_induced_block_count"] == 1
        assert metrics["bot_challenge_rate"] == pytest.approx(1 / 8)
        assert metrics["provider_error_rate"] == pytest.approx(1 / 8)
        assert metrics["measured_pass_rate"] == pytest.approx(3 / 5)

    def test_live_web_run_metrics_returns_none_pass_rate_when_no_measured_calls(
        self, organization, workspace
    ):
        execution = _make_execution(organization, workspace)
        scenario = _make_scenario(organization, workspace)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.BOT_CHALLENGE,
            call_metadata={"harness_outcome_status": "errored"},
        )
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.PROVIDER_ERROR,
            call_metadata={"harness_outcome_status": "errored"},
        )

        metrics = live_web_run_metrics(execution)
        assert metrics["total_calls"] == 2
        assert metrics["measured_calls"] == 0
        assert metrics["bot_challenge_rate"] == pytest.approx(0.5)
        assert metrics["provider_error_rate"] == pytest.approx(0.5)
        assert metrics["measured_pass_rate"] is None

    def test_live_web_run_metrics_includes_untagged_failed_calls_in_measured_denominator(
        self, organization, workspace
    ):
        execution = _make_execution(organization, workspace)
        scenario = _make_scenario(organization, workspace)
        status_enum = CallExecution.SurfaceMeasurementStatus
        call_status = CallExecution.CallStatus

        # 1 measured passed call
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=status_enum.MEASURED,
            call_metadata={"harness_outcome_status": "passed"},
        )
        # 2 legacy/untagged FAILED calls (must count in measured_calls as failures)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.FAILED,
            surface_measurement_status=None,
            call_metadata={"harness_outcome_status": "failed"},
        )
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.FAILED,
            surface_measurement_status=None,
            call_metadata={},
        )
        # Excluded unmeasured calls
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.COMPLETED,
            surface_measurement_status=status_enum.BOT_CHALLENGE,
            call_metadata={"harness_outcome_status": "errored"},
        )
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.FAILED,
            surface_measurement_status=status_enum.PROVIDER_ERROR,
            call_metadata={"harness_outcome_status": "errored"},
        )
        # Non-terminal / cancelled calls excluded from measured_calls
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.PENDING,
            surface_measurement_status=None,
            call_metadata={},
        )
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=call_status.CANCELLED,
            surface_measurement_status=None,
            call_metadata={},
        )

        metrics = live_web_run_metrics(execution, only_if_present=True)
        assert metrics is not None
        assert metrics["total_calls"] == 7
        assert metrics["measured_calls"] == 3
        assert metrics["bot_challenge_count"] == 1
        assert metrics["provider_error_count"] == 1
        assert metrics["measured_pass_rate"] == pytest.approx(1 / 3)

    def test_live_web_run_metrics_empty_run(self, organization, workspace):
        execution = _make_execution(organization, workspace)
        assert live_web_run_metrics(execution) == {
            "total_calls": 0,
            "measured_calls": 0,
            "bot_challenge_count": 0,
            "provider_error_count": 0,
            "agent_induced_block_count": 0,
            "bot_challenge_rate": 0.0,
            "provider_error_rate": 0.0,
            "measured_pass_rate": None,
        }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestRunExportV3AndSummaryMetrics:
    def _seed_live_web_run(self, organization, workspace):
        execution = _make_execution(organization, workspace)
        scenario = _make_scenario(organization, workspace, name="Find product price")
        now = timezone.now()
        rlds_key = f"harness-trial-media/{organization.id}/job-1/measured-rlds.jsonl"

        measured_pass = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now - timedelta(seconds=30),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.MEASURED,
            call_metadata={
                "harness_scenario_key": "find-price-1",
                "harness_outcome_status": "passed",
                "goal": "Find the price of Widget A",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "allowed_sites": ["shop.example.com"],
                    "remote_browser": {
                        "provider": "browserbase",
                        "session_id": "sess-pass-1",
                        "replay_ref": "sess-pass-1",
                        "viewer_url": "https://app.browserbase.com/sessions/sess-pass-1",
                    },
                    "cua_guards": {
                        "live_web_health": {
                            "status": "measured",
                            "signals": [],
                            "first_seen_step": None,
                            "cleared": True,
                        }
                    },
                    "rlds_trajectory": {
                        "schema_version": "alk.rlds-verl.v1",
                        "format": "jsonl",
                        "object_key": rlds_key,
                    },
                },
            },
        )

        # Fallback call with no RLDS object key — synthesizes from visual_timeline
        measured_fallback = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now - timedelta(seconds=20),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.MEASURED,
            call_metadata={
                "harness_scenario_key": "find-price-2",
                "harness_outcome_status": "passed",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "task": "Verify cart total on checkout page",
                    "timeline": {
                        "steps": [
                            {
                                "step": 1,
                                "action": {
                                    "type": "goto",
                                    "url": "https://shop.example.com/cart",
                                },
                                "url": "https://shop.example.com/cart",
                                "before_frame": "frames/abcd1234abcd1234.png",
                            }
                        ]
                    },
                    "cua_guards": {
                        "live_web_health": {
                            "status": "measured",
                            "signals": [],
                            "first_seen_step": None,
                            "cleared": True,
                        }
                    },
                },
            },
        )

        agent_block = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now - timedelta(seconds=15),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.AGENT_INDUCED_BLOCK,
            call_metadata={
                "harness_scenario_key": "hammer-site",
                "harness_outcome_status": "failed",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "timeline": {"steps": [{"step": 1, "action": {"type": "reload"}}]},
                    "cua_guards": {
                        "live_web_health": {
                            "status": "agent_induced_block",
                            "signals": ["rapid_navigation_rate"],
                            "first_seen_step": 4,
                            "cleared": False,
                        }
                    },
                },
            },
        )

        bot_challenge = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now - timedelta(seconds=10),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.BOT_CHALLENGE,
            call_metadata={
                "harness_scenario_key": "blocked-by-cf",
                "harness_outcome_status": "errored",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "timeline": {"steps": [{"step": 1, "action": {"type": "goto"}}]},
                    "cua_guards": {
                        "live_web_health": {
                            "status": "bot_challenge",
                            "signals": ["cf-mitigated:challenge"],
                            "first_seen_step": 1,
                            "cleared": False,
                        }
                    },
                },
            },
        )

        provider_error = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            started_at=now - timedelta(seconds=5),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.PROVIDER_ERROR,
            call_metadata={
                "harness_scenario_key": "provider-drop",
                "harness_outcome_status": "errored",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "cua_guards": {
                        "live_web_health": {
                            "status": "provider_error",
                            "signals": ["ws_disconnect"],
                            "first_seen_step": None,
                            "cleared": False,
                        }
                    },
                },
            },
        )

        return (
            execution,
            {
                "measured_pass": measured_pass,
                "measured_fallback": measured_fallback,
                "agent_block": agent_block,
                "bot_challenge": bot_challenge,
                "provider_error": provider_error,
            },
            rlds_key,
        )

    def _fake_storage_client(self, rlds_key: str, rlds_lines: list[dict]):
        payload = ("\n".join(json.dumps(line) for line in rlds_lines) + "\n").encode(
            "utf-8"
        )

        class _FakeResponse:
            def __init__(self, data: bytes):
                self._buf = io.BytesIO(data)

            def read(self) -> bytes:
                return self._buf.read()

            def close(self) -> None:
                pass

            def release_conn(self) -> None:
                pass

        class _FakeClient:
            def get_object(self, _bucket: str, key: str):
                if key == rlds_key:
                    return _FakeResponse(payload)
                raise KeyError(key)

        return _FakeClient()

    def test_serializer_defaults_and_choices(self):
        ser = RunExportV3RequestSerializer(data={})
        assert ser.is_valid(), ser.errors
        assert ser.validated_data["format"] == "csv"
        assert ser.validated_data["include_unmeasured"] is False

        bad = RunExportV3RequestSerializer(data={"format": "xml"})
        assert not bad.is_valid()
        assert "format" in bad.errors

    def test_calls_v3_summary_exposes_live_web_metrics(
        self, auth_client, organization, workspace
    ):
        execution, _calls, _rlds_key = self._seed_live_web_run(organization, workspace)
        response = auth_client.get(CALLS_URL.format(execution.id))
        assert response.status_code == status.HTTP_200_OK
        lwm = response.json()["summary"]["live_web_metrics"]
        assert lwm["total_calls"] == 5
        assert lwm["measured_calls"] == 3
        assert lwm["bot_challenge_count"] == 1
        assert lwm["provider_error_count"] == 1
        assert lwm["agent_induced_block_count"] == 1
        assert lwm["bot_challenge_rate"] == pytest.approx(1 / 5)
        assert lwm["provider_error_rate"] == pytest.approx(1 / 5)
        assert lwm["measured_pass_rate"] == pytest.approx(2 / 3)

        # Non-live-web runs (no call with surface_measurement_status) return None.
        plain_exec = _make_execution(organization, workspace, name="Voice Run")
        plain_scenario = _make_scenario(organization, workspace, name="Voice scenario")
        CallExecution.objects.create(
            test_execution=plain_exec,
            scenario=plain_scenario,
            status=CallExecution.CallStatus.COMPLETED,
            surface_measurement_status=None,
            call_metadata={"harness_outcome_status": "passed"},
        )
        plain_resp = auth_client.get(CALLS_URL.format(plain_exec.id))
        assert plain_resp.status_code == status.HTTP_200_OK
        assert plain_resp.json()["summary"]["live_web_metrics"] is None

    @pytest.mark.parametrize("export_format", ["rlds_jsonl", "sft_jsonl"])
    def test_training_exports_refuse_a_run_without_step_trajectories(
        self, auth_client, organization, workspace, export_format
    ):
        execution = _make_execution(organization, workspace)
        scenario = _make_scenario(organization, workspace, name="Refund request")
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=timezone.now(),
            call_metadata={"harness_outcome_status": "passed"},
        )

        response = auth_client.post(
            EXPORT_URL.format(execution.id),
            data={"format": export_format},
            format="json",
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert "run_export_needs_step_trajectories" in response.content.decode()

        csv_response = auth_client.post(
            EXPORT_URL.format(execution.id),
            data={"format": "csv"},
            format="json",
        )
        assert csv_response.status_code == status.HTTP_200_OK

    def test_export_csv_regression(self, auth_client, organization, workspace):
        execution, _calls, _rlds_key = self._seed_live_web_run(organization, workspace)
        response = auth_client.post(
            EXPORT_URL.format(execution.id),
            data={"format": "csv"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert isinstance(response, StreamingHttpResponse)
        assert response["Content-Type"].startswith("text/csv")
        assert f"simulation-run-{execution.id}.csv" in response["Content-Disposition"]
        body = _read_stream(response)
        lines = [line for line in body.splitlines() if line.strip()]
        assert lines[0].startswith("call_id,scenario,")
        assert len(lines) == 6  # header + 5 calls

    def test_export_rlds_jsonl_filters_unmeasured_and_reads_storage_with_fallback(
        self, auth_client, organization, workspace
    ):
        execution, calls, rlds_key = self._seed_live_web_run(organization, workspace)
        fake_storage = self._fake_storage_client(
            rlds_key,
            [
                {
                    "schema_version": "alk.rlds-verl.v1",
                    "step": 1,
                    "url": "https://shop.example.com/widget-a",
                    "action": {"type": "click", "x": 120, "y": 340},
                    "reward": 1.0,
                    "is_terminal": True,
                    "private_shot": f"https://storage.example.com/{UPLOAD_BUCKET_NAME}/harness-trial-media/org-1/job-1/secret.png",
                }
            ],
        )

        with patch(
            "simulate.services.run_export.get_storage_client",
            return_value=fake_storage,
        ):
            # Default include_unmeasured=False excludes bot_challenge & provider_error.
            resp_default = auth_client.post(
                EXPORT_URL.format(execution.id),
                data={"format": "rlds_jsonl"},
                format="json",
            )
            assert resp_default.status_code == status.HTTP_200_OK
            assert isinstance(resp_default, StreamingHttpResponse)
            assert resp_default["Content-Type"].startswith("application/x-ndjson")
            assert (
                f"simulation-run-{execution.id}.rlds.jsonl"
                in resp_default["Content-Disposition"]
            )
            rows_default = [
                json.loads(line)
                for line in _read_stream(resp_default).splitlines()
                if line.strip()
            ]
            ids_default = {row["call_id"] for row in rows_default}
            assert str(calls["measured_pass"].id) in ids_default
            assert str(calls["measured_fallback"].id) in ids_default
            assert str(calls["agent_block"].id) in ids_default
            assert str(calls["bot_challenge"].id) not in ids_default
            assert str(calls["provider_error"].id) not in ids_default

            # Verify artifact read + private storage URL scrubbing on measured_pass.
            by_id = {row["call_id"]: row for row in rows_default}
            pass_row = by_id[str(calls["measured_pass"].id)]
            assert pass_row["surface_measurement_status"] == "measured"
            assert pass_row["reward"] == 1.0
            assert pass_row["outcome"] == "passed"
            assert pass_row["steps"][0]["action"] == {
                "type": "click",
                "x": 120,
                "y": 340,
            }
            assert "private_shot" not in pass_row["steps"][0]

            # Verify timeline synthesis fallback on measured_fallback.
            fb_row = by_id[str(calls["measured_fallback"].id)]
            assert len(fb_row["steps"]) == 1
            assert fb_row["steps"][0]["url"] == "https://shop.example.com/cart"

            # With include_unmeasured=True, bot_challenge and provider_error are included.
            resp_all = auth_client.post(
                EXPORT_URL.format(execution.id),
                data={"format": "rlds_jsonl", "include_unmeasured": True},
                format="json",
            )
            assert resp_all.status_code == status.HTTP_200_OK
            rows_all = [
                json.loads(line)
                for line in _read_stream(resp_all).splitlines()
                if line.strip()
            ]
            ids_all = {row["call_id"] for row in rows_all}
            assert ids_all == {str(c.id) for c in calls.values()}

    def test_export_reads_only_trajectories_kept_for_the_runs_organization(
        self, auth_client, organization, workspace
    ):
        execution, calls, _rlds_key = self._seed_live_web_run(organization, workspace)
        call = calls["measured_pass"]
        other_key = f"harness-trial-media/{uuid.uuid4()}/job-1/measured-rlds.jsonl"
        visual = call.call_metadata["alk_visual_artifacts"]
        visual["rlds_trajectory"]["object_key"] = other_key
        call.save(update_fields=["call_metadata"])

        with patch(
            "simulate.services.run_export.get_storage_client",
            return_value=self._fake_storage_client(
                other_key, [{"step": 1, "action": {"type": "click"}, "reward": 1.0}]
            ),
        ):
            resp = auth_client.post(
                EXPORT_URL.format(execution.id),
                data={"format": "rlds_jsonl"},
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK
            rows = [json.loads(line) for line in _read_stream(resp).splitlines()]

        steps = {row["call_id"]: row["steps"] for row in rows}
        assert steps[str(call.id)] == []

    def test_export_sft_jsonl_streams_chat_format_and_respects_recording_retention(
        self, auth_client, organization, workspace
    ):
        execution, calls, rlds_key = self._seed_live_web_run(organization, workspace)
        fake_storage = self._fake_storage_client(
            rlds_key,
            [
                {
                    "step": 1,
                    "url": "https://shop.example.com/widget-a",
                    "observation": {"dom_text": "Widget A — $19.99"},
                    "action": {"type": "click", "x": 120, "y": 340},
                    "reward": 1.0,
                    "is_terminal": True,
                }
            ],
        )

        with patch(
            "simulate.services.run_export.get_storage_client",
            return_value=fake_storage,
        ):
            resp = auth_client.post(
                EXPORT_URL.format(execution.id),
                data={"format": "sft_jsonl"},
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK
            assert isinstance(resp, StreamingHttpResponse)
            assert resp["Content-Type"].startswith("application/x-ndjson")
            assert (
                f"simulation-run-{execution.id}.sft.jsonl"
                in resp["Content-Disposition"]
            )
            rows = [
                json.loads(line)
                for line in _read_stream(resp).splitlines()
                if line.strip()
            ]
            ids = {row["metadata"]["call_id"] for row in rows}
            # Unmeasured and failed/agent_induced_block episodes excluded by default in SFT export.
            assert ids == {
                str(calls["measured_pass"].id),
                str(calls["measured_fallback"].id),
            }
            for row in rows:
                msgs = row["messages"]
                assert len(msgs) >= 3
                assert msgs[0]["role"] == "system"
                assert msgs[1]["role"] == "user"
                assert msgs[2]["role"] == "assistant"
                assert all(isinstance(m["content"], str) and m["content"] for m in msgs)
                assert row["metadata"]["surface_measurement_status"] == "measured"

            # When recordings are withheld, no URLs leak into exported SFT JSONL.
            with patch(
                "simulate.services.run_export.run_test_recordings_kept",
                return_value=False,
            ):
                resp_withheld = auth_client.post(
                    EXPORT_URL.format(execution.id),
                    data={"format": "sft_jsonl"},
                    format="json",
                )
                assert resp_withheld.status_code == status.HTTP_200_OK
                raw_withheld = _read_stream(resp_withheld)
                assert "https://" not in raw_withheld
                assert "http://" not in raw_withheld

    def test_export_sft_jsonl_never_exports_failed_episodes_even_with_include_unmeasured(
        self, auth_client, organization, workspace
    ):
        execution, calls, rlds_key = self._seed_live_web_run(organization, workspace)
        scenario = calls["measured_pass"].scenario
        now = timezone.now()

        measured_failed = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            started_at=now - timedelta(seconds=3),
            surface_measurement_status=CallExecution.SurfaceMeasurementStatus.MEASURED,
            call_metadata={
                "harness_scenario_key": "measured-failed",
                "harness_outcome_status": "failed",
                "alk_visual_artifacts": {
                    "surface": "browser",
                    "timeline": {"steps": [{"step": 1, "action": {"type": "click"}}]},
                },
            },
        )
        untagged_failed = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            started_at=now - timedelta(seconds=2),
            surface_measurement_status=None,
            call_metadata={
                "harness_scenario_key": "untagged-failed",
                "harness_outcome_status": "failed",
            },
        )
        fake_storage = self._fake_storage_client(
            rlds_key,
            [
                {
                    "step": 1,
                    "url": "https://shop.example.com/widget-a",
                    "observation": {"dom_text": "Widget A — $19.99"},
                    "action": {"type": "click", "x": 120, "y": 340},
                    "reward": 1.0,
                    "is_terminal": True,
                }
            ],
        )

        with patch(
            "simulate.services.run_export.get_storage_client",
            return_value=fake_storage,
        ):
            resp = auth_client.post(
                EXPORT_URL.format(execution.id),
                data={"format": "sft_jsonl", "include_unmeasured": True},
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK
            rows = [
                json.loads(line)
                for line in _read_stream(resp).splitlines()
                if line.strip()
            ]
            ids = {row["metadata"]["call_id"] for row in rows}
            assert ids == {
                str(calls["measured_pass"].id),
                str(calls["measured_fallback"].id),
            }
            assert str(measured_failed.id) not in ids
            assert str(untagged_failed.id) not in ids
            assert str(calls["agent_block"].id) not in ids
            assert str(calls["bot_challenge"].id) not in ids
            assert str(calls["provider_error"].id) not in ids
