"""Each OAuth sign-in is bound to the browser that started it.

Google, GitHub and Microsoft sign-ins sent no `state` (only a Marketplace
sign-up did), so a callback carrying anyone's authorization code signed in
whichever browser followed it: an attacker could log a victim into the
attacker's account. The start view now sets a random nonce in a short-lived
HttpOnly SameSite=Lax cookie and sends the same nonce as `state`; the callback
issues the one-time code only when the two match, and refuses otherwise with
the existing error redirect, before the code is exchanged. A Marketplace
sign-up still carries its onboarding token, after the nonce.

Over HTTPS the cookie is named __Host-fai_oauth_state_<provider> (Secure,
Path=/, no Domain), so a sibling subdomain cannot plant a binding; local http
development keeps the plain name, since browsers drop a __Host- cookie that is
not Secure. The callback matches that name exactly, so a cookie whose name only
becomes it once Unicode whitespace is stripped is not a binding.

DB-free: the providers' token and profile endpoints, the account lookup and
session minting are mocked.
"""

from __future__ import annotations

import base64
import secrets
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.http.cookie import parse_cookie
from django.test import RequestFactory, override_settings
from structlog.testing import capture_logs

from accounts.gcp_marketplace_utils import encode_oauth_state
from accounts.models.user import User
from accounts.services.handoff_exchange import KIND_SSO, redeem
from saml2_auth import views
from saml2_auth.tests.oauth_sign_in import (
    OAUTH_STATE_COOKIE_PATH,
    oauth_state_cookie,
    start_sign_in,
)

PROVIDERS = ("google", "github", "microsoft")
MARKETPLACE_PROVIDERS = ("google", "github")
CALLBACKS = {
    "google": (views.Auth0CallbackView, "/saml2_auth/auth/callback/"),
    "github": (views.GithubCallbackView, "/saml2_auth/github/callback/"),
    "microsoft": (views.MicrosoftCallbackView, "/saml2_auth/microsoft/callback/"),
}
SUCCESS_NEXT_URL = "https://app.example.test/dashboard"
SYNTHETIC_SESSION = "synthetic-encrypted-session"
ONBOARDING_TOKEN = uuid.uuid4().hex
CALLBACK_ERROR = "Unable to process OAuth callback"


def _ok(payload):
    response = MagicMock(status_code=200)
    response.json.return_value = payload
    return response


@contextmanager
def _provider(provider):
    account = MagicMock(id=uuid.uuid4(), email="person@example.test", is_active=True)
    auth_token_model = MagicMock()
    auth_token_model.objects.create.return_value = MagicMock(id=uuid.uuid4())
    resolve_sso_user = MagicMock(return_value=(account, SUCCESS_NEXT_URL, "false"))
    user_model = MagicMock()
    user_model.DoesNotExist = User.DoesNotExist
    user_model.objects.get.return_value = account
    if provider == "google":
        tokens = {"id_token": "synthetic-id-token", "access_token": "synthetic"}
        profile = AssertionError("no userinfo call")
    else:
        tokens = {"access_token": "synthetic-provider-access"}
        profile = None
    post = MagicMock(return_value=_ok(tokens))
    get = MagicMock(
        side_effect=profile,
        return_value=_ok(
            {
                "email": account.email,
                "name": "Test Person",
                "userPrincipalName": account.email,
                "displayName": "Test Person",
            }
        ),
    )
    with (
        patch.object(views.requests, "post", post),
        patch.object(views.requests, "get", get),
        patch.object(
            views,
            "_verified_google_id_token",
            return_value={"email": account.email, "name": "Test Person"},
        ),
        patch.object(views, "resolve_sso_user", resolve_sso_user),
        patch.object(views, "User", user_model),
        patch.object(views, "AuthToken", auth_token_model),
        patch.object(
            views, "generate_encrypted_message", return_value=SYNTHETIC_SESSION
        ),
        patch.object(views, "cache"),
        patch.object(views, "get_mixpanel_properties", return_value={}),
        patch.object(views, "track_mixpanel_event"),
    ):
        yield post, resolve_sso_user, auth_token_model


def _callback(provider, *, state=None, cookies=None):
    """The provider sends the browser back with ``state`` and the browser's
    ``cookies`` (name -> value)."""
    view, path = CALLBACKS[provider]
    params = {"code": "synthetic-authorization-code"}
    if state is not None:
        params["state"] = state
    headers = {}
    if cookies:
        headers["HTTP_COOKIE"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    request = RequestFactory().get(path, params, **headers)
    request.session = {}
    with (
        capture_logs() as logs,
        _provider(provider) as (post, resolve_sso_user, auth_token_model),
    ):
        response = view.as_view()(request)
    return {
        "response": response,
        "location": response["Location"],
        "post": post,
        "resolve_sso_user": resolve_sso_user,
        "sessions_minted": auth_token_model.objects.create.call_count,
        "logs": logs,
    }


def _query(location):
    return parse_qs(urlsplit(location).query)


def _reason(location):
    encoded = _query(location).get("reason", [""])[0]
    return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()


def _assert_refused(result, provider, reason):
    assert result["response"].status_code == 302
    assert result["location"].startswith(views.default_error_next_url)
    assert _reason(result["location"]) == CALLBACK_ERROR
    assert "code" not in _query(result["location"])
    # Refused before the authorization code is exchanged or anyone is looked up.
    result["post"].assert_not_called()
    result["resolve_sso_user"].assert_not_called()
    assert result["sessions_minted"] == 0
    refusals = [e for e in result["logs"] if e.get("event") == "oauth_state_refused"]
    assert len(refusals) == 1
    assert refusals[0]["provider"] == provider
    assert refusals[0]["reason"] == reason
    assert refusals[0]["log_level"] == "warning"


def _assert_signed_in(result):
    assert result["response"].status_code == 302
    assert not result["location"].startswith(views.default_error_next_url)
    query = _query(result["location"])
    assert "denied" not in query
    assert query.get("kind") == [KIND_SSO]
    # The code redeems only with the binder cookie the redirect set.
    binders = [
        morsel.value
        for name, morsel in result["response"].cookies.items()
        if name.startswith(("fai_handoff_b_", "__Host-fai_handoff_b_"))
    ]
    assert len(binders) == 1, list(result["response"].cookies)
    redeemed = redeem(query["code"][0], KIND_SSO, binder=binders[0])
    assert redeemed["access"] == SYNTHETIC_SESSION
    assert result["post"].call_count == 1
    assert result["sessions_minted"] == 1


def _assert_binding_cleared(response, provider):
    morsel = response.cookies[oauth_state_cookie(provider)]
    assert morsel.value == ""
    assert morsel["path"] == OAUTH_STATE_COOKIE_PATH
    assert str(morsel["max-age"]) == "0"


# --- the start ----------------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_start_sets_a_short_lived_httponly_lax_binding_cookie(provider):
    started = start_sign_in(provider)
    morsel = started.start_response.cookies[oauth_state_cookie(provider)]

    assert morsel["httponly"] is True
    assert morsel["samesite"] == "Lax"
    assert morsel["path"] == OAUTH_STATE_COOKIE_PATH
    assert 0 < int(morsel["max-age"]) <= 600
    assert started.start_response["Cache-Control"] == "no-store"
    # The state the provider hands back is the nonce the browser holds.
    assert started.state == started.cookie_value
    assert len(started.cookie_value) >= 32


@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_start_gets_a_fresh_nonce(provider):
    assert start_sign_in(provider).state != start_sign_in(provider).state


# --- the __Host- prefix ---------------------------------------------------------


def _host_cookie(provider):
    return f"__Host-fai_oauth_state_{provider}"


def _plain_cookie(provider):
    return f"fai_oauth_state_{provider}"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_the_binding_cookie_is_host_prefixed_secure_and_host_only(
    provider,
):
    with override_settings(ENV_TYPE="production"):
        started = start_sign_in(provider)
    cookies = started.start_response.cookies

    assert started.cookie_name == _host_cookie(provider)
    assert _plain_cookie(provider) not in cookies
    morsel = cookies[_host_cookie(provider)]
    assert morsel["secure"] is True
    assert morsel["path"] == "/"
    assert morsel["domain"] == ""
    assert morsel["httponly"] is True
    assert morsel["samesite"] == "Lax"
    assert started.state == morsel.value


@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_the_callback_reads_and_spends_the_host_prefixed_binding(
    provider,
):
    with override_settings(ENV_TYPE="production"):
        started = start_sign_in(provider)
        result = _callback(
            provider,
            state=started.state,
            cookies={_host_cookie(provider): started.cookie_value},
        )

    _assert_signed_in(result)
    morsel = result["response"].cookies[_host_cookie(provider)]
    assert morsel.value == ""
    assert morsel["path"] == "/"
    assert morsel["domain"] == ""
    # A browser ignores a __Host- cookie (even a deletion) that is not Secure.
    assert morsel["secure"] is True
    assert str(morsel["max-age"]) == "0"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_a_binding_without_the_host_prefix_is_refused(provider):
    with override_settings(ENV_TYPE="production"):
        started = start_sign_in(provider)
        # A sibling subdomain can set the plain name for the parent domain; the
        # callback must not take it as this browser's binding.
        result = _callback(
            provider,
            state=started.state,
            cookies={_plain_cookie(provider): started.cookie_value},
        )

    _assert_refused(result, provider, "binding_missing")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_local_http_keeps_the_plain_name_without_secure(provider):
    with override_settings(ENV_TYPE="local"):
        started = start_sign_in(provider)
        result = _callback(
            provider,
            state=started.state,
            cookies={_plain_cookie(provider): started.cookie_value},
        )

    assert started.cookie_name == _plain_cookie(provider)
    assert _host_cookie(provider) not in started.start_response.cookies
    morsel = started.start_response.cookies[_plain_cookie(provider)]
    assert not morsel["secure"]
    assert morsel["path"] == "/"
    _assert_signed_in(result)
    cleared = result["response"].cookies[_plain_cookie(provider)]
    assert cleared.value == ""
    assert cleared["path"] == "/"
    assert str(cleared["max-age"]) == "0"


# Unicode whitespace a browser keeps in a cookie name but str.strip() removes.
_DISGUISES = ("\u2000", "\u00a0", "\u3000", "\u2028", "\u0085")


def _on_the_wire(name):
    """A cookie name as a WSGI server hands it over: UTF-8 bytes read as latin-1."""
    return name.encode().decode("latin-1")


@pytest.mark.parametrize("disguise", _DISGUISES)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_a_whitespace_disguised_host_binding_is_refused(provider, disguise):
    with override_settings(ENV_TYPE="production"):
        started = start_sign_in(provider)
        # A sibling subdomain can set "<U+2000>__Host-..." for the parent domain:
        # the browser does not treat it as __Host-, str.strip() would.
        result = _callback(
            provider,
            state=started.state,
            cookies={
                _on_the_wire(disguise + _host_cookie(provider)): started.cookie_value
            },
        )

    _assert_refused(result, provider, "binding_missing")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_a_disguised_binding_cannot_override_the_real_one(provider):
    with override_settings(ENV_TYPE="production"):
        victim = start_sign_in(provider)
        attacker = start_sign_in(provider)
        result = _callback(
            provider,
            state=attacker.state,
            cookies={
                _host_cookie(provider): victim.cookie_value,
                _on_the_wire("\u2000" + _host_cookie(provider)): attacker.cookie_value,
            },
        )

    _assert_refused(result, provider, "state_mismatch")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_https_a_disguised_cookie_does_not_lock_out_the_real_binding(provider):
    with override_settings(ENV_TYPE="production"):
        started = start_sign_in(provider)
        planted = start_sign_in(provider)
        result = _callback(
            provider,
            state=started.state,
            cookies={
                _host_cookie(provider): started.cookie_value,
                _on_the_wire("\u2000" + _host_cookie(provider)): planted.cookie_value,
            },
        )

    _assert_signed_in(result)


@pytest.mark.parametrize("disguise", ("\x85", "\xa0"))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_over_asgi_a_single_byte_disguised_host_binding_is_refused(provider, disguise):
    # An ASGI server hands the header over as latin-1 text, so a raw 0x85 or
    # 0xA0 byte reaches the parser as a character str.strip() removes.
    nonce = "n" * 43
    header = f"{disguise}{_host_cookie(provider)}={nonce}"
    request = SimpleNamespace(
        validated_query_data={"state": nonce},
        META={"HTTP_COOKIE": header},
        COOKIES=parse_cookie(header),
    )
    with override_settings(ENV_TYPE="production"):
        assert views._oauth_state_refusal(request, provider) == "binding_missing"


# --- refusals -----------------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_callback_without_state_is_refused(provider):
    result = _callback(provider)

    _assert_refused(result, provider, "state_missing")
    _assert_binding_cleared(result["response"], provider)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_callback_with_state_but_no_binding_cookie_is_refused(provider):
    result = _callback(provider, state=start_sign_in(provider).state)

    _assert_refused(result, provider, "binding_missing")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_callback_with_a_state_from_another_browser_is_refused(provider):
    mine = start_sign_in(provider)
    theirs = start_sign_in(provider)

    result = _callback(
        provider, state=theirs.state, cookies={mine.cookie_name: mine.cookie_value}
    )

    _assert_refused(result, provider, "state_mismatch")
    _assert_binding_cleared(result["response"], provider)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_callback_with_a_wrong_state_is_refused(provider):
    started = start_sign_in(provider)

    result = _callback(
        provider,
        state=secrets.token_urlsafe(32),
        cookies={started.cookie_name: started.cookie_value},
    )

    _assert_refused(result, provider, "state_mismatch")


def test_a_binding_set_for_another_provider_does_not_count():
    github = start_sign_in("github")

    result = _callback(
        "google",
        state=github.state,
        cookies={github.cookie_name: github.cookie_value},
    )

    _assert_refused(result, "google", "binding_missing")


# --- the starting browser -----------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_starting_browser_signs_in_and_the_binding_is_spent(provider):
    started = start_sign_in(provider)

    result = _callback(
        provider,
        state=started.state,
        cookies={started.cookie_name: started.cookie_value},
    )

    _assert_signed_in(result)
    _assert_binding_cleared(result["response"], provider)
    # The browser now holds the cleared cookie: the same state cannot be replayed.
    replay = _callback(
        provider,
        state=started.state,
        cookies={
            started.cookie_name: result["response"].cookies[started.cookie_name].value
        },
    )
    _assert_refused(replay, provider, "binding_missing")


# --- Marketplace onboarding ---------------------------------------------------


@pytest.mark.parametrize("provider", MARKETPLACE_PROVIDERS)
def test_marketplace_start_still_carries_the_onboarding_token(provider):
    started = start_sign_in(provider, onboarding_token=ONBOARDING_TOKEN)

    nonce, _, onboarding = started.state.partition(".")
    assert nonce == started.cookie_value
    assert onboarding == encode_oauth_state(ONBOARDING_TOKEN)

    result = _callback(
        provider,
        state=started.state,
        cookies={started.cookie_name: started.cookie_value},
    )

    _assert_signed_in(result)
    assert result["resolve_sso_user"].call_args.args[2] == ONBOARDING_TOKEN


@pytest.mark.parametrize("provider", MARKETPLACE_PROVIDERS)
def test_plain_sign_in_passes_no_onboarding_token(provider):
    started = start_sign_in(provider)

    result = _callback(
        provider,
        state=started.state,
        cookies={started.cookie_name: started.cookie_value},
    )

    _assert_signed_in(result)
    assert result["resolve_sso_user"].call_args.args[2] is None


@pytest.mark.parametrize("provider", MARKETPLACE_PROVIDERS)
def test_a_bare_onboarding_state_without_the_binding_is_refused(provider):
    result = _callback(provider, state=encode_oauth_state(ONBOARDING_TOKEN))

    _assert_refused(result, provider, "state_missing")


@pytest.mark.parametrize("provider", MARKETPLACE_PROVIDERS)
def test_an_onboarding_state_from_another_browser_is_refused(provider):
    mine = start_sign_in(provider)
    theirs = start_sign_in(provider, onboarding_token=ONBOARDING_TOKEN)

    result = _callback(
        provider, state=theirs.state, cookies={mine.cookie_name: mine.cookie_value}
    )

    _assert_refused(result, provider, "state_mismatch")


def test_microsoft_marketplace_start_is_still_refused():
    response = views.Auth0LoginView.as_view()(
        RequestFactory().get(
            "/saml2_auth/login/",
            {"provider": "microsoft", "onboarding_token": ONBOARDING_TOKEN},
        )
    )

    assert response.status_code == 400
    assert oauth_state_cookie("microsoft") not in response.cookies


# --- step-up keeps its own binding ---------------------------------------------


def test_a_step_up_state_is_left_to_the_step_up_binding():
    with patch.object(views, "complete_sso_step_up", return_value=False) as complete:
        result = _callback("google", state="stepup.synthetic-nonce")

    complete.assert_called_once()
    assert result["location"].endswith("step_up=failed")
    assert result["sessions_minted"] == 0
    assert not [e for e in result["logs"] if e.get("event") == "oauth_state_refused"]
