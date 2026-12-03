import pytest
from rest_framework.test import APIRequestFactory

from accounts.views.webauthn_views import PasskeyAuthenticateOptionsView


def _assert_rejects_non_empty_body(response):
    assert response.status_code == 400
    assert response.data["status"] is False
    assert response.data["details"] == {
        "non_field_errors": ["This endpoint does not accept a request body."],
        "unexpected": ["Unknown field."],
    }


@pytest.mark.django_db
def test_passkey_register_options_rejects_non_empty_body(signed_in_client):
    # Registering a passkey needs the person's own sign-in, so the request
    # goes through the real authentication class.
    response = signed_in_client.post(
        "/accounts/passkey/register/options/", {"unexpected": "value"}, format="json"
    )

    _assert_rejects_non_empty_body(response)


def test_passkey_authenticate_options_rejects_non_empty_body():
    factory = APIRequestFactory()
    request = factory.post("/", {"unexpected": "value"}, format="json")

    response = PasskeyAuthenticateOptionsView.as_view()(request)

    _assert_rejects_non_empty_body(response)


@pytest.mark.django_db
def test_totp_setup_rejects_non_empty_body(signed_in_client):
    response = signed_in_client.post(
        "/accounts/2fa/totp/setup/", {"unexpected": "value"}, format="json"
    )

    _assert_rejects_non_empty_body(response)
