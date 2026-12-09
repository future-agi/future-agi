"""A host selector says how a person names its host (``hostMatch``): "exact"
picks one of its hosts as written (Mailgun's regions), "subdomain" types the
customer's own host under one (an ActiveCampaign account, a Shopify shop). A
customer-set part may show an example of its value (``placeholder``). The
card carries both, as ``host_match`` and ``placeholder``, so the connect form
asks for the host the right way, and the add holds a value to the same rule
the form checks: a subdomain part refuses the vendor's domain itself, an
exact part refuses a host under it. A connected server's card carries the
part values it was added with, so the drawer can name the host.
"""

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests import test_connector_catalog_part_values as _test_part_values
from agentcc.tests.test_connector_catalog import _add, _ok  # noqa: F401

bundle = _test_connector_catalog.bundle
drift_free = _test_connector_catalog.drift_free
probe = _test_connector_catalog.probe
probe_budget = _test_connector_catalog.probe_budget
pushes = _test_connector_catalog.pushes
_customer_catalog = _test_part_values._customer_catalog

CATALOG = "/agentcc/connectors/catalog/"
SHOP = "X-Shop-URL"


def _auth(**selector):
    return {
        "kind": "api_key",
        "credentialParts": [
            {"in": "header", "name": "X-Shop-Token", "secret": True},
            {
                "in": "header",
                "name": SHOP,
                "secret": False,
                "source": "customer",
                "kind": "host_selector",
                "hosts": ["myshopify.com"],
                "label": "Shop domain",
                **selector,
            },
        ],
    }


def _plan(**selector):
    plan = catalog._credential_plan(_auth(**selector), rest=True)
    assert isinstance(plan, catalog.CredentialPlan), plan
    return plan


def _refusal(plan, value):
    try:
        plan.checked_part_values({SHOP: value})
    except catalog.ConnectorInvalid as exc:
        return exc.code
    return None


def test_the_card_carries_the_host_match_and_the_placeholder():
    (part,) = _plan(
        hostMatch="subdomain", placeholder="https://your-store.myshopify.com"
    ).card()["customer_parts"]
    assert part["host_match"] == "subdomain"
    assert part["placeholder"] == "https://your-store.myshopify.com"


def test_a_selector_that_says_neither_carries_neither():
    (part,) = _plan().card()["customer_parts"]
    assert "host_match" not in part and "placeholder" not in part


def test_a_subdomain_part_takes_a_host_under_the_domain_only():
    plan = _plan(hostMatch="subdomain")
    assert _refusal(plan, "https://acme.myshopify.com") is None
    assert _refusal(plan, "https://myshopify.com") == catalog.PART_VALUE_HOST_REFUSED
    assert _refusal(plan, "https://notmyshopify.com") == catalog.PART_VALUE_HOST_REFUSED


def test_an_exact_part_takes_a_listed_host_only():
    plan = _plan(hostMatch="exact")
    assert _refusal(plan, "https://myshopify.com") is None
    assert (
        _refusal(plan, "https://acme.myshopify.com") == catalog.PART_VALUE_HOST_REFUSED
    )


def test_a_selector_that_does_not_say_takes_the_domain_or_under_it():
    plan = _plan()
    assert _refusal(plan, "https://myshopify.com") is None
    assert _refusal(plan, "https://acme.myshopify.com") is None


def test_a_refusal_names_the_rule_not_the_value():
    with pytest.raises(catalog.ConnectorInvalid) as exc:
        _plan(hostMatch="subdomain").checked_part_values(
            {SHOP: "https://myshopify.com"}
        )
    assert "myshopify.com" in str(exc.value)  # the declared domain, by rule
    assert "https://myshopify.com" not in str(exc.value)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
def test_a_connected_server_card_carries_its_part_values(auth_client):
    body = _test_part_values._orbit()
    _ok(auth_client.post(_add("orbit-analytics"), body, format="json"), 201)
    app = _ok(auth_client.get(f"{CATALOG}orbit-analytics/"))["result"]
    (server,) = app["servers"]
    assert server["part_values"] == _test_part_values.ORBIT_VALUES
    listed = _ok(auth_client.get(CATALOG))["results"]
    (orbit,) = [entry for entry in listed if entry["id"] == "orbit-analytics"]
    assert orbit["servers"][0]["part_values"] == _test_part_values.ORBIT_VALUES
