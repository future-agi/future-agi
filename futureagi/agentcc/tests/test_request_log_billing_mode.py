"""Tests for billing_mode query validation and filtering on gateway request logs."""

import pytest

from agentcc.models import AgentccRequestLog
from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer


@pytest.mark.unit
@pytest.mark.parametrize("v", ["managed", "byok", "managed,byok", "", None])
def test_query_serializer_accepts_billing_mode(v):
    ser = GatewayRequestLogQuerySerializer(
        data={} if v is None else {"billing_mode": v}
    )
    assert ser.is_valid(), ser.errors


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("q", "exp"),
    [
        ("billing_mode=managed", {"m"}),
        ("billing_mode=byok", {"b"}),
        ("billing_mode=managed, byok", {"m", "b"}),
        ("billing_mode=", {"m", "b", "n"}),
        ("", {"m", "b", "n"}),
    ],
)
def test_filters_request_logs_by_billing_mode(
    auth_client, organization, workspace, q, exp
):
    for rid, meta in [
        ("m", {"billing_mode": "managed"}),
        ("b", {"billing_mode": "byok"}),
        ("n", {}),
    ]:
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id=rid,
            model="gpt-4o",
            provider="openai",
            latency_ms=100,
            status_code=200,
            metadata=meta,
        )
    resp = auth_client.get(
        f"/agentcc/request-logs/?{q}" if q else "/agentcc/request-logs/"
    )
    assert resp.status_code == 200, resp.content
    assert {row["request_id"] for row in resp.json()["results"]} == exp


@pytest.mark.integration
@pytest.mark.api
def test_rejects_invalid_billing_mode(auth_client):
    for bad in ("bogus", "managed,bogus", "MANAGED", ",", "managed,"):
        ser = GatewayRequestLogQuerySerializer(data={"billing_mode": bad})
        assert not ser.is_valid(), f"Expected serializer error for {bad!r}"
        assert "billing_mode" in ser.errors

        resp = auth_client.get(f"/agentcc/request-logs/?billing_mode={bad}")
        assert resp.status_code == 400, f"{bad!r}: {resp.status_code} {resp.content}"
