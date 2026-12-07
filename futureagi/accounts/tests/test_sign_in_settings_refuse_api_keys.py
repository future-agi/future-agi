"""The organization's sign-in settings are changed from a person's own sign-in.

An organization API key may read the identity provider configuration and the
two-factor policy, but not upload, replace or remove an identity provider or
change the two-factor policy.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey

REFUSAL_CODE = "api_key_session"
IDP_UPLOADS = "/saml2_auth/idp-uploads/"
TWO_FACTOR_POLICY = "/accounts/organization/2fa-policy/"


def _system_key(organization, workspace):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, type="system"
    )


def _with_key(client, key):
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", IDP_UPLOADS),
        ("put", f"{IDP_UPLOADS}{uuid.uuid4()}/"),
        ("delete", f"{IDP_UPLOADS}{uuid.uuid4()}/"),
    ],
)
def test_api_key_cannot_change_the_identity_provider(
    api_client, user, organization, workspace, method, path
):
    key = _system_key(organization, workspace)

    response = getattr(_with_key(api_client, key), method)(path, {}, format="multipart")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_still_reads_the_identity_provider(
    api_client, user, organization, workspace
):
    key = _system_key(organization, workspace)

    response = _with_key(api_client, key).get(IDP_UPLOADS)

    assert REFUSAL_CODE not in response.content.decode()


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_cannot_turn_off_the_two_factor_policy(
    api_client, user, organization, workspace
):
    Organization.objects.filter(pk=organization.pk).update(require_2fa=True)
    key = _system_key(organization, workspace)

    response = _with_key(api_client, key).put(
        TWO_FACTOR_POLICY, {"require_2fa": False}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    organization.refresh_from_db()
    assert organization.require_2fa is True


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_still_reads_the_two_factor_policy(
    api_client, user, organization, workspace
):
    key = _system_key(organization, workspace)

    response = _with_key(api_client, key).get(TWO_FACTOR_POLICY)

    assert response.status_code == status.HTTP_200_OK
    assert REFUSAL_CODE not in response.content.decode()
