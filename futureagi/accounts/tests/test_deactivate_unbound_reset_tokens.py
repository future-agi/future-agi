"""Reset rows from before they carried an origin, and every other issuer of
access rows: what sign-in accepts, and what the clean-up command matches."""

from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import (
    decode_token,
    decrypt_message,
    generate_encrypted_message,
)
from accounts.management.commands.deactivate_unbound_reset_tokens import (
    unbound_access_tokens,
)
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)

PASSWORD = "testpassword123"


def _later() -> str:
    """A cutoff after every row a test creates."""
    return (timezone.now() + timedelta(minutes=5)).isoformat()


def _run(*args: str) -> str:
    out: StringIO = StringIO()
    call_command("deactivate_unbound_reset_tokens", *args, stdout=out)
    return out.getvalue().strip()


def _access_row(user, **fields) -> AuthToken:
    values: dict = {
        "user": user,
        "auth_type": AuthTokenType.ACCESS.value,
        "is_active": True,
        "last_used_at": timezone.now(),
        **fields,
    }
    return AuthToken.objects.create(**values)


def _bearer(user, row) -> str:
    """The token naming ``row`` as a sign-in, and as a reset link was before
    links carried a purpose: the same two ids."""
    payload: dict[str, str] = {"user_id": str(user.id), "id": str(row.id)}
    return generate_encrypted_message(payload)


def _move_back(row, minutes: int) -> None:
    """Place a row in the past, as if issued ``minutes`` ago and unused since."""
    then: datetime = timezone.now() - timedelta(minutes=minutes)
    AuthToken.objects.filter(id=row.id).update(created_at=then, last_used_at=then)


def _old_reset_row(user) -> AuthToken:
    """A row as ``initiate_password_reset`` created it before reset rows were
    marked: access, no origin, and no refresh row with it."""
    row = _access_row(user)
    _move_back(row, 30)
    return row


def _row_id(token: str) -> str:
    return decrypt_message(token)["id"]


def _password_sign_in(api_client, user) -> dict:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/",
            {"email": user.email, "password": PASSWORD},
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _refresh_exchange(api_client, refresh: str) -> str:
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        response = api_client.post(
            "/accounts/token/refresh/", {"refresh": refresh}, format="json"
        )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["access"]


def _saml_row(user) -> AuthToken:
    from saml2_auth.models import SAMLMetadataModel

    idp = SAMLMetadataModel.objects.create(
        id=str(uuid4()),
        organization=user.organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid4()),
    )
    return _access_row(
        user,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=user.organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
    )


def _issued_access(issuer: str, api_client, user) -> str:
    """The access token each issuer hands out. Most are minted by the issuer's
    own code; the OAuth sign-in and SAML rows are built here in the shape
    their views create, since those flows need an outside identity provider."""
    if issuer == "password_sign_in":
        return _password_sign_in(api_client, user)["access"]
    if issuer == "issue_tokens":
        # Second factor, passkey and self-hosted signup all end here.
        from accounts.services.token_service import issue_tokens

        return issue_tokens(user)["access"]
    if issuer == "support_session":
        from accounts.services.token_service import issue_sos_tokens

        return issue_sos_tokens(user)["access"]
    if issuer == "aws_marketplace":
        from accounts.aws_marketplace_utils import (
            _create_access_token,
            _create_refresh_token,
        )

        _create_refresh_token(user)
        return _create_access_token(user)
    if issuer == "refresh_exchange":
        return _refresh_exchange(
            api_client, _password_sign_in(api_client, user)["refresh"]
        )
    if issuer == "oauth_sign_in":
        # Google, GitHub and Microsoft sign-in create the access row alone.
        return _bearer(user, _access_row(user))
    if issuer == "saml":
        return _bearer(user, _saml_row(user))
    raise AssertionError(issuer)


ISSUERS: list[str] = [
    "password_sign_in",
    "issue_tokens",
    "support_session",
    "aws_marketplace",
    "refresh_exchange",
    "oauth_sign_in",
    "saml",
]


@pytest.mark.integration
@pytest.mark.django_db
class TestEveryIssuerStillSignsIn:
    @pytest.mark.parametrize("issuer", ISSUERS)
    def test_the_issued_access_token_signs_in(self, issuer, api_client, user):
        token: str = _issued_access(issuer, api_client, user)

        signed_in, _token, _scope = decode_token(token)

        assert signed_in.pk == user.pk

    def test_a_marked_reset_row_does_not(self, user):
        row = _access_row(user, auth_origin=PASSWORD_RESET_ORIGIN)

        with pytest.raises(AuthenticationFailed):
            decode_token(_bearer(user, row))


@pytest.mark.integration
@pytest.mark.django_db
class TestDeactivateUnboundResetTokens:
    def test_a_dry_run_only_counts(self, user):
        row = _old_reset_row(user)

        by_default: str = _run("--created-before", _later())
        explicit: str = _run("--created-before", _later(), "--dry-run")

        assert by_default == explicit == "Would deactivate 1 access row(s)."
        row.refresh_from_db()
        assert row.is_active is True

    def test_an_old_reset_row_signs_in_until_the_command_runs(self, user):
        row = _old_reset_row(user)
        token: str = _bearer(user, row)
        signed_in, _token, _scope = decode_token(token)
        assert signed_in.pk == user.pk

        applied: str = _run("--created-before", _later(), "--apply")

        assert applied == "Deactivated 1 access row(s)."
        row.refresh_from_db()
        assert row.is_active is False
        assert AuthToken.no_workspace_objects.filter(id=row.id).exists()
        with pytest.raises(AuthenticationFailed):
            decode_token(token)

    def test_sessions_issued_as_a_pair_are_kept(self, api_client, user):
        old_reset = _old_reset_row(user)
        kept: list[str] = [
            _issued_access(issuer, api_client, user)
            for issuer in (
                "password_sign_in",
                "issue_tokens",
                "support_session",
                "aws_marketplace",
            )
        ]

        applied: str = _run("--created-before", _later(), "--apply")

        assert applied == "Deactivated 1 access row(s)."
        old_reset.refresh_from_db()
        assert old_reset.is_active is False
        for token in kept:
            assert AuthToken.objects.get(id=_row_id(token)).is_active is True
            signed_in, _token, _scope = decode_token(token)
            assert signed_in.pk == user.pk

    def test_rows_outside_the_match_are_left_alone(self, user):
        saml = _saml_row(user)
        _move_back(saml, 30)
        marked_reset = _access_row(user, auth_origin=PASSWORD_RESET_ORIGIN)
        _move_back(marked_reset, 30)
        idle = _access_row(user)
        _move_back(idle, 3 * 24 * 60)
        already_off = _access_row(user, is_active=False)
        _move_back(already_off, 30)
        cutoff: str = timezone.now().isoformat()
        after_cutoff = _access_row(user)

        applied: str = _run("--created-before", cutoff, "--apply")

        assert applied == "Deactivated 0 access row(s)."
        for row in (saml, marked_reset, idle, after_cutoff):
            row.refresh_from_db()
            assert row.is_active is True

    def test_access_rows_issued_alone_are_matched_as_well(self, api_client, user):
        # Known reach of the match: these rows look exactly like an old reset
        # row. A web client that got its row from a refresh exchange still
        # holds a refresh token; an OAuth sign-in has none and signs in again.
        pair = _password_sign_in(api_client, user)
        pair_ids: list[str] = [_row_id(pair["refresh"]), _row_id(pair["access"])]
        an_hour_ago: datetime = timezone.now() - timedelta(hours=1)
        AuthToken.objects.filter(id__in=pair_ids).update(created_at=an_hour_ago)
        exchanged_id: str = _row_id(_refresh_exchange(api_client, pair["refresh"]))
        oauth = _access_row(user)
        now: datetime = timezone.now()

        matched = unbound_access_tokens(now + timedelta(minutes=5), now)

        matched_ids: set[str] = {str(i) for i in matched.values_list("id", flat=True)}
        assert matched_ids == {exchanged_id, str(oauth.id)}

    def test_dry_run_and_apply_cannot_be_combined(self, db):
        with pytest.raises(CommandError):
            _run("--created-before", _later(), "--dry-run", "--apply")

    def test_the_cutoff_must_be_a_timestamp(self, db):
        with pytest.raises(CommandError):
            _run("--created-before", "not-a-timestamp")
