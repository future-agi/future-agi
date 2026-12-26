"""Provider recording-disabled sentinels must not reach the scanner judge."""

from ee.agenthub.trace_scanner.compress import (
    build_trace_payload,
    is_provider_sentinel,
    structural_prefilter_with_ids,
    unwrap_output,
)
from ee.agenthub.trace_scanner.scanner import _trace_has_captured_content


def _span(sid, name, inp="", out="", status="Unset", kind="LLM"):
    attrs = {}
    if inp:
        attrs["input.value"] = inp
    if out:
        attrs["output.value"] = out
    if kind:
        attrs["span.kind"] = kind
    return {
        "span_id": sid,
        "span_name": name,
        "status_code": status,
        "span_attributes": attrs,
        "child_spans": [],
    }


def test_is_provider_sentinel_matches_exact_and_json_quoted_only():
    assert is_provider_sentinel("rawRecordingUploadDisabled") is True
    assert is_provider_sentinel("  rawRecordingUploadDisabled  ") is True
    assert is_provider_sentinel('"rawRecordingUploadDisabled"') is True
    assert is_provider_sentinel("RAWRECORDINGUPLOADDISABLED") is True
    assert is_provider_sentinel("") is False
    assert is_provider_sentinel(None) is False
    assert (
        is_provider_sentinel("The setting rawRecordingUploadDisabled was mentioned.")
        is False
    )


def test_unwrap_output_returns_empty_for_provider_sentinel():
    assert unwrap_output("rawRecordingUploadDisabled") == ""
    assert unwrap_output('"rawRecordingUploadDisabled"') == ""


def test_build_trace_payload_strips_provider_sentinel_fields():
    sentinel_only = _span(
        "s-sentinel",
        "voice.recording",
        inp="rawRecordingUploadDisabled",
        out='"rawRecordingUploadDisabled"',
    )
    mixed = _span(
        "s-mixed",
        "agent.turn",
        inp="What is my order status?",
        out="rawRecordingUploadDisabled",
    )
    real = _span(
        "s-real",
        "agent.reply",
        inp="What is my order status?",
        out="Your order #42 is out for delivery.",
    )
    trace = {"trace_id": "t-sentinel", "spans": [sentinel_only, mixed, real]}
    payload = build_trace_payload(trace, structural_prefilter_with_ids(trace))

    span_by_id = {s["id"]: s for s in payload["spans"]}
    assert "s-sentinel" not in span_by_id
    assert span_by_id["s-mixed"]["in"] == "What is my order status?"
    assert span_by_id["s-mixed"]["out"] == ""
    assert span_by_id["s-real"]["out"] == "Your order #42 is out for delivery."


def test_trace_has_captured_content_ignores_provider_sentinels():
    sentinel_trace = {
        "trace_id": "t-only-sentinel",
        "spans": [
            _span(
                "s1",
                "call.root",
                inp="rawRecordingUploadDisabled",
                out='"rawRecordingUploadDisabled"',
            )
        ],
    }
    assert _trace_has_captured_content(sentinel_trace) is False

    real_trace = {
        "trace_id": "t-with-real",
        "spans": [
            _span("s1", "call.root", inp="rawRecordingUploadDisabled", out="Hello"),
        ],
    }
    assert _trace_has_captured_content(real_trace) is True
