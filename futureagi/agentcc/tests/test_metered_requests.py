"""A month that is counted again from the stored rows has the ordinary count.

Each kind of request goes through the real ingestion, whose usage events are the ordinary
count, and through ``counted_by_month``, which reads the rows it stored.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import (
    AgentccAPIKey,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
    AgentccToolCall,
)
from agentcc.services import mcp_tool_call_ingestion
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.metered_requests import (
    counted_by_month,
    maybe_refused,
    requests_without_a_row,
)
from ee.usage.models.usage import PlanEntitlement
from ee.usage.schemas.event_types import BillingEventType
from simulate.models import RlSession

pytestmark = pytest.mark.django_db

KEYS: dict[str, dict[str, Any]] = {
    "key-customer": {},
    "key-platform": {"is_platform_key": True},
    # The purpose alone, which a caller can write, does not free a key.
    "key-says-episode": {"metadata": {"purpose": "rl_session_metering"}},
    "key-episode": {"metadata": {"purpose": "rl_session_metering"}},
}
REFUSED: dict[str, Any] = {
    "status_code": 429,
    "is_error": True,
    "error_source": "gateway",
}


def _hit(status_code=200, **metadata):
    return {"cache_hit": True, "status_code": status_code, "metadata": metadata}


@pytest.fixture
def org(organization):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": 1, "value_bool": None, "deleted": False},
    )
    for key_id, fields in KEYS.items():
        AgentccAPIKey.objects.create(
            gateway_key_id=key_id, name=key_id, organization=organization, **fields
        )
    return organization


def _take_in(org, *kinds):
    """(requests, semantic hits) of the ordinary count for one request of each kind."""
    entries = []
    for number, kind in enumerate(kinds):
        fields = {
            **kind,
            "metadata": {"org_id": str(org.id), **kind.get("metadata", {})},
        }
        entries.append(
            {
                "request_id": f"request-{number}",
                "auth_key_id": "key-customer",
                "model": "gpt-4o-mini",
                "provider": "openai",
                "status_code": 200,
                **fields,
            }
        )
    with (
        patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
        patch("ee.usage.services.metering.publish_quotas_for_org"),
    ):
        for entry in entries:
            ingest_request_logs([entry])
    counted = {
        BillingEventType.GATEWAY_REQUEST: 0,
        BillingEventType.GATEWAY_CACHE_HIT: 0,
    }
    for call in emit.call_args_list:
        event = call.args[0]
        if event.event_type in counted:
            counted[event.event_type] += event.amount
    return tuple(counted.values())


def _count_again(org):
    rows = AgentccRequestLog.no_workspace_objects.filter(organization=org)
    [month] = counted_by_month(rows)
    assert month.organization_id == org.id
    assert month.month == datetime.now(UTC).strftime("%Y-%m")
    return month.requests, month.semantic_hits


@pytest.mark.parametrize(
    ("kind", "counted"),
    [
        ({}, (1, 0)),
        ({"status_code": 500, "is_error": True}, (1, 0)),
        # answers from the cache
        (_hit(cache_status="hit_exact"), (1, 0)),
        (_hit(cache_status="L1 "), (1, 0)),
        (_hit(304, cache_status="hit_conditional"), (1, 0)),
        (_hit(304, cache_type="semantic"), (1, 0)),
        (_hit(), (1, 0)),
        (_hit(cache_status="hit_semantic"), (0, 1)),
        (_hit(cache_status=" Semantic"), (0, 1)),
        (_hit(cache_tier="l2"), (0, 1)),
        (_hit(cache_type="exact", cache_tier="l2"), (1, 0)),
        ({"metadata": {"cache_status": "miss"}}, (1, 0)),
        ({"metadata": {"cache_tier": "l2"}}, (1, 0)),
        # refused because usage had reached a limit, or for another reason
        ({**REFUSED, "error_code": "usage_paused", "error_category": "budget"}, (0, 0)),
        ({**REFUSED, "error_code": "quota_exceeded"}, (0, 0)),
        ({**REFUSED, "error_code": "rate_limit_exceeded"}, (1, 0)),
        (
            {**REFUSED, "error_code": "quota_exceeded", "error_category": "provider"},
            (1, 0),
        ),
        (
            {**REFUSED, "error_code": "quota_exceeded", "error_source": "provider"},
            (1, 0),
        ),
        # the platform's own calls
        ({"auth_key_id": "key-platform"}, (0, 0)),
        ({"auth_key_id": "key-says-episode"}, (1, 0)),
        ({"auth_key_id": "key-unknown"}, (1, 0)),
        ({"metadata": {"key_billing": "platform_funded"}}, (0, 0)),
        ({**_hit(cache_status="hit_semantic"), "auth_key_id": "key-platform"}, (0, 0)),
    ],
)
def test_both_counts_agree(org, kind, counted):
    assert _take_in(org, kind) == counted
    assert _count_again(org) == counted


def test_a_mixed_month_and_the_key_of_an_episode(org):
    kinds: list[dict[str, Any]] = [
        {},
        _hit(cache_status="hit_exact"),
        _hit(cache_status="hit_semantic"),
        {**REFUSED, "error_code": "usage_paused"},
        {"auth_key_id": "key-episode"},
    ]
    now = timezone.now()
    RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.CLOSED,
        provider_ref="",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now,
        metering_gateway_key_id="key-episode",
    )
    assert _take_in(org, *kinds) == (2, 1)
    assert _count_again(org) == (2, 1)


def test_a_key_that_was_deleted_since_is_still_the_platforms(org):
    assert _take_in(org, {}, {"auth_key_id": "key-platform"}) == (1, 0)
    AgentccAPIKey.no_workspace_objects.filter(gateway_key_id="key-platform").update(
        deleted=True
    )
    assert _count_again(org) == (1, 0)


def test_a_refused_tool_call_is_no_request(org):
    call = AgentccToolCall(
        organization=org,
        event_id="call-1",
        server_id="files",
        tool="delete",
        outcome=AgentccToolCall.Outcome.DENIED,
        error_code="tool_denied",
        denied_by="policy",
        started_at=timezone.now(),
    )
    assert mcp_tool_call_ingestion._project_denials(org, [call]) == 1
    assert _count_again(org) == (0, 0)


def test_a_cost_without_its_request_is_no_request(org):
    late = {"settles_request": True, "cost": 0.02, "total_tokens": 5}
    assert _take_in(org, late) == (0, 0)
    assert _count_again(org) == (0, 0)


def test_months_and_organizations_stay_apart(org):
    other = Organization.objects.create(name="Other")
    for organization, created_at in (
        (org, datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC)),
        (org, datetime(2026, 11, 1, tzinfo=UTC)),
        (other, datetime(2026, 11, 1, tzinfo=UTC)),
    ):
        row = AgentccRequestLog.no_workspace_objects.create(
            organization=organization, status_code=200
        )
        AgentccRequestLog._base_manager.filter(pk=row.pk).update(created_at=created_at)

    months = {tuple(m) for m in counted_by_month(AgentccRequestLog._base_manager.all())}
    assert months == {
        (org.id, "2026-10", 1, 0),
        (org.id, "2026-11", 1, 0),
        (other.id, "2026-11", 1, 0),
    }


def test_what_the_rows_do_not_tell(org):
    rows = AgentccRequestLog.no_workspace_objects.filter(organization=org)
    now = timezone.now()
    for fields in (
        {"status_code": 429},
        {"status_code": 429, "error_code": "rate_limit_exceeded"},
        {"status_code": 429, "error_source": "provider"},
        {"status_code": 500},
    ):
        AgentccRequestLog.no_workspace_objects.create(organization=org, **fields)
    assert maybe_refused(rows) == 1

    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=org, bucket_start=now, request_count=7
    )
    hour = timedelta(hours=1)
    assert requests_without_a_row(org.id, now - hour, now + hour) == 7
    assert requests_without_a_row(org.id, now - 2 * hour, now - hour) == 0
