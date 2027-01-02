"""Org config credentials in the sections reads mask, read by any member and saved.

Each kind of credential is covered: MCP and A2A URLs with credentials in
them, MCP header values, alert channel URLs and headers, audit sink URLs and
headers, and cache backend passwords and keys. For each one a Viewer reads
the placeholder, saving the read config back keeps the stored value, a save
that sends the placeholder with a new destination is refused, and a new value
with a new destination is saved. Error answers and logs never repeat a stored
value.

MCP server auth.token and auth.key are agentcc.mcp_settings's, covered by
test_mcp_saved_credentials.py; here only their order with the URL is.
"""

import copy
import json
import socket
import types
import typing
import uuid
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from django.db import DataError
from pydantic import BaseModel

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.contracts import gateway_admin
from agentcc.mcp_settings import (
    MCP_CREDENTIAL_CHANGED,
    MCPCredentialNotKept,
    masked_mcp_settings,
    mcp_with_saved_credentials,
)
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import AgentccOrgConfigSerializer
from agentcc.services import org_config_secrets, outbound_settings
from agentcc.services.credential_manager import decrypt_token
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_secrets import (
    OrgConfigSecretMissing,
    OrgConfigSecretTargetChanged,
    OrgConfigTextRefused,
    mask_org_config_secrets,
    mask_url,
    refuse_control_characters,
    restore_entry_secrets,
    restore_mcp_secrets,
    restore_mcp_server_secrets,
    restore_org_config_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from agentcc.services.settings_errors import (
    GATEWAY_FAILED,
    READ_FAILED,
    SAVE_FAILED,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

S = ENCRYPTED_SENTINEL
# A public answer for the patched resolver.
PUBLIC_ADDRESS = "104.18.6.192"

GATEWAY = "/agentcc/gateways/default/"
GATEWAY_CONFIG = f"{GATEWAY}config/"
UPDATE_CONFIG = f"{GATEWAY}update-config/"
UPDATE_GUARDRAIL = f"{GATEWAY}update-guardrail/"
UPDATE_MCP_SERVER = f"{GATEWAY}update-mcp-server/"
ORG_CONFIGS = "/agentcc/org-configs/"
ACTIVE = "/agentcc/org-configs/active/"

# What a save whose database write fails answers where the view has its own
# database error answer (update-config and a new org config version).
DB_SAVE_FAILED = "The config could not be saved. Check the values and retry."

MCP_URL_USER = "test-mcp-user-1"
MCP_URL_PASS = "test-mcp-pass-1"
MCP_URL_KEY = "test-mcp-key-1"
URL_USER = "test-url-user-1"
URL_PASS = "test-url-pass-1"
URL_KEY = "test-url-key-1"
URL_TOKEN = "test-url-token-1"
SLACK_SECRET = "test-slack-secret-1"
CHANNEL_HEADER = "test-channel-header-1"
AUDIT_HEADER = "test-audit-header-1"
AUDIT_SIG = "test-audit-sig-1"
REDIS_PASSWORD = "test-redis-password-1"
S3_KEY_ID = "test-s3-key-id-1"
S3_SECRET = "test-s3-secret-1"
AZURE_SAS = "test-azure-sas-1"
QDRANT_KEY = "test-qdrant-key-1"
SECRETS = (
    MCP_URL_USER,
    MCP_URL_PASS,
    MCP_URL_KEY,
    URL_USER,
    URL_PASS,
    URL_KEY,
    URL_TOKEN,
    SLACK_SECRET,
    CHANNEL_HEADER,
    AUDIT_HEADER,
    AUDIT_SIG,
    REDIS_PASSWORD,
    S3_KEY_ID,
    S3_SECRET,
    AZURE_SAS,
    QDRANT_KEY,
)

MCP_USER_URL = f"https://{MCP_URL_USER}:{MCP_URL_PASS}@mcp.example.com/mcp"
MCP_QUERY_URL = f"https://mcp.example.com/sse?api_key={MCP_URL_KEY}&mode=fast"
A2A_USER_URL = f"https://{URL_USER}:{URL_PASS}@a2a.example.com/agent"
A2A_KEY_URL = f"https://a2a.example.com/sse?api_key={URL_KEY}&mode=fast"
A2A_QUERY_URL = f"https://a2a.example.com/agent?token={URL_TOKEN}"
SLACK_URL = f"https://hooks.slack.com/services/T0001/B0001/{SLACK_SECRET}"
AUDIT_URL = f"https://audit.example.com/ingest?sig={AUDIT_SIG}"

MCP_USER = ("servers", "mcp-user", "url")
MCP_QUERY = ("servers", "mcp-query", "url")
A2A_USER = ("agents", "agent-user", "url")
A2A_KEY = ("agents", "agent-key", "url")
A2A_QUERY = ("agents", "agent-query", "url")
SLACK = ("channels", 0, "url")
SLACK_TYPE = ("channels", 0, "type")
HOOK_URL = ("channels", 1, "url")
HOOK_HEADER = ("channels", 1, "headers", "Authorization")
SINK_URL = ("sinks", 0, "url")
SINK_HEADER = ("sinks", 0, "headers", "X-Audit-Token")
SIGNED_SINK_URL = ("sinks", 1, "url")
REDIS = ("redis", "password")
S3 = ("s3", "secret_access_key")
AZURE = ("azure_blob", "sas_token")
QDRANT = ("semantic", "qdrant", "api_key")

# section, where the credential is, what a read shows there, a destination
# change, and new values that go with a new destination.
CASES = [
    pytest.param(
        "mcp",
        MCP_USER,
        f"https://{S}@mcp.example.com/mcp",
        [(MCP_USER, f"https://{S}@elsewhere.example.com/mcp")],
        [(MCP_USER, "https://test-mcp-user-2:test-mcp-pass-2@elsewhere.example.com/")],
        id="mcp-url-userinfo",
    ),
    pytest.param(
        "mcp",
        MCP_QUERY,
        f"https://mcp.example.com/sse?api_key={S}&mode=fast",
        [(MCP_QUERY, f"https://elsewhere.example.com/sse?api_key={S}&mode=fast")],
        [(MCP_QUERY, "https://elsewhere.example.com/sse?api_key=test-mcp-key-2")],
        id="mcp-url-query-key",
    ),
    pytest.param(
        "a2a",
        A2A_USER,
        f"https://{S}@a2a.example.com/agent",
        [(A2A_USER, f"https://{S}@elsewhere.example.com/agent")],
        [(A2A_USER, "https://test-url-user-2:test-url-pass-2@elsewhere.example.com/")],
        id="a2a-url-userinfo",
    ),
    pytest.param(
        "a2a",
        A2A_KEY,
        f"https://a2a.example.com/sse?api_key={S}&mode=fast",
        [(A2A_KEY, f"https://elsewhere.example.com/sse?api_key={S}&mode=fast")],
        [(A2A_KEY, "https://elsewhere.example.com/sse?api_key=test-url-key-2")],
        id="a2a-url-query-key",
    ),
    pytest.param(
        "a2a",
        A2A_QUERY,
        f"https://a2a.example.com/agent?token={S}",
        [(A2A_QUERY, f"https://elsewhere.example.com/agent?token={S}")],
        [(A2A_QUERY, "https://elsewhere.example.com/agent?token=test-url-token-2")],
        id="a2a-url-query-token",
    ),
    pytest.param(
        "alerting",
        SLACK,
        f"https://hooks.slack.com/services/{S}",
        [(SLACK_TYPE, "webhook")],
        [(SLACK, "https://hooks.slack.com/services/T0002/B0002/test-slack-new-2")],
        id="alert-channel-slack-url",
    ),
    pytest.param(
        "alerting",
        HOOK_HEADER,
        S,
        [(HOOK_URL, "https://alerts-elsewhere.example.com/hook")],
        [(HOOK_HEADER, "Bearer test-channel-header-2")],
        id="alert-channel-header",
    ),
    pytest.param(
        "audit",
        SINK_HEADER,
        S,
        [(SINK_URL, "https://audit-elsewhere.example.com/events")],
        [(SINK_HEADER, "test-audit-header-2")],
        id="audit-sink-header",
    ),
    pytest.param(
        "audit",
        SIGNED_SINK_URL,
        f"https://audit.example.com/ingest?sig={S}",
        [(SIGNED_SINK_URL, f"https://audit.example.com/other?sig={S}")],
        [(SIGNED_SINK_URL, "https://audit.example.com/other?sig=test-audit-sig-2")],
        id="audit-sink-url",
    ),
    pytest.param(
        "cache",
        REDIS,
        S,
        [(("redis", "address"), "redis-elsewhere.example.com:6379")],
        [(REDIS, "test-redis-password-2")],
        id="redis-password",
    ),
    pytest.param(
        "cache",
        S3,
        S,
        [(("s3", "bucket"), "other-bucket")],
        [(("s3", "access_key_id"), "test-s3-key-id-2"), (S3, "test-s3-secret-2")],
        id="s3-secret-access-key",
    ),
    pytest.param(
        "cache",
        AZURE,
        S,
        [(("azure_blob", "container"), "other-container")],
        [(AZURE, "test-azure-sas-2")],
        id="azure-sas-token",
    ),
    pytest.param(
        "cache",
        QDRANT,
        S,
        [(("semantic", "qdrant", "url"), "https://qdrant-elsewhere.example.com")],
        [(QDRANT, "test-qdrant-key-2")],
        id="qdrant-api-key",
    ),
]


def _stored():
    return {
        "mcp": {
            "servers": {
                "mcp-user": {"url": MCP_USER_URL, "transport": "http"},
                "mcp-query": {"url": MCP_QUERY_URL, "transport": "http"},
            },
        },
        "a2a": {
            "agents": {
                "agent-user": {"url": A2A_USER_URL},
                "agent-key": {"url": A2A_KEY_URL},
                "agent-query": {"url": A2A_QUERY_URL},
            },
        },
        "cache": {
            "enabled": True,
            "backend": "redis",
            "redis": {"address": "redis.example.com:6379", "password": REDIS_PASSWORD},
            "s3": {
                "bucket": "test-bucket",
                "region": "us-east-1",
                "access_key_id": S3_KEY_ID,
                "secret_access_key": S3_SECRET,
            },
            "azure_blob": {"container": "test-container", "sas_token": AZURE_SAS},
            "semantic": {
                "enabled": True,
                "backend": "qdrant",
                "qdrant": {
                    "url": "https://qdrant.example.com",
                    "collection": "test-collection",
                    "api_key": QDRANT_KEY,
                },
            },
        },
        "alerting": {
            "enabled": True,
            "channels": [
                {"name": "ops-slack", "type": "slack", "url": SLACK_URL},
                {
                    "name": "ops-hook",
                    "type": "webhook",
                    "url": "https://alerts.example.com/hook",
                    "headers": {"Authorization": f"Bearer {CHANNEL_HEADER}"},
                },
            ],
        },
        "audit": {
            "enabled": True,
            "sinks": [
                {
                    "type": "webhook",
                    "url": "https://audit.example.com/events",
                    "headers": {"X-Audit-Token": AUDIT_HEADER},
                },
                {"type": "webhook", "url": AUDIT_URL},
            ],
        },
    }


def _at(value, path):
    for key in path:
        value = value[key]
    return value


def _set(value, path, item):
    _at(value, path[:-1])[path[-1]] = item


def _config(organization, version=1, is_active=True, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        **(sections or _stored()),
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _versions(organization):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).count()


def _body(response):
    return response.content.decode()


ROLES = {
    "viewer": (
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    ),
    "member": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    ),
}


def _role_client(organization, workspace, role):
    org_role, level, workspace_role, workspace_level = ROLES[role]
    user = User.objects.create_user(
        email=f"{role}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=role,
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": workspace_role,
            "level": workspace_level,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def viewer_client(organization, workspace):
    return _role_client(organization, workspace, "viewer")


@pytest.fixture
def healthy_gateway():
    with patch("agentcc.views.gateway.get_gateway_client") as get_client:
        client = MagicMock()
        client.health_check.return_value = {"status": "ok"}
        get_client.return_value = client
        yield client


@pytest.fixture
def gateway_push():
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as push:
        yield push


@pytest.fixture
def org_config_push():
    with patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    ) as push:
        yield push


@pytest.fixture
def public_dns(monkeypatch):
    """Every outbound address check resolves its host to a public address."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        address = (PUBLIC_ADDRESS, port)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", fake_getaddrinfo)


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------


class TestMaskUrl:
    @pytest.mark.parametrize(
        ("url", "shown"),
        [
            (A2A_USER_URL, f"https://{S}@a2a.example.com/agent"),
            ("https://key-only@host.example.com/x", f"https://{S}@host.example.com/x"),
            (A2A_KEY_URL, f"https://a2a.example.com/sse?api_key={S}&mode=fast"),
            (
                "https://h.example.com/x?Signature=abc&sv=1",
                f"https://h.example.com/x?Signature={S}&sv=1",
            ),
            ("https://h.example.com/x?code=abc", f"https://h.example.com/x?code={S}"),
            ("https://h.ex/x?pwd=a;m=1", f"https://h.ex/x?pwd={S};m=1"),
            ("https://h.ex/x?m=1;pass=a", f"https://h.ex/x?m=1;pass={S}"),
            ("https://h.ex/x?jwt=abc", f"https://h.ex/x?jwt={S}"),
            (
                "https://h.example.com/x#access_token=abc",
                f"https://h.example.com/x#access_token={S}",
            ),
            (SLACK_URL, f"https://hooks.slack.com/services/{S}"),
            (
                "https://discord.com/api/webhooks/1234/abc-token",
                f"https://discord.com/api/webhooks/1234/{S}",
            ),
            (
                "https://ptb.discordapp.com/api/webhooks/1234/abc-token",
                f"https://ptb.discordapp.com/api/webhooks/1234/{S}",
            ),
            (
                "https://contoso.webhook.office.com/webhookb2/abc@def/IncomingWebhook/x",
                f"https://contoso.webhook.office.com/webhookb2/{S}",
            ),
            (
                "https://outlook.office.com/webhook/abc@def/IncomingWebhook/x",
                f"https://outlook.office.com/webhook/{S}",
            ),
            ("http://[invalid", S),
            ("https://h.example.com:notaport/x", S),
            (123, S),
        ],
    )
    def test_credentials_read_as_the_placeholder(self, url, shown):
        assert mask_url(url) == shown
        # Masking a masked URL changes nothing.
        assert mask_url(shown) == shown

    @pytest.mark.parametrize(
        "url",
        [
            None,
            "",
            "http://mcp/server-a",
            "redis.example.com:6379",
            "https://h.example.com/x?mode=fast&page=2",
            "https://hooks.slack.com/services/",
        ],
    )
    def test_urls_without_credentials_are_unchanged(self, url):
        assert mask_url(url) == url


# ---------------------------------------------------------------------------
# Each kind of credential
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(("section", "path", "shown", "moved", "new"), CASES)
class TestEachCredential:
    def test_viewer_reads_the_placeholder(
        self,
        organization,
        viewer_client,
        healthy_gateway,
        section,
        path,
        shown,
        moved,
        new,
    ):
        _config(organization)

        config = viewer_client.get(GATEWAY_CONFIG)
        active = viewer_client.get(ACTIVE)

        for response in (config, active):
            assert response.status_code == 200, response.data
            assert _at(response.data["result"][section], path) == shown
            body = _body(response)
            for secret in SECRETS:
                assert secret not in body

    def test_saving_the_read_section_keeps_the_credential(
        self,
        organization,
        auth_client,
        gateway_push,
        public_dns,
        section,
        path,
        shown,
        moved,
        new,
    ):
        _config(organization)
        read = auth_client.get(ACTIVE).data["result"][section]

        response = auth_client.post(UPDATE_CONFIG, {section: read}, format="json")

        assert response.status_code == 200, response.data
        saved = getattr(_active(organization), section)
        assert _at(saved, path) == _at(_stored()[section], path)
        assert _versions(organization) == 2

    def test_placeholder_with_a_new_destination_is_refused(
        self,
        organization,
        auth_client,
        gateway_push,
        public_dns,
        section,
        path,
        shown,
        moved,
        new,
    ):
        before = _config(organization)
        read = auth_client.get(ACTIVE).data["result"][section]
        for place, value in moved:
            _set(read, place, value)

        response = auth_client.post(UPDATE_CONFIG, {section: read}, format="json")

        assert response.status_code == 400
        # An audit sink is matched by its address, so a moved sink matches no
        # stored one and has nothing to keep; every other entry is matched
        # and refused for its changed destination. Either way the credential
        # is to be entered again.
        assert "Enter the credential again" in json.dumps(response.data)
        active = _active(organization)
        assert active.pk == before.pk
        assert getattr(active, section) == _stored()[section]
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_new_credential_with_a_new_destination_is_saved(
        self,
        organization,
        auth_client,
        gateway_push,
        public_dns,
        section,
        path,
        shown,
        moved,
        new,
    ):
        _config(organization)
        read = auth_client.get(ACTIVE).data["result"][section]
        sent = dict(moved)
        sent.update(new)
        for place, value in sent.items():
            _set(read, place, value)

        response = auth_client.post(UPDATE_CONFIG, {section: read}, format="json")

        assert response.status_code == 200, response.data
        saved = getattr(_active(organization), section)
        for place, value in sent.items():
            assert _at(saved, place) == value


@pytest.mark.integration
@pytest.mark.api
def test_new_version_from_the_read_config_keeps_every_credential(
    organization, auth_client, org_config_push, public_dns
):
    _config(organization)
    read = auth_client.get(ACTIVE).data["result"]
    sections = ("mcp", "a2a", "cache", "alerting", "audit")

    response = auth_client.post(
        ORG_CONFIGS, {section: read[section] for section in sections}, format="json"
    )

    assert response.status_code == 200, response.data
    active = _active(organization)
    assert active.version == 2
    stored = _stored()
    for case in CASES:
        section, path = case.values[0], case.values[1]
        assert _at(getattr(active, section), path) == _at(stored[section], path)
    body = _body(response)
    for secret in SECRETS:
        assert secret not in body


# ---------------------------------------------------------------------------
# Identity, managed models and capability tools
# ---------------------------------------------------------------------------

IDP_SECRET = "test-idp-secret-1"
UPSTREAM_KEY = "test-upstream-key-1"
TOOL_KEY = "test-tool-key-1"
TOOL_HEADER = "test-tool-header-1"
V2_SECRETS = (IDP_SECRET, UPSTREAM_KEY, TOOL_KEY, TOOL_HEADER)


def _v2_stored(number=1):
    return {
        "identity": {
            "require_human_sponsor": True,
            "idp": {
                "issuer": "https://idp.example.com",
                "token_endpoint": "https://idp.example.com/oauth/token",
                "client_id": "test-client-1",
                "client_secret": f"test-idp-secret-{number}",
            },
        },
        "managed_models": {
            "enabled": True,
            "upstream_keys": {
                "openrouter": {
                    "api_key": f"test-upstream-key-{number}",
                    "key_hash": "test-hash-1",
                },
            },
        },
        "tools": {
            "capabilities": {
                "search": {
                    "providers": ["exa"],
                    "defaults": {"api_key": f"test-tool-key-{number}", "limit": 5},
                    "pinned": {
                        "provider": "exa",
                        "headers": {"X-Tool": f"test-tool-header-{number}"},
                    },
                },
            },
        },
    }


# section, where the credential is, its stored value, a target change, and a
# new value.
V2_CASES = [
    pytest.param(
        "identity",
        ("idp", "client_secret"),
        IDP_SECRET,
        (("idp", "token_endpoint"), "https://idp-2.example.com/oauth/token"),
        "test-idp-secret-2",
        id="identity-idp-client-secret",
    ),
    pytest.param(
        "managed_models",
        ("upstream_keys", "openrouter", "api_key"),
        UPSTREAM_KEY,
        (("upstream_keys", "openrouter", "key_hash"), "test-hash-2"),
        "test-upstream-key-2",
        id="managed-upstream-key",
    ),
    pytest.param(
        "tools",
        ("capabilities", "search", "defaults", "api_key"),
        TOOL_KEY,
        (("capabilities", "search", "providers"), ["tavily"]),
        "test-tool-key-2",
        id="tools-default-api-key",
    ),
    pytest.param(
        "tools",
        ("capabilities", "search", "pinned", "headers", "X-Tool"),
        TOOL_HEADER,
        (("capabilities", "search", "pinned", "provider"), "tavily"),
        "test-tool-header-2",
        id="tools-pinned-header",
    ),
]


@pytest.mark.parametrize(("section", "path", "stored", "moved", "new"), V2_CASES)
class TestV2SectionCredential:
    """What both save views run for these sections: the read mask, and the
    restore of a placeholder sent back."""

    def test_read_shows_the_placeholder(self, section, path, stored, moved, new):
        masked = mask_org_config_secrets(section, _v2_stored()[section])

        assert _at(masked, path) == S
        for secret in V2_SECRETS:
            assert secret not in json.dumps(masked)

    def test_placeholder_sent_back_keeps_the_stored_value(
        self, section, path, stored, moved, new
    ):
        saved = _v2_stored()[section]

        restored = restore_org_config_secrets(
            section, mask_org_config_secrets(section, saved), saved
        )

        assert restored == saved

    def test_new_value_replaces_the_stored_one(self, section, path, stored, moved, new):
        saved = _v2_stored()[section]
        sent = mask_org_config_secrets(section, saved)
        _set(sent, path, new)

        restored = restore_org_config_secrets(section, sent, saved)

        assert _at(restored, path) == new
        assert stored not in json.dumps(restored)

    def test_new_value_with_a_new_target_is_kept(
        self, section, path, stored, moved, new
    ):
        saved = _v2_stored()[section]
        sent = copy.deepcopy(saved)
        _set(sent, *moved)
        _set(sent, path, new)

        restored = restore_org_config_secrets(section, sent, saved)

        assert _at(restored, path) == new
        assert _at(restored, moved[0]) == moved[1]

    def test_placeholder_with_a_changed_target_is_refused(
        self, section, path, stored, moved, new
    ):
        saved = _v2_stored()[section]
        sent = mask_org_config_secrets(section, saved)
        _set(sent, *moved)

        with pytest.raises(OrgConfigSecretTargetChanged) as refusal:
            restore_org_config_secrets(section, sent, saved)
        assert stored not in str(refusal.value)

    def test_placeholder_with_nothing_stored_is_refused(
        self, section, path, stored, moved, new
    ):
        sent = mask_org_config_secrets(section, _v2_stored()[section])

        with pytest.raises(OrgConfigSecretMissing):
            restore_org_config_secrets(section, sent, None)


def _v2_secrets(*numbers):
    return [secret[:-1] + str(number) for number in numbers for secret in V2_SECRETS]


@pytest.mark.integration
@pytest.mark.api
def test_v2_sections_read_as_the_placeholder_on_every_read(
    organization, viewer_client, healthy_gateway
):
    first = _config(organization, 1, False, **_v2_stored(1))
    second = _config(organization, 2, True, **_v2_stored(2))

    responses = [
        viewer_client.get(GATEWAY_CONFIG),
        viewer_client.get(ACTIVE),
        viewer_client.get(ORG_CONFIGS),
        viewer_client.get(f"{ORG_CONFIGS}{first.id}/"),
        viewer_client.get(f"{ORG_CONFIGS}{second.id}/diff/?compare_to={first.id}"),
    ]

    for response in responses:
        assert response.status_code == 200, response.data
        body = _body(response)
        for secret in _v2_secrets(1, 2):
            assert secret not in body
    active = responses[1].data["result"]
    for case in V2_CASES:
        section, path = case.values[0], case.values[1]
        assert _at(active[section], path) == S
    diff = responses[4].data["result"]
    for section in ("identity", "managed_models", "tools"):
        assert diff[section]["credentials_changed"] is True
        assert diff[section]["changed"] == {}


@pytest.mark.integration
@pytest.mark.api
def test_new_version_from_the_read_config_keeps_the_v2_credentials(
    organization, auth_client, org_config_push, public_dns
):
    _config(organization, **_v2_stored())
    read = auth_client.get(ACTIVE).data["result"]
    sent = {section: read[section] for section in _v2_stored()}
    for secret in V2_SECRETS:
        assert secret not in json.dumps(sent)

    response = auth_client.post(ORG_CONFIGS, sent, format="json")

    assert response.status_code == 200, response.data
    active = _active(organization)
    assert active.version == 2
    for section, value in _v2_stored().items():
        assert getattr(active, section) == value
    body = _body(response)
    for secret in V2_SECRETS:
        assert secret not in body


def _masked_v2_sections():
    return {
        section: mask_org_config_secrets(section, value)
        for section, value in _v2_stored().items()
    }


@pytest.mark.integration
@pytest.mark.api
def test_gateway_patch_takes_none_of_the_v2_sections(
    organization, auth_client, gateway_push
):
    before = _config(organization, **_v2_stored())

    for section, value in _masked_v2_sections().items():
        response = auth_client.post(UPDATE_CONFIG, {section: value}, format="json")

        assert response.status_code == 400
    active = _active(organization)
    assert active.pk == before.pk
    for section, value in _v2_stored().items():
        assert getattr(active, section) == value
    gateway_push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
def test_another_organizations_v2_credentials_are_out_of_reach(
    organization, auth_client, org_config_push
):
    foreign = Organization.objects.create(name="Registry Foreign Org")
    theirs = _config(foreign, **_v2_stored())
    ours = _config(organization, identity={"require_human_sponsor": False})

    refused = [
        auth_client.get(f"{ORG_CONFIGS}{theirs.id}/"),
        auth_client.get(f"{ORG_CONFIGS}{theirs.id}/diff/?compare_to={ours.id}"),
        auth_client.get(f"{ORG_CONFIGS}{ours.id}/diff/?compare_to={theirs.id}"),
        auth_client.post(f"{ORG_CONFIGS}{theirs.id}/activate/"),
    ]
    listed = auth_client.get(ORG_CONFIGS)

    for response in refused:
        assert response.status_code in (400, 404), response.status_code
    for response in (*refused, listed):
        body = _body(response)
        for secret in V2_SECRETS:
            assert secret not in body
    assert listed.status_code == 200, listed.data
    assert [row["id"] for row in listed.data["result"]] == [str(ours.id)]
    theirs.refresh_from_db()
    assert theirs.is_active
    assert theirs.identity == _v2_stored()["identity"]
    assert _active(organization).pk == ours.pk
    # A placeholder sent for our organization never takes their value.
    with pytest.raises(OrgConfigSecretMissing):
        restore_org_config_secrets(
            "identity",
            mask_org_config_secrets("identity", theirs.identity),
            _active(organization).identity,
        )


# ---------------------------------------------------------------------------
# Version diff
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
def test_diff_marks_a_credential_that_changed_where_reads_match(
    organization, viewer_client
):
    older = _config(organization, version=1, is_active=False)
    rotated = _stored()
    rotated["cache"]["redis"]["password"] = "test-redis-password-2"
    config = _config(organization, version=2, **rotated)

    response = viewer_client.get(
        f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
    )

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["cache"]["credentials_changed"] is True
    assert result["cache"]["changed"] == {}
    for section in ("a2a", "alerting", "audit"):
        assert "credentials_changed" not in result[section]
    assert result["mcp"]["changed"] == {}
    body = _body(response)
    for secret in (*SECRETS, "test-redis-password-2"):
        assert secret not in body


@pytest.mark.integration
@pytest.mark.api
def test_diff_shows_a_changed_destination_without_its_credentials(
    organization, viewer_client
):
    older = _config(organization, version=1, is_active=False)
    moved = _stored()
    moved["a2a"]["agents"]["agent-user"]["url"] = (
        "https://test-url-user-1:test-url-pass-1@elsewhere.example.com/agent"
    )
    config = _config(organization, version=2, **moved)

    response = viewer_client.get(
        f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
    )

    assert response.status_code == 200, response.data
    changed = response.data["result"]["a2a"]["changed"]["agents"]
    agent = changed["new"]["agent-user"]
    assert agent["url"] == f"https://{S}@elsewhere.example.com/agent"
    body = _body(response)
    for secret in SECRETS:
        assert secret not in body


@pytest.mark.integration
@pytest.mark.api
def test_mcp_diff_shows_a_moved_url_without_its_credentials(
    organization, viewer_client
):
    older = _config(organization, version=1, is_active=False)
    moved = _stored()
    moved["mcp"]["servers"]["mcp-user"]["url"] = (
        f"https://{MCP_URL_USER}:{MCP_URL_PASS}@elsewhere.example.com/mcp"
    )
    config = _config(organization, version=2, **moved)

    response = viewer_client.get(
        f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
    )

    assert response.status_code == 200, response.data
    servers = response.data["result"]["mcp"]["changed"]["servers"]
    assert servers["old"]["mcp-user"]["url"] == f"https://{S}@mcp.example.com/mcp"
    assert servers["new"]["mcp-user"]["url"] == f"https://{S}@elsewhere.example.com/mcp"
    body = _body(response)
    for secret in SECRETS:
        assert secret not in body


@pytest.mark.integration
@pytest.mark.api
def test_mcp_diff_marks_a_url_credential_that_changed_where_reads_match(
    organization, viewer_client
):
    older = _config(organization, version=1, is_active=False)
    rotated = _stored()
    rotated["mcp"]["servers"]["mcp-query"]["url"] = MCP_QUERY_URL.replace(
        MCP_URL_KEY, "test-mcp-key-2"
    )
    config = _config(organization, version=2, **rotated)

    response = viewer_client.get(
        f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
    )

    assert response.status_code == 200, response.data
    servers = response.data["result"]["mcp"]["changed"]["servers"]
    # As a changed token shows: the change, never either value.
    assert servers["new"]["mcp-query"]["url"] == MCP_CREDENTIAL_CHANGED
    assert servers["old"]["mcp-query"]["url"] == (
        f"https://mcp.example.com/sse?api_key={S}&mode=fast"
    )
    assert servers["new"]["mcp-user"] == servers["old"]["mcp-user"]
    body = _body(response)
    for secret in (*SECRETS, "test-mcp-key-2"):
        assert secret not in body


# ---------------------------------------------------------------------------
# Every credential field of a masked contract section is masked
# ---------------------------------------------------------------------------

CONTRACT_MARKER = "test-contract-marker-1"


def _unwrap(annotation):
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        args = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _is_model(annotation):
    return (
        typing.get_origin(annotation) is None
        and isinstance(annotation, type)
        and issubclass(annotation, BaseModel)
    )


def _spellings(name, field):
    alias = field.validation_alias
    choices = getattr(alias, "choices", ()) if alias is not None else ()
    return dict.fromkeys([name, *(c for c in choices if isinstance(c, str))])


def _marker_value(annotation):
    origin = typing.get_origin(annotation)
    if origin is list:
        return [CONTRACT_MARKER]
    if origin is dict:
        return {"X-Marker": CONTRACT_MARKER}
    return CONTRACT_MARKER


# Field names that hold a credential, kept apart from the masker's own name
# rule, so this guard checks that rule instead of reusing it.
CREDENTIAL_FIELDS = frozenset(
    {
        "password",
        "secret",
        "token",
        "key",
        "api_key",
        "access_key_id",
        "secret_access_key",
        "session_token",
        "sas_token",
        "connection_string",
        "credentials_file",
        "service_account_json",
        "private_key",
        "client_secret",
        "access_token",
        "refresh_token",
        "bearer_token",
        "auth_token",
        "dsn",
        "headers",
    }
)

# Credentials an open settings map can hold.
CHECK_SETTING_CREDENTIALS = ("api_key", "token", "client_secret", "password")


def _credential_fields(model, path=()):
    """(path, value) for each credential field reachable from ``model``."""
    for name, field in model.model_fields.items():
        annotation = _unwrap(field.annotation)
        origin = typing.get_origin(annotation)
        args = typing.get_args(annotation)
        if origin is dict and _is_model(_unwrap(args[1])):
            yield from _credential_fields(_unwrap(args[1]), (*path, name, "entry-1"))
        elif origin is list and _is_model(_unwrap(args[0])):
            yield from _credential_fields(_unwrap(args[0]), (*path, name, 0))
        elif _is_model(annotation):
            yield from _credential_fields(annotation, (*path, name))
        elif origin is dict and args[1] is typing.Any:
            # An open settings map.
            for credential in CHECK_SETTING_CREDENTIALS:
                yield (*path, name, credential), CONTRACT_MARKER
            yield (*path, name, "headers"), {"X-Marker": CONTRACT_MARKER}
        elif name in CREDENTIAL_FIELDS:
            for spelling in _spellings(name, field):
                yield (*path, spelling), _marker_value(annotation)


def _nested(path, value):
    for key in reversed(path):
        value = [value] if isinstance(key, int) else {key: value}
    return value


def _rebuild_contract_models():
    # A model that names one defined after it resolves that name on rebuild.
    for model in vars(gateway_admin).values():
        if _is_model(model) and model.__module__ == gateway_admin.__name__:
            model.model_rebuild()


_rebuild_contract_models()

# The org config sections whose credentials reads mask: MCP, shared with
# agentcc.mcp_settings, and those only the registry masks.
_STORED_ORG_CONFIG_SECTIONS = {f.name for f in AgentccOrgConfig._meta.get_fields()}

CONTRACT_SECTIONS = [
    section
    for section, field in gateway_admin.OrgConfig.model_fields.items()
    if section in _STORED_ORG_CONFIG_SECTIONS and _is_model(_unwrap(field.annotation))
]

CONTRACT_FIELDS = [
    pytest.param(section, path, value, id=".".join(map(str, (section, *path))))
    for section in CONTRACT_SECTIONS
    for path, value in _credential_fields(
        _unwrap(gateway_admin.OrgConfig.model_fields[section].annotation)
    )
]


def test_contract_names_credentials_in_these_sections():
    sections = {param.values[0] for param in CONTRACT_FIELDS}
    assert sections == {
        "mcp",
        "a2a",
        "cache",
        "alerting",
        "audit",
        "guardrails",
        "routing",
        "identity",
        "managed_models",
        "tools",
    }


@pytest.mark.parametrize(("section", "path", "value"), CONTRACT_FIELDS)
def test_contract_credential_fields_read_as_the_placeholder(section, path, value):
    config = AgentccOrgConfig(**{section: _nested(path, value)})

    data = AgentccOrgConfigSerializer(config).data

    assert CONTRACT_MARKER not in json.dumps(data[section])


@pytest.mark.parametrize(
    "header", ["GITHUB_TOKEN", "X-Token", "PRIVATE-TOKEN", "Cookie", "X-Custom"]
)
@pytest.mark.parametrize(
    ("section", "key"), [("alerting", "channels"), ("audit", "sinks")]
)
def test_every_header_value_reads_as_the_placeholder(section, key, header):
    entry = {
        "type": "webhook",
        "url": "https://hook.example.com/x",
        "headers": {header: "test-header-value-1"},
    }
    config = AgentccOrgConfig(**{section: {key: [entry]}})

    data = AgentccOrgConfigSerializer(config).data

    assert data[section][key][0]["headers"] == {header: S}


# ---------------------------------------------------------------------------
# Every version a list or diff returns
# ---------------------------------------------------------------------------


def _version_sections(number):
    text = json.dumps(_stored())
    for secret in SECRETS:
        text = text.replace(secret, f"{secret[:-1]}{number}")
    return json.loads(text)


def _version_secrets(number):
    return [f"{secret[:-1]}{number}" for secret in SECRETS]


@pytest.mark.integration
@pytest.mark.api
def test_alerting_secret_fields_are_masked_on_reads_and_diffs(
    organization, auth_client, gateway_push, public_dns
):
    first_secret = "test-signing-secret-1"
    first_key = "test-routing-key-1"
    second_secret = "test-signing-secret-2"
    second_key = "test-routing-key-2"

    def alerting(secret, key):
        return {
            "enabled": True,
            "channels": [
                {
                    "name": "pager",
                    "type": "pagerduty",
                    "url": "https://events.pagerduty.com/v2/enqueue",
                    "signing_secret": secret,
                    "routing_key": key,
                }
            ],
        }

    first = _config(
        organization,
        1,
        True,
        alerting=alerting(first_secret, first_key),
    )
    saved = auth_client.post(
        UPDATE_CONFIG,
        {"alerting": alerting(second_secret, second_key)},
        format="json",
    )
    assert saved.status_code == 200, saved.data
    second = _active(organization)
    listed = auth_client.get(ORG_CONFIGS)
    diff = auth_client.get(f"{ORG_CONFIGS}{second.id}/diff/?compare_to={first.id}")

    for response in (listed, diff):
        assert response.status_code == 200, response.data
        body = _body(response)
        for value in (first_secret, first_key, second_secret, second_key):
            assert value not in body
    active = auth_client.get(ACTIVE)
    assert active.data["result"]["alerting"]["channels"][0]["signing_secret"] == S
    assert active.data["result"]["alerting"]["channels"][0]["routing_key"] == S


def test_alerting_secret_fields_can_rotate_with_url_kept():
    stored = {
        "enabled": True,
        "channels": [
            {
                "name": "pager",
                "type": "webhook",
                "url": "https://alerts.example/hook",
                "headers": {"Authorization": "old-header"},
                "signing_secret": "old-signing-secret",
                "routing_key": "old-routing-key",
            }
        ],
    }
    incoming = mask_org_config_secrets("alerting", stored)
    assert incoming["channels"][0]["headers"]["Authorization"] == S
    incoming["channels"][0]["signing_secret"] = "new-signing-secret"
    incoming["channels"][0]["routing_key"] = "new-routing-key"
    restored = restore_org_config_secrets("alerting", incoming, stored)
    assert restored["channels"][0]["signing_secret"] == "new-signing-secret"
    assert restored["channels"][0]["routing_key"] == "new-routing-key"
    assert restored["channels"][0]["headers"]["Authorization"] == "old-header"

    camel = {
        "enabled": True,
        "channels": [
            {
                "name": "camel",
                "type": "webhook",
                "url": "https://alerts.example/hook",
                "signingSecret": "camel-signing-secret",
                "routingKey": "camel-routing-key",
            }
        ],
    }
    masked = mask_org_config_secrets("alerting", camel)
    assert masked["channels"][0]["signingSecret"] == S
    assert masked["channels"][0]["routingKey"] == S


@pytest.mark.integration
@pytest.mark.api
def test_viewer_reads_no_credential_of_any_version(organization, viewer_client):
    first = _config(organization, 1, False, **_version_sections(1))
    _config(organization, 2, False, **_version_sections(2))
    third = _config(organization, 3, True, **_version_sections(3))
    every_secret = [secret for n in (1, 2, 3) for secret in _version_secrets(n)]

    listed = viewer_client.get(ORG_CONFIGS)
    diff = viewer_client.get(f"{ORG_CONFIGS}{third.id}/diff/?compare_to={first.id}")

    for response in (listed, diff):
        assert response.status_code == 200, response.data
        body = _body(response)
        for secret in every_secret:
            assert secret not in body
    assert len(listed.data["result"]) == 3
    result = diff.data["result"]
    for section in ("a2a", "cache", "alerting", "audit"):
        assert result[section]["credentials_changed"] is True
        assert result[section]["changed"] == {}
    # The MCP diff marks each changed URL credential in place, as it does a
    # changed token.
    servers = result["mcp"]["changed"]["servers"]["new"]
    assert servers["mcp-user"]["url"] == MCP_CREDENTIAL_CHANGED
    assert servers["mcp-query"]["url"] == MCP_CREDENTIAL_CHANGED


# ---------------------------------------------------------------------------
# Control characters and error answers
# ---------------------------------------------------------------------------

ERROR_MARKER = "test-error-marker-1"
# What a failing database or gateway call could say: the marker and a
# stored credential.
ERROR_TEXT = f"value {REDIS_PASSWORD} {ERROR_MARKER} refused"
NUL = "\x00"


def _assert_fixed_answer(response, message, *loggers):
    assert response.status_code == 400
    assert response.json()["message"] == message
    body = _body(response)
    for text in (ERROR_MARKER, *SECRETS):
        assert text not in body
    for logger in loggers:
        assert ERROR_MARKER not in str(logger.mock_calls)
        assert REDIS_PASSWORD not in str(logger.mock_calls)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("path", "body", "section"),
    [
        (
            UPDATE_CONFIG,
            {"a2a": {"agents": {"agent-query": {"url": f"https://a.ex/{NUL}"}}}},
            "a2a",
        ),
        (
            UPDATE_CONFIG,
            {"cache": {"redis": {"password": f"test-{NUL}"}}},
            "cache",
        ),
        (
            ORG_CONFIGS,
            {"a2a": {"agents": {"agent-query": {"url": f"https://a.ex/{NUL}"}}}},
            "a2a",
        ),
    ],
)
def test_control_character_is_refused_before_credentials_are_put_back(
    organization, auth_client, gateway_push, org_config_push, path, body, section
):
    _config(organization)

    response = auth_client.post(path, body, format="json")

    assert response.status_code == 400
    message = response.json()["message"]
    assert message.startswith(f"{section} holds a control character.")
    text = _body(response)
    for secret in SECRETS:
        assert secret not in text
    assert _versions(organization) == 1
    gateway_push.assert_not_called()
    org_config_push.assert_not_called()


# A moved MCP URL holding a placeholder and a NUL.
MOVED_NUL_URL = f"https://{S}@elsewhere.example.com/{NUL}"


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("path", "body", "what"),
    [
        (
            UPDATE_CONFIG,
            {"mcp": {"servers": {"mcp-user": {"url": MOVED_NUL_URL}}}},
            "mcp",
        ),
        (
            UPDATE_MCP_SERVER,
            {"server_id": "mcp-user", "config": {"url": MOVED_NUL_URL}},
            "mcp.servers.mcp-user",
        ),
        (
            ORG_CONFIGS,
            {"mcp": {"servers": {"mcp-user": {"url": MOVED_NUL_URL}}}},
            "mcp",
        ),
    ],
)
def test_mcp_text_check_runs_before_url_credentials_are_put_back(
    organization, auth_client, gateway_push, org_config_push, path, body, what
):
    # The moved URL alone is refused as a new address for its placeholder;
    # the NUL is refused first, in agentcc.mcp_settings's words.
    _config(organization)

    response = auth_client.post(path, body, format="json")

    assert response.status_code == 400
    message = response.json()["message"]
    assert message.startswith(f"{what} cannot hold a NUL character")
    assert "Enter the credential again" not in message
    text = _body(response)
    for secret in SECRETS:
        assert secret not in text
    assert _versions(organization) == 1
    gateway_push.assert_not_called()
    org_config_push.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        (UPDATE_CONFIG, {"cache": {"enabled": True}}, DB_SAVE_FAILED),
        (f"{GATEWAY}remove-mcp-server/", {"server_id": "mcp-user"}, SAVE_FAILED),
        (
            f"{GATEWAY}toggle-guardrail/",
            {"name": "pii-detection", "enabled": False},
            SAVE_FAILED,
        ),
        (
            UPDATE_GUARDRAIL,
            {"name": "pii-detection", "config": {"enabled": False}},
            SAVE_FAILED,
        ),
        (f"{GATEWAY}remove-budget/", {"level": "teams"}, SAVE_FAILED),
    ],
)
def test_gateway_save_error_is_not_repeated(
    organization, auth_client, gateway_push, public_dns, path, body, message
):
    _config(organization)

    with (
        patch.object(AgentccOrgConfig, "save", side_effect=DataError(ERROR_TEXT)),
        patch("agentcc.views.gateway.logger") as logger,
    ):
        response = auth_client.post(path, body, format="json")

    _assert_fixed_answer(response, message, logger)
    assert _versions(organization) == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("action", "message"),
    [("create", DB_SAVE_FAILED), ("activate", SAVE_FAILED), ("destroy", SAVE_FAILED)],
)
def test_org_config_save_error_is_not_repeated(
    organization, auth_client, org_config_push, public_dns, action, message
):
    older = _config(organization, 1, False)
    _config(organization, 2, True)

    with (
        patch.object(AgentccOrgConfig, "save", side_effect=DataError(ERROR_TEXT)),
        patch("agentcc.views.org_config.logger") as logger,
    ):
        if action == "create":
            response = auth_client.post(
                ORG_CONFIGS, {"cache": {"enabled": True}}, format="json"
            )
        elif action == "activate":
            response = auth_client.post(f"{ORG_CONFIGS}{older.id}/activate/")
        else:
            response = auth_client.delete(f"{ORG_CONFIGS}{older.id}/")

    _assert_fixed_answer(response, message, logger)
    assert _active(organization).version == 2


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("path", [GATEWAY_CONFIG, ORG_CONFIGS, ACTIVE])
def test_read_error_is_not_repeated(organization, auth_client, healthy_gateway, path):
    _config(organization)
    failing = RuntimeError(ERROR_TEXT)

    with (
        patch.object(
            AgentccOrgConfigSerializer, "to_representation", side_effect=failing
        ),
        patch("agentcc.views.gateway.logger") as gateway_logger,
        patch("agentcc.views.org_config.logger") as org_config_logger,
    ):
        response = auth_client.get(path)

    _assert_fixed_answer(response, READ_FAILED, gateway_logger, org_config_logger)


@pytest.mark.integration
@pytest.mark.api
def test_diff_error_is_not_repeated(organization, auth_client):
    older = _config(organization, 1, False)
    config = _config(organization, 2, True)

    with (
        patch(
            "agentcc.views.org_config._masked_diff",
            side_effect=RuntimeError(ERROR_TEXT),
        ),
        patch("agentcc.views.org_config.logger") as logger,
    ):
        response = auth_client.get(
            f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
        )

    _assert_fixed_answer(response, READ_FAILED, logger)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("method", "path", "body", "message", "error"),
    [
        ("get", "/agentcc/gateways/", None, READ_FAILED, RuntimeError),
        ("get", f"{GATEWAY}providers/", None, READ_FAILED, RuntimeError),
        ("get", f"{GATEWAY}providers/", None, READ_FAILED, GatewayClientError),
        (
            "post",
            f"{GATEWAY}submit-batch/",
            {"requests": [{"model": "m"}]},
            GATEWAY_FAILED,
            GatewayClientError,
        ),
        (
            "get",
            f"{GATEWAY}get-batch/?batch_id=batch-0123456789abcdef0123456789abcdef",
            None,
            GATEWAY_FAILED,
            GatewayClientError,
        ),
        (
            "post",
            f"{GATEWAY}test-playground/",
            {"prompt": "hello"},
            GATEWAY_FAILED,
            RuntimeError,
        ),
    ],
)
def test_gateway_error_is_not_repeated(
    organization, auth_client, method, path, body, message, error
):
    _config(organization)
    # Batch submission is off on this deployment unless turned on; the
    # submit-batch row turns it on so the request reaches the gateway client.
    submission_on = (
        patch(
            "agentcc.views.gateway.console_batch_submission_available",
            return_value=True,
        )
        if path.endswith("submit-batch/")
        else nullcontext()
    )

    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            side_effect=error(ERROR_TEXT),
        ),
        patch("agentcc.views.gateway.logger") as logger,
        submission_on,
    ):
        if method == "get":
            response = auth_client.get(path)
        else:
            response = auth_client.post(path, body, format="json")

    _assert_fixed_answer(response, message, logger)


@pytest.mark.integration
@pytest.mark.api
def test_remove_provider_error_is_not_repeated(organization, auth_client):
    with (
        patch(
            "agentcc.views.gateway._providers_in_scope",
            side_effect=RuntimeError(ERROR_TEXT),
        ),
        patch("agentcc.views.gateway.logger") as logger,
    ):
        response = auth_client.post(
            f"{GATEWAY}remove-provider/", {"name": "openai"}, format="json"
        )

    _assert_fixed_answer(response, SAVE_FAILED, logger)


def test_control_character_in_a_key_is_refused():
    sinks = {"sinks": [{"type": "webhook", "headers": {f"X-Token{NUL}": "v"}}]}

    with pytest.raises(OrgConfigTextRefused):
        refuse_control_characters("audit", sinks)


# ---------------------------------------------------------------------------
# Azure cache connection strings
# ---------------------------------------------------------------------------

AZURE_CONNECTION = "BlobEndpoint=https://store.example.com/;SharedAccessSignature=x"


def test_azure_placeholders_are_kept_with_the_same_connection_string():
    stored = {
        "container": "test-container",
        "connection_string": AZURE_CONNECTION,
        "sas_token": AZURE_SAS,
    }
    incoming = {"container": "test-container", "connection_string": S, "sas_token": S}

    restored = restore_entry_secrets("cache", None, incoming, stored, ("azure_blob",))

    assert restored == stored


def test_azure_sas_placeholder_with_a_new_connection_string_is_refused():
    stored = {
        "container": "test-container",
        "connection_string": AZURE_CONNECTION,
        "sas_token": AZURE_SAS,
    }
    incoming = {
        "container": "test-container",
        "connection_string": "BlobEndpoint=https://elsewhere.example.com/",
        "sas_token": S,
    }

    with pytest.raises(OrgConfigSecretTargetChanged):
        restore_entry_secrets("cache", None, incoming, stored, ("azure_blob",))


# ---------------------------------------------------------------------------
# Each target of each entry
# ---------------------------------------------------------------------------

# A target the entry does not hold.
UNSET = object()
STORED_URL = "https://store.example.com/v1"
MOVED_URL = "https://store-2.example.com/v1"
REDIS_1 = "redis-1.example.com:6379"
REDIS_2 = "redis-2.example.com:6379"
AZURE_MOVED = "BlobEndpoint=https://elsewhere.example.com/"

# Where each entry holds its credential, as a dotted path, and the stored
# value: one for each collection of the registry but MCP servers.
ENTRY_CREDENTIALS = {
    ("a2a", "agents"): ("auth.token", "test-a2a-token-1"),
    ("cache", "redis"): ("password", REDIS_PASSWORD),
    ("cache", "s3"): ("secret_access_key", S3_SECRET),
    ("cache", "azure_blob"): ("sas_token", AZURE_SAS),
    ("cache", "azureBlob"): ("sasToken", AZURE_SAS),
    ("cache", "gcs"): ("credentials_file", "test-gcs-credentials-1"),
    ("cache", "semantic.qdrant"): ("api_key", QDRANT_KEY),
    ("cache", "semantic.weaviate"): ("api_key", "test-weaviate-key-1"),
    ("cache", "semantic.pinecone"): ("api_key", "test-pinecone-key-1"),
    ("alerting", "channels"): ("headers.Authorization", f"Bearer {CHANNEL_HEADER}"),
    ("audit", "sinks"): ("headers.X-Audit-Token", AUDIT_HEADER),
    ("identity", "idp"): ("client_secret", "test-idp-secret-1"),
    ("managed_models", "upstream_keys"): ("api_key", "test-upstream-key-1"),
    ("managed_models", "upstreamKeys"): ("apiKey", "test-upstream-key-1"),
    ("tools", "capabilities"): ("pinned.api_key", "test-tool-key-1"),
}
# What an entry of a collection added later holds.
NEW_CREDENTIAL = ("password", "test-new-credential-1")

# A target change sent with the credential as the placeholder, which is
# refused: the section, the collection and the target (dotted paths), the
# target's stored value and the one sent, and a note for the case id.
CHANGED_TARGETS = [
    ("a2a", "agents", "url", STORED_URL, MOVED_URL),
    ("a2a", "agents", "auth.type", "bearer", "api_key"),
    ("a2a", "agents", "auth.type", UNSET, "bearer", "from-unset"),
    ("a2a", "agents", "auth.header", "Authorization", "X-Other-Header"),
    ("cache", "redis", "address", REDIS_1, REDIS_2),
    ("cache", "redis", "addresses", [REDIS_1, REDIS_2], [REDIS_2, REDIS_1], "reorder"),
    ("cache", "redis", "addresses", [REDIS_1], [REDIS_1, REDIS_2], "extend"),
    ("cache", "redis", "mode", "single", "cluster"),
    ("cache", "redis", "mode", UNSET, "cluster", "from-unset"),
    ("cache", "redis", "tls", False, True),
    ("cache", "redis", "tls", UNSET, True, "from-unset"),
    ("cache", "s3", "bucket", "test-bucket", "other-bucket"),
    ("cache", "s3", "region", "us-east-1", "eu-west-1"),
    ("cache", "s3", "endpoint", STORED_URL, MOVED_URL),
    ("cache", "azure_blob", "container", "test-container", "other-container"),
    ("cache", "azure_blob", "connection_string", AZURE_CONNECTION, AZURE_MOVED),
    ("cache", "azure_blob", "connectionString", AZURE_CONNECTION, AZURE_MOVED),
    ("cache", "azureBlob", "container", "test-container", "other-container"),
    ("cache", "azureBlob", "connection_string", AZURE_CONNECTION, AZURE_MOVED),
    ("cache", "azureBlob", "connectionString", AZURE_CONNECTION, AZURE_MOVED),
    ("cache", "gcs", "bucket", "test-bucket", "other-bucket"),
    ("cache", "gcs", "project", "test-project", "other-project"),
    ("cache", "semantic.qdrant", "url", STORED_URL, MOVED_URL),
    ("cache", "semantic.weaviate", "url", STORED_URL, MOVED_URL),
    ("cache", "semantic.pinecone", "url", STORED_URL, MOVED_URL),
    ("alerting", "channels", "type", "webhook", "slack"),
    ("alerting", "channels", "type", UNSET, "slack", "from-unset"),
    ("alerting", "channels", "url", STORED_URL, MOVED_URL),
    ("audit", "sinks", "type", "webhook", "file"),
    ("audit", "sinks", "type", UNSET, "webhook", "from-unset"),
    ("audit", "sinks", "url", STORED_URL, MOVED_URL),
    ("audit", "sinks", "path", "/var/log/test-audit.log", "/var/log/other.log"),
    ("identity", "idp", "issuer", STORED_URL, MOVED_URL),
    ("identity", "idp", "token_endpoint", STORED_URL, MOVED_URL),
    ("identity", "idp", "tokenEndpoint", STORED_URL, MOVED_URL),
    ("identity", "idp", "client_id", "test-client-1", "test-client-2"),
    ("identity", "idp", "clientId", "test-client-1", "test-client-2"),
    ("identity", "idp", "clientID", "test-client-1", "test-client-2"),
    ("managed_models", "upstream_keys", "key_hash", "test-hash-1", "test-hash-2"),
    ("managed_models", "upstream_keys", "keyHash", "test-hash-1", "test-hash-2"),
    ("managed_models", "upstreamKeys", "key_hash", "test-hash-1", "test-hash-2"),
    ("managed_models", "upstreamKeys", "keyHash", "test-hash-1", "test-hash-2"),
    ("tools", "capabilities", "providers", ["exa"], ["tavily"]),
    ("tools", "capabilities", "providers", ["exa"], ["exa", "tavily"], "extend"),
    ("tools", "capabilities", "pinned.provider", "exa", "tavily"),
    ("tools", "capabilities", "pinned.provider", UNSET, "tavily", "from-unset"),
]

# A target sent as the value an unset one reads as: unchanged, so the
# placeholder keeps the stored credential.
DEFAULT_TARGETS = [
    ("a2a", "agents", "auth.type", UNSET, "none", "unset-as-default"),
    ("cache", "redis", "mode", UNSET, "single", "unset-as-default"),
    ("cache", "redis", "tls", UNSET, False, "unset-as-default"),
    ("alerting", "channels", "type", UNSET, "webhook", "unset-as-default"),
    ("audit", "sinks", "type", UNSET, "stdout", "unset-as-default"),
]


def _target_case(refused, section, collection, target, stored, sent, *note):
    words = ("refused" if refused else "kept", section, collection, target, *note)
    return pytest.param(
        section, collection, target, stored, sent, refused, id="-".join(words)
    )


def _target_cases():
    cases = [_target_case(True, *row) for row in CHANGED_TARGETS]
    cases += [_target_case(False, *row) for row in DEFAULT_TARGETS]
    listed = {row[:3] for row in CHANGED_TARGETS}
    for collection in org_config_secrets._COLLECTIONS:
        if collection.section == "mcp":
            # A server URL is compared by its own rule, covered above.
            continue
        for path in collection.targets:
            row = (collection.section, ".".join(collection.path), ".".join(path))
            if row not in listed:
                # A target no row above names: a change to it is refused too.
                cases.append(_target_case(True, *row, "test-1", "test-2", "unlisted"))
    return cases


TARGET_CASES = _target_cases()


@pytest.mark.parametrize(
    ("section", "collection", "target", "stored", "sent", "refused"), TARGET_CASES
)
def test_placeholder_is_kept_only_while_the_target_is_unchanged(
    section, collection, target, stored, sent, refused
):
    # The entry is sent back with its credential as the placeholder and differs
    # from the stored one in this one target only.
    held, credential = ENTRY_CREDENTIALS.get((section, collection), NEW_CREDENTIAL)
    place = tuple(held.split("."))
    saved = _nested(place, credential)
    read = _nested(place, S)
    for entry, value in ((saved, stored), (read, sent)):
        if value is not UNSET:
            _set(entry, tuple(target.split(".")), value)
    path = tuple(collection.split("."))

    if refused:
        with pytest.raises(OrgConfigSecretTargetChanged) as refusal:
            restore_entry_secrets(section, collection, read, saved, path)
        assert credential not in str(refusal.value)
    else:
        restored = restore_entry_secrets(section, collection, read, saved, path)
        assert _at(restored, place) == credential


def test_every_target_of_the_registry_has_a_case_of_its_own():
    # A target removed from the registry, or added to it, changes this list
    # too, so no case above is dropped or added unseen.
    targets = {
        (collection.section, ".".join(collection.path), ".".join(path))
        for collection in org_config_secrets._COLLECTIONS
        if collection.section != "mcp"
        for path in collection.targets
    }
    assert targets == {row[:3] for row in CHANGED_TARGETS}


# ---------------------------------------------------------------------------
# Addresses and list matching
# ---------------------------------------------------------------------------


def _sink(name, number):
    return {
        "type": "webhook",
        "url": f"https://audit.example.com/{name}?sig=test-sig-{number}",
        "headers": {"X-Token": f"test-sink-header-{number}"},
    }


@pytest.mark.integration
@pytest.mark.api
class TestAddressesAndMatching:
    def test_new_address_key_with_a_kept_header_is_refused(
        self, organization, auth_client, gateway_push
    ):
        sink = {
            "type": "webhook",
            "url": "https://audit.example.com/in?api_key=test-sink-key-1",
            "headers": {"Authorization": "test-sink-header-1"},
        }
        _config(organization, audit={"sinks": [sink]})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        read["sinks"][0]["url"] = "https://audit.example.com/in?api_key=test-own-key-2"

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 400
        assert "address or auth settings" in json.dumps(response.data)
        assert "test-sink-header-1" not in _body(response)
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_sink_removed_from_the_front_leaves_the_next_one_as_stored(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"sinks": [_sink("a", 1), _sink("b", 2)]})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        del read["sinks"][0]

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 200, response.data
        assert _active(organization).audit["sinks"] == [_sink("b", 2)]

    def test_duplicate_channel_names_holding_a_placeholder_are_refused(
        self, organization, auth_client, gateway_push
    ):
        channels = [
            {"name": "dup", "type": "webhook", **_sink("a", 1)},
            {"name": "dup", "type": "webhook", **_sink("b", 2)},
        ]
        _config(organization, alerting={"channels": channels})
        read = auth_client.get(ACTIVE).data["result"]["alerting"]

        response = auth_client.post(UPDATE_CONFIG, {"alerting": read}, format="json")

        assert response.status_code == 400
        assert "Enter the credential again" in json.dumps(response.data)
        assert _versions(organization) == 1

    def test_channel_without_a_name_holding_a_placeholder_is_refused(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, alerting={"channels": [_sink("a", 1)]})
        read = auth_client.get(ACTIVE).data["result"]["alerting"]

        response = auth_client.post(UPDATE_CONFIG, {"alerting": read}, format="json")

        assert response.status_code == 400
        assert "Enter the credential again" in json.dumps(response.data)
        assert _versions(organization) == 1

    def test_header_named_like_an_address_round_trips(
        self, organization, auth_client, gateway_push, public_dns
    ):
        channel = {
            "name": "ops",
            "type": "webhook",
            "url": "https://alerts.example.com/hook",
            "headers": {"X-Callback-Url": "https://callback.example.com/x"},
        }
        _config(organization, alerting={"channels": [channel]})
        read = auth_client.get(ACTIVE).data["result"]["alerting"]
        assert read["channels"][0]["headers"] == {"X-Callback-Url": S}

        response = auth_client.post(UPDATE_CONFIG, {"alerting": read}, format="json")

        assert response.status_code == 200, response.data
        assert _active(organization).alerting["channels"] == [channel]

    def test_diff_marks_a_rotation_between_channels_that_share_a_name(
        self, organization, auth_client
    ):
        def channels(second):
            return {
                "channels": [
                    {"name": "dup", **_sink("a", 1)},
                    {"name": "dup", **_sink("b", second)},
                ]
            }

        older = _config(organization, 1, False, alerting=channels(2))
        config = _config(organization, 2, True, alerting=channels(3))

        response = auth_client.get(
            f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
        )

        assert response.status_code == 200, response.data
        assert response.data["result"]["alerting"]["credentials_changed"] is True
        assert "test-sink-header-3" not in _body(response)


# ---------------------------------------------------------------------------
# Keys written into a URL path
# ---------------------------------------------------------------------------

PATH_KEY = "k7Qe2Rx9Lm4Tz8Wp3Vb6Nc1Yd5"
OTHER_PATH_KEY = "z9Yx8Wv7Ut6Sr5Qp4On3Ml2Kj1"


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        (
            "https://api.telegram.org/bot123456:AAH-test-path-key/sendMessage",
            f"https://api.telegram.org/{S}/sendMessage",
        ),
        (
            f"https://mcp.example.com/k/{PATH_KEY}/sse",
            f"https://mcp.example.com/k/{S}/sse",
        ),
        ("https://h.ex/abcdefghijklmnopqrstuvwxyz", f"https://h.ex/{S}"),
        ("https://h.ex/123456789012345678901234", f"https://h.ex/{S}"),
        ("https://h.ex/hook/a1b2c3d4e5f6g7h8", f"https://h.ex/hook/{S}"),
        ("https://h.ex/x/dGVzdC1wYXRoLWtleQ==", f"https://h.ex/x/{S}"),
        ("https://h.ex/x/abc%2Bdef%2Bghi%2Bjk", f"https://h.ex/x/{S}"),
    ],
)
def test_path_keys_read_as_the_placeholder(url, shown):
    assert mask_url(url) == shown
    assert mask_url(shown) == shown


@pytest.mark.parametrize(
    "url",
    [
        "https://h.ex/v1/chat/completions",
        "https://h.ex/api/v2/mcp",
        "https://h.ex/webhooks/incoming",
        "https://h.ex/services",
        "https://h.ex/x/abcdefghijklmnopq",
        "https://h.ex/x/a1b2c3d4e5f6g7h",
    ],
)
def test_ordinary_paths_are_unchanged(url):
    assert mask_url(url) == url


def _keyed_agent(path_key=PATH_KEY):
    return {
        "url": f"https://a2a.example.com/k/{path_key}/sse",
        "auth": {"type": "bearer", "token": "test-keyed-token-1"},
    }


def _keyed_server(path_key=PATH_KEY):
    return {
        "url": f"https://mcp.example.com/k/{path_key}/sse",
        "transport": "http",
        "auth": {"type": "bearer", "token": "test-keyed-token-1"},
    }


@pytest.mark.integration
@pytest.mark.api
class TestPathKeys:
    def test_mcp_path_key_and_token_are_masked_and_kept_on_save(
        self, organization, auth_client, viewer_client, gateway_push
    ):
        # The URL is put back before agentcc.mcp_settings compares it, so the
        # token sent back with it is kept too.
        _config(organization, mcp={"servers": {"keyed": _keyed_server()}})
        shown = viewer_client.get(ACTIVE)
        read = auth_client.get(ACTIVE).data["result"]["mcp"]

        response = auth_client.post(UPDATE_CONFIG, {"mcp": read}, format="json")

        server = shown.data["result"]["mcp"]["servers"]["keyed"]
        assert server["url"] == f"https://mcp.example.com/k/{S}/sse"
        assert server["auth"]["token"] == S
        assert PATH_KEY not in _body(shown)
        assert "test-keyed-token-1" not in _body(shown)
        assert response.status_code == 200, response.data
        assert _active(organization).mcp["servers"]["keyed"] == _keyed_server()

    def test_mcp_server_edit_of_a_read_keeps_the_path_key_and_token(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, mcp={"servers": {"keyed": _keyed_server()}})
        server = auth_client.get(ACTIVE).data["result"]["mcp"]["servers"]["keyed"]

        response = auth_client.post(
            UPDATE_MCP_SERVER,
            {"server_id": "keyed", "config": server},
            format="json",
        )

        assert response.status_code == 200, response.data
        saved = _active(organization).mcp["servers"]["keyed"]
        kept = _keyed_server()
        token = kept.pop("auth")["token"]
        row = AgentccMCPCredential.objects.get(organization=organization)
        assert saved.pop("credential")["credential_id"] == str(row.pk)
        assert saved == kept
        assert (decrypt_token(row.encrypted_secret) == token) is True

    def test_changed_mcp_path_key_with_the_token_kept_is_refused(
        self, organization, auth_client, gateway_push
    ):
        # The new URL holds no placeholder, so the token rule refuses.
        _config(organization, mcp={"servers": {"keyed": _keyed_server()}})
        read = auth_client.get(ACTIVE).data["result"]["mcp"]
        read["servers"]["keyed"]["url"] = _keyed_server(OTHER_PATH_KEY)["url"]

        response = auth_client.post(UPDATE_CONFIG, {"mcp": read}, format="json")

        assert response.status_code == 400
        assert "mcp.servers.keyed.auth.token" in json.dumps(response.data)
        assert _versions(organization) == 1

    def test_new_version_from_a_read_keeps_the_mcp_path_key_and_token(
        self, organization, auth_client, org_config_push, public_dns
    ):
        # A new version also puts the URL back before agentcc.mcp_settings
        # compares it with the saved one, so the token sent back is kept too.
        _config(organization, mcp={"servers": {"keyed": _keyed_server()}})
        read = auth_client.get(ACTIVE).data["result"]["mcp"]
        server = read["servers"]["keyed"]
        assert server["url"] == f"https://mcp.example.com/k/{S}/sse"
        assert server["auth"]["token"] == S

        response = auth_client.post(ORG_CONFIGS, {"mcp": read}, format="json")

        assert response.status_code == 200, response.data
        active = _active(organization)
        assert active.version == 2
        assert active.mcp == {"servers": {"keyed": _keyed_server()}}

    def test_new_version_with_a_changed_mcp_path_key_and_the_token_kept_is_refused(
        self, organization, auth_client, org_config_push, public_dns
    ):
        # As on update: the new URL holds no placeholder, so the token rule
        # refuses.
        _config(organization, mcp={"servers": {"keyed": _keyed_server()}})
        read = auth_client.get(ACTIVE).data["result"]["mcp"]
        read["servers"]["keyed"]["url"] = _keyed_server(OTHER_PATH_KEY)["url"]

        response = auth_client.post(ORG_CONFIGS, {"mcp": read}, format="json")

        assert response.status_code == 400
        assert "mcp.servers.keyed.auth.token" in json.dumps(response.data)
        assert "test-keyed-token-1" not in _body(response)
        assert _versions(organization) == 1
        org_config_push.assert_not_called()

    def test_a2a_path_key_is_masked_and_kept_on_save(
        self, organization, auth_client, viewer_client, gateway_push
    ):
        _config(organization, a2a={"agents": {"keyed": _keyed_agent()}})
        shown = viewer_client.get(ACTIVE)
        read = auth_client.get(ACTIVE).data["result"]["a2a"]

        response = auth_client.post(UPDATE_CONFIG, {"a2a": read}, format="json")

        agent = shown.data["result"]["a2a"]["agents"]["keyed"]
        assert agent["url"] == f"https://a2a.example.com/k/{S}/sse"
        assert PATH_KEY not in _body(shown)
        assert response.status_code == 200, response.data
        assert _active(organization).a2a["agents"]["keyed"] == _keyed_agent()

    def test_changed_path_key_with_the_token_kept_is_refused(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, a2a={"agents": {"keyed": _keyed_agent()}})
        read = auth_client.get(ACTIVE).data["result"]["a2a"]
        read["agents"]["keyed"]["url"] = _keyed_agent(OTHER_PATH_KEY)["url"]

        response = auth_client.post(UPDATE_CONFIG, {"a2a": read}, format="json")

        assert response.status_code == 400
        assert "address or auth settings" in json.dumps(response.data)
        assert _versions(organization) == 1

    def test_audit_sink_path_key_is_kept_on_save(
        self, organization, auth_client, gateway_push
    ):
        sink = {"type": "webhook", "url": f"https://audit.example.com/{PATH_KEY}"}
        _config(organization, audit={"sinks": [sink]})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        assert read["sinks"][0]["url"] == f"https://audit.example.com/{S}"

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 200, response.data
        assert _active(organization).audit["sinks"] == [sink]


# ---------------------------------------------------------------------------
# MCP header values
#
# The gateway contract has no headers on an MCP server, so every save of a
# config holding one is refused; only a row saved before that check can hold
# one. Reads and diffs are checked on such rows, and keeping and refusing on
# the functions every MCP save calls.
# ---------------------------------------------------------------------------

MCP_HEADER = "test-mcp-header-1"
HEADED_URL = "https://mcp.example.com/headed"


def _headed_mcp(header=MCP_HEADER, url=HEADED_URL):
    return {
        "servers": {
            "headed": {
                "url": url,
                "headers": {"X-Tool-Token": header},
                "auth": {"type": "bearer", "token": "test-headed-token-1"},
            },
        },
    }


@pytest.mark.integration
@pytest.mark.api
class TestMcpHeaderValueReads:
    def test_viewer_reads_the_placeholder(
        self, organization, viewer_client, healthy_gateway
    ):
        _config(organization, mcp=_headed_mcp())

        for path in (ACTIVE, GATEWAY_CONFIG):
            response = viewer_client.get(path)

            assert response.status_code == 200, response.data
            server = response.data["result"]["mcp"]["servers"]["headed"]
            assert server["headers"] == {"X-Tool-Token": S}
            assert server["auth"]["token"] == S
            assert MCP_HEADER not in _body(response)
            assert "test-headed-token-1" not in _body(response)

    def test_diff_marks_a_changed_header_value(self, organization, viewer_client):
        older = _config(organization, 1, False, mcp=_headed_mcp())
        config = _config(organization, 2, True, mcp=_headed_mcp("test-mcp-header-2"))

        response = viewer_client.get(
            f"{ORG_CONFIGS}{config.id}/diff/?compare_to={older.id}"
        )

        assert response.status_code == 200, response.data
        servers = response.data["result"]["mcp"]["changed"]["servers"]
        assert servers["old"]["headed"]["headers"] == {"X-Tool-Token": S}
        changed = {"X-Tool-Token": MCP_CREDENTIAL_CHANGED}
        assert servers["new"]["headed"]["headers"] == changed
        body = _body(response)
        assert MCP_HEADER not in body
        assert "test-mcp-header-2" not in body


def test_mcp_header_placeholder_sent_back_keeps_the_saved_value():
    stored = _headed_mcp()
    sent = mask_org_config_secrets("mcp", stored)
    server = sent["servers"]["headed"]
    assert server["headers"] == {"X-Tool-Token": S}

    assert restore_mcp_secrets(sent, stored) == stored
    saved = stored["servers"]["headed"]
    assert restore_mcp_server_secrets("headed", server, saved) == saved


def test_mcp_header_placeholder_with_a_new_url_is_refused():
    stored = _headed_mcp()
    sent = mask_org_config_secrets("mcp", stored)
    sent["servers"]["headed"]["url"] = "https://elsewhere.example.com/headed"

    with pytest.raises(OrgConfigSecretTargetChanged) as refused:
        restore_mcp_secrets(sent, stored)

    message = str(refused.value)
    assert "headed" in message
    assert MCP_HEADER not in message


def test_mcp_header_placeholder_with_nothing_saved_is_refused():
    server = mask_org_config_secrets("mcp", _headed_mcp())["servers"]["headed"]

    with pytest.raises(OrgConfigSecretMissing):
        restore_mcp_server_secrets("other", server, None)


def test_new_url_credentials_keep_a_header_placeholder():
    # Kept for the same server and URL, the credentials in the URL aside.
    url = f"https://{MCP_URL_USER}:{MCP_URL_PASS}@mcp.example.com/headed"
    stored = _headed_mcp(url=url)
    sent = mask_org_config_secrets("mcp", stored)
    new_url = "https://test-mcp-user-2:test-mcp-pass-2@mcp.example.com/headed"
    sent["servers"]["headed"]["url"] = new_url

    restored = restore_mcp_secrets(sent, stored)["servers"]["headed"]

    assert restored["url"] == new_url
    assert restored["headers"] == {"X-Tool-Token": MCP_HEADER}


# ---------------------------------------------------------------------------
# MCP servers: the registry and agentcc.mcp_settings never touch one field
# ---------------------------------------------------------------------------


def _keyed_mcp(url=MCP_USER_URL):
    auth = {"type": "api_key", "header": "X-Key", "key": "test-own-key-1"}
    return {"servers": {"tools": {"url": url, "auth": auth}}}


def test_the_registry_leaves_auth_token_and_key_alone():
    stored = _keyed_mcp()

    masked = mask_org_config_secrets("mcp", stored)

    assert masked["servers"]["tools"]["url"] == f"https://{S}@mcp.example.com/mcp"
    assert masked["servers"]["tools"]["auth"] == stored["servers"]["tools"]["auth"]


def test_a_read_sent_back_keeps_the_url_then_the_key():
    stored = _keyed_mcp()
    read = mask_org_config_secrets("mcp", masked_mcp_settings(stored))

    restored = restore_mcp_secrets(read, stored)

    # The URL is put back; the key placeholder is left for mcp_settings, which
    # then finds the URL it was saved with.
    assert restored["servers"]["tools"]["url"] == MCP_USER_URL
    assert restored["servers"]["tools"]["auth"]["key"] == S
    assert mcp_with_saved_credentials(restored, stored) == stored


def test_a_key_placeholder_with_a_moved_url_is_left_to_mcp_settings():
    stored = _keyed_mcp(url=HEADED_URL)
    sent = masked_mcp_settings(stored)
    sent["servers"]["tools"]["url"] = "https://elsewhere.example.com/headed"

    restored = restore_mcp_secrets(sent, stored)

    with pytest.raises(MCPCredentialNotKept):
        mcp_with_saved_credentials(restored, stored)


def _alike_sinks():
    return [
        {
            "type": "webhook",
            "url": f"https://audit.example.com/in?api_key=test-alike-key-{number}",
            "headers": {"X-Token": f"test-alike-header-{number}"},
        }
        for number in (1, 2)
    ]


@pytest.mark.integration
@pytest.mark.api
class TestAuditSinksThatReadAlike:
    """Unnamed sinks whose urls differ only in a masked part."""

    def test_they_read_alike(self, organization, auth_client):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})

        read = auth_client.get(ACTIVE).data["result"]["audit"]

        assert read["sinks"][0] == read["sinks"][1]

    def test_disabling_audit_keeps_both_sinks(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})

        response = auth_client.post(
            UPDATE_CONFIG, {"audit": {"enabled": False}}, format="json"
        )

        assert response.status_code == 200, response.data
        audit = _active(organization).audit
        assert audit["enabled"] is False
        assert audit["sinks"] == _alike_sinks()

    def test_saving_the_read_keeps_each_sinks_own_values(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})
        read = auth_client.get(ACTIVE).data["result"]["audit"]

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 200, response.data
        assert _active(organization).audit["sinks"] == _alike_sinks()

    def test_dropping_one_of_them_is_refused(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        del read["sinks"][1]

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 400
        for number in (1, 2):
            assert f"test-alike-key-{number}" not in _body(response)
            assert f"test-alike-header-{number}" not in _body(response)
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_dropping_one_of_three_alike_sinks_is_refused(
        self, organization, auth_client, gateway_push
    ):
        three_sinks = [
            *_alike_sinks(),
            {
                "type": "webhook",
                "url": "https://audit.example.com/in?api_key=test-alike-key-3",
                "headers": {"X-Token": "test-alike-header-3"},
            },
        ]
        _config(organization, audit={"enabled": True, "sinks": three_sinks})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        assert len(read["sinks"]) == 3
        del read["sinks"][2]

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 400
        for number in (1, 2, 3):
            assert f"test-alike-key-{number}" not in _body(response)
            assert f"test-alike-header-{number}" not in _body(response)
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_replacing_one_of_them_with_a_new_sink_is_refused(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        new_sink = {
            "type": "webhook",
            "url": "https://audit.example.com/in?api_key=test-own-key-3",
            "headers": {"X-Token": "test-own-header-3"},
        }

        response = auth_client.post(
            UPDATE_CONFIG,
            {"audit": {**read, "sinks": [read["sinks"][1], new_sink]}},
            format="json",
        )

        assert response.status_code == 400
        for number in (1, 2):
            assert f"test-alike-key-{number}" not in _body(response)
            assert f"test-alike-header-{number}" not in _body(response)
        assert _active(organization).audit["sinks"] == _alike_sinks()
        assert _versions(organization) == 1
        gateway_push.assert_not_called()

    def test_new_key_with_a_kept_header_is_refused(
        self, organization, auth_client, gateway_push
    ):
        _config(organization, audit={"enabled": True, "sinks": _alike_sinks()})
        read = auth_client.get(ACTIVE).data["result"]["audit"]
        read["sinks"][0]["url"] = "https://audit.example.com/in?api_key=test-own-key-3"

        response = auth_client.post(UPDATE_CONFIG, {"audit": read}, format="json")

        assert response.status_code == 400
        assert "test-alike-header-1" not in _body(response)
        assert _versions(organization) == 1
        gateway_push.assert_not_called()
