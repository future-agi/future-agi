"""End-to-end tests for SAML CompleteView and scoped issue_token behavior."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.middleware.refresh_cookie import REFRESH_COOKIE_NAME
from accounts.models.auth_token import AuthToken, AuthTokenOrigin
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.services.handoff_exchange import binder_cookie_name
from accounts.services.recovery_service import generate_recovery_codes
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.services.two_factor_challenge import validate_challenge
from saml2_auth import services as saml_services
from saml2_auth import views
from saml2_auth.models import (
    SamlLoginAttempt,
    SAMLMetadataModel,
    SamlResponseCandidate,
)
from saml2_auth.oauth_state import saml_binder_cookie_name
from saml2_auth.tests.test_sso_2fa_enforcement import _assert_deleted
from tfc.constants.levels import Level

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _bearer_client(token: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def _extract_and_redeem_sso_token(
    client: APIClient, response, settings
) -> tuple[str, dict[str, list[str]]]:
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    assert "sso_code" not in parse_qs(parsed.query), response["Location"]
    assert "sso_token" not in parse_qs(parsed.query), response["Location"]
    query = parse_qs(parsed.fragment)
    assert "sso_token" not in query, response["Location"]
    assert "sso_code" in query and query["sso_code"][0], response["Location"]
    app_parsed = urlparse(getattr(settings, "APP_BASE_URL", "") or "")
    origin_parts = parsed if (parsed.scheme and parsed.netloc) else app_parsed
    origin = f"{origin_parts.scheme}://{origin_parts.netloc}"
    redeem = client.post(
        "/accounts/handoff/redeem/",
        {"code": query["sso_code"][0], "kind": "saml"},
        format="json",
        HTTP_ORIGIN=origin,
        secure=origin_parts.scheme == "https",
    )
    assert redeem.status_code == 200, redeem.content
    return redeem.json()["access"], query


def _stage_saml_completion(
    monkeypatch, settings, *, org, user, next_path="/dashboard/"
):
    """Create a real IdP, pending attempt, and response candidate for CompleteView,
    stubbing only the XML signature verifier so the test runs without xmlsec1."""
    settings.SAML_LOGIN_ENABLED = True
    settings.APP_BASE_URL = "https://app.example.test"
    meta = f'<EntityDescriptor entityID="urn:test:{org.id}"/>'
    meta_sha256 = hashlib.sha256(meta.encode()).hexdigest()
    idp = SAMLMetadataModel.objects.create(
        organization=org,
        identity_type=SAMLMetadataModel.IDENTITY_AWS,
        relay_state=f"relay-{secrets.token_hex(6)}",
        meta=meta,
        is_enabled=True,
        deleted=False,
    )
    binder = secrets.token_urlsafe(32)
    expires_at = timezone.now() + timedelta(minutes=5)
    attempt = SamlLoginAttempt.objects.create(
        # Started by the current sign-in page, which redeems a one-time code.
        relay_key=saml_services.CODE_RELAY_PREFIX + secrets.token_urlsafe(16),
        request_id=f"req-{secrets.token_hex(8)}",
        idp=idp,
        organization=org,
        binder_hash=hashlib.sha256(binder.encode()).hexdigest(),
        next_path=next_path,
        expires_at=expires_at,
        idp_meta_sha256=meta_sha256,
        idp_generation=idp.security_generation,
    )
    candidate = SamlResponseCandidate.objects.create(
        candidate_key=secrets.token_urlsafe(24),
        attempt=attempt,
        payload=b"<Response/>",
        payload_bytes=len(b"<Response/>"),
        expires_at=expires_at,
    )

    fake_parsed = MagicMock()
    fake_parsed.get_subject.return_value = SimpleNamespace(text=user.email)
    fake_parsed.get_identity.return_value = {"email": [user.email]}
    fake_sp = MagicMock()
    fake_sp.parse_authn_request_response.return_value = fake_parsed
    facts = SimpleNamespace(not_on_or_after=expires_at)

    monkeypatch.setattr(views, "build_sp_client", lambda *a, **kw: fake_sp)
    monkeypatch.setattr(views, "verify_assertion_bindings", lambda *a, **kw: facts)

    return idp, attempt, candidate, binder


def test_complete_view_mints_scoped_saml_token_and_consumes_attempt(
    monkeypatch, settings, saml_tenants
):
    """CompleteView verifies the bound attempt, mints a scoped SAML token via
    issue_token, consumes the attempt, and rejects replay of the same candidate."""
    user = saml_tenants.a1
    user.last_login = None
    user.save(update_fields=["last_login"])

    idp, attempt, candidate, binder = _stage_saml_completion(
        monkeypatch, settings, org=saml_tenants.org_a, user=user
    )

    client = APIClient()
    client.cookies[saml_binder_cookie_name(attempt.id)] = binder
    response = client.get(reverse("complete"), {"c": candidate.candidate_key})
    sso_token, query = _extract_and_redeem_sso_token(client, response, settings)
    assert query.get("auth") == ["saml"]
    assert query.get("next") == ["/dashboard/"]

    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.CONSUMED
    assert attempt.finished_at is not None

    user.refresh_from_db()
    assert user.last_login is not None

    token_row = AuthToken.no_workspace_objects.get(
        user=user,
        auth_origin=AuthTokenOrigin.SAML,
        is_active=True,
    )
    assert token_row.scoped_organization_id == saml_tenants.org_a.id
    assert str(token_row.origin_idp_id) == str(idp.id)
    assert token_row.origin_idp_generation == idp.security_generation

    # Scoped SAML token works for org A and denies cross-org selection for org B.
    authed = _bearer_client(sso_token)
    current_resp = authed.get("/accounts/organizations/current/")
    assert current_resp.status_code == 200
    assert current_resp.data["result"]["organization"]["id"] == str(
        saml_tenants.org_a.id
    )

    denied_resp = authed.get(
        "/accounts/organizations/",
        HTTP_X_ORGANIZATION_ID=str(saml_tenants.org_b.id),
    )
    assert denied_resp.status_code == 403
    assert "saml_scope_conflict" in denied_resp.content.decode()

    # Replaying the consumed candidate does not mint a second credential.
    client.cookies[saml_binder_cookie_name(attempt.id)] = binder
    replay = client.get(reverse("complete"), {"c": candidate.candidate_key})
    assert replay.status_code == 302
    assert "sso_token" not in replay["Location"]
    assert "sso_code" not in replay["Location"]
    assert (
        AuthToken.no_workspace_objects.filter(
            user=user, auth_origin=AuthTokenOrigin.SAML, is_active=True
        ).count()
        == 1
    )


def test_complete_view_does_not_auto_accept_other_org_invite_and_keeps_scope(
    monkeypatch, settings, saml_tenants
):
    """Completing SAML sign-in via CompleteView/issue_token does not accept a
    pending invite in another org, and the minted token stays scoped to the IdP org."""
    user = saml_tenants.a1
    invite = OrganizationInvite.objects.create(
        organization=saml_tenants.org_b,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {
                "workspace_id": str(saml_tenants.workspace_b.id),
                "level": Level.WORKSPACE_MEMBER,
            }
        ],
        invited_by=saml_tenants.b_only,
        accepted_by=user,
    )

    _idp, attempt, candidate, binder = _stage_saml_completion(
        monkeypatch, settings, org=saml_tenants.org_a, user=user
    )

    client = APIClient()
    client.cookies[saml_binder_cookie_name(attempt.id)] = binder
    response = client.get(reverse("complete"), {"c": candidate.candidate_key})
    sso_token, _ = _extract_and_redeem_sso_token(client, response, settings)

    # SAML completion (issue_token) must not auto-accept the pending invite for org B.
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=saml_tenants.org_b, is_active=True
    ).exists()

    # The scoped SAML token refuses switching to org B and stays scoped to org A.
    authed = _bearer_client(sso_token)
    switch_resp = authed.post(
        "/accounts/organizations/switch/",
        {"organization_id": str(saml_tenants.org_b.id)},
        format="json",
    )
    assert switch_resp.status_code == 403
    denied_resp = authed.get(
        "/accounts/organizations/",
        HTTP_X_ORGANIZATION_ID=str(saml_tenants.org_b.id),
    )
    assert denied_resp.status_code == 403
    assert "saml_scope_conflict" in denied_resp.content.decode()


def test_complete_view_rejects_unbound_browser_without_binder_cookie(
    monkeypatch, settings, saml_tenants
):
    """CompleteView refuses completion when the browser-binding cookie is absent."""
    user = saml_tenants.a1
    _idp, _attempt, candidate, _binder = _stage_saml_completion(
        monkeypatch, settings, org=saml_tenants.org_a, user=user
    )

    unbound_client = APIClient()
    response = unbound_client.get(reverse("complete"), {"c": candidate.candidate_key})
    assert response.status_code == 302
    assert "sso_token" not in response["Location"]
    assert "sso_code" not in response["Location"]
    assert not AuthToken.no_workspace_objects.filter(
        user=user, auth_origin=AuthTokenOrigin.SAML
    ).exists()


@pytest.mark.django_db
def test_issue_sso_handoff_redirect_uses_url_fragment_not_query(saml_tenants):
    from saml2_auth.views import _issue_sso_handoff_redirect

    response = _issue_sso_handoff_redirect(
        kind="saml",
        target_url="https://app.example.test/auth/callback?next=/dashboard#existing=1",
        access_token="test-access-token",
        params={"email": saml_tenants.a1.email, "source": "saml"},
    )
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    query = parse_qs(parsed.query)
    fragment = parse_qs(parsed.fragment)
    assert "sso_code" not in query, response["Location"]
    assert "sso_token" not in query, response["Location"]
    assert query.get("next") == ["/dashboard"], response["Location"]
    assert fragment.get("existing") == ["1"], response["Location"]
    assert fragment.get("sso_code") and len(fragment["sso_code"][0]) > 10
    assert fragment.get("source") == ["saml"]


def _saml_two_factor_challenge(
    monkeypatch, settings, saml_tenants, *, not_on_or_after=None
):
    """Complete SAML for a TOTP user. Returns the browser (holding the challenge
    binder), the user's TOTP, the IdP, the attempt and the challenge token.
    ``not_on_or_after`` overrides the assertion deadline (default: the
    attempt's expiry)."""
    user = saml_tenants.a1
    _device, _uri, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    setup_time = timezone.now() - timedelta(seconds=30)
    with patch("accounts.services.totp_service.timezone.now", return_value=setup_time):
        assert confirm_totp_device(user, totp.at(setup_time))
    idp, attempt, candidate, binder = _stage_saml_completion(
        monkeypatch, settings, org=saml_tenants.org_a, user=user
    )
    if not_on_or_after is not None:
        facts = SimpleNamespace(not_on_or_after=not_on_or_after)
        monkeypatch.setattr(views, "verify_assertion_bindings", lambda *a, **kw: facts)
    client = APIClient()
    client.cookies[saml_binder_cookie_name(attempt.id)] = binder
    response = client.get(reverse("complete"), {"c": candidate.candidate_key})
    assert response.status_code == 302
    fragment = parse_qs(urlparse(response["Location"]).fragment)
    assert fragment.get("requires_two_factor") == ["true"]
    assert fragment.get("auth") == ["saml"]
    assert "sso_code" not in fragment
    token = fragment["challenge_token"][0]
    assert binder_cookie_name(token) in client.cookies
    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.CLAIMED
    assert not AuthToken.no_workspace_objects.filter(user=user).exists()
    return client, user, totp, idp, attempt, token


def test_saml_two_factor_verify_mints_saml_scoped_session(
    monkeypatch, settings, saml_tenants
):
    """After SAML and TOTP, the session is the SAML-scoped credential, as
    without 2FA: no refresh token, scoped to the IdP's org, attempt consumed."""
    client, user, totp, idp, attempt, token = _saml_two_factor_challenge(
        monkeypatch, settings, saml_tenants
    )
    response = client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": token, "code": totp.now()},
        format="json",
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["access"]
    assert "refresh" not in body
    assert body["new_org"] is False

    token_row = AuthToken.no_workspace_objects.get(user=user, is_active=True)
    assert token_row.auth_origin == AuthTokenOrigin.SAML
    assert token_row.scoped_organization_id == saml_tenants.org_a.id
    assert str(token_row.origin_idp_id) == str(idp.id)
    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.CONSUMED

    _assert_deleted(response, binder_cookie_name(token))
    # A stale refresh cookie must not renew this session into a regular one.
    assert int(response.cookies[REFRESH_COOKIE_NAME]["max-age"]) == 0

    current = _bearer_client(body["access"]).get("/accounts/organizations/current/")
    assert current.status_code == 200
    assert current.data["result"]["organization"]["id"] == str(saml_tenants.org_a.id)


def _expire_attempt(idp, attempt) -> None:
    SamlLoginAttempt.objects.filter(id=attempt.id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )


def _disable_idp(idp, attempt) -> None:
    SAMLMetadataModel.objects.filter(id=idp.id).update(is_enabled=False)


def _bump_idp_generation(idp, attempt) -> None:
    SAMLMetadataModel.objects.filter(id=idp.id).update(
        security_generation=F("security_generation") + 1
    )


@pytest.mark.parametrize(
    "invalidate", [_expire_attempt, _disable_idp, _bump_idp_generation]
)
def test_saml_two_factor_verify_refused_when_saml_login_no_longer_valid(
    monkeypatch, settings, saml_tenants, invalidate
):
    client, user, totp, idp, attempt, token = _saml_two_factor_challenge(
        monkeypatch, settings, saml_tenants
    )
    invalidate(idp, attempt)
    response = client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": token, "code": totp.now()},
        format="json",
    )
    assert response.status_code == 400
    assert "Invalid or expired verification session." in response.content.decode()
    assert not AuthToken.no_workspace_objects.filter(user=user).exists()
    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.FAILED
    _assert_deleted(response, binder_cookie_name(token))


def test_saml_two_factor_verify_refused_after_assertion_deadline(
    monkeypatch, settings, saml_tenants
):
    """The assertion's deadline travels with the challenge: once it passes,
    verify is refused even though the attempt itself is still live."""
    deadline = (timezone.now() + timedelta(seconds=30)).replace(microsecond=0)
    client, user, totp, _idp, attempt, token = _saml_two_factor_challenge(
        monkeypatch, settings, saml_tenants, not_on_or_after=deadline
    )
    stored = validate_challenge(token, count_attempt=False, check_binding=False)
    assert stored is not None
    assert stored["saml"]["not_on_or_after"] == deadline
    assert stored["saml"]["not_on_or_after"].tzinfo is not None
    assert attempt.expires_at > deadline

    # Only the SAML minter's clock moves past the deadline (the attempt
    # still has minutes left); the TOTP check keeps the real clock.
    later = deadline + timedelta(seconds=1)
    monkeypatch.setattr(saml_services, "timezone", SimpleNamespace(now=lambda: later))
    response = client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": token, "code": totp.now()},
        format="json",
    )
    assert response.status_code == 400
    assert "Invalid or expired verification session." in response.content.decode()
    assert not AuthToken.no_workspace_objects.filter(user=user).exists()
    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.FAILED
    assert attempt.deny_reason == "attempt_unavailable"


def _delete_attempt(idp, attempt) -> None:
    SamlLoginAttempt.objects.filter(id=attempt.id).delete()


def _delete_idp(idp, attempt) -> None:
    # Cascades to the attempt.
    SAMLMetadataModel.all_objects.filter(id=idp.id).delete()


@pytest.mark.parametrize("remove", [_delete_attempt, _delete_idp])
def test_saml_two_factor_verify_refused_when_saml_rows_are_gone(
    monkeypatch, settings, saml_tenants, remove
):
    """A purged attempt or IdP is the same refusal as an expired one, not a 500."""
    client, user, totp, idp, attempt, token = _saml_two_factor_challenge(
        monkeypatch, settings, saml_tenants
    )
    remove(idp, attempt)
    response = client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": token, "code": totp.now()},
        format="json",
    )
    assert response.status_code == 400
    assert "Invalid or expired verification session." in response.content.decode()
    assert not AuthToken.no_workspace_objects.filter(user=user).exists()
    assert not SamlLoginAttempt.objects.filter(id=attempt.id).exists()
    _assert_deleted(response, binder_cookie_name(token))


def test_saml_two_factor_recovery_refused_keeps_recovery_code(
    monkeypatch, settings, saml_tenants
):
    client, user, _totp, idp, attempt, token = _saml_two_factor_challenge(
        monkeypatch, settings, saml_tenants
    )
    codes = generate_recovery_codes(user)
    _expire_attempt(idp, attempt)
    response = client.post(
        "/accounts/2fa/verify/recovery/",
        {"challenge_token": token, "code": codes[0]},
        format="json",
    )
    assert response.status_code == 400
    assert "Invalid or expired verification session." in response.content.decode()
    attempt.refresh_from_db()
    assert attempt.state == SamlLoginAttempt.State.FAILED
    assert not RecoveryCode.objects.filter(user=user, is_used=True).exists()
    assert not AuthToken.no_workspace_objects.filter(user=user).exists()


def _succeeded_logs(security_logger: MagicMock) -> int:
    return sum(
        1
        for call in security_logger.info.call_args_list
        if call.args and call.args[0] == "saml_login_succeeded"
    )


def test_saml_login_succeeded_logged_once_on_handoff_path(
    monkeypatch, settings, saml_tenants
):
    user = saml_tenants.a1
    _idp, attempt, candidate, binder = _stage_saml_completion(
        monkeypatch, settings, org=saml_tenants.org_a, user=user
    )
    client = APIClient()
    client.cookies[saml_binder_cookie_name(attempt.id)] = binder
    with patch("saml2_auth.services.security_logger") as security_logger:
        response = client.get(reverse("complete"), {"c": candidate.candidate_key})
    assert "sso_code" in parse_qs(urlparse(response["Location"]).fragment)
    assert _succeeded_logs(security_logger) == 1


def test_saml_login_succeeded_logged_once_on_two_factor_path(
    monkeypatch, settings, saml_tenants
):
    with patch("saml2_auth.services.security_logger") as security_logger:
        client, _user, totp, _idp, _attempt, token = _saml_two_factor_challenge(
            monkeypatch, settings, saml_tenants
        )
        assert _succeeded_logs(security_logger) == 0
        response = client.post(
            "/accounts/2fa/verify/totp/",
            {"challenge_token": token, "code": totp.now()},
            format="json",
        )
    assert response.status_code == 200, response.content
    assert _succeeded_logs(security_logger) == 1
