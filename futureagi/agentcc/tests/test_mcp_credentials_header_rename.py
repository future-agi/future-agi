"""Tests for MCP API key header-only renames via vault_sent_tokens."""

from __future__ import annotations

import uuid

import pytest

from accounts.models import Organization, User
from agentcc.mcp_settings import MCP_CREDENTIAL_PLACEHOLDER
from agentcc.services import mcp_credentials
from agentcc.services.credential_manager import decrypt_token


@pytest.mark.django_db
def test_vault_sent_tokens_applies_header_rename_without_resending_key():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"MCP Header Org {suffix}")
    user = User.objects.create_user(
        email=f"hdr-{suffix}@example.com", password="pw", organization=org
    )
    url = "https://mcp.example.test/sse"
    row = mcp_credentials.put_shared_secret(
        org,
        "srv-a",
        mcp_credentials.new_secret(
            mcp_credentials.Kind.API_KEY, "sk-live-12345", "X-Old-Key"
        ),
        actor=user,
        origin=mcp_credentials.origin_of(url),
    )
    stored = {
        "servers": {
            "srv-a": {
                "url": url,
                "credential": {
                    "mode": "shared",
                    "credential_id": str(row.pk),
                    "state": mcp_credentials.Status.ACTIVE,
                },
            }
        }
    }
    sent = {
        "servers": {
            "srv-a": {
                "url": url,
                "auth": {"type": "api_key", "header": "X-New-Key"},
                "credential": dict(stored["servers"]["srv-a"]["credential"]),
            }
        }
    }
    shown = {
        "servers": {
            "srv-a": {
                "url": url,
                "auth": {
                    "type": "api_key",
                    "key": MCP_CREDENTIAL_PLACEHOLDER,
                    "header": "X-New-Key",
                },
            }
        }
    }

    result = mcp_credentials.vault_sent_tokens(
        org, sent, stored, sent=sent, shown=shown, actor=user
    )

    updated = mcp_credentials.active_shared(org.pk, "srv-a")
    assert updated is not None
    assert updated.header_name == "X-New-Key"
    assert decrypt_token(updated.encrypted_secret) == "sk-live-12345"
    assert "auth" not in result["servers"]["srv-a"]
    assert result["servers"]["srv-a"]["credential"]["credential_id"] == str(updated.pk)


@pytest.mark.django_db
def test_vault_sent_tokens_header_rename_rejects_non_api_key_credential():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"MCP Bearer Org {suffix}")
    user = User.objects.create_user(
        email=f"bearer-{suffix}@example.com", password="pw", organization=org
    )
    url = "https://mcp.example.test/sse"
    row = mcp_credentials.put_shared_secret(
        org,
        "srv-b",
        mcp_credentials.new_secret(mcp_credentials.Kind.BEARER, "tok-999"),
        actor=user,
        origin=mcp_credentials.origin_of(url),
    )
    stored = {
        "servers": {
            "srv-b": {
                "url": url,
                "credential": {
                    "mode": "shared",
                    "credential_id": str(row.pk),
                    "state": mcp_credentials.Status.ACTIVE,
                },
            }
        }
    }
    sent = {
        "servers": {
            "srv-b": {
                "url": url,
                "auth": {"type": "api_key", "header": "X-New-Key"},
                "credential": dict(stored["servers"]["srv-b"]["credential"]),
            }
        }
    }
    shown = {"servers": {"srv-b": {"url": url, "auth": {}}}}

    with pytest.raises(mcp_credentials.MCPCredentialError):
        mcp_credentials.vault_sent_tokens(
            org, sent, stored, sent=sent, shown=shown, actor=user
        )
