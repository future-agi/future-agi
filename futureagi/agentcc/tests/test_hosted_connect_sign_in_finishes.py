"""An organization's end user signs in at a vendor with the client of the
organization's own app, from the link to the token, over the addresses that the
vendor and the browser really ask for."""

import re
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.urls import Resolver404, resolve
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from agentcc.models import AgentccMCPCredential
from agentcc.services import hosted_connect, mcp_connections
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.tests.mcp_upstream_oauth_helpers import seed_config
from agentcc.tests.test_connector_app_registration_switch import SWITCH
from agentcc.tests.test_connector_registers_by_itself import (  # noqa: F401
    APP,
    APP_URL,
    AppVendor,
    _set_up,
    _settings,
    answers,
)
from agentcc.views.hosted_connect import PREVIEW_FLAG_ENV

pytestmark = pytest.mark.django_db

PERSON = "eu-42"
BACK = "https://app.acme.test/return"


@pytest.fixture(autouse=True)
def _public(_settings, settings, monkeypatch, organization):  # noqa: F811
    monkeypatch.setenv(PREVIEW_FLAG_ENV, "true")
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
        "https://api.example.com" + connect.CALLBACK_PATH
    )
    hosted_connect.set_return_origins(organization, ["https://app.acme.test"])


@pytest.fixture
def backend(organization, user):
    """The organization's own backend, which makes the links."""
    secret = "test-hosted-secret-0123456789-not-real"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        type="user",
        enabled=True,
        name="Backend",
        api_key="test-hosted-key-0123456789-not-real",
        secret_key=secret,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def _continue(backend, organization, server_id=APP):
    """The person's browser on its way to the vendor: (browser, answer)."""
    minted = backend.post(
        "/agentcc/connect-links/",
        {"external_user_id": PERSON, "server_id": server_id, "return_url": BACK},
        format="json",
    )
    assert minted.status_code == 201, minted.json()
    link = minted.json()["result"]
    sealed = parse_qs(urlsplit(link["url"]).query)[hosted_connect.LINK_PARAM][0]
    browser = Client()
    path = f"/agentcc/hosted-connect/{organization.pk}"
    back = browser.post(f"{path}/start/", {hosted_connect.LINK_PARAM: sealed})
    proof = parse_qs(urlsplit(back["Location"]).fragment)["connect_proof"][0]
    confirmed = backend.post(
        f"/agentcc/connect-links/{link['link_id']}/confirm/",
        {"external_user_id": PERSON, "connect_proof": proof},
        format="json",
    )
    assert confirmed.status_code == 200, confirmed.json()
    return browser, browser.post(f"{path}/{link['link_id']}/continue/")


@pytest.mark.parametrize("names_itself", [True, False])
@pytest.mark.parametrize("way", ["registered", "document"])
def test_from_the_link_to_the_token(
    auth_client,
    organization,
    backend,
    answers,  # noqa: F811
    way,
    names_itself,
):
    by_document = way == "document"
    vendor = answers(AppVendor(iss=names_itself, cimd=by_document, dcr=not by_document))
    assert _set_up(auth_client).status_code == 201

    browser, leaves = _continue(backend, organization)
    assert leaves.status_code == 302, leaves.content
    asked = {k: v[0] for k, v in parse_qs(urlsplit(leaves["Location"]).query).items()}
    address = urlsplit(asked["redirect_uri"]).path
    assert (address == connect.HOSTED_CALLBACK_PATH) is names_itself
    if by_document:
        # The vendor reads who asks, and where the person may be sent.
        document = Client().get(urlsplit(asked["client_id"]).path)
        assert document.status_code == 200
        client = document.json()
        assert client["client_id"] == asked["client_id"]
    else:
        client = vendor.registrations[-1]
    assert client["redirect_uris"] == [asked["redirect_uri"]]
    assert Client().get(urlsplit(client["logo_uri"]).path).status_code == 200

    code, state = vendor.authorize(leaves["Location"])
    answer = {"code": code, "state": state}
    if names_itself:
        answer["iss"] = vendor.issuer
    page = browser.get(address, answer)

    assert page.status_code == 200, page.content
    assert b"is connected to" in page.content
    token = tokens.end_user_token(str(organization.pk), PERSON, APP)
    assert token.access.reveal() == vendor.issued[-1]["access_token"]


def test_an_answer_at_the_usual_address_is_not_taken(
    auth_client,
    organization,
    backend,
    answers,  # noqa: F811
):
    vendor = answers(AppVendor(iss=False))
    assert _set_up(auth_client).status_code == 201
    browser, leaves = _continue(backend, organization)
    code, state = vendor.authorize(leaves["Location"])

    page = browser.get(connect.HOSTED_CALLBACK_PATH, {"code": code, "state": state})

    assert page.status_code == 400
    assert not AgentccMCPCredential.objects.filter(end_user__isnull=False).exists()


@pytest.mark.parametrize("server_id", [APP, "own"])
def test_off_an_end_user_reads_it_before_the_vendor(
    auth_client,
    organization,
    backend,
    answers,  # noqa: F811
    monkeypatch,
    server_id,
):
    answers(AppVendor(iss=False, cimd=True))
    if server_id == APP:
        assert _set_up(auth_client).status_code == 201
    else:  # added by its address, not from the catalogue
        server = {
            "url": APP_URL,
            "transport": "http",
            "credential": {"mode": "per_user"},
        }
        seed_config(organization, {server_id: server})
    monkeypatch.delenv(SWITCH)

    _browser, stays = _continue(backend, organization, server_id)

    assert stays.status_code == 409
    assert b"This account cannot be connected here yet." in stays.content


def test_every_address_we_hand_out_is_answered(organization):
    """Return addresses, documents and pictures: each path that these modules
    name has a route. A path without one fails only at the vendor."""
    named = {
        f"{module.__name__}.{name}": value
        for module in (connect, hosted_connect, mcp_connections)
        for name, value in vars(module).items()
        if name.endswith("_PATH")
        and isinstance(value, str)
        and value.startswith(("/agentcc/", "/connect/"))
    }
    assert len(named) >= 9, named
    part = "0123456789abcdef"
    asked = {
        name: re.sub(r"\{\w*\}", str(uuid.uuid4()), path)
        for name, path in named.items()
    }
    asked.update(
        {
            url: urlsplit(url).path
            for url in (
                connect.callback_url(),
                connect.callback_url_with(part),
                connect.client_metadata_url(),
                connect.client_metadata_url(part),
                connect.hosted_callback_url(),
                connect.hosted_callback_url(part),
                connect.app_client_metadata_url(organization, ("read",), part),
                connect.app_mark_url(organization),
            )
        }
    )
    lost = []
    for name, path in asked.items():
        try:
            resolve(path)
        except Resolver404:
            lost.append(name)
    assert lost == []
