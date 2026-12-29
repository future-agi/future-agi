"""Tests for RFC 8785 JCS hashing and RS256 attestation issuance."""

import base64
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agentcc.services.console_models_attestation import (
    AttestationUnavailable,
    issue_attestation,
    jcs,
    models_sha256,
)


def test_jcs_and_issue_attestation_signature_roundtrip():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signer = SimpleNamespace(
        key_id="kid-test",
        issuer="fa-host",
        private_key=key,
    )
    rows = [
        {
            "model": "openai/gpt-6.2-sol",
            "name": "GPT-6.2 Sol",
            "provider": "openrouter",
            "vendor": "openai",
            "billing_mode": "byok",
            "payers": ["byok"],
            "priced": True,
            "input_per_mtok_usd": 2.0,
            "output_per_mtok_usd": 8.0,
            "cached_input_per_mtok_usd": None,
            "context_length": 200000,
            "top": True,
            "top_rank": 1,
        }
    ]
    assert jcs({"b": 1.0, "a": 2}) == '{"a":2,"b":1}'
    token = issue_attestation(
        rows,
        subject="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
        signer=signer,
        now=1790000000,
    )
    header_b64, claims_b64, sig_b64 = token.split(".")

    def pad(s):
        return s + "=" * (-len(s) % 4)

    header = json.loads(base64.urlsafe_b64decode(pad(header_b64)))
    claims = json.loads(base64.urlsafe_b64decode(pad(claims_b64)))
    sig = base64.urlsafe_b64decode(pad(sig_b64))

    assert header == {"alg": "RS256", "typ": "omega-models+jwt", "kid": "kid-test"}
    assert claims["models_sha256"] == models_sha256(rows)
    assert claims["exp"] - claims["iat"] == 900
    assert set(claims) == {
        "iss",
        "aud",
        "sub",
        "org_id",
        "workspace_id",
        "models_sha256",
        "iat",
        "exp",
    }

    key.public_key().verify(
        sig,
        f"{header_b64}.{claims_b64}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_issue_attestation_fails_closed_without_host_key():
    with pytest.raises(AttestationUnavailable):
        issue_attestation([], subject="u", organization_id="o", workspace_id="w")
