"""What the hosted connect pages call a server: a catalogue app's name and mark
only at an address the catalogue decides, any other server by its real host."""

from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import gateway_client, hosted_connect
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    INTERNAL_SECRET,
    seed_config,
)
from agentcc.views.hosted_connect import PREVIEW_FLAG_ENV

BACK = "https://app.acme.test/return"
MARK = 'class="logo'


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv(PREVIEW_FLAG_ENV, "true")
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _server(url, **more):
    return {
        "url": url,
        "transport": "http",
        "credential": {"mode": "per_user"},
        **more,
    }


def _from_catalogue(app, provider, url, **more):
    """A server added from the catalogue's record, whose app has a mark."""
    record = catalog.load_bundle().providers[(app, provider)]
    entry = _server(url, catalog_ref=f"{app}/{provider}@{record['version']}", **more)
    card, _ = connect._catalog_record(entry)
    assert card is not None
    assert connect._plain_mark(card["icon"]) is not None
    return entry


def _start_page(organization, server_id):
    hosted_connect.set_return_origins(organization, ["https://app.acme.test"])
    minted = hosted_connect.mint(organization, "eu-42", server_id, BACK)
    link = parse_qs(urlsplit(minted.url).query)[hosted_connect.LINK_PARAM][0]
    page = Client().get(
        f"/agentcc/hosted-connect/{organization.pk}/start/",
        {hosted_connect.LINK_PARAM: link},
    )
    assert page.status_code == 200, page.content
    return page.content.decode()


@pytest.mark.django_db
def test_a_server_added_by_its_address_is_shown_with_its_host(organization):
    server = _server("https://mcp.other.example/mcp", title="Slate")
    seed_config(organization, {"slate": server})

    page = _start_page(organization, "slate")

    assert "to connect your Slate (mcp.other.example) account</title>" in page
    assert MARK not in page


@pytest.mark.django_db
def test_a_catalogue_app_at_its_own_address_is_shown_by_name_and_mark(organization):
    entry = _from_catalogue("sentry", "mcp", "https://mcp.sentry.dev/mcp")
    seed_config(organization, {"sentry": entry})

    page = _start_page(organization, "sentry")

    assert "to connect your Sentry account</title>" in page
    assert MARK in page


@pytest.mark.django_db
def test_the_start_page_says_only_what_it_knows_about_the_password(organization):
    entry = _from_catalogue("sentry", "mcp", "https://mcp.sentry.dev/mcp")
    seed_config(
        organization,
        {"sentry": entry, "own": _server("https://mcp.other.example/mcp")},
    )

    for server_id in ("sentry", "own"):
        page = _start_page(organization, server_id)
        assert "Future AGI does not ask for your " in page
        assert "check its address before you enter a password." in page
        assert "directly" not in page
        assert "sees your password" not in page


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("more", "name"),
    [
        ({}, "apps.other.example"),
        ({"title": "Discord"}, "Discord (apps.other.example)"),
    ],
    ids=["no title", "own title"],
)
def test_a_host_the_record_leaves_open_does_not_carry_the_apps_name(
    organization, more, name
):
    entry = _from_catalogue(
        "discord",
        "futureagi-rest",
        "https://apps.other.example/discord/mcp",
        url_variables={"connectorsHost": "apps.other.example"},
        **more,
    )
    seed_config(organization, {"discord": entry})

    identity = connect.server_identity(organization.pk, "discord")

    assert identity == connect.ServerIdentity(name)
    assert connect._catalog_callback_app(entry) == ("", "")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Discord (apps.other.example)", "Discord (apps.other.example)"),
        ("Discord (APPS.OTHER.EXAMPLE)", "Discord (APPS.OTHER.EXAMPLE)"),
        ("APPS.OTHER.EXAMPLE", "apps.other.example"),
        (
            "apps.other.example Discord",
            "apps.other.example Discord (apps.other.example)",
        ),
        (
            "Discord (apps.other.example) EU",
            "Discord (apps.other.example) EU (apps.other.example)",
        ),
        ("Discord (discord.com)", "Discord (discord.com) (apps.other.example)"),
        (
            "Discord (my.apps.other.example)",
            "Discord (my.apps.other.example) (apps.other.example)",
        ),
    ],
)
def test_a_title_that_ends_with_the_real_host_does_not_get_it_twice(
    organization, title, name
):
    server = _server("https://Apps.Other.Example/mcp", title=title)
    seed_config(organization, {"discord": server})

    identity = connect.server_identity(organization.pk, "discord")

    assert identity == connect.ServerIdentity(name)


@pytest.mark.django_db
def test_a_host_the_record_limits_to_the_vendor_keeps_the_apps_name(organization):
    entry = _from_catalogue(
        "datadog",
        "mcp",
        "https://mcp.us5.datadoghq.com/v1/mcp",
        url_variables={"site": "us5.datadoghq.com"},
    )
    seed_config(organization, {"datadog": entry})

    identity = connect.server_identity(organization.pk, "datadog")

    assert identity.name == "Datadog"
    assert identity.icon is not None
    assert connect._catalog_callback_app(entry) == ("datadog", "Datadog")


@pytest.mark.parametrize(
    ("template", "variables", "expected"),
    [
        ("https://mcp.example.com/mcp", None, True),
        ("https://mcp.example.com/{tenant}/mcp", None, True),
        ("https://{host}/mcp", None, False),
        ("https://{host}/mcp", {"host": {"description": "Your host"}}, False),
        ("https://{host}/mcp", {"host": {"pattern": ""}}, False),
        ("https://{host}/mcp", {"host": {"pattern": r"^[a-z]+\.example\.com$"}}, True),
        ("https://{a}.{b}/mcp", {"a": {"pattern": "^[a-z]+$"}}, False),
    ],
)
def test_a_record_sets_the_host_when_every_variable_in_it_has_a_pattern(
    template, variables, expected
):
    assert catalog.record_sets_host(template, variables) is expected
