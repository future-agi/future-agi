"""The list of grants for one deployment: what belongs to the other apps of the
workspace is neither read nor sent."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from agentcc.models import AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services.deployment_grants import key_sha256
from agentcc.tests.test_deployment_grant_spend import _call, _grant
from agentcc.tests.test_deployment_grants_and_adoption import (  # noqa: F401
    gateway,
    urlpatterns,
)
from agentcc.tests.test_mcp_service_provisioning import _ee, _mint, _org, _seed

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

LIST = "/agentcc/agent-keys/{}/grants/"


def _workspace_with_a_key():
    """A company's service client, and the agent key of its workspace."""
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)
    parent_id = _mint(ee, workspace)["agent_key_id"]
    parent = (
        AgentccEEAgentKey.objects.select_related("api_key")
        .get(api_key__gateway_key_id=parent_id)
        .api_key
    )
    # The key's row names no workspace, its binding does. Not saved: for _grant.
    parent.workspace = workspace
    return ee, parent


@pytest.fixture
def world(gateway):  # noqa: F811
    return _workspace_with_a_key()


def _of(parent, deployment, **fields):
    grant = _grant(parent, **fields)
    AgentccDeploymentGrant.objects.filter(pk=grant.pk).update(deployment_id=deployment)
    grant.refresh_from_db()
    return grant


def _ids(response) -> list[str]:
    assert response.status_code == 200, response.json()
    return [item["grant_id"] for item in response.json()["result"]["grants"]]


def test_one_deployment_with_its_live_and_ended_grants_and_their_spend(world):
    ee, parent = world
    ended = _of(
        parent,
        "dep_one",
        age=timedelta(days=40),
        revoked_at=timezone.now() - timedelta(days=9),
        revoked_reason="deployment_stopped",
    )
    live = _of(parent, "dep_one")
    other = _of(parent, "dep_one_more")
    _call(ended.api_key, "0.5", age=timedelta(days=20))
    _call(live.api_key, "1.25")
    _call(other.api_key, "7")

    answer = ee.get(LIST.format(parent.gateway_key_id), {"deployment": "dep_one"})
    assert _ids(answer) == [str(live.pk), str(ended.pk)]
    items = answer.json()["result"]["grants"]
    assert [(item["spent_micros"], item["calls"]) for item in items] == [
        (1_250_000, 1),
        (500_000, 1),
    ]
    # Without the name the list is the whole one, as before.
    whole = _ids(ee.get(LIST.format(parent.gateway_key_id)))
    assert sorted(whole) == sorted(str(grant.pk) for grant in (ended, live, other))


def test_a_deployment_without_grants_has_an_empty_list(world):
    ee, parent = world
    _of(parent, "dep_one")
    url = LIST.format(parent.gateway_key_id)
    for name in ("dep_none", "dep_on", "DEP_ONE", "dep_one' OR 1=1", ""):
        assert _ids(ee.get(url, {"deployment": name})) == []


def test_one_exchange_of_one_deployment(world):
    ee, parent = world
    one, two = _of(parent, "dep_one"), _of(parent, "dep_two")
    exchange = "0198f0aa-0000-7000-8000-000000000001"
    AgentccDeploymentGrant.objects.filter(pk=one.pk).update(
        idempotency_key_sha256=key_sha256(exchange)
    )
    url = LIST.format(parent.gateway_key_id)
    asked = {"exchange_idempotency_key": exchange}
    assert _ids(ee.get(url, asked)) == [str(one.pk)]
    assert _ids(ee.get(url, {**asked, "deployment": "dep_one"})) == [str(one.pk)]
    assert _ids(ee.get(url, {**asked, "deployment": "dep_two"})) == []
    assert _ids(ee.get(url, {"deployment": "dep_two"})) == [str(two.pk)]


def test_the_same_name_under_another_key_is_not_listed(world):
    ee, parent = world
    mine = _of(parent, "dep_one")
    other_ee, other = _workspace_with_a_key()
    other_id = other.gateway_key_id
    theirs = _of(other, "dep_one")
    asked = {"deployment": "dep_one"}
    assert _ids(ee.get(LIST.format(parent.gateway_key_id), asked)) == [str(mine.pk)]
    assert _ids(other_ee.get(LIST.format(other_id), asked)) == [str(theirs.pk)]
    assert ee.get(LIST.format(other_id), asked).status_code in (403, 404)


def test_the_grants_of_other_deployments_are_not_read(world):
    ee, parent = world
    _of(parent, "dep_one")
    for _ in range(5):
        _of(parent, "dep_two")
    url = LIST.format(parent.gateway_key_id)
    with CaptureQueriesContext(connection) as asked:
        assert len(_ids(ee.get(url, {"deployment": "dep_one"}))) == 1
    read = [q["sql"] for q in asked if "agentcc_deployment_grant" in q["sql"]]
    assert read and all("dep_two" not in sql for sql in read)
    assert any("\"deployment_id\" = 'dep_one'" in sql for sql in read)
