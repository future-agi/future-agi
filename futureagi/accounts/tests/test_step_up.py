"""Step-up re-authentication: password, passkey and SSO, the status window,
the failure rate limit and the typed refusals."""

import json
import re
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone

from accounts.authentication import decrypt_message
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.auth_token import (
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    AuthToken,
)
from accounts.models.sso_step_up_state import SsoStepUpState
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.omega_session import AUDIENCE, HostAssertionSigner
from accounts.services import step_up
from accounts.tests.omega_test_support import (
    browser_token,
    claims_of,
    ephemeral_signer,
    install_rollout,
)
from accounts.tests.test_webauthn_input import DEEPLY_NESTED_JSON, credential_envelope
from accounts.views.step_up import (
    StepUpPasskeyOptionsView,
    StepUpPasskeyVerifyView,
    StepUpPasswordView,
)
from accounts.webauthn_input import INVALID_CREDENTIAL_MESSAGE
from tfc.licensing.types import DenialReason
from tfc.tests.sign_in import sign_in

PASSWORD = "testpassword123"
SSO_SETTINGS = {
    "AUTH0_CLIENT_ID": "client-id",
    "AUTH0_CLIENT_SECRET": "client-secret",
    "AUTH0_DOMAIN": "accounts.example.test",
    "STEP_UP_SSO_CALLBACK_URL": "https://api.example.test/accounts/step-up/sso/callback/",
    "FRONTEND_BASE_URL": "https://app.example.test",
}


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def client(user, workspace):
    return sign_in(user, workspace=workspace)


def _sid(client):
    bearer = client._credentials["HTTP_AUTHORIZATION"].split(" ", 1)[1]
    return decrypt_message(bearer)["id"]


def _stamp_of(client):
    return AuthToken.no_workspace_objects.get(pk=_sid(client)).interactive_auth_at


def _passkey(user):
    return WebAuthnCredential.objects.create(
        user=user,
        name="Key",
        credential_id="c3RlcC11cC1jcmVkZW50aWFs",
        public_key="c3RlcC11cC1wdWJsaWMta2V5",
        sign_count=0,
    )


# --------------------------------------------------------------------------- #
# Password
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_password_step_up_stamps_the_session(client):
    before = timezone.now()
    response = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert response.status_code == 200, response.content
    stamped = _stamp_of(client)
    assert stamped is not None and stamped >= before
    until = response.json()["stepped_up_until"]
    assert until == (stamped + timedelta(seconds=600)).isoformat()
    assert response["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_wrong_password_is_refused_and_not_stamped(client):
    response = client.post(
        "/accounts/step-up/password/", {"password": "wrong"}, format="json"
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_empty_password_is_refused(client):
    response = client.post(
        "/accounts/step-up/password/", {"password": ""}, format="json"
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"


@pytest.mark.django_db
def test_sso_only_user_is_refused_for_password(client, user):
    user.set_unusable_password()
    user.save(update_fields=["password"])
    response = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_unavailable"
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_only_the_requesting_session_is_stamped(client, user, workspace):
    other = sign_in(user, workspace=workspace)
    response = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert response.status_code == 200
    assert _stamp_of(other) is None


@pytest.mark.django_db
def test_force_authenticated_call_has_no_session(user, workspace):
    from rest_framework.test import APIClient

    api = APIClient()
    api.force_authenticate(user=user)
    response = api.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert response.status_code in (401, 403)
    assert not AuthToken.no_workspace_objects.filter(
        user=user, interactive_auth_at__isnull=False
    ).exists()


# --------------------------------------------------------------------------- #
# Rate limit
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_five_failures_lock_out_even_the_right_password(client):
    for _ in range(5):
        response = client.post(
            "/accounts/step-up/password/", {"password": "wrong"}, format="json"
        )
        assert response.json()["error_code"] == "step_up_invalid"
    response = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_rate_limited"
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_failures_below_the_limit_are_cleared_by_success(client, user):
    for _ in range(4):
        client.post("/accounts/step-up/password/", {"password": "x"}, format="json")
    ok = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert ok.status_code == 200
    assert cache.get(f"step_up_failures:{user.pk}") is None


# --------------------------------------------------------------------------- #
# Passkey
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_passkey_step_up_with_verified_assertion(client, user):
    _passkey(user)
    options = client.post("/accounts/step-up/passkey/options/", {}, format="json")
    assert options.status_code == 200, options.content
    # Step-up must make the authenticator verify the person, not just a touch.
    assert options.json()["userVerification"] == "required"
    session_id = options.json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication", return_value=(user, None)
    ) as verify:
        response = client.post(
            "/accounts/step-up/passkey/verify/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    assert verify.call_args.kwargs["user"] == user
    assert verify.call_args.kwargs["require_user_verification"] is True
    assert _stamp_of(client) is not None
    # The challenge is single use.
    assert cache.get(f"webauthn_auth_challenge:{session_id}") is None


@pytest.mark.django_db
def test_passkey_step_up_refused_when_assertion_fails(client, user):
    _passkey(user)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication",
        side_effect=ValueError("bad signature"),
    ):
        response = client.post(
            "/accounts/step-up/passkey/verify/",
            {"credential": credential_envelope(), "session_id": session_id},
            format="json",
        )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_passkey_challenge_of_another_user_is_refused(client, user):
    _passkey(user)
    session_id = str(uuid.uuid4())
    cache.set(
        f"webauthn_auth_challenge:{session_id}",
        json.dumps({"challenge": "Y2hhbGxlbmdl", "user_id": str(uuid.uuid4())}),
        60,
    )
    with patch("accounts.views.step_up.verify_authentication") as verify:
        response = client.post(
            "/accounts/step-up/passkey/verify/",
            {"credential": credential_envelope(), "session_id": session_id},
            format="json",
        )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"
    verify.assert_not_called()


@pytest.mark.django_db
def test_user_without_passkey_gets_unavailable(client):
    response = client.post("/accounts/step-up/passkey/options/", {}, format="json")
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_unavailable"
    response = client.post(
        "/accounts/step-up/passkey/verify/",
        {"credential": credential_envelope(), "session_id": "s"},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_unavailable"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path", ["/accounts/step-up/passkey/", "/accounts/step-up/passkey/verify/"]
)
@pytest.mark.parametrize(
    "credential",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param(1, id="number"),
        pytest.param("text", id="not-json"),
        pytest.param("[]", id="json-string-list"),
        pytest.param({}, id="empty"),
        pytest.param({"id": "dGVzdA"}, id="id-only"),
        pytest.param({**credential_envelope(), "rawId": "%%%"}, id="bad-base64url"),
        pytest.param({**credential_envelope(), "response": []}, id="bad-response"),
        pytest.param(DEEPLY_NESTED_JSON, id="oversized-nested"),
    ],
)
def test_malformed_passkey_credential_keeps_challenge_and_attempts(
    client, user, path, credential
):
    _passkey(user)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    challenge_key = f"webauthn_auth_challenge:{session_id}"
    challenge = cache.get(challenge_key)
    assert challenge is not None

    with patch("accounts.views.step_up.verify_authentication") as verify:
        response = client.post(
            path, {"credential": credential, "session_id": session_id}, format="json"
        )

    assert response.status_code == 400
    assert response.json()["details"] == {"credential": [INVALID_CREDENTIAL_MESSAGE]}
    verify.assert_not_called()
    assert cache.get(challenge_key) == challenge
    assert cache.get(f"step_up_failures:{user.pk}") is None
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_passkey_step_up_accepts_a_json_string_credential(client, user):
    _passkey(user)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication", return_value=(user, None)
    ) as verify:
        response = client.post(
            "/accounts/step-up/passkey/verify/",
            {
                "credential": json.dumps(credential_envelope()),
                "session_id": session_id,
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    assert verify.call_args.args[0] == credential_envelope()
    assert _stamp_of(client) is not None


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_status_before_inside_and_after_the_window(client, user):
    response = client.get("/accounts/step-up/status/")
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["stepped_up"] is False and body["stepped_up_until"] is None
    assert body["window_seconds"] == 600
    assert body["methods"] == {"password": True, "passkey": False, "sso": False}

    client.post("/accounts/step-up/password/", {"password": PASSWORD}, format="json")
    assert client.get("/accounts/step-up/status/").json()["stepped_up"] is True

    AuthToken.no_workspace_objects.filter(pk=_sid(client)).update(
        interactive_auth_at=timezone.now() - timedelta(seconds=601)
    )
    body = client.get("/accounts/step-up/status/").json()
    assert body["stepped_up"] is False
    assert body["stepped_up_until"] is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("origin", "provider"),
    [
        (OAUTH_GOOGLE_ORIGIN, "google"),
        (OAUTH_GITHUB_ORIGIN, "github"),
        (OAUTH_MICROSOFT_ORIGIN, "microsoft"),
        (None, None),
    ],
)
def test_status_names_the_social_provider_of_the_session(client, origin, provider):
    AuthToken.no_workspace_objects.filter(pk=_sid(client)).update(auth_origin=origin)
    body = client.get("/accounts/step-up/status/").json()
    assert body["sign_in_provider"] == provider
    # A social sign-in is no step-up.
    assert body["stepped_up"] is False


@pytest.mark.django_db
def test_status_names_no_provider_for_an_organization_bound_session(client, user):
    AuthToken.no_workspace_objects.filter(pk=_sid(client)).update(
        auth_origin=OAUTH_GOOGLE_ORIGIN, scoped_organization=user.organization
    )
    body = client.get("/accounts/step-up/status/").json()
    assert body["sign_in_provider"] is None


@pytest.mark.django_db
@override_settings(STEP_UP_WINDOW_SECONDS=30)
def test_window_follows_the_setting(client):
    client.post("/accounts/step-up/password/", {"password": PASSWORD}, format="json")
    AuthToken.no_workspace_objects.filter(pk=_sid(client)).update(
        interactive_auth_at=timezone.now() - timedelta(seconds=31)
    )
    body = client.get("/accounts/step-up/status/").json()
    assert body["window_seconds"] == 30
    assert body["stepped_up"] is False


# --------------------------------------------------------------------------- #
# SSO
# --------------------------------------------------------------------------- #


def _start(client, payload=None):
    response = client.post(
        "/accounts/step-up/sso/start/",
        {} if payload is None else payload,
        format="json",
    )
    assert response.status_code == 200, response.content
    url = response.json()["url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    binding = response.cookies[step_up.SSO_BINDING_COOKIE].value
    return url, state, binding


def _claims(user, **extra):
    claims = {"email": user.email, "auth_time": int(timezone.now().timestamp()) + 1}
    claims.update(extra)
    return claims


def _callback(user_client_cookie, state, code="code"):
    from rest_framework.test import APIClient

    browser = APIClient()
    if user_client_cookie is not None:
        browser.cookies[step_up.SSO_BINDING_COOKIE] = user_client_cookie
    return browser.get(
        "/accounts/step-up/sso/callback/", {"state": state, "code": code}
    )


@pytest.mark.django_db
def test_sso_unavailable_when_not_configured(client):
    with override_settings(AUTH0_CLIENT_ID="", AUTH0_CLIENT_SECRET=""):
        response = client.post("/accounts/step-up/sso/start/", {}, format="json")
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_unavailable"


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_start_returns_idp_url_with_one_time_state(client, user):
    url, state, binding = _start(client)
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://accounts.example.test/auth?")
    assert query["max_age"] == ["0"] and "prompt" not in query
    assert query["redirect_uri"] == [SSO_SETTINGS["STEP_UP_SSO_CALLBACK_URL"]]
    row = SsoStepUpState.objects.get(pk=state)
    assert str(row.sid) == _sid(client)
    assert row.binding_hash == step_up.binding_hash(binding)
    assert row.binding_hash != binding
    # No bearer or session id in the URL.
    bearer = client._credentials["HTTP_AUTHORIZATION"].split(" ", 1)[1]
    assert bearer not in url and _sid(client) not in url


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_callback_stamps_once_and_redirects_without_token(client, user):
    _, state, binding = _start(client)
    with patch("accounts.views.step_up._exchange_code", return_value=_claims(user)):
        first = _callback(binding, state)
        second = _callback(binding, state)
    assert first.status_code == 302
    assert first["Location"] == (
        "https://app.example.test/dashboard/step-up/complete?status=verified"
    )
    assert _stamp_of(client) is not None
    # Single use: the replay is refused.
    assert second.status_code == 302
    assert "status=failed" in second["Location"]
    assert "code=step_up_invalid" in second["Location"]
    assert not SsoStepUpState.objects.filter(pk=state).exists()
    bearer = client._credentials["HTTP_AUTHORIZATION"].split(" ", 1)[1]
    for response in (first, second):
        location = response["Location"]
        assert bearer not in location and state not in location
        assert _sid(client) not in location
        assert set(parse_qs(urlsplit(location).query)) <= {"status", "code"}


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_state_expires(client, user):
    _, state, binding = _start(client)
    SsoStepUpState.objects.filter(pk=state).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with patch(
        "accounts.views.step_up._exchange_code", return_value=_claims(user)
    ) as exchange:
        response = _callback(binding, state)
    assert "status=failed" in response["Location"]
    exchange.assert_not_called()
    assert _stamp_of(client) is None
    assert not SsoStepUpState.objects.filter(pk=state).exists()


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_state_lives_ten_minutes(client):
    _, state, _ = _start(client)
    row = SsoStepUpState.objects.get(pk=state)
    assert row.expires_at - row.started_at == timedelta(seconds=600)


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_callback_in_another_browser_is_refused_and_spends_state(client, user):
    _, state, binding = _start(client)
    with patch("accounts.views.step_up._exchange_code", return_value=_claims(user)):
        stolen = _callback(None, state)
        real = _callback(binding, state)
    assert "status=failed" in stolen["Location"]
    assert "status=failed" in real["Location"]
    assert _stamp_of(client) is None


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_callback_refuses_stale_auth_time_and_other_identity(client, user):
    _, state, binding = _start(client)
    stale = _claims(user, auth_time=int(timezone.now().timestamp()) - 3600)
    with patch("accounts.views.step_up._exchange_code", return_value=stale):
        assert "status=failed" in _callback(binding, state)["Location"]
    _, state, binding = _start(client)
    with patch(
        "accounts.views.step_up._exchange_code",
        return_value=_claims(user, email="someone-else@example.test"),
    ):
        assert "status=failed" in _callback(binding, state)["Location"]
    assert _stamp_of(client) is None


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_callback_with_unknown_state_is_refused(client):
    response = _callback("whatever", "not-a-state")
    assert response.status_code == 302
    assert "status=failed" in response["Location"]


# --------------------------------------------------------------------------- #
# Licensing admission codes
# --------------------------------------------------------------------------- #


def test_licensing_admission_codes():
    assert DenialReason.PRODUCT_NOT_ADMITTED.value == "PRODUCT_NOT_ADMITTED"
    assert DenialReason.PRODUCT_PAUSED.value == "PRODUCT_PAUSED"
    assert DenialReason("PRODUCT_PAUSED") is DenialReason.PRODUCT_PAUSED


@pytest.mark.django_db
def test_attempts_are_counted_before_the_password_is_checked(client, user):
    # Five attempts already in flight hold the window: the sixth is refused
    # without its password ever being checked.
    for _ in range(5):
        step_up.reserve_attempt(user.pk)
    with patch.object(type(user), "check_password") as check:
        response = client.post(
            "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
        )
    assert response.json()["error_code"] == "step_up_rate_limited"
    check.assert_not_called()


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_key_fetch_failure_redirects_instead_of_500(client, user):
    import requests

    _, state, binding = _start(client)

    class _Token:
        status_code = 200

        @staticmethod
        def json():
            return {"id_token": "a.b.c", "access_token": "x"}

    with (
        patch("accounts.views.step_up.requests.post", return_value=_Token()),
        patch(
            "saml2_auth.google_oauth.verify_google_id_token",
            side_effect=requests.Timeout("jwks"),
        ),
    ):
        response = _callback(binding, state)
    assert response.status_code == 302
    assert "status=failed" in response["Location"]


@pytest.mark.django_db
@override_settings(
    **{
        **SSO_SETTINGS,
        "STEP_UP_SSO_CALLBACK_URL": "https://x.test/api/accounts/step-up/sso/callback/",
    }
)
def test_binding_cookie_path_follows_the_public_callback_url(client):
    response = client.post("/accounts/step-up/sso/start/", {}, format="json")
    cookie = response.cookies[step_up.SSO_BINDING_COOKIE]
    assert cookie["path"] == "/api/accounts/step-up/sso/callback/"
    assert cookie["httponly"]


def test_callback_query_is_left_out_of_request_logs():
    from django.test import RequestFactory

    from tfc.logging.middleware import CallbackRequestMiddleware

    request = RequestFactory().get(
        "/accounts/step-up/sso/callback/", {"state": "s3cr3t", "code": "c0de"}
    )
    line = CallbackRequestMiddleware.format_request(request)
    assert "s3cr3t" not in line and "c0de" not in line


def test_embed_reauth_stepup_paths_match_served_urls():
    """Embed STEPUP_* constants in reauth-stepup.js resolve to active Django views."""
    embed_path = (
        Path(__file__).resolve().parents[3]
        / "frontend/src/sections/omega/embed/reauth-stepup.js"
    )
    if not embed_path.is_file():
        pytest.skip("the frontend sources are not part of this checkout")
    embed_js = embed_path.read_text(encoding="utf-8")
    constants = dict(
        re.findall(
            r'export\s+const\s+(STEPUP_[A-Z_]+)\s*=\s*(?:(?:apiPath|uncontractedApiPath)\(\s*)?"([^"]+)"',
            embed_js,
        )
    )
    assert set(constants) >= {
        "STEPUP_PASSWORD_PATH",
        "STEPUP_PASSKEY_OPTIONS_PATH",
        "STEPUP_PASSKEY_PATH",
    }
    expected_views = {
        "STEPUP_PASSWORD_PATH": StepUpPasswordView,
        "STEPUP_PASSKEY_OPTIONS_PATH": StepUpPasskeyOptionsView,
        "STEPUP_PASSKEY_PATH": StepUpPasskeyVerifyView,
    }
    for name, expected_cls in expected_views.items():
        match = resolve(constants[name])
        assert match.func.view_class is expected_cls


@pytest.mark.django_db
def test_passkey_step_up_embed_path_accepts_verified_assertion(client, user):
    """POST /accounts/step-up/passkey/ (used by embed reauth) verifies and stamps step-up."""
    _passkey(user)
    options = client.post("/accounts/step-up/passkey/options/", {}, format="json")
    assert options.status_code == 200, options.content
    session_id = options.json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication", return_value=(user, None)
    ) as verify:
        response = client.post(
            "/accounts/step-up/passkey/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    assert verify.call_args.kwargs["user"] == user
    assert verify.call_args.kwargs["require_user_verification"] is True
    assert _stamp_of(client) is not None
    assert cache.get(f"webauthn_auth_challenge:{session_id}") is None


@pytest.mark.django_db
def test_passkey_challenge_of_another_session_is_refused(client, user, workspace):
    _passkey(user)
    other = sign_in(user, workspace=workspace)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    with patch("accounts.views.step_up.verify_authentication") as verify:
        response = other.post(
            "/accounts/step-up/passkey/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"
    verify.assert_not_called()
    assert _stamp_of(other) is None


@pytest.mark.django_db
def test_passkey_challenge_verify_requires_delete_to_consume(client, user):
    _passkey(user)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    with (
        patch("accounts.views.step_up.cache.delete", return_value=False),
        patch(
            "accounts.views.step_up.verify_authentication", return_value=(user, None)
        ) as verify,
    ):
        response = client.post(
            "/accounts/step-up/passkey/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    assert response.status_code == 400
    assert response.json()["error_code"] == "step_up_invalid"
    verify.assert_not_called()
    assert _stamp_of(client) is None


def test_step_up_passkey_embed_url_name_allowed_without_workspace():
    from accounts.no_workspace_access import (
        NO_WORKSPACE_ALLOWED_URL_NAMES,
        NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES,
    )

    assert resolve("/accounts/step-up/passkey/").view_name == "step_up_passkey"
    assert "step_up_passkey" in NO_WORKSPACE_ALLOWED_URL_NAMES
    assert "step_up_passkey" in NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES


# --------------------------------------------------------------------------- #
# IdP amr passthrough and audit reason
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_sso_callback_stores_valid_idp_amr(client, user):
    _, state, binding = _start(client)
    with patch(
        "accounts.views.step_up._exchange_code",
        return_value=_claims(user, amr=["pwd", "mfa"]),
    ):
        response = _callback(binding, state)
    assert response.status_code == 302
    assert "status=verified" in response["Location"]
    token = AuthToken.no_workspace_objects.get(pk=_sid(client))
    assert token.interactive_auth_at is not None
    assert token.interactive_amr == ["pwd", "mfa"]


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
@pytest.mark.parametrize(
    "amr",
    [None, [], "pwd", ["bad space"], ["a"] * 9, [123]],
)
def test_sso_callback_ignores_absent_or_invalid_idp_amr(client, user, amr):
    _, state, binding = _start(client)
    claims = _claims(user) if amr is None else _claims(user, amr=amr)
    with patch("accounts.views.step_up._exchange_code", return_value=claims):
        response = _callback(binding, state)
    assert response.status_code == 302
    assert "status=verified" in response["Location"]
    token = AuthToken.no_workspace_objects.get(pk=_sid(client))
    assert token.interactive_auth_at is not None
    assert token.interactive_amr is None


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_non_sso_step_up_clears_previous_sso_amr(client, user):
    _, state, binding = _start(client)
    with patch(
        "accounts.views.step_up._exchange_code",
        return_value=_claims(user, amr=["pwd", "mfa"]),
    ):
        assert "status=verified" in _callback(binding, state)["Location"]
    assert AuthToken.no_workspace_objects.get(pk=_sid(client)).interactive_amr == [
        "pwd",
        "mfa",
    ]

    pw = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert pw.status_code == 200
    assert AuthToken.no_workspace_objects.get(pk=_sid(client)).interactive_amr is None

    # Re-stamp via SSO, then clear via passkey.
    _, state, binding = _start(client)
    with patch(
        "accounts.views.step_up._exchange_code",
        return_value=_claims(user, amr=["hwk"]),
    ):
        assert "status=verified" in _callback(binding, state)["Location"]
    assert AuthToken.no_workspace_objects.get(pk=_sid(client)).interactive_amr == [
        "hwk"
    ]

    _passkey(user)
    session_id = client.post(
        "/accounts/step-up/passkey/options/", {}, format="json"
    ).json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication", return_value=(user, None)
    ):
        pk_resp = client.post(
            "/accounts/step-up/passkey/verify/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
            },
            format="json",
        )
    assert pk_resp.status_code == 200
    assert AuthToken.no_workspace_objects.get(pk=_sid(client)).interactive_amr is None


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_known_reason_is_accepted_and_audited_across_methods(client, user):
    sid = _sid(client)

    pw = client.post(
        "/accounts/step-up/password/",
        {"password": PASSWORD, "reason": "commands.run"},
        format="json",
    )
    assert pw.status_code == 200, pw.content
    entry = AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).latest(
        "created_at"
    )
    assert entry.actor_id == user.pk
    assert entry.organization_id == user.organization_id
    assert entry.metadata == {
        "method": "password",
        "reason": "commands.run",
        "sid": sid,
    }

    _passkey(user)
    options = client.post(
        "/accounts/step-up/passkey/options/",
        {"reason": "commands.run"},
        format="json",
    )
    assert options.status_code == 200, options.content
    session_id = options.json()["session_id"]
    with patch(
        "accounts.views.step_up.verify_authentication", return_value=(user, None)
    ):
        pk_resp = client.post(
            "/accounts/step-up/passkey/verify/",
            {
                "credential": credential_envelope(),
                "session_id": session_id,
                "reason": "commands.run",
            },
            format="json",
        )
    assert pk_resp.status_code == 200, pk_resp.content
    entry = AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).latest(
        "created_at"
    )
    assert entry.metadata == {
        "method": "passkey",
        "reason": "commands.run",
        "sid": sid,
    }

    _, state, binding = _start(client, {"reason": "commands.run"})
    assert SsoStepUpState.objects.get(pk=state).reason == "commands.run"
    with patch("accounts.views.step_up._exchange_code", return_value=_claims(user)):
        sso_resp = _callback(binding, state)
    assert sso_resp.status_code == 302
    assert "status=verified" in sso_resp["Location"]
    entry = AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).latest(
        "created_at"
    )
    assert entry.metadata == {
        "method": "sso",
        "reason": "commands.run",
        "sid": sid,
    }


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_omitted_reason_is_audited_as_none(client, user):
    pw = client.post(
        "/accounts/step-up/password/", {"password": PASSWORD}, format="json"
    )
    assert pw.status_code == 200
    entry = AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).latest(
        "created_at"
    )
    assert entry.metadata["method"] == "password"
    assert entry.metadata["reason"] is None

    _, state, binding = _start(client)
    assert SsoStepUpState.objects.get(pk=state).reason is None
    with patch("accounts.views.step_up._exchange_code", return_value=_claims(user)):
        assert "status=verified" in _callback(binding, state)["Location"]
    entry = AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).latest(
        "created_at"
    )
    assert entry.metadata["method"] == "sso"
    assert entry.metadata["reason"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["rm -rf", "", "Commands.Run", 7, ["commands.run"]])
def test_unknown_reason_is_refused_with_400_and_stamps_nothing(client, bad):
    response = client.post(
        "/accounts/step-up/password/",
        {"password": PASSWORD, "reason": bad},
        format="json",
    )
    assert response.status_code == 400
    assert _stamp_of(client) is None
    assert not AuditLog.objects.filter(action=AuditAction.STEP_UP_VERIFIED).exists()


@pytest.mark.django_db
@override_settings(**SSO_SETTINGS)
def test_other_step_up_endpoints_refuse_unknown_reason(client, user):
    _passkey(user)
    assert (
        client.post(
            "/accounts/step-up/passkey/options/", {"reason": "x"}, format="json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/accounts/step-up/passkey/",
            {"credential": credential_envelope(), "session_id": "s", "reason": "x"},
            format="json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/accounts/step-up/passkey/verify/",
            {"credential": credential_envelope(), "session_id": "s", "reason": "x"},
            format="json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/accounts/step-up/sso/start/", {"reason": "x"}, format="json"
        ).status_code
        == 400
    )
    assert not SsoStepUpState.objects.exists()
    assert _stamp_of(client) is None


@pytest.mark.django_db
def test_omega_session_exchange_passes_through_interactive_amr(
    user, workspace, monkeypatch
):
    from rest_framework.test import APIClient

    install_rollout(monkeypatch)
    signer = ephemeral_signer()
    api = APIClient()

    with_amr_bearer, _ = browser_token(user, interactive_amr=["pwd", "mfa"])
    without_amr_bearer, row = browser_token(user)

    with patch.object(HostAssertionSigner, "from_environment", return_value=signer):
        resp_with = api.post(
            "/accounts/omega/session-exchange/",
            {"audience": AUDIENCE},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {with_amr_bearer}",
            HTTP_X_ORGANIZATION_ID=str(user.organization.pk),
            HTTP_X_WORKSPACE_ID=str(workspace.pk),
        )
        assert resp_with.status_code == 200, resp_with.content
        claims_with = claims_of(resp_with.json()["accessToken"])
        assert claims_with["amr"] == ["pwd", "mfa"]
        assert "auth_time" in claims_with

        resp_without = api.post(
            "/accounts/omega/session-exchange/",
            {"audience": AUDIENCE},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {without_amr_bearer}",
            HTTP_X_ORGANIZATION_ID=str(user.organization.pk),
            HTTP_X_WORKSPACE_ID=str(workspace.pk),
        )
        assert resp_without.status_code == 200, resp_without.content
        claims_without = claims_of(resp_without.json()["accessToken"])
        assert "amr" not in claims_without
        assert "auth_time" in claims_without

    with pytest.raises(ValueError):
        signer.issue(
            subject=str(user.pk),
            organization_id=str(user.organization.pk),
            workspace_id=str(workspace.pk),
            role="owner",
            audience=AUDIENCE,
            auth_method="api_key",
            credential_id=str(row.pk),
            amr=["pwd"],
        )
