"""A taken key name is a refusal: same 400, same legacy fields, plus the envelope."""

import pytest
from rest_framework import status

from accounts.tests.personal_keys import personal_key_for, session_client_for
from tfc.utils.refusals import is_refusal_body

CREATE_URL = "/accounts/key/generate_secret_key/"
LEGACY_MESSAGE = "A key with this name already exists. Choose a different name."
KEY_NAME = "Release `$(whoami)` key"


@pytest.fixture
def auth_client(user, workspace):
    return session_client_for(user, user.organization, workspace)


@pytest.fixture
def other_org_user(db):
    from accounts.models import Organization, User
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name="Elsewhere Org")
    return User.objects.create_user(
        email="keys-elsewhere@other-org.com",
        password="testpassword123",
        name="Elsewhere User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )


def _create(client, name=KEY_NAME):
    return client.post(CREATE_URL, {"key_name": name}, format="json")


@pytest.mark.django_db
def test_taken_key_name_is_an_input_refusal_with_legacy_fields(auth_client):
    assert _create(auth_client).status_code == status.HTTP_200_OK

    response = _create(auth_client)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert is_refusal_body(body)
    error = body["error"]
    assert error["type"] == "refusal"
    assert error["kind"] == "input"
    assert error["code"] == "KEYS_NAME_TAKEN"
    assert isinstance(error["cause"], str) and error["cause"].strip()
    assert isinstance(error["next"], str) and error["next"].strip()
    assert set(error) <= {"type", "kind", "code", "cause", "next", "docs", "retryable"}
    assert "docs" not in error
    legacy = {key: value for key, value in body.items() if key != "error"}
    assert legacy == {
        "status": False,
        "type": "validation_error",
        "code": "invalid",
        "detail": LEGACY_MESSAGE,
        "message": LEGACY_MESSAGE,
        "result": LEGACY_MESSAGE,
    }


@pytest.mark.django_db
def test_taken_key_name_refusal_never_echoes_the_name(auth_client):
    _create(auth_client)
    error = _create(auth_client).json()["error"]
    # The tenant-chosen name is never pasted into the prose or a command.
    for field in ("cause", "next"):
        assert KEY_NAME not in error[field]
        assert "whoami" not in error[field]


@pytest.mark.django_db
def test_same_name_in_another_org_is_not_refused(auth_client, other_org_user):
    # Only the caller's own keys count: a key elsewhere never refuses or leaks.
    personal_key_for(other_org_user, other_org_user.organization, name=KEY_NAME)

    response = _create(auth_client)

    assert response.status_code == status.HTTP_200_OK
    assert not is_refusal_body(response.json())


@pytest.mark.django_db
def test_taken_key_name_cause_speaks_only_of_the_callers_keys(auth_client):
    _create(auth_client)
    cause = _create(auth_client).json()["error"]["cause"].lower()
    for word in ("organization", "organisation", "workspace", "another user"):
        assert word not in cause
