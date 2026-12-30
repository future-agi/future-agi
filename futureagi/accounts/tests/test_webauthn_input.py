"""WebAuthn credential input contracts and endpoint admission checks."""

import base64
import copy
import json

import pytest
from django.core.cache import cache
from rest_framework import serializers
from rest_framework.test import APIClient

from accounts import webauthn_input
from accounts.services.two_factor_challenge import create_challenge
from accounts.webauthn_input import INVALID_CREDENTIAL_MESSAGE, WebAuthnCredentialField

NESTING_DEPTH = 100_000
DEEPLY_NESTED_JSON = "[" * NESTING_DEPTH + "]" * NESTING_DEPTH

# Named ids keep the long nested value out of the test names.
rejected_credentials = pytest.mark.parametrize(
    "credential",
    [
        pytest.param({}, id="empty"),
        pytest.param(DEEPLY_NESTED_JSON, id="deeply-nested"),
    ],
)


def encode_client_data(client_data_json):
    """Return client data JSON text as unpadded base64url."""
    encoded = base64.urlsafe_b64encode(client_data_json.encode())
    return encoded.decode().rstrip("=")


def credential_envelope(registration=False):
    """Return a structurally complete synthetic browser response."""
    client_data = {
        "type": "webauthn.create" if registration else "webauthn.get",
        "challenge": "dGVzdA",
        "origin": "http://localhost:3031",
        "crossOrigin": False,
    }
    response = {"clientDataJSON": encode_client_data(json.dumps(client_data))}
    if registration:
        response["attestationObject"] = "dGVzdA"
    else:
        response.update(authenticatorData="dGVzdA", signature="dGVzdA", userHandle=None)
    return {
        "id": "dGVzdA",
        "rawId": "dGVzdA",
        "type": "public-key",
        "response": response,
    }


def serializer_for(value, registration=False):
    class CredentialRequest(serializers.Serializer):
        credential = WebAuthnCredentialField(registration=registration)

    return CredentialRequest(data={"credential": value})


@pytest.mark.parametrize("registration", [False, True])
@pytest.mark.parametrize("stringified", [False, True])
def test_accepts_object_and_json_string(registration, stringified):
    credential = credential_envelope(registration)
    credential["_session_id"] = "legacy-session"
    original = copy.deepcopy(credential)
    value = json.dumps(credential) if stringified else credential

    serializer = serializer_for(value, registration)

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["credential"] == original
    assert credential == original


@pytest.mark.parametrize("registration", [False, True])
def test_library_parser_reads_object_and_json_string_alike(registration):
    """The field hands the library parser a dict; the parser must accept one."""
    parse = (
        webauthn_input.parse_registration_credential_json
        if registration
        else webauthn_input.parse_authentication_credential_json
    )
    credential = credential_envelope(registration)

    parsed = parse(credential)

    assert parsed.raw_id == b"test"
    client_data = json.loads(parsed.response.client_data_json)
    assert client_data["origin"] == "http://localhost:3031"
    assert parsed == parse(json.dumps(credential))


@pytest.mark.parametrize("registration", [False, True])
@pytest.mark.parametrize(
    "value", [None, False, 1, [], "null", "[]", "false", '"text"', "{", {}]
)
def test_rejects_non_object_envelopes(registration, value):
    serializer = serializer_for(value, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
def test_rejects_deeply_nested_json_string(registration):
    serializer = serializer_for(DEEPLY_NESTED_JSON, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
def test_rejects_deeply_nested_object(registration):
    nested = []
    for _ in range(NESTING_DEPTH):
        nested = [nested]
    credential = credential_envelope(registration)
    credential["clientExtensionResults"] = {"nested": nested}
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
def test_rejects_deeply_nested_client_data(registration):
    credential = credential_envelope(registration)
    credential["response"]["clientDataJSON"] = encode_client_data(DEEPLY_NESTED_JSON)
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize(
    ("registration", "field"),
    [
        (True, "id"),
        (True, "rawId"),
        (True, "clientDataJSON"),
        (True, "attestationObject"),
        (False, "id"),
        (False, "rawId"),
        (False, "clientDataJSON"),
        (False, "authenticatorData"),
        (False, "signature"),
        (False, "userHandle"),
    ],
)
def test_rejects_invalid_base64url(registration, field):
    credential = credential_envelope(registration)
    target = credential if field in {"id", "rawId"} else credential["response"]
    target[field] = "%%%not-base64%%%"
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
@pytest.mark.parametrize(
    "client_data",
    [
        {"type": "webauthn.get", "challenge": "%%%", "origin": "x"},
        {"type": 1, "challenge": [], "origin": False},
    ],
    ids=["invalid-challenge", "wrong-types"],
)
def test_rejects_invalid_client_data(registration, client_data):
    credential = credential_envelope(registration)
    encoded = encode_client_data(json.dumps(client_data))
    credential["response"]["clientDataJSON"] = encoded
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
@pytest.mark.parametrize(
    ("field", "value"),
    [("id", []), ("rawId", 1), ("type", False), ("response", [])],
)
def test_rejects_wrong_envelope_types(registration, field, value):
    credential = credential_envelope(registration)
    credential[field] = value
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
def test_rejects_missing_client_data(registration):
    credential = credential_envelope(registration)
    del credential["response"]["clientDataJSON"]
    serializer = serializer_for(credential, registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.parametrize("registration", [False, True])
def test_parser_details_are_not_returned(monkeypatch, registration):
    parser_name = (
        "parse_registration_credential_json"
        if registration
        else "parse_authentication_credential_json"
    )

    def reject(_value):
        raise ValueError("parser detail")

    monkeypatch.setattr(webauthn_input, parser_name, reject)
    serializer = serializer_for(credential_envelope(registration), registration)

    assert not serializer.is_valid()
    assert serializer.errors == {"credential": [INVALID_CREDENTIAL_MESSAGE]}


@pytest.mark.django_db
@rejected_credentials
def test_registration_rejects_input_without_challenge_access(
    signed_in_client, user, credential
):
    key = f"webauthn_reg_challenge:{user.id}"
    cache.set(key, "dGVzdA", timeout=120)

    response = signed_in_client.post(
        "/accounts/passkey/register/verify/", {"credential": credential}, format="json"
    )

    assert response.status_code == 400
    assert response.json()["details"] == {"credential": [INVALID_CREDENTIAL_MESSAGE]}
    assert cache.get(key) == "dGVzdA"


@pytest.mark.django_db
@rejected_credentials
def test_authentication_rejects_input_without_challenge_access(user, credential):
    session_id = "input-validation-passkey-session"
    key = f"webauthn_auth_challenge:{session_id}"
    value = json.dumps({"challenge": "dGVzdA", "user_id": None})
    cache.set(key, value, timeout=120)

    response = APIClient().post(
        "/accounts/passkey/authenticate/verify/",
        {"session_id": session_id, "credential": credential},
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["details"] == {"credential": [INVALID_CREDENTIAL_MESSAGE]}
    assert cache.get(key) == value


@pytest.mark.django_db
@rejected_credentials
def test_two_factor_rejects_input_without_attempt_or_challenge_access(
    api_client, user, credential
):
    challenge_id = create_challenge(user, ["passkey"])
    session_id = "input-validation-2fa-session"
    auth_key = f"webauthn_auth_challenge:{session_id}"
    auth_value = json.dumps({"challenge": "dGVzdA", "user_id": str(user.id)})
    cache.set(auth_key, auth_value, timeout=120)
    challenge_key = f"2fa_challenge:{challenge_id}"
    attempts_key = f"2fa_challenge_attempts:{challenge_id}"
    challenge_value = cache.get(challenge_key)
    attempts_value = cache.get(attempts_key)

    response = api_client.post(
        "/accounts/2fa/verify/passkey/",
        {
            "challenge_token": challenge_id,
            "session_id": session_id,
            "credential": credential,
        },
        format="json",
    )

    assert response.status_code == 400
    assert response.json()["details"] == {"credential": [INVALID_CREDENTIAL_MESSAGE]}
    assert cache.get(auth_key) == auth_value
    assert cache.get(challenge_key) == challenge_value
    assert cache.get(attempts_key) == attempts_value
