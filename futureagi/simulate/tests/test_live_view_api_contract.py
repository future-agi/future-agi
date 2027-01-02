"""Frozen contract tests for Simulation Live View API, serializers, OpenAPI, and ALK v1.4 events."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import jsonschema
import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIRequestFactory

from simulate.constants.live_view import (
    ALK_V14_EVENT_SCHEMAS,
    MAX_LIVE_VIEW_TRIALS,
    PROVIDER_RATE_LIMITED_CODE,
    PROVIDER_RATE_LIMITED_DOMAIN,
    SIMULATE_LIVE_VIEW_CAPABILITY_ID,
    AlkV14EventType,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
)
from simulate.serializers.harness_environment import (
    HarnessRunPlanBlockerSerializer,
    HarnessRunPlanQuerySerializer,
    HarnessRunPlanReadinessLineSerializer,
    HarnessRunPlanSerializer,
)
from simulate.serializers.harness_job import (
    HarnessRunCreateResponseSerializer,
    RunStopSerializer,
)
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.serializers.live_view import (
    AlkCallMonitorPayloadSerializer,
    AlkHeartbeatPayloadSerializer,
    AlkProviderPausedPayloadSerializer,
    AlkProviderResumedPayloadSerializer,
    AlkScenarioGradingPayloadSerializer,
    HarnessRunSubmitResponseSerializer,
    LiveCallMonitorRedactedPayloadSerializer,
    LiveRunAgentSerializer,
    LiveRunCountsSerializer,
    LiveRunCriticalCountsSerializer,
    LiveRunEpochSerializer,
    LiveRunEventSerializer,
    LiveRunEventsQuerySerializer,
    LiveRunEventsResponseSerializer,
    LiveRunGroupRefSerializer,
    LiveRunListenCapabilitySerializer,
    LiveRunPauseSerializer,
    LiveRunSnapshotSerializer,
    LiveRunSummarySerializer,
    LiveRunVersionsSerializer,
    LiveScenarioTurnSerializer,
    LiveTrialEndedReasonSerializer,
    LiveTrialEvalSerializer,
    LiveTrialEvidenceResponseSerializer,
    LiveTrialListenSerializer,
    LiveTrialRecordingSerializer,
    LiveTrialRowSerializer,
    LiveTrialSubGoalSerializer,
    LiveTurnHandoffSerializer,
    LiveTurnToolCallSerializer,
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
    ResumePlanTrialSerializer,
    RunByIdempotencyKeyQuerySerializer,
    RunByIdempotencyKeyResponseSerializer,
    RunCostActionRowSerializer,
    RunCostHistoryRowSerializer,
    RunCostNotInTotalRowSerializer,
    RunCostResponseSerializer,
    RunNotCreatedErrorSerializer,
    RunResumePlanResponseSerializer,
    RunShareCreateRequestSerializer,
    RunShareResponseSerializer,
    RunSubmitUnconfirmedSerializer,
    SharedRunReportResponseSerializer,
    SimulationRunGroupCreatedRunSerializer,
    SimulationRunGroupCreateRequestSerializer,
    SimulationRunGroupCreateResponseSerializer,
    SimulationRunGroupDetailResponseSerializer,
    SimulationRunGroupMemberErrorSerializer,
    SimulationRunGroupMemberSerializer,
)
from simulate.serializers.run_resume import (
    RunResumeEntrySerializer,
    RunResumeSerializer,
)
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.services.live_view_flag import live_view_enabled
from tfc.capabilities.views import CapabilitiesView

SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

LIVE_VIEW_SERIALIZERS = (
    AlkHeartbeatPayloadSerializer,
    LiveTurnToolCallSerializer,
    LiveTurnHandoffSerializer,
    LiveScenarioTurnSerializer,
    AlkScenarioGradingPayloadSerializer,
    AlkProviderPausedPayloadSerializer,
    AlkProviderResumedPayloadSerializer,
    AlkCallMonitorPayloadSerializer,
    LiveCallMonitorRedactedPayloadSerializer,
    LiveRunAgentSerializer,
    LiveRunVersionsSerializer,
    LiveRunCountsSerializer,
    LiveRunCriticalCountsSerializer,
    LiveRunPauseSerializer,
    LiveRunEpochSerializer,
    LiveRunGroupRefSerializer,
    LiveRunListenCapabilitySerializer,
    LiveTrialEndedReasonSerializer,
    LiveTrialRowSerializer,
    LiveRunSummarySerializer,
    LiveRunSnapshotSerializer,
    LiveRunEventsQuerySerializer,
    LiveRunEventSerializer,
    LiveRunEventsResponseSerializer,
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
    LiveTrialSubGoalSerializer,
    LiveTrialEvalSerializer,
    LiveTrialRecordingSerializer,
    LiveTrialListenSerializer,
    LiveTrialEvidenceResponseSerializer,
    RunNotCreatedErrorSerializer,
    RunSubmitUnconfirmedSerializer,
    RunByIdempotencyKeyQuerySerializer,
    RunByIdempotencyKeyResponseSerializer,
    ResumePlanTrialSerializer,
    RunResumePlanResponseSerializer,
    RunCostActionRowSerializer,
    RunCostNotInTotalRowSerializer,
    RunCostHistoryRowSerializer,
    RunCostResponseSerializer,
    SimulationRunGroupMemberErrorSerializer,
    SimulationRunGroupCreateRequestSerializer,
    SimulationRunGroupCreatedRunSerializer,
    SimulationRunGroupCreateResponseSerializer,
    SimulationRunGroupMemberSerializer,
    SimulationRunGroupDetailResponseSerializer,
    RunShareCreateRequestSerializer,
    RunShareResponseSerializer,
    SharedRunReportResponseSerializer,
    RunStopSerializer,
    RunResumeEntrySerializer,
    RunResumeSerializer,
    HarnessRunPlanReadinessLineSerializer,
    HarnessRunPlanBlockerSerializer,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _swagger() -> dict:
    with (_repo_root() / "api_contracts" / "openapi" / "swagger.json").open() as handle:
        return json.load(handle)


def _examples() -> dict:
    with (
        _repo_root() / "api_contracts" / "harness" / "live-view.examples.json"
    ).open() as handle:
        return json.load(handle)


def _debt_report() -> dict:
    with (
        _repo_root()
        / "api_contracts"
        / "openapi"
        / "management-api-contract-debt.generated.json"
    ).open() as handle:
        return json.load(handle)


def _parse_markdown_json_schemas(markdown_text: str) -> dict[str, dict]:
    pattern = re.compile(
        r"### JSON Schema: `([a-z0-9_]+)`\s*\n+```json\s*\n(.*?)\n```",
        re.DOTALL,
    )
    return {
        match.group(1): json.loads(match.group(2))
        for match in pattern.finditer(markdown_text)
    }


def _operation(path: str, method: str) -> dict:
    return _swagger()["paths"][path][method.lower()]


def _response_ref(operation: dict, status_code: str = "200") -> str:
    return operation["responses"][status_code]["schema"]["$ref"].rsplit("/", 1)[-1]


def _body_ref(operation: dict) -> str:
    body = next(
        parameter
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "body"
    )
    return body["schema"]["$ref"].rsplit("/", 1)[-1]


def test_all_live_view_serializers_use_snake_case_and_help_text():
    # The submit 202 reuses the existing created-run fields unchanged so the public
    # response stays compatible; only the fields live view adds need help_text.
    created_run_fields = set(HarnessRunCreateResponseSerializer().fields)
    for serializer_cls in LIVE_VIEW_SERIALIZERS:
        instance = serializer_cls()
        assert instance.fields, f"{serializer_cls.__name__} defines no fields"
        inherited = (
            created_run_fields
            if issubclass(serializer_cls, HarnessRunCreateResponseSerializer)
            else set()
        )
        for field_name, field in instance.fields.items():
            assert SNAKE_CASE_RE.match(field_name), (
                f"{serializer_cls.__name__}.{field_name} is not snake_case"
            )
            if field_name in inherited:
                continue
            assert field.help_text and str(field.help_text).strip(), (
                f"{serializer_cls.__name__}.{field_name} is missing help_text"
            )


def test_handoff_serializer_exposes_literal_from_and_to_keys():
    serializer = LiveTurnHandoffSerializer(
        data={"from": "Support Coordinator", "to": "Billing Specialist"}
    )
    assert serializer.is_valid(), serializer.errors
    assert set(serializer.data.keys()) == {"from", "to"}
    assert serializer.data["from"] == "Support Coordinator"
    assert serializer.data["to"] == "Billing Specialist"


def test_canonical_examples_validate_through_serializers():
    examples = _examples()

    for key in ("snapshot_running", "snapshot_paused", "snapshot_stopped"):
        serializer = LiveRunSnapshotSerializer(data=examples[key])
        assert serializer.is_valid(), f"{key}: {serializer.errors}"

    serializer_pairs = [
        ("events_page", LiveRunEventsResponseSerializer),
        ("trial_evidence_live", LiveTrialEvidenceResponseSerializer),
        ("trial_evidence_final", LiveTrialEvidenceResponseSerializer),
        ("ws_event_frame", LiveWsEventFrameSerializer),
        ("ws_resync_frame", LiveWsResyncFrameSerializer),
        ("run_not_created_503", RunNotCreatedErrorSerializer),
        ("run_submit_unconfirmed_202", RunSubmitUnconfirmedSerializer),
        ("run_submit_unconfirmed_202", HarnessRunSubmitResponseSerializer),
        ("by_idempotency_key", RunByIdempotencyKeyResponseSerializer),
        ("resume_plan", RunResumePlanResponseSerializer),
        ("cost_provisional", RunCostResponseSerializer),
        ("run_group_create_request", SimulationRunGroupCreateRequestSerializer),
        ("run_group_create_response", SimulationRunGroupCreateResponseSerializer),
        ("run_group_detail", SimulationRunGroupDetailResponseSerializer),
        ("share_create_request", RunShareCreateRequestSerializer),
        ("share_response", RunShareResponseSerializer),
        ("shared_run_report", SharedRunReportResponseSerializer),
        ("run_plan_extended", HarnessRunPlanSerializer),
    ]
    for key, serializer_cls in serializer_pairs:
        serializer = serializer_cls(data=examples[key])
        assert serializer.is_valid(), (
            f"{key} ({serializer_cls.__name__}): {serializer.errors}"
        )

    confirmed_submit = {
        "environment_id": str(uuid.uuid4()),
        "job_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "run_test_id": str(uuid.uuid4()),
        "test_execution_id": str(uuid.uuid4()),
        "scenario_count": 4,
        "trials": 2,
        "total_calls": 8,
        "state": "queued",
        "stage": "queued",
        "versions": examples["run_plan_extended"]["versions"],
        "warnings": [],
        "selection": None,
    }
    confirmed_serializer = HarnessRunSubmitResponseSerializer(data=confirmed_submit)
    assert confirmed_serializer.is_valid(), confirmed_serializer.errors

    cost = examples["cost_provisional"]
    action_sum = sum(row["credits"] for row in cost["by_action"])
    assert action_sum == pytest.approx(cost["credits_total"])


def test_counts_invariants_enforced_by_serializers():
    valid_counts = {
        "total": 10,
        "queued": 2,
        "running": 1,
        "grading": 1,
        "done": 4,
        "passed": 2,
        "failed": 1,
        "not_scored": 1,
        "interrupted": 1,
        "not_started": 1,
    }
    assert LiveRunCountsSerializer(data=valid_counts).is_valid()

    bad_done = {**valid_counts, "done": 5, "queued": 1}
    serializer_done = LiveRunCountsSerializer(data=bad_done)
    assert not serializer_done.is_valid()
    assert "done" in serializer_done.errors

    bad_total = {**valid_counts, "total": 11}
    serializer_total = LiveRunCountsSerializer(data=bad_total)
    assert not serializer_total.is_valid()
    assert "total" in serializer_total.errors

    assert LiveRunCriticalCountsSerializer(
        data={"total": 3, "passed": 2, "failed": 1}
    ).is_valid()
    bad_critical = LiveRunCriticalCountsSerializer(
        data={"total": 2, "passed": 2, "failed": 1}
    )
    assert not bad_critical.is_valid()
    assert "total" in bad_critical.errors


def test_non_agent_failure_state_and_verdict_invariants():
    base_trial = {
        "call_execution_id": str(uuid.uuid4()),
        "scenario_id": str(uuid.uuid4()),
        "scenario_key": "billing-refund__t1",
        "scenario_name": "Eligible refund request",
        "persona_label": "Calm caller",
        "trial_index": 1,
        "critical": False,
        "started_at": "2026-12-04T10:12:00.000Z",
        "ended_at": "2026-12-04T10:13:00.000Z",
        "turn_count": 4,
    }

    completed_unscorable = {
        **base_trial,
        "state": LiveTrialState.DONE.value,
        "verdict": LiveTrialVerdict.UNMEASURED.value,
        "ended_reason": {
            "code": "grading_error",
            "domain": "grading",
            "text": "The call finished, but scoring could not complete.",
        },
    }
    assert LiveTrialRowSerializer(data=completed_unscorable).is_valid()

    rate_limited_interrupted = {
        **base_trial,
        "state": LiveTrialState.INTERRUPTED.value,
        "verdict": None,
        "ended_reason": {
            "code": PROVIDER_RATE_LIMITED_CODE,
            "domain": PROVIDER_RATE_LIMITED_DOMAIN,
            "text": "Vapi rate-limited this call before it finished.",
        },
    }
    assert LiveTrialRowSerializer(data=rate_limited_interrupted).is_valid()

    never_started = {
        **base_trial,
        "state": LiveTrialState.NOT_STARTED.value,
        "verdict": None,
        "started_at": None,
        "ended_at": None,
        "turn_count": 0,
        "ended_reason": {
            "code": "user_canceled",
            "domain": "infrastructure",
            "text": "Didn't start — the run was stopped.",
        },
    }
    assert LiveTrialRowSerializer(data=never_started).is_valid()

    # Completed trial MUST carry a non-null verdict; unfinished states MUST carry verdict=None.
    invalid_pairs = [
        (LiveTrialState.DONE.value, None),
        (LiveTrialState.INTERRUPTED.value, LiveTrialVerdict.UNMEASURED.value),
        (LiveTrialState.INTERRUPTED.value, LiveTrialVerdict.FAILED.value),
        (LiveTrialState.NOT_STARTED.value, LiveTrialVerdict.UNMEASURED.value),
        (LiveTrialState.RUNNING.value, LiveTrialVerdict.PASSED.value),
        (LiveTrialState.GRADING.value, LiveTrialVerdict.PASSED.value),
        (LiveTrialState.QUEUED.value, LiveTrialVerdict.FAILED.value),
    ]
    for state_value, verdict_value in invalid_pairs:
        candidate = {
            **base_trial,
            "state": state_value,
            "verdict": verdict_value,
            "ended_reason": None,
        }
        serializer = LiveTrialRowSerializer(data=candidate)
        assert not serializer.is_valid(), (
            f"Expected ({state_value}, {verdict_value}) to fail validation"
        )
        assert "verdict" in serializer.errors


def test_contiguous_seq_and_cursor_string_invariant_on_examples():
    examples = _examples()
    snapshot_seq = int(examples["snapshot_running"]["cursor"])
    events = examples["events_page"]["events"]
    assert events
    assert [event["seq"] for event in events] == list(
        range(snapshot_seq + 1, snapshot_seq + 1 + len(events))
    )
    assert examples["events_page"]["cursor"] == str(events[-1]["seq"])
    ws_frame = examples["ws_event_frame"]
    assert ws_frame["seq"] == ws_frame["event"]["seq"]


def test_snapshot_and_shared_report_enforce_v1_max_trials_bound():
    examples = _examples()
    template_trial = examples["snapshot_running"]["trials"][0]

    def _build_trials(count: int) -> list[dict]:
        return [
            {
                **template_trial,
                "call_execution_id": str(uuid.uuid4()),
                "scenario_key": f"scenario-{index}__t1",
            }
            for index in range(count)
        ]

    snapshot_at_limit = {
        **examples["snapshot_running"],
        "trials": _build_trials(MAX_LIVE_VIEW_TRIALS),
    }
    assert LiveRunSnapshotSerializer(data=snapshot_at_limit).is_valid()

    snapshot_over_limit = {
        **examples["snapshot_running"],
        "trials": _build_trials(MAX_LIVE_VIEW_TRIALS + 1),
    }
    over_snapshot = LiveRunSnapshotSerializer(data=snapshot_over_limit)
    assert not over_snapshot.is_valid()
    assert "trials" in over_snapshot.errors

    shared_over_limit = {
        **examples["shared_run_report"],
        "trials": _build_trials(MAX_LIVE_VIEW_TRIALS + 1),
    }
    over_shared = SharedRunReportResponseSerializer(data=shared_over_limit)
    assert not over_shared.is_valid()
    assert "trials" in over_shared.errors


def test_live_view_event_vocabulary_excludes_log():
    assert "log" not in LiveViewEventType.values
    for v14_event in AlkV14EventType.values:
        assert v14_event in LiveViewEventType.values


def test_alk_v14_event_json_schemas_match_outbound_channels_doc_and_validate_examples():
    outbound_doc = (
        _repo_root() / "api_contracts" / "harness" / "outbound-channels.md"
    ).read_text(encoding="utf-8")
    doc_schemas = _parse_markdown_json_schemas(outbound_doc)

    assert set(doc_schemas.keys()) == set(AlkV14EventType.values)
    assert doc_schemas == ALK_V14_EVENT_SCHEMAS

    for _event_type, schema in doc_schemas.items():
        jsonschema.Draft202012Validator.check_schema(schema)

    examples = _examples()["alk_v14_events"]
    payload_serializers = {
        AlkV14EventType.HEARTBEAT.value: AlkHeartbeatPayloadSerializer,
        AlkV14EventType.SCENARIO_TURN.value: LiveScenarioTurnSerializer,
        AlkV14EventType.SCENARIO_GRADING.value: AlkScenarioGradingPayloadSerializer,
        AlkV14EventType.PROVIDER_PAUSED.value: AlkProviderPausedPayloadSerializer,
        AlkV14EventType.PROVIDER_RESUMED.value: AlkProviderResumedPayloadSerializer,
        AlkV14EventType.CALL_MONITOR.value: AlkCallMonitorPayloadSerializer,
    }

    for event_type, serializer_cls in payload_serializers.items():
        sample = examples[event_type]
        jsonschema.validate(
            instance=sample,
            schema=doc_schemas[event_type],
            cls=jsonschema.Draft202012Validator,
        )
        serializer = serializer_cls(data=sample)
        assert serializer.is_valid(), f"{event_type}: {serializer.errors}"

    # Validate multi-agent handoff turn example as well.
    jsonschema.validate(
        instance=examples["scenario_turn_handoff"],
        schema=doc_schemas[AlkV14EventType.SCENARIO_TURN.value],
        cls=jsonschema.Draft202012Validator,
    )
    handoff_serializer = LiveScenarioTurnSerializer(
        data=examples["scenario_turn_handoff"]
    )
    assert handoff_serializer.is_valid(), handoff_serializer.errors

    # Validate redacted call_monitor shape has no listen_url.
    redacted = examples["call_monitor_redacted"]
    assert "listen_url" not in redacted
    redacted_serializer = LiveCallMonitorRedactedPayloadSerializer(data=redacted)
    assert redacted_serializer.is_valid(), redacted_serializer.errors


@pytest.mark.parametrize(
    ("event_type", "invalid_payload"),
    [
        (
            AlkV14EventType.HEARTBEAT.value,
            {"active": ["s1"], "queued": -1},
        ),
        (
            AlkV14EventType.HEARTBEAT.value,
            {"active": ["s1"]},
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            {
                "scenario_key": "s1",
                "turn": 0,
                "role": "unknown_role",
                "participant": "Agent",
                "start_ms": 0,
                "end_ms": 100,
                "text": "hi",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        ),
        (
            AlkV14EventType.SCENARIO_TURN.value,
            {
                "scenario_key": "s1",
                "turn": 0,
                "role": "agent",
                "participant": "Agent",
                "start_ms": 0,
                "end_ms": 100,
                "text": "x" * 4001,
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        ),
        (
            AlkV14EventType.SCENARIO_GRADING.value,
            {"scenario_key": ""},
        ),
        (
            AlkV14EventType.PROVIDER_PAUSED.value,
            {"provider": "vapi", "status_code": 500, "retry_after_s": 10, "queued": 1},
        ),
        (
            AlkV14EventType.PROVIDER_RESUMED.value,
            {"provider": ""},
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": "retell",
                "listen_url": "wss://monitor.example/call",
                "expires_at": None,
            },
        ),
        (
            AlkV14EventType.CALL_MONITOR.value,
            {
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": "http://insecure.example/call",
                "expires_at": None,
            },
        ),
    ],
)
def test_alk_v14_event_schemas_reject_invalid_payloads(event_type, invalid_payload):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            instance=invalid_payload,
            schema=ALK_V14_EVENT_SCHEMAS[event_type],
            cls=jsonschema.Draft202012Validator,
        )


def test_alk_v14_event_schemas_ignore_unknown_additive_fields_for_forward_compat():
    examples = _examples()["alk_v14_events"]
    for event_type, schema in ALK_V14_EVENT_SCHEMAS.items():
        assert schema["additionalProperties"] is True, event_type
        extended = {**examples[event_type], "future_additive_field": "v1.5"}
        jsonschema.validate(
            instance=extended,
            schema=schema,
            cls=jsonschema.Draft202012Validator,
        )


def test_provider_rate_limited_failure_code_is_non_agent_and_unbilled():
    assert PROVIDER_RATE_LIMITED_CODE == "provider_rate_limited"
    assert PROVIDER_RATE_LIMITED_DOMAIN == "connectivity"
    assert PROVIDER_RATE_LIMITED_DOMAIN in HARNESS_FAILURE_DOMAINS
    assert PROVIDER_RATE_LIMITED_DOMAIN in PLATFORM_FAILURE_DOMAINS


def test_security_invariants_for_share_and_listen_url():
    shared_fields = set(SharedRunReportResponseSerializer().fields.keys())
    forbidden_shared_fields = {
        "listen",
        "listen_live",
        "listen_url",
        "livekit_url",
        "livekit_token",
        "stop",
        "resume",
    }
    assert shared_fields.isdisjoint(forbidden_shared_fields)

    examples = _examples()
    for key in ("events_page", "shared_run_report", "snapshot_running"):
        blob = json.dumps(examples[key])
        assert "listen_url" not in blob
        assert "livekit_token" not in blob
        assert "livekit_url" not in blob


def test_openapi_schema_includes_all_live_view_endpoints_with_zero_debt():
    swagger = _swagger()
    expected_responses = {
        ("GET", "/simulate/v3/test-executions/{test_execution_id}/live/"): (
            "LiveRunSnapshot",
            "200",
        ),
        ("GET", "/simulate/v3/test-executions/{test_execution_id}/live/events/"): (
            "LiveRunEventsResponse",
            "200",
        ),
        (
            "GET",
            "/simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/",
        ): ("LiveTrialEvidenceResponse", "200"),
        ("GET", "/simulate/v3/test-executions/{test_execution_id}/resume-plan/"): (
            "RunResumePlanResponse",
            "200",
        ),
        ("GET", "/simulate/v3/test-executions/{test_execution_id}/cost/"): (
            "RunCostResponse",
            "200",
        ),
        ("GET", "/simulate/v3/test-executions/{test_execution_id}/share/"): (
            "RunShareResponse",
            "200",
        ),
        ("POST", "/simulate/v3/test-executions/{test_execution_id}/share/"): (
            "RunShareResponse",
            "201",
        ),
        ("GET", "/simulate/v3/shared-runs/{token}/"): (
            "SharedRunReportResponse",
            "200",
        ),
        ("POST", "/simulate/api/run-groups/"): (
            "SimulationRunGroupCreateResponse",
            "202",
        ),
        ("GET", "/simulate/api/run-groups/{group_id}/"): (
            "SimulationRunGroupDetailResponse",
            "200",
        ),
        (
            "GET",
            "/simulate/api/harness-environments/{id}/runs/by-idempotency-key/",
        ): ("RunByIdempotencyKeyResponse", "200"),
        ("POST", "/simulate/api/harness-environments/{id}/run/"): (
            "HarnessRunSubmitResponse",
            "202",
        ),
    }

    for (method, path), (definition_name, status_code) in expected_responses.items():
        operation = _operation(path, method)
        assert _response_ref(operation, status_code) == definition_name

    # DELETE share route exists with 204 response.
    delete_share = _operation(
        "/simulate/v3/test-executions/{test_execution_id}/share/", "DELETE"
    )
    assert "204" in delete_share["responses"]

    # POST .../run/ documents 503 run_not_created, and its 202 stays the created-run
    # body with only optional code/idempotency_key added (no union, no field dropped
    # or made optional), so existing public clients keep working.
    run_post = _operation("/simulate/api/harness-environments/{id}/run/", "POST")
    assert _response_ref(run_post, "503") == "RunNotCreatedError"
    submit_def = swagger["definitions"]["HarnessRunSubmitResponse"]
    create_def = swagger["definitions"]["HarnessRunCreateResponse"]
    assert "x-anyOf" not in submit_def
    assert "anyOf" not in submit_def
    assert set(submit_def["required"]) == set(create_def["required"])
    assert set(submit_def["properties"]) == set(create_def["properties"]) | {
        "code",
        "idempotency_key",
    }
    for name, schema in create_def["properties"].items():
        assert submit_def["properties"][name] == schema, name
    assert submit_def["properties"]["code"]["enum"] == ["run_submit_unconfirmed"]

    # Mutations declare explicit request body contracts.
    assert (
        _body_ref(
            _operation(
                "/simulate/v3/test-executions/{test_execution_id}/share/", "POST"
            )
        )
        == "RunShareCreateRequest"
    )
    assert (
        _body_ref(_operation("/simulate/api/run-groups/", "POST"))
        == "SimulationRunGroupCreateRequest"
    )

    # Run plan additions are present in OpenAPI query and response definitions.
    run_plan_op = _operation("/simulate/api/harness-environments/{id}/run-plan/", "GET")
    run_plan_params = {param["name"]: param for param in run_plan_op["parameters"]}
    assert run_plan_params["trials"]["type"] == "integer"
    assert run_plan_params["trials"]["minimum"] == 1
    assert run_plan_params["trials"]["maximum"] == 20
    run_plan_props = swagger["definitions"]["HarnessRunPlan"]["properties"]
    assert {"conversations", "readiness_lines", "blockers"} <= set(run_plan_props)

    # Zero debt on every live-view path.
    covered_paths = {path for (_, path) in expected_responses}
    report = _debt_report()
    for bucket in (
        "mutation_endpoints_without_body_schema",
        "operations_without_response_schema",
    ):
        debt_paths = {item["path"] for item in report[bucket]}
        assert debt_paths.isdisjoint(covered_paths), f"debt in {bucket}"
    simulate_group = report["by_group"]["simulate"]
    assert simulate_group["broad_success_response_schemas"] == 0
    assert simulate_group["operations_without_error_response_schema"] == 0
    assert simulate_group["broad_error_response_schemas"] == 0


def test_run_plan_query_serializer_accepts_trials():
    query = HarnessRunPlanQuerySerializer(data={"trials": 3})
    assert query.is_valid(), query.errors
    assert query.validated_data["trials"] == 3


def test_live_view_feature_flag_and_capabilities_exposure():
    org_id = str(uuid.uuid4())
    org = type("Org", (), {"id": org_id})()

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        assert live_view_enabled(org=org) is False

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({org_id}),
    ):
        assert live_view_enabled(org=org) is True
        assert (
            live_view_enabled(org=type("OtherOrg", (), {"id": str(uuid.uuid4())})())
            is False
        )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert live_view_enabled(org=org) is True

    request = APIRequestFactory().get("/api/capabilities/")
    request.user = type("User", (), {"is_authenticated": True, "is_staff": False})()
    request.organization = org
    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({org_id}),
    ):
        response = CapabilitiesView().get(request)
    assert response.status_code == status.HTTP_200_OK
    feature = response.data["features"][SIMULATE_LIVE_VIEW_CAPABILITY_ID]
    assert feature["allowed"] is True
    assert feature["reason_code"] is None


@pytest.mark.django_db
def test_live_view_endpoints_are_gated_behind_feature_flag(auth_client):
    execution_id = uuid.uuid4()
    call_id = uuid.uuid4()
    group_id = uuid.uuid4()
    env_id = uuid.uuid4()

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        for url in (
            f"/simulate/v3/test-executions/{execution_id}/live/",
            f"/simulate/v3/test-executions/{execution_id}/live/events/",
            f"/simulate/v3/test-executions/{execution_id}/live/trials/{call_id}/",
            f"/simulate/v3/test-executions/{execution_id}/resume-plan/",
            f"/simulate/v3/test-executions/{execution_id}/cost/",
            f"/simulate/v3/test-executions/{execution_id}/share/",
            "/simulate/v3/shared-runs/test-token/",
            f"/simulate/api/run-groups/{group_id}/",
            f"/simulate/api/harness-environments/{env_id}/runs/by-idempotency-key/?key=abc",
        ):
            response = auth_client.get(url)
            assert response.status_code == status.HTTP_404_NOT_FOUND, (
                url,
                response.content,
            )
            assert response.json()["code"] == "live_view_disabled"

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # Runtime query validation rejects unknown fields even on contract stubs.
        bad_query = auth_client.get(
            f"/simulate/v3/test-executions/{execution_id}/live/events/",
            {"unknown_param": "1"},
        )
        assert bad_query.status_code == status.HTTP_400_BAD_REQUEST

        not_found_live = auth_client.get(
            f"/simulate/v3/test-executions/{execution_id}/live/"
        )
        assert not_found_live.status_code == status.HTTP_404_NOT_FOUND
        assert not_found_live.json()["code"] == "not_found"

        not_found_events = auth_client.get(
            f"/simulate/v3/test-executions/{execution_id}/live/events/"
        )
        assert not_found_events.status_code == status.HTTP_404_NOT_FOUND
        assert not_found_events.json()["code"] == "not_found"

        not_found_share = auth_client.get(
            f"/simulate/v3/test-executions/{execution_id}/share/"
        )
        assert not_found_share.status_code == status.HTTP_404_NOT_FOUND
        assert not_found_share.json()["code"] == "not_found"

        not_found_trial = auth_client.get(
            f"/simulate/v3/test-executions/{execution_id}/live/trials/{uuid.uuid4()}/"
        )
        assert not_found_trial.status_code == status.HTTP_404_NOT_FOUND
        assert not_found_trial.json()["code"] == "not_found"


@pytest.mark.django_db
def test_viewer_is_denied_live_view_mutations(organization, workspace):
    from accounts.tests.test_rbac_regressions import _viewer_client

    viewer = _viewer_client(organization, workspace)
    execution_id = uuid.uuid4()
    env_id = uuid.uuid4()

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        post_share = viewer.post(
            f"/simulate/v3/test-executions/{execution_id}/share/",
            {"expires_in_days": 7},
            format="json",
        )
        assert post_share.status_code == status.HTTP_403_FORBIDDEN

        delete_share = viewer.delete(
            f"/simulate/v3/test-executions/{execution_id}/share/"
        )
        assert delete_share.status_code == status.HTTP_403_FORBIDDEN

        post_group = viewer.post(
            "/simulate/api/run-groups/",
            {"environment_ids": [str(env_id)], "trials": 1},
            format="json",
        )
        assert post_group.status_code == status.HTTP_403_FORBIDDEN

        # Viewers are allowed to read live views (404 for unknown execution, never 403).
        get_live = viewer.get(f"/simulate/v3/test-executions/{execution_id}/live/")
        assert get_live.status_code == status.HTTP_404_NOT_FOUND
