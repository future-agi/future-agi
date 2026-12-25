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
from agentcc.services import connector_virtual_bundles as bundles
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
        says={"status": "ready", "admission_cap_ledger": "absent"}, asked=0, waits=None
    )

    def ready(timeout=None):
        state.asked += 1
        state.waits = timeout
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


def _bundle(organization, approval=None, *, members=("stock",), own=None):
    """An organization with two servers and a saved bundle "desk"; ``own`` are
    the rules of the servers' own virtual servers."""
    own = {slug: {"members": [slug], "approval": a} for slug, a in (own or {}).items()}
    desk = {"desk": {"members": list(members), "approval": approval}}
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                name: {"url": f"https://{name}.example.com/mcp"}
                for name in ("stock", "bank")
            },
            "virtual_servers": {**own, **(desk if approval else {})},
        },
    )


def _save(client, connectors=("stock",), **sent):
    return client.post(
        BUNDLES,
        {"slug": "desk", "connectors": list(connectors), "mode": "direct", **sent},
        format="json",
    )


def _rule_of(organization, slug="desk"):
    return _active(organization).mcp["virtual_servers"][slug]["approval"]


@pytest.mark.parametrize("ledger", ["absent", "ready"], ids=["no store", "store"])
class TestTheRuleOfABundle:
    """A save never takes the rule of a bundle away without being told to: its
    calls would run unasked from then on."""

    @pytest.fixture(autouse=True)
    def _ledger(self, gateway, ledger):
        gateway.says = {"admission_cap_ledger": ledger}

    @pytest.mark.parametrize("sent", [{}, {"require_approval_for_write": True}])
    @pytest.mark.parametrize(
        "rule",
        [
            {"require": "write", "validity": "ttl", "ttl_seconds": 60},
            {"require": "destructive", "validity": "once"},
        ],
    )
    def test_stays_when_the_save_is_about_something_else(
        self, auth_client, organization, rule, sent
    ):
        _bundle(organization, rule)
        response = _save(auth_client, **sent)
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["mode"] == "direct"
        assert response.json()["result"]["require_approval_for_write"] is True
        assert _rule_of(organization) == rule

    @pytest.mark.parametrize("sent", [{}, {"require_approval_for_write": False}])
    def test_of_listed_tools_stays_too(self, auth_client, organization, sent):
        rule = {"require": "listed", "tools": ["stock/set"], "validity": "once"}
        _bundle(organization, rule)
        response = _save(auth_client, **sent)
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["approval"] == rule
        assert _rule_of(organization) == rule

    @pytest.mark.parametrize(
        "sent",
        [
            {"require_approval_for_write": False},
            {"approval_policy": {"mode": "listed"}},
        ],
    )
    def test_is_not_dropped_by_a_page_that_does_not_know_it(
        self, auth_client, organization, sent
    ):
        _bundle(organization, ON)
        response = _save(auth_client, **sent)
        assert response.status_code == 409, response.json()
        assert response.json()["code"] == bundles.BUNDLE_APPROVAL_RULE_ON
        assert bundles.RULE_WOULD_GO_MESSAGE in str(response.json())
        assert _active(organization).version == 1

    @pytest.mark.parametrize(
        "sent",
        [
            {
                "require_approval_for_write": False,
                "approval_policy": {"mode": "none"},
            },
            {"approval_policy": {"mode": "none"}},
        ],
    )
    def test_goes_when_the_request_says_so(
        self, auth_client, organization, ledger, sent
    ):
        # The member has a rule of its own: it is not why the bundle's stays.
        _bundle(organization, ON, own={"stock": ON})
        response = _save(auth_client, **sent)
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["require_approval_for_write"] is False
        assert _rule_of(organization) == {"require": "none"}
        again = _save(auth_client, require_approval_for_write=True)
        assert again.status_code == (409 if ledger == "absent" else 200)

    def test_stays_off_when_it_is_off(self, auth_client, organization):
        _bundle(organization, {"require": "none"}, own={"stock": ON})
        response = _save(auth_client)
        assert response.status_code == 200, response.json()
        assert _rule_of(organization) == {"require": "none"}

    @pytest.mark.parametrize(
        ("own", "rule"),
        [
            (ON, ON),
            (
                {"require": "destructive", "validity": "ttl", "ttl_seconds": 60},
                {"require": "destructive", "validity": "ttl", "ttl_seconds": 60},
            ),
            (
                {"require": "listed", "tools": ["set", "stock/get"]},
                {
                    "require": "listed",
                    "tools": ["stock/get", "stock__set"],
                    "validity": "once",
                },
            ),
            # Switched off, with a list from before.
            ({"require": "none", "tools": ["set"]}, {"require": "none"}),
        ],
    )
    def test_of_a_member_comes_along_into_a_new_bundle(
        self, auth_client, organization, own, rule
    ):
        _bundle(organization, own={"stock": own})
        response = _save(auth_client, require_approval_for_write=False)
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["approval"] == rule
        assert response.json()["result"]["require_approval_for_write"] is (
            rule["require"] in ("write", "destructive")
        )
        assert _rule_of(organization) == rule

    def test_of_a_member_comes_along_when_the_member_comes_in(
        self, auth_client, organization
    ):
        _bundle(organization, {"require": "none"}, own={"stock": ON, "bank": ON})
        response = _save(
            auth_client, ["stock", "bank"], require_approval_for_write=False
        )
        assert response.status_code == 200, response.json()
        assert _rule_of(organization) == ON


@pytest.mark.parametrize(
    ("rules", "one"),
    [
        ([], {"require": "none"}),
        (
            [
                {"require": "destructive", "validity": "ttl", "ttl_seconds": 60},
                {"require": "write", "validity": "ttl", "ttl_seconds": 600},
            ],
            {"require": "write", "validity": "ttl", "ttl_seconds": 60},
        ),
        # The gateway's own 900 seconds count for the rule that does not say.
        (
            [{"require": "write", "ttl_seconds": 3600}, {"require": "destructive"}],
            {"require": "write", "validity": "once", "ttl_seconds": 900},
        ),
        # The gateway reads a list only under "listed": the tool in it may be a
        # plain write, which "destructive" lets through.
        (
            [{"require": "listed", "tools": ["a/b"]}, {"require": "destructive"}],
            {"require": "write", "validity": "once", "tools": ["a/b"]},
        ),
    ],
)
def test_one_rule_holds_what_each_rule_holds(rules, one):
    assert bundles._one_rule(rules) == one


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
        assert gateway.waits.connect + gateway.waits.read <= 2

    def test_a_gateway_that_did_not_answer_is_not_asked_again_at_once(
        self, gateway, auth_client, organization
    ):
        gateway.says = GatewayClientError("too slow")
        with patch(
            "agentcc.views.gateway.probe_gateway_runtime_capabilities",
            return_value={"mcp_enabled": True},
        ):
            for _ in range(2):
                features = auth_client.get(STATUS).json()["result"]["features"]
                assert "approval_store" not in features
        assert gateway.asked == 1
        # A save asks again, so what it saves does not follow from an old answer.
        gateway.says = {"admission_cap_ledger": "absent"}
        _store(organization)
        _refused(auth_client.post(UPDATE, _patch(ON), format="json"))
        assert gateway.asked == 2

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
