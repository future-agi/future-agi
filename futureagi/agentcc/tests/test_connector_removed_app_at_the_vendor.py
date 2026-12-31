"""What a vendor is told after an app is removed: by itself, as the client that
signed the person in, and again on later days while it gives no answer."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.hosted_connect import AgentccEndUser
from agentcc.models.mcp_cleanup_receipt import AgentccMCPCleanupReceipt as Receipt
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPUpstreamClient,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_connection_cleanup as cleanup
from agentcc.services import mcp_credentials as vault
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.services.credential_manager import decrypt_token
from agentcc.tests.mcp_upstream_oauth_helpers import (
    CALLBACK_PATH,
    ISSUER,
    SERVER_ID,
    SERVER_URL,
    START,
    _response,
    member,
)
from agentcc.tests.test_connector_client_with_a_secret import (
    SecretVendor,
    _finish,
    _settings,
)
from agentcc.tests.test_connector_registers_by_itself import (
    APP,
    AppVendor,
    _set_up,
    answers,
    make_company,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

# The fixtures are those modules' own.
# ruff: noqa: F401, F811

pytestmark = pytest.mark.django_db

SCHEDULE = "agentcc-mcp-vendor-revocations-retry"
REMOVE = f"/agentcc/connectors/apps/{APP}/add/"
OWN_ID, OWN_SECRET = "own-app-client", "test-own-app-secret-not-real"


def _tick():
    """One run of the schedule, by the activity that it names."""
    from tfc.temporal.schedules import ALL_SCHEDULES
    from tfc.temporal.schedules import agentcc_mcp_credentials as module

    (found,) = [s for s in ALL_SCHEDULES if s.schedule_id == SCHEDULE]
    return getattr(module, found.activity_name)._original_func()


def _account(organization):
    return AgentccMCPCredential.objects.get(
        organization=organization, server_id=APP, kind="oauth"
    )


def _signed_in(client, vendor, organization, user, *, own_app=False):
    assert _set_up(client).status_code == 201
    if own_app:
        vault.create_oauth_client(
            organization,
            server_id=APP,
            client_id=OWN_ID,
            client_secret=vault.SealedSecret(OWN_SECRET),
            actor=user,
        )
        vendor.confidential[OWN_ID] = OWN_SECRET
    assert _finish(client, vendor).status_code == 200
    row = _account(organization)
    assert row.status == "active"
    return row


def _removed(client, vendor):
    vendor.client_auths.clear()
    asked = len(vendor.requests)
    assert client.delete(REMOVE).status_code == 200
    # The answer to the admin waits for no vendor.
    assert len(vendor.requests) == asked


def _a_day_later():
    Receipt.objects.update(created_at=timezone.now() - timedelta(days=1))


@pytest.fixture
def silent(monkeypatch):
    """The vendor answers 503 to every revocation while ``down``."""

    def use(vendor):
        fetch = vendor.fetch
        vendor.down = True

        def maybe(url, **kwargs):
            if vendor.down and url == ISSUER + "/revoke":
                vendor.requests.append(("POST", url, None, None, {}))
                return _response(503, {})
            return fetch(url, **kwargs)

        vendor.fetch = maybe
        return vendor

    return use


@pytest.mark.parametrize(
    ("make", "own_app", "shown"),
    [
        (AppVendor, False, ("revoke", "none", "dcr-client-1", True)),
        (SecretVendor, False, ("revoke", "basic", "client-1", True)),
        (AppVendor, True, ("revoke", "basic", OWN_ID, True)),
    ],
    ids=["public client", "client with a secret", "own app"],
)
def test_the_vendor_is_told_after_the_app_is_removed(
    auth_client, organization, user, answers, make, own_app, shown
):
    vendor = answers(make())
    _signed_in(auth_client, vendor, organization, user, own_app=own_app)
    _removed(auth_client, vendor)
    row = _account(organization)
    assert (row.status, row.oauth_revoke_pending) == ("revoked", True)

    assert _tick()["confirmed"] == 1

    assert vendor.client_auths == [shown]
    assert [sent["token"] for sent in vendor.revoked] == [
        vendor.issued[0]["refresh_token"]
    ]
    row = _account(organization)
    assert (row.oauth_revoke_pending, row.oauth_revoke_outcome) == (False, "confirmed")
    assert row.encrypted_refresh is None
    assert decrypt_token(row.encrypted_secret) == "revoked"
    # Told once: the next run asks nobody.
    assert _tick()["asked"] == 0
    assert len(vendor.revoked) == 1


def test_the_secret_of_a_removed_app_serves_nothing_but_the_revocation(
    auth_client, organization, user, answers
):
    from agentcc.services import mcp_connect_clients as clients

    vendor = answers(AppVendor())
    _signed_in(auth_client, vendor, organization, user, own_app=True)
    _removed(auth_client, vendor)

    def issuing(client_id=OWN_ID, **kwargs):
        return clients.issuing(organization, APP, None, client_id, **kwargs)

    # A code exchange and a refresh ask without ``removed``.
    client, ref = issuing()
    assert (client.confidential, ref) == (False, None)
    client, ref = issuing(removed=True)
    assert (client.kind, ref.reveal_secret()) == ("org", OWN_SECRET)
    client, ref = issuing("somebody-elses-client", removed=True)
    assert (client.confidential, ref) == (False, None)


def test_an_own_app_taken_away_while_its_server_stays_is_not_used(
    auth_client, organization, user, answers
):
    vendor = answers(AppVendor())
    row = _signed_in(auth_client, vendor, organization, user, own_app=True)
    own = AgentccMCPCredential.objects.get(
        organization=organization, kind="oauth_client"
    )
    vault.revoke_oauth_client(own, user)
    vendor.client_auths.clear()
    cleanup.disconnect_user(organization, user, APP)
    assert not [each for each in vendor.client_auths if each[1] != "none"]
    row.refresh_from_db()
    assert row.oauth_revoke_outcome == "unconfirmed"


def test_a_vendor_that_does_not_answer_is_asked_once_a_day_and_not_for_ever(
    auth_client, organization, user, answers, silent
):
    vendor = answers(silent(AppVendor()))
    _signed_in(auth_client, vendor, organization, user)
    _removed(auth_client, vendor)

    assert _tick()["pending"] == 1
    assert _tick()["asked"] == 0
    row = _account(organization)
    assert (row.oauth_revoke_pending, row.oauth_revoke_outcome) == (True, "pending")
    assert decrypt_token(row.encrypted_refresh) == vendor.issued[0]["refresh_token"]

    for _ in range(cleanup.RETRY_TRIES - 2):
        _a_day_later()
        assert _tick()["pending"] == 1
    _a_day_later()
    assert _tick()["unconfirmed"] == 1
    row = _account(organization)
    assert (row.oauth_revoke_pending, row.oauth_revoke_outcome) == (
        False,
        "unconfirmed",
    )
    assert row.encrypted_refresh is None
    _a_day_later()
    assert _tick()["asked"] == 0


def test_a_failed_disconnect_is_repeated_without_the_person(
    auth_client, organization, user, answers, silent
):
    vendor = answers(silent(AppVendor()))
    _signed_in(auth_client, vendor, organization, user)
    cleanup.disconnect_user(organization, user, APP)
    vendor.down = False
    assert _tick()["asked"] == 0  # it was asked just now
    _a_day_later()
    assert _tick()["confirmed"] == 1
    assert len(vendor.revoked) == 1


def test_a_run_is_bounded_and_one_failure_does_not_stop_it(
    auth_client, organization, user, answers, monkeypatch
):
    vendor = answers(AppVendor())
    first = _signed_in(auth_client, vendor, organization, user)
    _removed(auth_client, vendor)
    for _ in range(3):
        first.pk = None
        first.id = uuid.uuid4()
        first.status, first.oauth_revoke_pending = "revoked", True
        first.save(force_insert=True)
    monkeypatch.setattr(cleanup, "RETRY_ROW_LIMIT", 3)
    answer, calls = cleanup._vendor_cleanup, []

    def once_broken(row, *args, **kwargs):
        calls.append(row.pk)
        if len(calls) == 1:
            raise RuntimeError("broken")
        return answer(row, *args, **kwargs)

    with patch.object(cleanup, "_vendor_cleanup", once_broken):
        result = _tick()
    assert (result["asked"], result["failed"], result["confirmed"]) == (3, 1, 2)

    # The one that failed was asked too: it waits a day, and the next run asks
    # the one that this run had no room for.
    assert (_tick()["asked"], _tick()["asked"]) == (1, 0)
    _a_day_later()
    monkeypatch.setattr(cleanup, "RETRY_BUDGET_SECONDS", 0)
    assert _tick()["asked"] == 0
    monkeypatch.setattr(cleanup, "RETRY_BUDGET_SECONDS", 60)
    assert _tick()["confirmed"] == 1


def test_no_vendor_is_asked_while_the_sign_in_for_apps_is_off(
    auth_client, organization, user, answers, monkeypatch
):
    vendor = answers(AppVendor())
    _signed_in(auth_client, vendor, organization, user)
    _removed(auth_client, vendor)
    asked = len(vendor.requests)
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "false")
    assert _tick()["asked"] == 0
    assert len(vendor.requests) == asked
    assert _account(organization).oauth_revoke_pending is True


@pytest.mark.parametrize(
    ("make", "outcome", "said"),
    [
        (AppVendor, "refreshed", "go on only while the vendor still knows"),
        (SecretVendor, "needs_reauth", "have to sign in again"),
    ],
    ids=["public client", "client with a secret"],
)
def test_forgetting_a_vendors_client_says_what_becomes_of_the_accounts(
    auth_client, organization, user, answers, make, outcome, said
):
    from io import StringIO

    from django.core.management import call_command

    vendor = answers(make(expires_in=60))
    _signed_in(auth_client, vendor, organization, user)
    stored = AgentccMCPUpstreamClient.objects.get()
    out = StringIO()
    call_command(
        "forget_upstream_client",
        issuer=stored.issuer,
        redirect=stored.redirect_uri,
        stdout=out,
    )
    assert "1 connected account in 1 organization" in out.getvalue()
    assert said in out.getvalue()
    assert stored.client_id not in out.getvalue()
    answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == outcome


class WholeGrantVendor(AppVendor):
    """Revoking one token ends all that its person has here, and nothing of
    anybody else. ``person`` is who signs in at the vendor next."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.person = "somebody"
        self.whose = {}

    def authorize(self, authorize_url):
        code, state = super().authorize(authorize_url)
        self.whose[code] = self.person
        return code, state

    def _token(self, form):
        response = super()._token(form)
        if response.status == 200:
            shown = form.get("code") or form.get("refresh_token")
            self.whose[self.issued[-1]["refresh_token"]] = self.whose[shown]
        return response

    def fetch(self, url, **kwargs):
        response = super().fetch(url, **kwargs)
        if url == ISSUER + "/revoke" and response.status == 200:
            person = self.whose[self.revoked[-1]["token"]]
            self._used_refresh.update(t for t, p in self.whose.items() if p == person)
        return response


GOOGLE = "https://accounts.google.com"
GOOGLE_APPS = {"gmail": "gmailmcp", "google-calendar": "calendarmcp"}


class Google(WholeGrantVendor):
    """The vendor at Google's addresses, with its public metadata."""

    def fetch(self, url, **kwargs):
        for host in GOOGLE_APPS.values():
            at = f"https://{host}.googleapis.com"
            if url == at + "/.well-known/oauth-protected-resource/mcp/v1":
                return _response(
                    200,
                    {"resource": at + "/mcp/v1", "authorization_servers": [GOOGLE]},
                )
        if url == GOOGLE + "/.well-known/openid-configuration":
            return _response(
                200,
                {
                    "issuer": GOOGLE,
                    "authorization_endpoint": GOOGLE + "/o/oauth2/v2/auth",
                    "token_endpoint": "https://oauth2.googleapis.com/token",
                    "revocation_endpoint": "https://oauth2.googleapis.com/revoke",
                    "code_challenge_methods_supported": ["plain", "S256"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                },
            )
        return super().fetch(
            url.replace("https://oauth2.googleapis.com", ISSUER), **kwargs
        )


def _sign_in(client, vendor, mode="user", app=APP, issuer=ISSUER):
    started = client.post(START.format(app), {"mode": mode}, format="json")
    assert started.status_code == 200, started.json()
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    back = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": issuer})
    assert back.status_code == 200


def _set_up_and_signed_in(client, vendor, mode="shared"):
    saved = _set_up(client, mode="per_user" if mode == "user" else mode)
    assert saved.status_code == 201
    _sign_in(client, vendor, mode)


def _in_another_organization(user):
    """An organization that ``user`` belongs to as well, and their client there."""
    organization = Organization.objects.create(name="Second Organization")
    workspace = Workspace.objects.create(
        name="Second Workspace", organization=organization, is_default=True
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return organization, client


def test_a_shared_account_signed_in_again_is_not_ended_by_the_old_one(
    auth_client, organization, user, answers
):
    vendor = answers(WholeGrantVendor(expires_in=60))
    _set_up_and_signed_in(auth_client, vendor)
    _removed(auth_client, vendor)
    _set_up_and_signed_in(auth_client, vendor)

    asked = [_tick()["asked"]]
    _a_day_later()
    asked.append(_tick()["asked"])
    answer = tokens.shared_token(str(organization.pk), APP)
    assert (answer.outcome, asked, vendor.revoked) == ("refreshed", [0, 0], [])

    # Nothing is forgotten: the vendor hears of both when the new one ends too.
    _removed(auth_client, vendor)
    assert _tick()["asked"] == 2
    assert len(vendor.revoked) == 2
    assert not AgentccMCPCredential.objects.filter(oauth_revoke_pending=True).exists()


@pytest.mark.parametrize(("before", "after"), [("shared", "user"), ("user", "shared")])
def test_nor_where_the_app_changed_between_shared_and_personal_accounts(
    auth_client, organization, user, answers, before, after
):
    vendor = answers(WholeGrantVendor(expires_in=60))
    _set_up_and_signed_in(auth_client, vendor, mode=before)
    _removed(auth_client, vendor)
    _set_up_and_signed_in(auth_client, vendor, mode=after)

    assert _tick()["asked"] == 0
    org = str(organization.pk)
    answer = (
        tokens.shared_token(org, APP)
        if after == "shared"
        else tokens.upstream_token(org, str(user.pk), APP)
    )
    assert answer.outcome == "refreshed"


def _google_app(client, app, own="one"):
    saved = client.post(
        f"/agentcc/connectors/apps/{app}/oauth/",
        {
            "mode": "per_user",
            "registration": "manual",
            "client_id": own,
            "client_secret": OWN_SECRET,
        },
        format="json",
    )
    assert saved.status_code == 201, saved.json()


def _google_app_removed(client, app):
    gone = client.delete(f"/agentcc/connectors/apps/{app}/add/")
    assert gone.status_code == 200


@pytest.mark.parametrize("own_clients", [("one", "one"), ("one", "two")])
def test_nor_is_the_same_persons_account_in_another_app_of_the_vendor(
    auth_client, organization, user, answers, monkeypatch, own_clients
):
    # Each app has the organization's own OAuth app: the same one, or two of one
    # Google project. This works without the registration switch.
    monkeypatch.delenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED")
    google = answers(Google(expires_in=60))
    for app, own in zip(GOOGLE_APPS, own_clients, strict=True):
        google.confidential[own] = OWN_SECRET
        _google_app(auth_client, app, own=own)
        _sign_in(auth_client, google, app=app, issuer=GOOGLE)
    for app in ("google-calendar", "gmail"):
        assert google.revoked == []
        _google_app_removed(auth_client, app)
        if app == "google-calendar":
            assert _tick()["asked"] == 0
            answer = tokens.upstream_token(str(organization.pk), str(user.pk), "gmail")
            assert answer.outcome == "refreshed"
    result = _tick()
    assert (result["asked"], result["confirmed"], len(google.revoked)) == (2, 2, 2)


def test_nor_is_the_same_persons_account_in_another_organization(
    auth_client, organization, user, answers
):
    vendor = answers(WholeGrantVendor(expires_in=60))
    other, other_client = _in_another_organization(user)
    _set_up_and_signed_in(auth_client, vendor, mode="user")
    _set_up_and_signed_in(other_client, vendor, mode="user")
    _removed(auth_client, vendor)

    assert _tick()["asked"] == 0
    answer = tokens.upstream_token(str(other.pk), str(user.pk), APP)
    assert (answer.outcome, vendor.revoked) == ("refreshed", [])

    _removed(other_client, vendor)
    assert _tick()["confirmed"] == 2


class TwoServersVendor(WholeGrantVendor):
    """One vendor with two servers: the catalogue's app and ``SERVER_ID``."""

    def fetch(self, url, **kwargs):
        if url == "https://mcp.vendor.example/.well-known/oauth-protected-resource/mcp":
            return _response(
                200, {"resource": SERVER_URL, "authorization_servers": [ISSUER]}
            )
        return super().fetch(url, **kwargs)


def _signed_in_by_one_admin_over_another(first, second, vendor, app=APP):
    """The vendor knows the shared account of ``app`` as the second admin's."""
    vendor.person = "first"
    _sign_in(first, vendor, "shared", app=app)
    vendor.person = "second"
    _sign_in(second, vendor, "shared", app=app)


@pytest.mark.parametrize("recorded", ["the second", "the first", "nobody"])
@pytest.mark.parametrize("removed", ["personal", "shared"])
def test_nor_is_an_account_of_the_admin_who_signed_in_over_a_shared_one(
    auth_client, organization, user, workspace, answers, removed, recorded
):
    second, second_client = member(organization, workspace, level=Level.ADMIN)
    vendor = answers(TwoServersVendor(expires_in=60))
    shared, personal = (SERVER_ID, APP) if removed == "personal" else (APP, SERVER_ID)
    app_mode, server_mode = (
        ("per_user", {"mode": "shared", "kind": "oauth"})
        if removed == "personal"
        else ("shared", {"mode": "per_user"})
    )
    assert _set_up(auth_client, mode=app_mode).status_code == 201
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    config.mcp["servers"][SERVER_ID] = {
        "url": SERVER_URL,
        "transport": "http",
        "credential": server_mode,
    }
    config.save(update_fields=["mcp"])
    vendor.confidential[OWN_ID] = OWN_SECRET
    for server_id in (APP, SERVER_ID):
        vault.create_oauth_client(
            organization,
            server_id=server_id,
            client_id=OWN_ID,
            client_secret=vault.SealedSecret(OWN_SECRET),
            actor=user,
        )
    _signed_in_by_one_admin_over_another(auth_client, second_client, vendor, shared)
    _sign_in(second_client, vendor, app=personal)
    if recorded != "the second":  # as an earlier version left the row
        AgentccMCPCredential.objects.filter(server_id=shared, kind="oauth").update(
            created_by=user if recorded == "the first" else None
        )
    _removed(auth_client, vendor)

    assert _tick()["asked"] == 0
    org = str(organization.pk)
    answer = (
        tokens.shared_token(org, shared)
        if removed == "personal"
        else tokens.upstream_token(org, str(second.pk), personal)
    )
    assert (answer.outcome, vendor.revoked) == ("refreshed", [])


def test_nor_where_that_admins_removed_account_is_in_another_organization(
    auth_client, organization, workspace, answers
):
    second, second_client = member(organization, workspace, level=Level.ADMIN)
    vendor = answers(WholeGrantVendor(expires_in=60))
    assert _set_up(auth_client, mode="shared").status_code == 201
    _signed_in_by_one_admin_over_another(auth_client, second_client, vendor)
    assert _account(organization).created_by == second
    _, other_client = _in_another_organization(second)
    _set_up_and_signed_in(other_client, vendor, mode="user")
    _removed(other_client, vendor)

    assert _tick()["asked"] == 0
    answer = tokens.shared_token(str(organization.pk), APP)
    assert (answer.outcome, vendor.revoked) == ("refreshed", [])


def test_the_person_who_signs_in_again_asks_the_vendor_at_once(auth_client, answers):
    # As the guide says; only the schedule waits for the other accounts.
    google = answers(Google(expires_in=60))
    google.confidential["one"] = OWN_SECRET
    for each in GOOGLE_APPS:
        _google_app(auth_client, each)
        _sign_in(auth_client, google, app=each, issuer=GOOGLE)
    _google_app_removed(auth_client, "google-calendar")
    assert _tick()["asked"] == 0
    _google_app(auth_client, "google-calendar")
    assert google.revoked == []
    started = auth_client.post(
        START.format("google-calendar"), {"mode": "user"}, format="json"
    )
    assert (started.status_code, len(google.revoked)) == (200, 1)


def test_another_persons_account_does_not_hold_it_back(
    auth_client, organization, user, answers, make_company
):
    vendor = answers(WholeGrantVendor(expires_in=60))
    other, other_client = make_company()
    _set_up_and_signed_in(auth_client, vendor, mode="user")
    vendor.person = "somebody else"
    _set_up_and_signed_in(other_client, vendor, mode="user")
    _removed(auth_client, vendor)

    assert _tick()["confirmed"] == 1
    theirs = _account(other)
    answer = tokens.upstream_token(str(other.pk), str(theirs.user_id), APP)
    assert answer.outcome == "refreshed"


@pytest.mark.parametrize("scope", ["shared", "user", "end_user"])
@pytest.mark.parametrize(
    ("other", "asked"),
    [
        ({}, 0),
        ({"status": "needs_reauth"}, 1),
        ({"oauth_client_id": "another-client"}, 0),
        ({"server_id": "another-app"}, 0),
        ({"oauth_issuer": "https://another.example"}, 1),
        ("somebody else", 1),
    ],
    ids=[
        "works",
        "has ended",
        "other client",
        "other app",
        "other vendor",
        "other person",
    ],
)
def test_which_account_makes_the_old_one_wait(
    auth_client, organization, user, workspace, answers, scope, other, asked
):
    vendor = answers(AppVendor())
    row = _signed_in(auth_client, vendor, organization, user)
    _removed(auth_client, vendor)
    old = AgentccMCPCredential.objects.filter(pk=row.pk)
    people = [user, member(organization, workspace)[0]]
    if scope == "end_user":
        people = [
            AgentccEndUser.objects.create(
                organization=organization, external_user_id=f"customer-{n}"
            )
            for n in range(2)
        ]

    def held_by(person):
        return {
            "scope": scope,
            "user": person if scope == "user" else None,
            "end_user": person if scope == "end_user" else None,
            "created_by": None if scope == "end_user" else person,
        }

    old.update(**held_by(people[0]))
    row.refresh_from_db()
    row.pk = row.id = uuid.uuid4()
    row.status, row.oauth_revoke_pending = "active", False
    if other == "somebody else":
        other = held_by(people[1])
        if scope == "shared":  # in one organization they wait for each other
            other["organization"] = Organization.objects.create(name="Another")
    for name, value in other.items():
        setattr(row, name, value)
    row.save(force_insert=True)

    assert _tick()["asked"] == asked


@pytest.mark.parametrize(
    ("old", "other", "state", "asked"),
    [
        ("shared", "shared", "works", 0),
        ("shared", "shared", "under way", 0),
        ("shared", "user", "works", 0),
        ("shared", "user", "under way", 0),
        ("user", "shared", "works", 0),
        ("user", "shared", "under way", 0),
        ("user", "user", "works", 1),
        ("user", "user", "under way", 1),
        ("shared", "end_user", "works", 1),
        ("end_user", "shared", "works", 1),
        ("end_user", "shared", "under way", 1),
    ],
)
def test_an_organizations_shared_account_counts_as_every_members(
    auth_client, organization, user, workspace, answers, old, other, state, asked
):
    vendor = answers(AppVendor())
    row = _signed_in(auth_client, vendor, organization, user)
    _removed(auth_client, vendor)
    colleague = member(organization, workspace)[0]
    customer = AgentccEndUser.objects.create(
        organization=organization, external_user_id="customer"
    )

    def held_by(scope, person):
        return {
            "user": person if scope == "user" else None,
            "end_user": customer if scope == "end_user" else None,
            "created_by": None if scope == "end_user" else person,
        }

    AgentccMCPCredential.objects.filter(pk=row.pk).update(
        scope=old, **held_by(old, user)
    )
    if state == "works":
        row.pk = row.id = uuid.uuid4()
        row.status, row.oauth_revoke_pending = "active", False
        row.server_id, row.scope = "another-app", other
        for name, value in held_by(other, colleague).items():
            setattr(row, name, value)
        row.save(force_insert=True)
    else:
        assert _set_up(auth_client, mode="shared").status_code == 201
        started = auth_client.post(START.format(APP), {"mode": "shared"}, format="json")
        assert started.status_code == 200
        AgentccMCPConnectState.objects.update(
            server_id="another-app", mode=other, user=colleague
        )

    assert _tick()["asked"] == asked


@pytest.mark.parametrize("where", [{}, {"server_id": "another-app"}])
def test_the_old_account_waits_while_a_new_sign_in_is_under_way(
    auth_client, organization, user, answers, where
):
    vendor = answers(AppVendor())
    _set_up_and_signed_in(auth_client, vendor)
    _removed(auth_client, vendor)
    assert _set_up(auth_client, mode="shared").status_code == 201
    started = auth_client.post(START.format(APP), {"mode": "shared"}, format="json")
    assert started.status_code == 200
    if where:
        AgentccMCPConnectState.objects.update(**where)

    assert _tick()["asked"] == 0
    AgentccMCPConnectState.objects.update(expires_at=timezone.now())
    assert _tick()["confirmed"] == 1
