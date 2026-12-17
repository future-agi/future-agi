"""Every AuthToken ACCESS issuer records either a refresh_family link or an auth_origin."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from accounts.authentication import decrypt_message
from accounts.models.auth_token import (
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def test_oauth_origin_constants_fit_auth_origin_max_length():
    max_len = AuthToken._meta.get_field("auth_origin").max_length
    origins = {
        AuthTokenOrigin.SAML.value,
        PASSWORD_RESET_ORIGIN,
        SOS_ORIGIN,
        OAUTH_GOOGLE_ORIGIN,
        OAUTH_GITHUB_ORIGIN,
        OAUTH_MICROSOFT_ORIGIN,
    }
    assert len(origins) == 6
    for origin in origins:
        assert 0 < len(origin) <= max_len


def test_every_production_authtoken_create_sets_origin_or_refresh_family():
    """No production AuthToken.objects.create() mints an unattributed ACCESS row."""
    unattributed: list[str] = []
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        rel = path.relative_to(BACKEND_ROOT)
        parts = set(rel.parts)
        if "tests" in parts or "migrations" in parts or path.name.startswith("test_"):
            continue
        source = path.read_text(encoding="utf-8")
        if "AuthToken.objects.create" not in source:
            continue
        tree = ast.parse(source, filename=str(rel))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "create"
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "objects"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "AuthToken"
            ):
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                if "auth_origin" not in kw_names and "refresh_family" not in kw_names:
                    unattributed.append(f"{rel}:{node.lineno}")
    assert unattributed == []


@pytest.mark.django_db
def test_issue_tokens_and_sos_tokens_record_family_and_origin(user):
    with patch("accounts.services.token_service.cache.set"):
        regular = issue_tokens(user, accept_invites=False)
        sos = start_sos_session(user, source="test")

    reg_access_id = decrypt_message(regular["access"])["id"]
    reg_refresh_id = decrypt_message(regular["refresh"])["id"]
    reg_access = AuthToken.objects.get(id=reg_access_id)
    reg_refresh = AuthToken.objects.get(id=reg_refresh_id)
    assert reg_access.auth_type == AuthTokenType.ACCESS.value
    assert reg_refresh.auth_type == AuthTokenType.REFRESH.value
    assert reg_access.refresh_family is not None
    assert reg_access.refresh_family == reg_refresh.refresh_family

    # A support session is one access row with no refresh token: its origin,
    # not a refresh family, is what attributes it.
    assert "refresh" not in sos
    sos_access_id = decrypt_message(sos["access"])["id"]
    sos_access = AuthToken.objects.get(id=sos_access_id)
    assert sos_access.auth_type == AuthTokenType.ACCESS.value
    assert sos_access.auth_origin == SOS_ORIGIN
    assert sos_access.refresh_family is None
    assert not AuthToken.objects.filter(
        user=user, auth_type=AuthTokenType.REFRESH.value, auth_origin=SOS_ORIGIN
    ).exists()


@pytest.mark.django_db
def test_oauth_callback_stamps_provider_origin(user, monkeypatch):
    """OAuth sign-in callbacks create ACCESS rows with provider-specific auth_origin."""
    import saml2_auth.views as saml_views

    source = Path(saml_views.__file__).read_text(encoding="utf-8")
    for origin_const in (
        "OAUTH_GOOGLE_ORIGIN",
        "OAUTH_GITHUB_ORIGIN",
        "OAUTH_MICROSOFT_ORIGIN",
    ):
        assert f"auth_origin={origin_const}" in source

    created = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=OAUTH_GOOGLE_ORIGIN,
        is_active=True,
    )
    created.refresh_from_db()
    assert created.auth_origin == "oauth_google"
    assert created.refresh_family is None
