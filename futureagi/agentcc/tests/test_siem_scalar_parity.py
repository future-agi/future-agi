"""SIEM export's scalar sanitizer and org redactor against the gateway's.

siem_scalar ports the gateway's span scalar sanitizer (telemetry.SanitizeText)
and siem_redactor the org privacy redactor it applies (tenant.Store.Redactor).
Their decisions may redact more than the gateway's, never less. The parity
test reads the gateway's own decisions, dumped by the Go test
TestSIEMScalarCorpusExport (AGENTCC_SIEM_CORPUS_OUT) over the G16 frozen
corpus, its carriers and a seeded fuzz set; it runs where that dump is given
(AGENTCC_SIEM_CORPUS) and writes only counts and names
(AGENTCC_SIEM_PARITY_OUT).
"""

import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentcc.models.siem import (
    STREAM_AUDIT_EVENTS,
    STREAM_SPANS,
    AgentccSIEMDestination,
)
from agentcc.services import (
    siem_delivery,
    siem_hec,
    siem_payloads,
    siem_redactor,
    siem_scalar,
    siem_signing,
)
from agentcc.services.credential_manager import encrypt_token
from agentcc.tests.siem_privacy_corpus import OPAQUE

CORPUS = os.environ.get("AGENTCC_SIEM_CORPUS", "")
PARITY_OUT = os.environ.get("AGENTCC_SIEM_PARITY_OUT", "")
REDACTED = siem_scalar.REDACTED


def _redactor(privacy):
    return siem_redactor.from_privacy(privacy)


def test_org_redactor_follows_the_gateway_store():
    cust = [{"name": "cust", "pattern": "CUST-[0-9]+"}]
    assert _redactor(None).redacts("CUST-1") is False
    assert _redactor({}).redacts("CUST-1") is False
    assert _redactor({"mode": "full"}).redacts("anything") is False  # not enabled
    assert _redactor({"enabled": False, "mode": "full"}).redacts("x") is False
    assert _redactor({"enabled": True, "mode": "full"}).redacts("researcher") is True
    assert _redactor({"enabled": True, "mode": "none"}).redacts("CUST-1") is False
    patterns = _redactor({"enabled": True, "mode": "patterns", "redact_patterns": cust})
    assert patterns.redacts("CUST-424242") and not patterns.redacts("researcher")
    # An empty mode is patterns, as the gateway's store builds it.
    assert _redactor({"enabled": True, "redact_patterns": cust}).redacts("CUST-9")
    assert _redactor({"Enabled": True, "Mode": "full"}).redacts("x")
    assert _redactor({"enabled": True, "redactPatterns": cust}).redacts("CUST-9")
    skipped = [None, {"name": "empty", "pattern": ""}, {"name": "none"}]
    assert not _redactor({"enabled": True, "redact_patterns": skipped}).redacts(
        "researcher"
    )


@pytest.mark.parametrize(
    "privacy",
    [
        {"enabled": True, "mode": "strict"},
        {"enabled": True, "mode": 3},
        {"enabled": "yes", "mode": "patterns", "redact_patterns": "CUST"},
        {"enabled": True, "redact_patterns": [{"name": "bad", "pattern": "(unclosed"}]},
        {
            "enabled": True,
            "redact_patterns": [{"name": "posix", "pattern": "[[:alpha:]]"}],
        },
        {"enabled": True, "redact_patterns": [{"name": "class", "pattern": "\\pL+"}]},
        {"enabled": True, "redact_patterns": ["CUST-[0-9]+"]},
        {"enabled": True, "redact_patterns": [{"pattern": 7}]},
        ["enabled"],
    ],
)
def test_org_redactor_fails_closed_where_python_cannot_match_re2(privacy):
    assert _redactor(privacy).redacts("researcher") is True


def test_sanitizer_matches_the_gateway_scalar_fixtures():
    for value in (
        "tool_call_01",
        "researcher",
        "run_R1",
        "up",
        "tools/call",
        "2025-11-25",
        "-32603",
        "agentcc-gateway",
        "alpha.beta:read",
        "42",
    ):
        assert siem_scalar.sanitize(value) == value
    unapproved = (
        "researcher\n",
        "a" * 257,
        "name with spaces",
        "password:" + OPAQUE,
        "clientSecret:" + OPAQUE,
        "X_Auth_42:" + OPAQUE,
        "https://service.invalid/path",
    )
    # Indexes only: a failure message never carries a synthetic credential.
    kept = [i for i, v in enumerate(unapproved) if siem_scalar.sanitize(v) != REDACTED]
    assert kept == []


def test_sanitizer_applies_the_redactor_last():
    full = _redactor({"enabled": True, "mode": "full"})
    assert siem_scalar.sanitize("researcher", full) == REDACTED
    assert siem_scalar.sanitize("", full) == ""
    assert siem_payloads.scalar("researcher", full) == REDACTED


@pytest.mark.skipif(not CORPUS, reason="needs the gateway's dump (AGENTCC_SIEM_CORPUS)")
def test_never_keeps_what_the_gateway_redacts():
    with open(CORPUS) as fh:
        dump = json.load(fh)
    redactors = {
        name: _redactor(privacy) for name, privacy in dump["redactors"].items()
    }
    missed: list[str] = []
    over: dict[str, list[str]] = {}
    for fixture in dump["fixtures"]:
        value = fixture["value"]
        for name, gateway in fixture["gateway"].items():
            ours = siem_scalar.sanitize(value, redactors.get(name))
            if gateway != value and ours == value:
                missed.append(f"{fixture['group']}/{fixture['name']}/{name}")
            elif gateway == value and ours != value:
                over.setdefault(name, []).append(
                    f"{fixture['group']}/{fixture['name']}"
                )
    summary = {
        "fixtures": len(dump["fixtures"]),
        "redactors": sorted(redactors),
        "gateway_redacts_siem_keeps": missed,
        "siem_redacts_gateway_keeps_counts": {k: len(v) for k, v in over.items()},
        "siem_redacts_gateway_keeps": {k: v[:50] for k, v in over.items()},
    }
    if PARITY_OUT:
        with open(PARITY_OUT, "w") as fh:
            json.dump(summary, fh, indent=2, sort_keys=True)
    assert len(dump["fixtures"]) > 1000
    assert missed == []


def _sample_tool_call_row(**overrides):
    fields = {
        "event_id": "evt-1",
        "tool_call_id": "call-1",
        "request_id": "req-1",
        "started_at": datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC),
        "organization_id": "org-tenant-secret-42",
        "api_key_id": "key-1",
        "principal_kind": "api_key",
        "virtual_server_id": "vs-1",
        "server_id": "srv-1",
        "tool": "search",
        "upstream_tool": "search",
        "tool_revision": "rev-1",
        "via": "mcp",
        "protocol_version": "2025-11-25",
        "session_hash": "a" * 64,
        "agent_id": "agent-1",
        "agent_run_id": "run-1",
        "agent_step": "step-1",
        "outcome": "success",
        "is_error": False,
        "error_class": "",
        "error_origin": "",
        "error_code": "",
        "approval_id": "",
        "latency_ms": 45,
        "upstream_latency_ms": 30,
        "gateway_overhead_ms": 15,
        "bytes_in": 128,
        "bytes_out": 256,
        "billing_mode": "managed",
        "credential_type": "managed",
        "credential_source": "platform",
        "upstream_cost_micros": 4000,
        "billed_cost_micros": 5000,
        "dispatched": True,
        "budget_scope": "workspace",
        "content_mode": "metadata",
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _sink_requests(row, redactor=None):
    now = row.started_at
    webhook_secret = encrypt_token(siem_signing.new_signing_secret())
    hec_token = encrypt_token("hec-token-value")
    otlp_secret = encrypt_token("otlp-api-key")
    sinks = {
        "hec": (
            SimpleNamespace(
                kind=AgentccSIEMDestination.Kind.HEC,
                url="https://splunk.example.com:8088/services/collector/event",
                encrypted_secret=hec_token,
                auth_header="",
            ),
            STREAM_AUDIT_EVENTS,
        ),
        "otlp_spans": (
            SimpleNamespace(
                kind=AgentccSIEMDestination.Kind.OTLP_HTTP,
                url="https://otel.example.com",
                encrypted_secret=otlp_secret,
                auth_header="X-Api-Key",
            ),
            STREAM_SPANS,
        ),
        "otlp_logs": (
            SimpleNamespace(
                kind=AgentccSIEMDestination.Kind.OTLP_HTTP,
                url="https://otel.example.com",
                encrypted_secret=otlp_secret,
                auth_header="X-Api-Key",
            ),
            STREAM_AUDIT_EVENTS,
        ),
        "webhook_audit": (
            SimpleNamespace(
                kind=AgentccSIEMDestination.Kind.WEBHOOK,
                url="https://siem.example.com/audit",
                encrypted_secret=webhook_secret,
                auth_header="",
            ),
            STREAM_AUDIT_EVENTS,
        ),
        "webhook_spans": (
            SimpleNamespace(
                kind=AgentccSIEMDestination.Kind.WEBHOOK,
                url="https://siem.example.com/spans",
                encrypted_secret=webhook_secret,
                auth_header="",
            ),
            STREAM_SPANS,
        ),
    }
    bodies = {}
    for name, (destination, stream) in sinks.items():
        delivery = SimpleNamespace(
            id=f"deliv-{name}",
            stream=stream,
            organization_id=row.organization_id,
        )
        _, raw, _ = siem_delivery._request(destination, delivery, [row], now, redactor)
        bodies[name] = raw.decode("utf-8")
    return bodies


def _attr_map(attributes):
    return {attr["key"]: attr["value"] for attr in attributes}


def test_audit_and_otlp_payloads_omit_internal_billing_only_field():
    row = _sample_tool_call_row()
    disallowed_field = "markup" + "_micros"
    disallowed_attr = "mcp." + disallowed_field

    events = siem_payloads.audit_events([row])
    assert len(events) == 1
    assert disallowed_field not in events[0]
    assert "upstream_cost_micros" not in events[0]
    assert "billed_cost_micros" not in events[0]
    assert events[0]["paid_cost_micros"] == 5000

    span_payload = siem_payloads.spans([row])
    spans = span_payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert spans
    for span in spans:
        attrs = _attr_map(span["attributes"])
        assert disallowed_attr not in attrs
        assert "mcp.upstream_cost_micros" not in attrs
        assert "mcp.billed_cost_micros" not in attrs
        assert attrs["mcp.paid_cost_micros"] == {"intValue": "5000"}
        assert attrs["agentcc.cost_usd"] == {"doubleValue": 0.005}

    log_payload = siem_payloads.logs([row], row.started_at)
    records = log_payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    assert len(records) == 1
    log_attrs = _attr_map(records[0]["attributes"])
    assert f"agentcc.{disallowed_field}" not in log_attrs
    assert "agentcc.upstream_cost_micros" not in log_attrs
    assert "agentcc.billed_cost_micros" not in log_attrs
    assert log_attrs["agentcc.paid_cost_micros"] == {"intValue": "5000"}


def test_hec_encode_events_redacts_tenant_identifier_when_privacy_redactor_active():
    row = _sample_tool_call_row()
    full = _redactor({"enabled": True, "mode": "full"})

    raw = siem_hec.encode_events([row], full)
    text = raw.decode("utf-8")
    decoded = json.loads(text)
    assert "org-tenant-secret-42" not in text
    assert decoded["event"]["organization_id"] == REDACTED
    assert "markup" + "_micros" not in decoded["event"]
    assert "upstream_cost_micros" not in decoded["event"]
    assert "4000" not in text
    assert decoded["event"]["paid_cost_micros"] == 5000


@pytest.mark.parametrize("billed", [5678, 0])
def test_credits_row_exports_only_paid_cost_on_all_five_sinks(billed):
    provider_cost = 4321
    difference = billed - provider_cost
    removed_billing_field = "mark" + "up_micros"
    row = _sample_tool_call_row(
        billing_mode="managed",
        credential_type="managed",
        credential_source="platform",
        upstream_cost_micros=provider_cost,
        billed_cost_micros=billed,
    )
    setattr(row, removed_billing_field, max(difference, 0))
    bodies = _sink_requests(row)
    assert set(bodies) == {
        "hec",
        "otlp_spans",
        "otlp_logs",
        "webhook_audit",
        "webhook_spans",
    }

    for sink_name, text in bodies.items():
        assert removed_billing_field not in text, sink_name
        assert "upstream_cost_micros" not in text, sink_name
        assert "billed_cost_micros" not in text, sink_name
        assert str(provider_cost) not in text, sink_name
        assert f"{provider_cost / 1e6:.6f}" not in text, sink_name
        if difference > 0:
            assert str(difference) not in text, sink_name

    hec_event = json.loads(bodies["hec"])["event"]
    assert hec_event["paid_cost_micros"] == billed

    webhook_event = json.loads(bodies["webhook_audit"])["events"][0]
    assert webhook_event["paid_cost_micros"] == billed

    otlp_log_record = json.loads(bodies["otlp_logs"])["resourceLogs"][0]["scopeLogs"][
        0
    ]["logRecords"][0]
    assert _attr_map(otlp_log_record["attributes"])["agentcc.paid_cost_micros"] == {
        "intValue": str(billed)
    }

    for span_sink in ("otlp_spans", "webhook_spans"):
        payload = json.loads(bodies[span_sink])
        otlp = payload["otlp"] if span_sink == "webhook_spans" else payload
        spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 2
        for span in spans:
            attrs = _attr_map(span["attributes"])
            assert attrs["mcp.paid_cost_micros"] == {"intValue": str(billed)}
            assert attrs["agentcc.cost_usd"] == {"doubleValue": billed / 1e6}


def test_byok_row_exports_provider_price_as_paid_cost_on_all_five_sinks():
    row = _sample_tool_call_row(
        billing_mode="byok",
        credential_type="byok",
        credential_source="org_shared",
        upstream_cost_micros=3210,
        billed_cost_micros=0,
    )
    bodies = _sink_requests(row)

    for sink_name, text in bodies.items():
        assert "upstream_cost_micros" not in text, sink_name
        assert "billed_cost_micros" not in text, sink_name

    assert json.loads(bodies["hec"])["event"]["paid_cost_micros"] == 3210
    assert json.loads(bodies["webhook_audit"])["events"][0]["paid_cost_micros"] == 3210
    log_attrs = _attr_map(
        json.loads(bodies["otlp_logs"])["resourceLogs"][0]["scopeLogs"][0][
            "logRecords"
        ][0]["attributes"]
    )
    assert log_attrs["agentcc.paid_cost_micros"] == {"intValue": "3210"}

    for span_sink in ("otlp_spans", "webhook_spans"):
        payload = json.loads(bodies[span_sink])
        otlp = payload["otlp"] if span_sink == "webhook_spans" else payload
        for span in otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]:
            attrs = _attr_map(span["attributes"])
            assert attrs["mcp.paid_cost_micros"] == {"intValue": "3210"}
            assert attrs["agentcc.cost_usd"] == {"doubleValue": 0.00321}


@pytest.mark.parametrize(
    "overrides, expected",
    [
        (
            {
                "billing_mode": "managed",
                "credential_type": "",
                "credential_source": "",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5000,
            },
            5000,
        ),
        (
            {
                "billing_mode": "credits",
                "credential_type": "",
                "credential_source": "",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5000,
            },
            5000,
        ),
        (
            {
                "billing_mode": "",
                "credential_type": "managed",
                "credential_source": "",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 0,
            },
            0,
        ),
        (
            {
                "billing_mode": "",
                "credential_type": "managed_vendor",
                "credential_source": "",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5500,
            },
            5500,
        ),
        (
            {
                "billing_mode": "",
                "credential_type": "",
                "credential_source": "managed",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5200,
            },
            5200,
        ),
        (
            {
                "billing_mode": "",
                "credential_type": "",
                "credential_source": "platform",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5300,
            },
            5300,
        ),
        (
            {
                "server_id": "fagi.exa",
                "billing_mode": "",
                "credential_type": "",
                "credential_source": "",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 5400,
            },
            5400,
        ),
        (
            {
                "server_id": "fagi.exa",
                "billing_mode": "byok",
                "credential_type": "byok",
                "credential_source": "org_shared",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": 0,
            },
            4000,
        ),
        (
            {
                "billing_mode": "byok",
                "credential_type": "none",
                "credential_source": "user",
                "upstream_cost_micros": 2500,
                "billed_cost_micros": 0,
            },
            2500,
        ),
        (
            {
                "billing_mode": "managed",
                "upstream_cost_micros": 4000,
                "billed_cost_micros": -50,
            },
            0,
        ),
        (
            {
                "billing_mode": "byok",
                "credential_type": "byok",
                "credential_source": "user",
                "upstream_cost_micros": None,
                "billed_cost_micros": 0,
            },
            0,
        ),
    ],
)
def test_paid_cost_micros_matches_managed_credits_and_own_key_rules(
    overrides, expected
):
    row = _sample_tool_call_row(**overrides)
    assert siem_payloads.paid_cost_micros(row) == expected
