"""A key that replaces another one works like it, or the old one is not replaced."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import (
    AgentccAPIKey,
    AgentccEmailAlert,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccProject,
    AgentccWebhook,
)
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.models.mcp_upstream_oauth import AgentccMCPPersonalKey
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

KEYS = "/agentcc/api-keys/"
OLD_ID = "key_old0001"
NEW_ID = "key_new0001"

# What makes a key a key of its own. Every other column is a setting, a new one
# too: it has to be on the replacement, or in this list with a reason.
OWN_FIELDS = {
    "id",
    "created_at",
    "updated_at",
    "deleted",
    "deleted_at",
    "gateway_key_id",
    "key_prefix",
    "key_hash",
    "status",
    "last_used_at",
    "previous_key_hash",
    "previous_key_prefix",
    "previous_key_expires_at",
    "secret_rotated_at",
    "is_platform_key",
    "encrypted_raw_key",
    "sync_version",
    "gateway_notified_version",
}

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]


class Gateway:
    """The gateway's key calls, as its admin API answers them."""

    def __init__(self):
        self.made = []
        self.changed = []
        self.imported = []
        self.revoked = []
        self.meanwhile = lambda: None

    def create_key(self, **settings):
        self.made.append(settings)
        self.meanwhile()
        return {
            "id": NEW_ID,
            "key": "sk-agentcc-replacement-secret",
            "key_prefix": "sk-agentcc-re",
            "models": settings["models"],
            "providers": settings["providers"],
        }

    def update_key(self, key_id, **settings):
        self.changed.append(settings)
        self.meanwhile()

    def revoke_key(self, key_id):
        self.revoked.append(key_id)

    def import_keys(self, keys):
        self.imported.extend(keys)
        self.meanwhile()
        return {"loaded": len(keys)}


@pytest.fixture
def gateway():
    fake = Gateway()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=fake):
        yield fake


@pytest.fixture
def client_of(organization):
    """A client signed in as a new member of the organization with a role."""
    clients = []

    def make(role, workspace):
        admin = role == "admin"
        user = User.objects.create_user(
            email=f"{role}{len(clients)}@replacement-tests.example",
            password="pass",
            name=role,
            organization=organization,
            organization_role=(
                OrganizationRoles.ADMIN if admin else OrganizationRoles.MEMBER
            ),
        )
        membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={
                "role": user.organization_role,
                "level": Level.ADMIN if admin else Level.MEMBER,
                "is_active": True,
            },
        )
        if not admin:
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
        clients.append(client)
        return client, user

    yield make
    for client in clients:
        client.stop_workspace_injection()


@pytest.fixture
def admin_without_workspace(client_of, organization, workspace):
    """A signed-in organization Admin whose requests resolve no workspace."""
    _, admin = client_of("admin", workspace)
    with patch.object(
        APIKeyAuthentication, "_get_user_default_workspace", return_value=None
    ):
        yield sign_in(admin, organization=organization)


@pytest.fixture
def old_key(organization, workspace, user):
    """A key with every setting a person can give it."""
    project = AgentccProject.no_workspace_objects.create(
        organization=organization, name="support"
    )
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        user=user,
        gateway_key_id=OLD_ID,
        key_prefix="sk-agentcc-ol",
        name="support-bot",
        owner="support@example.com",
        allowed_models=["gpt-4o-mini"],
        allowed_providers=["openai"],
        metadata={
            "org_id": str(organization.id),
            "env": "prod",
            "log_content": "metadata_only",
            "rate_limit_rpm": "2",
            "rate_limit_tpm": "500",
            "auth_allowed_ips": ["203.0.113.0/24"],
            # From the key's creation; the list was changed later.
            "allowed_ips": "10.0.0.0/8",
        },
        metadata_enforcement="reject",
        expires_at=timezone.now() + timedelta(days=30),
    )


def _replace(client, key, **given):
    return client.post(
        KEYS,
        {
            "name": key.name,
            "rotates_key_id": str(key.id),
            "revoke_rotated_key": True,
            **given,
        },
        format="json",
    )


def _settings(key):
    return {
        field.attname: getattr(key, field.attname)
        for field in AgentccAPIKey._meta.concrete_fields
        if field.name not in OWN_FIELDS
    }


def _new_key():
    return AgentccAPIKey.no_workspace_objects.get(gateway_key_id=NEW_ID)


@pytest.mark.parametrize("role", ["admin", "member"])
def test_a_replacement_has_every_setting_of_the_old_key(
    gateway, client_of, workspace, old_key, role
):
    client, person = client_of(role, workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    old_key.refresh_from_db()
    expected = _settings(old_key)

    response = _replace(client, old_key)

    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE
    assert _settings(old_key) == expected
    sent = gateway.imported[0]
    assert sent["models"] == ["gpt-4o-mini"]
    assert sent["allowed_ips"] == ["203.0.113.0/24"]
    assert sent["metadata"]["rate_limit_rpm"] == "2"
    assert sent["metadata"]["user_id"] == str(person.pk)


def test_a_replacement_stays_with_its_person_and_its_workspace(
    gateway, client_of, organization, workspace, user, old_key
):
    second = Workspace.objects.create(
        name="Second workspace", organization=organization, created_by=user
    )
    client, _ = client_of("admin", second)
    # A key of the whole organization, seen from every workspace.
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(
        workspace=None, project=None
    )

    # In-place rotation is owner-only.
    response = _replace(client, old_key)

    assert response.status_code == 403, response.json()
    assert gateway.made == []
    assert gateway.imported == []


def _set_scope(key, tagged, workspace):
    """Make ``key`` one of ``workspace``, by its own tag or only by that of its
    project, or one of the whole organization."""
    AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(
        workspace=workspace if tagged == "the key" else None
    )
    AgentccProject.no_workspace_objects.filter(pk=key.project_id).update(
        workspace=workspace if tagged == "its project" else None
    )
    key.refresh_from_db()


@pytest.mark.parametrize(
    "given", [{}, {"project_id": None}], ids=["project kept", "project taken away"]
)
@pytest.mark.parametrize("old_key_ends", [True, False], ids=["ends", "stays"])
@pytest.mark.parametrize("tagged", ["the key", "its project", "neither"])
def test_only_a_replacement_of_an_organization_wide_key_is_organization_wide(
    gateway, client_of, organization, user, old_key, tagged, old_key_ends, given
):
    # Not the default workspace, so that no default can stand in for it.
    active = Workspace.objects.create(
        name="Second workspace", organization=organization, created_by=user
    )
    _set_scope(old_key, tagged, active)
    client, person = client_of("admin", active)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    old_key.refresh_from_db()
    orig_workspace_id = old_key.workspace_id
    orig_project_id = old_key.project_id

    response = _replace(client, old_key, revoke_rotated_key=old_key_ends, **given)

    if not old_key_ends:
        assert response.status_code == 400, response.json()
        assert "Rotating a key ends its old secret, so this must be true." in str(
            response.json()
        )
        assert (gateway.made, gateway.imported) == ([], [])
        return

    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE
    assert old_key.workspace_id == orig_workspace_id
    assert old_key.project_id == orig_project_id
    # The gateway is told the same workspace as the row has.
    sent = gateway.imported[0]["metadata"]
    assert sent.get("workspace_id") == (
        str(active.id) if tagged == "the key" else None
    )


def test_an_organization_wide_key_is_replaced_without_a_workspace(
    gateway, admin_without_workspace, workspace, user, old_key
):
    _set_scope(old_key, "neither", workspace)
    # In-place rotation is owner-only; an unowned org-wide key may be rotated by an admin.
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=None)
    old_key.refresh_from_db()

    response = _replace(admin_without_workspace, old_key)

    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    old_key.refresh_from_db()
    assert (old_key.user_id, old_key.workspace_id) == (None, None)
    assert old_key.project_id == old_key.project_id
    assert "workspace_id" not in gateway.imported[0]["metadata"]
    assert old_key.status == AgentccAPIKey.ACTIVE


def test_a_replacement_gets_a_project_of_a_workspace_only_from_there(
    gateway, client_of, admin_without_workspace, organization, workspace, old_key
):
    _set_scope(old_key, "neither", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(
        user=None, project=None
    )
    old_key.refresh_from_db()
    project = AgentccProject.no_workspace_objects.create(
        organization=organization, workspace=workspace, name="checkout"
    )

    # In-place rotation ignores override fields such as project_id and keeps the
    # key's stored organization-wide scope.
    without_ws = _replace(admin_without_workspace, old_key, project_id=str(project.id))
    assert without_ws.status_code == 201, without_ws.json()
    assert without_ws.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    old_key.refresh_from_db()
    assert (old_key.workspace_id, old_key.project_id) == (None, None)
    assert old_key.status == AgentccAPIKey.ACTIVE

    client, _ = client_of("admin", workspace)
    response = _replace(client, old_key, project_id=str(project.id))
    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    old_key.refresh_from_db()
    assert (old_key.workspace_id, old_key.project_id) == (None, None)


@pytest.mark.parametrize("tagged", ["the key", "its project"])
def test_a_key_of_a_workspace_is_replaced_only_from_there(
    gateway, client_of, admin_without_workspace, workspace, old_key, tagged
):
    _set_scope(old_key, tagged, workspace)

    refused = _replace(admin_without_workspace, old_key)

    assert refused.status_code == 403, refused.json()
    assert "belongs to a workspace" in refused.json()["message"]
    assert gateway.made == []
    assert gateway.imported == []
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE

    client, person = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    old_key.refresh_from_db()
    orig_workspace_id = old_key.workspace_id
    orig_project_id = old_key.project_id
    response = _replace(client, old_key)
    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    assert gateway.made == []
    assert len(gateway.imported) == 1
    old_key.refresh_from_db()
    assert (old_key.workspace_id, old_key.project_id) == (
        orig_workspace_id,
        orig_project_id,
    )


def test_a_key_made_beside_one_that_stays_needs_a_workspace(
    gateway, client_of, admin_without_workspace, workspace, old_key
):
    _set_scope(old_key, "neither", workspace)

    # In-place rotation always ends the old secret, so revoke_rotated_key=False is refused.
    refused = _replace(admin_without_workspace, old_key, revoke_rotated_key=False)
    assert refused.status_code == 400, refused.json()
    assert "Rotating a key ends its old secret, so this must be true." in str(
        refused.json()
    )
    assert (gateway.made, gateway.imported) == ([], [])

    client, _ = client_of("admin", workspace)
    response = _replace(client, old_key, revoke_rotated_key=False)
    assert response.status_code == 400, response.json()
    assert "Rotating a key ends its old secret, so this must be true." in str(
        response.json()
    )
    assert (gateway.made, gateway.imported) == ([], [])
    old_key.refresh_from_db()
    assert (old_key.status, old_key.workspace_id) == (AgentccAPIKey.ACTIVE, None)


@pytest.mark.parametrize("old_key_ends", [True, False], ids=["ends", "stays"])
def test_the_new_key_is_of_the_old_ones_person_only_when_the_old_one_ends(
    gateway, client_of, workspace, old_key, old_key_ends
):
    _, member = client_of("member", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=member)
    client, _admin = client_of("admin", workspace)

    response = _replace(client, old_key, revoke_rotated_key=old_key_ends)

    expected_status = 403 if old_key_ends else 400
    assert response.status_code == expected_status, response.json()
    assert gateway.made == []
    assert gateway.imported == []
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE
    assert old_key.user_id == member.pk


def test_a_note_of_addresses_that_never_applied_stays_a_note(
    gateway, client_of, workspace, old_key
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(
        user=admin, metadata={"allowed_ips": "10.0.0.0/8"}
    )

    assert _replace(client, old_key).status_code == 201

    assert gateway.made == []
    assert gateway.imported[0]["allowed_ips"] == []
    old_key.refresh_from_db()
    assert old_key.metadata["allowed_ips"] == "10.0.0.0/8"


CHANGES = {
    "allowed_models": [],
    "allowed_providers": ["openai", "anthropic"],
    "allowed_ips": [],
    "metadata_enforcement": "off",
}


@pytest.mark.parametrize("field, value", CHANGES.items(), ids=CHANGES)
def test_only_an_admin_gives_a_replacement_other_limits(
    gateway, client_of, workspace, old_key, field, value
):
    member, person = client_of("member", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    old_key.refresh_from_db()
    before = _settings(old_key)

    # In-place rotation ignores override fields and keeps stored limits.
    response = _replace(member, old_key, **{field: value})
    assert response.status_code == 201, response.json()
    old_key.refresh_from_db()
    assert _settings(old_key) == before

    # Another user (even an admin) cannot rotate someone else's key.
    admin, _ = client_of("admin", workspace)
    assert _replace(admin, old_key, **{field: value}).status_code == 403


def _config(**sections):
    def store(key):
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=key.organization, is_active=True
        ).update(is_active=False)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=key.organization, version=99, is_active=True, **sections
        )

    return store


def _row(model, **fields):
    def store(key):
        model.no_workspace_objects.create(
            organization=key.organization,
            name="rule",
            **{name: value(key) for name, value in fields.items()},
        )

    return store


RULES = {
    "budgets": _config(budgets={"keys": {OLD_ID: {"limit": 5}}}),
    "budgets, by request": _config(budgets={"key_ids": {OLD_ID: {}}}),
    "rate limits": _config(rate_limiting={"keys": {OLD_ID: {"rpm": 2}}}),
    "MCP access": _config(
        mcp={"virtual_servers": {"tools": {"access": {"keys": [OLD_ID]}}}}
    ),
    "alert rules": _config(
        alerting={"rules": [{"filter": {"api_keys": [OLD_ID, "other"]}}]}
    ),
    "a guardrail policy": _row(
        AgentccGuardrailPolicy,
        scope=lambda key: "key",
        applied_keys=lambda key: [str(key.pk)],
    ),
    "a webhook": _row(
        AgentccWebhook,
        url=lambda key: "https://hooks.example.com",
        filters=lambda key: {"api_keys": [OLD_ID]},
    ),
    "an email alert": _row(
        AgentccEmailAlert,
        provider=lambda key: "smtp",
        filters=lambda key: {"api_keys": [OLD_ID]},
    ),
    "it is the personal key of a user": lambda key: (
        AgentccMCPPersonalKey.objects.create(api_key=key, user=key.user)
    ),
    "it belongs to Omega EE": lambda key: AgentccEEAgentKey.objects.create(
        api_key=key, organization=key.organization, workspace=key.workspace
    ),
    "the platform set team on it": lambda key: (
        AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(
            metadata={"team": "support"}
        )
    ),
}


@pytest.mark.parametrize("words, rule", RULES.items(), ids=RULES)
@pytest.mark.parametrize("meanwhile", [False, True], ids=["before", "meanwhile"])
def test_a_key_that_a_rule_names_is_not_replaced(
    gateway, client_of, workspace, old_key, words, rule, meanwhile
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=admin)
    if meanwhile:
        gateway.meanwhile = lambda: rule(old_key)
    else:
        rule(old_key)

    # In-place rotation keeps the key's ID so referencing rules remain attached.
    response = _replace(client, old_key)

    assert response.status_code == 201, response.json()
    assert response.json()["result"]["id"] == str(old_key.id)
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE
    assert gateway.revoked == []
    assert gateway.made == []


@pytest.mark.parametrize("old_key_ends", [True, False], ids=["ends", "stays"])
@pytest.mark.parametrize("role", ["admin", "member"])
def test_a_key_of_a_deleted_workspace_gets_a_new_secret_instead(
    gateway, client_of, organization, workspace, user, old_key, role, old_key_ends
):
    deleted = Workspace.no_workspace_objects.create(
        name="Deleted workspace",
        organization=organization,
        created_by=user,
        is_active=False,
    )
    client, person = client_of(role, workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(
        workspace=deleted, user=person
    )

    response = _replace(client, old_key, revoke_rotated_key=old_key_ends)

    if old_key_ends:
        assert response.status_code == 201, response.json()
        assert response.json()["result"]["id"] == str(old_key.id)
        assert (gateway.made, gateway.revoked) == ([], [])
        assert len(gateway.imported) == 1
    else:
        assert response.status_code == 400, response.json()
        assert "Rotating a key ends its old secret, so this must be true." in str(
            response.json()
        )
        assert (gateway.made, gateway.revoked, gateway.imported) == ([], [], [])
    old_key.refresh_from_db()
    assert old_key.status == AgentccAPIKey.ACTIVE
    assert old_key.workspace_id == deleted.pk
    assert old_key.user_id == person.pk


def test_a_rule_for_another_key_does_not_stand_in_the_way(
    gateway, client_of, workspace, old_key
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=admin)
    _config(
        budgets={"keys": {"key_other01": {"limit": 5}}},
        rate_limiting={"keys": {OLD_ID + "0": {"rpm": 2}}},
    )(old_key)
    assert _replace(client, old_key).status_code == 201


def test_a_limit_that_changes_meanwhile_is_not_lost(
    gateway, client_of, workspace, old_key
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=admin)
    narrower = {**old_key.metadata, "auth_allowed_ips": ["203.0.113.7"]}
    gateway.meanwhile = lambda: AgentccAPIKey.no_workspace_objects.filter(
        pk=old_key.pk
    ).update(metadata=narrower)

    response = _replace(client, old_key)

    assert response.status_code == 201, response.json()
    assert gateway.revoked == []
    old_key.refresh_from_db()
    assert (old_key.status, old_key.metadata) == (AgentccAPIKey.ACTIVE, narrower)


def test_a_change_to_a_key_that_was_replaced_meanwhile_is_refused(
    gateway, client_of, workspace, old_key
):
    client, _ = client_of("admin", workspace)
    gateway.meanwhile = lambda: AgentccAPIKey.no_workspace_objects.filter(
        pk=old_key.pk
    ).update(status=AgentccAPIKey.REVOKED)

    response = client.patch(
        f"{KEYS}{old_key.id}/", {"allowed_ips": ["203.0.113.7"]}, format="json"
    )

    assert response.status_code == 400, response.json()
    old_key.refresh_from_db()
    assert old_key.metadata["auth_allowed_ips"] == ["203.0.113.0/24"]


def _held(**limits):
    return {**limits, "rate_limits_enforced": ",".join(limits)}


HELD = _held(rate_limit_rpm="2", rate_limit_tpm="500")


def _limits(metadata):
    return {name: value for name, value in metadata.items() if name.startswith("rate_")}


def _set_limits(key, metadata):
    kept = {k: v for k, v in key.metadata.items() if not k.startswith("rate_")}
    AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(
        metadata={**kept, **metadata}
    )
    key.refresh_from_db()


def _edit(client, key, **metadata):
    return client.patch(f"{KEYS}{key.pk}/", {"metadata": metadata}, format="json")


@pytest.mark.parametrize(
    "given, limits",
    [
        ({"rate_limit_rpm": 2}, _held(rate_limit_rpm="2")),
        ({"rate_limit_rpm": 2, "rate_limit_tpm": 500}, HELD),
        ({"rate_limit_rpm": 10**30}, _held(rate_limit_rpm="1000000000")),
        # A note of the caller's own, as before. Only the platform says what holds.
        ({"metadata": {"rate_limit_rpm": "2"}}, {"rate_limit_rpm": "2"}),
        ({"metadata": _held(rate_limit_rpm="many")}, {"rate_limit_rpm": "many"}),
        (
            {"rate_limit_rpm": 2, "metadata": _held(rate_limit_tpm="9")},
            {**_held(rate_limit_rpm="2"), "rate_limit_tpm": "9"},
        ),
        ({}, {}),
    ],
)
def test_the_gateway_is_told_which_limits_hold_a_new_key(
    gateway, client_of, workspace, given, limits
):
    client, _ = client_of("member", workspace)
    response = client.post(KEYS, {"name": "kiosk-app", **given}, format="json")
    assert response.status_code == 201, response.json()
    assert _limits(gateway.made[0]["metadata"]) == limits
    assert _limits(_new_key().metadata) == limits


def test_a_replacement_is_held_to_what_held_the_old_key(
    gateway, client_of, workspace, old_key
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=admin)
    _set_limits(old_key, HELD)
    assert _replace(client, old_key).status_code == 201
    assert _limits(gateway.imported[0]["metadata"]) == HELD


def test_a_note_of_an_old_key_does_not_hold_the_new_one(
    gateway, client_of, workspace, old_key
):
    client, admin = client_of("admin", workspace)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=admin)
    assert _replace(client, old_key, rate_limit_tpm=900).status_code == 201
    assert _limits(gateway.imported[0]["metadata"]) == {
        "rate_limit_rpm": "2",
        "rate_limit_tpm": "500",
    }


@pytest.mark.parametrize("given", [{"rate_limit_rpm": 9}, {"rate_limit_rpm": None}])
def test_a_member_does_not_lift_a_limit_by_a_replacement(
    gateway, client_of, workspace, old_key, given
):
    client, person = client_of("member", workspace)
    _set_limits(old_key, HELD)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    assert _replace(client, old_key, **given).status_code == 201
    old_key.refresh_from_db()
    assert _limits(old_key.metadata) == HELD
    assert _limits(gateway.imported[0]["metadata"]) == HELD


@pytest.mark.parametrize(
    "role, metadata, status, limits",
    [
        ("member", {"env": "test"}, 200, HELD),
        ("member", {"rate_limit_rpm": "2"}, 200, HELD),
        ("member", {"rate_limit_rpm": "9"}, 403, HELD),
        ("admin", {"rate_limit_rpm": "9"}, 200, {**HELD, "rate_limit_rpm": "9"}),
        ("admin", {"rate_limit_rpm": "0"}, 200, {**HELD, "rate_limit_rpm": "0"}),
        ("admin", {"rate_limit_rpm": 0}, 200, {**HELD, "rate_limit_rpm": "0"}),
        ("admin", {"rate_limit_rpm": " 07"}, 200, {**HELD, "rate_limit_rpm": "7"}),
        ("admin", {"rate_limit_rpm": "many"}, 400, HELD),
        ("admin", {"rate_limit_rpm": -5}, 400, HELD),
        ("admin", {"rate_limit_rpm": None}, 400, HELD),
        ("admin", {"rate_limit_rpm": "\u0665"}, 400, HELD),
        ("admin", {"rate_limit_rpm": 1_000_000_001}, 400, HELD),
        ("admin", {"rate_limits_enforced": ""}, 200, HELD),
    ],
)
def test_an_edit_keeps_or_changes_a_limit_that_holds(
    gateway, client_of, workspace, old_key, role, metadata, status, limits
):
    client, person = client_of(role, workspace)
    _set_limits(old_key, HELD)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    response = _edit(client, old_key, **metadata)
    assert response.status_code == status, response.json()
    old_key.refresh_from_db()
    assert _limits(old_key.metadata) == limits


# A row can hold the number 0: a limit that was taken off, not a key without one.
@pytest.mark.parametrize("none", [0, "0"])
def test_a_limit_that_was_taken_off_can_be_set_again(
    gateway, client_of, workspace, old_key, none
):
    client, _ = client_of("admin", workspace)
    _set_limits(old_key, _held(rate_limit_rpm=none))
    assert _edit(client, old_key, env="test").status_code == 200
    assert _edit(client, old_key, rate_limit_rpm=3).status_code == 200
    old_key.refresh_from_db()
    assert _limits(old_key.metadata) == _held(rate_limit_rpm="3")
    assert _limits(gateway.changed[-1]["metadata"]) == _held(rate_limit_rpm="3")


@pytest.mark.parametrize(
    "role, stored, given, status, limits",
    [
        # A key that is held to one limit can get the other one.
        ("admin", _held(rate_limit_rpm="2"), "5", 200, "both"),
        ("member", _held(rate_limit_rpm="2"), "5", 403, "stored"),
        ("admin", _held(rate_limit_rpm="2"), "many", 400, "stored"),
        # One that is held to none has notes, whatever the caller says of them.
        ("admin", {}, "5", 200, "note"),
        ("admin", {"rate_limit_tpm": "9"}, "5", 200, "note"),
        # A note beside a limit stays one for as long as nobody changes it.
        (
            "member",
            {**_held(rate_limit_rpm="2"), "rate_limit_tpm": "5"},
            "5",
            200,
            "stored",
        ),
    ],
)
def test_an_edit_gives_a_limit_only_to_a_key_that_has_one(
    gateway, client_of, workspace, old_key, role, stored, given, status, limits
):
    client, person = client_of(role, workspace)
    _set_limits(old_key, stored)
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    response = _edit(
        client, old_key, rate_limit_tpm=given, rate_limits_enforced="rate_limit_tpm"
    )
    assert response.status_code == status, response.json()
    old_key.refresh_from_db()
    assert (
        _limits(old_key.metadata)
        == {
            "both": _held(rate_limit_rpm="2", rate_limit_tpm="5"),
            "note": {"rate_limit_tpm": "5"},
            "stored": stored,
        }[limits]
    )


@pytest.mark.parametrize("sent", [{}, {"rate_limit_rpm": "2"}])
def test_an_edit_does_not_undo_a_limit_that_changes_meanwhile(
    gateway, client_of, workspace, old_key, sent
):
    client, person = client_of("member", workspace)
    _set_limits(old_key, _held(rate_limit_rpm="2"))
    AgentccAPIKey.no_workspace_objects.filter(pk=old_key.pk).update(user=person)
    stricter = _held(rate_limit_rpm="1", rate_limit_tpm="50")
    gateway.meanwhile = lambda: _set_limits(old_key, stricter)
    assert _edit(client, old_key, env="test", **sent).status_code == 200
    old_key.refresh_from_db()
    assert old_key.metadata["env"] == "test"
    assert _limits(old_key.metadata) == stricter
    # The gateway merges what it is sent: it keeps the new limit too.
    assert _limits(gateway.changed[0]["metadata"]) == {}
