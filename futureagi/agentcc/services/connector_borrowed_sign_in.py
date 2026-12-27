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


def _address(url: str) -> tuple[str, str]:
    """The host, with its port, and the path of an https ``url``; two empty strings
    for any other, and for one whose host each customer fills in."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "", ""
    if parts.scheme != "https" or "{" in parts.netloc:
        return "", ""
    return parts.netloc.lower().removesuffix(":443"), parts.path.rstrip("/")


def _same_sign_in(url: str, page: str, found) -> bool | None:
    """Whether the catalogue's server at ``url`` signs people in where ``found``
    does; None when that cannot be told."""
    from agentcc.services import mcp_upstream_oauth as connect

    if page and page == found.authorization_endpoint:
        return True
    if not url or "{" in url:
        return None
    try:
        own = connect.discover(url).issuer
    except ConnectRefused:
        return None
    return bool(own.rstrip("/") == found.issuer.rstrip("/"))


def _is_the_vendors(server_url: str, found, bundle) -> bool:
    """Whether the server is one of the catalogue's own, added by its address: at
    the very address of an app's server, or on its host and with its sign-in. A
    vendor may be on hosts that its listed domains leave out, and sign people in
    at another vendor's. The host alone says nothing: customers can have servers
    there too."""
    host, path = _address(server_url)
    if not host:
        return False
    beside = []
    for record in bundle.providers.values():
        transport, auth = record.get("transport"), record.get("auth")
        url = transport.get("url") if isinstance(transport, Mapping) else None
        if record.get("kind") != "vendor_mcp" or not isinstance(url, str):
            continue
        at, below = _address(url)
        if at != host:
            continue
        if below == path:
            return True
        spec = auth.get("oauth2") if isinstance(auth, Mapping) else None
        page = spec.get("authorizeUrl") if isinstance(spec, Mapping) else None
        beside.append((url, page if isinstance(page, str) else ""))
    return any(_same_sign_in(url, page, found) is True for url, page in set(beside))


def lender(server_url: str, found) -> str | None:
    """The name of the catalogue app whose sign-in the server at ``server_url``
    uses, although it is neither on that vendor's domains nor a server of the
    catalogue itself; else None. A vendor's domains can hold the sign-ins of its
    customers too, so the app's own authorization server decides. It is asked for
    only then, and one that cannot be read counts as the same."""
    issuer, server = _host(found.issuer), _host(server_url)
    try:
        bundle = catalog.load_bundle()
    except catalog.ConnectorCatalogError:
        return None
    for app_id, app in bundle.apps.items():
        domains, sign_ins = _domains(app), list(_sign_ins(bundle, app_id))
        if _under(server, domains):
            continue
        # A vendor's own server or page may be on a host that it does not list.
        hosts = {_host(url) for sign_in in sign_ins for url in sign_in} - {""}
        if not _under(issuer, domains) and issuer not in hosts:
            continue
        for url, page in sign_ins:
            if _same_sign_in(url, page, found) is False:
                continue
            if _is_the_vendors(server_url, found, bundle):
                return None
            return str(app.get("name") or app_id)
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
