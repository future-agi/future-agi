# ruff: noqa: F811 -- shared waitlist and OAuth provider fixtures
"""Launch waitlist: who a signup gates, what a gated signup creates, and the key creators.

Outcome tests through the real signup paths (email view, Google, GitHub and
Microsoft callbacks) also pin that each self-serve call site passes
``self_serve=True`` and its own ``email_verified``.
"""

from __future__ import annotations

import os
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

# Imported before any test patches accounts.utils.process_post_registration,
# which this module binds at import.
from accounts.aws_marketplace_utils import process_aws_signup
from accounts.models.demo_seed import DemoSeedRequest
from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import WaitlistEntry, WaitlistSettings, WaitlistStatus
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    gated_org,
    jwt_client,
    reset_waitlist_settings_cache,
    waitlist_on,
)
from accounts.utils import (
    _run_post_registration,
    create_owner_account,
    ensure_demo_seed_intent,
    first_signup,
    process_post_registration,
)
from accounts.waitlist import services
from saml2_auth import views as sso_views
from saml2_auth.tests.test_oauth_callback_state import (  # noqa: F401
    GITHUB_API,
    _Reply,
    _signed_in,
    _start,
    providers,
    signing_key,
)

DOMAIN = "waitlist-acme.com"


def _email(domain: str = DOMAIN) -> str:
    return f"owner-{uuid4().hex[:8]}@{domain}"


def _allow(*domains: str, enabled: bool = True) -> None:
    row, _ = WaitlistSettings.objects.get_or_create(pk=1)
    row.allowed_domains = list(domains)
    row.enabled = enabled
    row.save()
    reset_waitlist_settings_cache()


@pytest.fixture
def quiet_signup():
    """Keep first_signup's analytics and telemetry off the network."""
    with (
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
        patch("accounts.utils._record_signup_api_key_event"),
        patch("accounts.utils._fire_deployment_telemetry_registration"),
        patch("accounts.utils.process_post_registration") as post_registration,
    ):
        yield post_registration


def _signup(email: str, **kwargs) -> User:
    return first_signup({"email": email, "full_name": "Waitlist Owner"}, **kwargs)


def _assert_gated(user: User, *, work_email: bool = True) -> None:
    org = Organization.objects.get(pk=user.organization_id)
    assert org.waitlist_gated is True
    entry = WaitlistEntry.objects.get(organization=org)
    assert entry.user_id == user.id
    assert entry.status == WaitlistStatus.WAITLISTED
    assert entry.work_email is work_email
    keys = OrgApiKey.no_workspace_objects.filter(organization=org, type="system")
    assert [k.enabled for k in keys] == [False]
    assert not DemoSeedRequest.objects.filter(organization=org).exists()


def _assert_open(user: User) -> None:
    org = Organization.objects.get(pk=user.organization_id)
    assert org.waitlist_gated is False
    assert not WaitlistEntry.objects.filter(organization=org).exists()
    keys = OrgApiKey.no_workspace_objects.filter(organization=org, type="system")
    assert [k.enabled for k in keys] == [True]
    assert DemoSeedRequest.objects.filter(organization=org).exists()


# --- first_signup marking ------------------------------------------------------


@pytest.mark.django_db
def test_gated_signup_keeps_post_registration(
    waitlist_on, quiet_signup, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        user = _signup(_email(), self_serve=True, email_verified=True)
    _assert_gated(user)
    # Password email, HubSpot and the Slack join post still run.
    quiet_signup.assert_called_once()


@pytest.mark.django_db
def test_gated_signup_evicts_its_disabled_system_key(
    waitlist_on, quiet_signup, django_capture_on_commit_callbacks
):
    with (
        patch("accounts.key_cache.publish_key_revocation") as publish,
        django_capture_on_commit_callbacks(execute=True),
    ):
        user = _signup(_email(), self_serve=True, email_verified=True)
    _assert_gated(user)
    key = OrgApiKey.no_workspace_objects.get(
        organization_id=user.organization_id, type="system"
    )
    publish.assert_any_call(key.api_key, key.secret_key)


@pytest.mark.django_db
def test_allow_listed_verified_signup_is_exempt(waitlist_on, quiet_signup):
    _allow(DOMAIN)
    _assert_open(_signup(_email(), self_serve=True, email_verified=True))


@pytest.mark.django_db
def test_unverified_address_gets_no_exemption(waitlist_on, quiet_signup):
    _allow(DOMAIN)
    _assert_gated(_signup(_email(), self_serve=True))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "domain", ["waitlist-acme.com.evil.io", "sub.waitlist-acme.com"]
)
def test_allow_list_is_exact_match(waitlist_on, quiet_signup, domain):
    _allow(DOMAIN)
    _assert_gated(_signup(_email(domain), self_serve=True, email_verified=True))


@pytest.mark.django_db
def test_allow_list_matches_domain_case_insensitively(waitlist_on, quiet_signup):
    _allow(DOMAIN)
    email = f"Owner-{uuid4().hex[:6]}@WAITLIST-ACME.COM"
    _assert_open(_signup(email, self_serve=True, email_verified=True))


@pytest.mark.django_db
def test_non_self_serve_signup_is_never_gated(waitlist_on, quiet_signup):
    _assert_open(_signup(_email()))


@pytest.mark.django_db
def test_create_owner_account_is_never_gated(waitlist_on, quiet_signup):
    user = create_owner_account(_email(), "Operator", "Synthetic-pass-123!")
    assert not Organization.objects.get(pk=user.organization_id).waitlist_gated
    assert not WaitlistEntry.objects.exists()


@pytest.mark.django_db
def test_runtime_switch_off_does_not_gate(waitlist_on, quiet_signup):
    _allow(enabled=False)
    _assert_open(_signup(_email(), self_serve=True))


@pytest.mark.django_db
def test_env_on_gates_nobody_until_the_runtime_switch_is_on(settings, quiet_signup):
    settings.LAUNCH_WAITLIST_ENABLED = True
    settings.CLOUD_DEPLOYMENT = "US"
    reset_waitlist_settings_cache()
    _assert_open(_signup(_email(), self_serve=True))
    assert WaitlistSettings.objects.get(pk=1).enabled is False
    services.set_waitlist_enabled(True, None)
    reset_waitlist_settings_cache()
    _assert_gated(_signup(_email(), self_serve=True))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("enabled", "deployment"), [(False, "US"), (True, ""), (False, "")]
)
def test_env_off_or_self_hosted_is_today(settings, quiet_signup, enabled, deployment):
    settings.LAUNCH_WAITLIST_ENABLED = enabled
    settings.CLOUD_DEPLOYMENT = deployment
    reset_waitlist_settings_cache()
    _assert_open(_signup(_email(), self_serve=True))


@pytest.mark.django_db
def test_work_email_is_checked_once_and_stored(waitlist_on, quiet_signup):
    import accounts.utils as account_utils

    with patch.object(
        account_utils, "is_work_email", wraps=account_utils.is_work_email
    ) as spy:
        user = _signup(_email(), self_serve=True)
    spy.assert_called_once()
    assert WaitlistEntry.objects.get(user=user).work_email is True


@pytest.mark.django_db
def test_allow_any_email_stores_work_email_false(waitlist_on, quiet_signup):
    with patch.dict(os.environ, {"ALLOW_ANY_EMAIL": "true"}):
        user = _signup(_email("gmail.com"), self_serve=True)
    _assert_gated(user, work_email=False)


# --- demo seeding ----------------------------------------------------------------


@pytest.mark.django_db
def test_post_registration_paths_write_no_seed_intent_for_a_gated_org(
    waitlist_on, quiet_signup, settings
):
    user = _signup(_email(), self_serve=True)
    org_id = user.organization_id
    with patch("tfc.temporal.drop_in.start_activity") as start:
        process_post_registration(user.id, organization_id=org_id)
    assert start.call_args.args[0] == "run_post_registration_activity"
    with (
        patch.dict(os.environ, {"ENV_TYPE": "staging"}),
        patch("accounts.utils.send_signup_email") as mail,
        patch("accounts.utils.send_hubspot_notification", return_value=(True, None)),
        patch("accounts.utils.send_slack_notification") as slack,
        patch("accounts.utils._dispatch_demo_seeding") as seed,
    ):
        _run_post_registration(user.id)
    mail.assert_called_once()
    slack.assert_called_once()
    seed.assert_not_called()
    assert not DemoSeedRequest.objects.filter(organization_id=org_id).exists()


@pytest.mark.django_db
def test_seed_intent_waits_for_the_flag_even_with_the_runtime_switch_off(
    gated_org,
):
    _allow(enabled=False)
    org = gated_org.organization
    assert ensure_demo_seed_intent(org.id, gated_org.user.id, dispatch=True) is False
    assert not DemoSeedRequest.objects.filter(organization=org).exists()


@pytest.mark.django_db
def test_seed_intent_dispatches_once_after_the_flag_clears(
    gated_org, django_capture_on_commit_callbacks
):
    org = gated_org.organization
    Organization.objects.filter(pk=org.pk).update(waitlist_gated=False)
    with (
        patch("accounts.utils._dispatch_demo_seeding") as seed,
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert ensure_demo_seed_intent(org.id, gated_org.user.id, dispatch=True)
    seed.assert_called_once_with(org.id)
    assert DemoSeedRequest.objects.get(organization=org).user_id == gated_org.user.id


@pytest.mark.django_db
def test_recovery_ignores_a_gated_org(gated_org):
    from accounts.demo_seeding import recover_pending_demo_data

    with patch("tfc.temporal.drop_in.start_activity") as start:
        recover_pending_demo_data()
    org_id = str(gated_org.organization.id)
    assert all(org_id not in str(call) for call in start.call_args_list)


# --- email signup view -----------------------------------------------------------


@pytest.fixture
def cloud_signup_view(quiet_signup):
    with (
        patch.dict(os.environ, {"ENV_TYPE": "test"}),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.email_helper"),
        patch("accounts.views.signup.track_mixpanel_event"),
    ):
        yield


def _post_signup(email: str):
    return APIClient().post(
        "/accounts/signup/",
        {
            "email": email,
            "full_name": "Waitlist Owner",
            "company_name": "",
            "recaptcha_response": "token",
            "allow_email": True,
        },
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("listed", "gated"), [(False, True), (True, False)])
def test_email_signup_view(waitlist_on, cloud_signup_view, listed, gated):
    if listed:
        _allow(DOMAIN)
    email = _email()
    with patch("accounts.views.signup.is_oss", return_value=False):
        response = _post_signup(email)
    assert response.status_code == 200, response.content
    user = User.objects.get(email=email)
    (_assert_gated if gated else _assert_open)(user)


@pytest.mark.django_db
def test_email_signup_with_a_broken_ee_import_gets_no_exemption(
    waitlist_on, cloud_signup_view
):
    _allow(DOMAIN)
    email = _email()
    with patch("accounts.views.signup.is_oss", return_value=True):
        response = _post_signup(email)
    assert response.status_code == 200, response.content
    _assert_gated(User.objects.get(email=email))


# --- SSO signups ---------------------------------------------------------------


def _sso_signup(providers, provider: str, email: str):
    providers.email = email
    if provider == "microsoft":
        # A new Microsoft account reads its display name from Graph /me.
        original = providers.get

        def get(url, **kwargs):
            if url == f"{sso_views.MICROSOFT_GRAPH_API}/me":
                providers.calls.append(("GET", url))
                return _Reply(200, {"displayName": "Synthetic", "mail": email})
            return original(url, **kwargs)

        providers.get = get
    client = APIClient()
    query = _start(client, provider, providers)
    response = client.get(
        reverse(
            {
                "google": "auth0_callback",
                "github": "github-callback",
                "microsoft": "microsoft-callback",
            }[provider]
        ),
        {"code": "synthetic-state-test-code", "state": query["state"]},
    )
    _signed_in(response)
    return User.objects.get(email=email.lower())


def _github_emails(providers, reply):
    """Answer GitHub's /user/emails with ``reply`` (a _Reply or an exception)."""
    original = providers.get

    def get(url, **kwargs):
        if url == f"{GITHUB_API}/user/emails":
            providers.calls.append(("GET", url))
            if isinstance(reply, Exception):
                raise reply
            return reply
        return original(url, **kwargs)

    providers.get = get


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "microsoft"])
@pytest.mark.parametrize(("listed", "gated"), [(False, True), (True, False)])
def test_google_and_microsoft_signups(waitlist_on, providers, provider, listed, gated):
    if listed:
        _allow(DOMAIN)
    user = _sso_signup(providers, provider, _email())
    (_assert_gated if gated else _assert_open)(user)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reply",
    [
        lambda email: _Reply(
            200, [{"email": email, "primary": True, "verified": False}]
        ),
        lambda email: _Reply(200, [{"email": email.upper(), "verified": True}]),
        lambda email: _Reply(200, [{"email": "other@x.io", "verified": True}]),
        lambda email: _Reply(200, {"email": email, "verified": True}),
        lambda email: _Reply(500, []),
        lambda email: RuntimeError("github down"),
    ],
    ids=["unverified", "not-primary", "missing", "not-a-list", "non-200", "raises"],
)
def test_github_profile_email_needs_the_verified_flag(waitlist_on, providers, reply):
    _allow(DOMAIN)
    email = _email()
    _github_emails(providers, reply(email))
    providers.email = email
    client = APIClient()
    query = _start(client, "github", providers)
    response = client.get(
        reverse("github-callback"),
        {"code": "synthetic-state-test-code", "state": query["state"]},
    )
    assert response.status_code == 302
    assert not User.objects.filter(email=email.lower()).exists()


@pytest.mark.django_db
def test_github_primary_verified_address_is_exempt(waitlist_on, providers, monkeypatch):
    _allow(DOMAIN)
    email = _email()
    original = providers.get

    def get(url, **kwargs):
        providers.calls.append(("GET", url))
        if url == f"{GITHUB_API}/user":
            import zlib

            return _Reply(
                200,
                {
                    "id": zlib.crc32(email.encode()) + 1,
                    "email": None,
                    "name": "Synthetic",
                    "login": "s",
                },
            )
        if url == f"{GITHUB_API}/user/emails":
            return _Reply(200, [{"email": email, "primary": True, "verified": True}])
        return original(url, **kwargs)

    providers.get = get
    _assert_open(_sso_signup(providers, "github", email))
    # The address came from /user/emails itself: no second lookup.
    assert providers.calls.count(("GET", f"{GITHUB_API}/user/emails")) == 1


@pytest.mark.django_db
def test_github_login_with_the_waitlist_off_makes_no_extra_call(providers, settings):
    settings.LAUNCH_WAITLIST_ENABLED = False
    email = _email()
    with patch.object(sso_views, "_github_email_verified") as lookup:
        _assert_open(_sso_signup(providers, "github", email))
    lookup.assert_not_called()
    assert providers.calls.count(("GET", f"{GITHUB_API}/user/emails")) == 1


@pytest.mark.django_db
def test_marketplace_onboarding_token_never_reaches_first_signup(waitlist_on):
    with (
        patch.object(sso_views, "marketplace_signup") as marketplace,
        patch.object(sso_views, "first_signup") as signup,
        patch.object(sso_views, "get_mixpanel_properties"),
        patch.object(sso_views, "track_mixpanel_event"),
    ):
        sso_views.resolve_sso_user(_email(), "Name", "token", "google")
    marketplace.assert_called_once()
    signup.assert_not_called()


@pytest.mark.django_db
def test_aws_marketplace_signup_is_never_gated(waitlist_on):
    from accounts.models.aws_marketplace import AWSMarketplaceCustomer

    org = Organization.objects.create(name="AWS customer")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier=f"waitlist-aws-{uuid4().hex[:8]}",
        customer_aws_account_id="123456789012",
        product_code="test",
        organization=org,
    )
    with patch("tfc.temporal.drop_in.start_activity"):
        process_aws_signup(_email(), "AWS Owner", customer.customer_identifier)
    org.refresh_from_db()
    assert org.waitlist_gated is False
    assert not WaitlistEntry.objects.exists()
    assert DemoSeedRequest.objects.filter(organization=org).exists()


# --- lazy key creators -------------------------------------------------------------


@pytest.mark.django_db
def test_call_websocket_never_relays_or_mints_for_a_gated_org(gated_org, settings):
    from model_hub.utils import call_websocket

    settings.WEBSOCKET_ENDPOINT = "http://backend.internal/call-websocket/"
    org = gated_org.organization
    with patch("model_hub.utils.requests.post") as post:
        result = call_websocket(org.id, {"x": 1})
        # A gated org that lost its key gets a disabled one, never an enabled one.
        OrgApiKey.no_workspace_objects.filter(organization=org).delete()
        again = call_websocket(org.id, {"x": 1})
    assert result["status"] == again["status"] == "error"
    post.assert_not_called()
    keys = OrgApiKey.all_objects.filter(organization=org, type="system", deleted=False)
    assert [k.enabled for k in keys] == [False]


@pytest.mark.django_db
def test_system_emit_credentials_return_the_disabled_key(gated_org):
    from tracer.services.collector_ingest import resolve_system_emit_credentials

    org = gated_org.organization
    key = gated_org.system_key
    assert resolve_system_emit_credentials(str(org.id), None) == (
        key.api_key,
        key.secret_key,
    )
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).delete()
    assert resolve_system_emit_credentials(str(org.id), None) is not None
    keys = OrgApiKey.all_objects.filter(organization=org, type="system", deleted=False)
    assert [k.enabled for k in keys] == [False]


@pytest.mark.django_db
def test_get_keys_is_409_while_a_gated_org_awaits_release(gated_org):
    # Runtime switch off: the gate is open but the release has not run yet.
    _allow(enabled=False)
    org = gated_org.organization
    response = jwt_client(gated_org.user, org).get("/accounts/keys/")
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "waitlist_release_pending"
    assert OrgApiKey.all_objects.filter(organization=org, type="system").count() == 1


@pytest.mark.django_db
def test_get_keys_for_an_ungated_org_is_today(gated_org):
    _allow(enabled=False)
    org = gated_org.organization
    Organization.objects.filter(pk=org.pk).update(waitlist_gated=False)
    OrgApiKey.all_objects.filter(organization=org).delete()
    response = jwt_client(gated_org.user, org).get("/accounts/keys/")
    assert response.status_code == 200, response.content
    assert OrgApiKey.no_workspace_objects.filter(
        organization=org, type="system", enabled=True
    ).exists()
