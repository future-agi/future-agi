"""Gateway session totals, analytics, exports, filters, and unpriced sorting."""

import csv
import io
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccRequestLog
from agentcc.models.session import AgentccSession
from tfc.tests.sign_in import password_sign_in


def _create_log(
    user,
    workspace,
    *,
    request_id: str,
    model: str = "gpt-4o",
    provider: str = "openai",
    cost: str | Decimal = "0",
    cost_source: str | None = None,
    session_id: str = "",
    api_key_id: str = "",
    started_at=None,
    total_tokens: int = 100,
    latency_ms: int = 150,
):
    metadata = {"cost_source": cost_source} if cost_source is not None else {}
    return AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        request_id=request_id,
        model=model,
        provider=provider,
        cost=Decimal(str(cost)),
        metadata=metadata,
        session_id=session_id,
        api_key_id=api_key_id,
        started_at=started_at or timezone.now(),
        input_tokens=total_tokens // 2,
        output_tokens=total_tokens - (total_tokens // 2),
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        status_code=200,
    )


@pytest.mark.django_db
def test_session_totals_and_sorting_handle_unpriced_requests(user, workspace):
    """Session stats and /request-logs/sessions/ distinguish unpriced from $0."""
    now = timezone.now()
    mixed_session = AgentccSession.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id="sess-mixed",
        name="Mixed Session",
        status=AgentccSession.ACTIVE,
    )
    unpriced_session = AgentccSession.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id="sess-unpriced",
        name="Unpriced Session",
        status=AgentccSession.ACTIVE,
    )
    free_session = AgentccSession.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id="sess-free",
        name="Free Session",
        status=AgentccSession.ACTIVE,
    )
    empty_session = AgentccSession.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id="sess-empty",
        name="Empty Session",
        status=AgentccSession.ACTIVE,
    )

    _create_log(
        user,
        workspace,
        request_id="sess-mixed-paid",
        cost="0.010000",
        cost_source="provider_reported",
        session_id="sess-mixed",
        started_at=now - timedelta(minutes=10),
    )
    _create_log(
        user,
        workspace,
        request_id="sess-mixed-unpriced-1",
        cost="0",
        cost_source="unpriced",
        session_id="sess-mixed",
        started_at=now - timedelta(minutes=9),
    )
    _create_log(
        user,
        workspace,
        request_id="sess-mixed-unpriced-2",
        cost="0",
        cost_source="unpriced",
        session_id="sess-mixed",
        started_at=now - timedelta(minutes=8),
    )
    _create_log(
        user,
        workspace,
        request_id="sess-unpriced-1",
        cost="0",
        cost_source="unpriced",
        session_id="sess-unpriced",
        started_at=now - timedelta(minutes=7),
    )
    _create_log(
        user,
        workspace,
        request_id="sess-unpriced-2",
        cost="0",
        cost_source="unpriced",
        session_id="sess-unpriced",
        started_at=now - timedelta(minutes=6),
    )
    _create_log(
        user,
        workspace,
        request_id="sess-free-1",
        cost="0",
        cost_source="catalogue",
        session_id="sess-free",
        started_at=now - timedelta(minutes=5),
    )

    client = password_sign_in(user, workspace)

    # /agentcc/sessions/{id}/ detail stats
    mixed_detail = client.get(f"/agentcc/sessions/{mixed_session.id}/")
    assert mixed_detail.status_code == status.HTTP_200_OK
    mixed_stats = mixed_detail.json()["result"]["stats"]
    assert mixed_stats["request_count"] == 3
    assert mixed_stats["priced_request_count"] == 1
    assert mixed_stats["unpriced_request_count"] == 2
    assert mixed_stats["total_cost"] == pytest.approx(0.01)

    unpriced_detail = client.get(f"/agentcc/sessions/{unpriced_session.id}/")
    assert unpriced_detail.status_code == status.HTTP_200_OK
    unpriced_stats = unpriced_detail.json()["result"]["stats"]
    assert unpriced_stats["request_count"] == 2
    assert unpriced_stats["priced_request_count"] == 0
    assert unpriced_stats["unpriced_request_count"] == 2
    assert unpriced_stats["total_cost"] is None

    free_detail = client.get(f"/agentcc/sessions/{free_session.id}/")
    assert free_detail.status_code == status.HTTP_200_OK
    free_stats = free_detail.json()["result"]["stats"]
    assert free_stats["request_count"] == 1
    assert free_stats["priced_request_count"] == 1
    assert free_stats["unpriced_request_count"] == 0
    assert free_stats["total_cost"] == pytest.approx(0.0)

    empty_detail = client.get(f"/agentcc/sessions/{empty_session.id}/")
    assert empty_detail.status_code == status.HTTP_200_OK
    empty_stats = empty_detail.json()["result"]["stats"]
    assert empty_stats["request_count"] == 0
    assert empty_stats["priced_request_count"] == 0
    assert empty_stats["unpriced_request_count"] == 0
    assert empty_stats["total_cost"] == pytest.approx(0.0)

    # /agentcc/request-logs/sessions/ aggregation and cost ordering
    asc_resp = client.get("/agentcc/request-logs/sessions/?ordering=total_cost")
    assert asc_resp.status_code == status.HTTP_200_OK
    asc_rows = asc_resp.json()["results"]
    assert [row["session_id"] for row in asc_rows] == [
        "sess-free",
        "sess-mixed",
        "sess-unpriced",
    ]
    by_id = {row["session_id"]: row for row in asc_rows}
    assert by_id["sess-mixed"]["priced_request_count"] == 1
    assert by_id["sess-mixed"]["unpriced_request_count"] == 2
    assert Decimal(by_id["sess-mixed"]["total_cost"]) == Decimal("0.010000")
    assert by_id["sess-unpriced"]["priced_request_count"] == 0
    assert by_id["sess-unpriced"]["unpriced_request_count"] == 2
    assert by_id["sess-unpriced"]["total_cost"] is None
    assert by_id["sess-free"]["priced_request_count"] == 1
    assert by_id["sess-free"]["unpriced_request_count"] == 0
    assert Decimal(by_id["sess-free"]["total_cost"]) == Decimal("0")

    desc_resp = client.get("/agentcc/request-logs/sessions/?ordering=-total_cost")
    assert desc_resp.status_code == status.HTTP_200_OK
    assert [row["session_id"] for row in desc_resp.json()["results"]] == [
        "sess-mixed",
        "sess-free",
        "sess-unpriced",
    ]


@pytest.mark.django_db
def test_cost_breakdown_and_model_comparison_exclude_unpriced_from_averages(
    user, workspace
):
    """Cost breakdown and model comparison average only over priced requests."""
    now = timezone.now()
    # Mixed model: 1 priced ($0.01) + 3 unpriced -> avg must be $0.01, not $0.0025
    _create_log(
        user,
        workspace,
        request_id="mix-paid",
        model="mixed-model",
        cost="0.010000",
        cost_source="org_custom",
        started_at=now - timedelta(minutes=20),
    )
    for idx in range(3):
        _create_log(
            user,
            workspace,
            request_id=f"mix-unpriced-{idx}",
            model="mixed-model",
            cost="0",
            cost_source="unpriced",
            started_at=now - timedelta(minutes=19 - idx),
        )

    # Free priced model: 2 requests at $0 with catalogue cost_source
    for idx in range(2):
        _create_log(
            user,
            workspace,
            request_id=f"free-{idx}",
            model="free-model",
            cost="0",
            cost_source="catalogue",
            started_at=now - timedelta(minutes=15 - idx),
        )

    # All-unpriced model: 2 unpriced requests
    for idx in range(2):
        _create_log(
            user,
            workspace,
            request_id=f"unpriced-only-{idx}",
            model="unpriced-model",
            cost="0",
            cost_source="unpriced",
            api_key_id="gw-key-unpriced-only",
            started_at=now - timedelta(minutes=10 - idx),
        )

    client = password_sign_in(user, workspace)

    cb_resp = client.get("/agentcc/analytics/cost-breakdown/?group_by=model")
    assert cb_resp.status_code == status.HTTP_200_OK
    cb = cb_resp.json()["result"]
    assert Decimal(cb["total_cost"]) == Decimal("0.010000")
    assert cb["priced_request_count"] == 3
    assert cb["unpriced_request_count"] == 5
    # The analytics UI reads the same count as ``unpriced_requests``.
    assert cb["unpriced_requests"] == 5

    # Priced models (including $0 free) sort ahead of all-unpriced models
    assert [row["name"] for row in cb["breakdown"]] == [
        "mixed-model",
        "free-model",
        "unpriced-model",
    ]
    by_model = {row["name"]: row for row in cb["breakdown"]}

    assert by_model["mixed-model"]["request_count"] == 4
    assert by_model["mixed-model"]["priced_request_count"] == 1
    assert by_model["mixed-model"]["unpriced_request_count"] == 3
    assert by_model["mixed-model"]["unpriced_requests"] == 3
    assert Decimal(by_model["mixed-model"]["total_cost"]) == Decimal("0.010000")
    assert Decimal(by_model["mixed-model"]["avg_cost_per_request"]) == Decimal(
        "0.010000"
    )

    assert by_model["free-model"]["request_count"] == 2
    assert by_model["free-model"]["priced_request_count"] == 2
    assert by_model["free-model"]["unpriced_request_count"] == 0
    assert Decimal(by_model["free-model"]["total_cost"]) == Decimal("0")
    assert Decimal(by_model["free-model"]["avg_cost_per_request"]) == Decimal("0")

    assert by_model["unpriced-model"]["request_count"] == 2
    assert by_model["unpriced-model"]["priced_request_count"] == 0
    assert by_model["unpriced-model"]["unpriced_request_count"] == 2
    assert by_model["unpriced-model"]["unpriced_requests"] == 2
    assert by_model["unpriced-model"]["total_cost"] is None
    assert by_model["unpriced-model"]["avg_cost_per_request"] is None

    # "Other" bucket propagates priced/unpriced counts and excludes unpriced from avg
    top1_resp = client.get("/agentcc/analytics/cost-breakdown/?group_by=model&top_n=1")
    assert top1_resp.status_code == status.HTTP_200_OK
    other = next(
        row for row in top1_resp.json()["result"]["breakdown"] if row["name"] == "Other"
    )
    assert other["request_count"] == 4
    assert other["priced_request_count"] == 2
    assert other["unpriced_request_count"] == 2
    assert other["unpriced_requests"] == 2
    assert Decimal(other["total_cost"]) == Decimal("0")
    assert Decimal(other["avg_cost_per_request"]) == Decimal("0")

    # All-unpriced slice returns total_cost=None instead of "0"
    unpriced_cb = client.get(
        "/agentcc/analytics/cost-breakdown/?api_key_id=gw-key-unpriced-only"
    )
    assert unpriced_cb.status_code == status.HTTP_200_OK
    unpriced_result = unpriced_cb.json()["result"]
    assert unpriced_result["total_cost"] is None
    assert unpriced_result["priced_request_count"] == 0
    assert unpriced_result["unpriced_request_count"] == 2

    # Model comparison excludes unpriced requests from avg_cost_per_request
    mc_resp = client.get("/agentcc/analytics/model-comparison/")
    assert mc_resp.status_code == status.HTTP_200_OK
    mc_by_model = {row["model"]: row for row in mc_resp.json()["result"]["models"]}

    assert mc_by_model["mixed-model"]["request_count"] == 4
    assert mc_by_model["mixed-model"]["priced_request_count"] == 1
    assert mc_by_model["mixed-model"]["unpriced_request_count"] == 3
    assert mc_by_model["mixed-model"]["unpriced_requests"] == 3
    assert Decimal(mc_by_model["mixed-model"]["avg_cost_per_request"]) == Decimal(
        "0.010000"
    )
    assert mc_by_model["unpriced-model"]["priced_request_count"] == 0
    assert mc_by_model["unpriced-model"]["unpriced_request_count"] == 2
    assert mc_by_model["unpriced-model"]["total_cost"] is None
    assert mc_by_model["unpriced-model"]["avg_cost_per_request"] is None
    assert mc_by_model["free-model"]["priced_request_count"] == 2
    assert mc_by_model["free-model"]["unpriced_request_count"] == 0
    assert Decimal(mc_by_model["free-model"]["avg_cost_per_request"]) == Decimal("0")


@pytest.mark.django_db
def test_costs_priced_only_by_the_control_plane_are_counted_as_estimates(
    user, workspace
):
    """A cost on a call the gateway could not price is spend, and an estimate."""
    now = timezone.now()
    for request_id, model, cost, cost_source in (
        ("estimated", "mixed-model", "0.020000", "unpriced"),
        ("gateway-priced", "mixed-model", "0.010000", "catalogue"),
        ("no-price", "mixed-model", "0", "unpriced"),
        ("estimated-other", "other-model", "0.001000", "unpriced"),
        ("free", "other-model", "0", "catalogue"),
    ):
        _create_log(
            user,
            workspace,
            request_id=request_id,
            model=model,
            cost=cost,
            cost_source=cost_source,
            started_at=now - timedelta(minutes=5),
        )
    client = password_sign_in(user, workspace)

    def result(path):
        response = client.get(f"/agentcc/analytics/{path}")
        assert response.status_code == status.HTTP_200_OK
        return response.json()["result"]

    overview = result("overview/")["total_cost"]
    assert Decimal(overview["value"]) == Decimal("0.031000")
    assert overview["unpriced_requests"] == 1
    assert overview["estimated_cost_requests"] == 2

    breakdown = result("cost-breakdown/?group_by=model")
    assert breakdown["estimated_cost_requests"] == 2
    assert {
        row["name"]: row["estimated_cost_requests"] for row in breakdown["breakdown"]
    } == {"mixed-model": 1, "other-model": 1}

    top_one = result("cost-breakdown/?group_by=model&top_n=1")["breakdown"]
    assert [(row["name"], row["estimated_cost_requests"]) for row in top_one] == [
        ("mixed-model", 1),
        ("Other", 1),
    ]

    models = result("model-comparison/")["models"]
    assert {row["model"]: row["estimated_cost_requests"] for row in models} == {
        "mixed-model": 1,
        "other-model": 1,
    }


@pytest.mark.django_db
def test_overview_and_usage_timeseries_report_unpriced_counts(user, workspace):
    """Overview KPIs and usage timeseries expose unpriced counts and unknown totals."""
    now = timezone.now()
    bucket_time = (now - timedelta(hours=1)).replace(minute=15, second=0, microsecond=0)
    earlier_bucket = bucket_time - timedelta(hours=2)

    _create_log(
        user,
        workspace,
        request_id="ov-paid",
        cost="0.025000",
        cost_source="provider_reported",
        api_key_id="gw-key-mixed",
        started_at=bucket_time,
    )
    _create_log(
        user,
        workspace,
        request_id="ov-unpriced-1",
        cost="0",
        cost_source="unpriced",
        api_key_id="gw-key-mixed",
        started_at=bucket_time + timedelta(minutes=1),
    )
    _create_log(
        user,
        workspace,
        request_id="ov-unpriced-only-1",
        cost="0",
        cost_source="unpriced",
        api_key_id="gw-key-unpriced",
        started_at=earlier_bucket,
    )
    _create_log(
        user,
        workspace,
        request_id="ov-unpriced-only-2",
        cost="0",
        cost_source="unpriced",
        api_key_id="gw-key-unpriced",
        started_at=earlier_bucket + timedelta(minutes=1),
    )

    client = password_sign_in(user, workspace)

    mixed_ov = client.get("/agentcc/analytics/overview/?api_key_id=gw-key-mixed")
    assert mixed_ov.status_code == status.HTTP_200_OK
    mixed_cost = mixed_ov.json()["result"]["total_cost"]
    assert Decimal(mixed_cost["value"]) == Decimal("0.025000")
    assert mixed_cost["priced_requests"] == 1
    assert mixed_cost["unpriced_requests"] == 1

    unpriced_ov = client.get("/agentcc/analytics/overview/?api_key_id=gw-key-unpriced")
    assert unpriced_ov.status_code == status.HTTP_200_OK
    unpriced_cost = unpriced_ov.json()["result"]["total_cost"]
    assert unpriced_cost["value"] is None
    assert unpriced_cost["trend"] is None
    assert unpriced_cost["priced_requests"] == 0
    assert unpriced_cost["unpriced_requests"] == 2

    ts_resp = client.get("/agentcc/analytics/usage-timeseries/?granularity=hour")
    assert ts_resp.status_code == status.HTTP_200_OK
    series = ts_resp.json()["result"]["series"]
    unpriced_buckets = [
        row
        for row in series
        if row["unpriced_request_count"] == 2 and row["priced_request_count"] == 0
    ]
    assert len(unpriced_buckets) == 1
    assert unpriced_buckets[0]["total_cost"] is None

    mixed_buckets = [
        row
        for row in series
        if row["unpriced_request_count"] == 1 and row["priced_request_count"] == 1
    ]
    assert len(mixed_buckets) == 1
    assert Decimal(mixed_buckets[0]["total_cost"]) == Decimal("0.025000")

    grouped_resp = client.get(
        "/agentcc/analytics/usage-timeseries/?granularity=hour&group_by=model"
    )
    assert grouped_resp.status_code == status.HTTP_200_OK
    grouped_series = grouped_resp.json()["result"]["groups"]["gpt-4o"]
    grouped_unpriced = [
        row
        for row in grouped_series
        if row["unpriced_request_count"] == 2 and row["priced_request_count"] == 0
    ]
    assert len(grouped_unpriced) == 1
    assert grouped_unpriced[0]["total_cost"] is None


@pytest.mark.django_db
def test_exports_carry_cost_source_and_omit_zero_cost_for_unpriced_rows(
    user, workspace
):
    """CSV and NDJSON exports include cost_source and leave unpriced cost blank/null."""
    now = timezone.now()
    _create_log(
        user,
        workspace,
        request_id="exp-unpriced",
        cost="0",
        cost_source="unpriced",
        started_at=now - timedelta(minutes=5),
    )
    _create_log(
        user,
        workspace,
        request_id="exp-free",
        cost="0",
        cost_source="catalogue",
        started_at=now - timedelta(minutes=4),
    )
    _create_log(
        user,
        workspace,
        request_id="exp-paid",
        cost="0.010000",
        cost_source="provider_reported",
        started_at=now - timedelta(minutes=3),
    )
    _create_log(
        user,
        workspace,
        request_id="exp-legacy",
        cost="0.005000",
        cost_source=None,
        started_at=now - timedelta(minutes=2),
    )
    _create_log(
        user,
        workspace,
        request_id="exp-unpriced-nonzero",
        cost="0.002000",
        cost_source="unpriced",
        started_at=now - timedelta(minutes=1),
    )

    client = password_sign_in(user, workspace)

    csv_resp = client.get("/agentcc/request-logs/export/?export_format=csv")
    assert csv_resp.status_code == status.HTTP_200_OK
    csv_text = b"".join(csv_resp.streaming_content).decode("utf-8")
    reader = csv.DictReader(io.StringIO(csv_text))
    assert reader.fieldnames is not None
    assert "cost_source" in reader.fieldnames
    csv_rows = {row["request_id"]: row for row in reader}

    assert csv_rows["exp-unpriced"]["cost"] == ""
    assert csv_rows["exp-unpriced"]["cost_source"] == "unpriced"
    assert Decimal(csv_rows["exp-free"]["cost"]) == Decimal("0")
    assert csv_rows["exp-free"]["cost_source"] == "catalogue"
    assert Decimal(csv_rows["exp-paid"]["cost"]) == Decimal("0.010000")
    assert csv_rows["exp-paid"]["cost_source"] == "provider_reported"
    assert Decimal(csv_rows["exp-legacy"]["cost"]) == Decimal("0.005000")
    assert csv_rows["exp-legacy"]["cost_source"] == ""
    assert Decimal(csv_rows["exp-unpriced-nonzero"]["cost"]) == Decimal("0.002000")
    assert csv_rows["exp-unpriced-nonzero"]["cost_source"] == "unpriced"

    json_resp = client.get("/agentcc/request-logs/export/?export_format=json")
    assert json_resp.status_code == status.HTTP_200_OK
    json_lines = [
        json.loads(line)
        for line in b"".join(json_resp.streaming_content).decode("utf-8").splitlines()
        if line.strip()
    ]
    json_rows = {row["request_id"]: row for row in json_lines}

    assert json_rows["exp-unpriced"]["cost"] is None
    assert json_rows["exp-unpriced"]["cost_source"] == "unpriced"
    assert json_rows["exp-free"]["cost"] == 0.0
    assert json_rows["exp-free"]["cost_source"] == "catalogue"
    assert json_rows["exp-paid"]["cost"] == pytest.approx(0.01)
    assert json_rows["exp-paid"]["cost_source"] == "provider_reported"
    assert json_rows["exp-legacy"]["cost"] == pytest.approx(0.005)
    assert json_rows["exp-legacy"]["cost_source"] is None
    assert json_rows["exp-unpriced-nonzero"]["cost"] == pytest.approx(0.002)
    assert json_rows["exp-unpriced-nonzero"]["cost_source"] == "unpriced"


@pytest.mark.django_db
def test_cost_filters_and_sorting_handle_unpriced_explicitly(user, workspace):
    """Cost filters omit unpriced, explicit filters select them, sort puts them last."""
    now = timezone.now()
    _create_log(
        user,
        workspace,
        request_id="req-unpriced",
        cost="0",
        cost_source="unpriced",
        started_at=now - timedelta(minutes=5),
    )
    _create_log(
        user,
        workspace,
        request_id="req-free",
        cost="0",
        cost_source="catalogue",
        started_at=now - timedelta(minutes=4),
    )
    _create_log(
        user,
        workspace,
        request_id="req-nonzero-unpriced-tag",
        cost="0.002000",
        cost_source="unpriced",
        started_at=now - timedelta(minutes=3),
    )
    _create_log(
        user,
        workspace,
        request_id="req-mid",
        cost="0.005000",
        cost_source="provider_reported",
        started_at=now - timedelta(minutes=2),
    )
    _create_log(
        user,
        workspace,
        request_id="req-high",
        cost="0.050000",
        cost_source="org_custom",
        started_at=now - timedelta(minutes=1),
    )

    client = password_sign_in(user, workspace)

    def _ids(query: str) -> list[str]:
        resp = client.get(f"/agentcc/request-logs/?{query}")
        assert resp.status_code == status.HTTP_200_OK, resp.content
        return [row["request_id"] for row in resp.json()["results"]]

    # Numeric cost filters exclude unpriced requests while keeping $0 free models
    assert set(_ids("max_cost=0.01")) == {
        "req-free",
        "req-nonzero-unpriced-tag",
        "req-mid",
    }
    assert _ids("max_cost=0") == ["req-free"]
    assert set(_ids("min_cost=0")) == {
        "req-free",
        "req-nonzero-unpriced-tag",
        "req-mid",
        "req-high",
    }

    # Explicit unpriced and cost_source filters
    assert _ids("is_unpriced=true") == ["req-unpriced"]
    assert set(_ids("is_unpriced=false")) == {
        "req-free",
        "req-nonzero-unpriced-tag",
        "req-mid",
        "req-high",
    }
    assert _ids("cost_source=unpriced") == ["req-unpriced"]
    assert set(_ids("cost_source=provider_reported,catalogue")) == {
        "req-free",
        "req-mid",
    }

    # Explicit cost sorting places unpriced requests last in both directions
    assert _ids("ordering=cost") == [
        "req-free",
        "req-nonzero-unpriced-tag",
        "req-mid",
        "req-high",
        "req-unpriced",
    ]
    assert _ids("ordering=-cost") == [
        "req-high",
        "req-mid",
        "req-nonzero-unpriced-tag",
        "req-free",
        "req-unpriced",
    ]

    # Export shares the explicit unpriced filter
    exp_resp = client.get(
        "/agentcc/request-logs/export/?export_format=json&is_unpriced=true"
    )
    assert exp_resp.status_code == status.HTTP_200_OK
    exported = [
        json.loads(line)
        for line in b"".join(exp_resp.streaming_content).decode("utf-8").splitlines()
        if line.strip()
    ]
    assert [row["request_id"] for row in exported] == ["req-unpriced"]
    assert exported[0]["cost"] is None
    assert exported[0]["cost_source"] == "unpriced"
