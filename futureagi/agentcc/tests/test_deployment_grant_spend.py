"""What the grants of an agent key spent (OME-4739): one join, and the same sums
as one condition for each grant, which it replaced."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from django.db import connection
from django.db.models import Count, Q, Sum
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import (
    AgentccAPIKey,
    AgentccDeploymentGrant,
    AgentccRequestLog,
)
from agentcc.services.deployment_grants import spend_of
from agentcc.tests.test_mcp_service_provisioning import _org

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _key(org, workspace, **fields):
    key_id = f"key_{uuid.uuid4().hex[:24]}"
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        gateway_key_id=key_id,
        name=key_id,
        **fields,
    )


def _grant(parent, *, age=timedelta(hours=1), **fields):
    made = timezone.now() - age
    return AgentccDeploymentGrant.objects.create(
        api_key=_key(parent.organization, parent.workspace),
        parent_key=parent,
        organization=parent.organization,
        workspace=parent.workspace,
        deployment_id="dep_alpha",
        revision=1,
        spend_cap_micros=5_000_000,
        expires_at=made + timedelta(days=30),
        created_at=made,
        idempotency_key_sha256=uuid.uuid4().hex * 2,
        request_sha256=uuid.uuid4().hex * 2,
        **fields,
    )


def _call(key, cost, *, org=None, age=timedelta(minutes=5), deleted=False):
    row = AgentccRequestLog.no_workspace_objects.create(
        organization=org or key.organization,
        api_key_id=key.gateway_key_id,
        cost=Decimal(cost),
        deleted=deleted,
    )
    # created_at is set by the first save.
    AgentccRequestLog.all_objects.filter(pk=row.pk).update(
        created_at=timezone.now() - age
    )


def _by_terms(grants) -> dict:
    """The sums as they were read before: one condition for each grant."""
    since = Q()
    for grant in grants:
        since |= Q(
            organization_id=grant.organization_id,
            api_key_id=grant.api_key.gateway_key_id,
            created_at__gte=grant.created_at,
        )
    rows = {
        (row["organization_id"], row["api_key_id"]): row
        for row in AgentccRequestLog.no_workspace_objects.filter(since)
        .values("organization_id", "api_key_id")
        .annotate(total=Sum("cost"), calls=Count("id"))
    }
    out = {}
    for grant in grants:
        row = rows.get((grant.organization_id, grant.api_key.gateway_key_id))
        micros = (Decimal(row["total"] if row else 0) * 1_000_000).quantize(
            Decimal(1), rounding=ROUND_HALF_UP
        )
        out[grant.pk] = (int(micros), row["calls"] if row else 0)
    return out


@pytest.fixture
def parent(db):
    org, _, workspace = _org()
    return _key(org, workspace)


def test_no_grant_asks_nothing(db):
    with CaptureQueriesContext(connection) as asked:
        assert spend_of([]) == {}
    assert len(asked) == 0


def test_one_grant_with_and_without_calls(parent):
    grant = _grant(parent)
    assert spend_of([grant]) == {grant.pk: (0, 0)} == _by_terms([grant])
    _call(grant.api_key, "0.000001")
    _call(grant.api_key, "1.25")
    assert spend_of([grant]) == {grant.pk: (1_250_001, 2)} == _by_terms([grant])


def test_only_its_own_calls_since_it_was_made(parent):
    """Not: a call before the grant, a removed call, the parent's, another
    grant's that was not asked for, and one of the same key id elsewhere."""
    grant, other = _grant(parent), _grant(parent)
    elsewhere = Organization.objects.create(name="Another company")
    _call(grant.api_key, "0.5")
    _call(grant.api_key, "7", age=timedelta(hours=2))
    _call(grant.api_key, "7", deleted=True)
    _call(grant.api_key, "7", org=elsewhere)
    _call(parent, "7")
    _call(other.api_key, "7")
    assert spend_of([grant]) == {grant.pk: (500_000, 1)} == _by_terms([grant])


def test_a_call_at_the_moment_the_grant_was_made_counts(parent):
    grant = _grant(parent)
    _call(grant.api_key, "0.5")
    AgentccRequestLog.no_workspace_objects.update(created_at=grant.created_at)
    assert spend_of([grant]) == {grant.pk: (500_000, 1)} == _by_terms([grant])


def test_ended_and_removed_access_keeps_what_it_spent(parent):
    ended = _grant(
        parent, revoked_at=timezone.now(), revoked_reason="deployment_stopped"
    )
    removed = _grant(parent)
    for grant in (ended, removed):
        _call(grant.api_key, "0.75")
    AgentccAPIKey.no_workspace_objects.filter(pk=removed.api_key_id).update(
        deleted=True, status=AgentccAPIKey.REVOKED
    )
    grants = list(
        AgentccDeploymentGrant.objects.filter(
            pk__in=[ended.pk, removed.pk]
        ).select_related("api_key")
    )
    assert len(grants) == 2
    expected = {ended.pk: (750_000, 1), removed.pk: (750_000, 1)}
    assert spend_of(grants) == expected == _by_terms(grants)


def test_a_key_id_that_is_used_again_counts_from_the_grant_asked_for(parent):
    """A key id is unique among the keys that are not removed only."""
    removed, grant = _grant(parent, age=timedelta(hours=3)), _grant(parent)
    AgentccAPIKey.no_workspace_objects.filter(pk=removed.api_key_id).update(
        deleted=True, status=AgentccAPIKey.REVOKED
    )
    key_id = removed.api_key.gateway_key_id
    AgentccAPIKey.no_workspace_objects.filter(pk=grant.api_key_id).update(
        gateway_key_id=key_id
    )
    grant.api_key.refresh_from_db()
    _call(grant.api_key, "0.5")
    _call(grant.api_key, "7", age=timedelta(hours=2))
    assert spend_of([grant]) == {grant.pk: (500_000, 1)} == _by_terms([grant])


def test_two_workspaces_and_two_companies(parent):
    second = Workspace.no_workspace_objects.create(
        name="Second",
        organization=parent.organization,
        is_active=True,
        created_by=parent.workspace.created_by,
    )
    org, _, workspace = _org("Another company")
    parents = [parent, _key(parent.organization, second), _key(org, workspace)]
    grants = []
    for n, key in enumerate(parents, start=1):
        for age in (1, 3):
            grant = _grant(key, age=timedelta(hours=age))
            for _ in range(n):
                _call(grant.api_key, "0.1")
            # Before the younger one was made, after the older one.
            _call(grant.api_key, "0.01", age=timedelta(hours=2))
            grants.append(grant)
    sums = spend_of(grants)
    assert sums == _by_terms(grants)
    assert list(sums.values()) == [
        (100_000, 1),
        (110_000, 2),
        (200_000, 2),
        (210_000, 3),
        (300_000, 3),
        (310_000, 4),
    ]
    # Each asked for alone is the same as asked for with the others.
    assert {
        pk: spent for grant in grants for pk, spent in spend_of([grant]).items()
    } == sums


def test_many_grants_are_one_query_without_a_condition_for_each(parent):
    grants = [_grant(parent) for _ in range(60)]
    for n, grant in enumerate(grants):
        if n % 3:
            _call(grant.api_key, f"0.0000{n:02d}")
    with CaptureQueriesContext(connection) as asked:
        sums = spend_of(grants)
    assert sums == _by_terms(grants)
    assert len(asked) == 1
    assert " OR " not in asked[0]["sql"]
