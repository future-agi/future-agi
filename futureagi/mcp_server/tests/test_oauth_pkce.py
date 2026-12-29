"""PKCE (RFC 7636 S256) support on legacy MCP OAuth authorize, consent, and token routes."""

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_utils import (
    hash_client_secret,
    validate_pkce_challenge,
    verify_pkce_code_verifier,
)
from mcp_server.views.oauth import LEGACY_CODE_PKCE_PREFIX

AUTHORIZE_URL = "/mcp/oauth/authorize/"
CONSENT_URL = "/mcp/oauth/consent/"
TOKEN_URL = "/mcp/oauth/token/"
REDIRECT_URI = "https://client.example.com/callback"


def _pkce_pair(seed: str) -> tuple[str, str]:
    verifier = f"{seed}-{'a' * 43}"[:64]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@pytest.fixture
def pkce_client():
    secret = "pkce-client-secret"
    client = MCPOAuthClient.objects.create(
        client_id="legacy-pkce-client",
        name="Legacy PKCE client",
        client_secret_hash=hash_client_secret(secret),
        redirect_uris=[REDIRECT_URI],
    )
    return {"client_id": client.client_id, "client_secret": secret}


class TestPKCEHelpers:
    def test_no_pkce_params_allowed_for_legacy_clients(self):
        assert validate_pkce_challenge(None, None) == (None, None)
        assert validate_pkce_challenge("", "") == (None, None)

    def test_valid_s256_challenge_accepted(self):
        _, challenge = _pkce_pair("valid-s256")
        assert validate_pkce_challenge(challenge, "S256") == (challenge, None)

    @pytest.mark.parametrize("method", [None, "", "plain", "s256", "MD5"])
    def test_unsupported_or_missing_method_rejected_when_challenge_present(
        self, method
    ):
        _, challenge = _pkce_pair("bad-method")
        normalized, error = validate_pkce_challenge(challenge, method)
        assert normalized is None
        assert error == "Unsupported code_challenge_method, must be 'S256'"

    def test_method_without_challenge_rejected(self):
        normalized, error = validate_pkce_challenge("", "S256")
        assert normalized is None
        assert (
            error == "code_challenge is required when code_challenge_method is provided"
        )

    @pytest.mark.parametrize("bad_challenge", ["short", "a" * 42, "a" * 44, "!" * 43])
    def test_malformed_s256_challenge_rejected(self, bad_challenge):
        normalized, error = validate_pkce_challenge(bad_challenge, "S256")
        assert normalized is None
        assert error == "Invalid code_challenge"

    def test_verify_matches_valid_s256_verifier(self):
        verifier, challenge = _pkce_pair("verify-match")
        assert verify_pkce_code_verifier(verifier, challenge) is True

    def test_verify_rejects_missing_wrong_or_malformed_verifier(self):
        verifier, challenge = _pkce_pair("verify-fail")
        wrong_verifier, _ = _pkce_pair("verify-other")
        assert verify_pkce_code_verifier(None, challenge) is False
        assert verify_pkce_code_verifier("", challenge) is False
        assert verify_pkce_code_verifier(wrong_verifier, challenge) is False
        assert verify_pkce_code_verifier("short", challenge) is False
        assert verify_pkce_code_verifier(f"{verifier} ", challenge) is False

    def test_verify_handles_non_pkce_codes(self):
        verifier, _ = _pkce_pair("unexpected")
        assert verify_pkce_code_verifier(None, None) is True
        assert verify_pkce_code_verifier("", None) is True
        assert verify_pkce_code_verifier(verifier, None) is False


@pytest.mark.django_db(transaction=True)
class TestLegacyOAuthPKCEFlow:
    def test_authorize_validates_and_echoes_s256_pkce_params(
        self, signed_in_client, pkce_client
    ):
        _, challenge = _pkce_pair("authorize-echo")

        ok = signed_in_client.get(
            AUTHORIZE_URL,
            {
                "client_id": pkce_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert ok.status_code == 200
        assert ok.data["result"]["code_challenge"] == challenge
        assert ok.data["result"]["code_challenge_method"] == "S256"

        bad_method = signed_in_client.get(
            AUTHORIZE_URL,
            {
                "client_id": pkce_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "plain",
            },
        )
        assert bad_method.status_code == 400
        assert bad_method.data["status"] is False

    def test_pkce_consent_and_token_exchange_succeeds(
        self, signed_in_client, pkce_client
    ):
        verifier, challenge = _pkce_pair("full-flow")

        consent = signed_in_client.post(
            CONSENT_URL,
            {
                "client_id": pkce_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "approved": True,
                "selected_groups": ["context"],
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            format="json",
        )
        assert consent.status_code == 200
        [code] = parse_qs(urlsplit(consent.data["result"]["redirect_url"]).query)[
            "code"
        ]
        assert cache.get(f"{LEGACY_CODE_PKCE_PREFIX}{code}") == {
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }

        token = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            },
            format="json",
        )
        assert token.status_code == 200
        assert token.data["token_type"] == "Bearer"
        assert token.data["access_token"]
        assert cache.get(f"{LEGACY_CODE_PKCE_PREFIX}{code}") is None

    def test_pkce_code_rejects_missing_and_wrong_verifier(
        self, signed_in_client, pkce_client
    ):
        verifier, challenge = _pkce_pair("reject-bad-verifier")
        wrong_verifier, _ = _pkce_pair("wrong-verifier")

        consent = signed_in_client.post(
            CONSENT_URL,
            {
                "client_id": pkce_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "approved": True,
                "selected_groups": ["context"],
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            format="json",
        )
        assert consent.status_code == 200
        [code] = parse_qs(urlsplit(consent.data["result"]["redirect_url"]).query)[
            "code"
        ]

        missing = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            format="json",
        )
        assert missing.status_code == 400
        assert missing.data["error"] == "invalid_grant"

        wrong = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": wrong_verifier,
            },
            format="json",
        )
        assert wrong.status_code == 400
        assert wrong.data["error"] == "invalid_grant"

        # Matching verifier still succeeds once valid proof is presented.
        ok = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            },
            format="json",
        )
        assert ok.status_code == 200
        assert ok.data["access_token"]

    @pytest.mark.parametrize("method", ["plain", "MD5", ""])
    def test_consent_rejects_unsupported_pkce_method_without_issuing_code(
        self, signed_in_client, pkce_client, method
    ):
        _, challenge = _pkce_pair("consent-bad-method")
        before = MCPOAuthCode.objects.count()

        payload = {
            "client_id": pkce_client["client_id"],
            "redirect_uri": REDIRECT_URI,
            "approved": True,
            "selected_groups": ["context"],
            "code_challenge": challenge,
        }
        if method:
            payload["code_challenge_method"] = method

        response = signed_in_client.post(CONSENT_URL, payload, format="json")
        assert response.status_code == 400
        assert response.data["status"] is False
        assert MCPOAuthCode.objects.count() == before

    def test_legacy_non_pkce_flow_succeeds_and_rejects_unexpected_verifier(
        self, signed_in_client, pkce_client
    ):
        unexpected_verifier, _ = _pkce_pair("unexpected-verifier")

        consent = signed_in_client.post(
            CONSENT_URL,
            {
                "client_id": pkce_client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "approved": True,
                "selected_groups": ["context"],
            },
            format="json",
        )
        assert consent.status_code == 200
        [code] = parse_qs(urlsplit(consent.data["result"]["redirect_url"]).query)[
            "code"
        ]

        rejected = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": unexpected_verifier,
            },
            format="json",
        )
        assert rejected.status_code == 400
        assert rejected.data["error"] == "invalid_grant"

        ok = APIClient().post(
            TOKEN_URL,
            {
                **pkce_client,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            format="json",
        )
        assert ok.status_code == 200
        assert ok.data["access_token"]
