"""Hosted connect for an app's own end users, slice 2: finishing a connection.

The hosted page (slice 1) consumed a link and bound the browser. Slice 2 runs
the existing upstream connect for the end user from it, but only after the
developer's backend confirms the connection for the user it signed in (the
design's account-linking CSRF control), and stores the credential under the
end user. Each test is one property (agentcc/docs/HOSTED-CONNECT-END-USERS.md,
"Slice 2" and "Forwarded links"). The vendor is ``FakeVendor``.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from agentcc.models.hosted_connect import AgentccEndUser, AgentccEndUserConnectLink
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    CONSOLE,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_ID,
    FakeVendor,
    seed_config,
)
from agentcc.tests.test_hosted_connect_end_users import (
    HOSTED,
    MINT,
    PREVIEW_ENV,
    _key_client,
    _link_of,
    _minted,
    _open,
    _owner_org,
    _register_return_origin,
)

pytestmark = pytest.mark.django_db

CONFIRM = "/agentcc/connect-links/{}/confirm/"
CONTINUE = "/agentcc/hosted-connect/{}/{}/continue/"
EXTERNAL = "customer-user-42"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch, organization):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    # Off unless set to "true"; these tests exercise it switched on.
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)


@pytest.fixture
def vendor():
    fake = FakeVendor()
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        yield fake


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


@pytest.fixture
def backend(organization, user, config):
    return _key_client(organization, user)


# The proof each opened link handed its browser, by link id.
PROOFS = {}


def proof_in(response):
    """The connect proof in the fragment of the opening redirect."""
    assert response.status_code == 303, response.content
    return parse_qs(urlsplit(response["Location"]).fragment)["connect_proof"][0]


def _opened(backend, organization):
    """A minted link opened in a fresh browser: (browser, link row). The proof
    the opening handed that browser is kept for ``_confirm``."""
    minted = _minted(backend, external_user_id=EXTERNAL)
    browser = Client()
    opened = _open(organization.pk, _link_of(minted["url"]), browser)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    PROOFS[link.pk] = proof_in(opened)
    return browser, link


def _confirm(backend, link, external_user_id=EXTERNAL, proof=None):
    return backend.post(
        CONFIRM.format(link.pk),
        {
            "external_user_id": external_user_id,
            "connect_proof": PROOFS.get(link.pk, "") if proof is None else proof,
        },
        format="json",
    )


def _continue(browser, organization, link):
    return browser.post(CONTINUE.format(organization.pk, link.pk))


def _finish(browser, vendor, response, **params):
    """The vendor's sign-in and the callback in the browser."""
    assert response.status_code == 302, response.content
    code, state = vendor.authorize(response["Location"])
    query = {"code": code, "state": state, "iss": ISSUER}
    query.update(params)
    return browser.get(CALLBACK_PATH, query)


def _end_user_rows(organization):
    return AgentccMCPCredential.objects.filter(
        organization=organization, server_id=SERVER_ID, scope="end_user"
    )


def _no_credentials(organization):
    return not AgentccMCPCredential.objects.filter(
        organization=organization, server_id=SERVER_ID
    ).exists()


def test_mint_names_the_link_so_the_backend_can_confirm_it(backend):
    minted = _minted(backend)
    assert uuid.UUID(minted["link_id"])


def test_a_connection_completes_after_the_backend_confirms(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200

    done = _finish(browser, vendor, _continue(browser, organization, link))

    assert done.status_code == 200, done.content
    (row,) = _end_user_rows(organization)
    assert row.end_user.external_user_id == EXTERNAL
    assert row.kind == "oauth" and row.status == "active"


def test_a_credential_is_stored_under_the_end_user_not_a_person(
    organization, user, backend, vendor
):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    _finish(browser, vendor, _continue(browser, organization, link))

    (row,) = AgentccMCPCredential.objects.filter(organization=organization)
    assert row.scope == "end_user"
    assert row.user_id is None
    assert row.end_user == AgentccEndUser.objects.get()
    assert not AgentccMCPCredential.objects.filter(scope="user").exists()


def test_a_forwarded_link_cannot_complete_without_the_developer_confirm(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)

    waiting = _continue(browser, organization, link)

    # Back to the page that waits, never a redirect to the vendor.
    assert waiting.status_code == 303
    assert waiting["Location"] == CONTINUE.format(organization.pk, link.pk)
    assert not AgentccMCPConnectState.objects.exists()
    assert vendor.requests == []
    assert _no_credentials(organization)


def test_a_confirm_withdrawn_before_the_callback_stops_the_connection(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    started = _continue(browser, organization, link)
    AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(confirmed_at=None)

    done = _finish(browser, vendor, started)

    assert done.status_code == 400
    assert _no_credentials(organization)
    assert vendor.issued == []  # no code was exchanged


def test_only_the_links_own_org_backend_can_confirm(organization, backend):
    _, link = _opened(backend, organization)
    _, other_backend = _owner_org()

    assert _confirm(other_backend, link).status_code == 404
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at is None


def test_a_confirm_for_another_end_user_is_refused(organization, backend):
    _, link = _opened(backend, organization)

    assert _confirm(backend, link, external_user_id="someone-else").status_code == 404
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at is None


def test_a_confirm_needs_an_org_api_key(organization, backend, auth_client):
    _, link = _opened(backend, organization)

    assert (
        auth_client.post(
            CONFIRM.format(link.pk), {"external_user_id": EXTERNAL}, format="json"
        ).status_code
        == 403
    )
    assert APIClient().post(CONFIRM.format(link.pk), {}, format="json").status_code in (
        401,
        403,
    )
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at is None


def test_an_unopened_link_cannot_be_confirmed(organization, backend):
    minted = _minted(backend, external_user_id=EXTERNAL)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])

    assert _confirm(backend, link, proof="A" * 43).status_code == 404
    assert link.confirmed_at is None


def test_continue_needs_the_browser_the_link_was_opened_in(
    organization, backend, vendor
):
    _, link = _opened(backend, organization)
    _confirm(backend, link)

    other = _continue(Client(), organization, link)

    assert other.status_code == 403
    assert other.json()["code"] == "link_invalid"
    assert not AgentccMCPConnectState.objects.exists()


def test_the_vendor_callback_needs_the_browser_that_continued(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    started = _continue(browser, organization, link)

    stranger = _finish(Client(), vendor, started)

    assert stranger.status_code == 400
    assert b"another browser" in stranger.content
    assert _no_credentials(organization)


def test_a_completed_link_cannot_connect_again(organization, backend, vendor):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    assert (
        _finish(browser, vendor, _continue(browser, organization, link)).status_code
        == 200
    )

    again = _continue(browser, organization, link)

    assert again.status_code == 403
    assert again.json()["code"] == "link_invalid"
    assert _end_user_rows(organization).count() == 1


def test_a_replayed_callback_is_refused(organization, backend, vendor):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    started = _continue(browser, organization, link)
    code, state = vendor.authorize(started["Location"])
    params = {"code": code, "state": state, "iss": ISSUER}
    assert browser.get(CALLBACK_PATH, params).status_code == 200

    assert browser.get(CALLBACK_PATH, params).status_code == 400
    assert _end_user_rows(organization).count() == 1


def test_an_expired_link_cannot_continue(organization, backend, vendor):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    response = _continue(browser, organization, link)

    assert response.status_code == 403
    assert response.json()["code"] == "link_invalid"
    assert not AgentccMCPConnectState.objects.exists()


def test_another_orgs_link_gives_the_same_refusal(organization, backend, vendor):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    other_org, _ = _owner_org()

    response = _continue(browser, other_org, link)

    assert response.status_code == 403
    assert response.json() == _continue(Client(), organization, link).json()
    assert response.json()["code"] == "link_invalid"


def test_an_unknown_link_gives_the_same_refusal(organization, backend):
    response = Client().post(CONTINUE.format(organization.pk, uuid.uuid4()))

    assert response.status_code == 403
    assert response.json()["code"] == "link_invalid"


def test_the_continue_page_shows_the_forwarding_warning(organization, backend):
    browser, link = _opened(backend, organization)

    # An unconfirmed continue goes back to the waiting page; the warning is there.
    posted = _continue(browser, organization, link)
    waiting = browser.get(posted["Location"])

    assert b"close this page" in waiting.content
    assert b"If someone sent you this link, close this page." in waiting.content


def test_the_flag_set_to_true_turns_it_on(organization, backend, monkeypatch):
    monkeypatch.setenv(PREVIEW_ENV, "true")
    assert backend.post(MINT, {}, format="json").status_code != 404


@pytest.mark.parametrize("value", ["", "false", "0"])
def test_a_flag_set_off_still_404s_before_auth(
    organization, backend, value, monkeypatch
):
    browser, link = _opened(backend, organization)
    monkeypatch.setenv(PREVIEW_ENV, value)

    for response in (
        APIClient().post(CONFIRM.format(link.pk), {}, format="json"),
        _confirm(backend, link),
        _continue(browser, organization, link),
        Client().get(HOSTED.format(organization.pk)),
    ):
        assert response.status_code == 404
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at is None


def test_a_completed_connection_purges_only_that_end_users_gateway_slot(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200

    with patch.object(connect.gateway_credentials, "purge", return_value=True) as purge:
        done = _finish(browser, vendor, _continue(browser, organization, link))

    assert done.status_code == 200, done.content
    purge.assert_called_once_with(
        str(organization.pk), SERVER_ID, None, end_user_id=EXTERNAL
    )


def test_a_revoke_ends_a_connect_already_started_for_that_end_user(
    organization, backend, vendor
):
    from agentcc.tests.test_hosted_connect_end_user_accounts import (
        ONE,
        _connected,
    )

    earlier = _connected(organization, EXTERNAL)
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    started = _continue(browser, organization, link)
    assert started.status_code == 302
    assert AgentccMCPConnectState.objects.filter(link=link).exists()

    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert backend.delete(ONE.format(earlier.pk)).status_code == 200
        finished = _finish(browser, vendor, started)

    assert finished.status_code != 200
    assert not AgentccMCPConnectState.objects.filter(
        organization=organization, end_user__external_user_id=EXTERNAL
    ).exists()
    assert not _end_user_rows(organization).filter(status="active").exists()


def test_revoking_an_end_user_ends_their_connect_even_with_no_connection_yet(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    started = _continue(browser, organization, link)
    assert started.status_code == 302

    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert (
            backend.delete(f"/agentcc/end-users/{EXTERNAL}/accounts/").status_code
            == 200
        )
        finished = _finish(browser, vendor, started)

    assert finished.status_code != 200
    assert not _end_user_rows(organization).exists()


def test_a_revoke_of_one_end_user_leaves_another_end_users_connect(
    organization, backend, vendor
):
    other = AgentccEndUser.objects.create(
        organization=organization, external_user_id="someone-else"
    )
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    started = _continue(browser, organization, link)
    assert started.status_code == 302

    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert (
            backend.delete("/agentcc/end-users/someone-else/accounts/").status_code
            == 200
        )
        finished = _finish(browser, vendor, started)

    assert finished.status_code == 200, finished.content
    assert (
        _end_user_rows(organization).filter(end_user__external_user_id=EXTERNAL).count()
        == 1
    )
    assert other.pk


def test_a_revoke_ends_a_confirmed_link_that_has_not_continued_yet(
    organization, backend, vendor
):
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200

    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert (
            backend.delete(f"/agentcc/end-users/{EXTERNAL}/accounts/").status_code
            == 200
        )
        continued = _continue(browser, organization, link)

    assert continued.status_code == 403
    assert "Location" not in continued
    assert not AgentccMCPConnectState.objects.filter(link=link).exists()
    assert not _end_user_rows(organization).exists()
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).completed_at is not None


def test_a_revoke_by_connection_ends_the_users_open_links_for_that_server(
    organization, backend, vendor
):
    from agentcc.tests.test_hosted_connect_end_user_accounts import (
        ONE,
        _connected,
    )

    earlier = _connected(organization, EXTERNAL)
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200

    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert backend.delete(ONE.format(earlier.pk)).status_code == 200
        continued = _continue(browser, organization, link)

    assert continued.status_code == 403
    assert not _end_user_rows(organization).filter(status="active").exists()


def test_an_unconfirmed_open_link_cannot_be_confirmed_after_a_revoke(
    organization, backend
):
    _, link = _opened(backend, organization)
    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert (
            backend.delete(f"/agentcc/end-users/{EXTERNAL}/accounts/").status_code
            == 200
        )
    assert _confirm(backend, link).status_code == 404
    assert AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at is None


def test_a_revoke_leaves_another_end_users_open_link_alone(
    organization, backend, vendor
):
    AgentccEndUser.objects.create(
        organization=organization, external_user_id="someone-else"
    )
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    with patch.object(connect.gateway_credentials, "purge", return_value=True):
        assert (
            backend.delete("/agentcc/end-users/someone-else/accounts/").status_code
            == 200
        )
        continued = _continue(browser, organization, link)
    assert continued.status_code == 302


def test_a_failed_gateway_purge_after_a_reconnect_is_logged_with_ids_only(
    organization, backend, vendor
):
    from structlog.testing import capture_logs

    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    with (
        patch.object(
            connect.gateway_credentials.GatewayAdminClient,
            "request",
            side_effect=GatewayClientError("down"),
        ),
        capture_logs() as logs,
    ):
        done = _finish(browser, vendor, _continue(browser, organization, link))
    assert done.status_code == 200, done.content
    failed = [e for e in logs if e.get("event") == "mcp_credentials_purge_failed"]
    assert len(failed) == 1
    assert failed[0]["org_id"] == str(organization.pk)
    assert failed[0]["server_id"] == SERVER_ID
    assert EXTERNAL not in str(failed[0])
    assert "token" not in str(failed[0]).lower()
