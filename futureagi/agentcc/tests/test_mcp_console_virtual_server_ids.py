"""update-config gives every virtual server its id, as the other config writes do."""

import threading
from unittest.mock import patch

import pytest
from django.db import connection
from rest_framework.test import APIClient

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import _ISSUED_VS_IDS
from agentcc.tests.test_managed_connector_integration import _configure_test_catalog
from agentcc.views.connector_catalog import _persist_org_mcp_server

URL = "/agentcc/gateways/default/update-config/"
STORED_ID = "vs_01M4ZEB9E0J3AADR85Z4T4428X"
OTHER_ID = "vs_01M4ZEB9E0J3AADR85Z4T4428Y"


@pytest.fixture(autouse=True)
def push():
    with patch("agentcc.views.gateway.push_org_config", return_value=True) as pushed:
        yield pushed


def _seed(organization, virtual_servers):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={"enabled": True, "virtual_servers": virtual_servers},
    )


def _virtual_servers(organization, **version):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, deleted=False, **(version or {"is_active": True})
    ).mcp["virtual_servers"]


def _save(client, virtual_servers):
    return client.post(
        URL, {"mcp": {"virtual_servers": virtual_servers}}, format="json"
    )


@pytest.mark.integration
@pytest.mark.api
class TestUpdateConfigVirtualServerIds:
    def test_a_new_virtual_server_gets_an_id_and_keeps_it(
        self, auth_client, organization, push
    ):
        response = _save(auth_client, {"review": {"members": ["mock"]}})
        assert response.status_code == 200, response.content
        created = _virtual_servers(organization)["review"]
        assert created["id"].startswith("vs_") and len(created["id"]) == 29
        assert push.call_args.args[1].mcp["virtual_servers"]["review"] == created

        response = _save(auth_client, {"review": {"title": "Review"}})
        assert response.status_code == 200, response.content
        assert _virtual_servers(organization)["review"] == {
            **created,
            "title": "Review",
        }

    @pytest.mark.parametrize("entry", [{}, {"id": ""}, {"id": None}])
    def test_one_stored_without_an_id_gets_one_at_the_next_mcp_save(
        self, auth_client, organization, entry
    ):
        _seed(organization, {"old": entry, "kept": {"id": STORED_ID}})
        response = auth_client.post(
            URL, {"mcp": {"access": {"default": "allow"}}}, format="json"
        )
        assert response.status_code == 200, response.content
        saved = _virtual_servers(organization)
        assert saved["old"]["id"].startswith("vs_")
        assert saved["kept"]["id"] == STORED_ID

    @pytest.mark.parametrize("stored_id", [STORED_ID, "review-1"])
    def test_a_stored_id_stays(self, auth_client, organization, stored_id):
        _seed(organization, {"review": {"id": stored_id}})
        for entry in ({"id": stored_id, "title": "Review"}, {"id": None}):
            response = _save(auth_client, {"review": entry})
            assert response.status_code == 200, response.content
            assert _virtual_servers(organization)["review"]["id"] == stored_id

    @pytest.mark.parametrize("slug", ["review", "new"])
    def test_a_sent_id_is_refused(self, auth_client, organization, slug):
        _seed(organization, {"review": {"id": STORED_ID}})
        response = _save(auth_client, {slug: {"id": OTHER_ID}})
        assert response.status_code == 400
        assert f"mcp.virtual_servers.{slug}.id is assigned" in response.json()["result"]
        assert _virtual_servers(organization) == {"review": {"id": STORED_ID}}

    def test_a_save_leaves_no_issued_id_behind(self, auth_client):
        assert _save(auth_client, {"review": {}}).status_code == 200
        assert _ISSUED_VS_IDS.get() == frozenset()

    def test_a_removed_virtual_server_is_gone(self, auth_client, organization):
        _seed(organization, {"review": {"id": STORED_ID}, "other": {}})
        assert _save(auth_client, {"review": None}).status_code == 200
        assert list(_virtual_servers(organization)) == ["other"]


@pytest.mark.django_db
def test_a_connector_gives_the_default_virtual_server_an_id(organization, user):
    _seed(organization, {"old": {}, "kept": {"id": STORED_ID}})
    ids = []
    with patch("agentcc.views.connector_catalog.push_org_config", return_value=True):
        for server_id in ("first", "second"):
            _persist_org_mcp_server(
                organization,
                server_id=server_id,
                server_entry={"url": f"https://{server_id}.example.com/mcp"},
                actor=user,
                change_description="Add connector",
            )
            ids.append(
                {k: v.get("id") for k, v in _virtual_servers(organization).items()}
            )
    assert ids[0] == ids[1]
    assert ids[0]["default"].startswith("vs_") and ids[0]["old"].startswith("vs_")
    assert ids[0]["kept"] == STORED_ID
    default = _virtual_servers(organization)["default"]
    assert default["members"] == ["first", "second"]


@pytest.mark.django_db
def test_a_connector_beside_a_broken_virtual_server_is_refused(
    auth_client, organization, tmp_path, monkeypatch
):
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "x" * 24)
    _seed(organization, {"broken": None})
    response = auth_client.post(
        "/agentcc/connectors/apps/tavily/add/",
        {"provider": "tavily-key"},
        format="json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False
    assert response.json()["result"].startswith("mcp.virtual_servers.broken")
    assert _virtual_servers(organization) == {"broken": None}


@pytest.mark.django_db(transaction=True)
def test_two_saves_at_once_give_one_id(auth_client, organization, user):
    start, answers = threading.Barrier(2, timeout=30), []

    def create(title):
        client = APIClient()
        client.credentials(**auth_client._credentials)
        client.force_authenticate(user=user)
        try:
            start.wait()
            answers.append(_save(client, {"review": {"title": title}}).status_code)
        finally:
            connection.close()

    threads = [threading.Thread(target=create, args=(name,)) for name in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert answers == [200, 200]
    first, second = (
        _virtual_servers(organization, version=version)["review"]["id"]
        for version in (1, 2)
    )
    assert first == second
