"""Side-effect-free validation of browser WebAuthn credential envelopes."""

import base64
import json
import re

from rest_framework import serializers
from webauthn.helpers import (
    parse_authentication_credential_json,
    parse_registration_credential_json,
)

INVALID_CREDENTIAL_MESSAGE = "Invalid WebAuthn credential."


class InvalidWebAuthnInput(ValueError):
    """The credential is not a structurally valid WebAuthn response."""


def _validate_base64url(value):
    """Reject values that are not strictly base64url encoded."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
    base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _parse_client_data_json(value, *, registration):
    """Parse the envelope with the WebAuthn library; return its client data bytes."""
    try:
        if registration:
            registered = parse_registration_credential_json(value)
            return registered.response.client_data_json
        else:
            asserted = parse_authentication_credential_json(value)
            return asserted.response.client_data_json
    except Exception as exc:  # noqa: BLE001 - parser raises many types; fixed reply
        raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE) from exc


def normalize_credential_response(value, *, registration=False):
    """Validate a credential envelope without mutating caller-owned data.

    This validates structure only. Challenge, origin, RP ID and signature checks
    remain mandatory in the WebAuthn verifier. No cache or database is accessed.
    """
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        for key in ("id", "rawId"):
            _validate_base64url(value.get(key))

        response = value.get("response")
        if not isinstance(response, dict):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        binary_fields = (
            ("clientDataJSON", "attestationObject")
            if registration
            else ("clientDataJSON", "authenticatorData", "signature")
        )
        for key in binary_fields:
            _validate_base64url(response.get(key))
        if not registration and response.get("userHandle") not in (None, ""):
            _validate_base64url(response["userHandle"])

        if "_session_id" in value and not isinstance(value["_session_id"], str):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        attachment = value.get("authenticatorAttachment")
        if attachment is not None and not isinstance(attachment, str):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        if "clientExtensionResults" in value and not isinstance(
            value["clientExtensionResults"], dict
        ):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)

        client_data_json = _parse_client_data_json(value, registration=registration)
        if "transports" in response and (
            not isinstance(response["transports"], list)
            or any(not isinstance(item, str) for item in response["transports"])
        ):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)

        client_data = json.loads(client_data_json)
        if not isinstance(client_data, dict):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        for key in ("type", "challenge", "origin"):
            if not isinstance(client_data.get(key), str) or not client_data[key]:
                raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
        _validate_base64url(client_data["challenge"])
        if "crossOrigin" in client_data and not isinstance(
            client_data["crossOrigin"], bool
        ):
            raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE)
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        # json.loads raises RecursionError for deeply nested input.
        raise InvalidWebAuthnInput(INVALID_CREDENTIAL_MESSAGE) from exc

    # Legacy handlers pop _session_id. Do not mutate request.data in doing so.
    return dict(value)


class WebAuthnCredentialField(serializers.JSONField):
    """Credential envelope with strict types and legacy string compatibility."""

    default_error_messages = {"invalid": INVALID_CREDENTIAL_MESSAGE}

    def __init__(self, *, registration=False, **kwargs):
        self.registration = registration
        super().__init__(**kwargs)

    def run_validation(self, data=serializers.empty):
        if data is None:
            self.fail("invalid")
        return super().run_validation(data)

    def to_internal_value(self, data):
        try:
            value = super().to_internal_value(data)
        except (serializers.ValidationError, TypeError, ValueError, RecursionError):
            self.fail("invalid")
        try:
            return normalize_credential_response(value, registration=self.registration)
        except InvalidWebAuthnInput:
            self.fail("invalid")
