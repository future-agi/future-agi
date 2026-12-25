"""An approval rule cannot be switched on where the gateway has no store for
approvals: every call that needs one would be refused and nobody could ever
approve it. The gateway's readiness answer says whether it has one."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import approval_store as service
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_approval_client import MCPApprovalsUnavailable
from agentcc.views.mcp_approvals import (
    APPROVALS_UNAVAILABLE_MESSAGES,
    NO_STORE_UNAVAILABLE_MESSAGE,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level

UPDATE = "/agentcc/gateways/default/update-config/"
CONFIGS = "/agentcc/org-configs/"
BUNDLES = "/agentcc/connectors/virtual-bundles/"
STATUS = "/agentcc/gateways/default/mcp-status/"
APPROVALS = "/agentcc/mcp/approvals/"
ON = {"require": "write", "validity": "once"}

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def gateway():
    """The gateway as the server sees it; ``says`` is its readiness answer."""
    cache.clear()
    state = SimpleNamespace(
        says={"status": "ready", "admission_cap_ledger": "absent"}, asked=0
    )

    def ready():
        state.asked += 1
        if isinstance(state.says, Exception):
            raise state.says
        return state.says

    client = SimpleNamespace(base_url="http://gateway:8080", ready_check=ready)
    with patch.object(service, "get_gateway_client", return_value=client):
        yield state
    cache.clear()


@pytest.fixture(autouse=True)
def pushed():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.services.connector_virtual_bundles.push_org_config",
            return_value=True,
        ),
    ):
        yield


def _store(organization, approval=None):
    entry = {"members": ["stock"], **({"approval": approval} if approval else {})}
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {"stock": {"url": "https://stock.example.com/mcp"}},
            "virtual_servers": {"shop": entry},
        },
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _patch(approval, slug="shop"):
    return {"mcp": {"virtual_servers": {slug: {"approval": approval}}}}


def _refused(response):
    assert response.status_code == 409, response.json()
    assert service.NO_STORE_MESSAGE in str(response.json())
    assert service.NO_STORE_CODE in str(response.json())


def _client_with_role(organization, workspace, role, level):
    user = User.objects.create_user(
        email=f"{role.lower()}-store-{organization.id}@example.com",
        password="testpassword123",
        name=role,
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


class TestSwitchingOn:
    @pytest.mark.parametrize("require", ["listed", "write", "destructive"])
    def test_refused_without_a_store(self, gateway, auth_client, organization, require):
        _store(organization)
        _refused(
            auth_client.post(
                UPDATE,
                _patch({"require": require, "tools": ["stock/set"]}),
                format="json",
            )
        )
        assert _active(organization).version == 1

    def test_refused_for_an_admin_and_never_reached_by_a_member(
        self, gateway, organization, workspace
    ):
        _store(organization)
        admin = _client_with_role(organization, workspace, "Admin", Level.ADMIN)
        _refused(admin.post(UPDATE, _patch(ON), format="json"))
        gateway.asked = 0
        member = _client_with_role(organization, workspace, "Member", Level.MEMBER)
        response = member.post(UPDATE, _patch(ON), format="json")
        assert response.status_code == 403, response.json()
        assert gateway.asked == 0

    def test_refused_for_a_new_server_and_for_a_rule_that_is_off(
        self, gateway, auth_client, organization
    ):
        _store(organization, {"require": "none"})
        _refused(auth_client.post(UPDATE, _patch(ON), format="json"))
        _refused(
            auth_client.post(
                UPDATE,
                {
                    "mcp": {
                        "virtual_servers": {
                            "new": {"members": ["stock"], "approval": ON}
                        }
                    }
                },
                format="json",
            )
        )

    def test_refused_on_a_whole_config(self, gateway, auth_client, organization):
        stored = _store(organization)
        mcp = {
            **stored.mcp,
            "virtual_servers": {"shop": {"members": ["stock"], "approval": ON}},
        }
        _refused(auth_client.post(CONFIGS, {"mcp": mcp}, format="json"))
        assert _active(organization).version == 1

    def test_refused_for_a_bundle_unless_it_asks_for_none(
        self, gateway, auth_client, organization
    ):
        _store(organization)
        bundle = {"slug": "desk", "connectors": ["stock"], "mode": "direct"}
        # Approval is what a bundle asks for when it does not say.
        _refused(auth_client.post(BUNDLES, bundle, format="json"))
        response = auth_client.post(
            BUNDLES, {**bundle, "require_approval_for_write": False}, format="json"
        )
        assert response.status_code == 200, response.json()
        saved = _active(organization).mcp["virtual_servers"]["desk"]
        assert saved["approval"] == {"require": "none"}

    @pytest.mark.parametrize(
        "says",
        [
            {"admission_cap_ledger": "ready"},
            # Redis is set and does not answer right now: it has a store.
            {"admission_cap_ledger": "unavailable"},
            {"status": "ready"},
            ["not", "an", "object"],
            GatewayClientError("still starting", status_code=503),
        ],
    )
    def test_allowed_unless_the_gateway_says_it_has_none(
        self, gateway, auth_client, organization, says
    ):
        gateway.says = says
        _store(organization)
        response = auth_client.post(UPDATE, _patch(ON), format="json")
        assert response.status_code == 200, response.json()
        shop = _active(organization).mcp["virtual_servers"]["shop"]
        assert shop["approval"]["require"] == "write"


class TestARuleThatIsOn:
    def test_can_be_switched_off_or_kept(self, gateway, auth_client, organization):
        _store(organization, ON)
        kept = auth_client.post(
            UPDATE, _patch({**ON, "ttl_seconds": 60}), format="json"
        )
        assert kept.status_code == 200, kept.json()
        off = auth_client.post(UPDATE, _patch({"require": "none"}), format="json")
        assert off.status_code == 200, off.json()
        shop = _active(organization).mcp["virtual_servers"]["shop"]
        assert shop["approval"]["require"] == "none"
        _refused(auth_client.post(UPDATE, _patch(ON), format="json"))

    def test_other_changes_do_not_ask_the_gateway(
        self, gateway, auth_client, organization
    ):
        _store(organization, ON)
        response = auth_client.post(
            UPDATE,
            {"mcp": {"virtual_servers": {"shop": {"title": "Shop"}}}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        assert gateway.asked == 0


class TestWhatTheConsoleReads:
    @pytest.mark.parametrize(
        ("ledger", "store"), [("absent", False), ("ready", True), ("unavailable", True)]
    )
    def test_status_says_whether_there_is_a_store(
        self, gateway, auth_client, ledger, store
    ):
        gateway.says = {"admission_cap_ledger": ledger}
        with patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value={"mcp_enabled": True},
        ):
            for _ in range(2):
                response = auth_client.get(STATUS)
                assert response.status_code == 200, response.json()
                features = response.json()["result"]["features"]
                assert features["approval_store"] is store
        # A page polls the status, so the answer is kept for a minute.
        assert gateway.asked == 1

    @pytest.mark.parametrize(
        ("caps", "asked"),
        [
            # MCP is on, and the gateway is too old to name its ledger.
            ({"mcp_enabled": True}, 1),
            # There are no approvals without MCP, so nothing is asked.
            ({"mcp_enabled": False}, 0),
            ({}, 0),
            ({"reason": "gateway_unreachable"}, 0),
        ],
    )
    def test_status_leaves_it_out_when_the_gateway_does_not_say(
        self, gateway, auth_client, caps, asked
    ):
        gateway.says = {"status": "ready"}
        with patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value=caps,
        ):
            response = auth_client.get(STATUS)
        assert "approval_store" not in response.json()["result"]["features"]
        assert gateway.asked == asked

    @pytest.mark.parametrize(
        ("ledger", "words"),
        [
            ("absent", NO_STORE_UNAVAILABLE_MESSAGE),
            (
                "unavailable",
                APPROVALS_UNAVAILABLE_MESSAGES[MCPApprovalsUnavailable],
            ),
        ],
    )
    def test_the_approvals_list_says_what_is_missing(
        self, gateway, auth_client, ledger, words
    ):
        gateway.says = {"admission_cap_ledger": ledger}
        with patch(
            "agentcc.views.mcp_approvals.reconcile_organization",
            side_effect=MCPApprovalsUnavailable(),
        ):
            response = auth_client.get(APPROVALS)
        assert response.status_code == 503
        assert response.json()["message"] == words
