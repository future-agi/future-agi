"""Tests for org-budget non-org set-budget, hard_limit shapes, and key-following budgets."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey, AgentccOrgConfig, AgentccRequestLog
from agentcc.services import auth_bridge, config_push, org_config_writer
from agentcc.services.budget_validation import (
    budget_hard_limit_error,
    budget_keys_validation_error,
    match_budget_keys,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.key_budget_follow import follow_key_budget_on_rotation
from agentcc.services.org_budget import IN_FORCE, marked_org_budget, settle_org_budget
from agentcc.tests.mcp_upstream_oauth_helpers import member as make_member

SET_BUDGET = "/agentcc/gateways/default/set-budget/"
UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
ORG_CONFIGS = "/agentcc/org-configs/"
API_KEYS = "/agentcc/api-keys/"
SPEND_SUMMARY = "/agentcc/spend-summary/"

ORG_WARN = {"limit": 5000, "on_exceed": "warn"}
HARD_BLOCK = {"limit": 50, "on_exceed": "block"}
SYNC_FAILED = {"code": org_config_writer.GATEWAY_SYNC_FAILED, "message": "not taken"}


def _active_budgets(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    ).budgets


def _make_key(
    org,
    user,
    *,
    name,
    gw_id,
    owner="",
    prefix="pk-1",
    status=AgentccAPIKey.ACTIVE,
):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        user=user,
        name=name,
        owner=owner,
        gateway_key_id=gw_id,
        key_prefix=prefix,
        key_hash=f"hash-{gw_id}",
        status=status,
    )


ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


def _admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


@pytest.fixture
def push(monkeypatch):
    pushed = []

    def capture(_org, cfg):
        pushed.append(config_push._transform_budgets(cfg.budgets))
        return True

    monkeypatch.setattr(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        lambda self, org, cfg: capture(org, cfg),
    )
    monkeypatch.setattr(
        "agentcc.services.org_config_writer._push_to_gateway",
        lambda cfg, _push=None: [],
    )
    return pushed


@pytest.mark.parametrize("non_org_level", ["teams", "users", "keys", "tags"])
def test_settle_org_budget_keeps_hard_limit_mark_for_non_org_set_budget(non_org_level):
    before = {
        "enabled": True,
        "org_limit": ORG_WARN,
        "hard_limit": {**HARD_BLOCK, IN_FORCE: True},
    }
    after = {**before, non_org_level: {"entry": {"limit": 10}}}
    settled = settle_org_budget(after, before, set_level=non_org_level)
    assert marked_org_budget(settled) == ("hard_limit", {**HARD_BLOCK, IN_FORCE: True})


def test_settle_org_budget_still_clears_mark_for_organization_level():
    before = {
        "enabled": True,
        "org_limit": ORG_WARN,
        "hard_limit": {**HARD_BLOCK, IN_FORCE: True},
    }
    after = {**before, "organization": {"limit": 70, "action": "block"}}
    settled = settle_org_budget(after, before, set_level="organization")
    assert marked_org_budget(settled) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "level, payload",
    [
        ("teams", {"eng": {"limit": 20}}),
        ("users", {"ana": {"limit": 15}}),
        ("keys", {"live-key": {"limit": 10}}),
        ("tags", {"env:prod": {"limit": 25}}),
    ],
)
def test_set_budget_non_org_level_leaves_hard_limit_in_force(
    auth_client, user, push, level, payload
):
    org = user.organization
    _make_key(org, user, name="live-key", gw_id="gk-live")

    assert (
        auth_client.post(
            SET_BUDGET, {"level": "org_limit", "config": ORG_WARN}, format="json"
        ).status_code
        == 200
    )
    assert (
        auth_client.post(
            SET_BUDGET, {"level": "hard_limit", "config": HARD_BLOCK}, format="json"
        ).status_code
        == 200
    )
    assert marked_org_budget(_active_budgets(org))[0] == "hard_limit"

    reply = auth_client.post(
        SET_BUDGET, {"level": level, "config": payload}, format="json"
    )
    assert reply.status_code == 200, reply.json()
    budgets = _active_budgets(org)
    assert marked_org_budget(budgets)[0] == "hard_limit"
    assert push[-1]["org_limit"] == 50
    assert push[-1]["hard_limit"] is True


@pytest.mark.parametrize(
    "bad_budgets",
    [
        {"hardLimit": {"limit": 5000}},
        {"hardLimit": 25},
        {"hard_limit": 25},
        {"hard_limit": 25.5},
        {"hard_limit": "25"},
    ],
)
def test_budget_hard_limit_error_rejects_bad_shapes(bad_budgets):
    from agentcc.services.budget_validation import budget_hard_limit_error

    assert budget_hard_limit_error(bad_budgets) is not None


@pytest.mark.parametrize(
    "ok_budgets",
    [
        {"hard_limit": True},
        {"hard_limit": False},
        {"hard_limit": None},
        {"hard_limit": {"limit": 25, "on_exceed": "block"}},
        {"hardLimit": True},
        {"hardLimit": False},
        {"hardLimit": None},
        {"org_limit": 25},
    ],
)
def test_budget_hard_limit_error_allows_released_client_shapes(ok_budgets):
    from agentcc.services.budget_validation import budget_hard_limit_error

    assert budget_hard_limit_error(ok_budgets) is None


def test_budget_hard_limit_error_allows_untouched_legacy_value():
    stored = {"hardLimit": {"limit": 5000}, "org_limit": 100}
    assert (
        budget_hard_limit_error({**stored, "teams": {"a": {"limit": 5}}}, stored)
        is None
    )


@pytest.mark.parametrize(
    "field, stored_bool, incoming_num",
    [
        ("hard_limit", True, 1),
        ("hard_limit", True, 1.0),
        ("hard_limit", False, 0),
        ("hard_limit", False, 0.0),
        ("hardLimit", True, 1),
        ("hardLimit", True, 1.0),
        ("hardLimit", False, 0),
        ("hardLimit", False, 0.0),
    ],
)
def test_budget_hard_limit_error_rejects_numeric_values_over_stored_booleans(
    field, stored_bool, incoming_num
):
    stored = {"enabled": True, "org_limit": 100, field: stored_bool}
    incoming = {"enabled": True, "org_limit": 100, field: incoming_num}
    assert budget_hard_limit_error(incoming, stored) is not None


def test_budget_hard_limit_error_keeps_boolean_identity_and_legacy_migration():
    assert budget_hard_limit_error({"hard_limit": True}, {"hard_limit": True}) is None
    assert budget_hard_limit_error({"hard_limit": False}, {"hard_limit": False}) is None
    assert budget_hard_limit_error({"hard_limit": True}, {"hard_limit": 1}) is None
    assert budget_hard_limit_error({"hard_limit": False}, {"hard_limit": 0}) is None
    assert budget_hard_limit_error({"hard_limit": 1}, {"hard_limit": 1}) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field, stored_bool, incoming_num",
    [
        ("hard_limit", True, 1),
        ("hard_limit", True, 1.0),
        ("hard_limit", False, 0),
        ("hard_limit", False, 0.0),
        ("hardLimit", True, 1),
        ("hardLimit", False, 0),
    ],
)
def test_views_and_writer_reject_numeric_values_over_stored_booleans(
    auth_client, user, push, field, stored_bool, incoming_num
):
    org = user.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        budgets={"enabled": True, "org_limit": 100, field: stored_bool},
    )

    patch_reply = auth_client.post(
        UPDATE_CONFIG, {"budgets": {field: incoming_num}}, format="json"
    )
    assert patch_reply.status_code == 400, patch_reply.json()
    stored_after_patch = _active_budgets(org)[field]
    assert type(stored_after_patch) is bool
    assert stored_after_patch is stored_bool

    whole_reply = auth_client.post(
        ORG_CONFIGS,
        {"budgets": {"enabled": True, "org_limit": 100, field: incoming_num}},
        format="json",
    )
    assert whole_reply.status_code == 400, whole_reply.json()
    stored_after_whole = _active_budgets(org)[field]
    assert type(stored_after_whole) is bool
    assert stored_after_whole is stored_bool

    with pytest.raises(config_push.OrgConfigRejected):
        org_config_writer.write_config_version(
            org, {"budgets": {field: incoming_num}}, user=user
        )
    stored_after_writer = _active_budgets(org)[field]
    assert type(stored_after_writer) is bool
    assert stored_after_writer is stored_bool


@pytest.mark.django_db
@pytest.mark.parametrize(
    "patch_body",
    [
        {"hardLimit": {"limit": 5000}},
        {"hard_limit": 25},
        {"hardLimit": 25},
    ],
)
def test_update_config_refuses_uncounted_hard_limit_and_keeps_mark(
    auth_client, user, push, patch_body
):
    org = user.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        budgets={
            "enabled": True,
            "org_limit": ORG_WARN,
            "hard_limit": {**HARD_BLOCK, IN_FORCE: True},
        },
    )

    reply = auth_client.post(UPDATE_CONFIG, {"budgets": patch_body}, format="json")
    assert reply.status_code == 400, reply.json()
    budgets = _active_budgets(org)
    assert marked_org_budget(budgets) == ("hard_limit", {**HARD_BLOCK, IN_FORCE: True})
    assert "hardLimit" not in budgets


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_part",
    [
        {"hardLimit": {"limit": 5000}},
        {"hard_limit": 25},
    ],
)
def test_whole_config_and_shared_writer_refuse_bad_hard_limit(
    auth_client, user, push, bad_part
):
    org = user.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        budgets={
            "enabled": True,
            "org_limit": ORG_WARN,
            "hard_limit": {**HARD_BLOCK, IN_FORCE: True},
        },
    )

    reply = auth_client.post(
        ORG_CONFIGS,
        {"budgets": {"enabled": True, "org_limit": ORG_WARN, **bad_part}},
        format="json",
    )
    assert reply.status_code == 400, reply.json()

    with pytest.raises(config_push.OrgConfigRejected):
        org_config_writer.write_config_version(org, {"budgets": bad_part}, user=user)
    assert marked_org_budget(_active_budgets(org))[0] == "hard_limit"


@pytest.mark.django_db
def test_released_client_boolean_hard_limit_and_set_budget_alias_still_work(
    auth_client, user, push
):
    org = user.organization
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        budgets={"enabled": True, "org_limit": 100, "hardLimit": False},
    )
    assert (
        auth_client.post(
            UPDATE_CONFIG, {"budgets": {"hardLimit": True}}, format="json"
        ).status_code
        == 200
    )
    assert (
        auth_client.post(
            UPDATE_CONFIG, {"budgets": {"hard_limit": False}}, format="json"
        ).status_code
        == 200
    )
    assert (
        auth_client.post(
            SET_BUDGET,
            {"level": "hardLimit", "config": {"limit": 40, "on_exceed": "block"}},
            format="json",
        ).status_code
        == 200
    )
    assert _active_budgets(org)["hard_limit"]["limit"] == 40


@pytest.mark.django_db
class TestKeyBudgetFollowsTheKey:
    def test_renaming_key_moves_name_budget_to_gateway_key_id(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        key = _make_key(org, user, name="k1", gw_id="gk-1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"k1": {"limit": 10, "hard": True}}},
        )

        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply = auth_client.patch(
                f"{API_KEYS}{key.id}/", {"name": "k1-renamed"}, format="json"
            )

        assert reply.status_code == 200, reply.json()
        key.refresh_from_db()
        assert key.name == "k1-renamed"
        budgets = _active_budgets(org)
        assert "k1" not in budgets["keys"]
        assert budgets["keys"]["gk-1"] == {"limit": 10, "hard": True}

        # A second rename keeps the gateway_key_id entry intact without losing it.
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply2 = auth_client.patch(
                f"{API_KEYS}{key.id}/", {"name": "k1-third"}, format="json"
            )
        assert reply2.status_code == 200, reply2.json()
        assert _active_budgets(org)["keys"] == {"gk-1": {"limit": 10, "hard": True}}

    def test_member_renaming_own_key_keeps_its_key_budget(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        member_user, member_client = make_member(org, workspace)
        key = _make_key(org, member_user, name="dev-key", gw_id="gk-dev")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"dev-key": {"limit": 10, "hard": True}}},
        )

        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply = member_client.patch(
                f"{API_KEYS}{key.id}/", {"name": "other-name"}, format="json"
            )

        assert reply.status_code == 200, reply.json()
        budgets = _active_budgets(org)
        assert "dev-key" not in budgets["keys"]
        assert budgets["keys"]["gk-dev"] == {"limit": 10, "hard": True}

    def test_dormant_entry_never_begins_to_act_on_rename_or_create(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        key = _make_key(org, user, name="k1", gw_id="gk-1")
        # Dormant entry: no active key has name "ghost".
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"ghost": {"limit": 5, "hard": True}}},
        )

        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        gw.return_value.create_key.return_value = {
            "id": "gk-new",
            "key": "sk-test-value",
            "key_prefix": "pk-new",
        }
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            rename_reply = auth_client.patch(
                f"{API_KEYS}{key.id}/", {"name": "ghost"}, format="json"
            )
            create_reply = auth_client.post(API_KEYS, {"name": "ghost"}, format="json")

        assert rename_reply.status_code == 400, rename_reply.json()
        assert create_reply.status_code == 400, create_reply.json()
        key.refresh_from_db()
        assert key.name == "k1"
        gw.return_value.update_key.assert_not_called()
        gw.return_value.create_key.assert_not_called()

    def test_duplicate_key_names_keep_sibling_budget_and_refuse_ambiguous_new_save(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        k1 = _make_key(org, user, name="shared", gw_id="gk-1", prefix="pk-1")
        _make_key(org, user, name="shared", gw_id="gk-2", prefix="pk-2")

        # Adding a new key budget under the ambiguous duplicate name is refused;
        # saving under gateway_key_id succeeds.
        assert (
            budget_keys_validation_error(
                org, {"enabled": True, "keys": {"shared": {"limit": 10}}}
            )
            is not None
        )
        assert (
            budget_keys_validation_error(
                org, {"enabled": True, "keys": {"gk-1": {"limit": 10}}}
            )
            is None
        )

        # Pre-existing stored budget under "shared" still holds both keys.
        # Unrelated save is not blocked by the untouched stored entry.
        stored = {"enabled": True, "keys": {"shared": {"limit": 10, "hard": True}}}
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org, version=1, is_active=True, budgets=stored
        )
        assert (
            auth_client.post(
                UPDATE_CONFIG,
                {"budgets": {"teams": {"core": {"limit": 30}}}},
                format="json",
            ).status_code
            == 200
        )

        # Renaming k1 keeps "shared" for k2 AND attaches a copy to gk-1 for k1.
        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply = auth_client.patch(
                f"{API_KEYS}{k1.id}/", {"name": "k1-solo"}, format="json"
            )
        assert reply.status_code == 200, reply.json()
        keys_map = _active_budgets(org)["keys"]
        assert keys_map["shared"] == {"limit": 10, "hard": True}
        assert keys_map["gk-1"] == {"limit": 10, "hard": True}

    def test_spend_summary_reads_back_spend_by_gateway_key_id_across_rename(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        key = _make_key(org, user, name="k1", gw_id="gk-1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"k1": {"limit": 10, "hard": True}}},
        )
        now = datetime.now(UTC)
        AgentccRequestLog.objects.create(
            organization=org,
            workspace=workspace,
            request_id="req-before-rename",
            provider="openai",
            model="gpt-4o",
            api_key_id="gk-1",
            cost=Decimal("6.00"),
            status_code=200,
            metadata={"auth_key_name": "k1"},
            started_at=now,
        )

        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            assert (
                auth_client.patch(
                    f"{API_KEYS}{key.id}/", {"name": "k1-new"}, format="json"
                ).status_code
                == 200
            )

        AgentccRequestLog.objects.create(
            organization=org,
            workspace=workspace,
            request_id="req-after-rename",
            provider="openai",
            model="gpt-4o",
            api_key_id="gk-1",
            cost=Decimal("2.50"),
            status_code=200,
            metadata={"auth_key_name": "k1-new"},
            started_at=now,
        )

        with (
            patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
            patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        ):
            reply = _admin_client().get(f"{SPEND_SUMMARY}?period=total")
        assert reply.status_code == 200, reply.json()
        per_key = reply.json()["result"]["orgs"][str(org.id)]["per_key"]
        assert per_key["gk-1"] == pytest.approx(8.50, abs=0.01)

    def test_key_name_conflict_and_budgeted_owner_rules(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        member_user, member_client = make_member(org, workspace)
        _make_key(org, user, name="payroll", gw_id="gk-admin", owner="ana")
        own_key = _make_key(org, member_user, name="mine", gw_id="gk-mine", owner="me")
        own_ana_key = _make_key(
            org, member_user, name="mine-ana", gw_id="gk-mine-ana", owner="ana"
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {"payroll": {"limit": 10, "hard": True}},
                "users": {"ana": {"limit": 10, "hard": True}},
            },
        )

        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        gw.return_value.create_key.return_value = {
            "id": "gk-created",
            "key": "sk-test-value",
            "key_prefix": "pk-created",
        }
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            # Cannot rename or create a key with a name used by an existing key budget.
            assert (
                member_client.patch(
                    f"{API_KEYS}{own_key.id}/", {"name": "payroll"}, format="json"
                ).status_code
                == 400
            )
            assert (
                member_client.post(
                    API_KEYS, {"name": "payroll"}, format="json"
                ).status_code
                == 400
            )
            # Non-admin cannot change owner away from or into a budgeted user.
            assert (
                member_client.patch(
                    f"{API_KEYS}{own_ana_key.id}/", {"owner": "someone"}, format="json"
                ).status_code
                == 403
            )
            assert (
                member_client.patch(
                    f"{API_KEYS}{own_key.id}/", {"owner": "ana"}, format="json"
                ).status_code
                == 403
            )
            assert (
                member_client.post(
                    API_KEYS, {"name": "fresh", "owner": "ana"}, format="json"
                ).status_code
                == 403
            )
            # Non-admin can still edit unbudgeted owner text on own key.
            assert (
                member_client.patch(
                    f"{API_KEYS}{own_key.id}/", {"owner": "unbudgeted"}, format="json"
                ).status_code
                == 200
            )
            # Owner/Admin can assign a budgeted owner freely.
            assert (
                auth_client.post(
                    API_KEYS, {"name": "admin-fresh", "owner": "ana"}, format="json"
                ).status_code
                == 201
            )

    def test_dual_budget_key_preserves_both_entries_on_rename(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        key = _make_key(org, user, name="k1", gw_id="gk-1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {
                    "k1": {"limit": 10, "hard": True},
                    "gk-1": {"limit": 20, "hard": True},
                },
            },
        )
        gw = MagicMock()
        gw.return_value.update_key.return_value = {}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply = auth_client.patch(
                f"{API_KEYS}{key.id}/", {"name": "k1-next"}, format="json"
            )
        assert reply.status_code == 200, reply.json()
        assert _active_budgets(org)["keys"] == {
            "gk-1": {"limit": 20, "hard": True},
            "k1-next": {"limit": 10, "hard": True},
        }

    def test_same_name_rotation_keeps_budget_editable_and_matches_active_key(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        old_key = _make_key(org, user, name="svc-k1", gw_id="gk-1", prefix="pk-1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {"svc-k1": {"limit": 10, "hard": True}},
            },
        )

        gw = MagicMock()
        gw.return_value.create_key.return_value = {
            "id": "gk-2",
            "key": "sk-rotated-value",
            "key_prefix": "pk-2",
        }
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            rotate_reply = auth_client.post(
                API_KEYS,
                {
                    "name": "svc-k1",
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )
        assert rotate_reply.status_code == 201, rotate_reply.json()
        old_key.refresh_from_db()
        assert old_key.status == AgentccAPIKey.REVOKED
        new_key = AgentccAPIKey.no_workspace_objects.get(
            organization=org, gateway_key_id="gk-2"
        )
        assert new_key.status == AgentccAPIKey.ACTIVE

        # Active key wins over the revoked key even if revoked comes first.
        matched = match_budget_keys(
            org,
            _active_budgets(org),
            keys_of=lambda _org: [old_key, new_key],
        )["svc-k1"]
        assert matched["matched"] is True
        assert matched["key_id"] == str(new_key.id)
        assert matched["gateway_key_id"] == "gk-2"

        # Editing the budget under the rotated key's name succeeds on every save route.
        patch_reply = auth_client.post(
            UPDATE_CONFIG,
            {"budgets": {"keys": {"svc-k1": {"limit": 25, "hard": True}}}},
            format="json",
        )
        assert patch_reply.status_code == 200, patch_reply.json()
        assert _active_budgets(org)["keys"]["svc-k1"]["limit"] == 25

        set_reply = auth_client.post(
            SET_BUDGET,
            {"level": "keys", "config": {"svc-k1": {"limit": 30, "hard": True}}},
            format="json",
        )
        assert set_reply.status_code == 200, set_reply.json()
        assert _active_budgets(org)["keys"]["svc-k1"]["limit"] == 30

        whole_reply = auth_client.post(
            ORG_CONFIGS,
            {
                "budgets": {
                    "enabled": True,
                    "keys": {"svc-k1": {"limit": 35, "hard": True}},
                }
            },
            format="json",
        )
        assert whole_reply.status_code in (200, 201), whole_reply.json()
        assert _active_budgets(org)["keys"]["svc-k1"]["limit"] == 35

    def test_revoked_and_recreated_same_name_key_allows_set_budget(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        old_key = _make_key(
            org,
            user,
            name="prod-k1",
            gw_id="gk-old",
            prefix="pk-old",
            status=AgentccAPIKey.REVOKED,
        )
        new_key = _make_key(
            org,
            user,
            name="prod-k1",
            gw_id="gk-new",
            prefix="pk-new",
            status=AgentccAPIKey.ACTIVE,
        )

        reply = auth_client.post(
            SET_BUDGET,
            {"level": "keys", "config": {"prod-k1": {"limit": 15, "hard": True}}},
            format="json",
        )
        assert reply.status_code == 200, reply.json()
        assert _active_budgets(org)["keys"]["prod-k1"]["limit"] == 15

        matched = match_budget_keys(
            org,
            _active_budgets(org),
            keys_of=lambda _org: [old_key, new_key],
        )["prod-k1"]
        assert matched["key_id"] == str(new_key.id)
        assert matched["gateway_key_id"] == "gk-new"

    def test_rotation_to_new_name_follows_key_budget_preserving_fields(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        full_entry = {
            "limit": 42,
            "on_exceed": "block",
            "period": "daily",
            "per_model": {"gpt-4o": 15},
        }
        k_revoke = _make_key(
            org, user, name="svc-rot", gw_id="gk-rot-1", prefix="pk-r1"
        )
        k_keep = _make_key(
            org, user, name="svc-keep", gw_id="gk-keep-1", prefix="pk-k1"
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {
                    "svc-rot": full_entry,
                    "svc-keep": full_entry,
                },
            },
        )

        gw = MagicMock()
        gw.return_value.create_key.side_effect = [
            {"id": "gk-rot-2", "key": "sk-rot-2", "key_prefix": "pk-r2"},
            {"id": "gk-keep-2", "key": "sk-keep-2", "key_prefix": "pk-k2"},
        ]
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            r_revoke = auth_client.post(
                API_KEYS,
                {
                    "name": "svc-rot-v2",
                    "rotates_key_id": str(k_revoke.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )
            r_keep = auth_client.post(
                API_KEYS,
                {
                    "name": "svc-keep-v2",
                    "rotates_key_id": str(k_keep.id),
                    "revoke_rotated_key": False,
                },
                format="json",
            )

        assert r_revoke.status_code == 201, r_revoke.json()
        assert r_keep.status_code == 201, r_keep.json()
        keys_map = _active_budgets(org)["keys"]
        assert "svc-rot" not in keys_map
        assert keys_map["gk-rot-2"] == full_entry
        assert keys_map["svc-keep"] == full_entry
        assert keys_map["gk-keep-2"] == full_entry

    def test_rotate_secret_keeps_gateway_key_id_budget(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        entry = {
            "limit": 60,
            "on_exceed": "block",
            "period": "monthly",
            "per_model": {"gpt-4o-mini": 10},
        }
        key = _make_key(org, user, name="sec-k1", gw_id="gk-sec-1", prefix="pk-s1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"gk-sec-1": entry}},
        )

        gw = MagicMock()
        gw.return_value.import_keys.return_value = {"received": 1, "loaded": 1}
        with patch("agentcc.services.auth_bridge.get_gateway_client", gw):
            reply = auth_client.post(
                f"{API_KEYS}{key.id}/rotate-secret/",
                {"grace_period": "24h"},
                format="json",
            )
        assert reply.status_code == 200, reply.json()
        assert _active_budgets(org)["keys"] == {"gk-sec-1": entry}
        matched = match_budget_keys(org, _active_budgets(org))["gk-sec-1"]
        assert matched["matched"] is True
        assert matched["key_id"] == str(key.id)

    def test_follow_key_budget_on_rotation_rekeys_gateway_key_id(self, user, push):
        org = user.organization
        entry = {
            "limit": 75,
            "on_exceed": "block",
            "period": "weekly",
            "per_model": {"gpt-4o-mini": 25},
        }
        old_key = _make_key(org, user, name="gw-k1", gw_id="gk-old-id", prefix="pk-o")
        new_key = _make_key(org, user, name="gw-k1", gw_id="gk-new-id", prefix="pk-n")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"gk-old-id": entry}},
        )

        # revoke_rotated_key=False copies the budget and keeps old_gw_id.
        assert (
            follow_key_budget_on_rotation(
                org, old_key, new_key, revoke_rotated_key=False, user=user
            )
            is True
        )
        assert _active_budgets(org)["keys"] == {
            "gk-old-id": entry,
            "gk-new-id": entry,
        }

        # revoke_rotated_key=True moves the budget and removes old_gw_id.
        third_key = _make_key(
            org, user, name="gw-k1-v3", gw_id="gk-third-id", prefix="pk-t"
        )
        assert (
            follow_key_budget_on_rotation(
                org, new_key, third_key, revoke_rotated_key=True, user=user
            )
            is True
        )
        keys_map = _active_budgets(org)["keys"]
        assert "gk-new-id" not in keys_map
        assert keys_map["gk-third-id"] == entry
        assert keys_map["gk-old-id"] == entry

    def test_follow_key_budget_on_rotation_merges_stricter_entry_and_drops_revoked_source_on_collision(
        self, user, push
    ):
        org = user.organization
        old_key = _make_key(org, user, name="old-svc", gw_id="gk-src", prefix="pk-s")
        new_key = _make_key(org, user, name="new-svc", gw_id="gk-dst", prefix="pk-d")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {
                    "gk-src": {
                        "limit": 20,
                        "period": "daily",
                        "on_exceed": "block",
                        "per_model": {"gpt-4o": 10, "claude-3-5-sonnet": 5},
                    },
                    "gk-dst": {
                        "limit": 50,
                        "period": "monthly",
                        "on_exceed": "warn",
                        "per_model": {"gpt-4o": 30},
                    },
                    "old-svc": {
                        "limit": 15,
                        "period": "weekly",
                        "on_exceed": "throttle",
                        "throttle_rpm": 2,
                    },
                },
            },
        )

        assert (
            follow_key_budget_on_rotation(
                org, old_key, new_key, revoke_rotated_key=True, user=user
            )
            is True
        )
        keys_map = _active_budgets(org)["keys"]
        assert "gk-src" not in keys_map
        assert "old-svc" not in keys_map
        assert keys_map["gk-dst"] == {
            "limit": 15,
            "period": "monthly",
            "on_exceed": "block",
            "per_model": {"gpt-4o": 10, "claude-3-5-sonnet": 5},
        }

    def test_rotation_collision_with_total_period_preserves_lifetime_cap(
        self, user, push
    ):
        org = user.organization
        old_key = _make_key(org, user, name="old-life", gw_id="gk-life-src")
        new_key = _make_key(org, user, name="new-life", gw_id="gk-life-dst")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {
                    "gk-life-src": {
                        "limit": 100,
                        "period": "total",
                        "on_exceed": "block",
                    },
                    "gk-life-dst": {
                        "limit": 25,
                        "period": "daily",
                        "on_exceed": "warn",
                    },
                },
            },
        )

        assert (
            follow_key_budget_on_rotation(
                org, old_key, new_key, revoke_rotated_key=True, user=user
            )
            is True
        )
        keys_map = _active_budgets(org)["keys"]
        assert "gk-life-src" not in keys_map
        assert keys_map["gk-life-dst"] == {
            "limit": 25,
            "period": "total",
            "on_exceed": "block",
        }

    def test_rotation_follows_budget_before_gateway_revoke(
        self, auth_client, user, workspace, push
    ):
        org = user.organization
        old_key = _make_key(org, user, name="rot-ord", gw_id="gk-ord-1", prefix="pk-1")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {"rot-ord": {"limit": 40, "on_exceed": "block"}},
            },
        )

        events: list[str] = []
        gw = MagicMock()
        gw.return_value.create_key.return_value = {
            "id": "gk-ord-2",
            "key": "sk-rotated-once",
            "key_prefix": "pk-2",
        }
        gw.return_value.revoke_key.side_effect = lambda *_a, **_kw: (
            events.append("revoke") or {}
        )

        def record_follow(*args, **kwargs):
            events.append("follow")
            return follow_key_budget_on_rotation(*args, **kwargs)

        with (
            patch("agentcc.services.auth_bridge.get_gateway_client", gw),
            patch(
                "agentcc.views.api_key.follow_key_budget_on_rotation",
                side_effect=record_follow,
            ),
        ):
            ok_reply = auth_client.post(
                API_KEYS,
                {
                    "name": "rot-ord-v2",
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )
        assert ok_reply.status_code == 201, ok_reply.json()
        assert events == ["follow", "revoke"]

    @pytest.mark.parametrize("revoke_rotated_key", [True, False])
    @pytest.mark.parametrize(
        "push_answer",
        [
            pytest.param(RuntimeError("budget sync failed"), id="push-raises"),
            pytest.param([[SYNC_FAILED]], id="gateway-refuses-the-push"),
        ],
    )
    @pytest.mark.parametrize(
        "revoke_error",
        [
            pytest.param(None, id="revoke-works"),
            pytest.param(GatewayClientError("down", status_code=503), id="revoke-503"),
            pytest.param(RuntimeError("no route"), id="revoke-raises"),
        ],
    )
    def test_rotation_whose_budget_does_not_follow_leaves_no_usable_new_key(
        self,
        auth_client,
        user,
        workspace,
        revoke_rotated_key,
        push_answer,
        revoke_error,
    ):
        org = user.organization
        old_key = _make_key(
            org, user, name="rot-fail", gw_id="gk-fail-1", prefix="pk-f"
        )
        budgets = {
            "enabled": True,
            "keys": {"rot-fail": {"limit": 40, "on_exceed": "block"}},
        }
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org, version=1, is_active=True, budgets=budgets
        )
        gw = MagicMock()
        gw.return_value.create_key.return_value = {
            "id": "gk-fail-2",
            "key": "sk-never-shown",
            "key_prefix": "pk-g",
        }
        gw.return_value.revoke_key.side_effect = revoke_error

        with (
            patch("agentcc.services.auth_bridge.get_gateway_client", gw),
            patch(
                "agentcc.services.org_config_writer._push_to_gateway",
                side_effect=push_answer,
            ),
            patch("agentcc.views.api_key.logger") as log,
        ):
            reply = auth_client.post(
                API_KEYS,
                {
                    "name": "rot-fail-v2",
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": revoke_rotated_key,
                },
                format="json",
            )

        assert reply.status_code == 409, reply.json()
        assert reply.json()["code"] == "key_budget_not_moved"
        assert "sk-never-shown" not in reply.content.decode()
        old_key.refresh_from_db()
        assert old_key.status == AgentccAPIKey.ACTIVE
        assert _active_budgets(org) == budgets

        # The new key is ended here, and in no list that a gateway loads keys from.
        new_key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id="gk-fail-2")
        assert new_key.status == AgentccAPIKey.REVOKED
        with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
            listed = _admin_client().get(f"{API_KEYS}bulk/")
        assert listed.status_code == 200, listed.content
        assert old_key.key_hash in listed.content.decode()
        assert new_key.key_hash not in listed.content.decode()

        # An end that the gateway did not confirm is said, logged and tried again.
        unconfirmed = revoke_error is not None
        assert ("did not confirm that it ended" in reply.content.decode()) == (
            unconfirmed
        )
        assert log.error.called == unconfirmed
        assert ("gk-fail-2" in auth_bridge.pending_orphan_gateway_key_ids()) == (
            unconfirmed
        )
        assert gw.return_value.revoke_key.call_count == (3 if unconfirmed else 1)
        if unconfirmed:
            back = MagicMock()
            back.return_value.list_keys.return_value = {
                "data": [
                    {
                        "id": "gk-fail-2",
                        "status": "active",
                        "source": "sync",
                        "key_prefix": new_key.key_prefix,
                        "metadata": {"org_id": str(org.id)},
                    }
                ]
            }
            with patch("agentcc.services.auth_bridge.get_gateway_client", back):
                auth_bridge.sync_keys(org=org)
            back.return_value.revoke_key.assert_called_once_with("gk-fail-2")
            new_key.refresh_from_db()
            assert new_key.status == AgentccAPIKey.REVOKED

    def test_rotation_gives_the_new_key_its_budget_before_the_old_one_loses_it(
        self, auth_client, user, workspace
    ):
        """Undone after the first push, a gateway still has both budgets. The
        second only tidies up, so the gateway may miss it."""
        org = user.organization
        old_key = _make_key(org, user, name="rot-two", gw_id="gk-two-1", prefix="pk-1")
        entry = {"limit": 40, "on_exceed": "block"}
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": {"rot-two": entry}},
        )
        gw = MagicMock()
        gw.return_value.create_key.return_value = {
            "id": "gk-two-2",
            "key": "sk-shown-once",
            "key_prefix": "pk-2",
        }
        pushed = []

        def gateway(config, _push=None):
            pushed.append(config.budgets["keys"])
            return [] if len(pushed) == 1 else [SYNC_FAILED]

        with (
            patch("agentcc.services.auth_bridge.get_gateway_client", gw),
            patch("agentcc.services.org_config_writer._push_to_gateway", gateway),
        ):
            reply = auth_client.post(
                API_KEYS,
                {
                    "name": "rot-two-v2",
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )

        assert reply.status_code == 201, reply.json()
        assert pushed == [{"rot-two": entry, "gk-two-2": entry}, {"gk-two-2": entry}]
        assert _active_budgets(org)["keys"] == {"gk-two-2": entry}


class TestKeyBudgetMergeDirectionalInvariants:
    @pytest.mark.unit
    def test_missing_and_unknown_periods_never_loosen_in_either_direction(self):
        from agentcc.services.key_budget_follow import _merge_stricter_budget_entry

        # Default period (monthly) beats shorter explicit periods in both directions.
        for period in ("daily", "weekly"):
            a = _merge_stricter_budget_entry(
                {"limit": 15},
                {"limit": 20, "period": period},
            )
            b = _merge_stricter_budget_entry(
                {"limit": 20, "period": period},
                {"limit": 15},
            )
            assert a["limit"] == 15 and a["period"] == "monthly"
            assert b["limit"] == 15 and b["period"] == "monthly"

        # Lifetime "total" beats omitted default monthly in both directions.
        for left, right in (
            ({"limit": 15}, {"limit": 20, "period": "total"}),
            ({"limit": 20, "period": "total"}, {"limit": 15}),
        ):
            merged = _merge_stricter_budget_entry(left, right)
            assert merged["limit"] == 15
            assert merged["period"] == "total"

        # Org default_period is honored when an entry omits period.
        for left, right in (
            ({"limit": 15}, {"limit": 20, "period": "weekly"}),
            ({"limit": 20, "period": "weekly"}, {"limit": 15}),
        ):
            merged_total = _merge_stricter_budget_entry(
                left, right, default_period="total"
            )
            assert merged_total["period"] == "total"
            merged_daily = _merge_stricter_budget_entry(
                left, right, default_period="daily"
            )
            assert merged_daily["period"] == "weekly"

        # Gateway maps "hourly" and unknown period strings to monthly.
        for unknown_period in ("hourly", "quarterly"):
            for left, right in (
                (
                    {"limit": 15, "period": unknown_period},
                    {"limit": 20, "period": "daily"},
                ),
                (
                    {"limit": 20, "period": "daily"},
                    {"limit": 15, "period": unknown_period},
                ),
            ):
                merged = _merge_stricter_budget_entry(left, right)
                assert merged["limit"] == 15
                assert merged["period"] == "monthly"

    @pytest.mark.unit
    def test_missing_action_defaults_to_block_in_either_direction(self):
        from agentcc.services.key_budget_follow import _merge_stricter_budget_entry

        for weaker in (
            {"limit": 20, "on_exceed": "warn"},
            {"limit": 20, "on_exceed": "throttle", "throttle_rpm": 5},
            {"limit": 20, "action": "warn"},
        ):
            for left, right in (({"limit": 50}, weaker), (weaker, {"limit": 50})):
                merged = _merge_stricter_budget_entry(left, right)
                action_val = merged.get("on_exceed") or merged.get("action")
                assert action_val == "block"
                assert merged["limit"] == 20

        for left, right in (
            ({"limit": 50}, {"limit": 20, "hard": False}),
            ({"limit": 20, "hard": False}, {"limit": 50}),
        ):
            merged = _merge_stricter_budget_entry(left, right)
            assert merged.get("hard") is True
            assert merged["limit"] == 20

    @pytest.mark.unit
    def test_zero_negative_none_and_nonnumeric_limit_edges(self):
        from agentcc.services.key_budget_follow import _merge_stricter_budget_entry

        for bad_limit in (0, -10, None, "50", True, False):
            a = _merge_stricter_budget_entry(
                {"limit": bad_limit, "period": "daily"},
                {"limit": 25, "period": "weekly"},
            )
            b = _merge_stricter_budget_entry(
                {"limit": 25, "period": "weekly"},
                {"limit": bad_limit, "period": "daily"},
            )
            assert a["limit"] == 25 and a["period"] == "weekly"
            assert b["limit"] == 25 and b["period"] == "weekly"

        merged_num = _merge_stricter_budget_entry(
            50, {"limit": 20, "period": "daily", "on_exceed": "warn"}
        )
        assert merged_num["limit"] == 20
        assert merged_num["period"] == "monthly"
        assert merged_num["on_exceed"] == "block"

    @pytest.mark.integration
    def test_rotation_collision_honors_org_default_period_and_implicit_block(
        self, user, push
    ):
        org = user.organization
        old_key = _make_key(org, user, name="old-def", gw_id="gk-def-src")
        new_key = _make_key(org, user, name="new-def", gw_id="gk-def-dst")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "default_period": "total",
                "keys": {
                    "gk-def-src": {"limit": 15},
                    "gk-def-dst": {
                        "limit": 20,
                        "period": "daily",
                        "hard": False,
                    },
                },
            },
        )
        assert (
            follow_key_budget_on_rotation(
                org, old_key, new_key, revoke_rotated_key=True, user=user
            )
            is True
        )
        keys_map = _active_budgets(org)["keys"]
        assert "gk-def-src" not in keys_map
        assert keys_map["gk-def-dst"] == {
            "limit": 15,
            "period": "total",
            "hard": True,
        }

    @pytest.mark.integration
    def test_rotation_collision_tightening_succeeds_on_hosted_gateway_while_direct_edit_refuses(
        self, user, push, monkeypatch
    ):
        from agentcc.services import org_config_writer

        monkeypatch.setattr(org_config_writer, "_is_hosted_gateway", lambda: True)
        org = user.organization
        old_key = _make_key(org, user, name="old-hosted", gw_id="gk-hosted-src")
        new_key = _make_key(org, user, name="new-hosted", gw_id="gk-hosted-dst")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "keys": {
                    "gk-hosted-src": {
                        "limit": 100,
                        "period": "total",
                        "on_exceed": "block",
                    },
                    "gk-hosted-dst": {
                        "limit": 25,
                        "period": "daily",
                        "on_exceed": "warn",
                    },
                },
            },
        )

        # Direct API/config save changing an existing key period still refuses on hosted.
        with pytest.raises(org_config_writer.BudgetPeriodChangeRefused):
            org_config_writer.write_config_version(
                org,
                {
                    "budgets": {
                        "keys": {
                            "gk-hosted-dst": {
                                "limit": 25,
                                "period": "total",
                                "on_exceed": "block",
                            }
                        }
                    }
                },
                ledger_status="unknown",
            )

        # Rotation collision merge tightens daily -> total cleanly on hosted.
        assert (
            follow_key_budget_on_rotation(
                org, old_key, new_key, revoke_rotated_key=True, user=user
            )
            is True
        )
        keys_map = _active_budgets(org)["keys"]
        assert "gk-hosted-src" not in keys_map
        assert keys_map["gk-hosted-dst"] == {
            "limit": 25,
            "period": "total",
            "on_exceed": "block",
        }

        # Shortening an existing period still refuses even with allow_budget_period_tightening.
        def _shorten(cfg):
            cfg.budgets["keys"]["gk-hosted-dst"]["period"] = "daily"

        with pytest.raises(org_config_writer.BudgetPeriodChangeRefused):
            org_config_writer.write_config_version_with(
                org,
                _shorten,
                ledger_status="unknown",
                allow_budget_period_tightening=True,
            )
