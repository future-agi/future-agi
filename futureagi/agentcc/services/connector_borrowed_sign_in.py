"""Whether an MCP server signs people in at the vendor of a catalogue app that it
is not.

A server names its authorization server itself. With an OAuth app of the
organization's own, an Owner or Admin has said which vendor that is. Without one
the sign-in would use Future AGI's own client there, the one that the vendor's app
in the catalogue uses, and the server would get what that app gets. So such a
server needs the organization's own OAuth app.
"""

from collections.abc import Iterator, Mapping
from urllib.parse import urlsplit

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services.connector_oauth_discovery import ConnectRefused


def _host(url: object) -> str:
    try:
        return (urlsplit(url).hostname or "").lower() if isinstance(url, str) else ""
    except ValueError:
        return ""


def _under(host: str, domains: list[str]) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _domains(app: Mapping) -> list[str]:
    vendor = app.get("vendor")
    named = vendor.get("domains") if isinstance(vendor, Mapping) else None
    return [
        domain.lower()
        for domain in (named if isinstance(named, list | tuple) else [])
        if isinstance(domain, str) and domain
    ]


def _sign_ins(bundle, app_id: str) -> Iterator[tuple[str, str]]:
    """The server address and the declared sign-in page ("" for none) of each of
    the app's providers whose vendor gets to know Future AGI by itself."""
    for record in bundle.providers_by_app.get(app_id, ()):
        auth, transport = record.get("auth"), record.get("transport")
        if not isinstance(auth, Mapping) or not isinstance(transport, Mapping):
            continue
        if auth.get("kind") != "mcp_oauth" and not catalog.oauth2_by_discovery(record):
            continue
        spec = auth.get("oauth2")
        page = spec.get("authorizeUrl") if isinstance(spec, Mapping) else ""
        url = transport.get("url")
        yield url if isinstance(url, str) else "", page if isinstance(page, str) else ""


def lender(server_url: str, found) -> str | None:
    """The name of the catalogue app whose sign-in the server at ``server_url``
    uses, although it is not on that vendor's domains; else None. A vendor's
    domains can hold the sign-ins of its customers too, so the app's own
    authorization server decides. It is asked for only then, and one that cannot
    be read counts as the same."""
    from agentcc.services import mcp_upstream_oauth as connect

    issuer, server = _host(found.issuer), _host(server_url)
    try:
        bundle = catalog.load_bundle()
    except catalog.ConnectorCatalogError:
        return None
    for app_id, app in bundle.apps.items():
        domains = _domains(app)
        if not _under(issuer, domains) or _under(server, domains):
            continue
        for url, page in _sign_ins(bundle, app_id):
            name = str(app.get("name") or app_id)
            if page and page == found.authorization_endpoint:
                return name
            if not url or "{" in url:
                return name
            try:
                own = connect.discover(url).issuer
            except ConnectRefused:
                return name
            if own.rstrip("/") == found.issuer.rstrip("/"):
                return name
    return None


def refuse(server_url: str, found) -> None:
    """Raise ``ConnectRefused`` for a server with a ``lender``."""
    name = lender(server_url, found)
    if name is not None:
        raise ConnectRefused(
            "another_vendors_sign_in",
            f"This server sends people to {_host(found.issuer)} to sign in, which "
            f"belongs to {name}, and it is not {name}'s own server. An admin can set "
            "up your organization's own OAuth app for it.",
            409,
        )
