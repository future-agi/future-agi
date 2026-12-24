"""Pull-based observability for Bland + Twilio: normalizers, fetcher dispatch, registry wiring."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.temporal.utils import async_storage
from tfc.utils.ssrf_guard import SsrfResponse
from tracer.models.observability_provider import ProviderChoices
from tracer.services.observability_providers import (
    ObservabilityService,
    ProviderFetchTruncated,
)
from tracer.utils.bland import normalize_bland_data
from tracer.utils.eleven_labs import normalize_eleven_labs_data
from tracer.utils.twilio_calls import normalize_twilio_data

BLAND_CALL = {
    "call_id": "bl-123",
    "created_at": "2026-06-09T20:00:00Z",
    "started_at": "2026-06-09T20:00:05Z",
    "end_at": "2026-06-09T20:01:05Z",
    "call_length": 1.0,  # minutes
    "completed": True,
    "status": "completed",
    "to": "+15551230000",
    "from": "+15559990000",
    "price": 0.09,
    "recording_url": None,
    "transcripts": [
        {"id": 1, "user": "assistant", "text": "Hello, how can I help?"},
        {"id": 2, "user": "user", "text": "What are your opening hours?"},
    ],
}

TWILIO_CALL = {
    "sid": "CA0123",
    "status": "completed",
    "start_time": "Tue, 09 Jun 2026 20:00:00 +0000",
    "end_time": "Tue, 09 Jun 2026 20:00:43 +0000",
    "duration": "43",
    "to": "+12175696753",
    "from": "+15555550000",
    "price": "-0.0085",
    "direction": "outbound-api",
}


@pytest.mark.unit
def test_normalize_bland_data_shape():
    out = normalize_bland_data(BLAND_CALL)
    assert out["id"] == "bl-123"
    assert out["status"] == "ok"
    assert out["cost"] == 0.09
    assert out["start_time"] == datetime(2026, 6, 9, 20, 0, 5, tzinfo=UTC)
    assert out["end_time"] == datetime(2026, 6, 9, 20, 1, 5, tzinfo=UTC)
    # Transcript flattened to role/message pairs.
    transcript = out["input"]["transcript"]
    assert transcript[0] == {"role": "assistant", "message": "Hello, how can I help?"}
    assert transcript[1]["role"] == "user"
    # Common call fields present in span_attributes.
    assert out["span_attributes"]["call.total_turns"] == 2
    assert out["span_attributes"]["call.duration"] == 60
    assert out["span_attributes"]["raw_log"] is BLAND_CALL


@pytest.mark.unit
def test_flatten_provider_call_attributes_bland_returns_flat_span_attributes():
    from tracer.utils.observability_provider import flatten_provider_call_attributes

    attrs = flatten_provider_call_attributes(ProviderChoices.BLAND.value, BLAND_CALL)
    # Flat eval attributes (raw_log + conversation/call.* keys), not a bare
    # raw_log tree — this is what feeds the simulate call-detail Attributes tab.
    assert attrs
    assert attrs.get("raw_log") == BLAND_CALL


@pytest.mark.unit
def test_flatten_provider_call_attributes_unknown_or_vapi_returns_empty():
    from tracer.utils.observability_provider import flatten_provider_call_attributes

    # VAPI is handled by its caller (needs include_call_logs=False); an
    # unrecognized provider key yields {} so callers can fall back to raw_log.
    assert (
        flatten_provider_call_attributes(ProviderChoices.VAPI.value, {"id": "x"}) == {}
    )
    assert flatten_provider_call_attributes("nonsense", {"a": 1}) == {}


@pytest.mark.unit
def test_normalize_bland_call_length_is_minutes():
    out = normalize_bland_data({**BLAND_CALL, "end_at": None, "call_length": 2.5})
    assert out["span_attributes"]["call.duration"] == 150
    # end derived from start + duration
    assert (out["end_time"] - out["start_time"]).total_seconds() == 150


_BLAND_RECORDING_URL = "https://bland-cdn.example.test/call-bl-123-recording.mp3"
_DURABLE_BLAND_URL = (
    "https://fi-customer-data.s3.amazonaws.com/call-recordings/project-1/"
    "bland/bl-123/mono_combined.mp3"
)


@pytest.mark.unit
def test_bland_rehosts_combined_recording_with_provider_and_project_scope():
    log = {**BLAND_CALL, "recording_url": _BLAND_RECORDING_URL}
    with patch(
        "tracer.utils.bland.convert_audio_url_to_s3_sync",
        return_value=(_DURABLE_BLAND_URL, 150),
    ) as mock_convert:
        result = normalize_bland_data(log, project_id="project-1")

    attrs = result["span_attributes"]
    assert attrs["conversation.recording.mono.combined"] == _DURABLE_BLAND_URL
    assert result["rehost_uploads"] == {"mono_combined": 150}
    assert result["rehost_bytes_uploaded"] == 150
    kwargs = mock_convert.call_args.kwargs
    assert kwargs["provider"] == "bland"
    assert kwargs["url_type"] == "mono_combined"
    assert kwargs["artifact_type"] == "mono_combined"
    assert kwargs["project_id"] == "project-1"
    assert kwargs["call_id"] == "bl-123"


@pytest.mark.unit
def test_bland_no_project_or_no_recording_skips_rehost():
    with patch("tracer.utils.bland.convert_audio_url_to_s3_sync") as mock_convert:
        no_project = normalize_bland_data(
            {**BLAND_CALL, "recording_url": _BLAND_RECORDING_URL}
        )
        no_url = normalize_bland_data(
            {**BLAND_CALL, "recording_url": None}, project_id="project-1"
        )

    mock_convert.assert_not_called()
    assert no_project["rehost_uploads"] == {}
    # Without a project_id the raw combined URL is still surfaced (the sim path
    # rehosts separately) but not rehosted here.
    assert (
        no_project["span_attributes"]["conversation.recording.mono.combined"]
        == _BLAND_RECORDING_URL
    )
    assert "conversation.recording.mono.combined" not in no_url["span_attributes"]


@pytest.mark.unit
def test_bland_already_owned_recording_is_not_rehosted():
    log = {**BLAND_CALL, "recording_url": _DURABLE_BLAND_URL}
    with patch("tracer.utils.bland.convert_audio_url_to_s3_sync") as mock_convert:
        result = normalize_bland_data(log, project_id="project-1")

    mock_convert.assert_not_called()
    assert (
        result["span_attributes"]["conversation.recording.mono.combined"]
        == _DURABLE_BLAND_URL
    )
    assert result["rehost_uploads"] == {}


@pytest.mark.unit
def test_bland_prefers_rehosted_combined_over_raw_recording_url():
    # The simulate path rehosts on its own and stores the durable URL under
    # `recording.combined`, leaving Bland's raw `recording_url` beside it. The
    # raw one is not browser-playable, so the flattened attribute must surface
    # the durable copy. Bland itself never returns a `recording` key.
    log = {
        **BLAND_CALL,
        "recording_url": _BLAND_RECORDING_URL,
        "recording": {"combined": _DURABLE_BLAND_URL},
    }
    with patch("tracer.utils.bland.convert_audio_url_to_s3_sync") as mock_convert:
        result = normalize_bland_data(log)

    mock_convert.assert_not_called()
    assert (
        result["span_attributes"]["conversation.recording.mono.combined"]
        == _DURABLE_BLAND_URL
    )


@pytest.mark.unit
def test_bland_rehost_failure_preserves_source_and_does_not_raise():
    log = {**BLAND_CALL, "recording_url": _BLAND_RECORDING_URL}
    with patch(
        "tracer.utils.bland.convert_audio_url_to_s3_sync",
        side_effect=RuntimeError("download failed"),
    ):
        result = normalize_bland_data(log, project_id="project-1")

    # A rehost failure must not drop the span; the source URL is left for retry.
    assert (
        result["span_attributes"]["conversation.recording.mono.combined"]
        == _BLAND_RECORDING_URL
    )
    assert result["rehost_uploads"] == {}


@pytest.mark.unit
def test_normalize_twilio_data_shape():
    out = normalize_twilio_data(TWILIO_CALL)
    assert out["id"] == "CA0123"
    assert out["status"] == "ok"
    assert out["cost"] == 0.0085  # magnitude of the negative charge
    assert out["start_time"] == datetime(2026, 6, 9, 20, 0, 0, tzinfo=UTC)
    assert out["input"] == {}  # Twilio stores no transcript on the Call resource
    assert out["span_attributes"]["call.duration"] == 43
    assert out["metadata"]["direction"] == "outbound-api"


@pytest.mark.unit
@pytest.mark.parametrize("status", ["busy", "failed", "no-answer", "canceled"])
def test_normalize_twilio_failure_statuses(status):
    assert normalize_twilio_data({**TWILIO_CALL, "status": status})["status"] == "error"


def _provider(provider_value, api_key="k", assistant_id="a"):
    agent = SimpleNamespace(api_key=api_key, assistant_id=assistant_id)
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        provider=provider_value,
        agent_definition=agent,
    )


@pytest.mark.unit
def test_get_call_logs_dispatches_bland_and_twilio():
    with patch.object(ObservabilityService, "_fetch_bland_logs", return_value=[1]) as b:
        assert ObservabilityService.get_call_logs(_provider(ProviderChoices.BLAND)) == [
            1
        ]
        b.assert_called_once()
    with patch.object(
        ObservabilityService, "_fetch_twilio_logs", return_value=[2]
    ) as t:
        assert ObservabilityService.get_call_logs(
            _provider(ProviderChoices.TWILIO)
        ) == [2]
        t.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize("provider_value", [ProviderChoices.LIVEKIT])
def test_get_call_logs_no_pull_providers_return_empty(provider_value):
    """No-pull providers must skip gracefully; a raise crash-loops the scheduled fetch."""
    assert ObservabilityService.get_call_logs(_provider(provider_value)) == []


@pytest.mark.unit
def test_twilio_fetch_requires_sid_token_format():
    """api_key must be '<AccountSid>:<AuthToken>'; anything else skips safely."""
    assert (
        ObservabilityService._fetch_twilio_logs(
            _provider(ProviderChoices.TWILIO, api_key="just-a-token")
        )
        == []
    )


def _bland_resp(payload, status_code=200):
    return SimpleNamespace(
        status_code=status_code,
        raise_for_status=lambda: None,
        json=lambda: payload,
    )


@pytest.mark.unit
def test_fetch_bland_logs_keeps_only_agent_pathway_calls():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")
    seen_urls: list[str] = []

    def fake_get(url, **_kw):
        seen_urls.append(url)
        if url.endswith("/calls"):
            return _bland_resp(
                {
                    "calls": [
                        {"call_id": "c1", "pathway_id": "P1"},
                        {"call_id": "c2", "pathway_id": "P2"},
                    ]
                }
            )
        if url.endswith("/c1"):
            return _bland_resp({"call_id": "c1", "pathway_id": "P1"})
        raise AssertionError(f"Unexpected detail request: {url}")

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        logs = ObservabilityService._fetch_bland_logs(provider)

    assert [row["call_id"] for row in logs] == ["c1"]
    assert not any(url.endswith("/c2") for url in seen_urls)


@pytest.mark.unit
def test_fetch_bland_logs_filters_on_detail_pathway_when_listing_omits_it():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")

    def fake_get(url, **_kw):
        if url.endswith("/calls"):
            return _bland_resp({"calls": [{"call_id": "c1"}, {"call_id": "c2"}]})
        if url.endswith("/c1"):
            return _bland_resp({"call_id": "c1", "pathway_id": "P1"})
        if url.endswith("/c2"):
            return _bland_resp({"call_id": "c2", "pathway_id": "P2"})
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        logs = ObservabilityService._fetch_bland_logs(provider)

    assert [row["call_id"] for row in logs] == ["c1"]


@pytest.mark.unit
def test_fetch_bland_logs_detail_failure_keeps_row_only_on_matching_pathway():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")

    def fake_get(url, **_kw):
        if url.endswith("/calls"):
            return _bland_resp(
                {
                    "calls": [
                        {"call_id": "c1", "pathway_id": "P1"},
                        {"call_id": "c2", "pathway_id": "P2"},
                        {"call_id": "c3"},
                    ]
                }
            )
        return _bland_resp({}, status_code=500)

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        logs = ObservabilityService._fetch_bland_logs(provider)

    assert [row["call_id"] for row in logs] == ["c1"]


@pytest.mark.unit
def test_fetch_bland_logs_without_pathway_returns_empty():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="")

    def fail_get(*_args, **_kw):
        raise AssertionError("HTTP call must not happen without a pathway")

    with patch("tracer.services.observability_providers.requests.get", fail_get):
        assert ObservabilityService._fetch_bland_logs(provider) == []


ELEVEN_LABS_RAW = {
    "conversation_id": "el-1",
    "status": "done",
    "agent_id": "agent-x",
    "metadata": {
        "start_time_unix_secs": 1750000000,
        "call_duration_secs": 42,
        "cost": 12,
    },
    "transcript": [{"role": "user", "message": "hi", "time_in_call_secs": 0}],
}


@pytest.mark.unit
def test_process_raw_logs_bland_read_shape():
    """READ-side processor maps a pulled Bland call to the VoiceCallLogs shape."""
    out = ObservabilityService.process_raw_logs(BLAND_CALL, ProviderChoices.BLAND)
    assert out["call_id"] == "bl-123"
    assert out["status"] == "completed"
    assert out["duration_seconds"] == 60  # call_length 1.0 min -> 60s
    assert out["cost_cents"] == pytest.approx(9.0)  # 0.09 * 100
    assert len(out["transcript"]) == 2


@pytest.mark.unit
def test_process_raw_logs_twilio_read_shape():
    out = ObservabilityService.process_raw_logs(TWILIO_CALL, ProviderChoices.TWILIO)
    assert out["call_id"] == "CA0123"
    assert out["duration_seconds"] == 43
    assert out["cost_cents"] == pytest.approx(0.85)  # abs(-0.0085) * 100
    assert out["transcript"] == []


@pytest.mark.unit
def test_process_raw_logs_eleven_labs_normalizes_status_and_utc():
    out = ObservabilityService.process_raw_logs(
        ELEVEN_LABS_RAW, ProviderChoices.ELEVEN_LABS
    )
    assert out["call_id"] == "el-1"
    assert out["status"] == "completed"  # 'done' -> 'completed'
    assert out["duration_seconds"] == 42
    assert out["started_at"].endswith("+00:00")  # UTC, not naive local
    assert len(out["transcript"]) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("provider", "payload", "expected"),
    [
        (ProviderChoices.BLAND, {**BLAND_CALL, "status": "queued"}, "in-progress"),
        (
            ProviderChoices.TWILIO,
            {**TWILIO_CALL, "status": "no-answer"},
            "not-connected",
        ),
        (
            ProviderChoices.ELEVEN_LABS,
            {**ELEVEN_LABS_RAW, "status": "failed"},
            "failed",
        ),
        (
            ProviderChoices.ELEVEN_LABS,
            {**ELEVEN_LABS_RAW, "status": "  ERROR  "},
            "failed",
        ),
    ],
)
def test_process_raw_logs_canonicalizes_provider_status(provider, payload, expected):
    assert (
        ObservabilityService.process_raw_logs(payload, provider)["status"] == expected
    )


@pytest.mark.unit
def test_process_raw_logs_status_always_stays_in_closed_vocabulary():
    transitions = (
        "initiated",
        "processing",
        "scheduled",
        "created",
        "dialing",
        "connecting",
        "future-provider-state",
    )
    for value in transitions:
        payload = {**ELEVEN_LABS_RAW, "status": value}
        assert (
            ObservabilityService.process_raw_logs(payload, ProviderChoices.ELEVEN_LABS)[
                "status"
            ]
            == "in-progress"
        )

    missing_cases = (
        (ProviderChoices.VAPI, {"id": "v-1"}, "in-progress"),
        (
            ProviderChoices.VAPI,
            {"id": "v-1", "status": "future-provider-state"},
            "in-progress",
        ),
        (ProviderChoices.RETELL, {"call_id": "r-1"}, "in-progress"),
        (
            ProviderChoices.RETELL,
            {"call_id": "r-1", "call_status": "future-provider-state"},
            "in-progress",
        ),
        (ProviderChoices.ELEVEN_LABS, {"conversation_id": "e-1"}, None),
        (ProviderChoices.BLAND, {"call_id": "b-1"}, None),
        (ProviderChoices.TWILIO, {"sid": "t-1"}, None),
    )
    for provider, payload, expected in missing_cases:
        assert (
            ObservabilityService.process_raw_logs(payload, provider)["status"]
            == expected
        )

    for provider, payload in (
        (ProviderChoices.BLAND, {**BLAND_CALL, "status": "future-provider-state"}),
        (ProviderChoices.TWILIO, {**TWILIO_CALL, "status": "future-provider-state"}),
    ):
        assert (
            ObservabilityService.process_raw_logs(payload, provider)["status"]
            == "in-progress"
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("provider", "span_attributes", "payload", "expected_status", "expected_type"),
    [
        (
            ProviderChoices.VAPI,
            {"gen_ai.system": ProviderChoices.RETELL},
            {"call_status": "ended", "direction": "inbound"},
            "in-progress",
            "outbound",
        ),
        (
            "openai",
            {"gen_ai.system": ProviderChoices.RETELL},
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
            {"gen_ai.system": "unknown"},
            {"call_status": "ended", "direction": "inbound"},
            "in-progress",
            "outbound",
        ),
    ],
)
def test_process_raw_logs_provider_precedence_ignores_conflicting_payload_shape(
    provider,
    span_attributes,
    payload,
    expected_status,
    expected_type,
):
    """Known provider -> gen_ai.system -> Vapi default, independent of JSON keys."""

    out = ObservabilityService.process_raw_logs(
        payload,
        provider,
        span_attributes=span_attributes,
    )

    assert out["status"] == expected_status
    assert out["call_type"] == expected_type


@pytest.mark.unit
def test_process_raw_logs_empty_synthesizes_from_call_attrs():
    """Collector spans carry no raw_log; derive the call-log shape from call.* attrs."""
    out = ObservabilityService.process_raw_logs(
        {},
        ProviderChoices.BLAND,
        span_attributes={
            "call.status": "error",
            "call.duration": 30,
            "call_type": "inbound",
            "metadata": {"call_execution_id": "exec-1"},
        },
    )
    assert out["status"] == "failed"
    assert out["duration_seconds"] == 30
    assert out["call_id"] == "exec-1"
    assert out["call_type"] == "inbound"
    assert out["cost_cents"] is None
    assert out["started_at"] is None  # the span's own start_time is authoritative


@pytest.mark.unit
@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        ({"call.status": "future-provider-state"}, "in-progress"),
        ({}, "completed"),
    ],
)
def test_process_raw_logs_empty_status_stays_in_closed_vocabulary(attrs, expected):
    out = ObservabilityService.process_raw_logs(
        {}, ProviderChoices.VAPI, span_attributes=attrs
    )
    assert out["status"] == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cost_attrs", "expected"),
    [
        ({"combined_cost": 5.7}, 5.7),
        ({"cost_breakdown.total": 0.05}, 5.0),
        ({"combined_cost": 0}, 0),
    ],
)
def test_process_raw_logs_empty_normalizes_attribute_cost(cost_attrs, expected):
    out = ObservabilityService.process_raw_logs(
        {},
        ProviderChoices.VAPI,
        span_attributes=cost_attrs,
    )
    assert out["cost_cents"] == expected


_ELEVEN_LABS_CALL = {
    "conversation_id": "conv-el-123",
    "status": "done",
    "has_audio": True,
    "metadata": {
        "start_time_unix_secs": 1781035200,
        "call_duration_secs": 42,
        "cost": 0.05,
    },
    "transcript": [
        {"role": "agent", "message": "Hello from ElevenLabs."},
        {"role": "user", "message": "Hi there."},
    ],
}
_ELEVEN_LABS_AUDIO_URL = (
    "https://api.elevenlabs.io/v1/convai/conversations/conv-el-123/audio"
)
_DURABLE_ELEVEN_LABS_URL = (
    "https://fi-customer-data.s3.amazonaws.com/call-recordings/project-1/"
    "eleven_labs/conv-el-123/mono_combined.mp3"
)
_TWILIO_CALL_WITH_SUBRESOURCE = {
    **TWILIO_CALL,
    "account_sid": "AC123",
    "subresource_uris": {
        "recordings": "/2010-04-01/Accounts/AC123/Calls/CA0123/Recordings.json",
    },
}
_TWILIO_RECORDINGS_LIST_URL = (
    "https://api.twilio.com/2010-04-01/Accounts/AC123/Calls/CA0123/Recordings.json"
)
_TWILIO_RECORDING_URL = (
    "https://api.twilio.com/2010-04-01/Accounts/AC123/Recordings/RE123.mp3"
)
_DURABLE_TWILIO_URL = (
    "https://fi-customer-data.s3.amazonaws.com/call-recordings/project-1/"
    "twilio/CA0123/mono_combined.mp3"
)
_TWILIO_CRED = "AC123:test-auth-tok"
_TWILIO_BASIC_AUTH = "Basic " + base64.b64encode(_TWILIO_CRED.encode()).decode("ascii")
_TWILIO_RECORDINGS_RESPONSE = json.dumps(
    {
        "recordings": [
            {
                "sid": "RE999",
                "account_sid": "AC123",
                "status": "in-progress",
                "uri": "/2010-04-01/Accounts/AC123/Recordings/RE999.json",
            },
            {
                "sid": "RE123",
                "account_sid": "AC123",
                "status": "completed",
                "uri": "/2010-04-01/Accounts/AC123/Recordings/RE123.json",
            },
        ]
    }
).encode("utf-8")


@pytest.mark.unit
def test_eleven_labs_rehosts_real_has_audio_payload_with_auth_and_project_scope():
    with patch(
        "tracer.utils.eleven_labs.convert_audio_url_to_s3_sync",
        return_value=(_DURABLE_ELEVEN_LABS_URL, 240),
    ) as mock_convert:
        result = normalize_eleven_labs_data(
            _ELEVEN_LABS_CALL, project_id="project-1", api_key="el-test-key"
        )

    attrs = result["span_attributes"]
    assert attrs["conversation.recording.mono.combined"] == _DURABLE_ELEVEN_LABS_URL
    assert result["rehost_uploads"] == {"mono_combined": 240}
    assert result["rehost_bytes_uploaded"] == 240
    kwargs = mock_convert.call_args.kwargs
    assert kwargs["audio_url"] == _ELEVEN_LABS_AUDIO_URL
    assert kwargs["provider"] == "eleven_labs"
    assert kwargs["api_key"] == "el-test-key"
    assert kwargs["url_type"] == "mono_combined"
    assert kwargs["artifact_type"] == "mono_combined"
    assert kwargs["project_id"] == "project-1"
    assert kwargs["call_id"] == "conv-el-123"


@pytest.mark.unit
def test_eleven_labs_no_project_or_has_audio_false_skips_rehost():
    with patch("tracer.utils.eleven_labs.convert_audio_url_to_s3_sync") as mock_convert:
        no_project = normalize_eleven_labs_data(_ELEVEN_LABS_CALL)
        no_audio = normalize_eleven_labs_data(
            {**_ELEVEN_LABS_CALL, "has_audio": False},
            project_id="project-1",
            api_key="el-test-key",
        )

    mock_convert.assert_not_called()
    assert no_project["rehost_uploads"] == {}
    assert (
        no_project["span_attributes"]["conversation.recording.mono.combined"]
        == _ELEVEN_LABS_AUDIO_URL
    )
    assert "conversation.recording.mono.combined" not in no_audio["span_attributes"]


@pytest.mark.unit
def test_eleven_labs_already_owned_or_combined_recording_is_idempotent():
    owned_log = {**_ELEVEN_LABS_CALL, "recording_url": _DURABLE_ELEVEN_LABS_URL}
    combined_log = {
        **_ELEVEN_LABS_CALL,
        "recording": {"combined": _DURABLE_ELEVEN_LABS_URL},
    }
    with patch("tracer.utils.eleven_labs.convert_audio_url_to_s3_sync") as mock_convert:
        owned_res = normalize_eleven_labs_data(
            owned_log, project_id="project-1", api_key="el-test-key"
        )
        combined_res = normalize_eleven_labs_data(
            combined_log, project_id="project-1", api_key="el-test-key"
        )

    mock_convert.assert_not_called()
    assert (
        owned_res["span_attributes"]["conversation.recording.mono.combined"]
        == _DURABLE_ELEVEN_LABS_URL
    )
    assert (
        combined_res["span_attributes"]["conversation.recording.mono.combined"]
        == _DURABLE_ELEVEN_LABS_URL
    )
    assert owned_res["rehost_uploads"] == {}
    assert combined_res["rehost_uploads"] == {}


@pytest.mark.unit
def test_eleven_labs_rehost_failure_and_unchanged_return_preserve_source():
    with patch(
        "tracer.utils.eleven_labs.convert_audio_url_to_s3_sync",
        return_value=(_ELEVEN_LABS_AUDIO_URL, 0),
    ):
        unchanged = normalize_eleven_labs_data(
            _ELEVEN_LABS_CALL, project_id="project-1", api_key="el-test-key"
        )

    with patch(
        "tracer.utils.eleven_labs.convert_audio_url_to_s3_sync",
        side_effect=RuntimeError("download failed"),
    ):
        raised = normalize_eleven_labs_data(
            _ELEVEN_LABS_CALL, project_id="project-1", api_key="el-test-key"
        )

    for result in (unchanged, raised):
        assert (
            result["span_attributes"]["conversation.recording.mono.combined"]
            == _ELEVEN_LABS_AUDIO_URL
        )
        assert result["rehost_uploads"] == {}
        assert result["rehost_bytes_uploaded"] == 0


@pytest.mark.unit
def test_twilio_rehosts_real_subresource_uris_payload_with_auth():
    list_resp = SsrfResponse(
        200, {}, _TWILIO_RECORDINGS_RESPONSE, _TWILIO_RECORDINGS_LIST_URL
    )
    with (
        patch(
            "tracer.utils.twilio_calls.safe_fetch", return_value=list_resp
        ) as mock_fetch,
        patch(
            "tracer.utils.twilio_calls.convert_audio_url_to_s3_sync",
            return_value=(_DURABLE_TWILIO_URL, 320),
        ) as mock_convert,
    ):
        result = normalize_twilio_data(
            _TWILIO_CALL_WITH_SUBRESOURCE,
            project_id="project-1",
            api_key=_TWILIO_CRED,
        )

    assert mock_fetch.call_args.args[0] == _TWILIO_RECORDINGS_LIST_URL
    fetch_kw = mock_fetch.call_args.kwargs
    assert fetch_kw["headers"] == {"Authorization": _TWILIO_BASIC_AUTH}
    assert fetch_kw["allowed_hosts"] == ("api.twilio.com",)
    assert fetch_kw["follow_redirects"] is False

    attrs = result["span_attributes"]
    assert attrs["conversation.recording.mono.combined"] == _DURABLE_TWILIO_URL
    assert result["rehost_uploads"] == {"mono_combined": 320}
    assert result["rehost_bytes_uploaded"] == 320
    kwargs = mock_convert.call_args.kwargs
    assert kwargs["audio_url"] == _TWILIO_RECORDING_URL
    assert kwargs["provider"] == "twilio"
    assert kwargs["api_key"] == _TWILIO_CRED
    assert kwargs["url_type"] == "mono_combined"
    assert kwargs["artifact_type"] == "mono_combined"
    assert kwargs["project_id"] == "project-1"
    assert kwargs["call_id"] == "CA0123"


@pytest.mark.unit
def test_twilio_falls_back_to_recordings_by_call_sid_and_skips_empty_list():
    expected_url = (
        "https://api.twilio.com/2010-04-01/Accounts/AC123/"
        "Recordings.json?CallSid=CA0123"
    )
    empty_resp = SsrfResponse(200, {}, b'{"recordings": []}', expected_url)
    with (
        patch(
            "tracer.utils.twilio_calls.safe_fetch", return_value=empty_resp
        ) as mock_fetch,
        patch("tracer.utils.twilio_calls.convert_audio_url_to_s3_sync") as mock_convert,
    ):
        result = normalize_twilio_data(
            TWILIO_CALL, project_id="project-1", api_key=_TWILIO_CRED
        )

    assert mock_fetch.call_args.args[0] == expected_url
    mock_convert.assert_not_called()
    assert "conversation.recording.mono.combined" not in result["span_attributes"]
    assert result["rehost_uploads"] == {}


@pytest.mark.unit
def test_twilio_no_project_or_owned_combined_skips_network_and_rehost():
    combined_log = {
        **_TWILIO_CALL_WITH_SUBRESOURCE,
        "recording": {"combined": _DURABLE_TWILIO_URL},
    }
    with (
        patch("tracer.utils.twilio_calls.safe_fetch") as mock_fetch,
        patch("tracer.utils.twilio_calls.convert_audio_url_to_s3_sync") as mock_convert,
    ):
        no_project = normalize_twilio_data(
            _TWILIO_CALL_WITH_SUBRESOURCE, api_key=_TWILIO_CRED
        )
        owned = normalize_twilio_data(
            combined_log, project_id="project-1", api_key=_TWILIO_CRED
        )

    mock_fetch.assert_not_called()
    mock_convert.assert_not_called()
    assert no_project["rehost_uploads"] == {}
    assert "conversation.recording.mono.combined" not in no_project["span_attributes"]
    assert (
        owned["span_attributes"]["conversation.recording.mono.combined"]
        == _DURABLE_TWILIO_URL
    )
    assert owned["rehost_uploads"] == {}


@pytest.mark.unit
def test_twilio_rehost_failure_and_unchanged_return_preserve_source():
    list_resp = SsrfResponse(
        200, {}, _TWILIO_RECORDINGS_RESPONSE, _TWILIO_RECORDINGS_LIST_URL
    )
    with (
        patch("tracer.utils.twilio_calls.safe_fetch", return_value=list_resp),
        patch(
            "tracer.utils.twilio_calls.convert_audio_url_to_s3_sync",
            return_value=(_TWILIO_RECORDING_URL, 0),
        ),
    ):
        unchanged = normalize_twilio_data(
            _TWILIO_CALL_WITH_SUBRESOURCE,
            project_id="project-1",
            api_key=_TWILIO_CRED,
        )

    with (
        patch("tracer.utils.twilio_calls.safe_fetch", return_value=list_resp),
        patch(
            "tracer.utils.twilio_calls.convert_audio_url_to_s3_sync",
            side_effect=RuntimeError("download failed"),
        ),
    ):
        raised = normalize_twilio_data(
            _TWILIO_CALL_WITH_SUBRESOURCE,
            project_id="project-1",
            api_key=_TWILIO_CRED,
        )

    for result in (unchanged, raised):
        assert (
            result["span_attributes"]["conversation.recording.mono.combined"]
            == _TWILIO_RECORDING_URL
        )
        assert result["rehost_uploads"] == {}
        assert result["rehost_bytes_uploaded"] == 0


@pytest.mark.unit
def test_convert_audio_sync_sends_eleven_labs_auth_only_to_provider_host():
    cdn_url = "https://cdn.example.test/signed-audio.mp3"
    other_url = "https://other.example.test/audio.mp3"
    responses = [
        SsrfResponse(302, {"Location": cdn_url}, b"", _ELEVEN_LABS_AUDIO_URL),
        SsrfResponse(200, {}, b"ID3-audio-bytes", cdn_url),
        SsrfResponse(200, {}, b"ID3-audio-bytes", other_url),
    ]
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
        patch.object(async_storage, "_detected_audio_extension", return_value="mp3"),
        patch.object(async_storage, "safe_fetch", side_effect=responses) as mock_fetch,
        patch(
            "tfc.utils.storage.upload_audio_to_s3",
            return_value=_DURABLE_ELEVEN_LABS_URL,
        ),
        patch("tfc.utils.storage_client.storage_endpoint_address", return_value=None),
    ):
        url_ok, size_ok = async_storage.convert_audio_url_to_s3_sync(
            call_id="conv-el-123",
            audio_url=_ELEVEN_LABS_AUDIO_URL,
            url_type="mono_combined",
            provider="eleven_labs",
            api_key="el-test-key",
            artifact_type="mono_combined",
            project_id="project-1",
        )
        async_storage.convert_audio_url_to_s3_sync(
            call_id="conv-el-456",
            audio_url=other_url,
            url_type="mono_combined",
            provider="eleven_labs",
            api_key="el-test-key",
            artifact_type="mono_combined",
            project_id="project-1",
        )

    assert url_ok == _DURABLE_ELEVEN_LABS_URL
    assert size_ok == len(b"ID3-audio-bytes")
    assert mock_fetch.call_count == 3
    # Hop 1 to api.elevenlabs.io sends xi-api-key without auto-redirect.
    assert mock_fetch.call_args_list[0].kwargs["headers"] == {
        "xi-api-key": "el-test-key"
    }
    assert mock_fetch.call_args_list[0].kwargs["follow_redirects"] is False
    # Hop 2 to CDN strips provider credentials.
    assert "headers" not in mock_fetch.call_args_list[1].kwargs
    # Direct fetch to a non-provider host never sends xi-api-key.
    assert "headers" not in mock_fetch.call_args_list[2].kwargs


@pytest.mark.unit
def test_convert_audio_sync_sends_twilio_basic_auth_only_to_provider_host():
    cdn_url = "https://media.twiliocdn.com/signed.mp3"
    other_url = "https://other.example.test/RE123.mp3"
    responses = [
        SsrfResponse(302, {"Location": cdn_url}, b"", _TWILIO_RECORDING_URL),
        SsrfResponse(200, {}, b"ID3-twilio-bytes", cdn_url),
        SsrfResponse(200, {}, b"ID3-twilio-bytes", other_url),
    ]
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
        patch.object(async_storage, "_detected_audio_extension", return_value="mp3"),
        patch.object(async_storage, "safe_fetch", side_effect=responses) as mock_fetch,
        patch("tfc.utils.storage.upload_audio_to_s3", return_value=_DURABLE_TWILIO_URL),
        patch("tfc.utils.storage_client.storage_endpoint_address", return_value=None),
    ):
        url_ok, size_ok = async_storage.convert_audio_url_to_s3_sync(
            call_id="CA0123",
            audio_url=_TWILIO_RECORDING_URL,
            url_type="mono_combined",
            provider="twilio",
            api_key=_TWILIO_CRED,
            artifact_type="mono_combined",
            project_id="project-1",
        )
        async_storage.convert_audio_url_to_s3_sync(
            call_id="CA0456",
            audio_url=other_url,
            url_type="mono_combined",
            provider="twilio",
            api_key=_TWILIO_CRED,
            artifact_type="mono_combined",
            project_id="project-1",
        )

    assert url_ok == _DURABLE_TWILIO_URL
    assert size_ok == len(b"ID3-twilio-bytes")
    assert mock_fetch.call_count == 3
    assert mock_fetch.call_args_list[0].kwargs["headers"] == {
        "Authorization": _TWILIO_BASIC_AUTH
    }
    assert mock_fetch.call_args_list[0].kwargs["follow_redirects"] is False
    assert "headers" not in mock_fetch.call_args_list[1].kwargs
    assert "headers" not in mock_fetch.call_args_list[2].kwargs


@pytest.mark.unit
@pytest.mark.parametrize(
    ("provider_choice", "normalizer_attr", "raw_log", "cred"),
    [
        (
            ProviderChoices.ELEVEN_LABS,
            "normalize_eleven_labs_data",
            _ELEVEN_LABS_CALL,
            "el-test-key",
        ),
        (
            ProviderChoices.TWILIO,
            "normalize_twilio_data",
            _TWILIO_CALL_WITH_SUBRESOURCE,
            _TWILIO_CRED,
        ),
    ],
)
def test_process_and_store_logs_passes_project_id_and_api_key(
    provider_choice, normalizer_attr, raw_log, cred
):
    from tracer.utils import observability_provider as op

    project = SimpleNamespace(id="proj-42", organization_id="org-1")
    agent = SimpleNamespace(api_key=cred, provider=provider_choice)
    provider = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000042",
        provider=provider_choice,
        project=project,
        agent_definition=agent,
    )
    captured: list[dict] = []

    def _spy(log, **kwargs):
        captured.append(kwargs)
        call_id = log.get("conversation_id") or log.get("sid")
        return {"id": call_id, "rehost_uploads": {}}

    with (
        patch.object(op, "_pii_redaction_enabled", return_value=False),
        patch.object(op, "_lookup_simulated_call_executions", return_value={}),
        patch.object(op, "_create_observation_span", return_value=SimpleNamespace()),
        patch.object(op, "_export_provider_call_to_collector", return_value=1),
        patch.object(op, normalizer_attr, side_effect=_spy),
    ):
        outcome = op.process_and_store_logs([raw_log], provider)

    assert outcome.stored == 1
    assert captured == [{"project_id": "proj-42", "api_key": cred}]


@pytest.mark.unit
def test_bland_fetch_follows_pages_until_short_page():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")
    start = datetime(2026, 6, 9, 10, 30, 0, tzinfo=UTC)
    end = datetime(2026, 6, 9, 12, 0, 0, tzinfo=UTC)
    list_calls: list[dict] = []

    def fake_get(url, **kw):
        if url.endswith("/calls"):
            params = kw["params"]
            list_calls.append(dict(params))
            offset = params["from"]
            count = 100 if offset == 0 else 50
            rows = [
                {
                    "call_id": f"c-{offset + i}",
                    "pathway_id": "P1",
                    "created_at": (
                        start + timedelta(seconds=offset + i)
                    ).isoformat(),
                }
                for i in range(count)
            ]
            return _bland_resp({"calls": rows, "total_count": 150})
        call_id = url.rsplit("/", 1)[-1]
        idx = int(call_id.split("-")[1])
        return _bland_resp(
            {
                "call_id": call_id,
                "pathway_id": "P1",
                "created_at": (start + timedelta(seconds=idx)).isoformat(),
            }
        )

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        logs = ObservabilityService._fetch_bland_logs(provider, start, end)

    assert len(logs) == 150
    assert len(list_calls) == 2
    assert list_calls[0]["from"] == 0
    assert list_calls[0]["to"] == 100
    assert list_calls[0]["ascending"] is True
    assert list_calls[0]["start_date"] == start.isoformat()
    assert list_calls[1]["from"] == 100
    assert list_calls[1]["to"] == 200
    assert list_calls[1]["ascending"] is True


@pytest.mark.unit
def test_bland_fetch_raises_truncated_at_page_cap():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")
    base = datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC)

    def fake_get(url, **kw):
        if url.endswith("/calls"):
            offset = kw["params"]["from"]
            rows = [
                {
                    "call_id": f"c-{offset + i}",
                    "pathway_id": "P1",
                    "created_at": (base + timedelta(seconds=offset + i)).isoformat(),
                }
                for i in range(100)
            ]
            return _bland_resp({"calls": rows, "total_count": 2500})
        call_id = url.rsplit("/", 1)[-1]
        idx = int(call_id.split("-")[1])
        return _bland_resp(
            {
                "call_id": call_id,
                "pathway_id": "P1",
                "created_at": (base + timedelta(seconds=idx)).isoformat(),
            }
        )

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        with pytest.raises(ProviderFetchTruncated) as exc_info:
            ObservabilityService._fetch_bland_logs(provider, base, base)

    assert len(exc_info.value.logs) == 1000
    assert exc_info.value.resume_at == base + timedelta(seconds=998)
    assert exc_info.value.reason == "page_cap"


@pytest.mark.unit
def test_bland_fetch_out_of_order_rows_do_not_move_resume_point():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")
    base = datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC)

    def fake_get(url, **kw):
        if url.endswith("/calls"):
            offset = kw["params"]["from"]
            rows = [
                {
                    "call_id": f"c-{offset + i}",
                    "pathway_id": "P1",
                    "created_at": (
                        base + timedelta(seconds=5000 - (offset + i))
                    ).isoformat(),
                }
                for i in range(100)
            ]
            return _bland_resp({"calls": rows, "total_count": 2500})
        call_id = url.rsplit("/", 1)[-1]
        idx = int(call_id.split("-")[1])
        return _bland_resp(
            {
                "call_id": call_id,
                "pathway_id": "P1",
                "created_at": (base + timedelta(seconds=5000 - idx)).isoformat(),
            }
        )

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        with pytest.raises(ProviderFetchTruncated) as exc_info:
            ObservabilityService._fetch_bland_logs(provider, base, base)

    assert len(exc_info.value.logs) == 1000
    assert exc_info.value.resume_at is None


@pytest.mark.unit
def test_bland_fetch_stops_at_deadline():
    provider = _provider(ProviderChoices.BLAND, api_key="k", assistant_id="P1")
    base = datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC)
    deadline = base + timedelta(seconds=5)
    detail_fetches = 0

    def fake_now():
        if detail_fetches >= 2:
            return deadline
        return base

    def fake_get(url, **kw):
        nonlocal detail_fetches
        if url.endswith("/calls"):
            rows = [
                {
                    "call_id": f"c-{i}",
                    "pathway_id": "P1",
                    "created_at": (base + timedelta(seconds=10 * i)).isoformat(),
                }
                for i in range(5)
            ]
            return _bland_resp({"calls": rows, "total_count": 5})
        detail_fetches += 1
        call_id = url.rsplit("/", 1)[-1]
        idx = int(call_id.split("-")[1])
        return _bland_resp(
            {
                "call_id": call_id,
                "pathway_id": "P1",
                "created_at": (base + timedelta(seconds=10 * idx)).isoformat(),
            }
        )

    with (
        patch("tracer.services.observability_providers.requests.get", fake_get),
        patch(
            "tracer.services.observability_providers.timezone.now",
            side_effect=fake_now,
        ),
    ):
        with pytest.raises(ProviderFetchTruncated) as exc_info:
            ObservabilityService._fetch_bland_logs(
                provider, base, base, deadline=deadline
            )

    assert detail_fetches == 2
    assert len(exc_info.value.logs) == 2
    assert exc_info.value.reason == "deadline"
    assert exc_info.value.resume_at == base + timedelta(seconds=9)


@pytest.mark.unit
def test_twilio_fetch_follows_next_page_uri():
    provider = _provider(ProviderChoices.TWILIO, api_key="AC1:tok", assistant_id="a")
    seen: list[tuple[str, dict]] = []

    def fake_get(url, **kw):
        seen.append((url, kw))
        if len(seen) == 1:
            return _bland_resp(
                {
                    "calls": [{"sid": "CA1"}],
                    "next_page_uri": (
                        "/2010-04-01/Accounts/AC1/Calls.json?Page=1&PageToken=PA1"
                    ),
                }
            )
        return _bland_resp({"calls": [{"sid": "CA2"}], "next_page_uri": None})

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        calls = ObservabilityService._fetch_twilio_logs(provider)

    assert [c["sid"] for c in calls] == ["CA1", "CA2"]
    assert len(seen) == 2
    assert seen[0][1]["params"]["PageSize"] == 1000
    assert seen[1][0] == (
        "https://api.twilio.com/2010-04-01/Accounts/AC1/Calls.json"
        "?Page=1&PageToken=PA1"
    )
    assert seen[1][1]["auth"] == ("AC1", "tok")
    assert "params" not in seen[1][1]


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_uri",
    [
        "@other.example/x",
        "//other.example/x",
        "/\\other.example/x",
        "/2010-04-01/Accounts/AC1/Calls.json\r\nX-Test: 1",
    ],
)
def test_twilio_fetch_rejects_foreign_next_page_uri(bad_uri):
    provider = _provider(ProviderChoices.TWILIO, api_key="AC1:tok", assistant_id="a")
    calls_made = 0

    def fake_get(url, **kw):
        nonlocal calls_made
        calls_made += 1
        return _bland_resp({"calls": [{"sid": "CA1"}], "next_page_uri": bad_uri})

    with patch("tracer.services.observability_providers.requests.get", fake_get):
        with pytest.raises(ProviderFetchTruncated) as exc_info:
            ObservabilityService._fetch_twilio_logs(provider)

    assert calls_made == 1
    assert exc_info.value.logs == [{"sid": "CA1"}]
    assert exc_info.value.resume_at is None
