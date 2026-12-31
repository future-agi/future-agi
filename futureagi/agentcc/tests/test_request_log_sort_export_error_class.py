"""Tests for request-log sort tie-breakers, export cap, and error_class filter."""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccRequestLog
from agentcc.services import export as export_service
from agentcc.views import request_log as request_log_view
from tfc.tests.sign_in import password_sign_in


def _create_log(
    user,
    workspace,
    *,
    request_id: str,
    started_at,
    status_code: int = 200,
    total_tokens: int = 100,
    latency_ms: int = 150,
    cost: str | Decimal = "0.001000",
    metadata: dict | None = None,
):
    return AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        request_id=request_id,
        model="gpt-4o",
        provider="openai",
        started_at=started_at,
        status_code=status_code,
        input_tokens=total_tokens // 2,
        output_tokens=total_tokens - (total_tokens // 2),
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        cost=Decimal(str(cost)),
        metadata=metadata or {},
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ordering",
    [
        "status_code",
        "-status_code",
        "total_tokens",
        "-total_tokens",
        "latency_ms",
        "-latency_ms",
        "cost",
        "-cost",
        "-started_at",
    ],
)
def test_request_log_sort_uses_deterministic_tie_breaker_across_pages(
    user, workspace, ordering
):
    """Equal sort keys break ties deterministically by (-started_at, id)."""
    now = timezone.now()
    rows = [
        _create_log(
            user,
            workspace,
            request_id=f"tie-{idx}",
            started_at=now - timedelta(seconds=idx // 2),
            status_code=200,
            total_tokens=500,
            latency_ms=250,
            cost="0.005000",
        )
        for idx in range(6)
    ]
    expected_ids = [
        row.request_id
        for row in sorted(
            rows,
            key=lambda r: (-r.started_at.timestamp(), str(r.id)),
        )
    ]

    client = password_sign_in(user, workspace)
    collected: list[str] = []
    for page in (1, 2, 3):
        resp = client.get(
            f"/agentcc/request-logs/?ordering={ordering}&limit=2&page={page}"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        collected.extend(row["request_id"] for row in resp.json()["results"])

    assert collected == expected_ids
    assert len(set(collected)) == len(rows)


@pytest.mark.django_db
def test_request_log_export_caps_to_max_rows_when_over_limit(
    user, workspace, monkeypatch
):
    """Export with max_rows streams the first rows instead of failing over the cap."""
    monkeypatch.setattr(request_log_view, "MAX_EXPORT_ROWS", 3)
    monkeypatch.setattr(export_service, "MAX_EXPORT_ROWS", 3)

    now = timezone.now()
    for idx in range(5):
        _create_log(
            user,
            workspace,
            request_id=f"exp-{idx}",
            started_at=now - timedelta(minutes=idx),
        )

    client = password_sign_in(user, workspace)

    # Without max_rows, exceeding MAX_EXPORT_ROWS is still refused.
    refused = client.get("/agentcc/request-logs/export/?export_format=json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST

    # Invalid max_rows values are refused cleanly.
    for bad_value in ("0", "-5", "abc"):
        invalid = client.get(
            f"/agentcc/request-logs/export/?export_format=json&max_rows={bad_value}"
        )
        assert invalid.status_code == status.HTTP_400_BAD_REQUEST

    # With max_rows=3 (or above cap, clamped to MAX_EXPORT_ROWS), export streams.
    json_resp = client.get(
        "/agentcc/request-logs/export/"
        "?export_format=json&ordering=-started_at&max_rows=3"
    )
    assert json_resp.status_code == status.HTTP_200_OK
    exported_ids = [
        row["request_id"] for row in json.loads(b"".join(json_resp.streaming_content))
    ]
    assert exported_ids == ["exp-0", "exp-1", "exp-2"]

    csv_resp = client.get(
        "/agentcc/request-logs/export/"
        "?export_format=csv&ordering=-started_at&max_rows=10000"
    )
    assert csv_resp.status_code == status.HTTP_200_OK
    csv_body = b"".join(csv_resp.streaming_content).decode("utf-8")
    csv_rows = list(csv.DictReader(io.StringIO(csv_body)))
    assert [row["request_id"] for row in csv_rows] == ["exp-0", "exp-1", "exp-2"]


@pytest.mark.django_db
def test_request_log_error_class_filter_matches_metadata_and_attempts(user, workspace):
    """error_class filters rows by metadata error_class and attempt error_class."""
    now = timezone.now()
    _create_log(
        user,
        workspace,
        request_id="req-top-rate",
        started_at=now - timedelta(minutes=4),
        status_code=429,
        metadata={"error_class": "rate_limited"},
    )
    _create_log(
        user,
        workspace,
        request_id="req-attempt-timeout",
        started_at=now - timedelta(minutes=3),
        status_code=504,
        metadata={
            "attempts": [
                {"kind": "primary", "error_class": "timeout"},
                {"kind": "retry", "error_class": ""},
            ]
        },
    )
    _create_log(
        user,
        workspace,
        request_id="req-attempt-5xx",
        started_at=now - timedelta(minutes=2),
        status_code=502,
        metadata={"attempts": [{"kind": "primary", "error_class": "upstream_5xx"}]},
    )
    _create_log(
        user,
        workspace,
        request_id="req-clean",
        started_at=now - timedelta(minutes=1),
        status_code=200,
        metadata={},
    )

    client = password_sign_in(user, workspace)
    started_after = (now - timedelta(hours=1)).isoformat()

    def _list_ids(**params: str) -> list[str]:
        resp = client.get(
            "/agentcc/request-logs/",
            {"started_after": started_after, **params},
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        return [row["request_id"] for row in resp.json()["results"]]

    assert _list_ids(error_class="rate_limited") == ["req-top-rate"]
    assert _list_ids(error_class="timeout") == ["req-attempt-timeout"]
    assert set(_list_ids(error_class="rate_limited,timeout")) == {
        "req-top-rate",
        "req-attempt-timeout",
    }

    export_resp = client.get(
        "/agentcc/request-logs/export/",
        {
            "export_format": "json",
            "error_class": "timeout",
            "max_rows": "10",
            "started_after": started_after,
        },
    )
    assert export_resp.status_code == status.HTTP_200_OK
    exported = [
        row["request_id"] for row in json.loads(b"".join(export_resp.streaming_content))
    ]
    assert exported == ["req-attempt-timeout"]
