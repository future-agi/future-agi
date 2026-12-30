"""The voice list's filter values, read from stored call spans.

The list shows a call's status, type and cost as Python derives them from the
provider's log; its filters derive them in SQL. These cases store a call and
check that TrajectDB answers what the list shows, especially for provider prices
sent as JSON strings.
"""

import json
import uuid
from datetime import UTC, datetime

import pytest

from tracer.services.observability_providers import ObservabilityService
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    VOICE_NUMBER_METRICS,
    VOICE_TEXT_METRICS,
)
from tracer.tests._tdb_seed import seed_span

pytestmark = [pytest.mark.integration, pytest.mark.slow]

START = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
ENCODINGS = ("object", "encoded")


def _stored_value(
    metric: str,
    *,
    raw_log: dict,
    provider: str,
    gen_ai_system: str = "",
    encoding: str = "object",
):
    """What ``metric`` reads as on a stored call with this provider log."""
    project_id, span_id = str(uuid.uuid4()), uuid.uuid4().hex[:16]
    attributes = {"raw_log": raw_log if encoding == "object" else json.dumps(raw_log)}
    if gen_ai_system:
        attributes["gen_ai.system"] = gen_ai_system
    seed_span(
        {
            "id": span_id,
            "trace_id": str(uuid.uuid4()),
            "project_id": project_id,
            "name": "call",
            "observation_type": "conversation",
            "provider": provider,
            "start_time": START,
            "end_time": START,
            "span_attributes": attributes,
        }
    )
    expression = VOICE_TEXT_METRICS.get(metric) or VOICE_NUMBER_METRICS[metric]
    ((value,),) = (
        get_trajectdb_client()
        .query(
            f"SELECT {expression} FROM spans "  # noqa: S608 - the product's own SQL
            "WHERE project_id = {project_id:String} AND span_id = {span_id:String}",
            {"project_id": project_id, "span_id": span_id},
        )
        .rows
    )
    return value


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_twilio_string_price_is_parsed_in_every_raw_log_encoding(encoding):
    cost = _stored_value(
        "cost_cents",
        raw_log={"sid": "CA0123", "price": "-0.0085"},
        provider="twilio",
        encoding=encoding,
    )

    assert cost == pytest.approx(0.85)


def test_cost_distinguishes_explicit_zero_from_missing():
    assert (
        _stored_value(
            "cost_cents", raw_log={"id": "call-1", "cost": 0}, provider="vapi"
        )
        == 0
    )
    assert (
        _stored_value("cost_cents", raw_log={"id": "call-1"}, provider="vapi") is None
    )


@pytest.mark.parametrize(
    ("provider", "raw_log"),
    [
        ("vapi", {"id": "v-1", "cost": None}),
        ("retell", {"call_id": "r-1", "call_cost": {"combined_cost": None}}),
        (
            "eleven_labs",
            {"conversation_id": "e-1", "metadata": {"cost": None}},
        ),
        ("bland", {"call_id": "b-1", "price": None}),
        ("twilio", {"sid": "t-1", "price": None}),
        ("twilio", {"sid": "t-1", "price": {"wrong": "type"}}),
    ],
)
def test_null_or_wrong_typed_provider_cost_does_not_become_zero(provider, raw_log):
    assert _stored_value("cost_cents", raw_log=raw_log, provider=provider) is None


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("initiated", "in-progress"),
        ("future-provider-state", "in-progress"),
        ("  ERROR  ", "failed"),
        (None, None),
    ],
)
def test_status_never_escapes_the_closed_vocabulary(raw_status, expected):
    raw_log = {"conversation_id": "el-1"}
    if raw_status is not None:
        raw_log["status"] = raw_status

    assert (
        _stored_value("call_status", raw_log=raw_log, provider="eleven_labs")
        == expected
    )


@pytest.mark.parametrize(
    (
        "provider",
        "gen_ai_system",
        "raw_log",
        "expected_status",
        "expected_call_type",
    ),
    [
        (
            "vapi",
            "retell",
            {"call_status": "ended", "direction": "inbound"},
            "in-progress",
            "outbound",
        ),
        (
            "openai",
            "retell",
            {
                "call_status": "ended",
                "direction": "outbound",
                "status": "failed",
                "type": "inboundPhoneCall",
            },
            "completed",
            "outbound",
        ),
        (
            "openai",
            "unknown",
            {"call_status": "ended", "direction": "inbound"},
            "in-progress",
            "outbound",
        ),
    ],
)
def test_status_and_call_type_use_consumer_provider_precedence(
    provider,
    gen_ai_system,
    raw_log,
    expected_status,
    expected_call_type,
):
    call = {
        "raw_log": raw_log,
        "provider": provider,
        "gen_ai_system": gen_ai_system,
    }

    assert _stored_value("call_status", **call) == expected_status
    assert _stored_value("call_type", **call) == expected_call_type


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize(
    "call_status",
    ["ended", "error", "not_connected", "ongoing", "registered", None],
)
def test_retell_status_filter_matches_list_status(encoding, call_status):
    raw_log = {"call_id": "retell-1"}
    if call_status is not None:
        raw_log["call_status"] = call_status

    assert (
        _stored_value(
            "call_status", raw_log=raw_log, provider="retell", encoding=encoding
        )
        == ObservabilityService.process_raw_logs(raw_log, "retell")["status"]
    )
