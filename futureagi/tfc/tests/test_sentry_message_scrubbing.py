"""Check both envelopes, including breadcrumbs retained on the isolation scope."""

import ast
import json
import logging
import time
import uuid
from pathlib import Path

import pytest
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.tracing import Transaction

from tfc.logging import sentry
from tfc.logging.sentry_payloads import PayloadBoundsIntegration
from tfc.tests.sentry_capture import sentry_capture

MARKER = "synthetic-payload-marker"
LOGGER = "tfc.tests.ordinary"


@pytest.mark.parametrize("at_ingestion", [True, False])
def test_ordinary_event_and_next_event(at_ingestion):
    # With no ingestion hook the raw breadcrumb remains on the SDK scope;
    # send-time scrubbing must stand on its own for *each* envelope.
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        before_breadcrumb=sentry._before_breadcrumb if at_ingestion else None,
        include_local_variables=False,
    ) as transport:
        crumb = {"method": "POST", "detail": MARKER}
        sentry_sdk.add_breadcrumb(category="http", message=MARKER, data=crumb)
        logging.getLogger(LOGGER).error(
            "job %s stopped", MARKER, extra={"note": MARKER}
        )
        sentry_sdk.capture_event(
            {
                "exception": {
                    "values": [{"type": "LookupError", "value": "row missing"}]
                },
                "extra": {
                    "count": 2,
                    "note": MARKER,
                    "input_tokens": 17,
                    "max_tokens": MARKER,
                },
                "request": {
                    "method": "GET",
                    "headers": {"Cookie": f"first=ok; second={MARKER}"},
                    "cookies": {"session": MARKER},
                },
            }
        )
        first, second = transport.events
        for event in (first, second):
            assert MARKER not in json.dumps(event)
            trail = event["breadcrumbs"]["values"]
            assert any(
                c.get("category") == "http" and c.get("data") == {"method": "POST"}
                for c in trail
            )
        assert first["logger"] == LOGGER
        assert first["logentry"] == {
            "message": "job %s stopped",
            "params": [sentry._REDACTED],
        }
        assert second["exception"]["values"][-1]["type"] == "LookupError"
        assert second["exception"]["values"][-1]["value"] == sentry._REDACTED
        assert second["extra"] == {"count": 2, "input_tokens": 17}
        assert second["request"]["method"] == "GET"
        assert second["request"]["cookies"] == sentry._REDACTED
        assert crumb["detail"] == MARKER


@pytest.mark.parametrize(
    ("message", "kept"),
    [
        ("job failed (max_tokens=4096)", True),
        ("job failed token_count=12", True),
        ("job failed synthetic_tokens=12", False),
        (f"job failed input_tokens={MARKER}", False),
        (f"Cookie: session=ok; additional={MARKER}", False),
        (f"job failed password={MARKER} trailing detail", False),
        # A Bearer value carries no sensitive name of its own.
        (f"upstream rejected Bearer {MARKER}", False),
        (f"upstream rejected BEARER\t{MARKER}", False),
        ('upstream rejected Bearer "a b"', False),
        (f'retry with {{"bearer": "{MARKER}"}}', False),
        (f"retry with ('Bearer', '{MARKER}')", False),
        (f"retry with bearer={MARKER}", False),
        (f"callback rejected Bearer%20{MARKER}", False),
        (f"callback rejected Bearer+{MARKER}", False),
        (f"Authorization: Bearer {MARKER}", False),
        # A percent-escape next to the scheme, or a label in front of it.
        (f"callback rejected x%20Bearer%20{MARKER}", False),
        (f"callback rejected %2520Bearer%2520{MARKER}", False),
        (f"callback rejected B%65arer%20{MARKER}", False),
        (f"flag bearer: Bearer {MARKER}", False),
        (f"retry as bearer, bearer {MARKER}", False),
        # Ordinary uses of the word are kept.
        ("standard-bearer of the release stopped", True),
        ("the bearer bonds job failed", True),
        ("flag bearer: the team lead", True),
        ("Bearer scheme rejected", True),
        ("standard%20bearer of the release", True),
        ("flag bearer: bearer of the news", True),
        ("100% of jobs finished", True),
        ("route /jobs%2Fdaily finished", True),
    ],
)
def test_bounded_message_policy(message, kept):
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event({"message": message})
        sentry_sdk.capture_message("next diagnostic")
        packets = [envelope.serialize() for envelope in transport.envelopes]
        assert all(MARKER.encode() not in packet for packet in packets)
        first, second = transport.events
        assert first["message"] == (message if kept else sentry._REDACTED)
        assert second["message"] == "next diagnostic"
        if kept:
            assert json.dumps(message).encode() in packets[0]


def test_encoded_or_labelled_bearer_values_are_not_sent():
    # Each value reaches the wire through a different path: a message, an
    # exception value and a log template.
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        include_local_variables=False,
    ) as transport:
        logger = logging.getLogger(LOGGER)
        sentry_sdk.capture_event({"message": f"callback B%65arer%20{MARKER}"})
        sentry_sdk.capture_event(
            {
                "exception": {
                    "values": [
                        {"type": "LookupError", "value": f"bearer: Bearer {MARKER}"}
                    ]
                }
            }
        )
        logger.error(f"callback %%20Bearer%%20{MARKER}: %s", "GET")
        logger.error(f"flag bearer: Bearer {MARKER} at %s", "GET")
        # Ordinary text, including escapes and the word itself, is unchanged.
        logger.error("standard%%20bearer of the release: %s", "GET")
        sentry_sdk.capture_message("flag bearer: bearer of the news")

        packets = [envelope.serialize() for envelope in transport.envelopes]
        assert len(packets) == 6
        assert all(MARKER.encode() not in packet for packet in packets)
        message, error, encoded, labelled, ordinary, news = transport.events
        assert message["message"] == sentry._REDACTED
        assert error["exception"]["values"][-1]["value"] == sentry._REDACTED
        for event in (encoded, labelled):
            assert event["logentry"] == {"message": sentry._REDACTED}
        assert ordinary["logentry"] == {
            "message": "standard%%20bearer of the release: %s",
            "params": ["GET"],
        }
        assert b"standard%%20bearer of the release: %s" in packets[4]
        assert news["message"] == "flag bearer: bearer of the news"
        assert b"flag bearer: bearer of the news" in packets[5]


def test_small_limits_discard_uninspectable_payloads(monkeypatch):
    # Exercise the size boundaries with ordinary, small fixtures.
    monkeypatch.setattr(sentry, "_MAX_ITEMS", 3)
    monkeypatch.setattr(sentry, "_MAX_TEXT", 40)
    deep = MARKER
    for _ in range(8):
        deep = [deep]
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event(
            {
                "message": "ordinary synthetic diagnostic longer than forty characters",
                "contexts": {"fixture": {"nested": deep}},
                "extra": {"note": MARKER},
                "request": {"headers": dict.fromkeys(("a", "b", "c", "d"), MARKER)},
            }
        )
        sentry_sdk.capture_message("next diagnostic")
        first, second = transport.events
        assert first["message"] == sentry._REDACTED
        assert "fixture" not in first["contexts"]
        assert second["message"] == "next diagnostic"
        assert MARKER not in json.dumps(transport.events)


@pytest.mark.parametrize("url", ["/jobs/", "/telemetry/register/"])
def test_over_budget_stack_keeps_the_exception_type(monkeypatch, url):
    monkeypatch.setattr(sentry, "_MAX_ITEMS", 2)
    frames = [{"function": name} for name in ("start", "read", "finish")]
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.add_breadcrumb(category="job", message=MARKER)
        sentry_sdk.capture_event(
            {
                "request": {"url": url},
                "exception": {
                    "values": [
                        {
                            "type": "LookupError",
                            "value": MARKER,
                            "stacktrace": {"frames": frames},
                        }
                    ]
                },
            }
        )
        sentry_sdk.capture_message("next diagnostic")
        first, second = transport.events
        [error] = first["exception"]["values"]
        assert error["type"] == "LookupError"
        assert error["value"] == sentry._REDACTED
        assert second["message"] == "next diagnostic"
        assert MARKER not in json.dumps(transport.events)


def test_transaction_with_null_frames_keeps_the_event():
    event = sentry._before_send_transaction(
        {"stacktrace": {"frames": None}, "message": MARKER}, {}
    )
    assert event == {"stacktrace": {}, "message": sentry._REDACTED}


def test_span_exception_text_is_not_sent_with_the_transaction_or_next_event():
    with sentry_capture(
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
        include_local_variables=False,
        max_value_length=sentry._MAX_TEXT,
    ) as transport:
        # A truncated custom value also puts its key in the SDK's _meta tree.
        sentry_sdk.set_context("job", {MARKER: "x" * 10_000})
        with sentry_sdk.start_transaction(name="process job", op="task") as txn:
            txn.set_context("error", {"detail": MARKER})
            txn.set_data("exception.message", MARKER)
            txn.set_tag("error.detail", MARKER)
            with sentry_sdk.start_span(op="task.read", description=MARKER) as span:
                span.set_data("exception.type", "LookupError")
                span.set_data("exception.message", MARKER)
                span.set_tag("error.detail", MARKER)
                sentry_sdk.add_breadcrumb(category="job", message=MARKER)
                sentry_sdk.capture_event(
                    {
                        "exception": {
                            "values": [
                                {
                                    "type": "LookupError",
                                    "value": f"password={MARKER}",
                                    "mechanism": {
                                        "type": "generic",
                                        "handled": True,
                                        "description": MARKER,
                                    },
                                }
                            ]
                        }
                    }
                )
        sentry_sdk.capture_message("next diagnostic")

        issue, transaction, following = transport.envelopes
        assert MARKER.encode() not in issue.serialize()
        assert MARKER.encode() not in transaction.serialize()
        assert MARKER.encode() not in following.serialize()
        first, second = transport.events
        [error] = first["exception"]["values"]
        assert error["type"] == "LookupError"
        assert error["value"] == sentry._REDACTED
        assert error["mechanism"] == {"type": "generic", "handled": True}
        assert "job" not in first["contexts"]
        assert "job" not in second["contexts"]
        [item] = transaction.items
        assert item.headers["type"] == "transaction"
        event = item.payload.json
        assert set(event["contexts"]) == {"trace"}
        assert event["contexts"]["trace"]["trace_id"] == txn.trace_id
        [child] = event["spans"]
        assert child["span_id"] == span.span_id
        assert child["op"] == "task.read"
        assert child["data"] == {"exception.type": "LookupError"}
        assert second["message"] == "next diagnostic"


def test_rebuilt_fields_discard_their_serializer_annotations():
    with sentry_capture(
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
        max_value_length=128,
    ) as transport:
        # Truncation gives the SDK a reason to annotate each original field.
        note = "x" * 160
        sentry_sdk.capture_event(
            {"message": "job finished", "extra": {"count": 2, MARKER: note}}
        )
        with sentry_sdk.start_transaction(name="process job", op="task") as txn:
            txn.set_tag("component", "worker")
            txn.set_tag(MARKER, note)

        issue, transaction = transport.envelopes
        [event] = transport.events
        assert event["extra"] == {"count": 2}
        assert "extra" not in event.get("_meta", {})
        [item] = transaction.items
        assert item.payload.json["tags"]["component"] == "worker"
        assert "tags" not in item.payload.json.get("_meta", {})
        assert MARKER.encode() not in issue.serialize()
        assert MARKER.encode() not in transaction.serialize()


def test_unknown_capture_type_keeps_the_exception_chain():
    with sentry_capture() as transport:
        sentry_sdk.capture_event(
            {
                "exception": {
                    "values": [
                        {
                            "type": "LookupError",
                            "mechanism": {
                                "type": "job.runner",
                                "handled": False,
                                "exception_id": 1,
                                "parent_id": 0,
                                "description": MARKER,
                            },
                        },
                        {
                            "type": "RuntimeError",
                            "mechanism": {
                                "type": "logging",
                                "handled": True,
                                "exception_id": 0,
                            },
                        },
                    ]
                }
            }
        )
        [event] = transport.events
        cause, parent = event["exception"]["values"]
        assert cause["mechanism"] == {
            "type": "generic",
            "handled": False,
            "exception_id": 1,
            "parent_id": 0,
        }
        assert parent["mechanism"] == {
            "type": "logging",
            "handled": True,
            "exception_id": 0,
        }


@pytest.mark.parametrize("status", [200, 503, "200", True, 99, 600])
def test_response_context_keeps_only_http_status_alongside_trace(status):
    with sentry_capture(
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
    ) as transport:
        with sentry_sdk.start_transaction(name="process job", op="http.server") as txn:
            assert isinstance(txn, Transaction)
            txn.set_context(
                "response", {"status_code": status, "headers": {"Example": MARKER}}
            )

        [envelope] = transport.envelopes
        [item] = envelope.items
        contexts = item.payload.json["contexts"]
        assert contexts["trace"]["trace_id"] == txn.trace_id
        assert contexts["trace"]["span_id"] == txn.span_id
        if status in (200, 503):
            assert contexts["response"] == {"status_code": status}
        else:
            assert "response" not in contexts
        assert MARKER.encode() not in envelope.serialize()


@pytest.mark.parametrize("code", [200, 404, 503])
def test_http_status_reaches_the_transaction_and_its_spans(code):
    with sentry_capture(
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
    ) as transport:
        with sentry_sdk.start_transaction(name="process job", op="http.server") as txn:
            assert isinstance(txn, Transaction)
            with sentry_sdk.start_span(op="http.client", description=MARKER) as span:
                span.set_http_status(code)
                span.set_data("url", MARKER)
                span.set_tag("url", MARKER)
            txn.set_http_status(code)
            txn.set_data("http.query", MARKER)
            txn.set_tag("query", MARKER)

        [envelope] = transport.envelopes
        [item] = envelope.items
        event = item.payload.json
        assert event["tags"]["http.status_code"] == str(code)
        assert "query" not in event["tags"]
        trace = event["contexts"]["trace"]
        assert trace["data"] == {"http.response.status_code": code}
        assert event["contexts"]["response"] == {"status_code": code}
        [child] = event["spans"]
        assert child["tags"]["http.status_code"] == str(code)
        assert "url" not in child["tags"]
        assert child["data"] == {"http.response.status_code": code}
        assert MARKER.encode() not in envelope.serialize()


@pytest.mark.parametrize(
    "tag, value",
    [(MARKER, MARKER), ("600", True), ("099", "200"), ("2000", 99), (" 200", 600)],
)
def test_malformed_http_status_is_not_forwarded(tag, value):
    span = sentry._span_structure(
        {
            "span_id": "b" * 16,
            "tags": {"http.status_code": tag},
            "data": {"http.response.status_code": value},
        }
    )
    assert span == {"span_id": "b" * 16}
    event = {"tags": {"http.status_code": tag, "component": "api"}}
    sentry._scrub_trace_and_tags(event)
    assert event["tags"] == {"component": "api"}


_VALID_JOB_ID = "123e4567-e89b-42d3-a456-426614174000"
_VALID_ATTEMPT_ID = "987fcdeb-51a2-43d7-b890-123456789abc"
_VALID_INCIDENT_REF = "HX-7Q2M9KDA"


def test_harness_correlation_fields_survive_full_capture_pipeline(monkeypatch):
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    fingerprint = ["harness-platform-internal", "0123456789abcdef"]
    with sentry_capture(
        PayloadBoundsIntegration(),
        event_scrubber=sentry._event_scrubber(),
        attach_stacktrace=True,
        include_local_variables=False,
    ) as transport:
        sentry_sdk.set_tag("component", "celery")
        sentry.capture_message(
            "Sandbox lost",
            level="error",
            fingerprint=fingerprint,
            tags={
                "attribution": "platform_internal",
                "code": "internal_error",
                "exit_code": "2",
                "incident_ref": _VALID_INCIDENT_REF,
                "unlisted_tag": MARKER,
            },
            extra={
                "job_id": _VALID_JOB_ID,
                "attempt_id": _VALID_ATTEMPT_ID,
                "unlisted_extra": MARKER,
            },
        )
        [envelope] = transport.envelopes
        assert MARKER.encode() not in envelope.serialize()
        [event] = transport.events
        assert event["message"] == "Sandbox lost"
        assert event["fingerprint"] == fingerprint
        assert event["tags"] == {
            "component": "celery",
            "attribution": "platform_internal",
            "code": "internal_error",
            "exit_code": "2",
            "incident_ref": _VALID_INCIDENT_REF,
        }
        assert event["extra"] == {
            "job_id": _VALID_JOB_ID,
            "attempt_id": _VALID_ATTEMPT_ID,
        }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("attribution", "outside_scope"),
        ("attribution", "user_actionable"),
        ("attribution", "platform_internal"),
        ("code", "internal_error"),
        ("code", "agent_crashed_on_start"),
        ("code", "egress_blocked"),
        ("code", "tool_not_bound"),
        ("code", "voice_transport_unsupported"),
        ("exit_code", "none"),
        ("exit_code", "0"),
        ("exit_code", "2"),
        ("exit_code", "76"),
        ("exit_code", "137"),
        ("exit_code", "255"),
        ("exit_code", "-1"),
        ("exit_code", "-255"),
        ("incident_ref", "HX-7Q2M9KDA"),
        ("incident_ref", "HX-0000000Z"),
        ("incident_ref", "HX-ABCDEFGH"),
        ("incident_ref", "HX-JKMNPQRS"),
        ("incident_ref", "HX-TVWXYZ00"),
    ],
)
def test_valid_harness_correlation_tags_are_forwarded(key, value):
    event = {"tags": {key: value, "component": "celery"}}
    sentry._scrub_trace_and_tags(event)
    assert event["tags"] == {"component": "celery", key: value}


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("attribution", "PLATFORM_INTERNAL"),
        ("attribution", "platform_internal\n"),
        ("attribution", "platform_internal "),
        ("attribution", ""),
        ("attribution", None),
        ("attribution", True),
        ("attribution", 1),
        ("attribution", b"platform_internal"),
        ("attribution", ["platform_internal"]),
        ("code", "INTERNAL_ERROR"),
        ("code", "internal-error"),
        ("code", "internal_error\n"),
        ("code", "check_broken"),
        ("code", "authoring_runtime_validation_failed"),
        ("code", "user@example.com"),
        ("code", "x" * 10_000),
        ("exit_code", 2),
        ("exit_code", True),
        ("exit_code", False),
        ("exit_code", "True"),
        ("exit_code", "None"),
        ("exit_code", "2.0"),
        ("exit_code", "+2"),
        ("exit_code", "02"),
        ("exit_code", "-0"),
        ("exit_code", "256"),
        ("exit_code", "-256"),
        ("exit_code", " 2"),
        ("exit_code", "2\n"),
        ("exit_code", "0x2"),
        ("exit_code", "²"),
        ("exit_code", "١"),
        ("exit_code", "0" * 65),
        ("incident_ref", "hx-7q2m9kda"),
        ("incident_ref", "HX-7q2m9kda"),
        ("incident_ref", "HX-7Q2M9KD"),
        ("incident_ref", "HX-7Q2M9KDA9"),
        ("incident_ref", "HX-7Q2M9KDI"),
        ("incident_ref", "HX-7Q2M9KDL"),
        ("incident_ref", "HX-7Q2M9KDO"),
        ("incident_ref", "HX-7Q2M9KDU"),
        ("incident_ref", "HX-OLD12345"),
        ("incident_ref", "HX-7Q2M9KDA\n"),
        ("incident_ref", " HX-7Q2M9KDA"),
        ("incident_ref", "HX_7Q2M9KDA"),
        ("incident_ref", "XX-7Q2M9KDA"),
        ("incident_ref", "HX-７Ｑ２Ｍ９ＫＤＡ"),
        ("incident_ref", "HX-" + "A" * 64),
        ("incident_ref", None),
        ("incident_ref", MARKER),
        ("job_id", _VALID_JOB_ID),
        ("attempt_id", _VALID_ATTEMPT_ID),
    ],
)
def test_malformed_harness_correlation_tags_are_dropped(key, bad):
    event = {"tags": {key: bad, "component": "celery"}}
    sentry._scrub_trace_and_tags(event)
    assert event["tags"] == {"component": "celery"}


def test_harness_correlation_rejects_str_and_dict_subclasses():
    class _StrSub(str):
        pass

    class _DictSub(dict):
        pass

    event = {
        "tags": {
            "component": "celery",
            "attribution": _StrSub("platform_internal"),
            "code": _StrSub("internal_error"),
            "exit_code": _StrSub("2"),
            "incident_ref": _StrSub(_VALID_INCIDENT_REF),
        },
        "extra": {
            "job_id": _StrSub(_VALID_JOB_ID),
            "attempt_id": _StrSub(_VALID_ATTEMPT_ID),
            "count": 1,
        },
    }
    sentry._scrub_trace_and_tags(event)
    sentry._scrub_extra(event, grpc_logger=False)
    assert event["tags"] == {"component": "celery"}
    assert event["extra"] == {"count": 1}

    sub_event = {
        "tags": _DictSub(
            {
                "component": "celery",
                "attribution": "platform_internal",
                "incident_ref": _VALID_INCIDENT_REF,
            }
        ),
        "extra": _DictSub({"job_id": _VALID_JOB_ID, "attempt_id": _VALID_ATTEMPT_ID}),
    }
    sentry._scrub_trace_and_tags(sub_event)
    sentry._scrub_extra(sub_event, grpc_logger=False)
    assert sub_event["tags"] == {}
    assert sub_event["extra"] == {}


@pytest.mark.parametrize(
    "bad",
    [
        uuid.UUID(_VALID_JOB_ID),
        _VALID_JOB_ID.upper(),
        _VALID_JOB_ID.replace("-", ""),
        f"{{{_VALID_JOB_ID}}}",
        f"urn:uuid:{_VALID_JOB_ID}",
        f"{_VALID_JOB_ID}\n",
        _VALID_JOB_ID[:-1],
        f"{_VALID_JOB_ID}0",
        f"{_VALID_JOB_ID}{'a' * 32}",
        "123e4567-e89b-42d3-a456-42661417400g",
        "user@example.com",
        None,
        1,
        True,
        MARKER,
    ],
)
@pytest.mark.parametrize("key", ["job_id", "attempt_id"])
def test_harness_correlation_extra_accepts_only_canonical_uuids(key, bad):
    event = {
        "extra": {
            "job_id": _VALID_JOB_ID,
            "attempt_id": _VALID_ATTEMPT_ID,
            key: bad,
            "count": 3,
            "input_tokens": 11,
            "incident_ref": _VALID_INCIDENT_REF,
            "attribution": "platform_internal",
            "code": "internal_error",
            "note": MARKER,
        }
    }
    sentry._scrub_extra(event, grpc_logger=False)
    other = "attempt_id" if key == "job_id" else "job_id"
    other_val = _VALID_ATTEMPT_ID if key == "job_id" else _VALID_JOB_ID
    assert event["extra"] == {
        other: other_val,
        "count": 3,
        "input_tokens": 11,
    }


def test_non_dict_extra_becomes_empty_dict():
    event = {"extra": ["not-a-dict"]}
    sentry._scrub_extra(event, grpc_logger=False)
    assert event["extra"] == {}


def test_diagnostic_fields_do_not_forward_harness_correlation_ids():
    fields = sentry._diagnostic_fields(
        {
            "job_id": _VALID_JOB_ID,
            "attempt_id": _VALID_ATTEMPT_ID,
            "incident_ref": _VALID_INCIDENT_REF,
            "count": 2,
        },
        grpc_logger=False,
    )
    assert fields == {"count": 2}


def test_scrub_event_is_idempotent_for_harness_correlation_fields():
    event = {
        "message": "Sandbox lost",
        "tags": {
            "component": "celery",
            "attribution": "platform_internal",
            "code": "internal_error",
            "exit_code": "2",
            "incident_ref": _VALID_INCIDENT_REF,
            "leaked": MARKER,
        },
        "extra": {
            "job_id": _VALID_JOB_ID,
            "attempt_id": _VALID_ATTEMPT_ID,
            "count": 1,
            "leaked": MARKER,
        },
    }
    sentry._scrub_event(event)
    snapshot_tags = dict(event["tags"])
    snapshot_extra = dict(event["extra"])
    sentry._scrub_event(event)
    assert event["tags"] == snapshot_tags
    assert event["extra"] == snapshot_extra
    assert snapshot_tags == {
        "component": "celery",
        "attribution": "platform_internal",
        "code": "internal_error",
        "exit_code": "2",
        "incident_ref": _VALID_INCIDENT_REF,
    }
    assert snapshot_extra == {
        "job_id": _VALID_JOB_ID,
        "attempt_id": _VALID_ATTEMPT_ID,
        "count": 1,
    }


def test_over_budget_span_list_keeps_a_bounded_prefix(monkeypatch):
    monkeypatch.setattr(sentry, "_MAX_ITEMS", 2)
    with sentry_capture(
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
    ) as transport:
        with sentry_sdk.start_transaction(name="process job", op="task"):
            for _ in range(3):
                with sentry_sdk.start_span(op="task.read", description=MARKER):
                    pass
        sentry_sdk.capture_message("next diagnostic")
        transaction, following = transport.envelopes
        [item] = transaction.items
        assert item.headers["type"] == "transaction"
        assert item.payload.json["transaction"] == "process job"
        assert [s["op"] for s in item.payload.json["spans"]] == ["task.read"] * 2
        assert transport.events[0]["message"] == "next diagnostic"
        assert MARKER.encode() not in transaction.serialize()
        assert MARKER.encode() not in following.serialize()


@pytest.mark.parametrize("key", ["trace_id", "span_id"])
def test_zero_root_id_rejects_transaction(key):
    with sentry_capture(
        PayloadBoundsIntegration(),
        before_send_transaction=sentry._before_send_transaction,
    ) as transport:
        trace = {"trace_id": "a" * 32, "span_id": "b" * 16}
        trace[key] = "0" * len(trace[key])
        result = sentry_sdk.capture_event(
            {
                "type": "transaction",
                "transaction": "process job",
                "contexts": {"trace": trace},
            }
        )
        assert result is None
        assert not transport.envelopes


def test_zero_optional_span_and_sampling_ids_are_not_forwarded():
    span = sentry._span_structure(
        {
            "parent_span_id": "0" * 16,
            "dynamic_sampling_context": {"trace_id": "0" * 32, "sampled": "true"},
        }
    )
    assert span == {}


def test_profile_and_transaction_share_trace_despite_over_budget_context():
    with sentry_capture(
        PayloadBoundsIntegration(),
        before_send_transaction=sentry._before_send_transaction,
        traces_sample_rate=1.0,
        profiles_sample_rate=1.0,
    ) as transport:
        with sentry_sdk.start_transaction(name="process job", op="task") as txn:
            txn.set_context("error", {"details": [MARKER] * (sentry._MAX_ITEMS + 1)})
            # A short transaction may finish before the SDK takes two samples.
            # Wait for real samples rather than bypassing Profile.valid().
            profile = sentry_sdk.get_isolation_scope().profile
            assert profile is not None and profile.sampled
            deadline = time.monotonic() + 5
            while profile.unique_samples < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert profile.unique_samples >= 2

        [envelope] = transport.envelopes
        items = {item.headers["type"]: item.payload.json for item in envelope.items}
        event = items["transaction"]
        trace = event["contexts"]["trace"]
        assert trace["trace_id"] == txn.trace_id
        assert trace["span_id"] == txn.span_id
        assert "error" not in event["contexts"]
        assert envelope.headers["trace"]["sampled"] == "true"
        assert envelope.headers["trace"]["sample_rate"] == "1.0"
        [linked] = items["profile"]["transactions"]
        assert linked["id"] == event["event_id"]
        assert linked["trace_id"] == txn.trace_id
        assert items["profile"]["profile"]["samples"]
        assert MARKER.encode() not in envelope.serialize()


def test_parameterized_log_entries_preserve_the_template_not_the_rendering():
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        include_local_variables=False,
    ) as transport:
        logger = logging.getLogger(LOGGER)
        logger.error("%s stopped after %d retries", "GET", 3)
        logger.error("job stopped: %s", MARKER)
        sentry_sdk.capture_message("next diagnostic")

        safe, unsafe, following = transport.events
        assert safe["logentry"] == {
            "message": "%s stopped after %d retries",
            "params": ["GET", 3],
        }
        assert unsafe["logentry"] == {
            "message": "job stopped: %s",
            "params": [sentry._REDACTED],
        }
        for event in (safe, unsafe):
            assert event["logger"] == LOGGER
            assert event["level"] == "error"
        assert following["message"] == "next diagnostic"
        assert len(transport.envelopes) == 3
        assert all(MARKER.encode() not in e.serialize() for e in transport.envelopes)


def test_usage_log_templates_only_retain_validated_count_arguments():
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        include_local_variables=False,
    ) as transport:
        logger = logging.getLogger(LOGGER)
        logger.error("job failed input_tokens=%d", 17)
        logger.error("job %s failed output_tokens=%d", MARKER, 23)
        # Python logging rejects a string for %d before Sentry sees the record.
        # Exercise the same SDK hook with an inconsistent structured log entry.
        sentry_sdk.capture_event(
            {"logentry": {"message": "job failed input_tokens=%d", "params": [MARKER]}}
        )
        logger.error("job failed input_tokens=%s", MARKER)
        sentry_sdk.capture_message("next diagnostic")

        count, mixed, malformed, wrong_placeholder, following = transport.events
        assert count["logentry"] == {
            "message": "job failed input_tokens=%d",
            "params": [17],
        }
        assert mixed["logentry"] == {
            "message": "job %s failed output_tokens=%d",
            "params": [sentry._REDACTED, 23],
        }
        for event in (malformed, wrong_placeholder):
            assert event["logentry"] == {"message": sentry._REDACTED}
        assert following["message"] == "next diagnostic"
        assert all(MARKER.encode() not in e.serialize() for e in transport.envelopes)


def test_log_templates_with_a_bearer_value_are_not_retained():
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        include_local_variables=False,
    ) as transport:
        logger = logging.getLogger(LOGGER)
        logger.error(f"retry with Bearer {MARKER}: %s", "GET")
        # The usage-count path re-checks only the template's literal text.
        logger.error(f"job Bearer {MARKER} input_tokens=%d", 17)
        logger.error("standard-bearer of the release stopped: %s", "GET")
        sentry_sdk.capture_message("next diagnostic")

        plain, counted, ordinary, following = transport.events
        for event in (plain, counted):
            assert event["logentry"] == {"message": sentry._REDACTED}
            assert event["logger"] == LOGGER
        assert ordinary["logentry"] == {
            "message": "standard-bearer of the release stopped: %s",
            "params": ["GET"],
        }
        assert following["message"] == "next diagnostic"
        assert len(transport.envelopes) == 4
        assert all(MARKER.encode() not in e.serialize() for e in transport.envelopes)


def test_formatted_only_entry_keeps_the_logger_and_level():
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.add_breadcrumb(category="job", message=MARKER)
        sentry_sdk.capture_event(
            {
                "logger": LOGGER,
                "level": "error",
                "logentry": {"formatted": MARKER},
            }
        )
        sentry_sdk.capture_message("next diagnostic")
        first, second = transport.events
        assert first["logger"] == LOGGER
        assert first["level"] == "error"
        assert first["logentry"] == {"message": sentry._REDACTED}
        assert second["message"] == "next diagnostic"
        assert MARKER not in json.dumps(transport.events)


def test_uninspectable_arguments_are_not_rendered():
    calls = []

    class Uninspectable:
        def __str__(self):
            calls.append("render")
            return MARKER

        __repr__ = __str__

    production_hook = sentry._get_before_send()

    def inject_after_sdk_normalization(event, hint):
        if event.get("message") == "first diagnostic":
            event["logentry"] = {"message": "job %s", "params": [Uninspectable()]}
            event["extra"] = {"detail": Uninspectable()}
        return production_hook(event, hint)

    with sentry_capture(before_send=inject_after_sdk_normalization) as transport:
        sentry_sdk.capture_message("first diagnostic")
        sentry_sdk.capture_message("next diagnostic")
        first, second = transport.events
        assert first["logentry"] == {"message": "job %s", "params": [sentry._REDACTED]}
        assert second["message"] == "next diagnostic"
        assert MARKER not in json.dumps(transport.events)
        assert calls == []


@pytest.mark.parametrize(
    "event_name",
    [
        "omega_host_events_channel_misconfigured",
        "omega_host_events_delivery_failed",
        "omega_host_events_backlog",
        "omega_host_purge_overdue",
    ],
)
def test_host_events_relay_events_keep_titles_and_safe_diagnostics(
    monkeypatch, event_name
):
    relay_logger = logging.getLogger("accounts.host_events.relay")
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "https://public@example.test/1")
    renderer = sentry.with_sentry_log_fields(
        lambda _logger, _method, event_dict: json.dumps(event_dict)
    )
    args, kwargs = renderer(
        relay_logger,
        "error",
        {
            "event": event_name,
            "problem": "secret_file_unreadable",
            "backlog_seconds": 1200,
            "errors": [MARKER],
            "url": f"https://user:pass@ee.invalid/{MARKER}",
        },
    )

    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        PayloadBoundsIntegration(),
        event_scrubber=sentry._event_scrubber(),
        include_local_variables=False,
    ) as transport:
        relay_logger.error(
            {
                "event": event_name,
                "problem": "url_missing",
                "backlog_seconds": 900,
                "detail": MARKER,
            }
        )
        relay_logger.error(args[0], **kwargs)

    direct_event, worker_event = transport.events
    assert direct_event["logentry"] == {"message": event_name}
    assert direct_event["extra"] == {"problem": "url_missing", "backlog_seconds": 900}
    assert worker_event["logentry"] == {"message": event_name}
    assert worker_event["extra"] == {
        "problem": "secret_file_unreadable",
        "backlog_seconds": 1200,
    }
    assert MARKER not in json.dumps(transport.events)


@pytest.mark.parametrize(
    "bad_problem",
    [
        MARKER,
        "https://user:pass@ee.internal/host/events",
        "Bearer top-secret-token",
        "/run/secrets/omega.key",
        "Port could not be cast to integer value as 'bad'",
        "arbitrary_unknown_code",
        "",
        123,
        None,
    ],
)
def test_host_events_problem_allowlist_drops_unknown_and_unsafe_values(
    monkeypatch, bad_problem
):
    relay_logger = logging.getLogger("accounts.host_events.relay")
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "https://public@example.test/1")
    renderer = sentry.with_sentry_log_fields(
        lambda _logger, _method, event_dict: json.dumps(event_dict)
    )
    args, kwargs = renderer(
        relay_logger,
        "error",
        {
            "event": "omega_host_events_channel_misconfigured",
            "problem": bad_problem,
            "backlog_seconds": -5,
        },
    )
    assert "problem" not in kwargs["extra"][sentry._WORKER_LOG_FIELDS]
    assert "backlog_seconds" not in kwargs["extra"][sentry._WORKER_LOG_FIELDS]

    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        PayloadBoundsIntegration(),
        event_scrubber=sentry._event_scrubber(),
        include_local_variables=False,
    ) as transport:
        relay_logger.error(
            {
                "event": "omega_host_events_channel_misconfigured",
                "problem": bad_problem,
            }
        )
        relay_logger.error(args[0], **kwargs)

    assert len(transport.events) == 2
    for captured in transport.events:
        assert captured["logentry"] == {
            "message": "omega_host_events_channel_misconfigured"
        }
        assert captured.get("extra", {}) == {}
    assert MARKER not in json.dumps(transport.events)


def test_host_events_problem_rejects_str_subclass_and_is_idempotent():
    class _ProblemSubclass(str):
        pass

    fields = sentry._diagnostic_fields(
        {"problem": _ProblemSubclass("url_missing"), "backlog_seconds": True},
        grpc_logger=False,
    )
    assert fields == {}
    event = {
        "logger": "accounts.host_events.relay",
        "logentry": {"message": "omega_host_events_channel_misconfigured"},
        "extra": {
            "problem": "secret_file_unreadable",
            "backlog_seconds": 900,
            "leaked": MARKER,
        },
    }
    sentry._scrub_event(event)
    snapshot = dict(event["extra"])
    sentry._scrub_event(event)
    assert event["extra"] == snapshot
    assert snapshot == {"problem": "secret_file_unreadable", "backlog_seconds": 900}


def test_host_events_problem_codes_match_config_literals():
    config_path = (
        Path(__file__).resolve().parents[2] / "accounts" / "host_events" / "config.py"
    )
    tree = ast.parse(config_path.read_text(encoding="utf-8"), filename=str(config_path))
    config_codes = {
        node.exc.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == "ValueError"
        and node.exc.args
        and isinstance(node.exc.args[0], ast.Constant)
        and isinstance(node.exc.args[0].value, str)
    }
    assert config_codes == sentry._HOST_EVENTS_PROBLEM_CODES
