"""A deployment grant in the grant list reports what its own gateway key spent.

Each item of ``GET agent-keys/<parent>/grants/`` carries ``spent_micros`` (the
request log's cost of the grant's own key since the grant was made, in integer
micro-dollars, rounded half up) and ``calls`` (the request count). Both are
always present as JSON integers, 0 and 0 for an unused grant. The parent's and
other grants' requests never count, a revoked grant keeps its numbers, and the
whole list is read with one aggregate query. The mint answer is unchanged.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from agentcc.models import AgentccRequestLog
from agentcc.tests import test_deployment_grants as _test_deployment_grants
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    ANSWER_FIELDS,
    _env,
    _grant_model,
    _mint,
    _url,
    gateway,
    urlpatterns,
)

# Shared fixtures, bound by name so pytest finds them in this module.
world = _test_deployment_grants.world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


def _log(org, key, cost, *, at=None, tag="r"):
    row = AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        request_id=f"{tag}-{key}-{cost}-{AgentccRequestLog.objects.count()}",
        model="gpt-4o",
        provider="openai",
        api_key_id=key,
        cost=Decimal(cost),
        status_code=200,
    )
    if at is not None:
        AgentccRequestLog.no_workspace_objects.filter(pk=row.pk).update(created_at=at)
    return row


def _key_of(grant_id):
    return _grant_model().objects.get(pk=grant_id).api_key.gateway_key_id


def _items(ee, parent):
    response = ee.get(_url(parent))
    assert response.status_code == 200, response.json()
    return {i["grant_id"]: i for i in response.json()["result"]["grants"]}


def test_an_unused_grant_reports_zero_integers(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    item = _items(ee, parent)[made["grant_id"]]
    assert item["spent_micros"] == 0 and type(item["spent_micros"]) is int
    assert item["calls"] == 0 and type(item["calls"]) is int


def test_a_grant_reports_its_own_cost_in_micros_and_its_calls(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    key = _key_of(made["grant_id"])
    _log(org, key, "0.400000")
    _log(org, key, "0.350001")
    _log(org, key, "0")
    item = _items(ee, parent)[made["grant_id"]]
    assert item["spent_micros"] == 750001
    assert item["calls"] == 3
    assert type(item["spent_micros"]) is int


def test_the_micros_are_exact_not_float_rounded(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    key = _key_of(made["grant_id"])
    for _ in range(3):
        _log(org, key, "0.100001")
    item = _items(ee, parent)[made["grant_id"]]
    assert item["spent_micros"] == 300003
    assert item["calls"] == 3


def test_other_grants_and_the_parent_never_count(world):
    org, owner, workspace, ee, parent = world
    a = _mint(ee, parent, deployment="dep-a").json()["result"]
    b = _mint(ee, parent, deployment="dep-b").json()["result"]
    _log(org, _key_of(a["grant_id"]), "0.25")
    _log(org, _key_of(b["grant_id"]), "0.50")
    _log(org, _key_of(b["grant_id"]), "0.50")
    _log(org, parent.gateway_key_id, "9.00")
    items = _items(ee, parent)
    assert (items[a["grant_id"]]["spent_micros"], items[a["grant_id"]]["calls"]) == (
        250000,
        1,
    )
    assert (items[b["grant_id"]]["spent_micros"], items[b["grant_id"]]["calls"]) == (
        1000000,
        2,
    )


def test_another_organizations_log_of_the_same_key_id_never_counts(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    from accounts.models import Organization

    stranger = Organization.objects.create(name="stranger")
    _log(stranger, _key_of(made["grant_id"]), "5.00", tag="x")
    item = _items(ee, parent)[made["grant_id"]]
    assert (item["spent_micros"], item["calls"]) == (0, 0)


def test_only_requests_since_the_grant_was_made_count(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    key = _key_of(made["grant_id"])
    _log(org, key, "3.00", at=timezone.now() - timedelta(days=2), tag="old")
    _log(org, key, "0.10")
    item = _items(ee, parent)[made["grant_id"]]
    assert (item["spent_micros"], item["calls"]) == (100000, 1)


def test_a_revoked_grant_keeps_its_numbers(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    _log(org, _key_of(made["grant_id"]), "0.20")
    revoked = ee.delete(
        _url(parent, made["grant_id"]),
        {"reason": "grant_rejected"},
        format="json",
    )
    assert revoked.status_code == 200, revoked.json()
    item = _items(ee, parent)[made["grant_id"]]
    assert item["revoked_at"] is not None
    assert (item["spent_micros"], item["calls"]) == (200000, 1)


def test_the_list_reads_spend_with_the_same_queries_however_many_grants(world):
    org, owner, workspace, ee, parent = world
    first = _mint(ee, parent, deployment="dep-1").json()["result"]
    _log(org, _key_of(first["grant_id"]), "0.10")
    with CaptureQueriesContext(connection) as one:
        assert len(_items(ee, parent)) == 1
    for n in range(2, 6):
        made = _mint(ee, parent, deployment=f"dep-{n}").json()["result"]
        _log(org, _key_of(made["grant_id"]), "0.10")
    with CaptureQueriesContext(connection) as many:
        assert len(_items(ee, parent)) == 5
    assert len(many) == len(one)
    logs = [q for q in many.captured_queries if "agentcc_request_log" in q["sql"]]
    assert len(logs) == 1


def test_the_mint_answer_is_unchanged(world):
    org, owner, workspace, ee, parent = world
    result = _mint(ee, parent, deployment="dep-1").json()["result"]
    assert set(result) == ANSWER_FIELDS
    assert "spent_micros" not in result and "calls" not in result
