"""A saved provider key's hint: the vendor's public prefix and the last four
characters, computed once from the submitted value at save time, stored under
a reserved key in the row's extra_config, shown to an Owner or Admin only.

Every reader of extra_config is covered: the provider-credentials list and
detail, create / update / rotate answers, the gateway config read, the
update-provider save, the config push, and the log / span / audit / webhook
redaction deny-list.
"""

import importlib
import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
import structlog

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agentcc.models.provider_credential import AgentccProviderCredential
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

CREDENTIALS = "/agentcc/provider-credentials/"
GATEWAY = "/agentcc/gateways/default"
# Synthetic: a public prefix, a middle segment, four trailing characters.
MIDDLE = "Zq8vT3nW5yK1bR7mL2xC9d"
KEY = "sk-proj-" + MIDDLE + "a1b2"
KEY_2 = "sk-ant-" + "Qp4sX8cV1nB6mH3jD5fG" + "z9y8"
SHORT = "sk-proj-" + "x" * 8  # 16 characters
CUSTOM = "k" * 30 + "w3e4"
RESERVED = "_key_hint"

LEVEL_ROLES = {
    Level.OWNER: OrganizationRoles.OWNER,
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}


def hint_module():
    return importlib.import_module("agentcc.services.provider_key_hint")


def _client_at(organization, workspace, level):
    user = User.objects.create_user(
        email=f"key-hint-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Key Hint User",
        organization=organization,
        organization_role=LEVEL_ROLES[level],
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=LEVEL_ROLES[level],
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def member_client(organization, workspace):
    client = _client_at(organization, workspace, Level.MEMBER)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def viewer_client(organization, workspace):
    client = _client_at(organization, workspace, Level.VIEWER)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def admin_client(organization, workspace):
    client = _client_at(organization, workspace, Level.ADMIN)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def gateway():
    client = MagicMock()
    with (
        patch("agentcc.services.config_push.get_gateway_client", return_value=client),
        patch("agentcc.views.gateway.get_gateway_client", return_value=client),
    ):
        yield client


def create(client, key=KEY, name="openai", **extra):
    response = client.post(
        CREDENTIALS,
        {
            "provider_name": name,
            "credentials": {"api_key": key},
            "api_format": "openai",
            **extra,
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    return response


def row(name="openai"):
    return AgentccProviderCredential.no_workspace_objects.get(
        provider_name=name, deleted=False
    )


def listed(client):
    response = client.get(CREDENTIALS)
    assert response.status_code == 200, response.json()
    return response.json()["result"]


# -- the computation ---------------------------------------------------------


@pytest.mark.parametrize(
    "key, expected",
    [
        (KEY, "sk-proj-…a1b2"),
        (KEY_2, "sk-ant-…z9y8"),
        # An unknown prefix keeps the last four only.
        ("zz-private-" + "m" * 12 + "a1b2", "…a1b2"),
        (CUSTOM, "…w3e4"),
        # Exactly 20 characters is long enough.
        ("sk-proj-" + "a" * 8 + "q9w8", "sk-proj-…q9w8"),
    ],
)
def test_fragment_is_the_public_prefix_and_the_last_four(key, expected):
    assert hint_module().key_fragment(key) == expected


@pytest.mark.parametrize(
    "key", [SHORT, "x" * 19, "sk-proj-" + "a" * 7 + "q9w", "", "  "]
)
def test_no_fragment_under_twenty_characters(key):
    assert hint_module().key_fragment(key) is None


def test_non_string_key_has_no_fragment():
    assert hint_module().key_fragment(None) is None
    assert hint_module().key_fragment(["sk-proj-" + "x" * 20]) is None


def test_fragment_never_carries_a_middle_segment_or_more_than_four_trailing():
    fragment = hint_module().key_fragment(KEY)
    assert MIDDLE not in fragment
    assert fragment.endswith("a1b2")
    assert KEY[-5:] not in fragment
    assert len(fragment) == len("sk-proj-…a1b2")


# -- save time -----------------------------------------------------------------


def test_create_stores_the_hint_computed_from_the_submitted_key(auth_client, gateway):
    response = create(auth_client)
    hint = row().extra_config[RESERVED]
    assert hint["fragment"] == "sk-proj-…a1b2"
    assert hint["added_by_role"] == "Owner"
    assert hint["added_at"]
    shown = response.json()["result"]["key_hint"]
    assert shown["fragment"] == "sk-proj-…a1b2"
    assert shown["added_by_role"] == "Owner"
    assert shown["added_at"] == hint["added_at"]
    assert MIDDLE not in json.dumps(response.json())


def test_create_by_an_admin_records_the_admin_role(admin_client, gateway):
    create(admin_client)
    assert row().extra_config[RESERVED]["added_by_role"] == "Admin"


def test_short_and_custom_keys_store_no_fragment(auth_client, gateway):
    create(auth_client, key=SHORT, name="openai")
    create(auth_client, key=CUSTOM, name="groq")
    assert row("openai").extra_config[RESERVED]["fragment"] is None
    assert row("groq").extra_config[RESERVED]["fragment"] == "…w3e4"
    result = listed(auth_client)
    by_name = {item["provider_name"]: item for item in result}
    assert by_name["openai"]["key_hint"]["fragment"] is None
    assert by_name["openai"]["key_hint"]["added_by_role"] == "Owner"


def test_rotation_recomputes_the_hint_from_the_new_key(auth_client, gateway):
    create(auth_client)
    pk = row().pk
    response = auth_client.post(
        f"{CREDENTIALS}{pk}/rotate/",
        {"credentials": {"api_key": "sk-proj-" + "N" * 12 + "m7n8"}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert response.json()["result"]["key_hint"]["fragment"] == "sk-proj-…m7n8"
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…m7n8"


def test_metadata_edit_keeps_the_hint(auth_client, gateway):
    create(auth_client)
    pk = row().pk
    stored = row().extra_config[RESERVED]
    response = auth_client.patch(
        f"{CREDENTIALS}{pk}/",
        {"display_name": "Renamed", "extra_config": {"api_path_prefix": "/v2"}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert row().extra_config[RESERVED] == stored
    assert row().extra_config["api_path_prefix"] == "/v2"
    assert response.json()["result"]["key_hint"]["fragment"] == "sk-proj-…a1b2"


def test_client_supplied_reserved_key_is_dropped_on_create_and_update(
    auth_client, gateway
):
    forged = {"fragment": "sk-proj-…FAKE", "added_by_role": "Owner", "added_at": "x"}
    create(auth_client, extra_config={RESERVED: forged, "api_path_prefix": ""})
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…a1b2"
    pk = row().pk
    response = auth_client.patch(
        f"{CREDENTIALS}{pk}/", {"extra_config": {RESERVED: forged}}, format="json"
    )
    assert response.status_code == 200, response.json()
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…a1b2"


def test_client_supplied_reserved_key_never_creates_a_hint_on_a_legacy_row(
    auth_client, organization, gateway
):
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": KEY}),
    )
    pk = row().pk
    auth_client.patch(
        f"{CREDENTIALS}{pk}/",
        {"extra_config": {RESERVED: {"fragment": "sk-proj-…FAKE"}}},
        format="json",
    )
    assert RESERVED not in row().extra_config


# -- readers: serializer per role ----------------------------------------------


def test_member_and_viewer_lists_have_no_hint_field(
    auth_client, member_client, viewer_client, gateway
):
    create(auth_client)
    pk = str(row().pk)
    for client in (member_client, viewer_client):
        item = listed(client)[0]
        assert "key_hint" not in item
        assert RESERVED not in item["extra_config"]
        detail = client.get(f"{CREDENTIALS}{pk}/")
        assert detail.status_code == 200, detail.json()
        assert "key_hint" not in detail.json()["result"]
        for body in (json.dumps(item), json.dumps(detail.json())):
            assert "a1b2" not in body
            assert RESERVED not in body
            assert "added_by" not in body


def test_owner_and_admin_see_the_hint_in_list_and_detail(
    auth_client, admin_client, gateway
):
    create(auth_client)
    pk = str(row().pk)
    for client in (auth_client, admin_client):
        item = listed(client)[0]
        assert item["key_hint"]["fragment"] == "sk-proj-…a1b2"
        assert item["key_hint"]["added_by_role"] == "Owner"
        assert RESERVED not in item["extra_config"]
        detail = client.get(f"{CREDENTIALS}{pk}/").json()["result"]
        assert detail["key_hint"]["fragment"] == "sk-proj-…a1b2"


def test_a_key_saved_before_the_hint_shows_time_and_no_fragment(
    auth_client, organization, gateway
):
    AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": KEY}),
    )
    hint = listed(auth_client)[0]["key_hint"]
    assert hint["fragment"] is None
    assert hint["added_by_role"] is None
    assert hint["added_at"]


def test_reads_never_decrypt_to_build_the_hint(auth_client, member_client, gateway):
    create(auth_client)
    pk = str(row().pk)
    wrong = {"api_key": "sk-proj-" + "W" * 12 + "0000"}
    with patch(
        "integrations.services.credentials.CredentialManager.decrypt",
        return_value=wrong,
    ):
        item = listed(auth_client)[0]
        detail = auth_client.get(f"{CREDENTIALS}{pk}/").json()["result"]
    assert item["key_hint"]["fragment"] == "sk-proj-…a1b2"
    assert detail["key_hint"]["fragment"] == "sk-proj-…a1b2"
    with patch(
        "integrations.services.credentials.CredentialManager.decrypt",
        side_effect=AssertionError("decrypted"),
    ):
        item = listed(auth_client)[0]
        detail = auth_client.get(f"{CREDENTIALS}{pk}/")
    assert item["key_hint"]["fragment"] == "sk-proj-…a1b2"
    assert detail.status_code == 200
    assert detail.json()["result"]["key_hint"]["fragment"] == "sk-proj-…a1b2"


# -- readers: gateway config read and update-provider ---------------------------


def provider_config(client):
    response = client.get(f"{GATEWAY}/config/")
    assert response.status_code == 200, response.json()
    return response.json()["result"]["providers"]["openai"]


def test_config_read_shows_the_hint_to_admins_only(
    auth_client, member_client, viewer_client, gateway
):
    create(auth_client)
    assert provider_config(auth_client)["key_hint"]["fragment"] == "sk-proj-…a1b2"
    for client in (member_client, viewer_client):
        config = provider_config(client)
        assert "key_hint" not in config
        assert "a1b2" not in json.dumps(config)
        assert RESERVED not in json.dumps(config)


def test_update_provider_stores_and_recomputes_the_hint(auth_client, gateway):
    body = {"name": "openai", "config": {"api_key": KEY, "api_format": "openai"}}
    response = auth_client.post(f"{GATEWAY}/update-provider/", body, format="json")
    assert response.status_code == 200, response.json()
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…a1b2"
    # A save without a key keeps the hint; a new key recomputes it.
    body = {"name": "openai", "config": {"api_format": "openai", "weight": 2}}
    assert (
        auth_client.post(f"{GATEWAY}/update-provider/", body, format="json").status_code
        == 200
    )
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…a1b2"
    new = "sk-proj-" + "P" * 12 + "e5f6"
    body = {"name": "openai", "config": {"api_key": new, "api_format": "openai"}}
    assert (
        auth_client.post(f"{GATEWAY}/update-provider/", body, format="json").status_code
        == 200
    )
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…e5f6"


def test_update_provider_drops_a_client_supplied_reserved_key(auth_client, gateway):
    body = {
        "name": "openai",
        "config": {
            "api_key": KEY,
            "api_format": "openai",
            RESERVED: {"fragment": "sk-proj-…FAKE"},
        },
    }
    assert (
        auth_client.post(f"{GATEWAY}/update-provider/", body, format="json").status_code
        == 200
    )
    assert row().extra_config[RESERVED]["fragment"] == "sk-proj-…a1b2"


# -- readers: config push ------------------------------------------------------


def test_config_push_never_carries_the_hint(auth_client, gateway):
    create(auth_client)
    auth_client.post(
        f"{GATEWAY}/update-provider/",
        {"name": "openai", "config": {"api_format": "openai"}},
        format="json",
    )
    assert gateway.set_org_config.called
    for call in gateway.set_org_config.call_args_list:
        sent = json.dumps(call.args[1], default=str)
        assert RESERVED not in sent
        assert "sk-proj-…a1b2" not in sent
        assert "…" not in sent
        assert "added_by" not in sent
        assert "fragment" not in sent


def test_config_push_normalizer_drops_the_hint_without_logging_it():
    from agentcc.services import config_push

    with structlog.testing.capture_logs() as logs:
        out = config_push._normalize_provider_extra_config(
            "openai",
            {
                "weight": 2,
                RESERVED: {"fragment": "sk-proj-…a1b2", "added_by_role": "Owner"},
            },
        )
    assert RESERVED not in out
    assert out["weight"] == 2
    assert RESERVED not in json.dumps(logs, default=str)
    assert "a1b2" not in json.dumps(logs, default=str)


# -- log, span, audit and webhook output: the redaction deny-list ---------------


def test_the_reserved_name_is_on_the_redaction_deny_list():
    from tfc.logging.sentry import SENSITIVE_KEY_SUBSTRINGS, _is_sensitive_key

    assert any(s in RESERVED for s in SENSITIVE_KEY_SUBSTRINGS)
    assert _is_sensitive_key(RESERVED)
    assert _is_sensitive_key("key_hint")


def test_log_span_audit_and_webhook_payloads_redact_the_hint():
    from tfc.logging.sentry import _event_scrubber, _scrub

    hint = {"fragment": "sk-proj-…a1b2", "added_by_role": "Owner"}
    shapes = {
        "log": {"event": "provider_saved", "key_hint": hint},
        "span": {"attributes": {"provider.key_hint": hint}},
        "audit": {"export": [{"extra_config": {RESERVED: hint}}]},
        "webhook": {"payload": {"data": {RESERVED: hint}}},
    }
    for name, shape in shapes.items():
        assert "a1b2" not in json.dumps(_scrub(shape)), name
    event = {
        "extra": shapes["log"],
        "breadcrumbs": {"values": [{"data": shapes["audit"]}]},
        "request": {"data": shapes["webhook"]},
    }
    _event_scrubber().scrub_event(event)
    assert "a1b2" not in json.dumps(event, default=str)


def test_the_store_and_reads_log_nothing_about_the_hint(auth_client, gateway):
    with structlog.testing.capture_logs() as logs:
        create(auth_client)
        listed(auth_client)
    text = json.dumps(logs, default=str)
    assert "a1b2" not in text
    assert RESERVED not in text
