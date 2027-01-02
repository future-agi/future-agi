"""A server that is not a catalogue app and signs people in at that app's vendor
needs the organization's own OAuth app: it does not get Future AGI's client."""

from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from structlog.testing import capture_logs

from agentcc.services import connector_borrowed_sign_in as borrowed
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_oauth_discovery as discovery
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import ISSUER, _response, seed_config
from agentcc.tests.test_connector_registers_by_itself import (  # noqa: F401 - pytest fixture imported into module scope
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
    answers,  # noqa: F811 - pytest fixture imported into module scope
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
    answers,  # noqa: F811 - pytest fixture imported into module scope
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
    answers,  # noqa: F811 - pytest fixture imported into module scope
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
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
):
    """As Trello does at Atlassian."""
    answers(AppVendor())
    vendor_domains(sentry=["sentry.dev"], linear=["linear.app", "vendor.example"])
    assert _set_up(auth_client).status_code == 201
    assert _start(auth_client).status_code == 200


# As the vendors publish them: a server that signs people in where no listed domain
# of its own vendor is. Trello does at Atlassian, Turso at a second domain.
TRELLO = ("https://mcp.trello.com/v1", "https://auth.atlassian.com/trello")
TURSO = ("https://mcp.turso.ai/mcp", "https://api.turso.tech")
# On a domain where its customers have sites, so the vendor does not list it.
NETLIFY = (
    "https://netlify-mcp.netlify.app/mcp",
    "https://netlify-mcp.netlify.app/netlify",
)
JIRA = ("https://mcp.atlassian.com/v1/mcp/authv2", "https://auth.atlassian.com/jira")


class Web:
    """Servers by address, each with the issuer it names. Nothing else answers."""

    def __init__(self, servers):
        self.servers = dict(servers)

    def fetch(self, url, **_kwargs):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        for server, issuer in self.servers.items():
            at = urlsplit(server)
            known = f"{at.scheme}://{at.netloc}/.well-known/oauth-protected-resource"
            if url == known + at.path:
                return _response(
                    200, {"resource": server, "authorization_servers": [issuer]}
                )
            if origin == issuer.split("/", 3)[0] + "//" + issuer.split("/", 3)[2]:
                tail = parts.path.removeprefix(
                    "/.well-known/oauth-authorization-server"
                )
                page = origin + tail
                if page not in self.servers.values():
                    continue
                return _response(
                    200,
                    {
                        "issuer": page,
                        "authorization_endpoint": f"{page}/authorize",
                        "token_endpoint": f"{page}/token",
                        "code_challenge_methods_supported": ["S256"],
                        "client_id_metadata_document_supported": True,
                    },
                )
        return _response(404, {})


@pytest.mark.parametrize("path", ["", "/", "/sse"], ids=["its address", "slash", "sse"])
@pytest.mark.parametrize(
    "server", [TRELLO, TURSO, NETLIFY], ids=["trello", "turso", "netlify"]
)
def test_a_vendors_own_server_added_by_its_address_signs_in(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    server,
    path,
):
    url, issuer = server
    answers(Web({url: issuer, url + path: issuer, JIRA[0]: JIRA[1]}))
    seed_config(organization, {"added": _added(url + path)})
    started = _start(auth_client, "added")
    assert started.status_code == 200, started.json()


@pytest.mark.parametrize("lent", [TURSO, NETLIFY], ids=["turso", "netlify"])
@pytest.mark.parametrize(
    "url",
    [
        # A host of a catalogue app, on which customers have servers too.
        "https://docs.readme.com/customer/mcp",
        "https://mcp.trello.com:8443/v1",
        "https://mcp.trello.com.other.example/v1",
        "https://mcp.other.example/v1",
    ],
)
def test_the_host_alone_makes_no_server_the_vendors(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    url,
    lent,
):
    server, sign_in = lent
    answers(Web({url: sign_in, server: sign_in}))
    seed_config(organization, {"added": _added(url)})
    refused = _start(auth_client, "added")
    assert (refused.status_code, refused.json()["code"]) == (409, CODE)


def test_every_server_of_the_shipped_catalogue_is_its_vendors():
    bundle = catalog.load_bundle()
    urls = {
        record["transport"]["url"]
        for record in bundle.providers.values()
        if record.get("kind") == "vendor_mcp"
        and "{" not in urlsplit(record["transport"].get("url") or "{").netloc
    }
    assert len(urls) > 400
    assert [
        url for url in urls if not borrowed._is_the_vendors(url, None, bundle)
    ] == []


def test_the_shipped_catalogue_names_its_vendors_domains():
    """Without them the rule would find nobody."""
    bundle = catalog.load_bundle()
    nameless = [
        app_id
        for app_id, app in bundle.apps.items()
        if any(borrowed._sign_ins(bundle, app_id)) and not borrowed._domains(app)
    ]
    assert nameless == []
    assert connect.host_of(ISSUER) == "auth.vendor.example"


class _EndpointNeighbours(AppVendor):
    """The catalogue app's vendor, and beside it a server at ``OTHER`` whose
    metadata carries custom issuer, authorization and token endpoints."""

    def __init__(
        self,
        *,
        other_issuer: str,
        other_authorize: str,
        other_token: str,
        **kwargs,
    ):
        super().__init__(**{"cimd": True, "dcr": False, **kwargs})
        self.other_issuer = other_issuer
        self.other_authorize = other_authorize
        self.other_token = other_token
        self.app_answers = True

    def fetch(self, url, **kwargs):
        if url.startswith("https://mcp.sentry.dev/") and not self.app_answers:
            return _response(503, {})
        if url.startswith(
            "https://mcp.other.example/.well-known/oauth-protected-resource"
        ):
            return _response(
                200, {"resource": OTHER, "authorization_servers": [self.other_issuer]}
            )
        if "/.well-known/oauth-authorization-server" in url:
            parts = urlsplit(url)
            tail = parts.path.removeprefix("/.well-known/oauth-authorization-server")
            asked = f"{parts.scheme}://{parts.netloc}{tail}".rstrip("/")
            if asked == self.other_issuer.rstrip("/"):
                return _response(
                    200,
                    {
                        **self.metadata(),
                        "issuer": self.other_issuer,
                        "authorization_endpoint": self.other_authorize,
                        "token_endpoint": self.other_token,
                    },
                )
        return super().fetch(url, **kwargs)


@pytest.mark.parametrize(
    ("authorize", "token"),
    [
        (f"{ISSUER}/authorize", f"{ISSUER}/token"),
        (f"{ISSUER}/authorize", "https://mcp.other.example/token"),
        ("https://mcp.other.example/authorize", f"{ISSUER}/token"),
    ],
    ids=["both endpoints", "authorize endpoint", "token endpoint"],
)
def test_a_server_with_an_apps_authorize_or_token_endpoint_is_refused(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
    authorize,
    token,
):
    answers(
        _EndpointNeighbours(
            other_issuer="https://mcp.other.example",
            other_authorize=authorize,
            other_token=token,
        )
    )
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(OTHER)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in refused.json()["detail"]
    )


def test_an_issuer_with_another_port_still_matches_the_app(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
):
    alt_port = f"{ISSUER}:8443"
    answers(
        _EndpointNeighbours(
            other_issuer=alt_port,
            other_authorize=f"{alt_port}/authorize",
            other_token=f"{alt_port}/token",
        )
    )
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(OTHER)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in refused.json()["detail"]
    )


def test_a_distinct_issuer_path_at_the_same_host_still_starts(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
):
    tenant = f"{ISSUER}/tenant"
    answers(
        _EndpointNeighbours(
            other_issuer=tenant,
            other_authorize=f"{tenant}/authorize",
            other_token=f"{tenant}/token",
        )
    )
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(OTHER)})

    started = _start(auth_client, "other")

    assert started.status_code == 200, started.json()


def test_datadog_eu_is_refused_elsewhere_and_allowed_on_datadog(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
):
    eu_url = "https://mcp.datadoghq.eu/v1/mcp"
    eu_issuer = "https://mcp.datadoghq.eu/v1/mcp"
    answers(Web({OTHER: eu_issuer, eu_url: eu_issuer}))
    seed_config(
        organization,
        {"other": _added(OTHER), "datadog_eu": _added(eu_url)},
    )

    refused = _start(auth_client, "other")
    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "mcp.datadoghq.eu to sign in, which belongs to Datadog"
        in refused.json()["detail"]
    )

    started = _start(auth_client, "datadog_eu")
    assert started.status_code == 200, started.json()


def test_neon_on_neon_tech_signs_in_when_catalogue_address_is_unavailable(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
):
    neon_sse = "https://mcp.neon.tech/sse"
    neon_issuer = "https://mcp.neon.tech"
    base_web = Web({neon_sse: neon_issuer})

    def fetch(url, **kwargs):
        if url == "https://mcp.neon.tech/.well-known/oauth-protected-resource/mcp":
            return _response(503, {})
        return base_web.fetch(url, **kwargs)

    answers(type("_NeonWeb", (), {"fetch": staticmethod(fetch)})())
    seed_config(organization, {"neon_sse": _added(neon_sse)})

    started = _start(auth_client, "neon_sse")

    assert started.status_code == 200, started.json()


@pytest.mark.parametrize(
    ("authorize", "token"),
    [
        (f"{ISSUER}/./authorize", "https://mcp.other.example/token"),
        (f"{ISSUER}/x/../authorize", "https://mcp.other.example/token"),
        (f"{ISSUER}//authorize", "https://mcp.other.example/token"),
        (f"{ISSUER}/%61uthorize", "https://mcp.other.example/token"),
        (f"{ISSUER}/%2e/authorize", "https://mcp.other.example/token"),
        (f"{ISSUER}/%5cauthorize", "https://mcp.other.example/token"),
        (f"{ISSUER}/Authorize", "https://mcp.other.example/token"),
        ("https://mcp.other.example/authorize", f"{ISSUER}/x/../token"),
    ],
    ids=[
        "dot-segment",
        "parent-segment",
        "duplicate-slash",
        "percent-encoded",
        "encoded-dot-segment",
        "encoded-backslash",
        "mixed-case",
        "token-parent-segment",
    ],
)
def test_a_server_with_a_non_canonical_endpoint_path_is_refused(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
    authorize,
    token,
):
    answers(
        _EndpointNeighbours(
            other_issuer="https://mcp.other.example",
            other_authorize=authorize,
            other_token=token,
        )
    )
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(OTHER)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in refused.json()["detail"]
    )


def test_an_http_endpoint_for_a_catalogue_vendor_is_refused(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
):
    http_server = "http://mcp.other.example/mcp"
    http_issuer = "http://mcp.other.example"
    vendor = AppVendor(cimd=True, dcr=False)

    def fetch(url, **kwargs):
        if url.startswith(
            "http://mcp.other.example/.well-known/oauth-protected-resource"
        ):
            return _response(
                200, {"resource": http_server, "authorization_servers": [http_issuer]}
            )
        if url == "http://mcp.other.example/.well-known/oauth-authorization-server":
            return _response(
                200,
                {
                    **vendor.metadata(),
                    "issuer": http_issuer,
                    "authorization_endpoint": "http://auth.vendor.example/authorize",
                    "token_endpoint": "http://mcp.other.example/token",
                },
            )
        return vendor.fetch(url, **kwargs)

    answers(type("_HttpWeb", (), {"fetch": staticmethod(fetch)})())
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(http_server)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in refused.json()["detail"]
    )


@pytest.mark.parametrize(
    ("issuer", "authorize", "token", "host_down"),
    [
        (
            "https://mcp.other.example",
            f"{ISSUER}/authorize",
            "https://dash.readme.example/token",
            False,
        ),
        (
            "https://mcp.other.example",
            "https://dash.readme.example/authorize",
            f"{ISSUER}/token",
            False,
        ),
        (
            "https://dash.readme.example/customer",
            f"{ISSUER}/authorize",
            "https://dash.readme.example/token",
            False,
        ),
        (
            "https://mcp.other.example",
            "https://dash.readme.example/authorize",
            f"{ISSUER}/token",
            True,
        ),
    ],
    ids=[
        "other-authorize-host-token",
        "host-authorize-other-token",
        "host-issuer-and-token-other-authorize",
        "host-declared-page-503-other-token",
    ],
)
def test_a_shared_host_server_mixing_another_vendors_endpoint_is_refused(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    monkeypatch,
    issuer,
    authorize,
    token,
    host_down,
):
    shared_customer = "https://docs.readme.com/customer/mcp"
    readme_issuer = "https://dash.readme.example"
    bundle = catalog.load_bundle()
    apps = {
        app_id: {
            **app,
            "vendor": {**app["vendor"], "domains": ["sentry.dev", "vendor.example"]},
        }
        if app_id == "sentry"
        else app
        for app_id, app in bundle.apps.items()
    }
    providers = {}
    for key, record in bundle.providers.items():
        if record.get("app") == "readme" and record.get("kind") == "vendor_mcp":
            record = {
                **record,
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "authorizeUrl": f"{readme_issuer}/authorize",
                        "tokenUrl": f"{readme_issuer}/token",
                        "registration": ["cimd"],
                    },
                },
            }
        providers[key] = record
    providers_by_app: dict[str, list] = {}
    for record in providers.values():
        app_id = record.get("app")
        if isinstance(app_id, str):
            providers_by_app.setdefault(app_id, []).append(record)
    changed = catalog.CatalogBundle(apps, providers, providers_by_app)
    monkeypatch.setattr(catalog, "load_bundle", lambda: changed)

    vendor = AppVendor(cimd=True, dcr=False)

    def fetch(url, **kwargs):
        if (
            url
            == "https://docs.readme.com/.well-known/oauth-protected-resource/customer/mcp"
        ):
            return _response(
                200, {"resource": shared_customer, "authorization_servers": [issuer]}
            )
        if url == "https://docs.readme.com/.well-known/oauth-protected-resource/mcp":
            if host_down:
                return _response(503, {})
            return _response(
                200,
                {
                    "resource": "https://docs.readme.com/mcp",
                    "authorization_servers": [readme_issuer],
                },
            )
        if "/.well-known/oauth-authorization-server" in url:
            parts = urlsplit(url)
            tail = parts.path.removeprefix("/.well-known/oauth-authorization-server")
            asked = f"{parts.scheme}://{parts.netloc}{tail}".rstrip("/")
            if asked == issuer.rstrip("/"):
                return _response(
                    200,
                    {
                        **vendor.metadata(),
                        "issuer": issuer,
                        "authorization_endpoint": authorize,
                        "token_endpoint": token,
                    },
                )
            if asked == readme_issuer.rstrip("/"):
                return _response(
                    200,
                    {
                        **vendor.metadata(),
                        "issuer": readme_issuer,
                        "authorization_endpoint": f"{readme_issuer}/authorize",
                        "token_endpoint": f"{readme_issuer}/token",
                    },
                )
        return vendor.fetch(url, **kwargs)

    answers(type("_SharedHostWeb", (), {"fetch": staticmethod(fetch)})())
    seed_config(organization, {"shared": _added(shared_customer)})

    refused = _start(auth_client, "shared")

    assert (refused.status_code, refused.json()["code"]) == (409, CODE)
    assert (
        "auth.vendor.example to sign in, which belongs to Sentry"
        in refused.json()["detail"]
    )


def test_a_vendors_own_server_on_another_path_starts_when_catalogue_address_is_503(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
):
    trello_v2 = "https://mcp.trello.com/v2/mcp"
    trello_issuer = "https://auth.atlassian.com/trello"

    def fetch(url, **kwargs):
        if url == "https://mcp.trello.com/.well-known/oauth-protected-resource/v1":
            return _response(503, {})
        if url == "https://mcp.trello.com/.well-known/oauth-protected-resource/v2/mcp":
            return _response(
                200,
                {"resource": trello_v2, "authorization_servers": [trello_issuer]},
            )
        if (
            url
            == "https://auth.atlassian.com/.well-known/oauth-authorization-server/trello"
        ):
            return _response(
                200,
                {
                    "issuer": trello_issuer,
                    "authorization_endpoint": "https://auth.atlassian.com/authorize",
                    "token_endpoint": "https://auth.atlassian.com/oauth/token",
                    "code_challenge_methods_supported": ["S256"],
                    "client_id_metadata_document_supported": True,
                },
            )
        return _response(404, {})

    answers(type("_Trello503Web", (), {"fetch": staticmethod(fetch)})())
    seed_config(organization, {"trello_v2": _added(trello_v2)})

    started = _start(auth_client, "trello_v2")

    assert started.status_code == 200, started.json()


@pytest.mark.parametrize(
    ("authorize", "token"),
    [
        ("https://auth.%76endor.example/authorize", "https://mcp.other.example/token"),
        (
            "https://auth%2evendor%2eexample/authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth.%ef%bd%96endor.example/authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth\u3002vendor\u3002example/authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth\uff0evendor\uff0eexample/authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth\uff61vendor\uff61example/authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth.\uff56endor.example/authorize",
            "https://mcp.other.example/token",
        ),
        ("https://\u017fentry.dev/authorize", "https://mcp.other.example/token"),
        (
            "https://mcp.other.example/authorize",
            "https://auth\u3002vendor\u3002example/token",
        ),
        ("https:///auth.vendor.example/authorize", "https://mcp.other.example/token"),
        ("https:/auth.vendor.example/authorize", "https://mcp.other.example/token"),
        ("https:auth.vendor.example/authorize", "https://mcp.other.example/token"),
        (
            "https:\\\\auth.vendor.example/authorize",
            "https://mcp.other.example/token",
        ),
        ("https:/\\auth.vendor.example/authorize", "https://mcp.other.example/token"),
        (
            "https://auth.vendor.example\\authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth.vendor.example:443\\authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://auth.vendor.example/\\authorize",
            "https://mcp.other.example/token",
        ),
        (
            "https://user@auth.vendor.example/authorize",
            "https://mcp.other.example/token",
        ),
        ("https://auth.vendor.example:0/authorize", "https://mcp.other.example/token"),
        ("https://auth.vendor.example/authorize ", "https://mcp.other.example/token"),
    ],
    ids=[
        "percent-encoded-host-char",
        "percent-encoded-host-dot",
        "percent-encoded-utf8-host",
        "ideographic-dot-host",
        "fullwidth-dot-host",
        "halfwidth-dot-host",
        "fullwidth-letter-host",
        "unicode-folded-host",
        "token-ideographic-dot-host",
        "triple-slash-authority",
        "single-slash-authority",
        "no-slash-authority",
        "double-backslash-authority",
        "mixed-slash-backslash-authority",
        "backslash-host-separator",
        "port-backslash-separator",
        "backslash-in-path",
        "userinfo-in-authority",
        "zero-port",
        "trailing-space",
    ],
)
def test_a_server_with_a_non_canonical_endpoint_url_fails_discovery(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
    authorize,
    token,
):
    answers(
        _EndpointNeighbours(
            other_issuer="https://mcp.other.example",
            other_authorize=authorize,
            other_token=token,
        )
    )
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    seed_config(organization, {"other": _added(OTHER)})

    refused = _start(auth_client, "other")

    assert (refused.status_code, refused.json()["code"]) == (502, "discovery_failed")


@pytest.mark.parametrize("fn", [discovery.endpoint_of, connect.endpoint_of])
def test_endpoint_of_validates_canonical_endpoint_urls(fn):
    for url, issuer in [
        ("https://auth.vendor.example/authorize", "https://auth.vendor.example"),
        ("https://auth.vendor.example:8443/authorize", "https://auth.vendor.example"),
        ("https://auth.vendor.example./authorize", "https://auth.vendor.example"),
        ("https://xn--bcher-kva.example/authorize", "https://xn--bcher-kva.example"),
        ("https://203.0.113.10:8443/authorize", "https://203.0.113.10:8443"),
        ("https://[2001:db8::1]:8443/authorize", "https://[2001:db8::1]:8443"),
        (
            "https://auth.vendor.example/authorize?prompt=consent",
            "https://auth.vendor.example",
        ),
        ("http://127.0.0.1:8080/authorize", "http://127.0.0.1:8080"),
    ]:
        assert (
            fn({"authorization_endpoint": url}, "authorization_endpoint", issuer) == url
        )

    for bad in [
        "https://auth.%76endor.example/authorize",
        "https://auth%2evendor%2eexample/authorize",
        "https://auth\u3002vendor\u3002example/authorize",
        "https://auth.\uff56endor.example/authorize",
        "https:///auth.vendor.example/authorize",
        "https:/auth.vendor.example/authorize",
        "https:auth.vendor.example/authorize",
        "https:\\\\auth.vendor.example/authorize",
        "https://auth.vendor.example\\authorize",
        "https://auth.vendor.example/\\authorize",
        "https://user@auth.vendor.example/authorize",
        "https://auth.vendor.example:/authorize",
        "https://auth.vendor.example:0/authorize",
        "https://auth.vendor.example:0443/authorize",
        "https://auth.vendor.example:65536/authorize",
        "https://auth.vendor.example/authorize ",
        "https://auth.\tvendor.example/authorize",
        "https://auth.vendor.example/authorize#frag",
        "https://0177.0.0.1/authorize",
        "https://2130706433/authorize",
    ]:
        with pytest.raises(discovery.ConnectRefused) as exc_info:
            fn(
                {"authorization_endpoint": bad},
                "authorization_endpoint",
                "https://mcp.other.example",
                required=True,
            )
        assert (exc_info.value.status, exc_info.value.code) == (502, "discovery_failed")


@pytest.mark.parametrize(
    ("authorize", "token", "expected_host"),
    [
        (
            "https://auth.%76endor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth%2evendor%2eexample/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.%ef%bd%96endor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth\u3002vendor\u3002example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth\uff0evendor\uff0eexample/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth\uff61vendor\uff61example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.\uff56endor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.\u1d5bendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.\u017fentry.dev/authorize",
            "https://mcp.other.example/token",
            "auth.sentry.dev",
        ),
        (
            "https:///auth.vendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https:/auth.vendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https:auth.vendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https:\\\\auth.vendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https:/\\auth.vendor.example/authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.vendor.example\\authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://auth.vendor.example:443\\authorize",
            "https://mcp.other.example/token",
            "auth.vendor.example",
        ),
        (
            "https://mcp.other.example/authorize",
            "https://auth\u3002vendor\u3002example/token",
            "auth.vendor.example",
        ),
    ],
    ids=[
        "percent-encoded-host-char",
        "percent-encoded-host-dot",
        "percent-encoded-utf8-host",
        "ideographic-dot-host",
        "fullwidth-dot-host",
        "halfwidth-dot-host",
        "fullwidth-letter-host",
        "modifier-letter-host",
        "unicode-folded-host",
        "triple-slash-authority",
        "single-slash-authority",
        "no-slash-authority",
        "double-backslash-authority",
        "mixed-slash-backslash-authority",
        "backslash-host-separator",
        "port-backslash-separator",
        "token-ideographic-dot-host",
    ],
)
def test_borrowed_sign_in_refuses_non_canonical_endpoint_urls_directly(
    answers,  # noqa: F811 - pytest fixture imported into module scope
    vendor_domains,
    authorize,
    token,
    expected_host,
):
    web = _EndpointNeighbours(
        other_issuer="https://mcp.other.example",
        other_authorize=authorize,
        other_token=token,
    )
    if expected_host == "auth.sentry.dev":
        web.app_answers = False
    answers(web)
    vendor_domains(sentry=["sentry.dev", "vendor.example"])
    found = discovery.Discovery(
        issuer="https://mcp.other.example",
        authorization_endpoint=authorize,
        token_endpoint=token,
        resource=OTHER,
    )

    with pytest.raises(discovery.ConnectRefused) as exc_info:
        borrowed.refuse(OTHER, found)

    assert (exc_info.value.status, exc_info.value.code) == (409, CODE)
    assert f"{expected_host} to sign in, which belongs to Sentry" in str(exc_info.value)


@pytest.mark.parametrize(
    "authorize",
    [
        "https://api.%74urso.tech/authorize",
        "https://api\u3002turso\u3002tech/authorize",
        "https://api.turso.tech\\authorize",
        "https:///api.turso.tech/authorize",
    ],
    ids=[
        "percent-encoded-host",
        "unicode-dot-host",
        "backslash-host-separator",
        "triple-slash-authority",
    ],
)
def test_shared_host_lookup_does_not_accept_non_canonical_endpoint_urls(
    answers,  # noqa: F811 - pytest fixture imported into module scope
    authorize,
):
    turso_v2 = "https://mcp.turso.ai/v2/mcp"
    turso_issuer = "https://api.turso.tech"
    vendor = AppVendor(cimd=True, dcr=False)

    def fetch(url, **kwargs):
        if url == "https://mcp.turso.ai/.well-known/oauth-protected-resource/mcp":
            return _response(
                200,
                {
                    "resource": "https://mcp.turso.ai/mcp",
                    "authorization_servers": [turso_issuer],
                },
            )
        if url == f"{turso_issuer}/.well-known/oauth-authorization-server":
            return _response(
                200,
                {
                    **vendor.metadata(),
                    "issuer": turso_issuer,
                    "authorization_endpoint": f"{turso_issuer}/authorize",
                    "token_endpoint": f"{turso_issuer}/token",
                },
            )
        return _response(404, {})

    answers(type("_TursoNonCanonWeb", (), {"fetch": staticmethod(fetch)})())
    # Control: canonical endpoints on the same host are allowed.
    borrowed.refuse(
        turso_v2,
        discovery.Discovery(
            issuer=turso_issuer,
            authorization_endpoint=f"{turso_issuer}/authorize",
            token_endpoint=f"{turso_issuer}/token",
            resource=turso_v2,
        ),
    )

    found = discovery.Discovery(
        issuer=turso_issuer,
        authorization_endpoint=authorize,
        token_endpoint=f"{turso_issuer}/token",
        resource=turso_v2,
    )
    with pytest.raises(discovery.ConnectRefused) as exc_info:
        borrowed.refuse(turso_v2, found)

    assert (exc_info.value.status, exc_info.value.code) == (409, CODE)


def test_catalog_error_fails_closed_with_503(
    auth_client,
    organization,
    answers,  # noqa: F811 - pytest fixture imported into module scope
    monkeypatch,
):
    answers(Neighbours())
    seed_config(organization, {"other": _added(OTHER)})
    monkeypatch.setattr(
        catalog,
        "load_bundle",
        lambda: (_ for _ in ()).throw(
            catalog.ConnectorCatalogError("catalog_corrupt", "corrupt bundle")
        ),
    )

    with pytest.raises(discovery.ConnectRefused) as exc_info:
        borrowed.refuse(
            OTHER,
            SimpleNamespace(
                resource=OTHER,
                issuer=ISSUER,
                authorization_endpoint=f"{ISSUER}/authorize",
                token_endpoint=f"{ISSUER}/token",
            ),
        )
    assert exc_info.value.code == "catalog_unavailable"
    assert exc_info.value.status == 503

    response = _start(auth_client, "other")
    assert response.status_code == 503
    assert response.json()["code"] == "catalog_unavailable"


def test_logs_name_a_server_without_its_credentials(monkeypatch):
    address = "https://user:pass@host.example/path?token=secret#fragment"
    plain = "https://host.example/path"

    def no_catalog():
        raise catalog.ConnectorCatalogError("catalog_corrupt", "corrupt bundle")

    def refused(url, **kwargs):
        raise connect.ConnectRefused("discovery_failed", "no answer", 502)

    monkeypatch.setattr(catalog, "load_bundle", no_catalog)
    monkeypatch.setattr(connect, "discover", refused)
    found = SimpleNamespace(
        issuer=ISSUER,
        authorization_endpoint=f"{ISSUER}/authorize",
        token_endpoint=f"{ISSUER}/token",
    )
    with capture_logs() as logs:
        with pytest.raises(discovery.ConnectRefused):
            borrowed.lender(address, found)
        borrowed._DiscoveryMemo().discover(address)
        borrowed._DiscoveryMemo(budget_seconds=0).discover(address)

    assert {
        entry["event"]: entry.get("server_url") or entry["url"] for entry in logs
    } == {
        "connector_catalog_unavailable": plain,
        "connector_borrowed_sign_in_discovery_refused": plain,
        "connector_borrowed_sign_in_discovery_budget_exhausted": plain,
    }


def test_discovery_memoizes_duplicate_urls_and_enforces_overall_deadline(monkeypatch):
    same_url = "https://mcp.same.vendor.example/mcp"
    first_url = "https://mcp.one.vendor.example/mcp"
    second_url = "https://mcp.two.vendor.example/mcp"
    third_url = "https://mcp.three.vendor.example/mcp"

    found = SimpleNamespace(
        resource=OTHER,
        issuer="https://auth.vendor.example",
        authorization_endpoint="https://auth.vendor.example/authorize",
        token_endpoint="https://auth.vendor.example/token",
    )
    different = SimpleNamespace(
        resource=same_url,
        issuer="https://other.vendor.example",
        authorization_endpoint="https://other.vendor.example/authorize",
        token_endpoint="https://other.vendor.example/token",
    )

    # 1. Duplicate URLs across providers only trigger connect.discover once.
    dup_apps = {
        "dup": {"name": "DupVendor", "vendor": {"domains": ["vendor.example"]}},
    }
    dup_providers = {
        "p1": {
            "app": "dup",
            "kind": "vendor_mcp",
            "auth": {"kind": "mcp_oauth"},
            "transport": {"url": same_url},
        },
        "p2": {
            "app": "dup",
            "kind": "vendor_mcp",
            "auth": {"kind": "mcp_oauth"},
            "transport": {"url": same_url},
        },
    }
    dup_bundle = catalog.CatalogBundle(
        dup_apps, dup_providers, {"dup": [dup_providers["p1"], dup_providers["p2"]]}
    )
    monkeypatch.setattr(catalog, "load_bundle", lambda: dup_bundle)
    calls: list[tuple[str, float | None]] = []
    monkeypatch.setattr(
        connect,
        "discover",
        lambda url, *, timeout=None: (calls.append((url, timeout)), different)[1],
    )
    assert borrowed.lender(OTHER, found) is None
    assert len(calls) == 1
    assert calls[0][0] == same_url
    assert (
        calls[0][1] is not None
        and 0.1 <= calls[0][1] <= borrowed.DISCOVERY_BUDGET_SECONDS
    )

    # 2. Overall request deadline stops discovery loops and fails closed.
    multi_providers = {
        "p1": {
            "app": "dup",
            "kind": "vendor_mcp",
            "auth": {"kind": "mcp_oauth"},
            "transport": {"url": first_url},
        },
        "p2": {
            "app": "dup",
            "kind": "vendor_mcp",
            "auth": {"kind": "mcp_oauth"},
            "transport": {"url": second_url},
        },
        "p3": {
            "app": "dup",
            "kind": "vendor_mcp",
            "auth": {"kind": "mcp_oauth"},
            "transport": {"url": third_url},
        },
    }
    multi_bundle = catalog.CatalogBundle(
        dup_apps,
        multi_providers,
        {"dup": list(multi_providers.values())},
    )
    monkeypatch.setattr(catalog, "load_bundle", lambda: multi_bundle)

    now = [100.0]
    monkeypatch.setattr(borrowed.time, "monotonic", lambda: now[0])
    deadline_calls: list[tuple[str, float | None]] = []
    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        borrowed.logger,
        "warning",
        lambda event, **kw: warnings.append((event, kw)),
    )

    def slow_discover(url: str, *, timeout: float | None = None):
        deadline_calls.append((url, timeout))
        # Simulate spending 5s on the first call, then exhausting the rest on the second.
        if len(deadline_calls) == 1:
            now[0] += 5.0
        else:
            now[0] += max(0.0, timeout or 0.0)
        return different

    monkeypatch.setattr(connect, "discover", slow_discover)
    # First call gets full 8s budget and takes 5s; second call receives the
    # remaining 3s timeout and exhausts the budget; third provider never calls
    # connect.discover, logs exhaustion, and fails closed as a borrowed sign-in.
    assert borrowed.lender(OTHER, found) == "DupVendor"
    assert [u for u, _ in deadline_calls] == [first_url, second_url]
    assert deadline_calls[0][1] == pytest.approx(8.0)
    assert deadline_calls[1][1] == pytest.approx(3.0)
    assert (now[0] - 100.0) <= borrowed.DISCOVERY_BUDGET_SECONDS
    assert any(
        ev == "connector_borrowed_sign_in_discovery_budget_exhausted"
        and kw.get("url") == third_url
        for ev, kw in warnings
    )


def test_upstream_discover_clamps_fetch_timeout_to_remaining_deadline(monkeypatch):
    from agentcc.services import mcp_safe_fetch

    now = [200.0]
    monkeypatch.setattr(connect.time, "monotonic", lambda: now[0])
    seen_timeouts: list[float] = []

    def fake_fetch(url: str, *, max_bytes=None, timeout=None, **_kw):
        seen_timeouts.append(timeout)
        now[0] += 1.5
        return _response(
            200,
            {
                "resource": "https://mcp.example/mcp",
                "authorization_servers": ["https://auth.example"],
            },
        )

    monkeypatch.setattr(mcp_safe_fetch, "fetch", fake_fetch)
    with pytest.raises(discovery.ConnectRefused) as exc_info:
        connect.discover("https://mcp.example/mcp", timeout=1.0)
    assert exc_info.value.code == "discovery_failed"
    assert seen_timeouts == [1.0]


def test_discovery_sub_100ms_remaining_never_overruns_deadline(monkeypatch):
    from agentcc.services import mcp_safe_fetch

    now = [500.0]
    monkeypatch.setattr(borrowed.time, "monotonic", lambda: now[0])
    memo = borrowed._DiscoveryMemo(budget_seconds=1.0)
    now[0] = 500.975  # 25ms remaining
    seen_discover_timeouts: list[float | None] = []
    with monkeypatch.context() as memo_patch:
        memo_patch.setattr(
            connect,
            "discover",
            lambda url, *, timeout=None: (seen_discover_timeouts.append(timeout), None)[
                1
            ],
        )
        memo.discover("https://mcp.tight.vendor.example/mcp")
    assert len(seen_discover_timeouts) == 1
    assert seen_discover_timeouts[0] == pytest.approx(0.025)
    assert seen_discover_timeouts[0] < 0.1

    oauth_now = [600.0]
    monkeypatch.setattr(connect.time, "monotonic", lambda: oauth_now[0])
    fetch_timeouts: list[float] = []

    def fake_fetch(url: str, *, max_bytes=None, timeout=None, **_kw):
        fetch_timeouts.append(timeout)
        oauth_now[0] += 0.03
        return _response(
            200,
            {
                "resource": "https://mcp.tight.example/mcp",
                "authorization_servers": ["https://auth.tight.example"],
            },
        )

    monkeypatch.setattr(mcp_safe_fetch, "fetch", fake_fetch)
    with pytest.raises(discovery.ConnectRefused) as exc_info:
        connect.discover("https://mcp.tight.example/mcp", timeout=0.025)
    assert exc_info.value.code == "discovery_failed"
    assert len(fetch_timeouts) == 1
    assert fetch_timeouts[0] == pytest.approx(0.025)
    assert fetch_timeouts[0] < 0.1

    fetch_timeouts.clear()
    with pytest.raises(discovery.ConnectRefused) as zero_exc:
        connect.discover("https://mcp.tight.example/mcp", timeout=0.0)
    assert zero_exc.value.code == "discovery_failed"
    assert fetch_timeouts == []


def test_discovery_memo_logs_warning_on_connect_refused(monkeypatch):
    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        borrowed.logger,
        "warning",
        lambda event, **kw: warnings.append((event, kw)),
    )
    monkeypatch.setattr(
        connect,
        "discover",
        lambda _url, *, timeout=None: (_ for _ in ()).throw(
            discovery.ConnectRefused(
                "discovery_failed",
                "OAuth metadata discovery exceeded time budget",
                502,
            )
        ),
    )
    memo = borrowed._DiscoveryMemo(budget_seconds=1.0)
    url = "https://mcp.slow.vendor.example/mcp"
    assert memo.discover(url) is None
    assert any(
        ev == "connector_borrowed_sign_in_discovery_refused"
        and kw.get("url") == url
        and kw.get("error_code") == "discovery_failed"
        and kw.get("status") == 502
        for ev, kw in warnings
    )
