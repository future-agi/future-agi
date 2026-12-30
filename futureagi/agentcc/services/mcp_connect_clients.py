"""OAuth client selection and confidential client auth for upstream MCP connects.

A connect, every refresh of the token it got, and the revocation of that token
reach the vendor's authorization server as one client. When the organization
stores its own ``oauth_client`` credential for the server
(``server:<server_id>`` in ``AgentccMCPCredential``), that confidential client
is selected and authenticates by HTTP Basic (RFC 6749 2.3.1) or form body.
Otherwise, the connect proceeds as a public client via CIMD or DCR.

Secrets are never stored on connect state or token rows: each request resolves
the issuing client again and only sends a secret while the resolved client id
matches the token's recorded issuer client id.
"""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import quote_plus

import structlog

from accounts.models import Organization
from agentcc.models.mcp_credential import URL_MAX_LENGTH, AgentccMCPCredential
from agentcc.services import mcp_safe_fetch
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token
from agentcc.services.mcp_credentials import origin_of

logger = structlog.get_logger(__name__)

ORG = "org"
PLATFORM = "platform"
DCR = "dcr"
CONFIDENTIAL = (ORG, PLATFORM)
PUBLIC = "public"
UNRESOLVED = "unresolved"

BASIC = "client_secret_basic"
POST = "client_secret_post"
NONE = "none"
# How a catalogue record names the two.
_DECLARED_AUTH = {"basic": BASIC, "body": POST}

SERVER_KEY_PREFIX = "server:"
GROUP_KEY_PREFIX = "group:"
CATALOG_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_CLIENT_ID_CHARS = URL_MAX_LENGTH


class ConnectorOAuthClientError(Exception):
    """An OAuth client could not be resolved or used for this connect."""

    code = "connector_oauth_client_error"
    status = 409

    def __init__(
        self, message: str, *, code: str | None = None, status: int | None = None
    ):
        super().__init__(message)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status


class OrgClientUnreadable(ConnectorOAuthClientError):
    code = "oauth_client_unreadable"
    status = 409


class OrgClientRequired(ConnectorOAuthClientError):
    code = "org_oauth_client_required"
    status = 409


class OAuthClientUnavailable(ConnectorOAuthClientError):
    code = "oauth_client_unavailable"
    status = 409


class PlatformClientMisconfigured(ConnectorOAuthClientError):
    code = "platform_oauth_client_misconfigured"
    status = 500


def _value_problem(label: str, value: object, max_chars: int) -> str | None:
    if (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        and len(value) <= max_chars
        and not value.startswith(ENCRYPTED_PREFIX)
    ):
        return None
    return (
        f"{label} must be a non-empty string of at most {max_chars} characters "
        "with no surrounding spaces or control characters"
    )


def org_client_key(
    *, client_group: str | None = None, server_id: str | None = None
) -> str:
    """Return the vault ``server_id`` key for an org-stored OAuth client."""
    if (client_group is None) == (server_id is None):
        raise ConnectorOAuthClientError(
            "provide exactly one of client_group or server_id"
        )
    if server_id is not None:
        return f"{SERVER_KEY_PREFIX}{server_id}"
    assert client_group is not None
    return f"{GROUP_KEY_PREFIX}{client_group}"


@dataclass(frozen=True)
class ClientRef:
    """Handle to a resolved confidential OAuth client; secret is read lazily."""

    client_id: str
    source: str
    _encrypted_secret: str
    _secret_provider: object = field(default=None, repr=False, compare=False)

    def reveal_secret(self) -> str | None:
        if callable(self._secret_provider):
            try:
                secret = self._secret_provider()
                return secret if isinstance(secret, str) else None
            except Exception:  # noqa: BLE001 - fail closed on secret access
                return None
        try:
            value = decrypt_token(self._encrypted_secret)
            return str(value) if value is not None else None
        except Exception:  # noqa: BLE001 - never leak ciphertext or plaintext in frames
            return None


@dataclass(frozen=True)
class Client:
    """The client a request authenticates as (confidential or public)."""

    client_id: str
    kind: str
    auth: str = NONE

    @property
    def confidential(self) -> bool:
        return self.kind in CONFIDENTIAL or self.auth != NONE


def _server_client(
    org: Organization,
    server_id: str,
    *,
    issuing_client_id: str | None = None,
    removed: bool = False,
) -> ClientRef | None:
    """``removed``: the client that went away with its server, and only the one
    named by ``issuing_client_id``."""
    from agentcc.services.microsoft_client_identity import deny_if_excluded

    if removed and not issuing_client_id:
        return None
    status = AgentccMCPCredential.Status
    which = (
        {"status": status.REVOKED, "oauth_client_id": issuing_client_id}
        if removed
        else {"status": status.ACTIVE}
    )

    key = org_client_key(server_id=server_id)
    row = (
        AgentccMCPCredential.objects.filter(
            organization=org,
            server_id=key,
            kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
            scope=AgentccMCPCredential.Scope.SHARED,
            user__isnull=True,
            account_label="",
            **which,
        )
        .order_by("-created_at")
        .first()
    )
    if row is None:
        return None
    client_id = row.oauth_client_id or ""
    deny_if_excluded(client_id, origins=(row.origin, row.oauth_issuer))
    if issuing_client_id is not None and client_id != issuing_client_id:
        return None
    if not client_id or not row.encrypted_secret:
        raise OrgClientUnreadable(
            "the organization's OAuth client for this server is unreadable"
        )
    try:
        plain = decrypt_token(row.encrypted_secret)
    except Exception as exc:  # noqa: BLE001 - fail closed on corrupt ciphertext
        logger.warning(
            "mcp_org_oauth_client_unreadable",
            server_id=server_id,
            error_type=type(exc).__name__,
        )
        raise OrgClientUnreadable(
            "the organization's OAuth client for this server could not be decrypted"
        ) from None
    if not plain:
        raise OrgClientUnreadable(
            "the organization's OAuth client for this server is empty"
        )
    return ClientRef(
        client_id=client_id, source=ORG, _encrypted_secret=row.encrypted_secret
    )


def resolve(
    org: Organization,
    server_id: str,
    entry: Mapping,
    *,
    platform: bool = True,
    issuing_client_id: str | None = None,
) -> ClientRef | None:
    """Resolve the organization's own OAuth client for ``server_id``, else the
    platform's client for its catalogue app (``platform``), or None."""
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    ref = _server_client(org, server_id, issuing_client_id=issuing_client_id)
    if ref is not None or not isinstance(entry, Mapping):
        return ref
    try:
        from agentcc.services import connector_catalog_oauth, connector_oauth_clients

        record = connector_catalog_oauth.provider_record(entry)
        auth = record.get("auth") if isinstance(record, Mapping) else None
        oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
        token_url = oauth2.get("tokenUrl") if isinstance(oauth2, Mapping) else None
        group = oauth2.get("clientGroup") if isinstance(oauth2, Mapping) else None
        app_id = record.get("app") if isinstance(record, Mapping) else None
        if isinstance(token_url, str) and isinstance(app_id, str):
            resolved = connector_oauth_clients.resolve(
                org,
                app_id,
                group if isinstance(group, str) else None,
                token_url=token_url,
                revocation_url=None,
                server_id=server_id,
                platform=platform
                and microsoft.platform_allowed(entry, server_id=server_id),
                issuing_client_id=issuing_client_id,
            )
            if resolved is not None and isinstance(resolved.client_id, str):
                return ClientRef(
                    resolved.client_id,
                    resolved.source,
                    "",
                    resolved.token_exchange_secret,
                )
    except (
        ConnectorOAuthClientError,
        ImportError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        return None
    return None


def preflight_identity(
    org: Organization, server_id: str, entry: Mapping | None
) -> None:
    """Check a stored org OAuth client's identity before remote discovery."""
    from agentcc.services.microsoft_client_identity import deny_if_excluded

    key = org_client_key(server_id=server_id)
    client_id = (
        AgentccMCPCredential.objects.filter(
            organization=org,
            server_id=key,
            kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
            scope=AgentccMCPCredential.Scope.SHARED,
            user__isnull=True,
            account_label="",
            status=AgentccMCPCredential.Status.ACTIVE,
        )
        .values_list("oauth_client_id", flat=True)
        .first()
    )
    if client_id is not None:
        deny_if_excluded(client_id)


def choose(
    org: Organization,
    server_id: str,
    entry: Mapping,
    *,
    cimd: bool,
    dcr: bool,
    auth_methods: object,
    issuer: str | None = None,
) -> Client | None:
    """Select the confidential client for ``server_id``, the organization's own or
    the platform's, or None for public. The platform's is not used at an
    ``issuer`` where the catalogue record does not sign in."""
    ref = resolve(org, server_id, entry)
    if not microsoft.platform_allowed(entry, server_id=server_id) and (
        ref is None or ref.source != ORG
    ):
        raise OrgClientRequired(microsoft.ORG_CLIENT_MESSAGE)
    if ref is None:
        return None
    if ref.source == PLATFORM and issuer is not None and not signs_in_at(entry, issuer):
        return None
    auth = auth_method(declared_auth(entry), auth_methods)
    if auth is None:
        raise OAuthClientUnavailable(
            "the server's authorization server takes no client secret, so the "
            "organization's own OAuth app cannot sign in to it"
        )
    return Client(ref.client_id, ref.source, auth)


def _declared_oauth2(entry: Mapping | None) -> Mapping | None:
    """The OAuth sign-in that a server's catalogue record declares, or None."""
    from agentcc.services import connector_catalog_oauth

    if not isinstance(entry, Mapping):
        return None
    record = connector_catalog_oauth.provider_record(entry)
    auth = record.get("auth") if isinstance(record, Mapping) else None
    spec = auth.get("oauth2") if isinstance(auth, Mapping) else None
    return spec if isinstance(spec, Mapping) else None


def declared_auth(entry: Mapping | None) -> str | None:
    """How a server's catalogue record says a client secret is sent, or None."""
    spec = _declared_oauth2(entry)
    declared = spec.get("clientAuth") if spec is not None else None
    return _DECLARED_AUTH.get(declared) if isinstance(declared, str) else None


def declared_origins(entry: Mapping | None) -> frozenset[str] | None:
    """The origins where a server's catalogue record signs in, with the server's
    own URL variables filled in; None when no record declares an address."""
    from agentcc.services import connector_k2

    spec = _declared_oauth2(entry)
    if spec is None or entry is None:
        return None
    revocation = spec.get("revocation")
    declared = [
        url
        for url in (
            spec.get("authorizeUrl"),
            spec.get("tokenUrl"),
            revocation.get("url") if isinstance(revocation, Mapping) else None,
        )
        if isinstance(url, str) and url
    ]
    if not declared:
        return None
    variables = spec.get("urlVariables")
    values = connector_k2.extract_variables(
        entry, variables if isinstance(variables, Mapping) else {}
    )
    rendered = (connector_k2.render_endpoint(url, values or {}) for url in declared)
    return frozenset(origin for url in rendered if (origin := origin_of(url)))


def signs_in_at(entry: Mapping | None, issuer: str | None) -> bool:
    """Whether ``issuer`` is an origin where the server's record signs in."""
    origin = origin_of(issuer) if issuer else ""
    return bool(origin) and origin in (declared_origins(entry) or frozenset())


def registered_by(issuer: str | None, client_id: str) -> bool:
    """Whether ``client_id`` is one that ``issuer`` registered for us, or the
    address of our client metadata document: a client that never has a secret
    of the organization's or of the platform's."""
    from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient

    if not issuer or not client_id:
        return False
    return (
        client_id.startswith(("https://", "http://"))
        or AgentccMCPUpstreamClient.objects.filter(
            issuer=issuer, client_id=client_id
        ).exists()
    )


def auth_method(declared: str | None, advertised: object) -> str | None:
    """Choose how a client secret is sent: as the catalogue record declares,
    unless the authorization server advertises only others; else HTTP Basic
    (RFC 6749 2.3.1 default) or form body."""
    if declared and (
        advertised is None
        or (isinstance(advertised, list | tuple) and declared in advertised)
    ):
        return declared
    if advertised is None:
        return BASIC
    methods = advertised if isinstance(advertised, list | tuple) else ()
    for method in (BASIC, POST):
        if method in methods:
            return method
    return None


def issuing(
    org: Organization,
    server_id: str,
    entry: Mapping | None,
    client_id: str,
    *,
    auth_methods: object = None,
    org_only: bool = False,
    issuer: str | None = None,
    removed: bool = False,
) -> tuple[Client, ClientRef | None]:
    """Resolve the client that a token was issued to, by its ``client_id``, for
    the code exchange, a refresh and a revocation. ``issuer`` finds the one its
    authorization server registered for us with a secret; the secret of one
    vendor's client is never sent to another. The platform's client is only
    considered when ``issuer`` is where the server's catalogue record signs in:
    without an issuer, or at any other one, it does not resolve. ``removed``,
    for a revocation alone: the server is gone from the configuration, and the
    organization's own client went with it, so the token is taken back as that
    client."""
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    restricted = not microsoft.platform_allowed(entry, server_id=server_id)
    microsoft.require_org_client_identity(client_id, entry, server_id=server_id)
    ref = None
    unresolved = False
    if entry is not None or removed:
        try:
            ref = (
                _server_client(
                    org, server_id, issuing_client_id=client_id, removed=True
                )
                if entry is None
                else resolve(
                    org,
                    server_id,
                    entry,
                    platform=not org_only and signs_in_at(entry, issuer),
                    issuing_client_id=client_id if restricted else None,
                )
            )
        except ConnectorOAuthClientError as refused:
            unresolved = True
            logger.warning(
                "mcp_connect_client_unresolved", server_id=server_id, code=refused.code
            )
    if restricted and (ref is None or ref.source != ORG or ref.client_id != client_id):
        raise OrgClientRequired(microsoft.ORG_CLIENT_MESSAGE)
    if ref is not None and ref.client_id == client_id:
        auth = auth_method(declared_auth(entry), auth_methods) or BASIC
        return Client(client_id, ref.source, auth), ref
    registered = None if org_only else _registered_with_secret(issuer, client_id)
    if registered is not None:
        return registered
    return Client(client_id, UNRESOLVED if unresolved else PUBLIC), None


def _registered_with_secret(
    issuer: str | None, client_id: str
) -> tuple[Client, ClientRef] | None:
    """The client ``issuer`` registered for us as ``client_id``, when it came
    with a secret. None for a public one, and for one replaced since."""
    if not issuer:
        return None
    from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient

    row = AgentccMCPUpstreamClient.objects.filter(
        issuer=issuer, client_id=client_id, encrypted_secret__isnull=False
    ).first()
    if row is None or not row.encrypted_secret:
        return None
    return (
        Client(client_id, DCR, row.client_auth),
        ClientRef(
            client_id=client_id, source=DCR, _encrypted_secret=row.encrypted_secret
        ),
    )


def post(
    url: str, form: dict, client: Client, ref: ClientRef | None, *, max_bytes: int
):
    """POST ``form`` to a token or revocation endpoint with client authentication.

    Returns the ``FetchResponse`` or None if the request failed; never raises so
    frames holding decrypted secrets never escape to error reporters.
    """
    try:
        data = dict(form)
        headers: dict[str, str] | None = None
        data["client_id"] = client.client_id
        if client.confidential:
            if ref is None or ref.client_id != client.client_id:
                return None
            secret = ref.reveal_secret()
            if not secret:
                return None
            if client.auth == BASIC:
                del data["client_id"]
                pair = f"{quote_plus(client.client_id)}:{quote_plus(secret)}"
                encoded = base64.b64encode(pair.encode("utf-8")).decode("ascii")
                headers = {"Authorization": f"Basic {encoded}"}
            elif client.auth == POST:
                data["client_secret"] = secret
            else:
                return None
        return mcp_safe_fetch.fetch(
            url, method="POST", data=data, headers=headers, max_bytes=max_bytes
        )
    except Exception as exc:  # noqa: BLE001 - never leak client secret in tracebacks
        logger.warning("mcp_connect_client_post_failed", error_type=type(exc).__name__)
        return None
