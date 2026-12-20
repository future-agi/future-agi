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
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings

PREREGISTERED_PLATFORM_APPS = frozenset(
    {
        "asana",
        "box",
        "canva",
        "capsule-crm",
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
        "xero",
        "zendesk",
        "zoom",
        "gmail",
        "google-calendar",
        "google-docs",
        "google-drive",
        "google-sheets",
        "google-slides",
    }
)

K2_PILOT_APPS = frozenset(
    {
        "gmail",
        "google-calendar",
        "google-docs",
        "google-drive",
        "google-sheets",
        "google-slides",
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


def _load_file_clients(path_str: str) -> dict[str, PlatformOAuthClient]:
    if not path_str:
        return {}
    path = Path(path_str)
    if not path.is_file():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in {".yaml", ".yml"}:
            parsed = yaml.safe_load(raw_text)
        else:
            parsed = json.loads(raw_text)
    except (OSError, ValueError, yaml.YAMLError):
        return {}

    if not isinstance(parsed, Mapping):
        return {}
    entries = (
        parsed.get("clients") if isinstance(parsed.get("clients"), Mapping) else parsed
    )
    if not isinstance(entries, Mapping):
        return {}

    clients: dict[str, PlatformOAuthClient] = {}
    for raw_group, cfg in entries.items():
        if not isinstance(cfg, Mapping):
            continue
        group = normalize_client_group(str(raw_group))
        if not group:
            continue
        client_id = str(cfg.get("client_id") or cfg.get("clientId") or "").strip()
        client_secret = str(
            cfg.get("client_secret") or cfg.get("clientSecret") or ""
        ).strip()
        is_public = bool(cfg.get("public") is True)
        redirect_uri = str(
            cfg.get("redirect_uri") or cfg.get("redirectUri") or ""
        ).strip()
        raw_scopes = cfg.get("scopes")
        scopes = (
            tuple(str(s).strip() for s in raw_scopes if str(s).strip())
            if isinstance(raw_scopes, (list, tuple))
            else ()
        )
        client = PlatformOAuthClient(
            group=group,
            client_id=client_id,
            client_secret=client_secret,
            source="file",
            public=is_public,
            redirect_uri=redirect_uri,
            scopes=scopes,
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
        if not group:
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


def get_platform_client(
    group: str | None,
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> PlatformOAuthClient | None:
    """Return the installed platform OAuth client for ``group``, if any."""
    norm = normalize_client_group(group)
    if not norm:
        return None
    registry = clients if clients is not None else load_platform_clients()
    client = registry.get(norm)
    return client if (client is not None and client.is_complete) else None


def platform_client_installed(
    group: str | None,
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> bool:
    """Return True if a complete platform OAuth client is installed for ``group``."""
    return get_platform_client(group, clients=clients) is not None


def installed_client_groups_fingerprint() -> tuple[str, ...]:
    """Return a sorted, secret-free tuple of installed client group names."""
    return tuple(sorted(load_platform_clients().keys()))


def missing_preregistered_clients(
    *,
    clients: Mapping[str, PlatformOAuthClient] | None = None,
) -> list[str]:
    """Return preregistered platform apps that do not have an installed client."""
    registry = clients if clients is not None else load_platform_clients()
    missing: list[str] = []
    for app in sorted(PREREGISTERED_PLATFORM_APPS):
        if app in K2_PILOT_APPS:
            has_client = (
                platform_client_installed(app, clients=registry)
                or platform_client_installed("google", clients=registry)
                or platform_client_installed("google-workspace-mcp", clients=registry)
            )
        else:
            has_client = platform_client_installed(app, clients=registry)
        if not has_client:
            missing.append(app)
    return missing
