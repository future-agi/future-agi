"""Record-authorized platform clients for the Google pilots, with org precedence.

Use the existing synthetic K2 bundle, entries and vault registrations. Only the
provider-record lookup is projected to vary clientSources without changing shipped
records or enablement. Client resolution, admission and token binding stay real.
Lifecycle tests fake only outbound transport; all client and token values are
synthetic, and captured requests retain only value-free authentication checks.
"""

import copy
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_catalog_oauth as catalog_oauth
from agentcc.services import connector_k2 as k2
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_credentials as vault
from agentcc.services import mcp_upstream_oauth as oauth
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.tests import connector_k2_flow as flow
from agentcc.tests import test_connector_catalog as catalog_fixtures
from agentcc.tests.connector_k2_flow import GMAIL, OUTLOOK
from agentcc.tests.connector_k2_helpers import (
    GOOGLE_CLIENT_ID,
    GOOGLE_SECRET,
    MICROSOFT_SECRET,
    PLATFORM_ID,
    PLATFORM_SECRET,
    k2_entry,
)

pytestmark = pytest.mark.django_db

k2_settings = flow.k2_settings
servers = flow.servers
k2_bundle = flow.k2_bundle
runtime = flow.runtime
purges = flow.purges
probe_budget = catalog_fixtures.probe_budget
pushes = catalog_fixtures.pushes
drift_free = catalog_fixtures.drift_free

ROTATED_ID = "rotated-platform-client-id-for-tests"
SERVER_ID = "server-client-id-for-tests"
ACCESS_TOKEN = "synthetic-platform-lifecycle-access-not-real"
REFRESHED_TOKEN = "synthetic-platform-lifecycle-refreshed-not-real"
REFRESH_TOKEN = "synthetic-platform-lifecycle-refresh-not-real"
DISCONNECT = f"/agentcc/mcp/connect/{GMAIL}/"
ABSENT = object()
ADMITTED = [
    pytest.param(["org", "platform"], id="org-and-platform"),
    pytest.param(["platform"], id="platform-only"),
]
NOT_ADMITTED = [
    pytest.param(ABSENT, id="absent"),
    pytest.param(None, id="null"),
    pytest.param([], id="empty"),
    pytest.param(["org"], id="org-only"),
    pytest.param(["org", "platform", "unknown"], id="unknown-source"),
    pytest.param(["platform", None], id="non-string-source"),
    pytest.param("platform", id="not-a-list"),
    pytest.param({"platform": True}, id="mapping-not-list"),
]


def _google_platform(
    monkeypatch, tmp_path, client_id=PLATFORM_ID, secret=PLATFORM_SECRET
):
    """Install (or, with neither value, remove) the synthetic Google platform
    client in the operator clients file, the only place the Google pilots read."""
    entry = {
        key: value
        for key, value in (("client_id", client_id), ("client_secret", secret))
        if value
    }
    if not entry:
        monkeypatch.delenv(clients.CLIENTS_FILE_ENV, raising=False)
        return
    path = tmp_path / "connector-clients.json"
    path.write_text(json.dumps({"google": entry}))
    path.chmod(0o600)
    monkeypatch.setenv(clients.CLIENTS_FILE_ENV, str(path))


@pytest.fixture(autouse=True)
def _k2(k2_settings, k2_bundle, purges, runtime, monkeypatch, tmp_path):
    # Never consult an operator's clients file or inherited client pair.
    monkeypatch.delenv("AGENTCC_CONNECTOR_CLIENTS_FILE", raising=False)
    for group in ("GOOGLE", "MICROSOFT"):
        for suffix in ("ID", "SECRET"):
            monkeypatch.delenv(
                f"AGENTCC_CONNECTOR_CLIENT_{group}_{suffix}", raising=False
            )
    # The Google pilots take their platform client from the clients file only.
    _google_platform(monkeypatch, tmp_path)


@pytest.fixture
def declared(monkeypatch, _k2):
    """Project the fixture's real record, retaining its endpoints and identity."""
    original = catalog.provider_record

    def build(sources, app_id=GMAIL):
        entry = k2_entry(app_id)
        record = copy.deepcopy(original(entry))
        assert record is not None, "The synthetic pilot record must exist"
        spec = record["auth"]["oauth2"]
        if sources is ABSENT:
            spec.pop("clientSources", None)
        else:
            spec["clientSources"] = copy.deepcopy(sources)
        record.setdefault("x-gateway", {})["connectionEnablement"] = {
            "schemaVersion": 1,
            "enabled": True,
            "operations": ["connect", "list_tools", "invoke"],
        }
        monkeypatch.setattr(
            catalog,
            "provider_record",
            lambda candidate: (
                record
                if candidate.get("catalog_ref") == entry["catalog_ref"]
                else original(candidate)
            ),
        )
        return entry

    return build


def _plan(entry):
    # provider_card needs only this projection of a planned pilot server.
    return SimpleNamespace(
        url_template=entry["url"],
        transport=entry.get("transport", "streamable_http"),
        era=entry.get("era", "modern"),
        catalog_ref=entry["catalog_ref"],
        card={"id": "futureagi-rest"},
    )


def _assert_redacted(*results):
    # Keep offending values out of pytest's assertion-rewriting output too.
    text = repr(results)
    if any(
        value in text
        for value in (
            PLATFORM_SECRET,
            GOOGLE_SECRET,
            MICROSOFT_SECRET,
            ACCESS_TOKEN,
            REFRESHED_TOKEN,
            REFRESH_TOKEN,
        )
    ):
        pytest.fail("An OAuth result or log exposed a synthetic secret", pytrace=False)


def test_platform_registration_state_has_a_named_constant():
    assert getattr(k2, "PLATFORM_CLIENT", None) == "platform"


@pytest.mark.parametrize("app_id", [GMAIL, "google-calendar"])
@pytest.mark.parametrize("sources", ADMITTED)
def test_registration_uses_the_admitted_platform_client(
    organization, declared, app_id, sources
):
    entry = declared(sources, app_id)
    result = k2.registration(organization, app_id, entry)
    _assert_redacted(result)
    assert result == ("platform", PLATFORM_ID)


@pytest.mark.parametrize("sources", NOT_ADMITTED)
def test_registration_does_not_use_platform_without_valid_admission(
    organization, declared, sources
):
    entry = declared(sources)
    assert k2.registration(organization, GMAIL, entry) == ("missing", None)


@pytest.mark.parametrize("pair", ["absent", "id-only", "secret-only"])
def test_admission_without_a_resolvable_platform_pair_stays_missing(
    organization, declared, monkeypatch, tmp_path, pair
):
    entry = declared(["org", "platform"])
    _google_platform(
        monkeypatch,
        tmp_path,
        client_id=PLATFORM_ID if pair == "id-only" else None,
        secret=PLATFORM_SECRET if pair == "secret-only" else None,
    )
    with capture_logs() as logs:
        result = k2.registration(organization, GMAIL, entry)
        with pytest.raises(oauth.ConnectRefused) as refused:
            k2.sign_in(organization, GMAIL, entry)
    _assert_redacted(result, str(refused.value), logs)
    assert result == ("missing", None)
    assert refused.value.code == k2.ORG_CLIENT_REQUIRED


@pytest.mark.parametrize("server_specific", [False, True], ids=["group", "server"])
def test_org_registration_wins_over_platform_and_server_wins_over_group(
    organization, user, declared, server_specific
):
    entry = declared(["org", "platform"])
    expected = GOOGLE_CLIENT_ID
    if server_specific:
        # Reuse the vault-backed registration builder, keyed to this server.
        row = flow.register(organization, user, "google", SERVER_ID, GOOGLE_SECRET)
        row.server_id = clients.org_client_key(server_id=GMAIL)
        row.save(update_fields=["server_id"])
        expected = SERVER_ID
    flow.register(organization, user)

    result = k2.registration(organization, GMAIL, entry)
    _, chosen = k2.sign_in(organization, GMAIL, entry)

    _assert_redacted(result, chosen)
    assert result == ("registered", expected)
    assert (chosen.kind, chosen.client_id) == (connect_clients.ORG, expected)
    assert k2.issued_by_registration(organization, GMAIL, entry, expected) is True
    assert k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID) is False


@pytest.mark.parametrize("app_id", [GMAIL, "google-calendar"])
@pytest.mark.parametrize("sources", ADMITTED)
def test_sign_in_chooses_platform_only_when_the_record_admits_it(
    organization, declared, app_id, sources
):
    entry = declared(sources, app_id)
    result = k2.sign_in(organization, app_id, entry)
    _assert_redacted(result)
    found, chosen = result
    assert (chosen.kind, chosen.client_id) == (connect_clients.PLATFORM, PLATFORM_ID)
    assert chosen.confidential is True
    assert found.resource == ""


@pytest.mark.parametrize("sources", NOT_ADMITTED)
def test_sign_in_refuses_a_platform_client_without_valid_admission(
    organization, declared, sources
):
    entry = declared(sources)
    with pytest.raises(oauth.ConnectRefused) as refused:
        k2.sign_in(organization, GMAIL, entry)
    _assert_redacted(str(refused.value))
    if sources == ["org"]:
        assert refused.value.code == k2.ORG_CLIENT_REQUIRED
        assert k2.required_message(GMAIL, "google") in str(refused.value)
    else:
        assert refused.value.code == k2.SIGN_IN_NOT_SERVED


def test_platform_token_is_bound_to_the_current_client_id(organization, declared):
    entry = declared(["org", "platform"])
    assert k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID) is True
    assert k2.issued_by_registration(organization, GMAIL, entry, ROTATED_ID) is False
    assert k2.issued_by_registration(organization, GMAIL, entry, "") is False


def test_rotating_platform_client_invalidates_its_previous_tokens(
    organization,
    declared,
    monkeypatch,
    tmp_path,
):
    entry = declared(["org", "platform"])
    before = k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID)
    _google_platform(monkeypatch, tmp_path, ROTATED_ID)
    after = k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID)
    current = k2.issued_by_registration(organization, GMAIL, entry, ROTATED_ID)
    assert (before, after, current) == (True, False, True)


def test_registering_an_org_app_invalidates_previous_platform_tokens(
    organization, user, declared
):
    entry = declared(["org", "platform"])
    before = k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID)
    flow.register(organization, user)
    after = k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID)
    current = k2.issued_by_registration(organization, GMAIL, entry, GOOGLE_CLIENT_ID)
    assert (before, after, current) == (True, False, True)


@pytest.mark.parametrize("sources", ADMITTED)
def test_platform_provider_card_is_ready_without_requiring_an_org_app(
    organization, declared, sources
):
    card = catalog_oauth.provider_card(organization, _plan(declared(sources)))
    _assert_redacted(card)
    assert card["connect"]["served"] is True
    assert card["connect"]["state"] == "ready"
    assert card["connect"]["reason"] == ""
    assert card["connect"]["own_app"]["required"] is False
    assert card["connect"]["own_app"]["client_group"] == "google"
    assert card["connect"]["own_app"]["redirect_uri"] == oauth.callback_url()


@pytest.mark.parametrize("registered", [False, True], ids=["missing", "registered"])
def test_org_only_provider_card_and_add_guard_are_unchanged(
    organization, user, declared, registered
):
    entry = declared(["org"])
    if registered:
        flow.register(organization, user)
    card = catalog_oauth.provider_card(organization, _plan(entry))
    _assert_redacted(card)
    assert card["connect"]["served"] is True
    assert card["connect"]["own_app"]["required"] is True
    if registered:
        assert card["connect"]["state"] == "ready"
        assert card["connect"]["reason"] == ""
        assert catalog_oauth._require_registration(organization, GMAIL, entry) is None
    else:
        assert card["connect"]["state"] == "registration_required"
        assert card["connect"]["reason"] == "org_oauth_app_required"
        with pytest.raises(catalog.ConnectorConflict) as refused:
            catalog_oauth._require_registration(organization, GMAIL, entry)
        assert refused.value.code == k2.ORG_CLIENT_REQUIRED


@pytest.mark.parametrize("sources", ADMITTED)
def test_catalog_add_guard_accepts_platform_registration(
    organization, declared, sources
):
    entry = declared(sources)
    assert catalog_oauth._require_registration(organization, GMAIL, entry) is None


def test_unreadable_org_registration_does_not_fall_back_to_platform(
    organization, user, declared
):
    entry = declared(["org", "platform"])
    row = flow.register(organization, user)
    type(row).objects.filter(pk=row.pk).update(encrypted_secret="enc::not-a-ciphertext")

    assert k2.registration(organization, GMAIL, entry) == ("unreadable", None)
    with pytest.raises(oauth.ConnectRefused) as refused:
        k2.sign_in(organization, GMAIL, entry)
    assert refused.value.code == clients.OrgClientUnreadable.code
    assert k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID) is False
    card = catalog_oauth.provider_card(organization, _plan(entry))
    _assert_redacted(card, str(refused.value))
    assert card["connect"]["state"] == "registration_required"
    assert card["connect"]["reason"] == "oauth_client_unreadable"
    assert card["connect"]["own_app"]["required"] is True
    with pytest.raises(catalog.ConnectorConflict) as conflict:
        catalog_oauth._require_registration(organization, GMAIL, entry)
    assert conflict.value.code == "connector_oauth_org_client_unreadable"


@pytest.mark.parametrize("connect_enabled", [False, True], ids=["held", "org-only"])
def test_microsoft_still_refuses_platform_even_when_the_record_admits_it(
    organization, declared, settings, monkeypatch, connect_enabled
):
    settings.MICROSOFT_CONNECT_ENABLED = connect_enabled
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_MICROSOFT_ID", PLATFORM_ID)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_MICROSOFT_SECRET", MICROSOFT_SECRET)
    entry = declared(["org", "platform"], OUTLOOK)

    assert microsoft.platform_allowed(entry, server_id=OUTLOOK) is False
    if connect_enabled:
        assert k2.registration(organization, OUTLOOK, entry) == ("missing", None)
    else:
        with pytest.raises(oauth.ConnectRefused) as registration_refused:
            k2.registration(organization, OUTLOOK, entry)
        assert registration_refused.value.code == microsoft.CODE
    with pytest.raises(oauth.ConnectRefused) as refused:
        k2.sign_in(organization, OUTLOOK, entry)
    _assert_redacted(str(refused.value))
    assert refused.value.code == (
        k2.ORG_CLIENT_REQUIRED if connect_enabled else microsoft.CODE
    )


def test_platform_results_and_logs_do_not_expose_client_secrets(
    organization, declared, servers
):
    entry = declared(["org", "platform"])
    with capture_logs() as logs:
        registration = k2.registration(organization, GMAIL, entry)
        signed_in = k2.sign_in(organization, GMAIL, entry)
        card = catalog_oauth.provider_card(organization, _plan(entry))
        accepted = catalog_oauth._require_registration(organization, GMAIL, entry)
        issued = k2.issued_by_registration(organization, GMAIL, entry, PLATFORM_ID)
    _assert_redacted(
        registration, signed_in, card, accepted, issued, json.dumps(logs, default=str)
    )
    assert registration == ("platform", PLATFORM_ID)
    assert signed_in[1].kind == connect_clients.PLATFORM
    assert issued is True
    assert servers.requests == []


# --- Grant lifecycle: real start/callback, resolver, vault and token answers ------


@pytest.fixture
def lifecycle_transport(monkeypatch):
    """Replace HTTP only; never retain a form, header, secret or token in traces."""
    sent = []

    def fetch(url, *, method="GET", data=None, headers=None, **kwargs):
        form = data or {}
        operation = form.get("grant_type") or ("revoke" if "token" in form else "")
        sent.append(
            {
                "url": url,
                "method": method,
                "operation": operation,
                "client_id": form.get("client_id"),
                "platform_secret": form.get("client_secret") == PLATFORM_SECRET,
                "org_secret": form.get("client_secret") == GOOGLE_SECRET,
                "authorization_header": bool((headers or {}).get("Authorization")),
                "resource": "resource" in form,
                "refresh_matches": (
                    form.get("refresh_token", form.get("token")) == REFRESH_TOKEN
                ),
            }
        )
        if method == "POST" and operation in ("authorization_code", "refresh_token"):
            body = {
                "access_token": REFRESHED_TOKEN
                if operation == "refresh_token"
                else ACCESS_TOKEN,
                "refresh_token": REFRESH_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
            return SimpleNamespace(status=200, json=lambda: body)
        return SimpleNamespace(
            status=200 if method == "POST" and operation == "revoke" else 400,
            json=lambda: {},
        )

    monkeypatch.setattr(oauth.mcp_safe_fetch, "fetch", fetch)
    return sent


@pytest.fixture
def issuing_calls(monkeypatch):
    """Observe issuing without replacing its client resolution or secret holder."""
    calls = []
    real = connect_clients.issuing

    def issuing(org, server_id, entry, client_id, **kwargs):
        client, ref = real(org, server_id, entry, client_id, **kwargs)
        calls.append(
            (
                client_id,
                kwargs.get("org_only", False),
                client.kind,
                ref.source if ref is not None else None,
            )
        )
        return client, ref

    monkeypatch.setattr(connect_clients, "issuing", issuing)
    return calls


def _complete_grant(org, user):
    """The real start and callback, including durable state and grant provenance."""
    started = oauth.start(org, user, GMAIL, individual_authenticated=True)
    state = AgentccMCPConnectState.objects.get(pk=started.connect_id)
    provenance = (state.client_kind, state.client_id, state.org_only)
    completed = oauth.complete(
        {
            "state": flow.query(started.authorize_url)["state"],
            "code": "synthetic-platform-lifecycle-code-not-real",
        },
        {started.cookie_name: started.cookie_value},
    )
    _assert_redacted(completed)
    assert completed.ok is True
    assert completed.reason == "connected"
    return provenance, flow.account(org, user, GMAIL)


def _assert_lifecycle_post(sent, endpoint, kind, client_id, operation):
    # Only sanitized facts enter assertion output, including on a wrong-client bug.
    assert sent == [
        {
            "url": endpoint,
            "method": "POST",
            "operation": operation,
            "client_id": client_id,
            "platform_secret": kind == connect_clients.PLATFORM,
            "org_secret": kind == connect_clients.ORG,
            "authorization_header": False,
            "resource": False,
            "refresh_matches": operation in ("refresh_token", "revoke"),
        }
    ]


@pytest.mark.parametrize("sources", ADMITTED)
@pytest.mark.parametrize("org_client", [False, True], ids=["platform", "org"])
def test_start_and_callback_preserve_the_grants_client_provenance(
    auth_client, organization, user, declared, lifecycle_transport, sources, org_client
):
    entry = declared(sources)
    flow.seed(organization, gmail=entry)
    if org_client:
        flow.register(organization, user)
    kind = connect_clients.ORG if org_client else connect_clients.PLATFORM
    client_id = GOOGLE_CLIENT_ID if org_client else PLATFORM_ID

    with capture_logs() as logs:
        provenance, row = _complete_grant(organization, user)

    _assert_redacted(logs)
    assert provenance == (kind, client_id, org_client)
    assert row.oauth_org_only is org_client
    assert row.oauth_client_id == client_id
    assert row.status == "active"
    _assert_lifecycle_post(
        lifecycle_transport,
        k2.pilot(entry).token_url,
        kind,
        client_id,
        "authorization_code",
    )


@pytest.mark.parametrize("sources", ADMITTED)
def test_platform_grant_refresh_uses_issuing_and_sends_no_org_secret(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    sources,
):
    entry = declared(sources)
    flow.seed(organization, gmail=entry)
    _, row = _complete_grant(organization, user)
    version = row.version
    row.token_expires_at = timezone.now() + timedelta(seconds=30)
    row.save(update_fields=["token_expires_at"])
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        answer = tokens.upstream_token(str(organization.pk), str(user.pk), GMAIL)

    _assert_redacted(answer, logs)
    assert answer.outcome == "refreshed"
    assert answer.access is not None
    assert answer.version == version + 1
    assert issuing_calls == [(PLATFORM_ID, False, "platform", "platform")]
    _assert_lifecycle_post(
        lifecycle_transport,
        k2.pilot(entry).token_url,
        connect_clients.PLATFORM,
        PLATFORM_ID,
        "refresh_token",
    )
    row.refresh_from_db()
    assert row.oauth_org_only is False
    assert row.oauth_client_id == PLATFORM_ID
    assert row.version == answer.version


@pytest.mark.parametrize("sources", ADMITTED)
def test_disconnect_confirms_a_platform_grant_with_the_platform_client(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    purges,
    sources,
):
    entry = declared(sources)
    flow.seed(organization, gmail=entry)
    _, row = _complete_grant(organization, user)
    assert row.oauth_org_only is False
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        gone = auth_client.delete(DISCONNECT)

    _assert_redacted(gone.content.decode(), logs)
    assert gone.status_code == 200
    assert gone.json()["result"]["upstream_revocation"] == "confirmed"
    assert issuing_calls == [(PLATFORM_ID, False, "platform", "platform")]
    _assert_lifecycle_post(
        lifecycle_transport,
        k2.pilot(entry).revocation_url,
        connect_clients.PLATFORM,
        PLATFORM_ID,
        "revoke",
    )
    row.refresh_from_db()
    assert (row.status, row.oauth_revoke_outcome) == ("revoked", "confirmed")
    assert (str(organization.pk), GMAIL, str(user.pk)) in purges


@pytest.mark.parametrize("sources", ADMITTED)
@pytest.mark.parametrize("removed", [False, True], ids=["present", "removed"])
def test_org_grant_still_requires_its_org_client_when_platform_is_admitted(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    monkeypatch,
    sources,
    removed,
    tmp_path,
):
    entry = declared(sources)
    flow.seed(organization, gmail=entry)
    registration = flow.register(organization, user)
    _, row = _complete_grant(organization, user)
    assert row.oauth_org_only is True
    # Even the same app id at the platform source cannot replace org provenance.
    _google_platform(monkeypatch, tmp_path, GOOGLE_CLIENT_ID)
    if removed:
        vault.revoke_oauth_client(registration, user)
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        gone = auth_client.delete(DISCONNECT)

    _assert_redacted(gone.content.decode(), logs)
    row.refresh_from_db()
    assert gone.status_code == 200
    assert row.status == "revoked"
    outcome = "pending" if removed else "confirmed"
    assert gone.json()["result"]["upstream_revocation"] == outcome
    assert row.oauth_revoke_outcome == outcome
    if removed:
        assert issuing_calls == [(GOOGLE_CLIENT_ID, True, "public", None)]
        assert lifecycle_transport == []
    else:
        assert issuing_calls == [(GOOGLE_CLIENT_ID, True, "org", "org")]
        _assert_lifecycle_post(
            lifecycle_transport,
            k2.pilot(entry).revocation_url,
            connect_clients.ORG,
            GOOGLE_CLIENT_ID,
            "revoke",
        )


def test_org_only_record_forces_a_legacy_pilot_grant_to_require_the_org_client(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    monkeypatch,
    tmp_path,
):
    flow.seed(organization, gmail=declared(["org"]))
    registration = flow.register(organization, user)
    _, row = _complete_grant(organization, user)
    # Pre-provenance grants have False; the org-only record must still protect them.
    type(row).objects.filter(pk=row.pk).update(oauth_org_only=False)
    vault.revoke_oauth_client(registration, user)
    _google_platform(monkeypatch, tmp_path, GOOGLE_CLIENT_ID)
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        gone = auth_client.delete(DISCONNECT)

    _assert_redacted(gone.content.decode(), logs)
    assert gone.status_code == 200
    assert gone.json()["result"]["upstream_revocation"] == "pending"
    assert issuing_calls == [(GOOGLE_CLIENT_ID, True, "public", None)]
    assert lifecycle_transport == []
    row.refresh_from_db()
    assert row.oauth_org_only is False
    assert (row.status, row.oauth_revoke_outcome) == ("revoked", "pending")


@pytest.mark.parametrize("change", ["platform-rotation", "org-registration"])
@pytest.mark.parametrize("refresh_due", [False, True], ids=["fresh", "refresh-due"])
def test_platform_token_answer_requires_reauth_after_the_current_client_changes(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    monkeypatch,
    change,
    refresh_due,
    tmp_path,
):
    flow.seed(organization, gmail=declared(["org", "platform"]))
    _, row = _complete_grant(organization, user)
    before = tokens.upstream_token(str(organization.pk), str(user.pk), GMAIL)
    assert before.outcome == "ok"
    assert before.access is not None
    if refresh_due:
        row.token_expires_at = timezone.now() + timedelta(seconds=30)
        row.save(update_fields=["token_expires_at"])
    if change == "platform-rotation":
        _google_platform(monkeypatch, tmp_path, ROTATED_ID)
    else:
        flow.register(organization, user)
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        answer = tokens.upstream_token(str(organization.pk), str(user.pk), GMAIL)

    _assert_redacted(answer, logs)
    assert answer.outcome == "needs_reauth"
    assert answer.access is None
    body = answer.body()
    _assert_redacted(body)
    assert body["error"] == "needs_reauth"
    assert "access_token" not in set(body)
    assert "refresh_token" not in set(body)
    assert lifecycle_transport == []
    assert issuing_calls == []


# --- Account-list/add integration and refresh provenance regressions ------------


@pytest.mark.parametrize("sources", ADMITTED)
def test_platform_catalog_add_and_account_list_offer_the_same_start_url(
    auth_client, declared, probe_budget, drift_free, pushes, servers, sources
):
    declared(sources)

    with capture_logs() as logs:
        added = auth_client.post(
            "/agentcc/connectors/apps/gmail/add/",
            {"provider": "futureagi-rest", "mode": "user"},
            format="json",
        )
        account = flow.listed(auth_client, GMAIL)

    _assert_redacted(added.content.decode(), account, logs)
    assert added.status_code == 201
    assert account is not None
    assert account["start"] == {"state": "ready", "reason": "platform_oauth_app"}
    assert account["start_url"] == f"/agentcc/mcp/connect/{GMAIL}/start/"
    assert account["connected"] is False
    result = added.json()["result"]
    assert result["start_url"] == account["start_url"]
    assert result["credential"]["connected"] is False
    assert len(pushes) == 1
    assert servers.requests == []
    assert not AgentccMCPConnectState.objects.exists()


def test_org_only_account_list_needs_admin_and_catalog_add_refuses_platform(
    auth_client, organization, declared, probe_budget, drift_free, pushes, servers
):
    entry = declared(["org"])

    with capture_logs() as logs:
        added = auth_client.post(
            "/agentcc/connectors/apps/gmail/add/",
            {"provider": "futureagi-rest", "mode": "user"},
            format="json",
        )
        # An already configured server remains visible but cannot offer sign-in.
        flow.seed(organization, gmail=entry)
        account = flow.listed(auth_client, GMAIL)

    _assert_redacted(added.content.decode(), account, logs)
    assert added.status_code == 409
    assert added.json()["code"] == "connector_oauth_org_client_required"
    assert account is not None
    assert account["start"] == {
        "state": "needs_admin",
        "reason": "org_oauth_app_required",
    }
    assert account["start_url"] is None
    assert account["connected"] is False
    assert pushes == []
    assert servers.requests == []
    assert not AgentccMCPConnectState.objects.exists()


def _assert_refresh_requires_reauth(answer):
    _assert_redacted(answer)
    assert answer.outcome == "needs_reauth"
    assert answer.access is None
    body = answer.body()
    _assert_redacted(body)
    assert body["error"] == "needs_reauth"
    assert "access_token" not in set(body)
    assert "refresh_token" not in set(body)


@pytest.mark.parametrize("sources", ADMITTED)
def test_org_grant_refresh_refuses_same_id_platform_after_org_client_removal(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    monkeypatch,
    sources,
    tmp_path,
):
    entry = declared(sources)
    flow.seed(organization, gmail=entry)
    registration = flow.register(organization, user)
    _, row = _complete_grant(organization, user)
    assert row.oauth_org_only is True
    assert row.oauth_client_id == GOOGLE_CLIENT_ID
    version = row.version
    row.token_expires_at = timezone.now() + timedelta(seconds=30)
    row.save(update_fields=["token_expires_at"])
    vault.revoke_oauth_client(registration, user)
    _google_platform(monkeypatch, tmp_path, GOOGLE_CLIENT_ID)
    # The same current ID passes the earlier gate; refresh must honor provenance.
    assert k2.registration(organization, GMAIL, entry) == ("platform", GOOGLE_CLIENT_ID)
    assert k2.issued_by_registration(organization, GMAIL, entry, row.oauth_client_id)
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        answer = tokens.upstream_token(str(organization.pk), str(user.pk), GMAIL)

    _assert_redacted(logs)
    _assert_refresh_requires_reauth(answer)
    assert issuing_calls == [(GOOGLE_CLIENT_ID, True, "public", None)]
    assert lifecycle_transport == []
    row.refresh_from_db()
    assert row.oauth_org_only is True
    assert row.oauth_client_id == GOOGLE_CLIENT_ID
    assert (row.status, row.version) == ("active", version)


def test_legacy_org_only_grant_refresh_refuses_same_id_platform_client(
    auth_client,
    organization,
    user,
    declared,
    lifecycle_transport,
    issuing_calls,
    monkeypatch,
    tmp_path,
):
    entry = declared(["org"])
    flow.seed(organization, gmail=entry)
    registration = flow.register(organization, user)
    _, row = _complete_grant(organization, user)
    version = row.version
    # A pre-provenance grant must inherit the record's org-only restriction.
    row.oauth_org_only = False
    row.token_expires_at = timezone.now() + timedelta(seconds=30)
    row.save(update_fields=["oauth_org_only", "token_expires_at"])
    vault.revoke_oauth_client(registration, user)
    _google_platform(monkeypatch, tmp_path, GOOGLE_CLIENT_ID)
    assert k2.registration(organization, GMAIL, entry) == ("missing", None)
    lifecycle_transport.clear()
    issuing_calls.clear()

    with capture_logs() as logs:
        # The public gate rejects the missing registration before refresh. Also
        # exercise the locked refresh boundary so its record-derived restriction
        # is tested independently, without stubbing registration or resolution.
        refreshed, _ = tokens._refreshed(row, entry["url"], timezone.now())
        answer = tokens.upstream_token(str(organization.pk), str(user.pk), GMAIL)

    _assert_redacted(logs)
    _assert_refresh_requires_reauth(refreshed)
    _assert_refresh_requires_reauth(answer)
    assert issuing_calls == [(GOOGLE_CLIENT_ID, True, "public", None)]
    assert lifecycle_transport == []
    row.refresh_from_db()
    assert row.oauth_org_only is False
    assert row.oauth_client_id == GOOGLE_CLIENT_ID
    assert (row.status, row.version) == ("active", version)
