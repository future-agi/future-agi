"""A server that is not a catalogue app and signs people in at that app's vendor
needs the organization's own OAuth app: it does not get Future AGI's client."""

import pytest

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import ISSUER, _response, seed_config
from agentcc.tests.test_connector_registers_by_itself import (  # noqa: F401
    APP_URL,
    AppVendor,
    _query,
    _set_up,
    _settings,
    _start,
    answers,
)

pytestmark = pytest.mark.django_db

OTHER = "https://mcp.other.example/mcp"
CODE = "another_vendors_sign_in"


class Neighbours(AppVendor):
    """The catalogue app's vendor, and beside it a server at ``OTHER`` that names
    the sign-in at ``other_issuer``."""

    def __init__(self, other_issuer=ISSUER, **kwargs):
        super().__init__(**{"cimd": True, "dcr": False, **kwargs})
        self.other_issuer = other_issuer
        self.app_answers = True

    def fetch(self, url, **kwargs):
        if url.startswith("https://mcp.other.example/"):
            return _response(
                200, {"resource": OTHER, "authorization_servers": [self.other_issuer]}
            )
        if url.startswith("https://mcp.sentry.dev/") and not self.app_answers:
            return _response(503, {})
        if self.other_issuer != ISSUER and url.startswith(self.other_issuer):
            page = self.other_issuer
            return _response(
                200,
                {
                    **self.metadata(),
                    "issuer": page,
                    "authorization_endpoint": f"{page}/authorize",
                    "token_endpoint": f"{page}/token",
                },
            )
        return super().fetch(url, **kwargs)


@pytest.fixture
def vendor_domains(monkeypatch):
    """The catalogue with other domains for some apps' vendors."""
    bundle = catalog.load_bundle()

    def use(**domains):
        apps = {
            app_id: {**app, "vendor": {**app["vendor"], "domains": domains[app_id]}}
            if app_id in domains
            else app
            for app_id, app in bundle.apps.items()
        }
        changed = catalog.CatalogBundle(apps, bundle.providers, bundle.providers_by_app)
        monkeypatch.setattr(catalog, "load_bundle", lambda: changed)

    return use


def _added(url, **more):
    return {
        "url": url,
        "transport": "http",
        "credential": {"mode": "per_user"},
        **more,
    }


@pytest.mark.parametrize("app_answers", [True, False])
@pytest.mark.parametrize("moved", [False, True], ids=["added", "app moved away"])
def test_a_server_with_an_apps_sign_in_is_refused(
    auth_client,
    organization,
    answers,  # noqa: F811
    vendor_domains,
    moved,
    app_answers,
):
    vendor = answers(Neighbours())
    vendor.app_answers = app_answers
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    ref = {"catalog_ref": "sentry/mcp@1.0.1"} if moved else {}
    seed_config(organization, {"other": _added(OTHER, **ref)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in (refused.json()["detail"])
    )


@pytest.mark.parametrize(
    ("url", "issuer"),
    [
        # Another server of the vendor.
        ("https://mcp.vendor.example/mcp", ISSUER),
        # A customer's own sign-in at the vendor, as identity providers give.
        (OTHER, "https://customer.vendor.example"),
        # Nobody's in the catalogue.
        (OTHER, "https://auth.other.example"),
    ],
    ids=["the vendor's own server", "a customer's sign-in", "an own sign-in"],
)
def test_other_servers_sign_in_as_before(
    auth_client,
    organization,
    answers,  # noqa: F811
    vendor_domains,
    url,
    issuer,
):
    resource = url if url != OTHER else APP_URL
    answers(Neighbours(other_issuer=issuer, resource=resource))
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(url)})
    started = _start(auth_client, "other")
    assert started.status_code == 200, started.json()
    assert _query(started)["client_id"].startswith("https://api.example.test/")


def test_with_the_organizations_own_app_the_server_signs_in(
    auth_client,
    organization,
    user,
    answers,  # noqa: F811
    vendor_domains,
):
    from agentcc.tests.test_mcp_connections import ORG_CLIENT_ID, _org_app

    answers(Neighbours(auth_methods=["client_secret_post"]))
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"issues": _added(OTHER)})
    _org_app(organization, user)
    assert _query(_start(auth_client, "issues"))["client_id"] == ORG_CLIENT_ID


def test_an_app_whose_vendor_signs_in_at_another_ones_is_no_borrower(
    auth_client,
    answers,  # noqa: F811
    vendor_domains,
):
    """As Trello does at Atlassian."""
    answers(AppVendor())
    vendor_domains(sentry=["sentry.dev"], linear=["linear.app", "vendor.example"])
    assert _set_up(auth_client).status_code == 201
    assert _start(auth_client).status_code == 200


def test_the_shipped_catalogue_names_its_vendors_domains():
    """Without them the rule would find nobody."""
    bundle = catalog.load_bundle()
    from agentcc.services import connector_borrowed_sign_in as borrowed

    nameless = [
        app_id
        for app_id, app in bundle.apps.items()
        if any(borrowed._sign_ins(bundle, app_id)) and not borrowed._domains(app)
    ]
    assert nameless == []
    assert connect.host_of(ISSUER) == "auth.vendor.example"
