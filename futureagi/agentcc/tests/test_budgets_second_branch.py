"""Tests for org-budget non-org set-budget, hard_limit shapes, and key-following budgets."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey, AgentccOrgConfig, AgentccRequestLog
from agentcc.services import config_push, org_config_writer
from agentcc.services.budget_validation import budget_keys_validation_error
from agentcc.services.org_budget import IN_FORCE, marked_org_budget, settle_org_budget
from agentcc.tests.mcp_upstream_oauth_helpers import member as make_member

SET_BUDGET = "/agentcc/gateways/default/set-budget/"
UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
ORG_CONFIGS = "/agentcc/org-configs/"
API_KEYS = "/agentcc/api-keys/"
SPEND_SUMMARY = "/agentcc/spend-summary/"

ORG_WARN = {"limit": 5000, "on_exceed": "warn"}
HARD_BLOCK = {"limit": 50, "on_exceed": "block"}


def _active_budgets(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    ).budgets


def _make_key(org, user, *, name, gw_id, owner="", prefix="pk-1"):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        user=user,
        name=name,
        owner=owner,
        gateway_key_id=gw_id,
        key_prefix=prefix,
        key_hash=f"hash-{gw_id}",
        status=AgentccAPIKey.ACTIVE,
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


# ---------------------------------------------------------------------------
# 1. set-budget for teams/users/keys/tags keeps the marked Hard limit in force
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 2. update-config / org-configs / writer reject uncounted hardLimit & bare hard_limit
# ---------------------------------------------------------------------------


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
    from agentcc.services.budget_validation import budget_hard_limit_error

    stored = {"hardLimit": {"limit": 5000}, "org_limit": 100}
    assert (
        budget_hard_limit_error({**stored, "teams": {"a": {"limit": 5}}}, stored)
        is None
    )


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


# ---------------------------------------------------------------------------
# 3. A key's budget follows the key
# ---------------------------------------------------------------------------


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
