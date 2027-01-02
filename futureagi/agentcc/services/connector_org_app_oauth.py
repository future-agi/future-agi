"""Declared OAuth sign-in for vendor MCP connectors that take only a client
registered in advance: the organization's own app, else Future AGI's installed
platform client."""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

import structlog

from accounts.models import Organization
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_k2
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import connector_oauth_discovery as discovery
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_shared_oauth as shared_account
from agentcc.services import microsoft_connect_gate as microsoft

logger = structlog.get_logger(__name__)

PER_USER = "per_user"
ORG_CLIENT_REQUIRED = clients.OrgClientRequired.code


def is_org_app_server(entry: object) -> bool:
    """Return True when entry is a server people sign in to, each with their own
    account or all with the organization's one, whose catalog provider takes only
    a client registered in advance."""
    if not isinstance(entry, Mapping):
        return False
    credential = entry.get("credential")
    if not isinstance(credential, Mapping):
        return False
    shared = shared_account.is_shared_oauth(entry)
    if credential.get("mode") != PER_USER and not shared:
        return False
    record = catalog.provider_record(entry)
    if record is None or not catalog.oauth2_by_org_app(record):
        return False
    modes = record.get("accountModes")
    return not shared or (isinstance(modes, list) and "agent" in modes)


def signed_in_as_declared(
    entry: object, issuer: str | None, client_id: str, *, org_only: bool
) -> bool:
    """Whether a grant came from the sign-in that entry's record declares, so
    that the endpoints declared there are this grant's. Always for
    the organization's own app (``org_only``). Otherwise, for the platform's
    client, only when ``issuer`` is where the record signs in and did not
    register ``client_id`` itself: any other grant keeps its issuer's metadata."""
    if not is_org_app_server(entry):
        return False
    return org_only or (
        connect_clients.signs_in_at(entry, issuer)  # type: ignore[arg-type]
        and not connect_clients.registered_by(issuer, client_id)
    )


def declared(entry: object) -> connector_k2.Pilot | None:
    """Return the declared Pilot sign-in spec for an org-app OAuth server, else None."""
    if not isinstance(entry, Mapping):
        return None
    try:
        return _declared(entry)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.warning(
            "connector_org_app_record_unreadable",
            error_type=type(exc).__name__,
        )
        return None


def _declared(entry: Mapping[str, object]) -> connector_k2.Pilot | None:
    if not is_org_app_server(entry):
        return None
    record = catalog.provider_record(entry)
    if record is None:
        return None
    auth = record.get("auth")
    if not isinstance(auth, Mapping):
        return None
    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return None
    raw_vars = oauth2.get("urlVariables")
    values = connector_k2.extract_variables(
        entry, raw_vars if isinstance(raw_vars, Mapping) else {}
    )
    if values is None:
        return None
    authorize = connector_k2.render_endpoint(oauth2.get("authorizeUrl"), values)
    token = connector_k2.render_endpoint(oauth2.get("tokenUrl"), values)
    revocation = oauth2.get("revocation")
    revoke = ""
    if isinstance(revocation, Mapping):
        rendered_revoke = connector_k2.render_endpoint(revocation.get("url"), values)
        if rendered_revoke is None:
            return None
        revoke = rendered_revoke
    if not (
        connector_k2.is_reachable_endpoint(authorize)
        and connector_k2.is_reachable_endpoint(token)
    ):
        return None
    if revoke and not connector_k2.is_reachable_endpoint(revoke):
        return None
    raw_params = oauth2.get("extraAuthorizeParams")
    params = connector_k2.authorize_params(
        raw_params if isinstance(raw_params, Mapping) else {}
    )
    raw_scopes = oauth2.get("scopes")
    scopes = raw_scopes if isinstance(raw_scopes, list) else []
    if params is None or not all(isinstance(s, str) and s for s in scopes):
        return None
    assert authorize is not None and token is not None
    app_id = str(record.get("app") or "")
    if not app_id or clients.is_excluded_oauth_name(app_id):
        return None
    group_raw = oauth2.get("clientGroup")
    client_group = group_raw if isinstance(group_raw, str) and group_raw else app_id
    pkce = bool(oauth2.get("pkce", True))
    parts = urlsplit(authorize)
    return connector_k2.Pilot(
        app_id=app_id,
        client_group=client_group,
        issuer=f"{parts.scheme}://{parts.netloc}",
        authorize_url=authorize,
        token_url=token,
        revocation_url=revoke,
        scopes=tuple(str(s) for s in scopes),
        authorize_params=params,
        pkce=pkce,
    )


def required_message(app_id: str) -> str:
    """Return an explanation that the organization must register its own OAuth app."""
    try:
        app = catalog.load_bundle().apps.get(app_id)
    except catalog.ConnectorCatalogError:
        app = None
    name = (
        str(app.get("name")) if isinstance(app, Mapping) and app.get("name") else app_id
    )
    return (
        f"{name} signs in only through your organization's own {name} OAuth "
        "app; an Owner or Admin registers it with Configure OAuth under "
        "Integrations first"
    )


def _declared_endpoints(entry: Mapping[str, object]) -> tuple[str, str | None]:
    """The record's token and revocation URLs as the catalog writes them, URL
    variables unfilled: ``clients.resolve`` withholds the platform's client from
    a host that a variable sets, which a filled-in URL would hide."""
    record = catalog.provider_record(entry) or {}
    auth = record.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    spec = oauth2 if isinstance(oauth2, Mapping) else {}
    revocation = spec.get("revocation")
    revoke = revocation.get("url") if isinstance(revocation, Mapping) else None
    return str(spec.get("tokenUrl") or ""), str(revoke) if revoke else None


def resolve_org_app_sign_in(
    org: Organization, server_id: str, entry: Mapping[str, object]
) -> tuple[discovery.Discovery, clients.ClientRef] | None:
    """Resolve (Discovery, ClientRef) for an org-app OAuth server, failing closed.
    The organization's own client wins over the platform's."""
    spec = declared(entry)
    if spec is None:
        if is_org_app_server(entry):
            raise discovery.ConnectRefused(
                "sign_in_not_served", "catalogue sign-in is not served", 409
            )
        return None
    token_url, revocation_url = _declared_endpoints(entry)
    try:
        chosen = clients.resolve(
            org,
            spec.app_id,
            spec.client_group,
            token_url=token_url,
            revocation_url=revocation_url,
            server_id=server_id,
            platform=microsoft.platform_allowed(
                entry, app_id=spec.app_id, client_group=spec.client_group
            ),
        )
    except clients.OrgClientUnreadable as exc:
        raise discovery.ConnectRefused(
            exc.code,
            "the organization's OAuth app for this server cannot be read; an "
            "Owner or Admin replaces it",
            409,
        ) from None
    except clients.ConnectorOAuthClientError as exc:
        raise discovery.ConnectRefused(exc.code, str(exc), 409) from None
    if chosen is None:
        raise discovery.ConnectRefused(
            ORG_CLIENT_REQUIRED, required_message(spec.app_id), 409
        )
    found = discovery.Discovery(
        issuer=spec.issuer,
        authorization_endpoint=spec.authorize_url,
        token_endpoint=spec.token_url,
        registration_endpoint="",
        revocation_endpoint=spec.revocation_url,
        cimd_supported=False,
        iss_required=False,
        resource="",
        scopes=spec.scopes,
        authorize_params=spec.authorize_params,
    )
    return found, chosen
