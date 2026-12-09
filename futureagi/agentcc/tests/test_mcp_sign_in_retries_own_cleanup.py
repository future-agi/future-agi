"""After an admin removes an app a person had connected and sets it up again,
the person's next sign-in retries their own cleanup first, as their
Disconnect would, and goes ahead when it finishes. Only a cleanup that still
fails refuses the sign-in with ``cleanup_pending``. Nobody else's cleanup and
no shared account's cleanup is retried by it.

Requests go through the real routes; the vendor and the gateway's cache purge
are local fakes, so nothing reaches a network.
"""

from collections import Counter
from unittest.mock import patch

import pytest

from agentcc.models.mcp_cleanup_receipt import AgentccMCPCleanupReceipt as Receipt
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests import test_mcp_connections as own
from agentcc.tests.mcp_upstream_oauth_helpers import SERVER_ID, START, FakeVendor
from agentcc.tests.test_mcp_personal_boundary import bearer
from agentcc.tests.test_mcp_personal_lifecycle import GATEWAY, _person, pushes

pytestmark = pytest.mark.django_db
_settings = own._settings
config = own.config
purges = own.purges
pushes = pushes

START_PATH = START.format(SERVER_ID)


def _failing_purge(*args, **kwargs):
    return False


def _account(person):
    return Credential.objects.get(scope="user", kind="oauth", user=person)


def _steps(row):
    return Counter(
        (r.trigger, r.step, r.outcome, r.reason)
        for r in Receipt.objects.filter(credential=row)
    )


def _removed_and_set_up_again(auth_client, organization):
    """The admin removes the app through the real route while the gateway's
    purge fails, then sets the same app up again."""
    with patch.object(connect.gateway_credentials, "purge", _failing_purge):
        removed = auth_client.post(
            f"{GATEWAY}/remove-mcp-server/", {"server_id": SERVER_ID}, format="json"
        )
    assert removed.status_code == 200, removed.content
    own._set_server(organization, SERVER_ID, own._servers()[SERVER_ID])


def test_the_next_sign_in_retries_the_persons_own_cleanup_and_goes_ahead(
    auth_client, organization, workspace, config, pushes, purges
):
    fake = FakeVendor()
    mate = _person(organization, workspace)
    client = bearer(mate)
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        own._connect(client, fake)
        _removed_and_set_up_again(auth_client, organization)
        old = _account(mate)
        assert (old.status, old.gateway_purge_pending) == ("revoked", True)
        purges.clear()
        started = client.post(START_PATH, {}, format="json")
    assert started.status_code == 200, started.content
    assert started.json()["result"]["authorize_url"]
    old.refresh_from_db()
    assert (old.gateway_purge_pending, old.oauth_revoke_pending) == (False, False)
    assert purges == [(str(organization.pk), SERVER_ID, str(mate.pk))]
    steps = _steps(old)
    assert steps[("disconnect", "gateway_purge", "confirmed", "")] == 1
    assert (
        sum(1 for key in steps if key[1] == "vendor_revocation" and key[2] != "pending")
        == 1
    )


def test_a_sign_in_whose_retry_still_fails_is_refused_with_cleanup_pending(
    auth_client, organization, workspace, config, pushes
):
    fake = FakeVendor()
    mate = _person(organization, workspace)
    client = bearer(mate)
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        own._connect(client, fake)
        _removed_and_set_up_again(auth_client, organization)
        with patch.object(connect.gateway_credentials, "purge", _failing_purge):
            blocked = client.post(START_PATH, {}, format="json")
    assert blocked.status_code == 409, blocked.content
    assert blocked.json()["code"] == "cleanup_pending"
    old = _account(mate)
    assert (old.status, old.gateway_purge_pending) == ("revoked", True)
    assert _steps(old)[("disconnect", "gateway_purge", "confirmed", "")] == 0


def test_a_sign_in_retries_no_one_elses_cleanup_and_no_shared_account(
    auth_client, organization, workspace, config, pushes, purges
):
    fake = FakeVendor()
    mate = _person(organization, workspace)
    other = _person(organization, workspace)
    mate_client, other_client = bearer(mate), bearer(other)
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        own._connect(mate_client, fake)
        own._connect(other_client, fake)
        _removed_and_set_up_again(auth_client, organization)
        theirs = _account(other)
        # A shared account of the same app whose cleanup is also outstanding.
        shared = Credential.objects.get(pk=theirs.pk)
        shared.pk = None
        shared.id = None
        shared.scope = "shared"
        shared.user = None
        shared.save()
        theirs_before = _steps(theirs)
        purges.clear()
        started = mate_client.post(START_PATH, {}, format="json")
    # Whether or not this sign-in goes ahead, it purges only the caller's own.
    assert started.status_code in (200, 409), started.content
    assert all(call[2] == str(mate.pk) for call in purges), purges
    theirs.refresh_from_db()
    shared.refresh_from_db()
    assert (theirs.gateway_purge_pending, theirs.oauth_revoke_pending) == (True, True)
    assert (shared.gateway_purge_pending, shared.oauth_revoke_pending) == (True, True)
    assert _steps(theirs) == theirs_before
    assert _steps(shared) == Counter()
    assert len(fake.revoked) <= 1
