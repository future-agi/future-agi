"""Every spelling and every value of catalog_ref is read the same way.

A server whose catalog_ref key is present but null or blank is not a server
added by URL, so the Microsoft hold and the per-user and K2 held-back checks
keep reading it; the write path refuses to store a catalog_ref key (any
spelling, any value) the catalog add did not write; and the read-only report
``agentcc_check_catalog_refs`` lists refs stored before that rule.
"""

import copy
import io
import re

import pytest
from django.core.management import call_command

from accounts.models import Organization
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_k2, mcp_connections, org_config_writer
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.tests import test_catalog_ref_provenance as _test_catalog_ref_provenance
from agentcc.tests.test_catalog_ref_provenance import (  # noqa: F401 (fixtures)
    ORG_CONFIGS,
    RUNTIME_URL,
    _assert_reserved,
    _seed,
    _shaped,
    _stored_mcp,
    _switches_on,
)

# Shared fixtures, bound by name so pytest finds them in this module.
pushes = _test_catalog_ref_provenance.pushes

MICROSOFT_URL = "https://mcp.fixture.microsoft.com/mcp"


class TestMicrosoftHoldReadsEverySpelling:
    @pytest.mark.parametrize("key", ["catalog_ref", "catalogRef"])
    @pytest.mark.parametrize("value", [None, "", 5])
    def test_a_null_or_blank_ref_is_still_added_by_url(self, key, value):
        entry = {"url": MICROSOFT_URL, key: value}

        assert microsoft.is_microsoft(entry) is True

    def test_both_spellings_null_are_still_added_by_url(self):
        entry = {"url": MICROSOFT_URL, "catalog_ref": None, "catalogRef": None}

        assert microsoft.is_microsoft(entry) is True

    def test_a_ref_in_either_spelling_is_not_added_by_url(self):
        for key in ("catalog_ref", "catalogRef"):
            entry = {"url": MICROSOFT_URL, key: "acme-docs/acme-mcp@1.2.0"}
            assert microsoft._added_by_url(entry) is False


class TestHeldBackReadsEverySpelling:
    @pytest.mark.parametrize("key", ["catalog_ref", "catalogRef"])
    def test_k2_held_back_for_a_ref_under_either_spelling(self, key):
        entry = {"url": "https://mcp.example.com/mcp", key: "x-app/y-mcp@1.0.0"}

        assert connector_k2.held_back(entry) is True

    @pytest.mark.parametrize("key", ["catalog_ref", "catalogRef"])
    def test_the_panel_reads_a_ref_key_under_either_spelling(self, key):
        server = mcp_connections._server(
            {"url": "https://mcp.example.com/mcp", key: None}
        )

        assert server.from_catalogue is True


@pytest.mark.integration
@pytest.mark.api
class TestWriteRefusesAnyRefKeyTheCatalogDidNotWrite:
    @pytest.mark.parametrize("key", ["catalog_ref", "catalogRef"])
    def test_post_org_configs_of_a_new_server_with_a_null_ref(
        self, auth_client, organization, pushes, key
    ):
        stored = _seed(organization)

        def edit(mcp):
            mcp["servers"]["plain"] = {
                "url": MICROSOFT_URL,
                "transport": "http",
                key: None,
            }

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        _assert_reserved(response, "plain", organization, stored, pushes)

    @pytest.mark.parametrize("key", ["catalog_ref", "catalogRef"])
    @pytest.mark.parametrize("value", [None, "", 5])
    def test_the_writer_refuses_a_new_server_with_a_null_blank_or_odd_ref(
        self, organization, key, value
    ):
        """Every writer, not only the views: update-config reads a null as
        a deletion, but another writer can store one."""
        _seed(organization)

        def updater(config):
            mcp = copy.deepcopy(config.mcp)
            mcp["servers"]["plain"] = {"url": MICROSOFT_URL, key: value}
            config.mcp = mcp

        with pytest.raises(org_config_writer.MCPConfigRejected) as refused:
            org_config_writer.write_config_version_with(
                organization, updater, push=lambda _: True
            )

        assert refused.value.code == "connector_catalog_ref_reserved"
        assert refused.value.param == "mcp.servers.plain.catalog_ref"

    def test_a_stored_server_gaining_a_null_ref(
        self, auth_client, organization, pushes
    ):
        stored = _seed(organization)

        def edit(mcp):
            mcp["servers"]["wiki"]["catalog_ref"] = None

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        _assert_reserved(response, "wiki", organization, stored, pushes)

    def test_a_connector_gaining_the_other_spelling(
        self, auth_client, organization, pushes
    ):
        stored = _seed(organization)

        def edit(mcp):
            mcp["servers"]["acme-docs"]["catalogRef"] = "adyen/futureagi-rest@1.0.0"

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")

        _assert_reserved(response, "acme-docs", organization, stored, pushes)

    def test_activating_a_version_with_a_null_ref(
        self, auth_client, organization, pushes
    ):
        stored = _seed(organization)

        def edit(mcp):
            mcp["servers"]["wiki"]["catalogRef"] = None

        version = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=2,
            is_active=False,
            mcp=_shaped(edit),
        )

        response = auth_client.post(
            f"{ORG_CONFIGS}{version.pk}/activate/", {}, format="json"
        )

        assert response.status_code == 400, response.json()
        assert response.json()["code"] == "connector_catalog_ref_reserved"
        assert (
            AgentccOrgConfig.no_workspace_objects.get(
                organization=organization, is_active=True
            ).pk
            == stored.pk
        )

    def test_a_ref_key_stored_before_stays_when_the_write_leaves_it(
        self, auth_client, organization, pushes
    ):
        mcp = _stored_mcp()
        mcp["servers"]["wiki"]["catalog_ref"] = None
        mcp["servers"]["notes"] = {
            "url": "https://n.example.com/mcp",
            "catalogRef": None,
        }
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, mcp=mcp
        )
        edited = copy.deepcopy(mcp)
        edited["servers"]["wiki"]["timeout_ms"] = 5000

        response = auth_client.post(ORG_CONFIGS, {"mcp": edited}, format="json")

        assert response.status_code == 200, response.json()


def _config(org, version, mcp, description, active=False):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=version,
        is_active=active,
        mcp=mcp,
        change_description=description,
    )


def _servers(**entries):
    return {"enabled": True, "servers": entries}


ACME = {"url": "https://a.example.com/mcp", "catalog_ref": "acme-docs/acme-mcp@1.2.0"}


@pytest.fixture
def census(db):
    """Synthetic org: acme added by the catalog, evil by an ordinary write,
    nulled with a null ref, camel with a camelCase-only ref."""
    org = Organization.objects.create(name="Census Org")
    _config(org, 1, _servers(), "first")
    _config(
        org,
        2,
        _servers(acme=ACME),
        "Add connector acme-docs/acme-mcp@1.2.0 from the catalog: 3 tools listed",
    )
    _config(
        org,
        3,
        _servers(
            acme=ACME,
            evil={"url": "https://e.example.com/mcp", "catalog_ref": "e-app/r@1.0.0"},
            nulled={"url": "https://n.example.com/mcp", "catalog_ref": None},
            camel={"url": "https://c.example.com/mcp", "catalogRef": "c-app/r@1.0.0"},
        ),
        "generic write",
        active=True,
    )
    other = Organization.objects.create(name="Plain Org")
    _config(other, 1, _servers(w={"url": "https://w.example.com/mcp"}), "x", True)
    return org


def _run(*args):
    out = io.StringIO()
    call_command("agentcc_check_catalog_refs", *args, stdout=out)
    return out.getvalue()


class TestCatalogRefReport:
    def test_counts_only_prints_only_integers(self, census):
        text = _run("--counts-only")

        lines = text.strip().splitlines()
        assert all(re.fullmatch(r"[a-z_]+=\d+", line) for line in lines), text
        assert dict(line.split("=") for line in lines) == {
            "orgs_scanned": "2",
            "servers_with_catalog_ref": "3",
            "servers_ref_introduced_by_non_catalog_write": "2",
            "servers_with_null_blank_or_camelcase_ref": "2",
        }
        for word in ("evil", "acme", "example.com", str(census.pk), "Census"):
            assert word not in text

    def test_full_mode_names_the_servers_and_flags_the_non_catalog_ones(self, census):
        text = _run()

        assert "evil" in text and "camel" in text
        flagged = [line for line in text.splitlines() if "NON-CATALOG" in line]
        assert any("evil" in line for line in flagged)
        assert not any("acme" in line for line in flagged)

    def test_it_writes_nothing(self, census):
        before = AgentccOrgConfig._base_manager.count()

        _run("--counts-only")
        _run()

        assert AgentccOrgConfig._base_manager.count() == before
