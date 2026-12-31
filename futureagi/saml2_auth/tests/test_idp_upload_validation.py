"""Validation tests for malformed multipart POST/PUT to /saml2_auth/idp-uploads/."""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from saml2_auth.models import SAMLMetadataModel
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _as_org_owner(user):
    return sign_in(user, organization=user.organization)


def test_post_missing_identity_type_returns_400_not_500(saml_tenants, idp_metadata):
    client = _as_org_owner(saml_tenants.a1)

    response = client.post(
        "/saml2_auth/idp-uploads/",
        {
            "file": SimpleUploadedFile(
                "idp.xml",
                idp_metadata["okta"].encode(),
                content_type="application/xml",
            ),
            "name": "missing-identity-type",
        },
        format="multipart",
    )

    assert response.status_code == 400, response.content
    assert "identity type" in response.content.decode().lower()
    assert not SAMLMetadataModel.no_workspace_objects.filter(
        organization=saml_tenants.org_a
    ).exists()


def test_post_missing_identity_type_with_is_enabled_true_returns_400_not_500(
    saml_tenants, idp_metadata
):
    client = _as_org_owner(saml_tenants.a1)

    response = client.post(
        "/saml2_auth/idp-uploads/",
        {
            "file": SimpleUploadedFile(
                "idp.xml",
                idp_metadata["okta"].encode(),
                content_type="application/xml",
            ),
            "name": "missing-id-type-enabled",
            "is_enabled": "true",
        },
        format="multipart",
    )

    assert response.status_code == 400, response.content
    assert "identity type" in response.content.decode().lower()


@pytest.mark.parametrize("bad_value", ["", "999", "not-a-number"])
def test_post_invalid_identity_type_returns_400(saml_tenants, idp_metadata, bad_value):
    client = _as_org_owner(saml_tenants.a1)

    response = client.post(
        "/saml2_auth/idp-uploads/",
        {
            "file": SimpleUploadedFile(
                "idp.xml",
                idp_metadata["okta"].encode(),
                content_type="application/xml",
            ),
            "name": "bad-identity-type",
            "identity_type": bad_value,
        },
        format="multipart",
    )

    assert response.status_code == 400, response.content


def test_post_valid_multipart_still_succeeds_200(saml_tenants, idp_metadata):
    client = _as_org_owner(saml_tenants.a1)

    response = client.post(
        "/saml2_auth/idp-uploads/",
        {
            "file": SimpleUploadedFile(
                "idp.xml",
                idp_metadata["okta"].encode(),
                content_type="application/xml",
            ),
            "name": "valid-okta-idp",
            "identity_type": str(SAMLMetadataModel.IDENTITY_OKTA),
            "is_enabled": "true",
        },
        format="multipart",
    )

    assert response.status_code == 200, response.content
    row = SAMLMetadataModel.objects.get(organization=saml_tenants.org_a)
    assert row.identity_type == SAMLMetadataModel.IDENTITY_OKTA


def test_put_toggle_is_enabled_without_identity_type_returns_200_not_500(
    saml_tenants, idp_a
):
    idp_a.is_enabled = False
    idp_a.save(update_fields=["is_enabled"])
    client = _as_org_owner(saml_tenants.a1)

    response = client.put(
        f"/saml2_auth/idp-uploads/{idp_a.id}/",
        {"is_enabled": "true"},
        format="multipart",
    )

    assert response.status_code == 200, response.content
    idp_a.refresh_from_db()
    assert idp_a.is_enabled is True
    assert idp_a.identity_type == SAMLMetadataModel.IDENTITY_OKTA
