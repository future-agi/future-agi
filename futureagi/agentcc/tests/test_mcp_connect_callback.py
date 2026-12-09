"""Console and hosted OAuth completion, with local vendor and gateway fixtures."""

import logging
import time
from html import unescape
from html.parser import HTMLParser
from unittest.mock import Mock
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
from django.db import DatabaseError
from django.test import Client, RequestFactory
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push, connector_catalog
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.mcp_upstream_oauth_helpers import (
    CALLBACK,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_URL,
    FakeVendor,
    _response,
    member,
    seed_config,
)
from agentcc.tests.test_hosted_connect_end_user_oauth import (
    _confirm,
    _continue,
    _opened,
)
from agentcc.tests.test_hosted_connect_end_users import (
    PREVIEW_ENV,
    RETURN_ORIGIN,
    _key_client,
    _register_return_origin,
)
from agentcc.views import mcp_connect
from tfc.constants.levels import Level
from tfc.logging.middleware import CallbackRequestMiddleware

CALLBACK_PATH = "/agentcc/mcp/connect/callback/"
RETURN_PATH = "/dashboard/gateway/integrations"
CONSOLE_ORIGIN = "https://console.example.test"
SERVER_ID = "org-server-slot"
APP_ID = "echo-sign-in"
APP = "E2E Echo Sign-in"
OTHER_APP_ID = "other-sign-in"
OTHER_APP = "Other Catalog App"
UNKNOWN = "We couldn't check whether your sign-in was saved."
UNCHECKED = "We haven't checked whether agents can use this account."
NEUTRAL = "This sign-in did not finish. It did not connect a new account."
PRIVATE_LABEL = "member-a-account-private@example.test"


class CallbackPage(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.elements = []
        self.text = []
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


def assert_console_page(response, href, heading, detail, icon):
    body = response.content.decode()
    page = CallbackPage(body)
    assert [attrs for tag, attrs in page.elements if tag == "a"] == [{"href": href}]
    assert "Return to Connectors" in page.text
    assert "Returning to Connectors in 3 seconds." in page.text
    assert not response.has_header("Location")
    assert not response.has_header("Refresh")
    assert response["Cache-Control"] == "no-store"
    assert response["Pragma"] == "no-cache"
    assert response["Referrer-Policy"] == "no-referrer"
    assert response["X-Frame-Options"] == "DENY"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    )
    assert not any(
        tag in {"script", "base", "form", "link"} for tag, _ in page.elements
    )
    assert not any(
        attr.startswith("on") for _, attrs in page.elements for attr in attrs
    )
    assert [
        attrs["content"]
        for tag, attrs in page.elements
        if tag == "meta" and attrs.get("http-equiv", "").lower() == "refresh"
    ] == [f"3;url={href}"]
    assert "Future AGI" in page.text
    assert "<title>Future AGI</title>" in body
    assert "prefers-color-scheme: dark" in body
    assert (
        'ui-sans-serif,\n          system-ui,\n          -apple-system,\n          "Segoe UI",\n          sans-serif'
        in body
    )
    assert "Inter," not in body and "@font-face" not in body
    assert "overflow-wrap: anywhere" in body
    copy = unescape(body[body.index("<h1>") : body.index('<p class="note">')])
    assert copy.split() == f"<h1>{heading}</h1> <p>{detail}</p>".split()
    assert "Connected" not in copy and "is connected." not in copy
    indicators = [
        attrs
        for tag, attrs in page.elements
        if tag == "svg" and attrs.get("data-outcome")
    ]
    (indicator,) = indicators
    assert indicator["data-outcome"] == icon
    assert indicator["aria-hidden"] == "true"
    assert indicator["focusable"] == "false"
    assert "aria-label" not in indicator and "role" not in indicator
    assert sum(tag == "title" for tag, _ in page.elements) == 1
    assert all(tag != "desc" for tag, _ in page.elements)
    assert any(
        tag == "svg" and attrs.get("aria-label") == "Future AGI logo"
        for tag, attrs in page.elements
    )
    return body


@pytest.fixture
def callback_request(settings):
    settings.FRONTEND_BASE_URL = ""
    settings.ALLOWED_HOSTS = ["api.example.test"]
    return RequestFactory().get(
        CALLBACK_PATH,
        {
            "code": "synthetic-code-not-real",
            "state": "synthetic-state-not-real",
            "iss": "https://issuer.example.test/",
            "error": "synthetic-error-not-for-display",
            "error_description": '<script>alert("callback-input")</script>',
            "return": ["https://evil.example.test/", "//evil.example.test"],
            "return_to": "//other.example.test/collect",
            "app": "forged-app-id",
            "signin": "connected",
            "redirect_uri": "https://outside.example.test/",
        },
        secure=True,
        HTTP_HOST="api.example.test",
        HTTP_X_FORWARDED_HOST="hint.example.test",
        HTTP_REFERER="https://prior.example.test/",
    )


@pytest.fixture
def completion(monkeypatch):
    monkeypatch.setattr(connect, "callback_hidden", Mock(return_value=False))
    complete = Mock()
    monkeypatch.setattr(connect, "complete", complete)
    return complete


@pytest.mark.parametrize(
    "reason",
    [
        "connected",
        "gateway_unreachable",
        "invalid_state",
        "<script>untyped-reason</script>",
    ],
)
def test_unverified_completion_and_forged_hint_never_claim_storage(
    completion, callback_request, reason
):
    completion.return_value = connect.CompleteResult(
        reason == "connected",
        reason,
        server_id=SERVER_ID,
        cookie_name="__Host-synthetic",
    )
    response = mcp_connect.connect_callback(callback_request)

    assert response.status_code == {"connected": 200, "gateway_unreachable": 502}.get(
        reason, 400
    )
    if reason == "gateway_unreachable":
        body = assert_console_page(
            response,
            RETURN_PATH,
            "Sign-in did not finish",
            "The sign-in didn't finish. Start a new sign-in.",
            "failure",
        )
    else:
        body = assert_console_page(
            response, RETURN_PATH, "Sign-in not checked", UNKNOWN, "pending"
        )
    for key, values in callback_request.GET.lists():
        if key != "signin":
            assert all(value not in body for value in values)
    assert SERVER_ID not in body and "untyped-reason" not in body
    completion.assert_called_once_with(callback_request.GET, callback_request.COOKIES)
    cookie = response.cookies["__Host-synthetic"]
    assert (cookie.value, cookie["max-age"], cookie["path"], cookie["samesite"]) == (
        "",
        0,
        "/",
        "Lax",
    )


@pytest.mark.parametrize("status", [403, 409, 502])
def test_typed_refusal_keeps_status_and_cannot_use_exception_text(
    completion, callback_request, settings, status
):
    settings.FRONTEND_BASE_URL = CONSOLE_ORIGIN + "/old-console/?ignored=1#fragment"
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = "https://start.example.test/not-a-return"
    completion.side_effect = connect.ConnectRefused(
        "client_changed", "private-exception-detail", status
    )
    response = mcp_connect.connect_callback(callback_request)

    assert response.status_code == status
    body = assert_console_page(
        response,
        CONSOLE_ORIGIN + RETURN_PATH,
        "Sign-in did not finish",
        "Sign-in setup changed. Start a new sign-in.",
        "failure",
    )
    assert "private-exception-detail" not in body
    assert not response.cookies


@pytest.fixture
def local_oauth(settings, monkeypatch):
    settings.FRONTEND_BASE_URL = CONSOLE_ORIGIN + "/old?ignored=1#fragment"
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    fake = FakeVendor()
    monkeypatch.setattr(connect.mcp_safe_fetch, "fetch", fake.fetch)
    monkeypatch.setattr(connect.gateway_credentials, "purge", Mock(return_value=True))
    monkeypatch.setattr("agentcc.services.config_push.get_gateway_client", Mock())
    return fake


@pytest.fixture
def catalog_attempt(organization, user, local_oauth, monkeypatch):
    card = {"id": APP_ID, "name": APP}
    other = {"id": OTHER_APP_ID, "name": OTHER_APP}
    bundle = connector_catalog.Bundle(
        "1",
        "synthetic",
        "synthetic",
        apps={
            entry["id"]: connector_catalog.AppEntry(entry, "oauth", "", {})
            for entry in (card, other)
        },
        providers={
            (app_id, "oauth"): {
                "app": app_id,
                "id": "oauth",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "auth": {"kind": "mcp_oauth"},
                "transport": {"kind": "http"},
            }
            for app_id in (APP_ID, OTHER_APP_ID)
        },
    )
    monkeypatch.setattr(connector_catalog, "load_bundle", lambda: bundle)
    seed_config(
        organization,
        servers={
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
                "catalog_ref": f"{APP_ID}/oauth@1.0.0",
            },
            "shared-slot": {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "shared", "kind": "oauth"},
                "catalog_ref": f"{APP_ID}/oauth@1.0.0",
            },
            "unmapped-slot": {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            },
        },
    )
    return card


def start(org, user, *, server=SERVER_ID, mode="user"):
    attempt = connect.start(org, user, server, mode=mode, individual_authenticated=True)
    browser = Client()
    browser.cookies[attempt.cookie_name] = attempt.cookie_value
    return attempt.authorize_url, browser


def finish(browser, **query):
    return browser.get(
        CALLBACK_PATH,
        {
            "iss": ISSUER,
            "return": ["https://evil.example.test/", "//evil.example.test"],
            "app": "forged-app-id",
            "signin": "connected",
            **query,
        },
    )


def drawer(outcome):
    return f"{CONSOLE_ORIGIN}{RETURN_PATH}?app={APP_ID}&signin={outcome}"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "outcome", ["stored", "failed-exchange", "unconfirmed-storage"]
)
def test_only_successful_exchange_stores_the_bound_account(
    organization, user, local_oauth, catalog_attempt, monkeypatch, outcome
):
    url, browser = start(organization, user)
    grants = Credential.objects.filter(
        organization=organization, user=user, server_id=SERVER_ID
    )
    token_endpoint = f"{ISSUER}/token"
    no_exchange = len(local_oauth.requests)
    assert not grants.exists()
    code, state = local_oauth.authorize(url)
    assert len(local_oauth.requests) == no_exchange
    assert not grants.exists()
    original_fetch = local_oauth.fetch
    during_exchange = []

    def fetch(url, **kwargs):
        if url == token_endpoint:
            during_exchange.append(grants.exists())
            if outcome == "failed-exchange":
                return _response(
                    400, {"error": "invalid_grant", "error_description": PRIVATE_LABEL}
                )
        return original_fetch(url, **kwargs)

    monkeypatch.setattr(connect.mcp_safe_fetch, "fetch", fetch)
    if outcome == "unconfirmed-storage":
        browser.raise_request_exception = False
        monkeypatch.setattr(
            connect, "_store_tokens", Mock(side_effect=DatabaseError(PRIVATE_LABEL))
        )
    with capture_logs() as events:
        response = finish(
            browser,
            code=code,
            state=state,
            error_description="opaque-query-description",
        )

    assert during_exchange == [False]
    if outcome == "stored":
        assert grants.count() == 1
        assert response.status_code == 200
        body = assert_console_page(
            response, drawer("saved"), "Account saved", UNCHECKED, "saved"
        )
        assert f"Sign-in for {APP}" in body
    elif outcome == "unconfirmed-storage":
        assert not grants.exists()
        assert response.status_code == 500
        body = assert_console_page(
            response,
            CONSOLE_ORIGIN + RETURN_PATH,
            "Sign-in not checked",
            UNKNOWN,
            "pending",
        )
    else:
        assert not grants.exists()
        assert response.status_code == 400
        body = assert_console_page(
            response,
            drawer("exchange_failed"),
            "Sign-in did not finish",
            "The sign-in didn't finish. Start a new sign-in.",
            "failure",
        )
    for value in (
        code,
        state,
        "opaque-query-description",
        PRIVATE_LABEL,
        "evil.example.test",
        "forged-app-id",
    ):
        assert value not in body and value not in repr(events)
    assert SERVER_ID not in body


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["removed", "new-path", "new-mode", "new-app"])
def test_server_changed_during_exchange_does_not_store_a_personal_grant(
    organization, user, local_oauth, catalog_attempt, monkeypatch, change
):
    url, browser = start(organization, user)
    code, state = local_oauth.authorize(url)
    original_fetch = local_oauth.fetch
    grants = Credential.objects.filter(
        organization=organization, user=user, server_id=SERVER_ID
    )

    def fetch(url, **kwargs):
        if url == f"{ISSUER}/token":
            assert not grants.exists()
            config = AgentccOrgConfig.no_workspace_objects.get(
                organization=organization, is_active=True
            )
            servers = config.mcp["servers"]
            if change == "removed":
                del servers[SERVER_ID]
            elif change == "new-path":
                servers[SERVER_ID]["url"] = SERVER_URL + "/new-route"
            elif change == "new-mode":
                servers[SERVER_ID]["credential"] = {"mode": "shared", "kind": "oauth"}
            else:
                servers[SERVER_ID]["catalog_ref"] = f"{OTHER_APP_ID}/oauth@1.0.0"
            config.save(update_fields=["mcp"])
        return original_fetch(url, **kwargs)

    monkeypatch.setattr(connect.mcp_safe_fetch, "fetch", fetch)
    response = finish(browser, code=code, state=state)

    assert any(request[1] == f"{ISSUER}/token" for request in local_oauth.requests)
    assert not grants.filter(status=Credential.Status.ACTIVE).exists()
    assert response.status_code == 400
    body = assert_console_page(
        response,
        CONSOLE_ORIGIN + RETURN_PATH,
        "Sign-in did not finish",
        "Sign-in setup changed. Start a new sign-in.",
        "failure",
    )
    for value in (APP, OTHER_APP, code, state, "Account saved", "forged-app-id"):
        assert value not in body


@pytest.mark.django_db
def test_server_is_rechecked_after_taking_the_personal_storage_lock(
    organization, user, local_oauth, catalog_attempt, monkeypatch
):
    url, browser = start(organization, user)
    code, state = local_oauth.authorize(url)
    original_lock = connect.lock_org

    def lock(org_id):
        original_lock(org_id)
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization_id=org_id, is_active=True
        )
        del config.mcp["servers"][SERVER_ID]
        config.save(update_fields=["mcp"])

    monkeypatch.setattr(connect, "lock_org", lock)
    response = finish(browser, code=code, state=state)

    assert not Credential.objects.filter(
        organization=organization, user=user, server_id=SERVER_ID
    ).exists()
    assert response.status_code == 400
    assert_console_page(
        response,
        CONSOLE_ORIGIN + RETURN_PATH,
        "Sign-in did not finish",
        "Sign-in setup changed. Start a new sign-in.",
        "failure",
    )


@pytest.mark.django_db
def test_a_stored_shared_grant_with_failed_config_push_has_gateway_copy(
    organization, user, local_oauth, catalog_attempt, monkeypatch
):
    url, browser = start(organization, user, server="shared-slot", mode="shared")
    code, state = local_oauth.authorize(url)
    gateway = Mock()
    gateway.set_org_config.side_effect = GatewayClientError("synthetic push failure")
    monkeypatch.setattr(config_push, "get_gateway_client", lambda: gateway)
    with capture_logs() as events:
        response = finish(browser, code=code, state=state)

    gateway.set_org_config.assert_called_once()
    assert any(event["event"] == "org_config_push_failed" for event in events)
    assert Credential.objects.filter(
        organization=organization,
        server_id="shared-slot",
        scope="shared",
        status=Credential.Status.ACTIVE,
    ).exists()
    assert response.status_code == 502
    body = assert_console_page(
        response,
        drawer("gateway_unreachable"),
        "Connection not confirmed",
        f"The organization's {APP} account has a saved sign-in, but the gateway can't use it. Ask an admin to check the gateway connection.",
        "failure",
    )
    assert "Account saved" not in body and "synthetic push failure" not in body


@pytest.mark.django_db
@pytest.mark.parametrize("server", [SERVER_ID, "shared-slot", "unmapped-slot"])
def test_decline_cannot_name_or_return_to_an_app_assigned_after_start(
    organization, user, local_oauth, catalog_attempt, server
):
    mode = "shared" if server == "shared-slot" else "user"
    url, browser = start(organization, user, server=server, mode=mode)
    state = parse_qs(urlsplit(url).query)["state"][0]
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    config.mcp["servers"][server]["catalog_ref"] = f"{OTHER_APP_ID}/oauth@1.0.0"
    config.save(update_fields=["mcp"])
    response = finish(browser, state=state, error="access_denied")

    assert response.status_code == 400
    body = assert_console_page(
        response,
        CONSOLE_ORIGIN + RETURN_PATH,
        "Sign-in did not finish",
        "You declined access to this app. This sign-in did not connect a new account.",
        "failure",
    )
    assert APP not in body and OTHER_APP not in body and state not in body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode,server,subject",
    [
        ("user", SERVER_ID, f"Your {APP} account"),
        ("shared", "shared-slot", f"The organization's {APP} account"),
    ],
)
def test_a_stored_grant_with_channel_off_has_scoped_gateway_copy(
    organization, user, local_oauth, catalog_attempt, monkeypatch, mode, server, subject
):
    url, browser = start(organization, user, server=server, mode=mode)
    code, state = local_oauth.authorize(url)
    monkeypatch.delenv(connect.INTERNAL_SECRET_ENV)
    response = finish(browser, code=code, state=state)

    assert Credential.objects.filter(
        organization=organization, server_id=server, scope=mode
    ).exists()
    assert response.status_code == 502
    body = assert_console_page(
        response,
        drawer("gateway_unreachable"),
        "Connection not confirmed",
        f"{subject} has a saved sign-in, but the gateway can't use it. Ask an admin to check the gateway connection.",
        "failure",
    )
    assert "Account saved" not in body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,outcome",
    [("access_denied", "access_denied"), ("opaque-vendor-error", "denied")],
)
def test_only_explicit_decline_blames_no_other_method_or_existing_grant(
    organization, user, local_oauth, catalog_attempt, error, outcome
):
    url, browser = start(organization, user)
    code, state = local_oauth.authorize(url)
    assert finish(browser, code=code, state=state).status_code == 200
    grant = Credential.objects.get(
        organization=organization, user=user, server_id=SERVER_ID
    )
    url, browser = start(organization, user)
    state = parse_qs(urlsplit(url).query)["state"][0]
    before = list(local_oauth.requests)
    with capture_logs() as events:
        response = finish(
            browser, state=state, error=error, error_description=PRIVATE_LABEL
        )

    grant.refresh_from_db()
    assert grant.version == 1 and grant.status == Credential.Status.ACTIVE
    assert local_oauth.requests == before
    assert response.status_code == 400
    detail = (
        f"You declined access to {APP}. This sign-in did not connect a new account."
        if outcome == "access_denied"
        else NEUTRAL
    )
    body = assert_console_page(
        response, drawer(outcome), "Sign-in did not finish", detail, "failure"
    )
    assert PRIVATE_LABEL not in body and PRIVATE_LABEL not in repr(events)
    assert "opaque-vendor-error" not in body and "opaque-vendor-error" not in repr(
        events
    )
    assert "nothing was connected" not in body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case", ["wrong-browser", "membership-withdrawn", "unmapped", "escaped"]
)
def test_app_return_requires_a_current_authorized_catalog_binding(
    organization, user, local_oauth, catalog_attempt, case
):
    if case == "escaped":
        catalog_attempt["name"] = '<img src="x" onerror="synthetic">'
    url, browser = start(
        organization, user, server="unmapped-slot" if case == "unmapped" else SERVER_ID
    )
    state = parse_qs(urlsplit(url).query)["state"][0]
    if case == "wrong-browser":
        browser = Client()
    if case == "membership-withdrawn":
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization, user=user
        ).update(is_active=False)
    response = finish(browser, state=state, error="access_denied")

    assert response.status_code == 400
    body = response.content.decode()
    if case in {"wrong-browser", "membership-withdrawn"}:
        links = [
            attrs["href"] for tag, attrs in CallbackPage(body).elements if tag == "a"
        ]
        assert links == [CONSOLE_ORIGIN + RETURN_PATH]
        assert (
            APP not in body
            and "You declined" not in body
            and "Account saved" not in body
        )
    elif case == "unmapped":
        assert_console_page(
            response,
            CONSOLE_ORIGIN + RETURN_PATH,
            "Sign-in did not finish",
            "You declined access to this app. This sign-in did not connect a new account.",
            "failure",
        )
    else:
        assert "<img" not in body and "&lt;img" in body
        (href,) = [
            attrs["href"] for tag, attrs in CallbackPage(body).elements if tag == "a"
        ]
        assert urljoin(CALLBACK, href) == drawer("access_denied")
    assert "evil.example.test" not in body and SERVER_ID not in body
    assert "forged-app-id" not in body and state not in body


@pytest.mark.django_db
def test_other_members_and_admin_never_get_the_personal_callback_receipt(
    organization, workspace, user, local_oauth, catalog_attempt
):
    owner, _ = member(organization, workspace)
    outsider, _ = member(organization, workspace)
    admin, _ = member(organization, workspace, level=Level.ADMIN)
    url, browser = start(organization, owner)
    code, state = local_oauth.authorize(url)
    own = finish(browser, code=code, state=state)
    assert own.status_code == 200
    assert_console_page(own, drawer("saved"), "Account saved", UNCHECKED, "saved")
    private = Credential.objects.get(
        organization=organization, user=owner, server_id=SERVER_ID
    )
    private.account_label = PRIVATE_LABEL
    private.save(update_fields=["account_label"])
    for viewer in (outsider, admin, user):
        other_attempt, _ = start(organization, owner)
        _, other_state = local_oauth.authorize(other_attempt)
        _, viewer_browser = start(organization, viewer)
        response = finish(viewer_browser, state=other_state, error="access_denied")
        assert response.status_code == 400
        body = response.content.decode()
        assert PRIVATE_LABEL not in body and str(private.pk) not in body
        assert APP not in body and "Account saved" not in body
        assert {"href": CONSOLE_ORIGIN + RETURN_PATH} in [
            attrs for tag, attrs in CallbackPage(body).elements if tag == "a"
        ]
        assert not Credential.objects.filter(
            organization=organization, user=viewer
        ).exists()
    private.refresh_from_db()
    assert private.status == Credential.Status.ACTIVE
    pasted = finish(Client(), state="synthetic-unbound-state")
    assert pasted.status_code == 400
    assert_console_page(
        pasted, CONSOLE_ORIGIN + RETURN_PATH, "Sign-in not checked", UNKNOWN, "pending"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("approved", [True, False], ids=["approve", "decline"])
def test_hosted_callback_keeps_its_page_return_status_and_redirect_uri(
    organization, user, local_oauth, monkeypatch, approved
):
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)
    seed_config(organization)
    backend = _key_client(organization, user)
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    vendor_redirect = _continue(browser, organization, link)
    assert vendor_redirect.status_code == 302
    vendor_url = vendor_redirect["Location"]
    assert parse_qs(urlsplit(vendor_url).query)["redirect_uri"] == [CALLBACK]
    code, state = local_oauth.authorize(vendor_url)
    query = {"code": code} if approved else {"error": "access_denied"}
    response = finish(browser, state=state, **query)

    assert response.status_code == (200 if approved else 400)
    assert not response.has_header("Location")
    body = response.content.decode()
    assert (
        "You are connected"
        if approved
        else "You declined access, so nothing was connected."
    ) in body
    links = [attrs["href"] for tag, attrs in CallbackPage(body).elements if tag == "a"]
    assert links == [RETURN_ORIGIN + "/"]
    requests = [
        data for _, url, data, *_ in local_oauth.requests if url == f"{ISSUER}/token"
    ]
    if approved:
        assert requests and requests[-1]["redirect_uri"] == CALLBACK
    else:
        assert not requests
    assert "Return to Connectors" not in body and 'http-equiv="refresh"' not in body
    assert "?app=" not in body and "signin=" not in body


def test_application_request_logs_do_not_keep_callback_query(
    completion, callback_request
):
    completion.return_value = connect.CompleteResult(False, "invalid_state")
    with capture_logs() as events:
        CallbackRequestMiddleware(mcp_connect.connect_callback)(callback_request)

    names = {"request_started", "request_finished"}
    paths = [event["request"] for event in events if event["event"] in names]
    assert paths == ["GET " + CALLBACK_PATH] * 2


@pytest.mark.parametrize("server", ["granian.access", "django.server"])
def test_access_logs_do_not_keep_callback_query(server, caplog):
    from granian.log import DEFAULT_ACCESSLOG_FMT, log_request_builder

    query = "code=synthetic-code&state=synthetic-state&error=synthetic-vendor-error"
    with caplog.at_level(logging.INFO, logger=server):
        if server == "granian.access":
            request = {
                "addr_remote": "127.0.0.1",
                "path": CALLBACK_PATH,
                "qs": query,
                "method": "GET",
                "scheme": "http",
                "protocol": "HTTP/1.1",
                "headers": lambda name: None,
            }
            log_request_builder(DEFAULT_ACCESSLOG_FMT)(
                time.time(), time.perf_counter(), request, 400
            )
        else:
            logging.getLogger(server).info(
                '"%s" %s %s', f"GET {CALLBACK_PATH}?{query} HTTP/1.1", "400", "2"
            )

    (record,) = [record for record in caplog.records if record.name == server]
    assert CALLBACK_PATH in record.getMessage()
    assert "synthetic-" not in repr(record.args)
    assert "synthetic-" not in record.getMessage()


# --- the page an organization's end user sees after the vendor --------------

COOKIE_NAME = "__Host-mcp-connect-callback-test"
MARK = (
    '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
    '<path fill="#5E6AD2" d="M1 1h22v22H1z"/></svg>'
)
APP_RETURN = "https://app.acme-travel.test/connected"


def _end_user(ok, reason, **fields):
    values = {
        "server_id": "acme-docs",
        "cookie_name": COOKIE_NAME,
        "end_user_org": "Acme Travel",
        "return_to": APP_RETURN,
        "end_user_server": "Acme Docs",
    }
    values.update(fields)
    return mcp_connect.connect.CompleteResult(ok, reason, **values)


def _ident(body):
    import re

    found = re.search(r'<p class="ident-name">(.*?)</p>', body)
    return re.sub(r"<[^>]+>", "", found.group(1)) if found else None


@pytest.mark.parametrize(
    "ok,reason", [(True, "connected"), (False, "denied"), (False, "expired")]
)
def test_the_end_user_page_names_the_app_and_the_vendor_with_its_mark(
    completion, callback_request, ok, reason
):
    completion.return_value = _end_user(
        ok, reason, end_user_icon={"light": MARK, "dark": MARK}
    )

    body = mcp_connect.connect_callback(callback_request).content.decode()

    assert _ident(body) == "Acme Travel · Acme Docs"
    assert MARK in body
    assert '<span class="mono c' in body and ">AT</span>" in body
    assert "Integrations" not in body


def test_the_end_user_page_draws_a_monogram_for_a_vendor_without_a_mark(
    completion, callback_request
):
    completion.return_value = _end_user(
        True, "connected", end_user_server="mcp.e2e-public.test"
    )

    body = mcp_connect.connect_callback(callback_request).content.decode()

    assert _ident(body) == "Acme Travel · mcp.e2e-public.test"
    assert ">M</span>" in body
    main = body.split("<main>", 1)[1]
    assert main.count("mcp.e2e-public.test") == main.count(
        '<span class="nw">mcp.e2e-public.test</span>'
    )


def _actions(body):
    import re

    main = body.split("<main>", 1)[1].split("</main>", 1)[0]
    return re.findall(
        r'<(a|button)[^>]*class="([^"]*)"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', main
    )


def _main_text(body):
    import re

    main = body.split("<main>", 1)[1].split("</main>", 1)[0]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main)).strip()


def test_the_end_user_success_page_says_the_app_is_connected_to_the_vendor(
    completion, callback_request
):
    completion.return_value = _end_user(True, "connected")

    response = mcp_connect.connect_callback(callback_request)

    assert response.status_code == 200
    body = response.content.decode()
    page = CallbackPage(body)
    headings = body.split("<h1>", 1)[1].split("</h1>", 1)[0]
    assert headings == "Acme Travel is connected to Acme Docs"
    assert '<div class="status ok">' in body
    text = _main_text(body)
    assert (
        "Acme Travel can now use your Acme Docs account. To disconnect later, go "
        "to Acme Travel." in text
    )
    assert "holds the access" not in text and "keeps the access" not in text
    assert "act for you" not in text and "password" not in text
    assert "You can disconnect anytime from Acme Travel." not in text
    assert "You can close this tab." in text
    # One way on: back to the app, at the address its backend chose.
    assert _actions(body) == [
        ("a", "button primary", APP_RETURN, "Return to Acme Travel")
    ]
    assert not any(tag in {"script", "form"} for tag, _ in page.elements)


def test_a_declined_end_user_page_has_one_way_back_that_its_words_agree_with(
    completion, callback_request
):
    completion.return_value = _end_user(False, "denied")

    response = mcp_connect.connect_callback(callback_request)

    assert response.status_code == 400
    body = response.content.decode()
    text = _main_text(body)
    assert "Not connected" in text
    assert "You chose not to let Acme Travel access your Acme Docs account." in text
    assert "has no access to it" not in text
    assert "declined" not in text
    assert "To connect later, go back to Acme Travel and choose Connect." in text
    assert "Connect again" not in body and "connect from there" not in text
    assert '<div class="status neutral">' in body
    assert _actions(body) == [
        ("a", "button primary", APP_RETURN, "Return to Acme Travel")
    ]


def test_a_declined_end_user_page_without_a_way_back_says_to_close_it(
    completion, callback_request
):
    completion.return_value = _end_user(False, "denied", return_to="")

    body = mcp_connect.connect_callback(callback_request).content.decode()

    text = _main_text(body)
    assert "To connect later, go back to Acme Travel and choose Connect." in text
    assert "You can close this page." in text
    assert _actions(body) == []


def _buttons(body):
    import re

    main = body.split("<main>", 1)[1].split("</main>", 1)[0]
    found = re.findall(
        r'<(a|button)[^>]*class="([^"]*)"[^>]*>(.*?)</(?:a|button)>', main
    )
    return [(tag, css, re.sub(r"<[^>]+>", "", label)) for tag, css, label in found]


RETRY_PATH = (
    "/agentcc/hosted-connect/11111111-1111-4111-8111-111111111111/"
    "22222222-2222-4222-8222-222222222222/continue/"
)


def test_a_declined_end_user_page_leads_back_to_the_app_and_offers_a_retry_second(
    completion, callback_request
):
    completion.return_value = _end_user(False, "denied", end_user_retry=RETRY_PATH)

    response = mcp_connect.connect_callback(callback_request)

    assert response.status_code == 400
    body = response.content.decode()
    main = body.split("<main>", 1)[1].split("</main>", 1)[0]
    text = _main_text(body)
    assert "You chose not to let Acme Travel access your Acme Docs account." in text
    assert "has no access to it" not in text
    # The buttons say what to do; no line repeats them.
    assert "change your mind" not in text and 'class="muted"' not in main
    assert "choose Connect" not in text
    # Return leads as the primary button; Try again follows as the secondary.
    assert _buttons(body) == [
        ("a", "button primary", "Return to Acme Travel"),
        ("button", "secondary", "Try again"),
    ]
    assert main.index("Return to Acme Travel") < main.index("Try again")
    assert f'<form method="post" action="{RETRY_PATH}">' in main
    # The retry form after the Return link keeps the gap between two buttons.
    assert ".actions>*+form{margin-top:10px}" in body


def test_a_declined_end_user_page_without_a_vendor_name_says_so_plainly(
    completion, callback_request
):
    completion.return_value = _end_user(False, "denied", end_user_server="")

    text = _main_text(mcp_connect.connect_callback(callback_request).content.decode())

    assert "You chose not to let Acme Travel access your account." in text
    assert "has no access to it" not in text
