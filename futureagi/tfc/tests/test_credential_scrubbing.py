"""Credentials are masked in logs, exported spans, Sentry and API error text.

Each synthetic credential below is built from a random-looking but fixed
marker, and every assertion checks that the marker itself never survives.
"""

import json
import logging
import sys
import time

import pytest
import sentry_sdk
import structlog
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from rest_framework.exceptions import ErrorDetail, ValidationError

from accounts.authentication import custom_exception_handler
from tfc.logging import config as logging_config
from tfc.logging.credential_scrub import (
    MARKER_FORMAT,
    WITHHELD,
    is_credential_name,
    scrub_credentials_processor,
    scrub_error_payload,
    scrub_text,
    scrub_value,
)
from tfc.telemetry import config as telemetry_config
from tfc.telemetry.credentials import (
    MASKED,
    UNCHECKED,
    CredentialMaskingSpanExporter,
    mask_span,
)
from tfc.tests.sentry_capture import sentry_capture

MARKER = "Zq7XwV3kP9mN2bR8tY4u"
OPENAI_KEY = f"sk-proj-{MARKER}"
ANTHROPIC_KEY = f"sk-ant-api03-{MARKER * 5}"
STRIPE_KEY = f"sk_live_{MARKER}abcd"
BEARER = f"Bearer {MARKER}1"
CREDENTIAL_FIELD = MARKER_FORMAT.format("credential-field")


def _no_marker(value) -> bool:
    return MARKER not in json.dumps(value, default=str)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"Incorrect API key provided: {OPENAI_KEY}. See docs",
            "Incorrect API key provided: [hidden: openai-key]. See docs",
        ),
        (f"key {ANTHROPIC_KEY}", "key [hidden: anthropic-key]"),
        (
            f"Authorization: {BEARER}",
            "Authorization: [hidden: authorization-bearer-header]",
        ),
        (
            f"https://api.example.test/pay/{STRIPE_KEY}#frag",
            "https://api.example.test/pay/[hidden: stripe-secret]#frag",
        ),
        (
            f"OPENAI_API_KEY={MARKER} next=1",
            "OPENAI_API_KEY=[hidden: api-key-header]",
        ),
        (
            f'{{"api_key": "{MARKER} x", "model": "m"}}',
            '{"api_key": "[hidden: api-key-header]", "model": "m"}',
        ),
        (
            f"redis://svc:{MARKER}@redis:6379/0",
            "redis://svc:[hidden: url-embedded-credentials]@redis:6379/0",
        ),
        (
            f"https://x.test/a?api_key={MARKER}&page=2",
            "https://x.test/a?api_key=[hidden: query-credential]&page=2",
        ),
        (f"ghp_{MARKER}{MARKER[:16]}", "[hidden: github-token]"),
        (f"AKIA{MARKER[:16].upper()}", "[hidden: aws-access-key-id]"),
    ],
)
def test_credentials_in_text_are_masked_without_leaking_values(text, expected):
    scrubbed = scrub_text(text)
    assert scrubbed == expected
    assert MARKER not in scrubbed


@pytest.mark.parametrize(
    "text",
    [
        "flag bearer: the team lead",
        "password: This field may not be blank.",
        "sk-learn is installed",
        "token=abc total_tokens=12 cache_key=dataset-1",
        "plan=basic seats=5",
        "ok",
    ],
)
def test_ordinary_text_is_unchanged(text):
    assert scrub_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "A" * 65_000,
        "sk-" + "a" * 65_000,
        "eyJ" + "a" * 65_000 + ".",
        "http://" * 9_000,
        'x="' * 20_000,
        "Bearer " * 9_000,
        "api_key=" * 8_000,
    ],
)
def test_scrubbing_stays_linear_on_hostile_input(text):
    started = time.perf_counter()
    scrub_text(text)
    assert time.perf_counter() - started < 1.0


def test_is_credential_name_recognises_secrets_and_ignores_counts():
    assert is_credential_name("api_key") is True
    assert is_credential_name("Authorization") is True
    assert is_credential_name("OPENAI_API_KEY") is True
    assert is_credential_name("password") is True
    assert is_credential_name("token_count") is False
    assert is_credential_name("cache_key") is False


def test_structured_values_mask_credential_names_and_keep_unchanged_objects():
    detail = ErrorDetail("This field is required.", code="required")
    payload = {
        "api_key": MARKER,
        "headers": {"Authorization": BEARER},
        "note": f"used {OPENAI_KEY}",
        "count": 3,
        "detail": detail,
    }
    scrubbed = scrub_value(payload)
    assert _no_marker(scrubbed)
    assert scrubbed["api_key"] == CREDENTIAL_FIELD
    assert scrubbed["headers"] == {"Authorization": CREDENTIAL_FIELD}
    assert scrubbed["note"] == "used [hidden: openai-key]"
    assert scrubbed["detail"] is detail
    clean = {"a": [1, "two"], "b": detail}
    assert scrub_value(clean) is clean


def test_structlog_processor_masks_fields_and_leaves_internal_keys():
    record = object()
    event = scrub_credentials_processor(
        None,
        "info",
        {
            "event": f"call failed with {OPENAI_KEY}",
            "password": MARKER,
            "extra": {"token_count": 3, "api_key": MARKER},
            "_record": record,
        },
    )
    assert event["event"] == "call failed with [hidden: openai-key]"
    assert event["password"] == CREDENTIAL_FIELD
    assert event["extra"] == {"token_count": 3, "api_key": CREDENTIAL_FIELD}
    assert event["_record"] is record


def _format(record: logging.LogRecord, base_dir) -> str:
    config = logging_config.get_logging_config(str(base_dir))
    structured = config["formatters"]["structured"]
    formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=structured["foreign_pre_chain"],
    )
    return formatter.format(record)


def test_stdlib_log_message_and_exception_are_masked(tmp_path):
    try:
        raise RuntimeError(f"upstream said: {ANTHROPIC_KEY}")
    except RuntimeError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        "tfc.tests", logging.ERROR, __file__, 1, "call with %s", (OPENAI_KEY,), exc_info
    )
    output = _format(record, tmp_path)
    assert MARKER not in output
    assert "[hidden: openai-key]" in output
    assert "[hidden: anthropic-key]" in output


def test_every_structlog_chain_runs_the_scrubber_after_formatting(tmp_path):
    chains = [
        logging_config.get_processors(),
        logging_config.get_logging_config(str(tmp_path))["formatters"]["structured"][
            "foreign_pre_chain"
        ],
    ]
    for chain in chains:
        assert scrub_credentials_processor in chain
        position = chain.index(scrub_credentials_processor)
        assert position > chain.index(structlog.processors.format_exc_info)


def test_structlog_processor_fails_closed(monkeypatch):
    def broken(value, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("tfc.logging.credential_scrub.scrub_value", broken)
    record = object()
    event = scrub_credentials_processor(
        None,
        "info",
        {"event": f"x {OPENAI_KEY}", "level": "info", "_record": record},
    )
    assert event == {"event": WITHHELD, "level": "info", "_record": record}


def _otlp_logs():
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import (
        InMemoryLogExporter,
        SimpleLogRecordProcessor,
    )

    from tfc.telemetry.logs import credential_scrubbing_handler_class

    exporter = InMemoryLogExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    handler = credential_scrubbing_handler_class()(logger_provider=provider)
    return handler, exporter


def _exported(exporter):
    (item,) = exporter.get_finished_logs()
    log_record = getattr(item, "log_record", item)
    return log_record.body, dict(log_record.attributes or {})


def test_otlp_log_handler_masks_message_extras_and_exception():
    handler, exporter = _otlp_logs()
    try:
        raise RuntimeError(f"upstream said: {ANTHROPIC_KEY}")
    except RuntimeError:
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        "tfc.tests", logging.ERROR, __file__, 1, "key=%s", (OPENAI_KEY,), exc_info
    )
    record.api_key = MARKER
    record.note = f"with {OPENAI_KEY}"
    handler.emit(record)
    body, attributes = _exported(exporter)
    assert body == "key=[hidden: openai-key]"
    assert _no_marker(attributes)
    assert attributes["api_key"] == CREDENTIAL_FIELD
    assert "[hidden: anthropic-key]" in attributes["exception.message"]
    assert "[hidden: anthropic-key]" in attributes["exception.stacktrace"]
    # The record is left as it was for Sentry's logging integration and any
    # later handler.
    assert record.msg == "key=%s"
    assert record.args == (OPENAI_KEY,)
    assert record.api_key == MARKER


def _span_with(attributes, events=()):
    provider = TracerProvider(sampler=ALWAYS_ON)
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    with provider.get_tracer(__name__).start_as_current_span("litellm") as span:
        for name, value in attributes.items():
            span.set_attribute(name, value)
        for name, event_attributes in events:
            span.add_event(name, event_attributes)
    (finished,) = memory.get_finished_spans()
    return finished


def test_exported_spans_carry_no_credential_values():
    span = _span_with(
        {
            "llm.invocation_parameters": json.dumps(
                {"api_key": OPENAI_KEY, "temperature": 0.2}
            ),
            "raw.input": json.dumps(
                {
                    "model": "gpt-x",
                    "extra_headers": {"Authorization": BEARER},
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ),
            "http.request.header.authorization": BEARER,
            "gen_ai.usage.input_tokens": 12,
            "note": f"retrying with {ANTHROPIC_KEY}",
        },
        events=[("exception", {"exception.message": f"bad key {OPENAI_KEY}"})],
    )
    memory = InMemorySpanExporter()
    CredentialMaskingSpanExporter(memory).export([span])
    (exported,) = memory.get_finished_spans()
    attributes = dict(exported.attributes)
    assert _no_marker(attributes)
    assert _no_marker([dict(event.attributes) for event in exported.events])
    assert json.loads(attributes["llm.invocation_parameters"]) == {
        "api_key": MASKED,
        "temperature": 0.2,
    }
    raw_input = json.loads(attributes["raw.input"])
    assert raw_input["extra_headers"] == {"Authorization": MASKED}
    assert raw_input["messages"] == [{"role": "user", "content": "hi"}]
    assert attributes["http.request.header.authorization"] == MASKED
    assert attributes["gen_ai.usage.input_tokens"] == 12
    assert attributes["note"] == "retrying with [hidden: anthropic-key]"
    # The live span's own attributes are not changed.
    assert MARKER in span.attributes["llm.invocation_parameters"]


def test_call_arguments_that_do_not_parse_are_withheld():
    cut = json.dumps({"api_key": OPENAI_KEY, "messages": ["x" * 50]})[:30]
    span = _span_with({"raw.input": cut})
    assert mask_span(span).attributes["raw.input"] == UNCHECKED


def test_span_without_credentials_is_passed_on_as_is():
    span = _span_with({"llm.model_name": "gpt-x", "input.value": "hello"})
    assert mask_span(span) is span


def test_a_span_that_cannot_be_checked_is_dropped(monkeypatch):
    span = _span_with({"llm.model_name": "gpt-x"})
    memory = InMemorySpanExporter()

    def broken(_span: ReadableSpan):
        raise RuntimeError("boom")

    monkeypatch.setattr("tfc.telemetry.credentials.mask_span", broken)
    CredentialMaskingSpanExporter(memory).export([span])
    assert memory.get_finished_spans() == ()


def test_init_telemetry_masks_credentials_on_exported_spans(monkeypatch):
    memory = InMemorySpanExporter()
    monkeypatch.setattr(telemetry_config, "OTEL_ENABLED", True)
    monkeypatch.setattr(telemetry_config, "_initialized", False)
    monkeypatch.setattr(telemetry_config, "_tracer_provider", None)
    monkeypatch.setattr(telemetry_config, "_get_sampler", lambda: ALWAYS_ON)
    monkeypatch.setattr(telemetry_config, "_create_exporter", lambda: memory)
    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)

    provider = telemetry_config.init_telemetry(
        component="test-credentials", use_batch_processor=False
    )
    assert provider is not None
    with provider.get_tracer(__name__).start_as_current_span("completion") as span:
        span.set_attribute(
            "llm.invocation_parameters", json.dumps({"api_key": OPENAI_KEY})
        )
        span.set_attribute("http.request.header.authorization", BEARER)
    (recorded,) = memory.get_finished_spans()
    assert _no_marker(dict(recorded.attributes))


def test_sentry_keeps_the_message_but_masks_the_key():
    message = f"Incorrect API key provided: {OPENAI_KEY}"
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event({"message": message})
        packets = [envelope.serialize() for envelope in transport.envelopes]
        (event,) = transport.events
    assert all(MARKER.encode() not in packet for packet in packets)
    assert event["message"] == "Incorrect API key provided: [hidden: openai-key]"


def test_api_error_text_is_masked_and_field_names_are_kept():
    exc = ValidationError({"api_key": [f"Key {OPENAI_KEY} was rejected."]})
    response = custom_exception_handler(exc, {})
    assert response.status_code == 400
    assert _no_marker(response.data)
    assert "[hidden: openai-key]" in json.dumps(response.data)
    assert "api_key" in json.dumps(response.data)


def test_api_error_scrubbing_fails_closed(monkeypatch):
    def broken(data):
        raise RuntimeError("boom")

    monkeypatch.setattr("tfc.logging.credential_scrub.scrub_error_payload", broken)
    exc = ValidationError({"api_key": [f"Key {OPENAI_KEY} was rejected."]})
    response = custom_exception_handler(exc, {})
    assert response.status_code == 400
    assert _no_marker(response.data)
    assert response.data["message"] == "Request failed."


def test_api_error_without_credentials_is_unchanged():
    exc = ValidationError({"password": ["This field may not be blank."]})
    response = custom_exception_handler(exc, {})
    assert "password: This field may not be blank." in json.dumps(response.data)
    payload = {"detail": ErrorDetail("Not found.", code="not_found")}
    assert scrub_error_payload(payload) is payload


def test_api_error_preserves_plain_bearer_prose_but_masks_bearer_credentials():
    prose = {
        "detail": ErrorDetail("Missing Bearer token", code="authentication_failed")
    }
    assert scrub_error_payload(prose) is prose

    prose_exc = ValidationError({"detail": ["Missing Bearer token"]})
    prose_response = custom_exception_handler(prose_exc, {})
    assert prose_response.status_code == 400
    assert "Missing Bearer token" in json.dumps(prose_response.data)

    leaked = ValidationError({"detail": [f"Upstream rejected {BEARER}"]})
    response = custom_exception_handler(leaked, {})
    assert response.status_code == 400
    assert _no_marker(response.data)
    assert "[hidden: bearer-token]" in json.dumps(response.data)

    auth_header = ValidationError({"detail": ["Authorization: Bearer secret"]})
    auth_response = custom_exception_handler(auth_header, {})
    assert auth_response.status_code == 400
    assert "secret" not in json.dumps(auth_response.data)
    assert "[hidden: authorization-header]" in json.dumps(auth_response.data)


@pytest.mark.parametrize(
    ("message", "secret"),
    [
        (f"Invalid Bearer token {MARKER}1", f"{MARKER}1"),
        (f"Invalid Bearer token {STRIPE_KEY}", STRIPE_KEY),
        ("Invalid Bearer token secret123456", "secret123456"),
        (
            f"Bearer token: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.{MARKER}",
            f"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.{MARKER}",
        ),
        (f"Bearer realm {MARKER}1", f"{MARKER}1"),
        (
            "upstream said " + json.dumps({"h": f"Bearer\t{MARKER}1"}),
            f"{MARKER}1",
        ),
        (f"B%65arer%20{MARKER}1", f"{MARKER}1"),
        (rf"\u0062earer {MARKER}1", f"{MARKER}1"),
        (rf"\x62earer {MARKER}1", f"{MARKER}1"),
        (rf"Bearer\t{MARKER}1", f"{MARKER}1"),
        (rf"Bearer\n{MARKER}1", f"{MARKER}1"),
        (rf"Missing Bearer token. raw=Bearer\t{MARKER}1", f"{MARKER}1"),
        ("Bearer\tshortsecret", "shortsecret"),
        ('Bearer "shortsecret"', "shortsecret"),
    ],
)
def test_api_error_masks_bearer_phrase_escaped_and_encoded_tokens(message, secret):
    response = custom_exception_handler(ValidationError({"detail": [message]}), {})
    assert response.status_code == 400
    rendered = json.dumps(response.data)
    assert secret not in rendered
    assert "[hidden: " in rendered


def test_api_error_filters_bearer_prose_per_span_not_globally():
    message = f"Missing Bearer token\nBearer {MARKER}1"
    response = custom_exception_handler(ValidationError({"detail": [message]}), {})
    assert response.status_code == 400
    rendered = json.dumps(response.data)
    assert "Missing Bearer token" in rendered
    assert MARKER not in rendered
    assert "[hidden: bearer-token]" in rendered


@pytest.mark.parametrize(
    ("message", "expected", "leaked_fragment"),
    [
        ("Bearer z", "Bearer [hidden: bearer-token]", "Bearer z"),
        ("Bearer changeme", "Bearer [hidden: bearer-token]", "changeme"),
        ("bearer abcdefgh", "bearer [hidden: bearer-token]", "abcdefgh"),
        ("Bearer abcdefgh.", "Bearer [hidden: bearer-token]", "abcdefgh"),
        (
            '{"h": "Bearer qwertyuiop"}',
            '{"h": "Bearer [hidden: bearer-token]"}',
            "qwertyuiop",
        ),
        (
            "Missing Bearer token\nBearer qwertyuiop",
            "Missing Bearer token\nBearer [hidden: bearer-token]",
            "qwertyuiop",
        ),
        (
            "Missing Bearer  token",
            "Missing Bearer  [hidden: bearer-token]",
            "Missing Bearer  token",
        ),
    ],
)
def test_api_error_masks_non_allowlisted_or_multi_spaced_bearer_words(
    message, expected, leaked_fragment
):
    prose = {"detail": "Missing Bearer token"}
    assert scrub_error_payload(prose) is prose

    assert scrub_error_payload({"detail": message}) == {"detail": expected}

    response = custom_exception_handler(ValidationError({"detail": [message]}), {})
    assert response.status_code == 400
    rendered = json.dumps(response.data)
    assert leaked_fragment not in rendered
    assert "[hidden: bearer-token]" in rendered
    if "\n" in message:
        assert "Missing Bearer token" in rendered
