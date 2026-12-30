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
                return self._secret_provider()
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
    org: Organization, server_id: str, *, issuing_client_id: str | None = None
) -> ClientRef | None:
    from agentcc.services.microsoft_client_identity import deny_if_excluded

    key = org_client_key(server_id=server_id)
    row = (
        AgentccMCPCredential.objects.filter(
            organization=org,
            server_id=key,
            kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
            scope=AgentccMCPCredential.Scope.SHARED,
            user__isnull=True,
            account_label="",
            status=AgentccMCPCredential.Status.ACTIVE,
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
    """Resolve the organization's own OAuth client for ``server_id``, or None."""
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
) -> Client | None:
    """Select the confidential org client for ``server_id``, or None for public."""
    ref = resolve(org, server_id, entry)
    if not microsoft.platform_allowed(entry, server_id=server_id) and (
        ref is None or ref.source != ORG
    ):
        raise OrgClientRequired(microsoft.ORG_CLIENT_MESSAGE)
    if ref is None:
        return None
    auth = auth_method(None, auth_methods)
    if auth is None:
        raise OAuthClientUnavailable(
            "the server's authorization server takes no client secret, so the "
            "organization's own OAuth app cannot sign in to it"
        )
    return Client(ref.client_id, ORG, auth)


def auth_method(declared: str | None, advertised: object) -> str | None:
    """Choose HTTP Basic (RFC 6749 2.3.1 default) or form body for client secret."""
    if declared:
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
) -> tuple[Client, ClientRef | None]:
    """Resolve the client that a token was issued to, by its ``client_id``, for
    the code exchange, a refresh and a revocation. ``issuer`` finds the one its
    authorization server registered for us with a secret; the secret of one
    vendor's client is never sent to another."""
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    restricted = not microsoft.platform_allowed(entry, server_id=server_id)
    microsoft.require_org_client_identity(client_id, entry, server_id=server_id)
    ref = None
    unresolved = False
    catalog_origin_ok = False
    if entry is not None and isinstance(issuer, str):
        from urllib.parse import urlsplit
        from agentcc.services import connector_catalog_oauth
        record = connector_catalog_oauth.provider_record(entry)
        auth = record.get("auth") if isinstance(record, Mapping) else None
        spec = auth.get("oauth2") if isinstance(auth, Mapping) else None
        expected: set[str] = set()
        if isinstance(spec, Mapping):
            for key in ("authorizeUrl", "tokenUrl"):
                value = spec.get(key)
                if isinstance(value, str):
                    parts = urlsplit(value)
                    if parts.scheme and parts.netloc:
                        expected.add(f"{parts.scheme}://{parts.netloc}")
            revocation = spec.get("revocation")
            if isinstance(revocation, Mapping):
                value = revocation.get("url")
                if isinstance(value, str):
                    parts = urlsplit(value)
                    if parts.scheme and parts.netloc:
                        expected.add(f"{parts.scheme}://{parts.netloc}")
        parts = urlsplit(issuer)
        catalog_origin_ok = bool(parts.scheme and parts.netloc and f"{parts.scheme}://{parts.netloc}" in expected)
    if entry is not None:
        try:
            ref = resolve(
                org,
                server_id,
                entry,
                platform=not org_only and catalog_origin_ok,
                issuing_client_id=client_id if restricted else None,
            )
        except ConnectorOAuthClientError as refused:
            unresolved = True
            logger.warning(
                "mcp_connect_client_unresolved", server_id=server_id, code=refused.code
            )
    if restricted and (ref is None or ref.source != ORG or ref.client_id != client_id):
        raise OrgClientRequired(microsoft.ORG_CLIENT_MESSAGE)
    if ref is not None and ref.client_id == client_id:
        auth = auth_method(None, auth_methods) or BASIC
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
