"""Only the connector catalog's own add can give an org server a catalog_ref.

The gateway dials the connectors runtime for a server whose catalog_ref names
a FutureAGI REST provider and whose URL is that runtime's. So an ordinary org
config write must not be able to put such a record on a server: a new server
that carries one, or a stored server that had none, is refused with 400
connector_catalog_ref_reserved (param mcp.servers.<id>.catalog_ref) on every
write path and on activation, and nothing is saved or pushed. The catalog add
still adds its server with the record, and the existing change/drop lock and
the remove path are untouched.
"""

import copy
from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers import org_config as org_config_rules
from agentcc.services import org_config_writer
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (fixtures)
    _add,
    _key,
    _ok,
    bundle,
    drift_free,
    probe,
    probe_budget,
)

# Shared fixture under this module's name (used through usefixtures), bound by
# name so pytest finds it and import cleanup cannot drop it.
catalog_pushes = _test_connector_catalog.pushes

UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
UPDATE_SERVER = "/agentcc/gateways/default/update-mcp-server/"
REMOVE_SERVER = "/agentcc/gateways/default/remove-mcp-server/"
ORG_CONFIGS = "/agentcc/org-configs/"
SAVE_PUSH = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
GATEWAY_PUSH = "agentcc.views.gateway.push_org_config"

RESERVED = "connector_catalog_ref_reserved"
LOCKED = "connector_catalog_ref_locked"

RUNTIME_REF = "adyen/futureagi-rest@1.0.0"
RUNTIME_URL = "http://connectors-runtime:8090/adyen/mcp"
WIKI_URL = "https://wiki.example.com/mcp"
ACME_URL = "https://mcp.acme-docs.example.com/mcp"
ACME_REF = "acme-docs/acme-mcp@1.2.0"
ACME_VS = "vs_01JBCDEFGHJKMNPQRSTVWXYZ01"


def _stored_mcp():
    return {
        "enabled": True,
        "servers": {
            "acme-docs": {
                "url": ACME_URL,
                "transport": "http",
                "catalog_ref": ACME_REF,
            },
            "wiki": {"url": WIKI_URL, "transport": "http"},
        },
        "virtual_servers": {
            "acme-docs": {"id": ACME_VS, "title": "Acme Docs", "members": ["acme-docs"]}
        },
    }


def _seed(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, mcp=_stored_mcp()
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _versions(organization):
    return AgentccOrgConfig._base_manager.filter(organization=organization).count()


def _new_server(mcp):
    mcp["servers"]["adyen"] = {
        "url": RUNTIME_URL,
        "transport": "http",
        "catalog_ref": RUNTIME_REF,
    }


def _camel_new_server(mcp):
    mcp["servers"]["adyen"] = {
        "url": RUNTIME_URL,
        "transport": "http",
        "catalogRef": RUNTIME_REF,
    }


def _record_on_stored_server(mcp):
    mcp["servers"]["wiki"]["catalog_ref"] = RUNTIME_REF


SHAPES = {
    "new_server": (_new_server, "adyen"),
    "new_server_camel_case": (_camel_new_server, "adyen"),
    "stored_server_without_a_record": (_record_on_stored_server, "wiki"),
}


def _shaped(edit):
    mcp = _stored_mcp()
    edit(mcp)
    return mcp


@pytest.fixture(autouse=True)
def _switches_on(settings):
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    settings.AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True


@pytest.fixture
def pushes():
    with (
        patch(SAVE_PUSH, return_value=True) as saved,
        patch(GATEWAY_PUSH, return_value=True) as gateway,
    ):
        yield saved, gateway


def _assert_reserved(response, server, organization, stored, pushes):
    body = response.json()
    assert response.status_code == 400, body
    assert (body["code"], body.get("param")) == (
        RESERVED,
        f"mcp.servers.{server}.catalog_ref",
    )
    assert _versions(organization) == 1
    assert _active(organization).pk == stored.pk
    assert _active(organization).mcp == stored.mcp
    assert not any(push.called for push in pushes)


@pytest.mark.integration
@pytest.mark.api
class TestAnOrgWriteCannotGiveAServerARecord:
    @pytest.mark.parametrize("name", SHAPES)
    def test_post_org_configs(self, auth_client, organization, pushes, name):
        edit, server = SHAPES[name]
        stored = _seed(organization)

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        _assert_reserved(response, server, organization, stored, pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_update_config(self, auth_client, organization, pushes, name):
        edit, server = SHAPES[name]
        stored = _seed(organization)

        response = auth_client.post(
            UPDATE_CONFIG, {"mcp": _shaped(edit)}, format="json"
        )

        _assert_reserved(response, server, organization, stored, pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_update_mcp_server(self, auth_client, organization, pushes, name):
        edit, server = SHAPES[name]
        stored = _seed(organization)
        entry = _shaped(edit)["servers"][server]

        response = auth_client.post(
            UPDATE_SERVER,
            {"server_id": server, "config": entry},
            format="json",
        )

        _assert_reserved(response, server, organization, stored, pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_activating_a_version_that_holds_one(
        self, auth_client, organization, pushes, name
    ):
        edit, server = SHAPES[name]
        stored = _seed(organization)
        version = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=2,
            is_active=False,
            mcp=_shaped(edit),
        )

        response = auth_client.post(
            f"{ORG_CONFIGS}{version.pk}/activate/", {}, format="json"
        )

        body = response.json()
        assert response.status_code == 400, body
        assert (body["code"], body.get("param")) == (
            RESERVED,
            f"mcp.servers.{server}.catalog_ref",
        )
        assert _active(organization).pk == stored.pk
        version.refresh_from_db()
        assert not version.is_active
        assert not any(push.called for push in pushes)

    def test_a_server_without_a_record_still_saves(
        self, auth_client, organization, pushes
    ):
        _seed(organization)

        def edit(mcp):
            mcp["servers"]["plain"] = {"url": "https://plain.example.com/mcp"}

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        assert response.status_code == 200, response.json()
        assert _versions(organization) == 2


@pytest.mark.integration
@pytest.mark.api
class TestTheLockAndTheRemovalAreUnchanged:
    def test_changing_a_stored_record_is_still_locked(
        self, auth_client, organization, pushes
    ):
        _seed(organization)

        def edit(mcp):
            mcp["servers"]["acme-docs"]["catalog_ref"] = RUNTIME_REF

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        body = response.json()
        assert response.status_code == 400, body
        assert body["code"] == LOCKED

    def test_dropping_a_stored_record_is_still_locked(
        self, auth_client, organization, pushes
    ):
        _seed(organization)

        def edit(mcp):
            del mcp["servers"]["acme-docs"]["catalog_ref"]

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        assert response.json()["code"] == LOCKED

    def test_a_save_that_leaves_a_stored_record_alone_passes(
        self, auth_client, organization, pushes
    ):
        _seed(organization)

        def edit(mcp):
            mcp["servers"]["wiki"]["timeout_ms"] = 5000

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        assert response.status_code == 200, response.json()

    def test_remove_mcp_server_still_deletes_a_connector(
        self, auth_client, organization, pushes
    ):
        _seed(organization)

        response = auth_client.post(
            REMOVE_SERVER, {"server_id": "acme-docs"}, format="json"
        )

        assert response.status_code == 200, response.json()
        assert "acme-docs" not in _active(organization).mcp["servers"]


class TestThePermission:
    def test_a_write_outside_the_catalog_add_cannot_name_an_addition(self):
        with pytest.raises(RuntimeError):
            org_config_rules.allow_server_addition("adyen", RUNTIME_REF)
        assert org_config_rules._ADDED_SERVERS.get() is None

    def test_the_permission_is_for_the_exact_server_and_record(self, organization):
        _seed(organization)

        def updater(config):
            org_config_rules.allow_server_addition("adyen", RUNTIME_REF)
            mcp = copy.deepcopy(config.mcp)
            mcp["servers"]["other"] = {
                "url": WIKI_URL,
                "transport": "http",
                "catalog_ref": RUNTIME_REF,
            }
            config.mcp = mcp

        with (
            pytest.raises(org_config_writer.MCPConfigRejected) as refused,
            org_config_rules.connector_server_addition(),
        ):
            org_config_writer.write_config_version_with(
                organization, updater, push=lambda _: True
            )

        assert refused.value.code == RESERVED
        assert refused.value.param == "mcp.servers.other.catalog_ref"
        assert org_config_rules._ADDED_SERVERS.get() is None
        assert _versions(organization) == 1

    def test_the_named_pair_passes_and_the_permission_ends_with_the_block(
        self, organization
    ):
        _seed(organization)

        def updater(config):
            org_config_rules.allow_server_addition("adyen", RUNTIME_REF)
            mcp = copy.deepcopy(config.mcp)
            mcp["servers"]["adyen"] = {
                "url": RUNTIME_URL,
                "transport": "http",
                "catalog_ref": RUNTIME_REF,
            }
            mcp["virtual_servers"]["adyen"] = {
                "title": "Adyen",
                "members": ["adyen"],
            }
            config.mcp = mcp

        with org_config_rules.connector_server_addition():
            org_config_writer.write_config_version_with(
                organization, updater, push=lambda _: True
            )

        assert _active(organization).mcp["servers"]["adyen"]["catalog_ref"] == (
            RUNTIME_REF
        )
        assert org_config_rules._ADDED_SERVERS.get() is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free", "bundle", "probe", "catalog_pushes")
class TestTheCatalogAddStillAddsItsServer:
    def test_add_connector_saves_the_server_with_its_record(self, auth_client, user):
        org = user.organization

        result = _ok(
            auth_client.post(
                _add("acme-docs"),
                {"provider": "acme-mcp", "mode": "agent", **_key()},
                format="json",
            ),
            201,
        )["result"]

        active = _active(org)
        assert (
            result["catalog_ref"] == active.mcp["servers"]["acme-docs"]["catalog_ref"]
        )
        assert active.mcp["servers"]["acme-docs"]["catalog_ref"].startswith(
            "acme-docs/acme-mcp@"
        )
