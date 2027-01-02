"""Regression tests for inbound call discovery pair matching and unique attachment."""

import json
import os
import random
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from requests import Response
from temporalio.testing import ActivityEnvironment

from ee.voice.semantics import FAGICallData
from ee.voice.services.types.voice import CustomerMetrics
from ee.voice.services.vapi_service import VapiService
from ee.voice.temporal.activities.voice_xl import fetch_verified_client_call_data
from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.agent_version import AgentVersion
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, CallTranscript, TestExecution
from simulate.semantics import CallExecutionStatus, CallType
from simulate.services.customer_call_claim import (
    DUPLICATE_CUSTOMER_CALL_ID_ERROR,
    persist_claimed_customer_call,
)
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.test_executor import TestExecutor
from simulate.temporal.retry_policies import RESULT_READ_RETRY_POLICY
from simulate.temporal.types.activities import FetchClientCallInput
from tracer.models.observability_provider import ProviderChoices

VAPI_TEST_ENV = {
    "VAPI_API_KEY": "system-test-key",
    "VAPI_API_BASE_URL": "https://vapi.example",
}
SYSTEM_NUMBER = "+15550001111"
CUSTOMER_NUMBER = "+15550002222"
STARTED_AT = "2026-01-01T00:00:00Z"
ENDED_AT = "2026-01-01T00:02:00Z"
MESSAGES = [
    {"role": "bot", "message": "Hello, how can I help you today?"},
    {"role": "user", "message": "Please check my recent order status."},
]
# The same call in the customer's account: there the other party is the "bot".
CUSTOMER_SIDE_MESSAGES = [
    {"role": "user", "message": "Hello, how can I help you today?"},
    {"role": "bot", "message": "Please check my recent order status."},
]


def _make_vapi_service() -> VapiService:
    with patch.dict(os.environ, VAPI_TEST_ENV):
        return VapiService(api_key="customer-key")


def _make_our_call(
    *,
    system_phone: str = SYSTEM_NUMBER,
    customer_phone: str = CUSTOMER_NUMBER,
    raw_phone: str | None = SYSTEM_NUMBER,
    messages: list[dict[str, Any]] | None = None,
    use_artifact_messages: bool = False,
) -> FAGICallData:
    msg_list = MESSAGES if messages is None else messages
    artifact: dict[str, Any] = {}
    if raw_phone is not None:
        artifact["variableValues"] = {"phoneNumber": {"number": raw_phone}}
    raw_vapi: dict[str, Any] = {
        "id": "our-initiated-call",
        "startedAt": STARTED_AT,
        "endedAt": ENDED_AT,
        "artifact": artifact,
    }
    if use_artifact_messages:
        artifact["messages"] = msg_list
    else:
        raw_vapi["messages"] = msg_list
    return FAGICallData(
        call_id="our-call-exec",
        call_type=CallType.INBOUND,
        status=CallExecutionStatus.COMPLETED,
        assistant_id="system-assistant",
        system_phone_number=system_phone,
        customer_phone_number=customer_phone,
        system_phone_number_id="phone-id-1",
        transcript_available=True,
        recording_available=False,
        recording_url=None,
        log_url=None,
        ended_reason=None,
        summary=None,
        transcript={},
        recording={},
        performance_metrics={},
        cost_breakdown={},
        analysis_data={},
        evaluation_data={},
        metadata={},
        created_at=STARTED_AT,
        started_at=STARTED_AT,
        ended_at=ENDED_AT,
        updated_at=ENDED_AT,
        cost=0.05,
        raw_log={ProviderChoices.VAPI.value: raw_vapi},
    )


def _make_candidate(
    call_id: str = "cust-leg-1",
    *,
    phone_number: Any = CUSTOMER_NUMBER,
    customer_number: Any = SYSTEM_NUMBER,
    started_at: str = STARTED_AT,
    ended_at: str | None = ENDED_AT,
    messages: list[dict[str, Any]] | None = None,
    use_artifact_messages: bool = False,
    include_artifact: bool = True,
    raw_customer: Any = None,
) -> dict[str, Any]:
    msg_list = CUSTOMER_SIDE_MESSAGES if messages is None else messages
    payload: dict[str, Any] = {
        "id": call_id,
        "type": "inboundPhoneCall",
        "startedAt": started_at,
    }
    if ended_at is not None:
        payload["endedAt"] = ended_at
    if raw_customer is not None:
        payload["customer"] = raw_customer
    elif customer_number is not None:
        payload["customer"] = {"number": customer_number}
    if include_artifact:
        artifact: dict[str, Any] = {}
        if phone_number is not None:
            artifact["variableValues"] = {"phoneNumber": {"number": phone_number}}
        if use_artifact_messages:
            artifact["messages"] = msg_list
        payload["artifact"] = artifact
    if not use_artifact_messages:
        payload["messages"] = msg_list
    return payload


def _match(ours: FAGICallData, candidates: list[dict[str, Any]]) -> str | None:
    service = _make_vapi_service()
    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=candidates),
    ):
        return service._find_customer_vapi_call_id(
            "customer-key", "customer-assistant", ours
        )


def _vapi_json_response(
    status: int, body: dict[str, Any], request: Any = None
) -> Response:
    response = Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    if request is not None:
        response.request = request
        response.url = request.url
    return response


def _activity_env() -> ActivityEnvironment:
    now = datetime.now(UTC)
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        attempt=1,
        scheduled_time=now,
        current_attempt_scheduled_time=now,
        started_time=now,
        start_to_close_timeout=timedelta(seconds=90),
        schedule_to_close_timeout=timedelta(seconds=360),
        retry_policy=RESULT_READ_RETRY_POLICY,
        workflow_run_id="run-discovery-test",
    )
    return env


def _primary_vapi_payload(call_id: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "status": "ended",
        "type": "outboundPhoneCall",
        "startedAt": STARTED_AT,
        "endedAt": ENDED_AT,
        "endedReason": "customer-ended-call",
        "cost": 0.05,
        "costBreakdown": {"tts": 0.05},
        "customer": {"number": CUSTOMER_NUMBER},
        "artifact": {
            "variableValues": {"phoneNumber": {"number": SYSTEM_NUMBER}},
            "messages": MESSAGES,
        },
    }


def _customer_leg_payload(call_id: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "status": "ended",
        "type": "inboundPhoneCall",
        "startedAt": STARTED_AT,
        "endedAt": ENDED_AT,
        "endedReason": "assistant-ended-call",
        "cost": 0.05,
        "costs": [{"type": "voice", "characters": 100, "cost": 0.05}],
        "customer": {"number": SYSTEM_NUMBER},
        "artifact": {
            "variableValues": {"phoneNumber": {"number": CUSTOMER_NUMBER}},
            "messages": [
                *MESSAGES,
                {
                    "role": "tool_calls",
                    "toolCalls": [{"function": {"name": "lookup_order"}}],
                    "secondsFromStart": 3,
                },
            ],
        },
    }


@pytest.fixture
def make_call_execution(db, organization, workspace, user):
    agent_def = AgentDefinition.objects.create(
        agent_name="Inbound Discovery Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number=CUSTOMER_NUMBER,
        inbound=True,
        description="Discovery safety test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Inbound Discovery Simulator",
        prompt="Test prompt",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
        conversation_speed=1.0,
        interrupt_sensitivity=0.5,
        finished_speaking_sensitivity=0.5,
        max_call_duration_in_minutes=15,
        initial_message_delay=0,
        initial_message="Hello",
    )
    agent_version = AgentVersion.objects.create(
        agent_definition=agent_def,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "contact_number": CUSTOMER_NUMBER,
            "assistant_id": "customer-assistant",
            "api_key": "customer-key",
            "workspace_id": str(workspace.id),
        },
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Discovery Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Check order")
    scenario = Scenarios.objects.create(
        name="Discovery Scenario",
        description="Scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Discovery Run",
        description="Run",
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=2,
        simulator_agent=sim_agent,
        agent_definition=agent_def,
        agent_version=agent_version,
    )

    def _create(
        *,
        primary_call_id: str,
        customer_call_id: str | None = None,
        deleted: bool = False,
    ) -> CallExecution:
        call = CallExecution.objects.create(
            test_execution=test_exec,
            scenario=scenario,
            phone_number=CUSTOMER_NUMBER,
            service_provider_call_id=primary_call_id,
            customer_call_id=customer_call_id,
            status=CallExecution.CallStatus.COMPLETED,
            agent_version=agent_version,
            provider_call_data={"vapi": _primary_vapi_payload(primary_call_id)},
        )
        if deleted:
            call.deleted = True
            call.save(update_fields=["deleted"])
        return call

    async def _create_async(
        *,
        primary_call_id: str,
        customer_call_id: str | None = None,
        deleted: bool = False,
    ) -> CallExecution:
        call = await CallExecution.objects.acreate(
            test_execution=test_exec,
            scenario=scenario,
            phone_number=CUSTOMER_NUMBER,
            service_provider_call_id=primary_call_id,
            customer_call_id=customer_call_id,
            status=CallExecution.CallStatus.COMPLETED,
            agent_version=agent_version,
            provider_call_data={"vapi": _primary_vapi_payload(primary_call_id)},
        )
        if deleted:
            call.deleted = True
            await call.asave(update_fields=["deleted"])
        return call

    return _create, _create_async


def _find_match(ours: FAGICallData, candidates: list[dict[str, Any]]) -> str | None:
    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=candidates),
    ):
        return _make_vapi_service()._find_customer_vapi_call_id(
            "customer-key", "customer-assistant", ours
        )


# Calls that carry one matching number and no number of another caller.
MISSING_RECEIVER_OR_FORWARDED_CALLS = [
    pytest.param(
        _make_candidate("cust-leg-1", phone_number="+15558888888"),
        id="agent-number-forwarded",
    ),
    pytest.param(
        _make_candidate("cust-leg-1", phone_number=None), id="agent-number-missing"
    ),
    pytest.param(
        _make_candidate("cust-leg-1", include_artifact=False), id="no-artifact"
    ),
    pytest.param(
        _make_candidate("cust-leg-1", phone_number="---"), id="agent-number-no-digits"
    ),
]
WITHHELD_CALLER_CALLS = [
    pytest.param(
        _make_candidate("cust-leg-1", customer_number=None), id="caller-withheld"
    ),
    pytest.param(
        _make_candidate("cust-leg-1", raw_customer=SYSTEM_NUMBER),
        id="caller-not-an-object",
    ),
]
ONE_NUMBER_CALLS = [*MISSING_RECEIVER_OR_FORWARDED_CALLS, *WITHHELD_CALLER_CALLS]

UNRELATED_MESSAGES = [
    {"role": "bot", "message": "Unrelated automated message."},
    {"role": "user", "message": "Completely different topic."},
]


@pytest.mark.unit
@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(
            _make_candidate("forwarded-caller", customer_number="+15559999999"),
            id="mismatched-system-caller-id",
        ),
        pytest.param(
            _make_candidate("forwarded-receiver", phone_number="+15558888888"),
            id="mismatched-customer-receiver",
        ),
        pytest.param(
            _make_candidate(
                "reversed-pair",
                phone_number=SYSTEM_NUMBER,
                customer_number=CUSTOMER_NUMBER,
            ),
            id="reversed-number-pair",
        ),
        pytest.param(
            _make_candidate("no-numbers", phone_number=None, customer_number=None),
            id="no-numbers",
        ),
        pytest.param(
            _make_candidate(
                "wrong-receiver", phone_number="+15558888888", customer_number=None
            ),
            id="another-agent-number-and-no-caller",
        ),
    ],
)
def test_the_only_call_in_the_window_needs_no_matching_numbers(candidate):
    assert _match(_make_our_call(), [candidate]) == candidate["id"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("caller", "warnings"),
    [
        pytest.param("+15559999999", 1, id="other-numbers"),
        pytest.param(SYSTEM_NUMBER, 0, id="matching-numbers"),
        pytest.param(None, 0, id="unknown-caller"),
    ],
)
@patch("ee.voice.services.vapi_service.logger")
def test_the_only_call_with_other_numbers_is_logged_for_a_later_look(
    mock_logger, caller, warnings
):
    candidate = _make_candidate("only-leg", customer_number=caller)

    assert _match(_make_our_call(), [candidate]) == "only-leg"
    logged = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert logged.count("customer_call_match_low_confidence") == warnings


@pytest.mark.unit
@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(
            _make_candidate("other-caller", customer_number="+15559999999"),
            id="other-caller",
        ),
        pytest.param(
            _make_candidate("other-receiver", phone_number="+15558888888"),
            id="other-receiver",
        ),
        pytest.param(
            _make_candidate(
                "reversed-pair",
                phone_number=SYSTEM_NUMBER,
                customer_number=CUSTOMER_NUMBER,
            ),
            id="reversed-number-pair",
        ),
        pytest.param(
            _make_candidate("missing-receiver", phone_number=None),
            id="missing-receiver",
        ),
    ],
)
def test_several_calls_are_not_matched_against_their_numbers(candidate):
    stranger = _make_candidate("stranger", customer_number="+15557777777")

    assert _match(_make_our_call(), [candidate, stranger]) is None


@pytest.mark.unit
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_several_calls_without_a_caller_number_are_ranked_by_score(mock_slack):
    candidates = [
        _make_candidate(
            "later",
            customer_number=None,
            started_at="2026-01-01T00:00:05Z",
            messages=[],
        ),
        _make_candidate("closest", customer_number=None, messages=[]),
    ]

    assert _match(_make_our_call(), candidates) == "closest"
    mock_slack.assert_called_once()


@pytest.mark.unit
def test_a_livekit_simulator_matches_the_only_call_and_none_of_several():
    """Its call data is stored under another provider and holds no own number."""
    ours = _make_our_call(system_phone="")
    ours.raw_log = {ProviderChoices.LIVEKIT.value: {"room": "sim-room"}}

    assert _match(ours, [_make_candidate("only-leg")]) == "only-leg"
    assert _match(ours, [_make_candidate("leg-a"), _make_candidate("leg-b")]) is None


@pytest.mark.unit
def test_the_only_call_in_the_window_is_skipped_when_another_call_holds_it():
    service = _make_vapi_service()
    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=[_make_candidate("held")]),
    ):
        matched = service._find_customer_vapi_call_id(
            "customer-key",
            "customer-assistant",
            _make_our_call(),
            claimed_call_ids_lookup=lambda ids: {"held"}.intersection(ids),
        )

    assert matched is None


@pytest.mark.unit
@pytest.mark.parametrize("candidate", ONE_NUMBER_CALLS)
def test_lone_call_attaches_with_one_matching_number(candidate):
    assert _find_match(_make_our_call(), [candidate]) == "cust-leg-1"


@pytest.mark.unit
@pytest.mark.parametrize("candidate", MISSING_RECEIVER_OR_FORWARDED_CALLS)
def test_one_of_several_calls_needs_both_numbers(candidate):
    stranger = _make_candidate("stranger", customer_number="+15559999999")

    assert _find_match(_make_our_call(), [candidate, stranger]) is None


@pytest.mark.unit
@pytest.mark.parametrize("candidate", WITHHELD_CALLER_CALLS)
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_withheld_caller_alerts_on_low_score_and_yields_to_exact_pair(
    mock_slack, candidate
):
    stranger = _make_candidate("stranger", customer_number="+15559999999")
    low_score_withheld = {**candidate, "messages": UNRELATED_MESSAGES}

    assert _find_match(_make_our_call(), [low_score_withheld, stranger]) == "cust-leg-1"
    mock_slack.assert_called_once()

    mock_slack.reset_mock()
    exact = _make_candidate("exact-leg")
    assert _find_match(_make_our_call(), [candidate, exact]) == "exact-leg"
    mock_slack.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("system_phone", "customer_phone", "raw_phone"),
    [
        ("", CUSTOMER_NUMBER, None),
        (SYSTEM_NUMBER, "", SYSTEM_NUMBER),
        ("---", CUSTOMER_NUMBER, "---"),
    ],
    ids=["missing-our-system", "missing-our-customer", "punctuation-our-system"],
)
def test_the_only_call_is_matched_when_our_own_numbers_are_incomplete(
    system_phone, customer_phone, raw_phone
):
    ours = _make_our_call(
        system_phone=system_phone,
        customer_phone=customer_phone,
        raw_phone=raw_phone,
    )

    assert _match(ours, [_make_candidate("cust-leg-1")]) == "cust-leg-1"


@pytest.mark.unit
def test_inbound_primary_phone_id_alone_does_not_supply_a_number():
    ours = _make_our_call(system_phone="", raw_phone=None)
    primary = _primary_vapi_payload("primary-id-only")
    del primary["artifact"]["variableValues"]
    primary["phoneNumberId"] = "phone-id-1"
    ours.raw_log[ProviderChoices.VAPI.value] = primary

    # With a known number the matching call is taken; without it, none is.
    candidates = [
        _make_candidate("closest"),
        _make_candidate(
            "later", started_at="2026-01-01T00:00:05Z", messages=UNRELATED_MESSAGES
        ),
    ]

    assert _match(_make_our_call(), candidates) == "closest"
    assert _match(ours, candidates) is None


@pytest.mark.unit
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_low_scores_take_the_best_of_several_calls_with_an_alert(mock_slack):
    low_score_candidate = _make_candidate(
        "low-score-leg",
        started_at="2026-01-01T00:00:08Z",
        ended_at="2026-01-01T00:04:00Z",
        messages=[
            {"role": "bot", "message": "Unrelated automated message."},
            {"role": "user", "message": "Completely different topic."},
        ],
    )
    lower_score_candidate = _make_candidate(
        "lower-score-leg",
        started_at="2026-01-01T00:00:09Z",
        ended_at="2026-01-01T00:06:00Z",
        messages=[],
    )

    assert _match(_make_our_call(), [low_score_candidate]) == "low-score-leg"
    mock_slack.assert_not_called()

    matched = _match(_make_our_call(), [lower_score_candidate, low_score_candidate])

    assert matched == "low-score-leg"
    mock_slack.assert_called_once()


@pytest.mark.unit
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_two_dialogues_at_the_same_time_each_get_their_own_call(mock_slack):
    """Each account calls its own side "bot", so the labels are swapped."""
    dialogues = {
        "refund": ["I want my money back for the broken kettle", "Your order number?"],
        "booking": ["Is a table free tonight for four people", "We open at seven"],
    }

    def ours(name):
        said, answered = dialogues[name]
        return _make_our_call(
            messages=[
                {"role": "bot", "message": said},
                {"role": "user", "message": answered},
            ]
        )

    legs = [
        _make_candidate(
            name,
            started_at="2026-01-01T00:00:06Z",
            ended_at="2026-01-01T00:05:00Z",
            messages=[
                {"role": "user", "message": said},
                {"role": "bot", "message": answered},
            ],
        )
        for name, (said, answered) in dialogues.items()
    ]

    assert _match(ours("refund"), legs) == "refund"
    assert _match(ours("booking"), legs) == "booking"


@pytest.mark.unit
def test_agent_number_stored_without_country_code_matches_as_it_is_dialled():
    ours = _make_our_call(customer_phone="555-000-2222")
    candidates = [
        _make_candidate("cust-leg-1"),
        _make_candidate("stranger", customer_number="+15559999999"),
    ]

    assert _find_match(ours, candidates) == "cust-leg-1"


@pytest.mark.unit
def test_our_call_next_to_another_callers_call_needs_no_score():
    candidates = [
        _make_candidate("cust-leg-1", messages=UNRELATED_MESSAGES),
        _make_candidate("stranger", customer_number="+15559999999"),
    ]

    assert _find_match(_make_our_call(), candidates) == "cust-leg-1"


@pytest.mark.unit
def test_single_valid_matching_pair_and_artifact_messages_attaches():
    service = _make_vapi_service()
    ours = _make_our_call(use_artifact_messages=True)
    candidate = _make_candidate(
        "valid-leg",
        phone_number="+1 (555) 000-2222",
        customer_number="1-555-000-1111",
        use_artifact_messages=True,
    )

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=[candidate]),
    ):
        matched = service._find_customer_vapi_call_id(
            "customer-key", "customer-assistant", ours
        )

    assert matched == "valid-leg"


@pytest.mark.unit
def test_ambiguous_tied_distinct_candidates_are_refused():
    service = _make_vapi_service()
    ours = _make_our_call()
    candidates = [_make_candidate("leg-a"), _make_candidate("leg-b")]

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=candidates),
    ):
        matched = service._find_customer_vapi_call_id(
            "customer-key", "customer-assistant", ours
        )

    assert matched is None


# One agent script. Each step has two wordings of the agent and of the caller.
AGENT_SCRIPT = [
    (
        "Thank you for calling Lakeside Dental, this is Ava. How can I help you?",
        "Hi, you have reached Lakeside Dental, Ava speaking. What can I do for you?",
        "Hi, my name is {name} and I would like to book {visit}.",
        "Hello, this is {name}. I was hoping to get {visit} on the calendar.",
    ),
    (
        "I can help you with that. Have you been to our office before?",
        "Of course. Are you an existing patient with us?",
        "No, this would be my first time. {friend} told me about you.",
        "I am a new patient, I heard about your office from {friend}.",
    ),
    (
        "Great. Could you give me your date of birth and a phone number, please?",
        "Wonderful. When were you born, and which number should we call?",
        "Sure, I was born on {born}, and you can reach me at {phone}.",
        "My birthday is {born}. The best number is {phone}, that is my cell.",
    ),
    (
        "Do you have dental insurance you would like to use?",
        "Will you be using any insurance for this visit?",
        "Yes, I have {insurance} through my work.",
        "I think I am covered by {insurance}, is that accepted?",
    ),
    (
        "We do accept that plan. Which day works best for you?",
        "Yes, we take that insurance. What day would you like to come in?",
        "Could I come in on {day}? {pain}",
        "I would prefer {day} if you have it. {pain}",
    ),
    *(
        (
            f"For {topic} you would see our {team} team, please plan {minutes} minutes.",
            f"Our {team} team takes care of {topic}, that is about {minutes} minutes.",
            f"Okay, and what about {question}, is that possible too?",
            f"Good to know. My family also asked about {question}, by the way.",
        )
        for topic, team, minutes, question in [
            ("a first visit", "front desk", 15, "whitening"),
            ("whitening", "hygiene", 45, "braces for a teenager"),
            ("braces", "orthodontic", 60, "payment plans"),
            ("payment plans", "billing", 10, "a night guard"),
            ("a night guard", "laboratory", 30, "wisdom teeth"),
            ("wisdom teeth", "surgery", 90, "sedation"),
            ("sedation", "anaesthesia", 25, "parking at your office"),
        ]
    ),
]
OUR_CALLER = {
    "name": "Maria Lopez",
    "visit": "a teeth cleaning",
    "friend": "my neighbor Tom",
    "born": "March 3rd 1985",
    "phone": "415 555 0134",
    "insurance": "Delta Dental",
    "day": "Tuesday at ten",
    "pain": "My lower left molar hurts when I drink something cold.",
}
OTHER_CALLER = {
    "name": "James Whitfield",
    "visit": "a root canal consultation",
    "friend": "an online review",
    "born": "November 21st 1962",
    "phone": "212 555 0188",
    "insurance": "Cigna",
    "day": "Friday around half past four",
    "pain": "No pain, but my gums bleed when I brush.",
}


def _dialogue(caller: dict[str, str], wording: int, steps: int) -> list[str]:
    """Lines of one call, agent and caller in turn, for one choice of wordings."""
    pick = random.Random(wording)
    lines: list[str] = []
    for step in AGENT_SCRIPT[:steps]:
        lines.append(pick.choice(step[:2]))
        lines.append(pick.choice(step[2:]).format(**caller))
    return lines


def _misheard(line: str, error_rate: float, rng: random.Random) -> str:
    """The line as a speech-to-text engine writes it, with wrong words."""
    heard: list[str] = []
    for word in line.split():
        roll = rng.random() / error_rate
        if roll < 0.3:
            spot = rng.randrange(len(word))
            heard.append(word[:spot] + rng.choice("aeilnrst") + word[spot + 1 :])
        elif roll < 0.5:
            heard.append(rng.choice(["the", "it", "uh", "for", "there"]))
        elif roll < 0.75:
            heard += [word, rng.choice(["uh", "um", "so"])]
        elif roll >= 1:
            heard.append(word)
    text = " ".join(heard)
    return text if rng.random() < 0.7 else re.sub(r"[.,?]", "", text)


def _account_messages(
    lines: list[str], *, agent_account: bool, error_rate: float, rng: random.Random
) -> list[dict[str, Any]]:
    """One party's record: its own lines are exact, the other party's are heard."""
    messages: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        own_line = (index % 2 == 0) == agent_account
        text = line if own_line else _misheard(line, error_rate, rng)
        role = "bot" if own_line else "user"
        words = text.split()
        # An engine often stores one long turn as two messages.
        cut = len(words) // 2 if len(words) > 6 and rng.random() < 0.2 else 0
        parts = [words[:cut], words[cut:]] if cut else [words]
        messages += [{"role": role, "message": " ".join(part)} for part in parts]
    return messages


def _call_and_candidates(
    others: dict[str, tuple[dict[str, str], int]],
    *,
    steps: int,
    error_rate: float,
    seed: int,
    with_ours: bool = True,
) -> tuple[FAGICallData, list[dict[str, Any]]]:
    """Our call and the calls of the customer's account, all at the same time.

    The other calls start closest to ours and last exactly as long, so nothing
    but the transcript speaks against them.
    """
    rng = random.Random(seed)
    lines = _dialogue(OUR_CALLER, seed, steps)
    ours = _make_our_call(
        messages=_account_messages(
            lines, agent_account=False, error_rate=error_rate, rng=rng
        )
    )
    candidates = [
        _make_candidate(
            call_id,
            messages=_account_messages(
                _dialogue(caller, wording, steps),
                agent_account=True,
                error_rate=error_rate,
                rng=rng,
            ),
        )
        for call_id, (caller, wording) in others.items()
    ]
    if with_ours:
        candidates.append(
            _make_candidate(
                "ours",
                started_at="2026-01-01T00:00:02Z",
                ended_at="2026-01-01T00:02:03Z",
                messages=_account_messages(
                    lines, agent_account=True, error_rate=error_rate, rng=rng
                ),
            )
        )
    return ours, candidates


@pytest.mark.unit
@pytest.mark.parametrize("error_rate", [0.03, 0.10])
@pytest.mark.parametrize("steps", [2, 5, 12], ids=["short", "medium", "long"])
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_only_our_call_is_attached_among_calls_with_the_same_script(
    mock_slack, steps, error_rate
):
    seed = 1
    others = {
        "other-wording": (OTHER_CALLER, seed + 1),
        "another-wording": (OTHER_CALLER, seed + 2),
        # Word for word our script, only the caller's details differ.
        "same-wording": (OTHER_CALLER, seed),
    }
    case = {"steps": steps, "error_rate": error_rate, "seed": seed}

    assert _find_match(*_call_and_candidates(others, **case)) == "ours"
    mock_slack.assert_not_called()

    without_ours = _call_and_candidates(others, **case, with_ours=False)
    assert _find_match(*without_ours) in others
    mock_slack.assert_called_once()


@pytest.mark.unit
def test_calls_that_differ_in_one_name_are_refused_as_ambiguous():
    twin = {**OUR_CALLER, "name": "Marta Lopes"}

    ours, candidates = _call_and_candidates(
        {"twin": (twin, 1)}, steps=12, error_rate=0.03, seed=1
    )

    assert _find_match(ours, candidates) is None


@pytest.mark.unit
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_a_nearly_identical_call_is_not_taken_for_ours(mock_slack):
    # With errors, our own call can end up just below the minimum similarity
    # and the other call just above it. The margin keeps the other call from
    # being accepted silently as a clear match without a low-confidence alert.
    near = {**OUR_CALLER, "name": "Marta Lopes", "day": "Friday at two"}

    unalerted_matches = set()
    for seed in range(9000, 9025):
        mock_slack.reset_mock()
        matched = _find_match(
            *_call_and_candidates(
                {"near": (near, seed)}, steps=2, error_rate=0.10, seed=seed
            )
        )
        if mock_slack.call_count == 0:
            unalerted_matches.add(matched)

    assert unalerted_matches <= {"ours", None}


@pytest.mark.unit
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_enough_points_do_not_replace_a_similar_transcript(mock_slack):
    # Same start and length give 120 points, so 200 needs little similarity,
    # yet neither call reaches the clear-match similarity floor and the alert fires.
    lines = [m["message"] for m in MESSAGES]
    ours = _make_our_call()
    candidates = [
        _make_candidate(
            call_id,
            messages=[
                {"role": "user", "message": lines[0]},
                {"role": "bot", "message": f"{lines[1]} {more}"},
            ],
        )
        for call_id, more in [
            ("other-1", "It is about the blue lamp from Monday, still not here."),
            ("other-2", "I also want to return two pairs of shoes, please."),
        ]
    ]

    assert _find_match(ours, candidates) in {"other-1", "other-2"}
    mock_slack.assert_called_once()


def _make_livekit_call() -> FAGICallData:
    """An inbound call a LiveKit simulator placed: it knows no own number."""
    ours = _make_our_call(system_phone="", raw_phone=None)
    ours.raw_log = {ProviderChoices.LIVEKIT.value: {"room_name": "call_lk_1"}}
    return ours


@pytest.mark.unit
@pytest.mark.parametrize(
    ("candidates", "claimed", "expected"),
    [
        pytest.param([_make_candidate("leg-1")], set(), "leg-1", id="only-call"),
        pytest.param(
            [_make_candidate("leg-1", customer_number=None)],
            set(),
            "leg-1",
            id="caller-number-withheld",
        ),
        pytest.param(
            [_make_candidate("leg-1", phone_number="+15558888888")],
            set(),
            "leg-1",
            id="another-agent-number",
        ),
        pytest.param(
            [_make_candidate("leg-1", phone_number=None)],
            set(),
            "leg-1",
            id="no-agent-number",
        ),
        pytest.param(
            [_make_candidate("leg-1"), _make_candidate("leg-2")],
            set(),
            None,
            id="two-calls",
        ),
        pytest.param(
            [_make_candidate("leg-1"), _make_candidate("leg-2")],
            {"leg-1"},
            None,
            id="two-calls-one-claimed",
        ),
        pytest.param([_make_candidate("leg-1")], {"leg-1"}, None, id="claimed"),
    ],
)
@patch("ee.voice.services.vapi_service.send_critical_slack_notification")
def test_livekit_primary_attaches_only_the_sole_call_to_the_agents_number(
    mock_slack, candidates, claimed, expected
):
    service = _make_vapi_service()

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls", return_value=candidates),
    ):
        matched = service._find_customer_vapi_call_id(
            "customer-key",
            "customer-assistant",
            _make_livekit_call(),
            claimed_call_ids_lookup=lambda ids: claimed.intersection(ids),
        )

    assert matched == expected
    mock_slack.assert_not_called()


@pytest.mark.unit
def test_livekit_primary_without_the_agents_number_is_refused():
    service = _make_vapi_service()
    ours = _make_livekit_call()
    ours.customer_phone_number = ""

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch.object(VapiService, "list_calls") as list_calls,
    ):
        matched = service._find_customer_vapi_call_id(
            "customer-key", "customer-assistant", ours
        )

    assert matched is None
    list_calls.assert_not_called()


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_livekit_simulator_stores_the_customers_vapi_call(make_call_execution):
    _, create_async = make_call_execution
    call = await create_async(primary_call_id="call_lk_1")
    call.provider_call_data = {"livekit": {"room_name": "call_lk_1"}}
    call.started_at = datetime.fromisoformat(STARTED_AT.replace("Z", "+00:00"))
    await call.asave(update_fields=["provider_call_data", "started_at"])

    def _fake_send(_adapter, request, **_kwargs):
        return _vapi_json_response(200, _customer_leg_payload("leg-1"), request)

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch(
            "requests.adapters.HTTPAdapter.send",
            autospec=True,
            side_effect=_fake_send,
        ),
        patch.object(
            VapiService, "list_calls", return_value=[_make_candidate("leg-1")]
        ),
    ):
        result = await _activity_env().run(
            fetch_verified_client_call_data,
            FetchClientCallInput(
                call_id=str(call.pk),
                call_type=CallType.INBOUND.value,
                client_provider="vapi",
                client_api_key="customer-key",
                client_assistant_id="customer-assistant",
                system_phone_number=None,
                customer_phone_number=CUSTOMER_NUMBER,
                expected_provider_call_id="call_lk_1",
            ),
        )

    assert result.success, result.error
    await call.arefresh_from_db()
    # Tool evaluation reads the customer's call by this id.
    assert call.customer_call_id == "leg-1"
    assert call.provider_call_data["livekit"] == {"room_name": "call_lk_1"}
    assert call.provider_call_data["vapi"]["id"] == "leg-1"


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("simulator", "system_number", "time_field"),
    [
        pytest.param("vapi", SYSTEM_NUMBER, None, id="vapi"),
        pytest.param("livekit", None, "started_at", id="livekit"),
        pytest.param("livekit", None, "created_at", id="livekit-without-a-start-time"),
    ],
)
async def test_verified_enrichment_attaches_the_only_call_without_numbers(
    make_call_execution, simulator, system_number, time_field
):
    _, create_async = make_call_execution
    call = await create_async(primary_call_id="primary-1")
    if simulator == "livekit":
        stored = {
            "provider_call_data": {"livekit": {"room_name": "primary-1"}},
            "started_at": None,
            time_field: datetime.fromisoformat(STARTED_AT.replace("Z", "+00:00")),
        }
        await CallExecution.objects.filter(id=call.id).aupdate(**stored)
    only_candidate = {
        "id": "only-leg",
        "type": "inboundPhoneCall",
        "startedAt": STARTED_AT,
    }
    sent_requests: list[str] = []

    def _fake_send(_adapter, request, **_kwargs):
        sent_requests.append(request.url)
        return _vapi_json_response(200, _customer_leg_payload("only-leg"), request)

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch(
            "requests.adapters.HTTPAdapter.send",
            autospec=True,
            side_effect=_fake_send,
        ),
        patch.object(VapiService, "list_calls", return_value=[only_candidate]),
    ):
        result = await _activity_env().run(
            fetch_verified_client_call_data,
            FetchClientCallInput(
                call_id=str(call.pk),
                call_type=CallType.INBOUND.value,
                client_provider="vapi",
                client_api_key="customer-key",
                client_assistant_id="customer-assistant",
                system_phone_number=system_number,
                customer_phone_number=CUSTOMER_NUMBER,
                expected_provider_call_id="primary-1",
            ),
        )

    assert result.success, result.error
    assert len(sent_requests) == 1
    await call.arefresh_from_db()
    assert call.customer_call_id == "only-leg"
    assert call.customer_cost_breakdown


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("holder_deleted", [False, True], ids=["active", "deleted"])
async def test_duplicate_customer_call_id_is_refused_in_discovery_and_race(
    make_call_execution,
    holder_deleted: bool,
):
    _, create_async = make_call_execution
    await create_async(
        primary_call_id="primary-existing",
        customer_call_id="shared-leg-id",
        deleted=holder_deleted,
    )
    second_call = await create_async(primary_call_id="primary-second")
    duplicate_candidate = _make_candidate("shared-leg-id", use_artifact_messages=True)
    sent_requests: list[str] = []

    def _fake_send(_adapter, request, **_kwargs):
        sent_requests.append(request.url)
        body = _customer_leg_payload("shared-leg-id")
        return _vapi_json_response(200, body, request)

    enrichment_input = FetchClientCallInput(
        call_id=str(second_call.pk),
        call_type=CallType.INBOUND.value,
        client_provider="vapi",
        client_api_key="customer-key",
        client_assistant_id="customer-assistant",
        system_phone_number=SYSTEM_NUMBER,
        customer_phone_number=CUSTOMER_NUMBER,
        expected_provider_call_id="primary-second",
    )

    # 1. Discovery skips already-claimed customer_call_id and makes zero GETs.
    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch(
            "requests.adapters.HTTPAdapter.send",
            autospec=True,
            side_effect=_fake_send,
        ),
        patch.object(VapiService, "list_calls", return_value=[duplicate_candidate]),
    ):
        discovery_result = await _activity_env().run(
            fetch_verified_client_call_data, enrichment_input
        )

    assert not discovery_result.success
    assert sent_requests == []
    await second_call.arefresh_from_db()
    assert second_call.customer_call_id is None

    # 2. Even if find_client_call returns the duplicate (concurrent race),
    #    atomic claim refuses it without modifying the row or injecting tools.
    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch(
            "requests.adapters.HTTPAdapter.send",
            autospec=True,
            side_effect=_fake_send,
        ),
        patch.object(VapiService, "find_client_call", return_value="shared-leg-id"),
        patch(
            "ee.voice.temporal.activities.voice_xl.is_customer_call_id_claimed",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_agent_versions.advisory_xact_lock",
            wraps=advisory_xact_lock,
        ) as lock_spy,
    ):
        race_result = await _activity_env().run(
            fetch_verified_client_call_data, enrichment_input
        )

    assert not race_result.success
    assert race_result.error == DUPLICATE_CUSTOMER_CALL_ID_ERROR
    if connection.vendor == "postgresql":
        lock_spy.assert_called_once_with("voice-customer-call-id:shared-leg-id")
    await second_call.arefresh_from_db()
    assert second_call.customer_call_id is None
    assert second_call.provider_call_data["vapi"]["id"] == "primary-second"
    transcripts = CallTranscript.objects.filter(call_execution=second_call)
    assert not await transcripts.aexists()


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_number", "primary_phone_field"),
    [
        pytest.param(SYSTEM_NUMBER, None, id="workflow-number"),
        pytest.param(None, None, id="inbound-artifact-number"),
        pytest.param(None, "number", id="inbound-phone-number"),
        pytest.param(None, "twilioPhoneNumber", id="inbound-twilio-number"),
    ],
)
async def test_discovery_skips_claimed_leg_and_attaches_unclaimed_match(
    make_call_execution,
    workflow_number,
    primary_phone_field,
):
    _, create_async = make_call_execution
    await create_async(
        primary_call_id="primary-first",
        customer_call_id="claimed-leg",
    )
    second_call = await create_async(primary_call_id="primary-second")
    # Inbound simulations dial out from the primary leg. The workflow only
    # acquires a system number for outbound simulations.
    if primary_phone_field:
        primary = second_call.provider_call_data["vapi"]
        del primary["artifact"]["variableValues"]
        primary["phoneNumberId"] = "phone-id-1"
        primary["phoneNumber"] = {primary_phone_field: SYSTEM_NUMBER}
        await second_call.asave(update_fields=["provider_call_data"])
    candidates = [
        _make_candidate("claimed-leg", use_artifact_messages=True),
        _make_candidate("unclaimed-leg", use_artifact_messages=True),
    ]
    sent_requests: list[str] = []

    def _fake_send(_adapter, request, **_kwargs):
        sent_requests.append(request.url)
        body = _customer_leg_payload("unclaimed-leg")
        return _vapi_json_response(200, body, request)

    with (
        patch.dict(os.environ, VAPI_TEST_ENV),
        patch(
            "requests.adapters.HTTPAdapter.send",
            autospec=True,
            side_effect=_fake_send,
        ),
        patch.object(VapiService, "list_calls", return_value=candidates),
    ):
        result = await _activity_env().run(
            fetch_verified_client_call_data,
            FetchClientCallInput(
                call_id=str(second_call.pk),
                call_type=CallType.INBOUND.value,
                client_provider="vapi",
                client_api_key="customer-key",
                client_assistant_id="customer-assistant",
                system_phone_number=workflow_number,
                customer_phone_number=CUSTOMER_NUMBER,
                expected_provider_call_id="primary-second",
            ),
        )

    assert result.success, result.error
    assert sent_requests == ["https://vapi.example/call/unclaimed-leg"]
    await second_call.arefresh_from_db()
    assert second_call.customer_call_id == "unclaimed-leg"


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
def test_persist_claimed_customer_call_allows_same_call_retry_and_refuses_other(
    make_call_execution,
):
    create_sync, _ = make_call_execution
    first_call = create_sync(
        primary_call_id="primary-first",
        customer_call_id="unique-leg",
    )
    second_call = create_sync(primary_call_id="primary-second")

    same_call = persist_claimed_customer_call(
        first_call.id, "unique-leg", lambda _call: []
    )
    other_call = persist_claimed_customer_call(
        second_call.id, "unique-leg", lambda _call: []
    )

    assert same_call is not None
    assert same_call.id == first_call.id
    assert other_call is None
    second_call.refresh_from_db()
    assert second_call.customer_call_id is None


@pytest.mark.integration
@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
def test_store_customer_call_artifacts_refuses_duplicate_customer_call_id(
    make_call_execution,
):
    create_sync, _ = make_call_execution
    create_sync(
        primary_call_id="primary-first",
        customer_call_id="taken-leg-id",
    )
    second_call = create_sync(primary_call_id="primary-second")

    executor = object.__new__(TestExecutor)
    mock_vsm = MagicMock()
    mock_vsm.get_customer_metrics.return_value = CustomerMetrics(
        system_metrics={"tts": 120.0},
        cost_breakdown={"tts": {"cost": 0.05}},
        total_cost=0.05,
    )
    executor.voice_service_manager = mock_vsm
    customer_data = _make_our_call()
    customer_data.log_url = "https://logs.example/taken-leg.txt"

    with (
        patch(
            "ee.voice.tasks.call_log_tasks.ingest_call_logs_task.apply_async"
        ) as mock_ingest,
        patch(
            "simulate.services.test_executor.persist_claimed_customer_call",
            wraps=persist_claimed_customer_call,
        ) as persist_spy,
    ):
        executor._store_customer_call_artifacts(
            call_execution=second_call,
            customer_call_id="taken-leg-id",
            call_data=customer_data,
        )

    mock_vsm.get_customer_metrics.assert_called_once_with(customer_data)
    persist_spy.assert_called_once()
    mock_ingest.assert_not_called()
    assert second_call.customer_call_id is None
    second_call.refresh_from_db()
    assert second_call.customer_call_id is None
    assert second_call.customer_cost_breakdown is None
    assert second_call.customer_log_url is None
