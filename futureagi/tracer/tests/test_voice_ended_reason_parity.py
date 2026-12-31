"""One ended reason of a call: in the list, its filter and the filter's picker."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.observability_provider import ProviderChoices
from tracer.services.observability_providers import ObservabilityService
from tracer.services.topics import scope
from tracer.services.trajectdb.filter_value_reads import read_span_system_filter_values
from tracer.tests._tdb_seed import seed_spans

NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("provider", "raw_log", "expected"),
    [
        (
            ProviderChoices.VAPI,
            {"id": "vapi-1", "endedReason": "assistant-ended-call", "messages": []},
            "assistant-ended-call",
        ),
        (
            ProviderChoices.RETELL,
            {
                "call_id": "retell-1",
                "disconnection_reason": "user_hangup",
                "call_cost": {},
            },
            "user_hangup",
        ),
    ],
)
def test_voice_list_uses_provider_ended_reason(provider, raw_log, expected):
    result = ObservabilityService.process_raw_logs(raw_log, provider)

    assert result["ended_reason"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("provider", "raw_log"),
    [
        (ProviderChoices.VAPI, {"id": "vapi-1", "messages": []}),
        (
            ProviderChoices.VAPI,
            {"id": "vapi-1", "endedReason": None, "messages": []},
        ),
        (ProviderChoices.RETELL, {"call_id": "retell-1", "call_cost": {}}),
        (
            ProviderChoices.RETELL,
            {
                "call_id": "retell-1",
                "disconnection_reason": None,
                "call_cost": {},
            },
        ),
    ],
)
def test_voice_list_falls_back_to_stored_reason_when_provider_reason_is_missing(
    provider, raw_log
):
    attrs = {"ended_reason": "collector-ended-call"}

    result = ObservabilityService.process_raw_logs(
        raw_log,
        provider,
        span_attributes=attrs,
    )

    assert result["ended_reason"] == "collector-ended-call"


@pytest.mark.unit
def test_voice_list_uses_stored_ended_reason_without_raw_log():
    attrs = {"ended_reason": "collector-ended-call"}

    assert (
        ObservabilityService.process_raw_logs(
            {}, ProviderChoices.VAPI, span_attributes=attrs
        )["ended_reason"]
        == "collector-ended-call"
    )


# The calls of one project: the provider, its log, and whether it is a call's root.
_CALLS = {
    "vapi": (ProviderChoices.VAPI, {"endedReason": "assistant-ended-call"}, {}),
    "retell": (ProviderChoices.RETELL, {"disconnection_reason": "user_hangup"}, {}),
    # The provider gave no reason: the stored one is shown.
    "vapi-none": (ProviderChoices.VAPI, {"messages": []}, {}),
    "no-log": (ProviderChoices.VAPI, None, {}),
    # Neither is the root of a call.
    "chat": (ProviderChoices.VAPI, {"endedReason": "of-a-chat"}, {"observation_type": "llm"}),
    "child": (ProviderChoices.VAPI, {"endedReason": "of-a-child"}, {"parent_span_id": "x"}),
}


@pytest.fixture
def calls(observe_project):
    seed_spans(
        {
            "project_id": str(observe_project.id),
            "trace_id": f"{observe_project.id}-{name}",
            "id": f"{observe_project.id}-{name}",
            "parent_span_id": None,
            "observation_type": "conversation",
            "name": "call",
            "provider": str(getattr(provider, "value", provider)),
            "status": "OK",
            "start_time": NOW - timedelta(hours=1),
            "end_time": NOW,
            "span_attributes": {
                "ended_reason": "collector-ended-call",
                **({} if raw_log is None else {"raw_log": raw_log}),
            },
            **extra,
        }
        for name, (provider, raw_log, extra) in _CALLS.items()
    )
    return str(observe_project.id)


@pytest.mark.django_db
def test_the_picker_offers_the_reasons_the_list_shows(calls):
    read = read_span_system_filter_values(
        None, project_ids=[calls], metric_name="ended_reason", now=NOW
    )

    shown = {
        ObservabilityService.process_raw_logs(
            raw_log or {},
            provider,
            span_attributes={"ended_reason": "collector-ended-call"},
        )["ended_reason"]
        for provider, raw_log, extra in _CALLS.values()
        if not extra
    }
    assert set(read.values) == shown
    assert shown == {"assistant-ended-call", "user_hangup", "collector-ended-call"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reason, kept",
    [
        ("assistant-ended-call", {"vapi"}),
        ("user_hangup", {"retell"}),
        ("collector-ended-call", {"vapi-none", "no-log"}),
        ("of-a-chat", set()),
    ],
)
def test_the_list_filter_compares_the_same_reason(calls, reason, kept):
    item = {
        "column_id": "ended_reason",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": [reason],
        },
    }
    window = (NOW - timedelta(days=1), NOW + timedelta(days=1))
    assert scope.matching_unit_ids(calls, "traces", [item], window) == {
        f"{calls}-{name}" for name in kept
    }


