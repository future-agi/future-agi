import json
from types import SimpleNamespace

import pyotp
import pytest
from django.urls import reverse
from webauthn.helpers import base64url_to_bytes

from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.services.totp_service import confirm_totp_device, create_totp_device

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"


@pytest.fixture
def staff(user):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    return user


def test_staff_without_factor_must_set_one_up(client, staff):
    assert client.login(username=staff.email, password=PASSWORD)

    response = client.get(reverse("admin:index"))

    assert response.status_code == 403
    assert b"Set up a second factor first" in response.content


def test_admin_password_login_requires_totp_on_each_session(client, staff):
    _, _, secret = create_totp_device(staff)
    totp = pyotp.TOTP(secret)
    assert confirm_totp_device(staff, totp.now())
    index = reverse("admin:index")

    response = client.post(
        reverse("admin:login"),
        {"username": staff.email, "password": PASSWORD, "next": index},
        follow=True,
    )

    assert response.redirect_chain[-1][0].startswith(
        reverse("admin-verify-second-factor") + "?"
    )
    assert response.context["title"] == "Verify your second factor"
    assert client.get(reverse("admin:password_change")).status_code == 302

    with_invalid_code = client.post(response.redirect_chain[-1][0], {"code": "wrong"})
    assert with_invalid_code.status_code == 400

    verified = client.post(response.redirect_chain[-1][0], {"code": totp.now()})
    assert verified.status_code == 302
    assert verified["Location"] == index
    assert client.get(index).status_code == 200

    client.logout()
    assert client.login(username=staff.email, password=PASSWORD)
    again = client.get(index)
    assert again.status_code == 302
    assert again["Location"].startswith(reverse("admin-verify-second-factor") + "?")


def test_admin_passkey_uses_enrolled_credential(client, staff, monkeypatch):
    credential = WebAuthnCredential.objects.create(
        user=staff, credential_id="dGVzdA", public_key="dGVzdA", name="Test key"
    )
    assert client.login(username=staff.email, password=PASSWORD)
    index = reverse("admin:index")
    response = client.get(index, follow=True)
    verify_url = response.redirect_chain[-1][0]
    options = client.post(verify_url, {"method": "passkey-options"}).json()
    assert options["allowCredentials"][0]["id"] == credential.credential_id

    def verify_assertion(**kwargs):
        assert kwargs["credential"]["id"] == credential.credential_id
        assert kwargs["expected_challenge"] == base64url_to_bytes(options["challenge"])
        assert kwargs["credential_public_key"] == b"test"
        return SimpleNamespace(new_sign_count=1)

    monkeypatch.setattr(
        "accounts.services.webauthn_service.verify_authentication_response",
        verify_assertion,
    )
    verified = client.post(
        verify_url,
        {
            "method": "passkey",
            "credential": json.dumps({"id": credential.credential_id}),
        },
    )

    assert verified["Location"] == index
    assert client.get(index).status_code == 200
    credential.refresh_from_db()
    assert credential.sign_count == 1


def test_admin_bootstrap_setting_preserves_password_login(client, staff, settings):
    settings.DJANGO_ADMIN_REQUIRE_2FA = False

    response = client.post(
        reverse("admin:login"),
        {"username": staff.email, "password": PASSWORD, "next": reverse("admin:index")},
        follow=True,
    )

    assert response.status_code == 200
    assert response.redirect_chain == [(reverse("admin:index"), 302)]


def test_nonstaff_cannot_sign_in_to_admin(client, user):
    response = client.post(
        reverse("admin:login"), {"username": user.email, "password": PASSWORD}
    )

    assert response.status_code == 200
    assert "_auth_user_id" not in client.session
    assert client.get(reverse("admin:index")).status_code == 302
