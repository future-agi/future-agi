"""A host selector may label its hosts in words (``hostLabels``): the card
carries them as ``host_labels`` so a person picks "US" or "EU", not a host.
Only the labels a record declares are on the card, and no host is chosen for
the person."""

import pytest

from agentcc.services import connector_catalog as catalog


@pytest.fixture(autouse=True)
def _rest_runtime(monkeypatch):
    # A REST provider is served only where a connectors runtime is configured.
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors.example.com"
    )


def _selector(app, provider):
    plan = catalog.load_bundle().apps[app].plans[provider]
    assert not isinstance(plan, catalog.Unavailable)
    return [
        part
        for part in plan.credential.card()["customer_parts"]
        if part.get("kind") == "host_selector"
    ]


def test_mailgun_card_labels_its_regions():
    (part,) = _selector("mailgun", "futureagi-rest")
    assert part["hosts"] == ["api.mailgun.net", "api.eu.mailgun.net"]
    assert part["host_labels"] == {
        "api.mailgun.net": "US",
        "api.eu.mailgun.net": "EU",
    }


def test_a_selector_without_labels_carries_none():
    (part,) = _selector("weaviate", "api-key")
    assert part["hosts"] and "host_labels" not in part


def test_mailgun_card_asks_for_its_region_as_an_exact_host():
    (part,) = _selector("mailgun", "futureagi-rest")
    assert part["host_match"] == "exact"
    assert part["label"] == "Region"
    assert part["help"] == "The region your sending domain was created in."


@pytest.mark.parametrize(
    ("app", "placeholder"),
    [
        ("activecampaign", "https://youraccount.api-us1.com"),
        ("shopify", "https://your-store.myshopify.com"),
    ],
)
def test_an_account_host_is_typed_under_the_vendor_domain(app, placeholder):
    (part,) = _selector(app, "futureagi-rest")
    assert part["host_match"] == "subdomain"
    assert part["placeholder"] == placeholder
