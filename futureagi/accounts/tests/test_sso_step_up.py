"""SSO step-up and the step-up `reason` (reauth item 4).

A step-up for an SSO user starts Google's flow with prompt=login and max_age=0 and records its START
time on that session before the redirect. The callback stamps `interactive_auth_at` on that one
session only when the IdP's signed `auth_time` is at or after the start; an older one (a silent
sign-in reused the IdP's session) or none at all fails closed. GitHub and Microsoft carry no
`auth_time` the callback can check, so their step-up is refused. `reason` is a closed choice on every
step-up endpoint and is written to the audit entry.

The IdP is the owned HTTPS server of saml2_auth/tests/test_google_oauth.py: real callback, real
verifier, synthetic identities.
"""

import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.sso_step_up_state import SsoStepUpState
from accounts.models.user import User
from accounts.omega_session import HostAssertionSigner
from accounts.tests.test_omega_auth_time import _access, _reload
from accounts.tests.test_omega_session_exchange import ExchangeFixture
from saml2_auth.tests.oauth_sign_in import start_sign_in
from saml2_auth.tests.test_google_oauth import (  # noqa: F401  (fixtures)
    CODE,
    EMAIL,
    PROFILE,
    identity_server,
    signing_keys,
)

START = "/accounts/step-up/sso/"
pytestmark = pytest.mark.django_db


@pytest.fixture
def sso_user(db):
    org = Organization.objects.create(name="Synthetic SSO step-up")
    return User.objects.create_user(
        email=EMAIL, name=PROFILE, password="synthetic-password", organization=org
    )


def _client(bearer):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
    return client


def _start(bearer, **body):
    body.setdefault("provider", "google")
    return _client(bearer).post(START, body, format="json")


BINDING_COOKIE = "omega_step_up_bind"
# The browser each state was started in: its binding cookie, by state.
_BROWSERS = {}


def _state_of(response):
    assert response.status_code == 200, response.content
    url = response.json()["result"]["url"] if "result" in response.json() else response.json()["url"]
    query = parse_qs(urlparse(url).query)
    morsel = response.cookies.get(BINDING_COOKIE)
    _BROWSERS[query["state"][0]] = morsel.value if morsel else None
    return url, query


def _callback(state, binding="initiating browser", **_):
    """The IdP sends the browser back. By default it is the browser that started
    the step-up, carrying the binding cookie the start set; ``binding`` is what
    another browser presents (None: no cookie)."""
    client = APIClient()
    if binding == "initiating browser":
        binding = _BROWSERS.get(state)
    if binding is not None:
        client.cookies[BINDING_COOKIE] = binding
    return client.get(reverse("auth0_callback"), {"code": CODE, "state": state})


def _ok(response):
    assert response.status_code == 302
    return parse_qs(urlparse(response["Location"]).query)


def _now():
    """The IdP's clock, read when it answers."""
    return int(time.time())


def _stepped(identity_server, bearer, **claims):
    """Start a step-up, let the IdP answer with ``claims``, return (state, callback).

    A callable claim is read only after the start, as a real IdP's ``auth_time`` is:
    read before it, it can fall in the second before the start and be refused.
    """
    _, query = _state_of(_start(bearer))
    state = query["state"][0]
    identity_server["issue"](
        claims={
            name: value() if callable(value) else value
            for name, value in claims.items()
        }
    )
    return state, _callback(state)


def test_the_start_asks_google_for_a_fresh_sign_in_and_records_when(sso_user):
    token, bearer = _access(sso_user)
    before = timezone.now()
    url, query = _state_of(_start(bearer))
    assert query["prompt"] == ["login"] and query["max_age"] == ["0"]
    assert query["state"][0]
    started = _reload(token).step_up_started_at
    assert started is not None and before <= started <= timezone.now()
    assert _reload(token).interactive_auth_at is None


def test_a_fresh_sign_in_stamps_that_session_and_issues_no_new_one(
    identity_server, sso_user
):
    mine, bearer = _access(sso_user)
    other, _ = _access(sso_user)
    sessions = AuthToken.no_workspace_objects.count()
    state, response = _stepped(identity_server, bearer, auth_time=_now)
    query = _ok(response)
    assert query.get("step_up") == ["ok"] and "code" not in query
    assert _reload(mine).interactive_auth_at is not None
    assert _reload(other).interactive_auth_at is None
    assert AuthToken.no_workspace_objects.count() == sessions


def test_the_stamp_is_the_idps_auth_time(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    fresh = _now()
    identity_server["issue"](claims={"auth_time": fresh})
    assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert int(_reload(mine).interactive_auth_at.timestamp()) == fresh


def test_a_silent_sign_in_with_an_older_auth_time_is_refused(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    _, response = _stepped(
        identity_server, bearer, **{"auth_time": int(time.time()) - 3600}
    )
    assert _ok(response).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_an_idp_that_sends_no_auth_time_fails_closed(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    _, response = _stepped(identity_server, bearer)
    assert _ok(response).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


@pytest.mark.parametrize("bad", ["yesterday", -1, True, 10**15, None])
def test_a_malformed_or_future_auth_time_is_refused(identity_server, sso_user, bad):
    mine, bearer = _access(sso_user)
    _, response = _stepped(identity_server, bearer, **{"auth_time": bad})
    assert _ok(response).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_a_login_through_google_never_stamps(identity_server, sso_user):
    identity_server["issue"](claims={"auth_time": int(time.time())})
    started = start_sign_in("google")
    client = APIClient()
    client.cookies[started.cookie_name] = started.cookie_value
    response = client.get(
        reverse("auth0_callback"), {"code": CODE, "state": started.state}
    )
    assert response.status_code == 302
    # A real sign-in: the one-time code was issued, not the error redirect.
    assert "code" in parse_qs(urlparse(response["Location"]).query)
    assert not AuthToken.no_workspace_objects.filter(
        user=sso_user, interactive_auth_at__isnull=False
    ).exists()


def test_the_callback_stamps_only_the_session_that_started_it(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    other, other_bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    # Another session of the same person starts nothing; the state names mine.
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert _reload(mine).interactive_auth_at is not None
    assert _reload(other).interactive_auth_at is None
    assert _reload(other).step_up_started_at is None


def test_a_state_is_single_use(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state, first = _stepped(identity_server, bearer, auth_time=_now)
    assert _ok(first).get("step_up") == ["ok"]
    AuthToken.no_workspace_objects.filter(pk=mine.pk).update(interactive_auth_at=None)
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_a_state_for_a_session_that_ended_stamps_nothing(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    other, _ = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    AuthToken.no_workspace_objects.filter(pk=mine.pk).update(is_active=False)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None
    assert _reload(other).interactive_auth_at is None


def test_a_newer_start_replaces_an_older_one(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    old = _state_of(_start(bearer))[1]["state"][0]
    _state_of(_start(bearer))
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(old)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_another_persons_identity_cannot_step_up_this_session(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    identity_server["issue"](
        claims={"email": "someone-else@example.test", "auth_time": int(time.time())}
    )
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_an_expired_start_is_refused(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    SsoStepUpState.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


@pytest.mark.parametrize("provider", ["github", "microsoft", "saml", "nope"])
def test_idps_without_a_checkable_auth_time_are_refused(sso_user, provider):
    mine, bearer = _access(sso_user)
    response = _start(bearer, provider=provider)
    assert response.status_code == 400
    assert _reload(mine).step_up_started_at is None


def test_only_a_browser_session_starts_one(sso_user):
    refresh = AuthToken.no_workspace_objects.create(
        user=sso_user, auth_type="refresh", is_active=True, last_used_at=timezone.now()
    )
    assert APIClient().post(START, {"provider": "google"}, format="json").status_code in (401, 403)
    assert refresh.step_up_started_at is None


def test_amr_is_passed_through_when_the_idp_sends_it(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    _stepped(identity_server, bearer, auth_time=_now, amr=["pwd", "mfa"])
    assert _reload(mine).interactive_amr == ["pwd", "mfa"]


def test_no_amr_is_stored_when_the_idp_sends_none(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    _stepped(identity_server, bearer, auth_time=_now)
    assert _reload(mine).interactive_auth_at is not None
    assert _reload(mine).interactive_amr is None


class TestAmrClaim(ExchangeFixture):
    def test_the_assertion_carries_amr_with_auth_time(self):
        checked = timezone.now() - timedelta(seconds=30)
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=checked, interactive_amr=["pwd", "mfa"]
        )
        claims = self.claims(self.exchange())
        assert claims["amr"] == ["pwd", "mfa"]

    def test_no_amr_without_auth_time_or_without_a_stored_one(self):
        assert "amr" not in self.claims(self.exchange())
        AuthToken.no_workspace_objects.filter(pk=self.token.pk).update(
            interactive_auth_at=timezone.now()
        )
        assert "amr" not in self.claims(self.exchange())

    def test_the_signer_refuses_amr_outside_a_session_assertion(self):
        signer = HostAssertionSigner.from_environment()
        with pytest.raises(ValueError):
            signer.issue(
                subject=str(self.user.pk),
                organization_id=str(self.organization.pk),
                workspace_id=str(self.workspace.pk),
                role="member",
                audience="omega-squad",
                auth_method="api_key",
                credential_id=str(self.token.pk),
                amr=["pwd"],
            )


class TestReason:
    PASSWORD = "/accounts/step-up/password/"

    def test_a_known_reason_is_accepted_and_audited(self, sso_user):
        token, bearer = _access(sso_user)
        response = _client(bearer).post(
            self.PASSWORD,
            {"password": "synthetic-password", "reason": "commands.run"},
            format="json",
        )
        assert response.status_code == 200, response.content
        (entry,) = AuditLog.objects.filter(action="step_up.verified")
        assert entry.actor_id == sso_user.pk and entry.organization_id == sso_user.organization_id
        assert entry.metadata["reason"] == "commands.run"
        assert entry.metadata["method"] == "password"
        assert entry.metadata["sid"] == str(token.pk)

    def test_no_reason_is_audited_as_none(self, sso_user):
        _, bearer = _access(sso_user)
        _client(bearer).post(self.PASSWORD, {"password": "synthetic-password"}, format="json")
        (entry,) = AuditLog.objects.filter(action="step_up.verified")
        assert entry.metadata["reason"] is None

    @pytest.mark.parametrize("bad", ["rm -rf", "", "Commands.Run", 7, ["commands.run"]])
    def test_any_other_reason_is_a_400_and_stamps_nothing(self, sso_user, bad):
        token, bearer = _access(sso_user)
        response = _client(bearer).post(
            self.PASSWORD,
            {"password": "synthetic-password", "reason": bad},
            format="json",
        )
        assert response.status_code == 400
        assert _reload(token).interactive_auth_at is None
        assert not AuditLog.objects.filter(action="step_up.verified").exists()

    def test_the_other_endpoints_close_the_choice_too(self, sso_user):
        token, bearer = _access(sso_user)
        client = _client(bearer)
        assert client.post("/accounts/step-up/passkey/options/", {"reason": "x"}, format="json").status_code == 400
        assert (
            client.post(
                "/accounts/step-up/passkey/",
                {"credential": {"id": "x"}, "session_id": "s", "reason": "x"},
                format="json",
            ).status_code
            == 400
        )
        assert client.post(START, {"provider": "google", "reason": "x"}, format="json").status_code == 400
        assert _reload(token).step_up_started_at is None

    def test_an_sso_step_up_audits_its_reason(self, identity_server, sso_user):
        token, bearer = _access(sso_user)
        state = _state_of(_start(bearer, reason="commands.run"))[1]["state"][0]
        identity_server["issue"](claims={"auth_time": int(time.time())})
        assert _ok(_callback(state)).get("step_up") == ["ok"]
        (entry,) = AuditLog.objects.filter(action="step_up.verified")
        assert entry.metadata["method"] == "sso"
        assert entry.metadata["reason"] == "commands.run"
        assert entry.metadata["sid"] == str(token.pk)
