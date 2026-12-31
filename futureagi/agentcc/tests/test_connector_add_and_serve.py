"""A connector from the catalogue page to the config the gateway gets: the card,
the add, the stored key, what /mcp serves beside servers added by hand, and the
removal. Reads the packaged catalogue; only the gateway's answers are stubbed."""

import hashlib
import json
import re
import uuid

import pytest

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import config_push
from agentcc.services import connector_catalog as catalog
from agentcc.services.gateway_admin import mcp_probe
from agentcc.services.mcp_default_server import (
    DEFAULT_DESCRIPTION,
    with_connector_policies,
    with_default_server,
)
from agentcc.views import connector_catalog as catalog_views
from agentcc.views import gateway as gateway_views
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.django_db]

CATALOG = "/agentcc/connectors/catalog/"
GATEWAY = "/agentcc/gateways/default/"
KEY = "tvly-0123456789abcdef"
BY_HAND = {
    "url": "https://mcp.internal.example/mcp",
    "transport": "http",
    "auth": {"type": "bearer", "token": "by-hand-token"},
}


def _add_url(app_id):
    return f"/agentcc/connectors/apps/{app_id}/add/"


def _client(org, workspace, role, level):
    user = User.objects.create_user(
        email=f"conn-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Person",
        organization=org,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, role=role, level=level, is_active=True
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
def org():
    return Organization.objects.create(name=f"Conn-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def workspace(org):
    return Workspace.objects.create(name="Main", organization=org)


@pytest.fixture
def owner(org, workspace):
    return _client(org, workspace, OrganizationRoles.OWNER, Level.OWNER)


@pytest.fixture
def pushed(monkeypatch):
    """Every payload pushed, built as for the gateway."""
    out = []

    def push(org_id, config, **_):
        out.append(config_push._build_payload(org_id, config)["mcp"])
        return True

    monkeypatch.setattr(config_push, "push_org_config", push)
    monkeypatch.setattr(gateway_views, "push_org_config", push)
    return out


def _tool(name, *, read_only):
    return {
        "name": name,
        "title": name,
        "description": f"{name} tool",
        "read_only_hint": read_only,
        "destructive_hint": False,
        "revision": hashlib.sha256(name.encode()).hexdigest(),
    }


@pytest.fixture
def probe(monkeypatch):
    """The gateway's probe: lists a reading and a writing tool."""
    state = {"calls": [], "answer": None}
    tools = [_tool("find", read_only=True), _tool("write", read_only=False)]

    def run(org_id, url, **kwargs):
        state["calls"].append({"org_id": org_id, "url": url, **kwargs})
        return state["answer"] or {
            "ok": True,
            "era": "2025-06-18",
            "tools": tools,
            "tool_count": len(tools),
            "tools_hash": hashlib.sha256(b"tools").hexdigest(),
        }

    monkeypatch.setattr(mcp_probe, "probe", run)
    return state


@pytest.fixture
def live(monkeypatch):
    """What the gateway's status reports of each server."""
    servers = []

    class Client:
        def mcp_status(self, org_id=None):
            return {"servers": servers}

    monkeypatch.setattr(catalog_views, "get_gateway_client", Client)
    return servers


def _seed(org, mcp):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, mcp=mcp
    )


def _mcp(org):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    ).mcp


def _by_hand_org(org, access=None):
    mcp = {"enabled": True, "servers": {"internal": BY_HAND}}
    if access:
        mcp["access"] = {"default": access}
    _seed(org, mcp)


def _add(client, app_id="tavily", key=KEY, provider=None):
    body = {"url_variables": {}}
    if provider or key:
        body["provider"] = provider or "api-key"
    if key:
        body["credential"] = {"value": key}
    return client.post(_add_url(app_id), body, format="json")


def _served_at_mcp(mcp):
    """The members the gateway serves at /mcp (MCPDefaultVirtualServer): the
    org's default virtual server, else what was added by hand, if allowed."""
    for _, entry in sorted((mcp.get("virtual_servers") or {}).items()):
        access = entry.get("access") or {}
        if access.get("default_for_org", access.get("defaultForOrg")):
            return entry["members"]
    if (mcp.get("access") or {}).get("default") != "allow":
        return []
    return sorted(k for k, v in mcp["servers"].items() if not v.get("catalog_ref"))


# --- The card ---------------------------------------------------------------


def _card(client, app_id):
    response = client.get(f"{CATALOG}{app_id}/")
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_each_provider_says_which_credential_it_takes(owner, live):
    tavily = {p["id"]: p for p in _card(owner, "tavily")["providers"]}
    credential = tavily["api-key"]["credential"]
    assert {k: credential[k] for k in ("mode", "kind", "in", "name")} == {
        "mode": "shared",
        "kind": "api_key",
        "in": "query",
        "name": "tavilyApiKey",
    }
    assert tavily["api-key"]["account_modes"] == ["agent"]
    assert tavily["api-key"]["url_variables"] == []

    context7 = {p["id"]: p for p in _card(owner, "context7")["providers"]}["api-key"][
        "credential"
    ]
    assert (context7["mode"], context7["kind"], context7["in"]) == (
        "shared",
        "bearer",
        "header",
    )
    no_key = _card(owner, "cloudflare-docs-mcp")
    assert no_key["providers"][0]["credential"]["mode"] == "none"
    assert no_key["default_provider"] == "vendor-mcp"
    assert no_key["availability"] == "available"


def test_the_list_carries_the_same_cards_as_the_detail(owner, live):
    apps, page = [], 1
    while page:
        response = owner.get(CATALOG, {"limit": 200, "page": page})
        assert response.status_code == 200
        apps += response.data["results"]
        page = int(response.data["next"]) if response.data["next"] else None
    by_id = {app["id"]: app for app in apps}
    assert by_id["tavily"] == _card(owner, "tavily")

    offered = [
        app
        for app in apps
        if app.get("status") != "coming_soon"
        and any(
            (p.get("credential") or {}).get("mode") in ("none", "shared")
            and (p.get("credential") or {}).get("kind") != "managed_vendor"
            for p in app["providers"]
        )
    ]
    # Hundreds of vendor servers take a key; none was offered without the field.
    assert len(offered) > 200
    # An app without a way to connect says so, instead of offering a broken form.
    for app in apps:
        if app.get("status") == "coming_soon":
            assert app["default_provider"] is None


def test_a_missing_catalogue_answers_an_empty_list(owner, live, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(tmp_path / "none.json"))
    response = owner.get(CATALOG)
    assert response.status_code == 200
    assert response.data["results"] == []


# --- The add ----------------------------------------------------------------


def test_a_key_goes_to_the_vault_and_from_there_to_the_gateway(
    org, owner, pushed, probe, live
):
    response = _add(owner)

    assert response.status_code == 201, response.data
    result = response.data["result"]
    assert result["app"] == result["app_id"] == "tavily"
    assert result["mcp_enabled"] is True and result["gateway_synced"] is True
    assert result["credential"]["mode"] == "shared"
    # Checked with the provider before anything was saved.
    assert probe["calls"][0]["auth"]["value"] == KEY
    # Never stored in the config or returned.
    assert KEY not in json.dumps(_mcp(org))
    assert KEY not in json.dumps(response.data)
    row = AgentccMCPCredential.objects.get(organization=org)
    assert KEY not in row.encrypted_secret
    # What the gateway needs to call the provider.
    credential = pushed[-1]["servers"]["tavily"]["credential"]
    assert credential["credential_id"] == str(row.pk)
    assert credential["secret"] == {
        "type": "api_key",
        "in": "query",
        "name": "tavilyApiKey",
        "value": KEY,
    }

    live.append({"server_id": "tavily", "healthy": True, "tool_count": 2})
    card = _card(owner, "tavily")
    assert card["connected"] is True
    server = card["servers"][0]
    assert server["credential_mode"] == "shared"
    assert server["connected"] is True and server["healthy"] is True
    assert server["virtual_server"]["slug"] == "tavily"
    assert server["key_hint"] == KEY[-4:]
    assert KEY not in json.dumps(card)
    connected = owner.get(CATALOG, {"connected": "true"}).data["results"]
    assert [app["id"] for app in connected] == ["tavily"]


def test_a_server_that_does_not_answer_is_not_connected(owner, pushed, probe, live):
    assert _add(owner).status_code == 201
    live.append({"server_id": "tavily", "healthy": False, "last_error": "refused"})
    card = _card(owner, "tavily")
    assert card["connected"] is False
    assert card["servers"][0]["status"] == "unreachable"


def test_an_app_without_a_key(org, owner, pushed, probe, live):
    response = _add(owner, "cloudflare-docs-mcp", key=None)
    assert response.status_code == 201, response.data
    assert "auth" not in probe["calls"][0] or probe["calls"][0]["auth"] is None
    server = pushed[-1]["servers"]["cloudflare-docs-mcp"]
    assert server["url"] == "https://docs.mcp.cloudflare.com/mcp"
    assert server["credential"] == {"mode": "none"}
    assert not AgentccMCPCredential.objects.filter(organization=org).exists()
    card = _card(owner, "cloudflare-docs-mcp")
    assert card["connected"] is True
    assert card["servers"][0]["credential_mode"] == "none"


def test_a_refused_key_saves_nothing(org, owner, pushed, probe, live):
    probe["answer"] = {"ok": False, "error": "auth_required"}
    response = _add(owner)
    assert response.status_code == 400
    assert response.data["code"] == "connector_credential_rejected"
    assert KEY not in json.dumps(response.data)
    assert not AgentccOrgConfig.no_workspace_objects.filter(organization=org).exists()
    assert not AgentccMCPCredential.objects.filter(organization=org).exists()
    assert pushed == []


def test_a_key_app_is_not_added_without_its_key(org, owner, pushed, probe, live):
    response = owner.post(_add_url("tavily"), {"provider": "api-key"}, format="json")
    assert response.status_code == 400
    assert response.data["code"] == "connector_credential_required"
    assert probe["calls"] == []


def test_only_the_deployments_own_host_may_be_an_address():
    host = catalog.URLVariable("host", "Host", ".+", None, re.compile(".+"))
    runtime = "http://127.0.0.1:8090/brave-search/mcp"
    assert catalog.render_url(runtime, {}, {}, operator_host=True) == (runtime, {})
    with pytest.raises(catalog.ConnectorInvalid):
        catalog.render_url(runtime, {}, {})
    # An org's value never gets that trust.
    with pytest.raises(catalog.ConnectorInvalid):
        catalog.render_url(
            "http://{host}/mcp",
            {"host": host},
            {"host": "169.254.169.254"},
            operator_host=True,
        )


@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.MEMBER, Level.MEMBER),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
    ],
)
def test_only_owners_and_admins_add_or_remove(
    org, workspace, owner, pushed, probe, live, role, level
):
    person = _client(org, workspace, role, level)
    assert _add(person).status_code == 403
    assert probe["calls"] == []
    assert _add(owner).status_code == 201
    assert person.delete(_add_url("tavily")).status_code == 403
    assert "tavily" in _mcp(org)["servers"]


def test_adding_twice_keeps_the_first(org, owner, pushed, probe, live):
    assert _add(owner).status_code == 201
    first = _mcp(org)
    again = _add(owner, key="tvly-another-key-0000")
    assert again.status_code == 409
    assert again.data["code"] == "connector_already_added"
    assert _mcp(org) == first


# --- One address for both kinds ----------------------------------------------


def test_servers_added_by_hand_stay_at_mcp(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")

    assert _add(owner).status_code == 201
    assert _served_at_mcp(pushed[-1]) == ["internal", "tavily"]
    assert pushed[-1]["servers"]["internal"]["auth"]["token"] == "by-hand-token"
    assert _served_at_mcp(_mcp(org)) == ["internal", "tavily"]

    # Another connector and another server by hand join too.
    assert _add(owner, "cloudflare-docs-mcp", key=None).status_code == 201
    second = {"url": "https://mcp.second.example/mcp", "transport": "http"}
    saved = owner.post(
        f"{GATEWAY}update-mcp-server/",
        {"server_id": "second", "config": second},
        format="json",
    )
    assert saved.status_code == 200, saved.data
    assert _served_at_mcp(pushed[-1]) == [
        "internal",
        "second",
        "cloudflare-docs-mcp",
        "tavily",
    ]
    gone = owner.post(
        f"{GATEWAY}remove-mcp-server/", {"server_id": "second"}, format="json"
    )
    assert gone.status_code == 200, gone.data

    # The last connector takes the default virtual server with it.
    assert owner.delete(_add_url("tavily")).status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal", "cloudflare-docs-mcp"]
    assert owner.delete(_add_url("cloudflare-docs-mcp")).status_code == 200
    assert _mcp(org)["virtual_servers"] == {}
    assert _served_at_mcp(pushed[-1]) == ["internal"]


@pytest.mark.parametrize("access", [None, "deny"])
def test_an_add_never_opens_servers_added_by_hand(
    org, owner, pushed, probe, live, access
):
    _by_hand_org(org, access=access)
    before = _mcp(org).get("access")
    assert _add(owner).status_code == 201
    assert _served_at_mcp(pushed[-1]) == []
    # Nothing takes the place of the view Chat and the tool test run the
    # server added by hand through; the connector has its own address.
    assert set(pushed[-1]["virtual_servers"]) == {"tavily"}
    assert _mcp(org).get("access") == before
    assert owner.delete(_add_url("tavily")).status_code == 200
    assert _served_at_mcp(pushed[-1]) == []


def test_an_orgs_first_connector_works_at_mcp_at_once(org, owner, pushed, probe, live):
    assert _add(owner).status_code == 201
    assert _served_at_mcp(pushed[-1]) == ["tavily"]
    assert _mcp(org)["access"] == {"default": "allow"}
    saved = owner.post(
        f"{GATEWAY}update-mcp-server/",
        {"server_id": "internal", "config": BY_HAND},
        format="json",
    )
    assert saved.status_code == 200, saved.data
    assert _served_at_mcp(pushed[-1]) == ["internal", "tavily"]


def test_a_denied_org_stays_denied_with_its_first_connector(
    org, owner, pushed, probe, live
):
    _seed(org, {"enabled": True, "access": {"default": "deny"}, "servers": {}})
    assert _add(owner).status_code == 201
    assert _mcp(org)["access"] == {"default": "deny"}
    assert _served_at_mcp(pushed[-1]) == []


def test_the_access_default_still_decides(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    for access, served in (("deny", []), ("allow", ["internal", "tavily"])):
        saved = owner.post(
            f"{GATEWAY}update-config/",
            {"mcp": {"access": {"default": access}}},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        assert _served_at_mcp(pushed[-1]) == served
    # Without an id the gateway refuses every call that needs an approval.
    assert VS_ID.fullmatch(pushed[-1]["virtual_servers"]["default"]["id"])


VS_ID = re.compile(r"vs_[0-9A-HJKMNP-TV-Z]{26}")


def _patch(client, mcp):
    return client.post(f"{GATEWAY}update-config/", {"mcp": mcp}, format="json")


def _deny_at_default(client, *tools):
    """An admin's own rule on the default virtual server (Deny rules)."""
    rules = [{"match": {}, "deny": list(tools)}]
    saved = _patch(
        client, {"virtual_servers": {"default": {"access": {"rules": rules}}}}
    )
    assert saved.status_code == 200, saved.data
    return rules


def test_deny_closes_a_default_server_an_admin_configured(
    org, owner, pushed, probe, live
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    rules = _deny_at_default(owner, "internal/drop")
    assert _served_at_mcp(pushed[-1]) == ["internal", "tavily"]
    for access, served in (("deny", []), ("allow", ["internal", "tavily"])):
        assert _patch(owner, {"access": {"default": access}}).status_code == 200
        assert _served_at_mcp(pushed[-1]) == served
        kept = _mcp(org)["virtual_servers"]["default"]
        assert kept["access"] == {"default_for_org": True, "rules": rules}
    # Also when one save edits both.
    both = {
        "access": {"default": "deny"},
        "virtual_servers": {"default": {"title": "Everything"}},
    }
    assert _patch(owner, both).status_code == 200
    assert _served_at_mcp(pushed[-1]) == []
    assert _mcp(org)["virtual_servers"]["default"]["title"] == "Everything"


def test_a_configured_default_server_goes_on_following(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    _deny_at_default(owner, "internal/drop")
    # The app is removed and added again, for example with another key.
    assert owner.delete(_add_url("tavily")).status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal"]
    assert _edit(owner, _form(url="https://b.example/mcp"), "second").status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal", "second"]
    assert _add(owner).status_code == 201
    assert _served_at_mcp(pushed[-1]) == ["internal", "second", "tavily"]


@pytest.mark.parametrize("access", ["allow", "deny"])
def test_another_default_takes_the_place_of_a_configured_one(
    org, owner, pushed, probe, live, access
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    _deny_at_default(owner, "internal/drop")
    assert _patch(owner, {"access": {"default": access}}).status_code == 200
    # Its slug sorts after "default", so the gateway would never reach it.
    desk = {"members": ["internal"], "access": {"default_for_org": True}}
    assert _patch(owner, {"virtual_servers": {"desk": desk}}).status_code == 200
    stored = _mcp(org)["virtual_servers"]
    assert "default_for_org" not in stored["default"]["access"]
    # No longer at /mcp, so it holds no app: its approvals would not apply.
    assert stored["default"]["members"] == (["internal"] if access == "allow" else [])
    assert _served_at_mcp(pushed[-1]) == ["internal"]


def test_an_app_without_its_own_virtual_server_leaves_mcp(
    org, owner, pushed, probe, live
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    assert _add(owner, "cloudflare-docs-mcp", key=None).status_code == 201
    # Deleted in Virtual servers: its approvals and denied tools go with it.
    assert _patch(owner, {"virtual_servers": {"tavily": None}}).status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal", "cloudflare-docs-mcp"]
    assert _served_at_mcp(_mcp(org)) == ["internal", "cloudflare-docs-mcp"]
    # The same where its own virtual server no longer lists it.
    own = {"cloudflare-docs-mcp": {"members": ["internal"]}}
    assert _patch(owner, {"virtual_servers": own}).status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal"]


def test_a_virtual_server_made_in_the_console_gets_an_id_once(org, owner, pushed):
    _by_hand_org(org)
    desk = {"members": ["internal"], "approval": {"require": "write"}}
    assert _patch(owner, {"virtual_servers": {"desk": desk}}).status_code == 200
    vs_id = pushed[-1]["virtual_servers"]["desk"]["id"]
    assert VS_ID.fullmatch(vs_id)
    renamed = {"virtual_servers": {"desk": {"title": "Desk"}}}
    assert _patch(owner, renamed).status_code == 200
    assert pushed[-1]["virtual_servers"]["desk"]["id"] == vs_id
    # A whole config sent without the id keeps it too.
    whole = {**_mcp(org), "virtual_servers": {"desk": desk}}
    saved = owner.post("/agentcc/org-configs/", {"mcp": whole}, format="json")
    assert saved.status_code == 200, saved.data
    assert _mcp(org)["virtual_servers"]["desk"]["id"] == vs_id


@pytest.mark.parametrize(
    "patch",
    [
        {"servers": {"tavily": {"catalog_ref": None}}},
        {"servers": {"tavily": {"catalog_ref": "tavily/other@1.0.0"}}},
        {"servers": {"tavily": None}},
        {"virtual_servers": {"desk": {"members": ["internal", "tavily"]}}},
        # Turned off as the default, it would run the app without approvals.
        {"virtual_servers": {"default": {"access": {"default_for_org": None}}}},
    ],
)
def test_no_save_runs_an_app_without_its_approvals(
    org, owner, pushed, probe, live, patch
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    before, pushes = _mcp(org), len(pushed)
    refused = _patch(owner, patch)
    assert refused.status_code == 400
    assert "tavily is a connector" in json.dumps(refused.data)
    assert _mcp(org) == before and len(pushed) == pushes


def test_a_whole_config_cannot_drop_an_app(org, owner, pushed, probe, live):
    assert _add(owner).status_code == 201
    before = _mcp(org)
    entry = {k: v for k, v in before["servers"]["tavily"].items() if k != "catalog_ref"}
    for mcp in ({}, {**before, "servers": {"tavily": entry}}):
        refused = owner.post("/agentcc/org-configs/", {"mcp": mcp}, format="json")
        assert refused.status_code == 400
        assert "tavily is a connector" in json.dumps(refused.data)
    assert _mcp(org) == before
    # Every section sent back as read, as the guardrail and cache pages do.
    read = owner.get("/agentcc/org-configs/active/").data["result"]["mcp"]
    saved = owner.post("/agentcc/org-configs/", {"mcp": read}, format="json")
    assert saved.status_code == 200, saved.data
    assert _mcp(org) == before


@pytest.mark.parametrize("default", ["default_for_org", "defaultForOrg"])
def test_a_default_the_admin_set_is_left_alone(
    org, owner, pushed, probe, live, default
):
    desk = {"members": ["internal"], "access": {default: True}}
    _seed(
        org,
        {
            "enabled": True,
            "access": {"default": "allow"},
            "servers": {"internal": BY_HAND},
            "virtual_servers": {"desk": desk},
        },
    )
    assert _add(owner).status_code == 201
    stored = _mcp(org)["virtual_servers"]
    assert set(stored) == {"desk", "tavily"}
    assert stored["desk"]["members"] == ["internal"]
    assert _served_at_mcp(pushed[-1]) == ["internal"]


def test_members_an_admin_chose_are_not_put_back(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    config = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    config.mcp["virtual_servers"]["default"]["members"] = ["tavily"]
    config.save()
    second = {"url": "https://mcp.second.example/mcp", "transport": "http"}
    owner.post(
        f"{GATEWAY}update-mcp-server/",
        {"server_id": "second", "config": second},
        format="json",
    )
    assert _served_at_mcp(pushed[-1]) == ["tavily"]


@pytest.mark.parametrize("route", ["catalogue", "servers tab"])
@pytest.mark.parametrize(
    "form",
    [
        {},
        # The drawer sends the naming with every save.
        {"naming": "prefixed"},
        {"naming": "prefixed", "description": "Apps only"},
    ],
)
def test_removing_the_last_chosen_member_opens_no_other_server(
    org, owner, pushed, probe, live, form, route
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    chosen = {"default": {"members": ["tavily"], **form}}
    assert _patch(owner, {"virtual_servers": chosen}).status_code == 200
    rules = _deny_at_default(owner, "tavily/drop") if form else None
    assert _served_at_mcp(pushed[-1]) == ["tavily"]

    if route == "catalogue":
        gone = owner.delete(_add_url("tavily"))
        assert gone.data["result"]["removed_virtual_servers"] == ["tavily"]
    else:
        gone = owner.post(
            f"{GATEWAY}remove-mcp-server/", {"server_id": "tavily"}, format="json"
        )
    assert gone.status_code == 200, gone.data
    # The admin had taken "internal" out of /mcp.
    assert _served_at_mcp(pushed[-1]) == []
    kept = _mcp(org)["virtual_servers"]["default"]
    assert kept["members"] == [] and kept["access"].get("rules") == rules
    # Nor does the next app bring it back.
    assert _add(owner).status_code == 201
    assert _served_at_mcp(pushed[-1]) == []


@pytest.mark.parametrize("members", [["internal"], ["tavily"], ["second", "tavily"]])
def test_deny_closes_chosen_members_once_that_server_is_deleted(
    org, owner, pushed, probe, live, members
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    assert _edit(owner, _form(url="https://b.example/mcp"), "second").status_code == 200
    chosen = {"default": {"members": members, "naming": "prefixed"}}
    assert _patch(owner, {"virtual_servers": chosen}).status_code == 200
    assert _patch(owner, {"access": {"default": "deny"}}).status_code == 200
    assert _served_at_mcp(pushed[-1]) == members
    assert _patch(owner, {"virtual_servers": {"default": None}}).status_code == 200
    assert _served_at_mcp(pushed[-1]) == []


def test_a_default_server_with_its_own_description_goes_on_following(
    org, owner, pushed, probe, live
):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    form = {"description": "What the team may use", "naming": "prefixed"}
    assert _patch(owner, {"virtual_servers": {"default": form}}).status_code == 200
    assert _mcp(org)["virtual_servers"]["default"]["description"] == form["description"]

    assert owner.delete(_add_url("tavily")).status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal"]
    # The mark by which it is known to follow the servers without an app.
    kept = _mcp(org)["virtual_servers"]["default"]
    assert kept["description"] == DEFAULT_DESCRIPTION
    assert _edit(owner, _form(url="https://b.example/mcp"), "second").status_code == 200
    assert _served_at_mcp(pushed[-1]) == ["internal", "second"]
    for access, served in (("deny", []), ("allow", ["internal", "second"])):
        assert _patch(owner, {"access": {"default": access}}).status_code == 200
        assert _served_at_mcp(pushed[-1]) == served


def test_a_connector_keeps_its_approvals_at_mcp(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    stored = _mcp(org)["virtual_servers"]
    assert stored["tavily"]["approval"]["tools"] == ["tavily/write"]
    default = pushed[-1]["virtual_servers"]["default"]
    assert default["approval"] == {
        "require": "listed",
        "tools": ["tavily/write"],
        "validity": "once",
    }
    # Every tool of the server added by hand, and the connector's listed ones.
    assert default["tools"]["include"] == [
        "internal/*",
        "tavily/find",
        "tavily/write",
    ]
    assert "approval" not in stored["default"]


def test_the_page_can_remove_a_connector_from_the_servers_tab(
    org, owner, pushed, probe, live
):
    assert _add(owner).status_code == 201
    response = owner.post(
        f"{GATEWAY}remove-mcp-server/", {"server_id": "tavily"}, format="json"
    )
    assert response.status_code == 200, response.data
    assert _mcp(org)["servers"] == {} and _mcp(org)["virtual_servers"] == {}
    row = AgentccMCPCredential.objects.get(organization=org)
    assert row.status == AgentccMCPCredential.Status.REVOKED
    # Nothing left in the way of adding it again.
    assert _add(owner).status_code == 201


# --- What the push makes of a connector's own rules ---------------------------


def _org_mcp(own, **default):
    return {
        "servers": {
            "internal": {"url": "https://a.example/mcp"},
            "docs": {"url": "https://b.example/mcp", "catalog_ref": "docs/mcp@1.0.0"},
        },
        "virtual_servers": {
            "docs": {"members": ["docs"], **own},
            "default": {
                "members": ["internal", "docs"],
                "access": {"default_for_org": True},
                **default,
            },
        },
    }


def _pushed_default(own, **default):
    mcp = _org_mcp(own, **default)
    kept = json.dumps(mcp)
    pushed = with_connector_policies(mcp)
    assert json.dumps(mcp) == kept  # the stored section is never edited
    return pushed["virtual_servers"]["default"]


@pytest.mark.parametrize("default", ["default_for_org", "defaultForOrg"])
def test_a_configured_default_gives_way_in_either_spelling(default):
    rules = [{"match": {}, "deny": ["internal/drop"]}]
    before = {
        **_org_mcp({}, access={default: True, "rules": rules}),
        "access": {"default": "allow"},
    }
    desk = {"members": ["internal"], "access": {default: True}}
    after = {**before, "virtual_servers": {**before["virtual_servers"], "desk": desk}}
    stored = with_default_server(after, before)["virtual_servers"]
    assert stored["desk"] == desk
    assert stored["default"] == {"members": ["internal"], "access": {"rules": rules}}


def test_denied_and_excluded_tools_stay_so_at_mcp():
    default = _pushed_default(
        {
            "tools": {"include": ["docs/read"], "exclude": ["docs/old"]},
            "access": {"rules": [{"match": {}, "deny": ["docs/drop"]}]},
        }
    )
    assert default["tools"] == {
        "include": ["docs/read", "internal/*"],
        "exclude": ["docs/old"],
    }
    assert default["access"] == {
        "default_for_org": True,
        "rules": [{"match": {}, "deny": ["docs/drop"]}],
    }


def test_an_allow_list_does_not_close_the_other_servers():
    default = _pushed_default(
        {"access": {"rules": [{"match": {"key_ids": ["k"]}, "allow": ["docs/a"]}]}}
    )
    assert default["access"]["rules"] == [
        {"match": {"key_ids": ["k"]}, "allow": ["docs/a", "internal/*"]}
    ]


@pytest.mark.parametrize(
    ("own", "shared", "expected"),
    [
        ("write", None, ("listed", ["docs/*"])),
        ("destructive", None, ("listed", ["docs/*"])),
        ("none", None, None),
        ("listed", {"require": "listed", "tools": ["internal/x"]}, ("listed", None)),
        ("listed", {"require": "write"}, ("write", None)),
        ("listed", {"require": "destructive"}, ("write", None)),
    ],
)
def test_approvals_are_never_weaker_at_mcp(own, shared, expected):
    approval = {"require": own}
    if own == "listed":
        approval["tools"] = ["docs/send"]
    default = _pushed_default(
        {"approval": approval}, **({"approval": shared} if shared else {})
    )
    if expected is None:
        assert "approval" not in default
        return
    require, tools = expected
    assert default["approval"]["require"] == require
    if tools is not None:
        assert default["approval"]["tools"] == tools
    elif require == "listed":
        assert default["approval"]["tools"] == ["docs/send", "internal/x"]


@pytest.mark.parametrize(
    "own",
    [
        {"access": {"keys": ["key-1"]}},
        {"access": {"users": ["group:1"]}},
        {"budgets": {"rpm_per_key": 5}},
        {"step_profiles": {"act": {"include": ["docs/read"]}}},
        {"stepProfiles": {"act": {"include": ["docs/read"]}}},
    ],
)
def test_a_limit_mcp_cannot_express_keeps_the_connector_at_its_own_address(own):
    default = _pushed_default(own)
    assert default["members"] == ["internal"]


@pytest.mark.parametrize(
    "own",
    [
        {"members": ["internal"]},
        {"members": []},
        # Only the tools of another server: its own address serves none of it.
        {"tools": {"include": ["other/*"]}},
    ],
)
def test_an_app_its_own_address_does_not_serve_is_not_at_mcp(own):
    assert _pushed_default(own)["members"] == ["internal"]


def _names(vs, server, tool):
    """The names the gateway matches a rule against (hook_acl.go names)."""
    override = (vs.get("overrides") or {}).get(f"{server}/{tool}") or {}
    prefixed = tool if vs.get("naming") == "flat" else f"{server}__{tool}"
    stable = [f"{server}/{tool}", f"{server}_{tool}", f"{server}__{tool}"]
    return [*stable, override.get("name") or prefixed]


def _hit(patterns, names):
    """vserver.Any: only "*" is special, and it matches "/" as well."""
    return any(
        re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), name)
        for pattern in patterns
        for name in names
    )


RULE_PATTERNS = [
    "docs/drop",
    "docs/dr*",
    "*",
    "*/drop",
    "*/d*p",
    "*drop",
    "doc*/drop",
    "docs__drop",
    "docs__*",
    "docs_drop",
    "docs_*",
    "*__drop",
    "erase",
    "er*e",
    "drop",
    "internal/drop",
    "docsdrop",
]


@pytest.mark.parametrize("naming", ["prefixed", "flat"])
@pytest.mark.parametrize("pattern", RULE_PATTERNS)
def test_a_rule_holds_the_same_tools_at_both_addresses(pattern, naming):
    own = {
        "naming": naming,
        "overrides": {"docs/wipe": {"name": "erase"}},
        "access": {"rules": [{"match": {}, "deny": [pattern]}]},
        "approval": {"require": "listed", "tools": [pattern]},
    }
    default = _pushed_default(own)
    rules = default["access"].get("rules") or [{}]
    approval = default.get("approval") or {}
    for tool in ("drop", "_drop", "read", "wipe", "docs_drop"):
        held = _hit([pattern], _names(own, "docs", tool))
        for patterns in (rules[0].get("deny", []), approval.get("tools", [])):
            assert _hit(patterns, _names(default, "docs", tool)) is held, tool
            # And no tool of another server.
            for other in ("internal", "docs_two"):
                assert not _hit(patterns, _names(default, other, tool)), tool


@pytest.mark.parametrize(
    ("listed", "served"),
    [("*/read", ["read"]), ("docs/r*", ["read"]), ("*", ["read", "drop"])],
)
def test_the_tools_of_an_app_are_the_same_at_mcp(listed, served):
    own = {"tools": {"include": [listed], "exclude": ["*/old*"]}}
    for shared in (None, {"include": ["docs/*", "internal/read"]}):
        default = _pushed_default(own, **({"tools": shared} if shared else {}))
        rules = default["access"].get("rules") or []
        for tool in ("read", "drop", "older"):
            ref = [f"docs/{tool}"]
            at_mcp = (
                _hit(default["tools"]["include"], ref)
                and not _hit(default["tools"]["exclude"], ref)
                and all(_hit(rule["allow"], ref) for rule in rules)
            )
            assert at_mcp is (tool in served)
        assert all(_hit(rule["allow"], ["internal/read"]) for rule in rules)


def test_an_allow_list_reads_the_served_name():
    allow = {"match": {}, "allow": ["docs__a", "*/b"]}
    rule = _pushed_default({"access": {"rules": [allow]}})["access"]["rules"][0]
    for tool in ("a", "b"):
        assert _hit(rule["allow"], _names({}, "docs", tool)[:3])
    assert not _hit(rule["allow"], _names({}, "docs", "c"))


def test_an_org_without_connectors_is_pushed_as_stored():
    mcp = {"servers": {"internal": BY_HAND}, "virtual_servers": {}}
    assert with_connector_policies(mcp) is mcp


# --- Editing a saved server ----------------------------------------------------


def _edit(client, config, server_id="internal"):
    return client.post(
        f"{GATEWAY}update-mcp-server/",
        {"server_id": server_id, "config": config},
        format="json",
    )


def _form(**changes):
    """What the edit form sends: every shown field, and no saved key."""
    return {"url": BY_HAND["url"], "transport": "http", **changes}


def test_an_edit_keeps_the_saved_key(org, owner, pushed):
    _by_hand_org(org)
    response = _edit(owner, _form(enabled=False, tools_cache_ttl_seconds=60))
    assert response.status_code == 200, response.data
    server = pushed[-1]["servers"]["internal"]
    assert "auth" not in server
    assert server["credential"]["secret"] == {
        "type": "bearer",
        "header": "Authorization",
        "value": BY_HAND["auth"]["token"],
    }
    assert "by-hand-token" not in json.dumps(_mcp(org))
    assert server["enabled"] is False and server["tools_cache_ttl_seconds"] == 60
    assert "by-hand-token" not in json.dumps(response.data)


def test_none_removes_the_key_and_a_typed_one_replaces_it(org, owner, pushed):
    _by_hand_org(org)
    assert _edit(owner, _form(auth={"type": "none"})).status_code == 200
    assert "by-hand-token" not in json.dumps(_mcp(org))
    typed = {"type": "bearer", "token": "typed-token"}
    assert _edit(owner, _form(auth=typed)).status_code == 200
    assert "auth" not in _mcp(org)["servers"]["internal"]
    assert "typed-token" not in json.dumps(_mcp(org))
    assert pushed[-1]["servers"]["internal"]["credential"]["secret"] == {
        "type": "bearer",
        "header": "Authorization",
        "value": "typed-token",
    }


def test_a_saved_key_never_follows_the_server_to_another_url(org, owner, pushed):
    _by_hand_org(org)
    response = _edit(owner, _form(url="https://elsewhere.example/mcp"))
    assert response.status_code == 400
    assert "mcp.servers.internal.auth.token" in json.dumps(response.data)
    assert "by-hand-token" not in json.dumps(response.data)
    assert _mcp(org)["servers"]["internal"] == BY_HAND


def test_a_new_header_name_keeps_the_key(org, owner, pushed):
    auth = {"type": "api_key", "header": "X-API-Key", "key": "by-hand-key"}
    _seed(org, {"enabled": True, "servers": {"internal": {**BY_HAND, "auth": auth}}})
    renamed = _form(auth={"type": "api_key", "header": "X-Team-Key"})
    assert _edit(owner, renamed).status_code == 200
    server = pushed[-1]["servers"]["internal"]
    assert "auth" not in server
    assert "by-hand-key" not in json.dumps(_mcp(org))
    assert server["credential"]["secret"] == {
        "type": "api_key",
        "header": "X-Team-Key",
        "value": "by-hand-key",
    }


def test_a_new_header_name_without_a_saved_key_is_refused(org, owner, pushed):
    _by_hand_org(org)
    renamed = _form(auth={"type": "api_key", "header": "X-Team-Key"})
    assert _edit(owner, renamed).status_code == 400
    assert _mcp(org)["servers"]["internal"] == BY_HAND


def test_an_edit_keeps_a_key_from_the_credentials_tab(org, owner, pushed):
    _seed(
        org,
        {
            "enabled": True,
            "servers": {"internal": {k: BY_HAND[k] for k in ("url", "transport")}},
        },
    )
    stored = owner.post(
        "/agentcc/mcp/credentials/",
        {"server_id": "internal", "kind": "bearer", "value": "vault-token"},
        format="json",
    )
    assert stored.status_code in (200, 201), stored.data

    assert _edit(owner, _form(tools_cache_ttl_seconds=60)).status_code == 200
    server = pushed[-1]["servers"]["internal"]
    assert server["credential"]["secret"]["value"] == "vault-token"
    assert server["tools_cache_ttl_seconds"] == 60
    assert "vault-token" not in json.dumps(_mcp(org))

    moved = _edit(owner, _form(url="https://elsewhere.example/mcp"))
    assert moved.status_code == 400

    # "None" revokes it: the vault does not keep a key nothing uses.
    assert _edit(owner, _form(auth={"type": "none"})).status_code == 200
    assert "credential_id" not in json.dumps(_mcp(org))
    row = AgentccMCPCredential.objects.get(organization=org)
    assert row.status == AgentccMCPCredential.Status.REVOKED


def test_an_edit_keeps_an_apps_catalogue_record(org, owner, pushed, probe, live):
    _by_hand_org(org, access="allow")
    assert _add(owner).status_code == 201
    before = _mcp(org)["servers"]["tavily"]
    config = {"url": before["url"], "tools_cache_ttl_seconds": 60}
    saved = _edit(owner, config, server_id="tavily")
    assert saved.status_code == 200, saved.data
    after = _mcp(org)["servers"]["tavily"]
    assert after["catalog_ref"] == before["catalog_ref"]
    assert after["tools_cache_ttl_seconds"] == 60
    default = pushed[-1]["virtual_servers"]["default"]
    assert default["approval"]["tools"] == ["tavily/write"]
    assert pushed[-1]["servers"]["tavily"]["credential"]["secret"]["value"] == KEY
    # Disconnect still finds it.
    assert owner.delete(_add_url("tavily")).status_code == 200


def test_a_server_moved_to_another_url_is_not_held_to_its_old_tools(org, owner, pushed):
    pins = {"internal/find": "a" * 64, "other/find": "b" * 64}
    server = {"url": BY_HAND["url"], "transport": "http"}
    _seed(
        org,
        {
            "enabled": True,
            "servers": {"internal": server, "other": server},
            "pinning": {"mode": "warn", "pins": pins},
        },
    )
    assert _edit(owner, _form(enabled=True)).status_code == 200
    assert _mcp(org)["pinning"]["pins"] == pins
    assert _edit(owner, _form(url="https://elsewhere.example/mcp")).status_code == 200
    kept = {"mode": "warn", "pins": {"other/find": "b" * 64}}
    assert _mcp(org)["pinning"] == kept
    # The same through update-config, where new pins sent along are the admin's.
    moved = {"other": {"url": "https://third.example/mcp"}}
    accepted = {"pins": {"other/list": "c" * 64}}
    saved = _patch(owner, {"servers": moved, "pinning": accepted})
    assert saved.status_code == 200, saved.data
    assert _mcp(org)["pinning"]["pins"] == {"other/list": "c" * 64}


def test_a_client_cannot_point_a_server_at_another_credential(org, owner, pushed):
    _seed(org, {"enabled": True, "servers": {"internal": dict(BY_HAND)}})
    owner.post(
        "/agentcc/mcp/credentials/",
        {"server_id": "internal", "kind": "bearer", "value": "vault-token"},
        format="json",
    )
    foreign = {
        "mode": "shared",
        "credential_id": str(uuid.uuid4()),
        "state": "active",
    }
    assert _edit(owner, _form(credential=foreign)).status_code == 400
