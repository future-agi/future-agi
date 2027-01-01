"""Platform OAuth client readiness helpers for pre-registered connector vendors.

Platform clients are loaded from:
1. A JSON or YAML file pointed to by ``AGENTCC_CONNECTOR_CLIENTS_FILE``.
2. Per-group environment variables ``AGENTCC_CONNECTOR_CLIENT_<GROUP>_ID`` and
   ``AGENTCC_CONNECTOR_CLIENT_<GROUP>_SECRET`` (env vars override file entries).

DCR and CIMD providers do not require a Future AGI platform OAuth client;
preregistered-only providers require either an installed platform client or an
organization-supplied OAuth app.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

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

K2_PILOT_APPS = frozenset(
    {
        "azure-devops",
        "gcp-gcs",
        "gcp-pubsub",
        "gmail",
        "google-admin",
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
        "microsoft-excel",
        "microsoft-onedrive",
        "microsoft-onenote",
        "microsoft-outlook",
        "microsoft-planner",
        "microsoft-sharepoint",
        "microsoft-teams",
        "microsoft-todo",
        "youtube",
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

_ENV_PREFIX = "AGENTCC_CONNECTOR_CLIENT_"
_ENV_ID_RE = re.compile(r"^AGENTCC_CONNECTOR_CLIENT_([A-Z0-9_]+?)_ID$")
_PREREGISTERED_TOKENS = frozenset({"preregistered", "pre_registered", "pre-registered"})
_DYNAMIC_REG_TOKENS = frozenset({"dcr", "cimd"})


@dataclass(frozen=True)
class PlatformOAuthClient:
    """Installed Future AGI platform OAuth client credentials for one group."""

    group: str
    client_id: str
    client_secret: str = field(repr=False)
    source: str = "env"
    public: bool = False
    redirect_uri: str = ""
    scopes: tuple[str, ...] = ()

    @property
    def is_complete(self) -> bool:
        if not self.client_id:
            return False
        return self.public or bool(self.client_secret)


def normalize_client_group(raw: str | None) -> str:
    """Normalize a connector OAuth client group name to lowercase kebab-case."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def env_group_key(group: str) -> str:
    """Convert a normalized client group slug to its env var segment."""
    return normalize_client_group(group).upper().replace("-", "_")


def oauth2_registration_modes(provider: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return normalized lowercase ``auth.oauth2.registration`` modes."""
    if not isinstance(provider, Mapping):
        return ()
    auth = provider.get("auth")
    if not isinstance(auth, Mapping):
        return ()
    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return ()
    raw = oauth2.get("registration")
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        return (cleaned,) if cleaned else ()
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        for item in raw:
            val = str(item or "").strip().lower()
            if val and val not in out:
                out.append(val)
        return tuple(out)
    return ()


def requires_preregistered_client(provider: Mapping[str, Any] | None) -> bool:
    """Return True when a provider only supports preregistered OAuth clients.

    Providers advertising ``dcr`` or ``cimd`` alongside ``preregistered`` can
    register dynamically and do not require an installed platform client.
    """
    modes = set(oauth2_registration_modes(provider))
    if not modes:
        return False
    if modes & _DYNAMIC_REG_TOKENS:
        return False
    return bool(modes & _PREREGISTERED_TOKENS)


def provider_client_group(
    provider: Mapping[str, Any] | None,
    app_id: str = "",
) -> str:
    """Resolve the OAuth client group for ``provider``."""
    if isinstance(provider, Mapping):
        auth = provider.get("auth")
        if isinstance(auth, Mapping):
            oauth2 = auth.get("oauth2")
            if isinstance(oauth2, Mapping):
                for key in ("clientGroup", "client_group"):
                    val = normalize_client_group(oauth2.get(key))
                    if val:
                        return val
            for key in ("clientGroup", "client_group"):
                val = normalize_client_group(auth.get(key))
                if val:
                    return val
        for key in ("clientGroup", "client_group", "app"):
            val = normalize_client_group(provider.get(key))
            if val:
                return val
    return normalize_client_group(app_id)


def _clients_file_path() -> str:
    val = getattr(settings, "AGENTCC_CONNECTOR_CLIENTS_FILE", None)
    if val:
        return str(val).strip()
    return str(os.environ.get("AGENTCC_CONNECTOR_CLIENTS_FILE", "") or "").strip()


_ALLOWED_FLAT_CLIENT_KEYS = frozenset({"client_id", "client_secret"})


def _load_file_clients(path_str: str) -> dict[str, PlatformOAuthClient]:
    if not path_str:
        return {}
    from agentcc.services.connector_oauth_clients import read_private_clients_file

    raw_text, problem = read_private_clients_file(path_str)
    if problem is not None or raw_text is None:
        return {}
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return {}

    if not isinstance(parsed, Mapping):
        return {}

    # Require strict flat JSON: { "<group>": { "client_id": "...", "client_secret": "..." } }
    # Reject any wrapper (such as {"clients": ...}) or extra keys.
    for cfg in parsed.values():
        if not isinstance(cfg, Mapping):
            return {}
        if set(cfg.keys()) - _ALLOWED_FLAT_CLIENT_KEYS:
            return {}

    clients: dict[str, PlatformOAuthClient] = {}
    for raw_group, cfg in parsed.items():
        group = normalize_client_group(str(raw_group))
        if not group or _is_excluded_group(group):
            continue
        raw_id = cfg.get("client_id")
        raw_secret = cfg.get("client_secret")
        if not isinstance(raw_id, str) or not isinstance(raw_secret, str):
            continue
        client_id = raw_id.strip()
        client_secret = raw_secret.strip()
        client = PlatformOAuthClient(
            group=group,
            client_id=client_id,
            client_secret=client_secret,
            source="file",
        )
        if client.is_complete:
            clients[group] = client
    return clients


def _load_env_clients() -> dict[str, PlatformOAuthClient]:
    clients: dict[str, PlatformOAuthClient] = {}
    for key, raw_id in os.environ.items():
        match = _ENV_ID_RE.match(key)
        if not match:
            continue
        env_group = match.group(1)
        group = normalize_client_group(env_group)
        if not group or _is_excluded_group(group):
            continue
        client_id = str(raw_id or "").strip()
        secret_key = f"{_ENV_PREFIX}{env_group}_SECRET"
        client_secret = str(os.environ.get(secret_key, "") or "").strip()
        client = PlatformOAuthClient(
            group=group,
            client_id=client_id,
            client_secret=client_secret,
            source="env",
        )
        if client.is_complete:
            clients[group] = client
    return clients


def load_platform_clients() -> dict[str, PlatformOAuthClient]:
    """Load all installed platform OAuth clients from file and environment."""
    clients = _load_file_clients(_clients_file_path())
    clients.update(_load_env_clients())
    return clients


def _is_excluded_group(group: str | None) -> bool:
    from agentcc.services.connector_oauth_clients import is_excluded_oauth_name

    return is_excluded_oauth_name(group)


def get_platform_client(
    group: str | None,
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> PlatformOAuthClient | None:
    """Return the installed platform OAuth client for ``group``, if any."""
    norm = normalize_client_group(group)
    if not norm or _is_excluded_group(norm):
        return None
    registry = clients if clients is not None else load_platform_clients()
    client = registry.get(norm)
    return client if (client is not None and client.is_complete) else None


def candidate_client_groups(
    provider: Mapping[str, Any] | None,
    app_id: str = "",
) -> tuple[str, ...]:
    """Return ordered, non-excluded OAuth client groups that may serve ``provider``."""
    norm_app = normalize_client_group(
        app_id
        or (str(provider.get("app") or "") if isinstance(provider, Mapping) else "")
    )
    if norm_app and _is_excluded_group(norm_app):
        return ()
    ordered: list[str] = []
    primary = provider_client_group(provider, app_id=norm_app)
    if primary and not _is_excluded_group(primary):
        ordered.append(primary)
    if norm_app in GOOGLE_WORKSPACE_APPS:
        for alias in ("google", "google-workspace-mcp"):
            if alias not in ordered:
                ordered.append(alias)
    if norm_app in MICROSOFT_365_APPS and "microsoft" not in ordered:
        ordered.append("microsoft")
    if norm_app and norm_app not in ordered and not _is_excluded_group(norm_app):
        ordered.append(norm_app)
    return tuple(ordered)


def provider_platform_client_installed(
    provider: Mapping[str, Any] | None,
    app_id: str = "",
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
    checker=None,
) -> bool:
    """Return True when any installed, allowed platform client serves ``provider``.

    Works for any configured client group in ``AGENTCC_CONNECTOR_CLIENTS_FILE``
    or ``AGENTCC_CONNECTOR_CLIENT_<GROUP>_ID/SECRET`` while keeping excluded
    providers (Anthropic/Claude) and Microsoft platform holds enforced.
    """
    groups = candidate_client_groups(provider, app_id=app_id)
    if not groups:
        return False
    norm_app = normalize_client_group(
        app_id
        or (str(provider.get("app") or "") if isinstance(provider, Mapping) else "")
    )
    from agentcc.services import connector_oauth_clients as oauth_clients
    from agentcc.services import microsoft_connect_gate as microsoft

    ms_provider = provider if isinstance(provider, Mapping) else None
    if microsoft.blocked(
        ms_provider,
        app_id=norm_app or None,
        client_group=groups[0],
    ) or not microsoft.platform_allowed(
        ms_provider,
        app_id=norm_app or None,
        client_group=groups[0],
    ):
        return False

    if isinstance(provider, Mapping):
        auth = provider.get("auth")
        oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
        if isinstance(oauth2, Mapping):
            token_url = oauth2.get("tokenUrl")
            rev = oauth2.get("revocation")
            rev_url = str(rev.get("url") or "") if isinstance(rev, Mapping) else None
            if (
                isinstance(token_url, str)
                and token_url
                and oauth_clients._endpoint_set_by_variable(token_url, rev_url)
                is not None
            ):
                return False

    if checker is not None:
        return any(bool(checker(g)) for g in groups)
    registry = clients if clients is not None else load_platform_clients()
    return any(platform_client_installed(g, clients=registry) for g in groups)


def platform_client_installed(
    group: str | None,
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> bool:
    """Return True if a complete platform OAuth client is installed for ``group``."""
    return get_platform_client(group, clients=clients) is not None


def installed_client_groups_fingerprint(
    *, clients: Mapping[str, PlatformOAuthClient] | None = None
) -> tuple[str, ...]:
    """Return a sorted, secret-free tuple of installed client group names."""
    registry = clients if clients is not None else load_platform_clients()
    return tuple(sorted(registry.keys()))


def missing_preregistered_clients(
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> list[str]:
    """Return preregistered platform apps that do not have an installed client."""
    registry = clients if clients is not None else load_platform_clients()
    missing: list[str] = []
    for app in sorted(PREREGISTERED_PLATFORM_APPS):
        if app in GOOGLE_WORKSPACE_APPS:
            has_client = (
                platform_client_installed(app, clients=registry)
                or platform_client_installed("google", clients=registry)
                or platform_client_installed("google-workspace-mcp", clients=registry)
            )
        elif app in MICROSOFT_365_APPS:
            has_client = platform_client_installed(
                app, clients=registry
            ) or platform_client_installed("microsoft", clients=registry)
        else:
            has_client = platform_client_installed(app, clients=registry)
        if not has_client:
            missing.append(app)
    return missing
