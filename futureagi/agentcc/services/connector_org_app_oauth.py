"""Declared per-user OAuth sign-in for vendor MCP connectors using an org's own app."""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

import structlog

from accounts.models import Organization
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_k2
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import connector_oauth_discovery as discovery

logger = structlog.get_logger(__name__)

PER_USER = "per_user"
ORG_CLIENT_REQUIRED = clients.OrgClientRequired.code


def is_org_app_server(entry: object) -> bool:
    """Return True when entry is a per-user server whose catalog provider uses org OAuth."""
    if not isinstance(entry, Mapping):
        return False
    credential = entry.get("credential")
    if not isinstance(credential, Mapping) or credential.get("mode") != PER_USER:
        return False
    return catalog.oauth2_by_org_app(catalog.provider_record(entry))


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


def resolve_org_app_sign_in(
    org: Organization, server_id: str, entry: Mapping[str, object]
) -> tuple[discovery.Discovery, clients.ClientRef] | None:
    """Resolve (Discovery, ClientRef) for an org-app OAuth server, failing closed."""
    spec = declared(entry)
    if spec is None:
        if is_org_app_server(entry):
            raise discovery.ConnectRefused(
                "sign_in_not_served", "catalogue sign-in is not served", 409
            )
        return None
    try:
        chosen = clients.resolve(
            org,
            spec.app_id,
            spec.client_group,
            token_url=spec.token_url,
            revocation_url=spec.revocation_url or None,
            server_id=server_id,
            platform=False,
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
