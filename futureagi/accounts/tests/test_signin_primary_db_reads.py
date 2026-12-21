"""Primary-database pinning tests for sign-in, SAML generation, and socket token reads."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import decode_token, generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from saml2_auth.models import SAMLMetadataModel
from sockets.saml_guard import SamlSocketGuard
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

_SIGNIN_REPLICA_MODELS = [
    "AuthToken",
    "User",
    "OrganizationMembership",
    "SAMLMetadataModel",
]


def _make_access_token(user: User, **fields) -> tuple[AuthToken, str]:
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        **fields,
    )
    bearer = generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})
    return row, bearer


def test_decode_token_pins_non_saml_token_and_user_reads_to_primary(
    user,
    lagging_replica,  # noqa: F811
    settings,
):
    row, bearer = _make_access_token(user)
    cache.delete(f"access_token_{row.id}")

    settings.READ_REPLICA_OPT_IN = list(_SIGNIN_REPLICA_MODELS)
    lagging_replica.freeze()

    with lagging_replica.capture() as replica_queries:
        signed_in, _token, scope = decode_token(bearer, touch=False)
    assert signed_in.pk == user.pk
    assert scope is None
    assert len(replica_queries) == 0

    token_rows = AuthToken.objects.filter(id=row.id)
    token_rows.using("default").update(is_active=False)
    assert token_rows.using(lagging_replica.alias).get().is_active
    cache.delete(f"access_token_{row.id}")

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(AuthenticationFailed):
            decode_token(bearer, touch=False)
    assert len(replica_queries) == 0


def test_saml_generation_and_membership_reads_pin_to_primary(
    organization,
    user,
    lagging_replica,  # noqa: F811
    settings,
):
    idp = SAMLMetadataModel.no_workspace_objects.create(
        name="Primary Pin IdP",
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"relay-{uuid4().hex}",
        is_enabled=True,
        security_generation=1,
        organization=organization,
        meta="<EntityDescriptor/>",
    )
    row, bearer = _make_access_token(
        user,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        origin_idp_generation=1,
    )

    settings.READ_REPLICA_OPT_IN = list(_SIGNIN_REPLICA_MODELS)
    lagging_replica.freeze()

    with lagging_replica.capture() as replica_queries:
        signed_in, _token, credential = decode_token(bearer, touch=False)
    assert signed_in.pk == user.pk
    assert credential is not None
    assert credential.generation == 1
    assert len(replica_queries) == 0

    # Advancing security_generation on primary must reject immediately even when
    # the replica still holds generation 1.
    idp_rows = SAMLMetadataModel.no_workspace_objects.filter(id=idp.id)
    idp_rows.using("default").update(security_generation=2)
    assert idp_rows.using(lagging_replica.alias).get().security_generation == 1

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SamlCredentialInvalid) as exc_info:
            decode_token(bearer, touch=False)
    assert exc_info.value.reason == "idp_generation"
    assert len(replica_queries) == 0

    # Restoring generation and deactivating membership on primary must also be
    # observed immediately on primary.
    idp_rows.using("default").update(security_generation=1)
    membership_rows = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    )
    membership_rows.using("default").update(is_active=False)
    assert membership_rows.using(lagging_replica.alias).get().is_active

    token_row = (
        AuthToken.objects.using("default")
        .filter(id=row.id)
        .values(
            "id",
            "user_id",
            "auth_type",
            "is_active",
            "last_used_at",
            "scoped_organization_id",
            "origin_idp_id",
            "origin_idp_generation",
        )
        .first()
    )
    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SamlCredentialInvalid) as exc_info:
            validate_saml_credential(
                token_row,
                str(user.id),
                now=timezone.now(),
                transport="http",
            )
    assert exc_info.value.reason == "membership_missing"
    assert len(replica_queries) == 0


def test_socket_guard_token_checks_pin_reads_to_primary(
    organization,
    user,
    lagging_replica,  # noqa: F811
    settings,
):
    idp = SAMLMetadataModel.no_workspace_objects.create(
        name="Socket Guard IdP",
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"relay-{uuid4().hex}",
        is_enabled=True,
        security_generation=1,
        organization=organization,
        meta="<EntityDescriptor/>",
    )
    non_saml_row, _ = _make_access_token(user)
    saml_row, _ = _make_access_token(
        user,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        origin_idp_generation=1,
    )

    non_saml_guard = SamlSocketGuard(
        SimpleNamespace(scope={"user": user, "auth_token_id": non_saml_row.id})
    )
    saml_guard = SamlSocketGuard(
        SimpleNamespace(scope={"user": user, "auth_token_id": saml_row.id})
    )

    settings.READ_REPLICA_OPT_IN = list(_SIGNIN_REPLICA_MODELS)
    lagging_replica.freeze()

    AuthToken.objects.using("default").filter(
        id__in=[non_saml_row.id, saml_row.id]
    ).update(is_active=False)
    assert (
        AuthToken.objects.using(lagging_replica.alias).get(id=non_saml_row.id).is_active
    )
    assert AuthToken.objects.using(lagging_replica.alias).get(id=saml_row.id).is_active

    token_is_active = SamlSocketGuard.__dict__["_token_is_active"].func
    validate = SamlSocketGuard.__dict__["_validate"].func
    with lagging_replica.capture() as replica_queries:
        assert token_is_active(non_saml_guard, non_saml_row.id) is False
        with pytest.raises(SamlCredentialInvalid) as exc_info:
            validate(saml_guard)
    assert exc_info.value.reason == "token_inactive"
    assert len(replica_queries) == 0
