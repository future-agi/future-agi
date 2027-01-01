"""OAuth client resolution for catalog connectors.

Precedence is fixed: an organization's own active OAuth client in the
encrypted vault (server-scoped first, then client-group-scoped) wins over any
platform client configured via environment or private JSON file.

Secrets stay sealed inside _Sealed and are only unwrapped at token
exchange via ClientRef.token_exchange_secret(). Anthropic/Claude OAuth
providers are explicitly excluded.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

import structlog

from accounts.models import Organization
from agentcc.models.mcp_credential import URL_MAX_LENGTH, AgentccMCPCredential
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token

logger = structlog.get_logger(__name__)

Kind = AgentccMCPCredential.Kind
Scope = AgentccMCPCredential.Scope
Status = AgentccMCPCredential.Status

CATALOG_NAME = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
ENV_PREFIX = "AGENTCC_CONNECTOR_CLIENT_"
CLIENTS_FILE_ENV = "AGENTCC_CONNECTOR_CLIENTS_FILE"

EXCLUDED_OAUTH_PROVIDERS = frozenset({"anthropic", "claude", "claude-ai", "claude_ai"})

PREREGISTERED_PLATFORM_APPS = frozenset(
    {
        "asana",
        "box",
        "canva",
        "capsule-crm",
        "discord",
        "docusign",
        "dropbox",
        "front",
        "github",
        "gong",
        "hubspot",
        "linear",
        "sage-intacct",
        "salesforce",
        "slack",
        "webex",
        "x-twitter",
        "xero",
        "zendesk",
        "zoom",
        "outreach",
        "quickbooks",
        "reddit",
        "salesloft",
        "zoho-crm",
        "zoho-desk",
        "gmail",
        "google-calendar",
        "google-docs",
        "google-drive",
        "google-sheets",
        "google-slides",
        "linkedin",
        "spotify",
        "youtube",
        "gcp-gcs",
        "gcp-pubsub",
        "google-admin",
        "google-analytics",
        "google-bigquery",
        "google-chat",
        "google-contacts",
        "google-forms",
        "google-meet",
        "google-tasks",
        "azure-devops",
        "microsoft-excel",
        "microsoft-onedrive",
        "microsoft-onenote",
        "microsoft-outlook",
        "microsoft-planner",
        "microsoft-sharepoint",
        "microsoft-teams",
        "microsoft-todo",
    }
)

GOOGLE_WORKSPACE_APPS = frozenset(
    {
        "gcp-gcs",
        "gcp-pubsub",
        "gmail",
        "google-admin",
        "google-analytics",
        "google-bigquery",
        "google-calendar",
        "google-chat",
        "google-contacts",
        "google-docs",
        "google-drive",
        "google-forms",
        "google-meet",
        "google-sheets",
        "google-slides",
        "google-tasks",
    }
)

MICROSOFT_365_APPS = frozenset(
    {
        "azure-devops",
        "microsoft-entra",
        "microsoft-entra-id",
        "microsoft-excel",
        "microsoft-onedrive",
        "microsoft-onenote",
        "microsoft-outlook",
        "microsoft-planner",
        "microsoft-sharepoint",
        "microsoft-teams",
        "microsoft-todo",
    }
)

MAX_CLIENTS_FILE_BYTES = 1 << 20
MAX_CLIENT_ID_CHARS = URL_MAX_LENGTH
MAX_SECRET_CHARS = 8192
SERVER_KEY_PREFIX = "server:"
GROUP_KEY_PREFIX = "group:"
_SERVER_KEY_CHARS = int(
    AgentccMCPCredential._meta.get_field("server_id").max_length or 64
)
REGISTRATION_METHODS = frozenset({"preregistered", "cimd", "dcr"})
TEMPLATE_VARIABLE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]{0,31}\}")
_FIELD_LIMITS = {"client_id": MAX_CLIENT_ID_CHARS, "client_secret": MAX_SECRET_CHARS}


class ConnectorOAuthClientError(ValueError):
    """Raised when no valid OAuth client can be resolved."""

    code = "invalid_connector_oauth_client"


class PlatformClientMisconfigured(ConnectorOAuthClientError):
    code = "connector_oauth_client_misconfigured"


class OrgClientUnreadable(ConnectorOAuthClientError):
    code = "connector_oauth_client_unreadable"


class OAuthClientUnavailable(ConnectorOAuthClientError):
    """Raised when no OAuth client method accepted by the server is available."""

    code = "oauth_client_unavailable"


class OrgClientRequired(OAuthClientUnavailable):
    """Raised when only an organization's own OAuth client may be used."""

    code = "connector_oauth_org_client_required"


class _Sealed:
    """Keep an OAuth client secret out of repr, str, copy, and pickle output."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def __repr__(self) -> str:
        return "<redacted>"

    def __str__(self) -> str:
        return "<redacted>"

    def __copy__(self) -> _Sealed:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> _Sealed:
        return self

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("an OAuth client secret is not serialisable")


@dataclass(frozen=True)
class ClientRef:
    """Resolved OAuth client ready for authorization or token exchange."""

    source: str
    origin: str
    client_group: str
    client_id: str
    _secret: _Sealed = field(repr=False, compare=False)
    credential_id: str | None = None

    def token_exchange_secret(self) -> str:
        """Return the unwrapped client secret solely for a token request."""
        return self._secret._value


def is_excluded_oauth_name(value: str | None) -> bool:
    """Return True when value names a disallowed OAuth provider."""
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    return (
        normalized in EXCLUDED_OAUTH_PROVIDERS
        or normalized.startswith("anthropic-")
        or normalized.startswith("claude-")
    )


def ensure_allowed_oauth_name(kind: str, value: str | None) -> None:
    """Reject disallowed OAuth provider names before vault or client lookups."""
    if is_excluded_oauth_name(value):
        raise ConnectorOAuthClientError(f"{kind} is not supported for connector OAuth")


def env_names(client_group: str) -> tuple[str, str]:
    """Return the platform environment variable pair for client_group."""
    _check_name("client_group", client_group)
    stem = ENV_PREFIX + client_group.upper().replace("-", "_")
    return f"{stem}_ID", f"{stem}_SECRET"


def org_client_key(
    *, client_group: str | None = None, server_id: str | None = None
) -> str:
    """Return the vault server_id key for an org-managed OAuth client."""
    if (client_group is None) == (server_id is None):
        raise ConnectorOAuthClientError("name one of client_group and server_id")
    if server_id is not None:
        ensure_allowed_oauth_name("server_id", server_id)
        return _server_key(server_id)
    assert client_group is not None
    _check_name("client_group", client_group)
    ensure_allowed_oauth_name("client_group", client_group)
    return GROUP_KEY_PREFIX + client_group


def resolve(
    org: Organization,
    app_id: str,
    client_group: str | None,
    *,
    token_url: str,
    revocation_url: str | None,
    server_id: str | None = None,
    platform: bool = True,
    platform_file_only: bool = False,
    issuing_client_id: str | None = None,
) -> ClientRef | None:
    """Resolve the org's own OAuth client, else the platform client, else None.

    Enforces saved-organization tenancy, rejects excluded OAuth providers, and
    never sends a platform client secret to an endpoint whose host is set by a
    URL template variable.
    """
    if not isinstance(org, Organization) or org.pk is None or org._state.adding:
        raise ConnectorOAuthClientError("org must be a saved Organization")
    _check_name("app_id", app_id)
    ensure_allowed_oauth_name("app_id", app_id)
    group = app_id if client_group is None else client_group
    _check_name("client_group", group)
    ensure_allowed_oauth_name("client_group", group)
    if server_id is not None:
        ensure_allowed_oauth_name("server_id", server_id)
    _check_endpoints(token_url, revocation_url)
    keys = [] if server_id is None else [_server_key(server_id)]
    keys.append(GROUP_KEY_PREFIX + group)
    ref = _org_client(org, group, keys, issuing_client_id=issuing_client_id)
    if ref is None and platform:
        set_by_variable = _endpoint_set_by_variable(token_url, revocation_url)
        if set_by_variable is None:
            ref = _platform_client(group, file_only=platform_file_only)
            if ref is None and app_id in GOOGLE_WORKSPACE_APPS:
                for fallback_group in ("google", "google-workspace-mcp"):
                    if fallback_group != group:
                        ref = _platform_client(
                            fallback_group, file_only=platform_file_only
                        )
                        if ref is not None:
                            break
            if ref is None and app_id in MICROSOFT_365_APPS and group != "microsoft":
                ref = _platform_client("microsoft", file_only=platform_file_only)
            if ref is None and app_id != group:
                ref = _platform_client(app_id, file_only=platform_file_only)
        else:
            logger.info(
                "connector_oauth_platform_client_withheld",
                client_group=group,
                endpoint=set_by_variable[0],
                variable=set_by_variable[1],
            )
    if (
        ref is not None
        and issuing_client_id is not None
        and ref.client_id != issuing_client_id
    ):
        return None
    return ref


def pick_registration_method(
    client_group: str,
    registration: Iterable[str],
    resolved: ClientRef | None,
    *,
    token_url: str,
    revocation_url: str | None,
) -> str:
    """Select the OAuth client registration method for a connector provider."""
    _check_name("client_group", client_group)
    ensure_allowed_oauth_name("client_group", client_group)
    _check_endpoints(token_url, revocation_url)
    accepted = set(registration)
    if not accepted or not accepted.issubset(REGISTRATION_METHODS):
        raise ConnectorOAuthClientError(
            f"registration must be a non-empty subset of {sorted(REGISTRATION_METHODS)}"
        )
    id_name, secret_name = env_names(client_group)
    set_by_variable = _endpoint_set_by_variable(token_url, revocation_url)
    if resolved is not None:
        if resolved.client_group != client_group:
            raise ConnectorOAuthClientError(
                f"the client resolved for {resolved.client_group!r} cannot serve {client_group!r}"
            )
        if resolved.source == "platform" and set_by_variable is not None:
            raise ConnectorOAuthClientError(
                f"a platform client cannot serve {client_group!r}: "
                f"{_unfixed(set_by_variable)}, so the platform client is never sent there"
            )
        keyed_to_server = resolved.source == "org" and resolved.origin == "server"
        if keyed_to_server or "preregistered" in accepted:
            return resolved.source
        if resolved.source == "org":
            logger.warning(
                "connector_oauth_org_client_passed_over",
                client_group=client_group,
                credential_id=resolved.credential_id,
                registration=sorted(accepted),
            )
    for method in ("cimd", "dcr"):
        if method in accepted:
            return method
    if "preregistered" in accepted and set_by_variable is not None:
        raise OrgClientRequired(
            f"{client_group!r} needs the organization's own OAuth client: its "
            "authorization server accepts only pre-registered clients, and "
            f"{_unfixed(set_by_variable)}, so the platform client is never sent there"
        )
    if "preregistered" in accepted:
        raise OAuthClientUnavailable(
            f"no OAuth client for {client_group!r}: its authorization server needs "
            "a pre-registered client. Add the organization's own OAuth client, or "
            f"set {id_name} and {secret_name} on the server."
        )
    raise OAuthClientUnavailable(
        f"no OAuth client for {client_group!r}: its authorization server accepts "
        "none of a pre-registered client, CIMD or DCR"
    )


def _org_client(
    org: Organization,
    group: str,
    keys: list[str],
    *,
    issuing_client_id: str | None = None,
) -> ClientRef | None:
    rows = {
        row.server_id: row
        for row in AgentccMCPCredential.objects.filter(
            organization=org,
            server_id__in=keys,
            kind=Kind.OAUTH_CLIENT,
            scope=Scope.SHARED,
            user__isnull=True,
            account_label="",
            status=Status.ACTIVE,
        ).defer("encrypted_secret", "encrypted_refresh")
    }
    for key in keys:
        row = rows.get(key)
        if row is None:
            continue
        if issuing_client_id is not None and row.oauth_client_id != issuing_client_id:
            return None
        sealed, error_type = _org_secret(row)
        if sealed is None:
            raise _unreadable(row, error_type)
        origin = "group" if key.startswith(GROUP_KEY_PREFIX) else "server"
        return ClientRef("org", origin, group, row.oauth_client_id, sealed, str(row.pk))
    return None


def _org_secret(row: AgentccMCPCredential) -> tuple[_Sealed | None, str]:
    stored = row.encrypted_secret
    if not row.oauth_client_id or not stored.startswith(ENCRYPTED_PREFIX):
        return None, "NoClientIdOrNotEncrypted"
    try:
        secret = decrypt_token(stored)
    except ValueError as exc:
        return None, type(exc).__name__
    if not isinstance(secret, str) or not secret or secret.startswith(ENCRYPTED_PREFIX):
        return None, "EmptyOrNotDecrypted"
    return _Sealed(secret), ""


def _unreadable(row: AgentccMCPCredential, error_type: str) -> OrgClientUnreadable:
    logger.warning(
        "connector_oauth_client_unreadable",
        org_id=str(row.organization_id),
        credential_id=str(row.pk),
        key=row.server_id,
        error_type=error_type,
    )
    return OrgClientUnreadable(
        f"the organization's OAuth client {row.pk} cannot be read: replace it, "
        "or revoke it to use the platform client"
    )


def _platform_client(group: str, *, file_only: bool = False) -> ClientRef | None:
    if is_excluded_oauth_name(group):
        return None
    id_name, secret_name = env_names(group)
    configured_id = None if file_only else os.environ.get(id_name)
    configured_secret = None if file_only else os.environ.get(secret_name)
    if configured_id is not None or configured_secret is not None:
        return _platform_from_env(
            group, id_name, secret_name, configured_id, configured_secret
        )
    configured_path = os.environ.get(CLIENTS_FILE_ENV)
    if configured_path:
        return _platform_from_file(group, configured_path)
    return None


def _platform_from_env(
    group: str,
    id_name: str,
    secret_name: str,
    raw_id: str | None,
    raw_secret: str | None,
) -> ClientRef:
    if raw_id is None or raw_secret is None:
        raise _misconfigured(group, f"set both {id_name} and {secret_name}")
    id_problem = _value_problem(id_name, raw_id, MAX_CLIENT_ID_CHARS)
    if id_problem is not None:
        raise _misconfigured(group, id_problem)
    secret_problem = _value_problem(secret_name, raw_secret, MAX_SECRET_CHARS)
    if secret_problem is not None:
        raise _misconfigured(group, secret_problem)
    return ClientRef("platform", "env", group, raw_id, _Sealed(raw_secret))


_ALLOWED_CLIENTS_FILE_ENTRY_KEYS = frozenset({"client_id", "client_secret"})


def read_private_clients_file(raw_path: str) -> tuple[str | None, str | None]:
    """Read an operator OAuth clients file securely via an open descriptor.

    Refuses relative paths, symlinks (``O_NOFOLLOW``), non-regular files,
    files not owned by this process's user or root (uid 0 in containers),
    files with group/other permission bits (requires mode ``0600`` or ``0400``),
    and files exceeding ``MAX_CLIENTS_FILE_BYTES``. Returns ``(text, None)`` on
    success or ``(None, reason)`` on refusal without ever leaking file content.
    """
    if not os.path.isabs(raw_path):
        return None, f"{CLIENTS_FILE_ENV} must be an absolute path"
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(raw_path, flags)
    except OSError as exc:
        return None, f"{CLIENTS_FILE_ENV} cannot be read ({type(exc).__name__})"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, f"{CLIENTS_FILE_ENV} must be a regular file"
        if info.st_uid not in (os.geteuid(), 0):
            return (
                None,
                f"{CLIENTS_FILE_ENV} must be owned by the server's user or root",
            )
        if info.st_mode & 0o077:
            return (
                None,
                f"{CLIENTS_FILE_ENV} must not have group or other permissions (use mode 0600)",
            )
        if info.st_size > MAX_CLIENTS_FILE_BYTES:
            return (
                None,
                f"{CLIENTS_FILE_ENV} exceeds {MAX_CLIENTS_FILE_BYTES} bytes",
            )
        handle = os.fdopen(fd, encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    try:
        with handle:
            raw_text = handle.read(MAX_CLIENTS_FILE_BYTES + 1)
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{CLIENTS_FILE_ENV} cannot be decoded ({type(exc).__name__})"
    if len(raw_text.encode("utf-8")) > MAX_CLIENTS_FILE_BYTES:
        return None, f"{CLIENTS_FILE_ENV} exceeds {MAX_CLIENTS_FILE_BYTES} bytes"
    return raw_text, None


def _platform_from_file(group: str, raw_path: str) -> ClientRef | None:
    raw_text, read_problem = read_private_clients_file(raw_path)
    if read_problem is not None or raw_text is None:
        raise _misconfigured(
            group,
            read_problem or f"{CLIENTS_FILE_ENV} cannot be read",
            path=raw_path,
        )
    repeated: list[str] = []
    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=lambda pairs: _load_sealed_object(pairs, repeated),
        )
    except ValueError as exc:
        raise _misconfigured(
            group,
            f"{CLIENTS_FILE_ENV} is not valid JSON ({type(exc).__name__})",
            path=raw_path,
        ) from None
    if repeated:
        raise _misconfigured(group, f"{CLIENTS_FILE_ENV} {repeated[0]}", path=raw_path)
    if not isinstance(parsed, Mapping):
        raise _misconfigured(
            group, f"{CLIENTS_FILE_ENV} must contain a JSON object", path=raw_path
        )
    for raw_key, raw_entry in parsed.items():
        if not isinstance(raw_entry, Mapping):
            raise _misconfigured(
                group,
                f"{CLIENTS_FILE_ENV}[{raw_key!r}] must be an object",
                path=raw_path,
            )
        extra_keys = set(raw_entry.keys()) - _ALLOWED_CLIENTS_FILE_ENTRY_KEYS
        if extra_keys:
            raise _misconfigured(
                group,
                f"{CLIENTS_FILE_ENV} must use a flat <group> -> {{client_id, client_secret}} object",
                path=raw_path,
            )
    entry = parsed.get(group)
    if entry is None:
        return None
    client_id = entry.get("client_id")
    sealed = entry.get("client_secret")
    id_problem = _value_problem("client_id", client_id, MAX_CLIENT_ID_CHARS)
    if id_problem is not None:
        raise _misconfigured(group, id_problem, path=raw_path)
    if not isinstance(sealed, _Sealed):
        raise _misconfigured(
            group,
            f"client_secret must be a non-empty string of at most {MAX_SECRET_CHARS} characters",
            path=raw_path,
        )
    secret_problem = _value_problem("client_secret", sealed._value, MAX_SECRET_CHARS)
    if secret_problem is not None:
        raise _misconfigured(group, secret_problem, path=raw_path)
    assert isinstance(client_id, str)
    return ClientRef("platform", "file", group, client_id, sealed)


def _load_sealed_object(
    pairs: list[tuple[str, object]], repeated: list[str]
) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj and not repeated:
            known = key in _FIELD_LIMITS or CATALOG_NAME.fullmatch(key)
            repeated.append(f"has the key {key!r} twice" if known else "repeats a key")
        if key == "client_secret" and isinstance(value, str):
            value = _Sealed(value)
        obj[key] = value
    return obj


def _value_problem(where: str, value: object, max_chars: int) -> str | None:
    if (
        isinstance(value, str)
        and value
        and value == value.strip()
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        and len(value) <= max_chars
        and not value.startswith(ENCRYPTED_PREFIX)
    ):
        return None
    return (
        f"{where} must be a non-empty string of at most {max_chars} characters, "
        "with no surrounding spaces, control characters or encryption prefix"
    )


def _misconfigured(
    group: str, reason: str, **context: str
) -> PlatformClientMisconfigured:
    logger.warning(
        "connector_oauth_client_misconfigured",
        client_group=group,
        reason=reason,
        **context,
    )
    return PlatformClientMisconfigured(
        f"the platform OAuth client for {group!r} is misconfigured: {reason}"
    )


def _check_name(kind: str, value: object) -> None:
    if not isinstance(value, str) or not CATALOG_NAME.fullmatch(value):
        raise ConnectorOAuthClientError(f"{kind} must match {CATALOG_NAME.pattern}")


def _check_endpoints(token_url: object, revocation_url: object) -> None:
    if not isinstance(token_url, str) or not token_url:
        raise ConnectorOAuthClientError(
            "token_url must be the provider's tokenUrl, as the catalog writes it"
        )
    if revocation_url is not None and (
        not isinstance(revocation_url, str) or not revocation_url
    ):
        raise ConnectorOAuthClientError(
            "revocation_url must be the provider's revocation.url, as the catalog "
            "writes it, or None where it declares none"
        )


def _endpoint_set_by_variable(
    token_url: str, revocation_url: str | None
) -> tuple[str, str | None] | None:
    for endpoint, url in (("tokenUrl", token_url), ("revocation.url", revocation_url)):
        if url is None:
            continue
        cut = min(
            (i for i in (url.find("{"), url.find("}")) if i >= 0), default=len(url)
        )
        scheme, sep, rest = url[:cut].partition("://")
        end = min((i for i in map(rest.find, "/?#") if i >= 0), default=-1)
        if scheme and sep and (end > 0 or (end < 0 and cut == len(url) and rest)):
            continue
        variable = TEMPLATE_VARIABLE.match(url, cut)
        return endpoint, variable.group(0) if variable else None
    return None


def _unfixed(set_by_variable: tuple[str, str | None]) -> str:
    endpoint, variable = set_by_variable
    if variable is None:
        return f"its {endpoint} has no host the catalog fixes"
    return f"its {endpoint} leaves its host to the URL variable {variable}"


def _server_key(server_id: object) -> str:
    max_chars = _SERVER_KEY_CHARS - len(SERVER_KEY_PREFIX)
    if (
        not isinstance(server_id, str)
        or not server_id
        or ":" in server_id
        or len(server_id) > max_chars
    ):
        raise ConnectorOAuthClientError(
            f"server_id must be an MCP server id: no ':', at most {max_chars} characters"
        )
    return SERVER_KEY_PREFIX + server_id
