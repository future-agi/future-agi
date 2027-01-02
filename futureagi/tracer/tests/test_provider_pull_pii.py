"""PII redaction of calls pulled from voice providers, before their export.

Each case runs the real normaliser and the real export of one provider call and
captures the dict handed to the collector. The scrubber runs for real over
stand-in engines: they recognise only the values listed in ``_TRAPS``, so a
test can tell which value the scrubber saw and which one a restore put back.
"""

import copy
import json
import traceback
import uuid
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from structlog.testing import capture_logs

from tracer.utils import observability_provider as op
from tracer.utils import pii_scrubber
from tracer.utils.otel import CallAttributes, ConversationAttributes
from tracer.utils.retell import PROVIDER_LOG_ISSUE_MESSAGES

pytestmark = pytest.mark.unit

EMAIL = "jane.roe@example.com"
# Planted in ids, URLs and other values a reader needs as they are. The stand-in
# engines rewrite it, so only a restore keeps it.
MARKER = "zq7marker"
# Never recognised by the stand-in engines: only the hard mask removes them.
CALLER = "+14155550123"
AGENT_LINE = "+14155550188"
# The tenant's own Vapi line, which replay writes to the agent definition.
TENANT_LINE = "+14155550199"
SIMULATOR = "+15550009999"
VAPI_CREATED = "2026-01-01T10:00:00.000Z"
BLAND_CREATED = "2026-01-01T10:00:00Z"
TWILIO_START = "Thu, 01 Jan 2026 10:00:00 +0000"
TWILIO_PRICE = "-0.0085"
VAPI_RECORDING = f"https://storage.example/{MARKER}/mono.wav"

_TRAPS = {
    EMAIL: "<EMAIL_ADDRESS>",
    MARKER: "<CRYPTO>",
    TENANT_LINE: "<PHONE_NUMBER>",
    SIMULATOR: "<PHONE_NUMBER>",
    VAPI_CREATED: "<CRYPTO>",
    BLAND_CREATED: "<CRYPTO>",
    TWILIO_START: "<CRYPTO>",
    TWILIO_PRICE: "<CRYPTO>",
}

PROJECT_ID = uuid.UUID("5ca1ab1e-0000-4000-8000-0000000000a1")
ORGANIZATION_ID = uuid.UUID("5ca1ab1e-0000-4000-8000-0000000000a2")
PROVIDER_ID = uuid.UUID("5ca1ab1e-0000-4000-8000-0000000000a3")
PROJECT_NAME = "voice-pii"

PROVIDERS = ("vapi", "retell", "eleven_labs", "bland", "twilio")
PHONE_PROVIDERS = ("vapi", "retell", "bland", "twilio")


# ---------------------------------------------------------------------------
# Provider calls
# ---------------------------------------------------------------------------


def _vapi_call(customer_number: str = CALLER) -> dict:
    return {
        "id": f"call-{MARKER}",
        "assistantId": f"asst-{MARKER}",
        "assistant": {
            "id": f"asst-{MARKER}",
            "model": {
                "model": f"model-{MARKER}",
                "messages": [{"role": "system", "content": f"Escalate to {EMAIL}"}],
            },
        },
        "phoneNumberId": f"pn-{MARKER}",
        "customerId": f"cust-{MARKER}",
        "phoneNumber": {"id": f"pn-{MARKER}", "number": TENANT_LINE},
        "customer": {"number": customer_number, "email": EMAIL},
        "type": "inboundPhoneCall",
        "status": "ended",
        "endedReason": "customer-ended-call",
        "createdAt": VAPI_CREATED,
        "startedAt": "2026-01-01T10:00:01.000Z",
        "endedAt": "2026-01-01T10:01:00.000Z",
        "cost": 0.12,
        "costBreakdown": {"total": 0.12, "llm": 0.05},
        "metadata": {"note": f"VIP {EMAIL}"},
        "messages": [
            {"role": "system", "message": "You help.", "time": 1767261600000},
            {
                "role": "bot",
                "message": "Hello, how can I help?",
                "time": 1767261601000,
                "secondsFromStart": 1,
                "duration": 1000,
            },
            {
                "role": "user",
                "message": f"Write to me at {EMAIL}",
                "time": 1767261603000,
                "secondsFromStart": 3,
                "duration": 2000,
            },
        ],
        "artifact": {
            "recordingUrl": VAPI_RECORDING,
            "recording": {"mono": {"combinedUrl": VAPI_RECORDING}},
        },
    }


def _retell_words() -> list[dict]:
    return [
        {"word": "Reach", "start": 1.0, "end": 1.2},
        {"word": "jane", "start": 1.3, "end": 1.5},
        {"word": "dot", "start": 1.5, "end": 1.6},
        {"word": "roe", "start": 1.6, "end": 1.9},
    ]


def _retell_call(from_number: str = CALLER) -> dict:
    return {
        "call_id": f"call-{MARKER}",
        "agent_id": f"agent-{MARKER}",
        "agent_version": 3,
        "call_status": "ended",
        "direction": "inbound",
        "disconnection_reason": "user_hangup",
        "start_timestamp": 1767261600000,
        "end_timestamp": 1767261660000,
        "duration_ms": 60000,
        "from_number": from_number,
        "to_number": AGENT_LINE,
        "recording_url": f"https://retell.example/{MARKER}.wav",
        "public_log_url": "https://retell.example/log.txt",
        "call_cost": {
            "combined_cost": 12.5,
            "product_costs": [{"product": "tts", "unit_price": 1, "cost": 2}],
        },
        "metadata": {
            "customer_email": EMAIL,
            "callback_url": f"https://crm.example/?who={EMAIL}",
        },
        "retell_llm_dynamic_variables": {"email": EMAIL},
        "transcript_with_tool_calls": [
            {
                "role": "agent",
                "content": "How can I help?",
                "words": [
                    {"word": "How", "start": 0.1, "end": 0.3},
                    {"word": "can", "start": 0.3, "end": 0.5},
                ],
            },
            {
                "role": "user",
                "content": f"Reach me at {EMAIL}",
                "words": _retell_words(),
            },
            {
                "role": "tool_call_invocation",
                "tool_call_id": "tool-1",
                "name": "book_callback",
                "arguments": json.dumps({"email": EMAIL}),
            },
        ],
    }


_RETELL_PROVIDER_LOG = (
    "2026-01-01 10:00:00.000 call info: call started\n"
    f"2026-01-01 10:00:05.120 call error: transfer to {EMAIL} failed\n"
).encode()


def _eleven_labs_call() -> dict:
    return {
        "conversation_id": f"conv-{MARKER}",
        "agent_id": f"agent-{MARKER}",
        "status": "done",
        "metadata": {
            "start_time_unix_secs": 1767261600,
            "call_duration_secs": 60,
            "cost": 300,
            "note": EMAIL,
        },
        "transcript": [
            {"role": "agent", "message": "Hi there", "time_in_call_secs": 0},
            {"role": "user", "message": f"Mail {EMAIL}", "time_in_call_secs": 2},
        ],
    }


def _bland_call() -> dict:
    return {
        "call_id": f"call-{MARKER}",
        "status": "completed",
        "created_at": BLAND_CREATED,
        "started_at": BLAND_CREATED,
        "call_length": 1.0,
        "price": 0.09,
        "to": CALLER,
        "from": AGENT_LINE,
        "recording_url": f"https://bland.example/{MARKER}.mp3",
        "summary": f"Caller left {EMAIL}",
        "transcripts": [
            {"user": "assistant", "text": "Hi there"},
            {"user": "user", "text": f"Mail {EMAIL}"},
        ],
    }


def _twilio_call(sid: str = f"CA{MARKER}") -> dict:
    return {
        "sid": sid,
        "status": "completed",
        "direction": "inbound",
        "to": CALLER,
        "from": AGENT_LINE,
        "caller_name": EMAIL,
        "start_time": TWILIO_START,
        "end_time": "Thu, 01 Jan 2026 10:01:00 +0000",
        "date_created": TWILIO_START,
        "duration": "60",
        "price": TWILIO_PRICE,
        "price_unit": "USD",
    }


_CALLS = {
    "vapi": _vapi_call,
    "retell": _retell_call,
    "eleven_labs": _eleven_labs_call,
    "bland": _bland_call,
    "twilio": _twilio_call,
}


# ---------------------------------------------------------------------------
# Seams
# ---------------------------------------------------------------------------


class _SequentialUuid:
    """Stands in for ``uuid`` where transcript entries get ids, so two runs
    export the same transcript."""

    def __init__(self) -> None:
        self._issued = 0

    def uuid4(self) -> uuid.UUID:
        self._issued += 1
        return uuid.UUID(int=self._issued)

    def __getattr__(self, name: str) -> Any:
        return getattr(uuid, name)


@pytest.fixture(autouse=True)
def _reset_engines():
    """Reset module-level singletons between tests."""
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _engines(monkeypatch, *, analyze=None) -> None:
    """Ready stand-in engines that recognise exactly the values in ``_TRAPS``."""

    def find(*, text, **_kwargs):
        return [object()] if any(trap in text for trap in _TRAPS) else []

    def anonymize(*, text, **_kwargs):
        for trap, token in _TRAPS.items():
            text = text.replace(trap, token)
        return SimpleNamespace(text=text)

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=analyze or find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})


@pytest.fixture(autouse=True)
def _provider_seams(monkeypatch):
    """No network, storage or database: recordings stay where they are, the
    Retell provider log is canned and Vapi call logs are absent by default."""
    import tracer.utils.bland as bland
    import tracer.utils.retell as retell
    import tracer.utils.vapi as vapi
    from tracer.utils.vapi_recording import VapiRecordingService

    def _leave_url(**kwargs):
        return kwargs["audio_url"], 0

    def _provider_log(*_args, **_kwargs):
        return SimpleNamespace(
            content=_RETELL_PROVIDER_LOG, raise_for_status=lambda: None
        )

    for module in (vapi, retell, bland):
        monkeypatch.setattr(module, "convert_audio_url_to_s3_sync", _leave_url)
    monkeypatch.setattr(retell, "safe_fetch", _provider_log)
    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: None),
    )
    monkeypatch.setattr(op, "SIMULATOR_PHONE_NUMBERS", (SIMULATOR,))


def _project(metadata: dict | None = None):
    # An unsaved model instance: the span build assigns it to foreign keys.
    from tracer.models.project import Project

    return Project(
        id=PROJECT_ID,
        name=PROJECT_NAME,
        trace_type="observe",
        organization_id=ORGANIZATION_ID,
        workspace_id=None,
        metadata=metadata,
    )


def _run(
    monkeypatch,
    provider_key: str,
    calls: list[dict],
    *,
    lookup: bool | None = None,
    metadata: dict | None = None,
):
    """Store *calls* through the real path; returns the outcome and the span
    dicts handed to the collector. ``lookup`` is what the shared PII lookup
    answers; ``None`` leaves it to the caller's own patch."""
    import tracer.services.collector_ingest as collector_ingest
    import tracer.services.observability_providers as providers

    emitted: list[dict] = []

    def _emit(spans, **_kwargs):
        emitted.extend(copy.deepcopy(spans))
        return len(spans)

    monkeypatch.setattr(collector_ingest, "emit_spans_to_collector", _emit)
    monkeypatch.setattr(providers, "uuid", _SequentialUuid())
    if lookup is not None:
        monkeypatch.setattr(
            op,
            "get_pii_settings_for_projects",
            lambda pairs, _org, _workspace: {name: lookup for name, _type in pairs},
        )
    provider = SimpleNamespace(
        id=PROVIDER_ID, provider=provider_key, project=_project(metadata)
    )
    outcome = op.process_and_store_logs(
        copy.deepcopy(calls), provider, api_key="test-key"
    )
    return outcome, emitted


def _only_span(outcome, emitted) -> dict:
    # Normalise, span build and export all swallow errors; an empty export
    # would pass every "absent" check below.
    assert outcome == op.StoreOutcome(stored=1, malformed=0, export_failed=0)
    assert len(emitted) == 1
    return emitted[0]


def _raw_log(span: dict) -> dict:
    return json.loads(span["attributes"]["raw_log"])


# ---------------------------------------------------------------------------
# Redaction on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_key", PROVIDERS)
def test_no_planted_value_reaches_the_export(monkeypatch, provider_key):
    _engines(monkeypatch)
    call = _CALLS[provider_key]()

    span = _only_span(*_run(monkeypatch, provider_key, [call], lookup=True))

    payload = json.dumps(span, default=str)
    assert EMAIL not in payload
    assert "<EMAIL_ADDRESS>" in payload


@pytest.mark.parametrize("provider_key", PROVIDERS)
def test_redaction_off_exports_what_it_exported_before(monkeypatch, provider_key):
    call = _CALLS[provider_key]()
    real_gate = op._pii_redaction_enabled
    # The gate bypassed: what the export got before redaction existed.
    monkeypatch.setattr(op, "_pii_redaction_enabled", lambda _project: False)
    before = _only_span(*_run(monkeypatch, provider_key, [call]))
    monkeypatch.setattr(op, "_pii_redaction_enabled", real_gate)

    ensure_engines = mock.Mock(return_value=True)
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", ensure_engines)
    scrub = mock.Mock()
    monkeypatch.setattr(op, "_scrub_pulled_call", scrub)
    off = _only_span(*_run(monkeypatch, provider_key, [call], lookup=False))

    assert off == before
    assert EMAIL in json.dumps(off, default=str)
    ensure_engines.assert_not_called()
    scrub.assert_not_called()


@pytest.mark.parametrize("provider_key", PHONE_PROVIDERS)
def test_caller_numbers_are_masked(monkeypatch, provider_key):
    _engines(monkeypatch)

    span = _only_span(
        *_run(monkeypatch, provider_key, [_CALLS[provider_key]()], lookup=True)
    )

    payload = json.dumps(span, default=str)
    assert CALLER not in payload
    assert AGENT_LINE not in payload
    participant = span["attributes"][CallAttributes.PARTICIPANT_PHONE_NUMBER]
    assert participant == "<PHONE_NUMBER>"
    raw = _raw_log(span)
    for path in op._RAW_LOG_PHONE_PATHS[provider_key]:
        assert op._path_value(raw, path) == "<PHONE_NUMBER>"


@pytest.mark.parametrize(
    "provider_key, call, path",
    [
        ("vapi", _vapi_call(customer_number=SIMULATOR), ("customer", "number")),
        ("retell", _retell_call(from_number=SIMULATOR), ("from_number",)),
    ],
)
def test_a_simulator_number_is_kept(monkeypatch, provider_key, call, path):
    _engines(monkeypatch)
    # The stand-in engines would replace it, so only the redaction keeps it.
    assert pii_scrubber.scrub_pii_in_string(SIMULATOR, strict=True) != SIMULATOR

    span = _only_span(*_run(monkeypatch, provider_key, [call], lookup=True))

    assert op._path_value(_raw_log(span), path) == SIMULATOR
    assert span["attributes"][CallAttributes.PARTICIPANT_PHONE_NUMBER] == SIMULATOR


@pytest.mark.parametrize("provider_key", PROVIDERS)
def test_structural_raw_log_values_are_unchanged(monkeypatch, provider_key):
    _engines(monkeypatch)
    for trap in (MARKER, VAPI_CREATED, TWILIO_PRICE, TENANT_LINE):
        # Each would be replaced if the scrub saw it, so only a restore keeps it.
        assert trap not in pii_scrubber.scrub_pii_in_string(trap, strict=True)
    call = _CALLS[provider_key]()

    on = _only_span(*_run(monkeypatch, provider_key, [call], lookup=True))
    off = _only_span(*_run(monkeypatch, provider_key, [call], lookup=False))

    raw = _raw_log(on)
    checked = 0
    for path in op._RAW_LOG_KEEP[provider_key]:
        original = op._path_value(call, path)
        if original is op._MISSING:
            continue
        assert op._path_value(raw, path) == original, path
        checked += 1
    assert checked >= 5
    assert MARKER in json.dumps(raw)
    assert (on["trace_id"], on["span_id"]) == (off["trace_id"], off["span_id"])
    # The readers of the scrubbed payload still work: the export carries the
    # same attributes, and the transcript built from raw_log the same turns.
    assert set(on["attributes"]) == set(off["attributes"])
    assert _turns(on) == _turns(off)


def _turns(span: dict) -> list[tuple]:
    transcript = span["attributes"].get("fi.conversation.transcript") or []
    return [
        (turn.get("role"), turn.get("time"), turn.get("duration"))
        for turn in transcript
    ]


def test_vapi_replay_and_filter_paths_survive(monkeypatch):
    _engines(monkeypatch)

    raw = _raw_log(_only_span(*_run(monkeypatch, "vapi", [_vapi_call()], lookup=True)))

    assert raw["id"] == f"call-{MARKER}"
    assert raw["assistantId"] == f"asst-{MARKER}"
    assert raw["assistant"]["id"] == f"asst-{MARKER}"
    assert raw["assistant"]["model"]["model"] == f"model-{MARKER}"
    assert raw["phoneNumber"] == {"id": f"pn-{MARKER}", "number": TENANT_LINE}
    assert raw["createdAt"] == VAPI_CREATED
    assert raw["artifact"]["recording"]["mono"]["combinedUrl"] == VAPI_RECORDING
    # Content around them is still redacted.
    [system] = raw["assistant"]["model"]["messages"]
    assert system["content"] == "Escalate to <EMAIL_ADDRESS>"


def _plant(call: dict, path: tuple[str, ...], value: object) -> None:
    node = call
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value


# Customer-defined data, under a key named like a URL the readers use; only its
# path tells it apart from that URL.
@pytest.mark.parametrize(
    "provider_key, path",
    [
        ("vapi", ("assistantOverrides", "variableValues", "recordingUrl")),
        ("vapi", ("metadata", "recordingUrl")),
        ("retell", ("retell_llm_dynamic_variables", "recording_url")),
        ("retell", ("metadata", "callback_url")),
        (
            "eleven_labs",
            ("conversation_initiation_client_data", "dynamic_variables", "crm_url"),
        ),
        ("bland", ("request_data", "recording_url")),
        ("twilio", ("subresource_uris", "recordings_url")),
    ],
)
def test_a_url_in_customer_data_is_redacted(monkeypatch, provider_key, path):
    _engines(monkeypatch)
    call = _CALLS[provider_key]()
    _plant(call, path, f"https://crm.example/profile?email={EMAIL}")

    span = _only_span(*_run(monkeypatch, provider_key, [call], lookup=True))

    redacted = "https://crm.example/profile?email=<EMAIL_ADDRESS>"
    assert op._path_value(_raw_log(span), path) == redacted
    assert EMAIL not in span["attributes"]["raw_log"]


def test_only_the_read_fields_of_the_tenant_line_are_kept(monkeypatch):
    _engines(monkeypatch)
    call = _vapi_call()
    _plant(call, ("phoneNumber", "fallbackDestination", "description"), EMAIL)

    span = _only_span(*_run(monkeypatch, "vapi", [call], lookup=True))

    phone = _raw_log(span)["phoneNumber"]
    assert phone["number"] == TENANT_LINE
    assert phone["fallbackDestination"]["description"] == "<EMAIL_ADDRESS>"
    assert EMAIL not in span["attributes"]["raw_log"]


# Where the readers take a provider's recording URLs from.
_READER_URL_PATHS = {
    "vapi": [
        ("artifact", "recording", "mono", "combinedUrl"),
        ("recordingUrl",),
        ("artifact", "recording", "stereoUrl"),
        ("artifact", "stereoRecordingUrl"),
        ("stereoRecordingUrl",),
    ],
    "retell": [("recording_url",), ("recording_multi_channel_url",)],
    "bland": [("recording_url",)],
}


@pytest.mark.parametrize("provider_key", sorted(_READER_URL_PATHS))
def test_the_urls_the_readers_use_are_unchanged(monkeypatch, provider_key):
    _engines(monkeypatch)
    call = _CALLS[provider_key]()
    expected: dict[tuple[str, ...], str] = {}
    for index, path in enumerate(_READER_URL_PATHS[provider_key]):
        # The marker would be replaced if the scrub saw it: only a restore
        # keeps it.
        url = f"https://media.example/{MARKER}/{index}.wav"
        _plant(call, path, url)
        expected[path] = url

    raw = _raw_log(_only_span(*_run(monkeypatch, provider_key, [call], lookup=True)))

    for path, url in expected.items():
        assert op._path_value(raw, path) == url, path


def test_twilio_price_and_times_survive(monkeypatch):
    _engines(monkeypatch)

    raw = _raw_log(
        _only_span(*_run(monkeypatch, "twilio", [_twilio_call()], lookup=True))
    )

    assert raw["price"] == TWILIO_PRICE
    assert raw["start_time"] == TWILIO_START
    assert raw["date_created"] == TWILIO_START
    assert raw["caller_name"] == "<EMAIL_ADDRESS>"


def test_retell_word_text_is_blanked_and_timings_kept(monkeypatch):
    _engines(monkeypatch)

    raw = _raw_log(
        _only_span(*_run(monkeypatch, "retell", [_retell_call()], lookup=True))
    )

    words = raw["transcript_with_tool_calls"][1]["words"]
    assert words == [
        {"word": "", "start": word["start"], "end": word["end"]}
        for word in _retell_words()
    ]
    assert all(
        word["word"] == ""
        for entry in raw["transcript_with_tool_calls"]
        for word in entry.get("words") or []
    )


def test_retell_keypad_digits_are_masked_and_times_kept(monkeypatch):
    from tracer.services.conversation_evidence import _retell_dossier

    _engines(monkeypatch)
    card = "4111111111111111"
    # One keypad press per entry, as Retell reports them: no single entry
    # holds more than one digit of the card number.
    presses = [
        {"role": "dtmf", "digit": digit, "time_sec": 10 + index / 2}
        for index, digit in enumerate(card)
    ]
    call = _retell_call()
    call["transcript_with_tool_calls"].extend(presses)

    span = _only_span(*_run(monkeypatch, "retell", [call], lookup=True))

    raw = _raw_log(span)
    stored = [
        entry
        for entry in raw["transcript_with_tool_calls"]
        if entry.get("role") == "dtmf"
    ]
    assert stored == [{**press, "digit": "<DTMF>"} for press in presses]
    dossier = _retell_dossier(raw)
    assert dossier is not None
    turns = [turn for turn in dossier["turns"] if turn["role"] == "dtmf"]
    assert [(turn["at"], turn["digit"]) for turn in turns] == [
        (press["time_sec"], "<DTMF>") for press in presses
    ]
    for digits in (
        "".join(str(entry["digit"]) for entry in stored),
        "".join(str(turn["digit"]) for turn in turns),
    ):
        assert card not in digits
    assert card not in json.dumps(span, default=str)


def test_the_provider_payload_itself_is_not_changed(monkeypatch):
    _engines(monkeypatch)
    # The normalisers keep the polled call object itself as raw_log.
    call = _retell_call()
    before = copy.deepcopy(call)

    op._scrub_raw_log(call, "retell")

    assert call == before


def test_vapi_call_log_body_is_cut_again_from_its_scrubbed_payload(monkeypatch):
    from tracer.utils.vapi_recording import VapiRecordingService

    _engines(monkeypatch)
    # The provider's cut at 1024 splits the address; only part of it is kept.
    payload_body = "x" * 1010 + EMAIL + " tail"
    fragment = EMAIL[:14]
    entry = VapiRecordingService._normalise_call_log_entry(
        {"body": payload_body, "time": 1767261600000, "attributes": {"k": "v"}}
    )
    assert entry["body"].endswith(fragment)
    assert EMAIL not in entry["body"]
    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: [copy.deepcopy(entry)]),
    )

    span = _only_span(*_run(monkeypatch, "vapi", [_vapi_call()], lookup=True))

    [logged] = span["attributes"]["call_logs"]
    expected = ("x" * 1010 + "<EMAIL_ADDRESS>" + " tail")[:1024]
    assert logged["body"] == expected
    assert fragment not in json.dumps(span, default=str)


def test_vapi_keypad_entry_messages_are_masked(monkeypatch):
    _engines(monkeypatch)
    call = _vapi_call()
    # Typed in two groups, so Vapi adds two keypad entry messages.
    for i, keys in enumerate(("975319", "864208 113355")):
        call["messages"].append(
            {
                "role": "user",
                "message": f"User's Keypad Entry: {keys}",
                "time": 1767261610000 + i * 5000,
                "secondsFromStart": 10 + i * 5,
                "duration": 500,
            }
        )

    span = _only_span(*_run(monkeypatch, "vapi", [call], lookup=True))

    exported = json.dumps(span, default=str)
    assert "975319" not in exported
    assert "864208" not in exported
    assert "113355" not in exported  # the keys after a space are masked too
    assert "Keypad Entry: <DTMF>" in exported


def test_vapi_keypad_events_in_the_call_log_are_masked_whole(monkeypatch):
    from tracer.utils.vapi_recording import VapiRecordingService

    _engines(monkeypatch)
    card = "4111111111111111"
    keypad = [
        VapiRecordingService._normalise_call_log_entry(
            {
                "body": f"call.dtmfReceived {digit}",
                "time": 1767261600000 + i,
                "level": 30,
                "attributes": {"category": "call", "event": "dtmf", "digit": digit},
            }
        )
        for i, digit in enumerate(card)
    ]
    other = VapiRecordingService._normalise_call_log_entry(
        {"body": "assistant started", "time": 1767261599000, "level": 30}
    )
    entries = [other, *keypad]
    monkeypatch.setattr(
        VapiRecordingService,
        "fetch_and_parse_call_logs",
        classmethod(lambda cls, **_kwargs: copy.deepcopy(entries)),
    )

    span = _only_span(*_run(monkeypatch, "vapi", [_vapi_call()], lookup=True))

    first, *logged = span["attributes"]["call_logs"]
    assert first["body"] == "assistant started"
    assert len(logged) == len(card)
    for sent, kept in zip(keypad, logged, strict=True):
        assert kept["body"] == "<DTMF>"
        assert kept["attributes"] == {}
        assert kept["payload"] == {
            "level": 30,
            "time": sent["payload"]["time"],
            "body": "<DTMF>",
        }
        assert kept["logged_at"] == sent["logged_at"]
        assert kept["category"] == sent["category"]


# The 200-character cut of a provider-log message splits the address.
_LONG_ISSUE = "x" * 190 + f"{EMAIL} failed"
_SPLIT_ISSUE_FRAGMENT = EMAIL[:10]


def _long_issue_log(monkeypatch):
    import tracer.utils.retell as retell

    log = (
        "2026-01-01 10:00:00.000 call info: call started\n"
        f"2026-01-01 10:00:05.120 call error: {_LONG_ISSUE}\n"
    ).encode()
    monkeypatch.setattr(
        retell,
        "safe_fetch",
        lambda *_a, **_k: SimpleNamespace(content=log, raise_for_status=lambda: None),
    )
    [issue] = retell.provider_log_issues(log.decode())
    assert issue["message"] == _LONG_ISSUE[:200]
    assert issue["message"].endswith(_SPLIT_ISSUE_FRAGMENT)


def _issues(span: dict) -> list[dict]:
    return json.loads(span["attributes"][ConversationAttributes.PROVIDER_LOG_ISSUES])


def test_retell_issue_message_is_cut_again_from_its_scrubbed_message(monkeypatch):
    _engines(monkeypatch)
    _long_issue_log(monkeypatch)
    # The fragment alone is not recognised.
    assert (
        pii_scrubber.scrub_pii_in_string(_LONG_ISSUE[:200], strict=True)
        == _LONG_ISSUE[:200]
    )

    span = _only_span(*_run(monkeypatch, "retell", [_retell_call()], lookup=True))

    expected = ("x" * 190 + "<EMAIL_ADDRESS> failed")[:200]
    assert _issues(span) == [{"at": 5.12, "level": "error", "message": expected}]
    payload = json.dumps(span, default=str)
    assert _SPLIT_ISSUE_FRAGMENT not in payload
    assert PROVIDER_LOG_ISSUE_MESSAGES not in payload


def test_retell_issue_message_is_unchanged_without_redaction(monkeypatch):
    _long_issue_log(monkeypatch)

    span = _only_span(*_run(monkeypatch, "retell", [_retell_call()], lookup=False))

    [issue] = _issues(span)
    assert issue["message"] == _LONG_ISSUE[:200]
    assert PROVIDER_LOG_ISSUE_MESSAGES not in json.dumps(span, default=str)


def test_a_url_in_extracted_or_variable_data_is_redacted(monkeypatch):
    _engines(monkeypatch)
    booking = f"https://cal.example/book?email={EMAIL}"
    call = _vapi_call()
    call["analysis"] = {"structuredData": {"booking_url": booking}}
    call["artifact"]["variables"] = {"profile_url": booking}

    raw = _raw_log(_only_span(*_run(monkeypatch, "vapi", [call], lookup=True)))

    redacted = "https://cal.example/book?email=<EMAIL_ADDRESS>"
    assert raw["analysis"]["structuredData"]["booking_url"] == redacted
    assert raw["artifact"]["variables"]["profile_url"] == redacted
    assert raw["artifact"]["recording"]["mono"]["combinedUrl"] == VAPI_RECORDING


@pytest.mark.parametrize(
    "provider_key, holder",
    [
        ("retell", ("retell_llm_dynamic_variables",)),
        ("vapi", ("assistantOverrides", "variableValues")),
    ],
)
def test_copies_of_the_caller_number_are_masked(monkeypatch, provider_key, holder):
    _engines(monkeypatch)
    call = _CALLS[provider_key]()
    node = call
    for key in holder:
        node = node.setdefault(key, {})
    node["customer_phone"] = CALLER

    span = _only_span(*_run(monkeypatch, provider_key, [call], lookup=True))

    assert CALLER not in json.dumps(span, default=str)
    copy_path = (*holder, "customer_phone")
    assert op._path_value(_raw_log(span), copy_path) == "<PHONE_NUMBER>"


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


def test_a_failed_lookup_redacts(monkeypatch):
    _engines(monkeypatch)

    def _down(*_args):
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(op, "get_pii_settings_for_projects", _down)

    span = _only_span(*_run(monkeypatch, "bland", [_bland_call()]))

    assert EMAIL not in json.dumps(span, default=str)


def test_the_project_flag_redacts_when_the_lookup_says_off(monkeypatch):
    _engines(monkeypatch)

    span = _only_span(
        *_run(
            monkeypatch,
            "bland",
            [_bland_call()],
            lookup=False,
            metadata={"pii_redaction_enabled": True},
        )
    )

    assert EMAIL not in json.dumps(span, default=str)


@pytest.mark.parametrize(
    "metadata, lookup, expected",
    [
        (None, {PROJECT_NAME: False}, False),
        ({}, {PROJECT_NAME: False}, False),
        ({"pii_redaction_enabled": False}, {PROJECT_NAME: False}, False),
        (None, {PROJECT_NAME: True}, True),
        ({"pii_redaction_enabled": True}, {PROJECT_NAME: False}, True),
        (None, {}, True),  # the lookup did not answer for the project
        (["not", "a", "dict"], {PROJECT_NAME: False}, True),
    ],
)
def test_gate(monkeypatch, metadata, lookup, expected):
    monkeypatch.setattr(op, "get_pii_settings_for_projects", lambda *_a: lookup)
    project = SimpleNamespace(
        name=PROJECT_NAME,
        trace_type="observe",
        organization_id=ORGANIZATION_ID,
        workspace_id=None,
        metadata=metadata,
    )

    assert op._pii_redaction_enabled(project) is expected


def test_gate_reads_a_project_without_a_workspace_among_projects_without_one(
    monkeypatch,
):
    from tracer.utils.pii_settings import NULL_WORKSPACE

    lookup = mock.Mock(return_value={PROJECT_NAME: True})
    monkeypatch.setattr(op, "get_pii_settings_for_projects", lookup)
    project = SimpleNamespace(
        name=PROJECT_NAME,
        trace_type="observe",
        organization_id=ORGANIZATION_ID,
        workspace_id=None,
        metadata=None,
    )

    assert op._pii_redaction_enabled(project) is True
    lookup.assert_called_once_with(
        {(PROJECT_NAME, "observe")}, str(ORGANIZATION_ID), NULL_WORKSPACE
    )


# The gate over the real lookup and the stored project setting.


@pytest.fixture
def _empty_pii_cache():
    """The lookup caches each answer, so every test starts without one."""
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def other_workspace(organization, user):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name="Other Workspace", organization=organization, created_by=user
    )


def _stored_project(organization, workspace, name, enabled, trace_type="observe"):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata={"pii_redaction_enabled": enabled},
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("_empty_pii_cache")
@pytest.mark.parametrize("name", ["support-line", "ab"])
def test_a_stored_project_with_redaction_off_is_not_redacted(
    organization, workspace, name
):
    project = _stored_project(organization, workspace, name, False)

    assert op._pii_redaction_enabled(project) is False


@pytest.mark.django_db
@pytest.mark.usefixtures("_empty_pii_cache")
def test_the_stored_setting_redacts_when_the_loaded_flag_is_stale(
    organization, workspace
):
    from tracer.models.project import Project

    project = _stored_project(organization, workspace, "support-line", False)
    # Turned on after this instance was loaded: only the lookup can see it.
    Project.no_workspace_objects.filter(pk=project.pk).update(
        metadata={"pii_redaction_enabled": True}
    )
    assert not project.metadata["pii_redaction_enabled"]

    assert op._pii_redaction_enabled(project) is True


@pytest.mark.django_db
@pytest.mark.usefixtures("_empty_pii_cache")
@pytest.mark.parametrize("other_type_on", [True, False])
def test_the_lookup_reads_the_name_in_its_workspace_across_trace_types(
    organization, workspace, other_workspace, other_type_on
):
    from tracer.utils import pii_settings

    project = _stored_project(organization, other_workspace, "support-line", False)
    # Same name: another trace type in the project's workspace decides, a
    # project in another workspace does not.
    _stored_project(
        organization,
        other_workspace,
        "support-line",
        other_type_on,
        trace_type="experiment",
    )
    _stored_project(organization, workspace, "support-line", True)

    with mock.patch.object(
        op,
        "get_pii_settings_for_projects",
        wraps=pii_settings.get_pii_settings_for_projects,
    ) as lookup:
        enabled = op._pii_redaction_enabled(project)

    lookup.assert_called_once_with(
        {("support-line", "observe")}, str(organization.id), other_workspace.id
    )
    assert enabled is other_type_on


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


def _redacting_bland_poll(monkeypatch):
    """A Bland provider whose project redacts, and a recorder of the export."""
    import tracer.services.collector_ingest as collector_ingest

    monkeypatch.setattr(
        op, "get_pii_settings_for_projects", lambda *_a: {PROJECT_NAME: True}
    )
    emit = mock.Mock(return_value=1)
    monkeypatch.setattr(collector_ingest, "emit_spans_to_collector", emit)
    provider = SimpleNamespace(id=PROVIDER_ID, provider="bland", project=_project())
    return provider, emit


def test_missing_engines_store_nothing_and_normalise_nothing(monkeypatch):
    provider, emit = _redacting_bland_poll(monkeypatch)
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)
    normalise = mock.Mock()
    monkeypatch.setattr(op, "normalize_bland_data", normalise)

    with pytest.raises(op.PIIScrubError, match="EXTRAS=pii") as raised:
        op.process_and_store_logs([_bland_call()], provider)

    assert type(raised.value) is op.PIIScrubError
    normalise.assert_not_called()
    emit.assert_not_called()


def test_an_engine_failure_carries_no_value(monkeypatch):
    def _crash(**_kwargs):
        # Engine errors can quote what they were reading.
        raise RuntimeError(f"cannot parse {EMAIL!r}")

    _engines(monkeypatch, analyze=_crash)
    provider, emit = _redacting_bland_poll(monkeypatch)

    with (
        mock.patch.object(op, "logger") as op_log,
        mock.patch.object(pii_scrubber, "logger") as scrubber_log,
        pytest.raises(op.PIIScrubError) as raised,
    ):
        op.process_and_store_logs([_bland_call()], provider)

    # The scrubber's own error: it propagates, so the poll retries the call.
    assert type(raised.value) is op.PIIScrubError
    assert EMAIL not in str(raised.value)
    assert EMAIL not in "".join(traceback.format_exception(raised.value))
    assert EMAIL not in str(op_log.mock_calls)
    assert EMAIL not in str(scrubber_log.mock_calls)
    emit.assert_not_called()


def test_an_unexpected_error_skips_only_that_call(monkeypatch):
    _engines(monkeypatch)
    real_scrub_raw_log = op._scrub_raw_log
    seen = []

    def _scrub_raw_log(raw_log, provider):
        seen.append(raw_log["sid"])
        if len(seen) == 1:
            raise TypeError(f"unexpected {raw_log['caller_name']}")
        return real_scrub_raw_log(raw_log, provider)

    monkeypatch.setattr(op, "_scrub_raw_log", _scrub_raw_log)
    calls = [_twilio_call(sid="CA-first"), _twilio_call(sid="CA-second")]

    with capture_logs() as cap:
        outcome, emitted = _run(monkeypatch, "twilio", calls, lookup=True)

    assert outcome == op.StoreOutcome(stored=1, malformed=1, export_failed=0)
    [span] = emitted
    assert _raw_log(span)["sid"] == "CA-second"
    assert {
        "event": "provider_pii_scrub_failed",
        "log_level": "error",
        "provider_type": "twilio",
        "error_type": "TypeError",
    } in cap
    assert EMAIL not in str(cap)
    assert EMAIL not in json.dumps(emitted, default=str)


def test_an_unexpected_error_becomes_a_scrub_error_without_the_value(monkeypatch):
    _engines(monkeypatch)
    normalized = {"id": "c1", "span_attributes": {"raw_log": ["not", EMAIL]}}

    def _boom(*_args, **_kwargs):
        raise ValueError(f"bad value {EMAIL}")

    monkeypatch.setattr(op, "_scrub_raw_log", _boom)

    with pytest.raises(op.PIIScrubError) as raised:
        op._scrub_pulled_call(normalized, "vapi")

    message = "PII redaction failed (ValueError); the value is not stored."
    assert isinstance(raised.value, op._PulledCallScrubFailed)
    assert str(raised.value) == message
    assert raised.value.__cause__ is None
    assert EMAIL not in "".join(traceback.format_exception(raised.value))
