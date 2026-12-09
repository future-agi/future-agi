# ruff: noqa: F401, F811
"""The r2.1d settled-entry arm: the gateway key behind a settled call.

One-key contract r2.1d adds one optional field to a settled entry's workspace
provenance, ``provenance.key`` ({gatewayKeyId}), so spend can be grouped by the
gateway key its calls used. Pinned here, end to end through the stream:

- a consumer provisioned at r2.1d gets schema ``.../v2.1d`` and, on its own
  workspace binding only, ``provenance.key`` with the ``gateway_key_id`` of the
  key the settled call used, next to ``deployment`` when a grant made the call;
- the key comes only from the stored request log row of the settled call and
  only when an AgentccAPIKey of the binding's own organization has that id;
  otherwise the field is omitted, never null, never another organization's;
- the field holds the gateway key id and nothing else;
- r2.1b and r2.1c consumers get exactly the bytes they got before;
- a page resolves its keys in a fixed number of queries.
"""

import json
import secrets
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant, AgentccRequestLog
from agentcc.models.settled_entries import AgentccSettledEntriesConsumer
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    CONSUMER,
    EE_ORG,
    _ack,
    _list,
    _ok,
    _spend,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)
from agentcc.tests.test_settled_entries_r21c import (  # noqa: F401
    ENTRY_V21B,
    ENTRY_V21C,
    _at_r21c,
    bound,
    other_workspace,
)
from agentcc.tests.test_settled_entries_r21c_deployment import (  # noqa: F401
    _grant,
    _key,
    _logged,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

ENTRY_V21D = "omega-ee/one-key-settled-entry/v2.1d"
LOG_TABLE = AgentccRequestLog._meta.db_table
KEY_TABLE = AgentccAPIKey._meta.db_table


def _at_r21d(consumer):
    return stream.set_contract_revision(consumer, "r2.1d")


def _entries(ee, organization):
    return _ok(_list(ee, organization, None))["entries"]


def _provenance(ee, organization):
    return {
        entry["entryId"]: entry["provenance"] for entry in _entries(ee, organization)
    }


@pytest.fixture
def other_organization(user):
    organization = Organization.objects.create(name="Other org")
    Workspace.objects.create(organization=organization, name="Other", created_by=user)
    return organization


def _foreign_key(other_organization, gateway_key_id):
    return _key(
        other_organization,
        Workspace.objects.filter(organization=other_organization).first(),
        gateway_key_id,
    )


# --- the revision ------------------------------------------------------------------


def test_the_revision_is_served_and_answers_the_v21d_schema(
    ledger, organization, workspace, ee, bound, clock
):
    assert "r2.1d" in stream.SERVED_REVISIONS
    assert stream.ENTRY_SCHEMAS["r2.1d"] == ENTRY_V21D
    _key(organization, workspace, "gw-own")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-own")

    moved = _at_r21d(bound)

    assert moved.contract_revision == "r2.1d"
    (entry,) = _entries(ee, organization)
    assert entry["schema"] == ENTRY_V21D


def test_the_operator_command_provisions_the_revision(organization, consumer, clock):
    out = StringIO()
    call_command(
        "agentcc_settled_entries_consumer",
        "set-revision",
        "--consumer-id",
        CONSUMER,
        "--revision",
        "r2.1d",
        stdout=out,
    )
    assert (
        AgentccSettledEntriesConsumer.objects.get(
            consumer_id=CONSUMER
        ).contract_revision
        == "r2.1d"
    )


# --- 1. only the consumer's own provisioned workspace binding ------------------------


def test_a_call_made_with_the_orgs_own_key_carries_that_key(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    _key(organization, workspace, "gw-own")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-own")

    provenance = _provenance(ee, organization)[str(row.id)]

    assert provenance == {
        "kind": "workspace",
        "binding": {
            "orgId": EE_ORG,
            "faOrgId": str(organization.pk),
            "workspaceId": "ee-ws-1",
            "faWorkspaceId": str(workspace.pk),
        },
        "evidenceRef": f"fa-ledger-entry:{row.id}",
        "key": {"gatewayKeyId": "gw-own"},
    }
    assert stream.gateway_key_for_entry(row) == "gw-own"


def test_a_deployment_grant_key_carries_both_the_deployment_and_the_key(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=3)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-1")

    provenance = _provenance(ee, organization)[str(row.id)]

    assert provenance["deployment"] == {"deploymentId": "dep-1", "revision": 3}
    assert provenance["key"] == {"gatewayKeyId": "gw-grant-1"}


def test_a_row_of_another_workspace_or_none_never_carries_a_key(
    ledger, organization, workspace, other_workspace, ee, bound, clock
):
    _at_r21d(bound)
    _key(organization, workspace, "gw-own")
    own = _spend(ledger, organization, 1, workspace=workspace)
    elsewhere = _spend(ledger, organization, 2, workspace=other_workspace)
    nowhere = _spend(ledger, organization, 3)
    for row in (own, elsewhere, nowhere):
        _logged(organization, workspace, row, "gw-own")

    by_id = _provenance(ee, organization)

    assert by_id[str(own.id)]["key"] == {"gatewayKeyId": "gw-own"}
    assert by_id[str(elsewhere.id)]["kind"] == "other_workspace_or_product"
    assert "key" not in by_id[str(elsewhere.id)]
    assert by_id[str(nowhere.id)] == {"kind": "unknown"}


def test_an_unbound_consumer_never_gets_a_key(
    ledger, organization, workspace, ee, consumer, clock
):
    _at_r21d(consumer)
    _key(organization, workspace, "gw-own")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-own")

    (entry,) = _entries(ee, organization)

    assert entry["provenance"] == {"kind": "unknown"}


# --- 2. absent, never null ----------------------------------------------------------


def test_a_row_with_no_logged_key_omits_the_field(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    _key(organization, workspace, "gw-own")
    unlogged = _spend(ledger, organization, 1, workspace=workspace)
    unnamed = _spend(ledger, organization, 2, workspace=workspace)
    _logged(organization, workspace, unnamed, "")

    by_id = _provenance(ee, organization)

    for row in (unlogged, unnamed):
        assert "key" not in by_id[str(row.id)]
        assert stream.gateway_key_for_entry(row) is None
    assert "null" not in json.dumps(by_id)


# --- 3. only from the settled call's own request log row ----------------------------


def test_the_key_comes_from_the_log_row_never_from_request_data(
    ledger, organization, workspace, ee, bound, clock, other_organization
):
    _at_r21d(bound)
    _key(organization, workspace, "gw-own")
    _key(organization, workspace, "gw-claimed")
    row = _spend(ledger, organization, 1, workspace=workspace)
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id=row.request_id,
        api_key_id="gw-own",
        metadata={"key_id": "gw-claimed", "gateway_key_id": "gw-claimed"},
        request_body={"gateway_key_id": "gw-claimed", "key": "gw-claimed"},
        request_headers={"x-agentcc-key-id": "gw-claimed"},
    )
    # Another organization's log of the same request id names a key too.
    _foreign_key(other_organization, "gw-foreign")
    AgentccRequestLog.no_workspace_objects.create(
        organization=other_organization,
        request_id=row.request_id,
        api_key_id="gw-foreign",
    )

    provenance = _provenance(ee, organization)[str(row.id)]

    assert provenance["key"] == {"gatewayKeyId": "gw-own"}
    assert "gw-claimed" not in json.dumps(provenance)
    assert "gw-foreign" not in json.dumps(provenance)


# --- 5 and 8. the key must belong to the binding's own organization ------------------


def test_a_log_row_naming_another_orgs_key_publishes_no_key(
    ledger, organization, workspace, ee, bound, clock, other_organization
):
    _at_r21d(bound)
    _foreign_key(other_organization, "gw-foreign")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-foreign")

    provenance = _provenance(ee, organization)[str(row.id)]

    assert provenance["kind"] == "workspace"
    assert "key" not in provenance
    assert "gw-foreign" not in json.dumps(provenance)
    assert stream.gateway_key_for_entry(row) is None


def test_a_key_id_with_no_key_row_publishes_no_key(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-no-such-key")

    provenance = _provenance(ee, organization)[str(row.id)]

    assert "key" not in provenance
    assert stream.gateway_key_for_entry(row) is None


def test_a_revoked_keys_earlier_rows_still_carry_the_key(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    key = _key(organization, workspace, "gw-old")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-old")
    AgentccAPIKey.unscoped_objects.filter(pk=key.pk).update(
        status=AgentccAPIKey.REVOKED
    )

    assert _provenance(ee, organization)[str(row.id)]["key"] == {
        "gatewayKeyId": "gw-old"
    }


# --- 6. the gateway key id and nothing else ------------------------------------------


def test_the_key_object_holds_the_gateway_key_id_and_nothing_else(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    key = AgentccAPIKey.objects.create(
        gateway_key_id="gw-own",
        key_prefix="PFX-SENTINEL",
        key_hash="HASH-SENTINEL" + "0" * 51,
        name="NAME-SENTINEL",
        owner="OWNER-SENTINEL",
        organization=organization,
        workspace=workspace,
        metadata={"provider_key_id": "BYO-SENTINEL"},
    )
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-own")

    (entry,) = _entries(ee, organization)
    text = json.dumps(entry)

    assert entry["provenance"]["key"] == {"gatewayKeyId": "gw-own"}
    assert list(entry["provenance"]["key"]) == ["gatewayKeyId"]
    for sentinel in (
        "PFX-SENTINEL",
        "HASH-SENTINEL",
        "NAME-SENTINEL",
        "OWNER-SENTINEL",
        "BYO-SENTINEL",
        str(key.pk),
    ):
        assert sentinel not in text


# --- 4. r2.1b and r2.1c are byte-identical to what they were -------------------------


def _expected(consumer, row, schema, *, deployment=None):
    provenance = {
        "kind": "workspace",
        "binding": {
            "orgId": EE_ORG,
            "faOrgId": str(consumer.organization_id),
            "workspaceId": "ee-ws-1",
            "faWorkspaceId": str(consumer.workspace_id),
        },
        "evidenceRef": f"fa-ledger-entry:{row.id}",
    }
    if deployment is not None:
        provenance["deployment"] = deployment
    return {
        "schema": schema,
        "faOrgId": str(consumer.organization_id),
        "requestId": row.request_id,
        "entryId": str(row.id),
        "sequence": "1",
        "reservationId": row.idempotency_key,
        "settlementId": row.idempotency_key,
        "settledAtMs": stream._ms(row.occurred_at),
        "reservedMax": stream._money(1250),
        "actual": stream._money(1250),
        "released": stream._money(0),
        "chargePolicy": {"mode": "charged", "policyRef": stream.DEFAULT_POLICY_REF},
        "provenance": provenance,
    }


def _canonical(entry):
    return json.dumps(entry, sort_keys=True, separators=(",", ":"))


def test_r21b_entries_are_unchanged_by_a_logged_key(
    ledger, organization, workspace, ee, bound, clock
):
    _key(organization, workspace, "gw-own")
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-own")

    (entry,) = _entries(ee, organization)

    assert entry["schema"] == ENTRY_V21B
    assert _canonical(entry) == _canonical(_expected(bound, row, ENTRY_V21B))
    assert "gw-own" not in json.dumps(entry)


def test_r21c_entries_are_unchanged_by_a_logged_key(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=3)
    _key(organization, workspace, "gw-own")
    granted = _spend(ledger, organization, 1, workspace=workspace)
    plain = _spend(ledger, organization, 2, workspace=workspace)
    _logged(organization, workspace, granted, "gw-grant-1")
    _logged(organization, workspace, plain, "gw-own")

    first, second = _entries(ee, organization)
    bound.refresh_from_db()

    deployment = {"deploymentId": "dep-1", "revision": 3}
    assert _canonical(first) == _canonical(
        _expected(bound, granted, ENTRY_V21C, deployment=deployment)
    )
    expected_plain = _expected(bound, plain, ENTRY_V21C)
    expected_plain["sequence"] = "2"
    assert _canonical(second) == _canonical(expected_plain)
    assert "gw-own" not in json.dumps([first, second])
    assert "gw-grant-1" not in json.dumps([first, second])


# --- the page resolves its keys in a fixed number of queries ------------------------


def _fill(ledger, organization, workspace, count):
    _key(organization, workspace, "gw-plain")
    for n in range(1, count + 1):
        row = _spend(ledger, organization, n, workspace=workspace)
        if n % 2:
            _grant(organization, workspace, f"gw-grant-{n}", f"dep-{n}", revision=n)
            _logged(organization, workspace, row, f"gw-grant-{n}")
        else:
            _logged(organization, workspace, row, "gw-plain")


def _page_queries(ee, organization, cursor):
    with CaptureQueriesContext(connection) as captured:
        page = _ok(_list(ee, organization, cursor))
    sql = [q["sql"] for q in captured.captured_queries]
    return (
        page,
        len([s for s in sql if LOG_TABLE in s]),
        len([s for s in sql if KEY_TABLE in s]),
        len(sql),
    )


def test_a_page_of_fifty_uses_no_more_provenance_queries_than_a_page_of_one(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    _fill(ledger, organization, workspace, 1)
    assert stream.publish_backlog(ledger, organization)
    first, one_log, one_key, one_all = _page_queries(ee, organization, None)
    (entry,) = first["entries"]
    assert entry["provenance"]["key"] == {"gatewayKeyId": "gw-grant-1"}
    ack = _ok(_ack(ee, organization, first["cursor"], first["pageId"]))

    for n in range(2, 52):
        row = _spend(ledger, organization, n, workspace=workspace)
        _logged(organization, workspace, row, "gw-plain")
    assert stream.publish_backlog(ledger, organization)
    page, fifty_log, fifty_key, fifty_all = _page_queries(
        ee, organization, ack["nextCursor"]
    )

    assert len(page["entries"]) == 50
    assert all(
        e["provenance"]["key"] == {"gatewayKeyId": "gw-plain"} for e in page["entries"]
    )
    assert fifty_log <= one_log
    # The key organization check is one query for the whole batch.
    assert fifty_key <= max(one_key, 1)
    assert fifty_all <= one_all


# --- the synthetic entries EE builds its decoder against ----------------------------

FIXTURES = Path(__file__).parent / "fixtures" / "settled_entries_r21d"


def _shape(value):
    """The keys of a document, recursively, without its values."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    return None


@pytest.mark.parametrize(
    ("name", "key", "deployment"),
    [
        ("key_only.json", "gw-own", False),
        ("key_and_deployment.json", "gw-grant-1", True),
        ("no_key.json", None, False),
    ],
)
def test_the_fixture_entries_have_the_shape_the_stream_emits(
    name, key, deployment, ledger, organization, workspace, ee, bound, clock
):
    _at_r21d(bound)
    fixture = json.loads((FIXTURES / name).read_text())
    row = _spend(ledger, organization, 1, workspace=workspace)
    if deployment:
        _grant(organization, workspace, key, "dep-1", revision=3)
    elif key:
        _key(organization, workspace, key)
    if key:
        _logged(organization, workspace, row, key)

    (entry,) = _entries(ee, organization)

    assert _shape(entry) == _shape(fixture)
    assert fixture["schema"] == ENTRY_V21D
    assert ("key" in fixture["provenance"]) == (key is not None)
    text = (FIXTURES / name).read_text()
    assert "null" not in text
