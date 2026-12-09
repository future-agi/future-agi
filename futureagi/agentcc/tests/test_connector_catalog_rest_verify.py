"""A REST provider's key is checked when it is added.

The connector runtime lists a REST provider's tools from its own table, so the
add-time listing says nothing about the key. The probe checks it with the
provider's declared verify tool, which only a probe told the provider's record
(``catalog_ref``) can do; a refusal answers 400 ``connector_credential_rejected``
and nothing is stored or pushed. These tests use the shipped catalog's Mailgun
(an API key with a region part) and Adyen (a key and nothing else), with the
gateway's probe faked at its HTTP transport. Mailjet's key is two parts (an API
key and a secret key the runtime combines as HTTP Basic): the probe carries
both and is told the record all the same.
"""

import json

import pytest

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (fixtures)
    SECRET,
    _active,
    _add,
    _key,
    _ok,
    _refused,
    _versions,
    probe_budget,
)

# Shared fixtures, bound by name so pytest finds them in this module.
drift_free = _test_connector_catalog.drift_free
probe = _test_connector_catalog.probe
pushes = _test_connector_catalog.pushes

RUNTIME = "https://connectors.example.test"
EU = "https://api.eu.mailgun.net"
REJECTED = "connector_credential_rejected"
REFUSED = (200, {"ok": False, "latency_ms": 3, "error": "auth_required"})


@pytest.fixture(autouse=True)
def runtime(monkeypatch):
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", RUNTIME)


MAILJET_USER = "X-Mailjet-API-Key"
MAILJET_PASS = "X-Mailjet-Secret-Key"
MAILJET_KEY = "test-r2-mailjet-api-key-5d1e"


def _mailjet(user=MAILJET_KEY, password=SECRET):
    return {
        "provider": "futureagi-rest",
        "credential": {"parts": {MAILJET_USER: user, MAILJET_PASS: password}},
    }


def _mailgun(key=SECRET):
    return {
        "provider": "futureagi-rest",
        "part_values": {"X-Mailgun-API-URL": EU},
        **_key(key),
    }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestAKeyTheVendorRefuses:
    def test_mailgun_is_refused_on_the_key_and_nothing_is_kept(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        probe.answer = REFUSED
        body = _refused(
            auth_client.post(_add("mailgun"), _mailgun(), format="json"),
            400,
            REJECTED,
        )
        assert "refused the credential" in body["message"]
        assert SECRET not in json.dumps(body)
        (call,) = probe.calls
        assert call["catalog_ref"].startswith("mailgun/futureagi-rest@")
        assert call["part_values"] == {"X-Mailgun-API-URL": EU}
        assert pushes == [] and _versions(org) == 0
        assert not AgentccMCPCredential.objects.filter(organization=org).exists()

    def test_the_probe_is_told_the_record_of_a_key_only_rest_provider(
        self, auth_client, user, pushes, probe
    ):
        """Adyen declares one key and no other part: the record is named all
        the same, since the verify tool is the gateway's to find in it."""
        org = user.organization
        probe.answer = REFUSED
        _refused(
            auth_client.post(
                _add("adyen"), {"provider": "futureagi-rest", **_key()}, format="json"
            ),
            400,
            REJECTED,
        )
        (call,) = probe.calls
        assert call["catalog_ref"].startswith("adyen/futureagi-rest@")
        assert "part_values" not in call
        assert pushes == [] and _versions(org) == 0
        assert not AgentccMCPCredential.objects.filter(organization=org).exists()

    def test_a_key_the_vendor_accepts_is_added(self, auth_client, user, pushes, probe):
        probe.listings["connectors.example.test"] = [
            _test_connector_catalog._probe_tool(
                _test_connector_catalog._tool("list_domains", posture="auto")
            )
        ]
        _ok(auth_client.post(_add("mailgun"), _mailgun(), format="json"), 201)
        (call,) = probe.calls
        assert call["catalog_ref"].startswith("mailgun/futureagi-rest@")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestAPairOfPartsIsChecked:
    def test_a_mailjet_pair_the_vendor_refuses_stores_and_pushes_nothing(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        probe.answer = REFUSED
        body = _refused(
            auth_client.post(_add("mailjet"), _mailjet(), format="json"),
            400,
            REJECTED,
        )
        assert "refused the credential" in body["message"]
        assert SECRET not in json.dumps(body) and MAILJET_KEY not in json.dumps(body)
        (call,) = probe.calls
        # The record is named, so the gateway runs Mailjet's verify tool with
        # both parts.
        assert call["catalog_ref"].startswith("mailjet/futureagi-rest@")
        assert call["auth"]["header"] == MAILJET_USER
        assert call["auth"]["value"] == MAILJET_KEY
        assert call["auth"]["parts"] == [
            {"in": "header", "name": MAILJET_PASS, "value": SECRET}
        ]
        assert pushes == [] and _versions(org) == 0
        assert not AgentccMCPCredential.objects.filter(organization=org).exists()

    def test_a_mailjet_pair_the_vendor_accepts_is_added(
        self, auth_client, user, pushes, probe
    ):
        probe.listings["connectors.example.test"] = [
            _test_connector_catalog._probe_tool(
                _test_connector_catalog._tool("get_my_profile", posture="auto")
            )
        ]
        _ok(auth_client.post(_add("mailjet"), _mailjet(), format="json"), 201)
        (call,) = probe.calls
        assert call["catalog_ref"].startswith("mailjet/futureagi-rest@")
        assert call["auth"]["parts"] == [
            {"in": "header", "name": MAILJET_PASS, "value": SECRET}
        ]
        assert len(pushes) == 1
        assert AgentccMCPCredential.objects.filter(
            organization=user.organization
        ).exists()

    def test_runtime_add_pins_each_probe_revision(
        self, auth_client, user, pushes, probe
    ):
        revisions = {"get_my_profile": "ab" * 32, "list_contacts": "cd" * 32}
        probe.listings["connectors.example.test"] = [
            _test_connector_catalog._probe_tool(
                _test_connector_catalog._tool(name, posture="auto"), revision=revision
            )
            for name, revision in revisions.items()
        ]

        _ok(
            auth_client.post(
                _add("mailjet"),
                _mailjet("walk-test-key-0000", "walk-test-password-0000"),
                format="json",
            ),
            201,
        )

        (call,) = probe.calls
        assert call["catalog_ref"].startswith("mailjet/futureagi-rest@")
        assert call["url"] == f"{RUNTIME}/mailjet/mcp"
        expected = {f"mailjet/{name}": revision for name, revision in revisions.items()}
        assert _active(user.organization).mcp["pinning"]["pins"] == expected
        ((_, pushed),) = pushes
        assert pushed["mcp"]["pinning"]["pins"] == expected
