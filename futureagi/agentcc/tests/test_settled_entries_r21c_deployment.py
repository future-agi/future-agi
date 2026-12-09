# ruff: noqa: F401, F811
"""The r2.1c deployment provenance of a settled entry, read from the grant store.

A settled ledger row names its call by ``request_id``; the stored gateway
request log for that call names the key that made it; a deployment grant owns
one such key. Pinned here, end to end through the stream:

- a row whose call was made with a grant's key carries
  ``provenance.deployment`` ({deploymentId, revision}) at r2.1c;
- a grant without a revision gives ``deploymentId`` alone;
- a row from any other key, or with no logged key, omits the field, never null;
- a revoked grant's earlier rows still carry it;
- a grant whose deployment id fails the stream's identifier rule is
  quarantined at publication;
- an r2.1b consumer's entries are unchanged;
- the lookup is one query per row.
"""

import json
import secrets
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant, AgentccRequestLog
from agentcc.models.settled_entries import AgentccSettledEntryQuarantine
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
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
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _key(organization, workspace, gateway_key_id):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        key_prefix="pk-test",
        name=f"key-{gateway_key_id}",
        organization=organization,
        workspace=workspace,
    )


def _grant(organization, workspace, gateway_key_id, deployment_id, revision=None):
    parent = _key(organization, workspace, f"parent-{gateway_key_id}")
    return AgentccDeploymentGrant.objects.create(
        api_key=_key(organization, workspace, gateway_key_id),
        parent_key=parent,
        organization=organization,
        workspace=workspace,
        deployment_id=deployment_id,
        revision=revision,
        spend_cap_micros=1_000_000,
        expires_at=timezone.now() + timedelta(days=7),
        idempotency_key_sha256=secrets.token_hex(32),
        request_sha256=secrets.token_hex(32),
    )


def _logged(organization, workspace, row, gateway_key_id):
    """The gateway's stored log of the call behind ``row``, made with a key."""
    return AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id=row.request_id,
        api_key_id=gateway_key_id,
    )


def _provenance(ee, organization):
    entries = _ok(_list(ee, organization, None))["entries"]
    return {entry["entryId"]: entry["provenance"] for entry in entries}


def test_a_row_from_a_grant_key_carries_its_deployment_and_revision(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=3)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-1")

    by_id = _provenance(ee, organization)

    assert by_id[str(row.id)]["deployment"] == {"deploymentId": "dep-1", "revision": 3}
    assert stream.deployment_provenance_for_entry(row) == {
        "deploymentId": "dep-1",
        "revision": 3,
    }


def test_a_grant_without_a_revision_gives_the_deployment_id_alone(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    _grant(organization, workspace, "gw-grant-1", "dep-2", revision=None)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-1")

    by_id = _provenance(ee, organization)

    assert by_id[str(row.id)]["deployment"] == {"deploymentId": "dep-2"}
    assert stream.deployment_provenance_for_entry(row) == {"deploymentId": "dep-2"}


def test_a_row_from_a_key_that_is_no_grant_omits_the_deployment(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    _key(organization, workspace, "gw-plain")
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=1)
    plain = _spend(ledger, organization, 1, workspace=workspace)
    unlogged = _spend(ledger, organization, 2, workspace=workspace)
    unnamed = _spend(ledger, organization, 3, workspace=workspace)
    _logged(organization, workspace, plain, "gw-plain")
    _logged(organization, workspace, unnamed, "")

    by_id = _provenance(ee, organization)

    for row in (plain, unlogged, unnamed):
        assert "deployment" not in by_id[str(row.id)]
        assert stream.deployment_provenance_for_entry(row) is None


def test_a_grant_of_another_organization_is_never_used(
    ledger, organization, workspace, ee, bound, clock, user
):
    _at_r21c(bound)
    other_organization = Organization.objects.create(name="Other org")
    other_ws = Workspace.objects.create(
        organization=other_organization, name="Other", created_by=user
    )
    _grant(other_organization, other_ws, "gw-grant-x", "dep-x", revision=1)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-x")

    assert stream.deployment_provenance_for_entry(row) is None
    assert "deployment" not in _provenance(ee, organization)[str(row.id)]


def test_a_revoked_grants_earlier_rows_still_carry_the_deployment(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    grant = _grant(organization, workspace, "gw-grant-1", "dep-1", revision=2)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-1")
    grant.revoked_at = timezone.now()
    grant.revoked_reason = "operator"
    grant.save(update_fields=["revoked_at", "revoked_reason"])
    AgentccAPIKey.unscoped_objects.filter(pk=grant.api_key_id).update(
        status=AgentccAPIKey.REVOKED
    )

    by_id = _provenance(ee, organization)

    assert by_id[str(row.id)]["deployment"] == {"deploymentId": "dep-1", "revision": 2}


def test_a_grant_whose_deployment_id_fails_the_identifier_rule_is_quarantined(
    ledger, organization, workspace, ee, bound, clock, monkeypatch
):
    _at_r21c(bound)
    _grant(organization, workspace, "gw-grant-1", "dep-ok", revision=1)
    _grant(organization, workspace, "gw-grant-2", "dep-bad", revision=1)
    # The table's own check holds the same rule, so no stored id can fail it;
    # narrow the rule here to pin what the stream does if one ever does.
    rule = stream.is_identifier
    monkeypatch.setattr(
        stream, "is_identifier", lambda value: value != "dep-bad" and rule(value)
    )
    ok_row = _spend(ledger, organization, 1, workspace=workspace)
    bad_row = _spend(ledger, organization, 2, workspace=workspace)
    _logged(organization, workspace, ok_row, "gw-grant-1")
    _logged(organization, workspace, bad_row, "gw-grant-2")

    response = _list(ee, organization, None)
    (entry,) = _ok(response)["entries"]

    assert entry["entryId"] == str(ok_row.id)
    assert entry["provenance"]["deployment"] == {
        "deploymentId": "dep-ok",
        "revision": 1,
    }
    assert "dep-bad" not in response.content.decode()
    quarantined = AgentccSettledEntryQuarantine.objects.get(entry_id=bad_row.id)
    assert quarantined.reason == "deployment"


def test_an_r21b_consumer_gets_unchanged_entries_for_a_grant_row(
    ledger, organization, workspace, ee, bound, clock
):
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=3)
    row = _spend(ledger, organization, 1, workspace=workspace)
    _logged(organization, workspace, row, "gw-grant-1")

    response = _list(ee, organization, None)
    (entry,) = _ok(response)["entries"]

    assert entry["schema"] == ENTRY_V21B
    assert set(entry["provenance"]) == {"kind", "binding", "evidenceRef"}
    assert b"deployment" not in response.content
    assert b"dep-1" not in response.content


def test_the_lookup_is_one_query_per_row(
    ledger, organization, workspace, django_assert_num_queries
):
    _grant(organization, workspace, "gw-grant-1", "dep-1", revision=3)
    granted = _spend(ledger, organization, 1, workspace=workspace)
    plain = _spend(ledger, organization, 2, workspace=workspace)
    _logged(organization, workspace, granted, "gw-grant-1")

    with django_assert_num_queries(1):
        assert stream.deployment_provenance_for_entry(granted) is not None
    with django_assert_num_queries(1):
        assert stream.deployment_provenance_for_entry(plain) is None
