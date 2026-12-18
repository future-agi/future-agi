"""Modular catalog bundle helpers for connector OAuth configuration.

Provides focused bundle lookup, OAuth provider classification
(oauth2_by_discovery and oauth2_by_org_app), URL template rendering,
and OAuth plan extraction without duplicating the modular catalog views and
filter services already on dev.
"""

from __future__ import annotations

import gzip
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote, urlsplit

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_oauth_clients as oauth_clients

APP_NOT_FOUND = "connector_app_not_found"
PROVIDER_NOT_FOUND = "connector_provider_not_found"
OAUTH_NOT_CONFIGURABLE = "oauth_not_configurable"
MODE_NOT_DECLARED = "connector_mode_not_declared"
URL_VARIABLE_UNKNOWN = "connector_url_variable_unknown"
URL_VARIABLE_MISSING = "connector_url_variable_missing"
URL_VARIABLE_INVALID = "connector_url_variable_invalid"

_CATALOG_REF_RE = re.compile(
    r"^([a-z0-9][a-z0-9-]{0,63})/([a-z0-9][a-z0-9-]{0,63})@([0-9]+\.[0-9]+\.[0-9]+)$"
)
_URL_VARIABLE_VALUE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DNS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_TEMPLATE_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
_BUNDLE_DIR = Path(__file__).resolve().parents[1] / "connector_catalog"


class ConnectorCatalogError(Exception):
    """Base error for connector catalog OAuth operations."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.param = param


class CatalogUnavailable(ConnectorCatalogError):
    pass


class ConnectorNotFound(ConnectorCatalogError):
    pass


class ConnectorInvalid(ConnectorCatalogError):
    pass


class ConnectorConflict(ConnectorCatalogError):
    pass


class ConnectorForbidden(ConnectorCatalogError):
    pass


@dataclass(frozen=True)
class URLVariable:
    """Validated catalog URL template variable specification."""

    name: str
    description: str
    pattern: str
    regex: re.Pattern[str]
    default: str | None = None


@dataclass(frozen=True)
class OAuthPlan:
    """Extracted OAuth configuration plan for a single catalog provider."""

    app_id: str
    app_name: str
    provider_id: str
    catalog_ref: str
    transport: str
    url_template: str
    era: str
    modes: tuple[str, ...]
    tools: tuple[str, ...]
    variables: Mapping[str, URLVariable]
    auth_kind: str
    timeout_ms: int | None
    forward_headers: tuple[str, ...]
    provider_record: Mapping[str, object]


class VirtualServerEntry(TypedDict, total=False):
    """Virtual server payload conforming to ``MCPVirtualServerConfig``."""

    title: str
    description: str
    members: list[str]
    tools: dict[str, list[str]]


@dataclass(frozen=True)
class CatalogBundle:
    """Parsed read-only view of the connector catalog bundle."""

    apps: Mapping[str, Mapping[str, object]]
    providers: Mapping[tuple[str, str], Mapping[str, object]]
    providers_by_app: Mapping[str, tuple[Mapping[str, object], ...]]


def _bundle_file_path() -> Path:
    uncompressed = _BUNDLE_DIR / "catalog.json"
    if uncompressed.is_file():
        return uncompressed
    return _BUNDLE_DIR / "catalog.json.gz"


@lru_cache(maxsize=4)
def _load_bundle_cached(path_str: str, mtime_ns: int) -> CatalogBundle:
    del mtime_ns
    path = Path(path_str)
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                raw = json.load(handle)
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, gzip.BadGzipFile) as exc:
        raise CatalogUnavailable(
            "catalog_unavailable",
            "Connector catalog bundle could not be loaded.",
        ) from exc
    if not isinstance(raw, dict):
        raise CatalogUnavailable(
            "catalog_unavailable",
            "Connector catalog bundle has an unexpected format.",
        )
    raw_apps = raw.get("apps")
    raw_providers = raw.get("providers")
    if not isinstance(raw_apps, (dict, list)) or not isinstance(raw_providers, list):
        raise CatalogUnavailable(
            "catalog_unavailable",
            "Connector catalog bundle is missing apps or providers.",
        )
    apps: dict[str, Mapping[str, object]] = {}
    if isinstance(raw_apps, dict):
        for app_id, app_data in raw_apps.items():
            if isinstance(app_id, str) and isinstance(app_data, Mapping):
                apps[app_id] = dict(app_data)
    else:
        for app_data in raw_apps:
            if isinstance(app_data, Mapping) and isinstance(app_data.get("id"), str):
                apps[str(app_data["id"])] = dict(app_data)
    providers: dict[tuple[str, str], Mapping[str, object]] = {}
    by_app: dict[str, list[Mapping[str, object]]] = {}
    for item in raw_providers:
        if not isinstance(item, Mapping):
            continue
        app_id = item.get("app")
        provider_id = item.get("id")
        if not isinstance(app_id, str) or not isinstance(provider_id, str):
            continue
        providers[(app_id, provider_id)] = item
        by_app.setdefault(app_id, []).append(item)
    return CatalogBundle(
        apps=apps,
        providers=providers,
        providers_by_app={k: tuple(v) for k, v in by_app.items()},
    )


def load_bundle() -> CatalogBundle:
    """Load the connector catalog bundle from disk with mtime-aware caching."""
    path = _bundle_file_path()
    try:
        stat = path.stat()
    except OSError as exc:
        raise CatalogUnavailable(
            "catalog_unavailable",
            "Connector catalog bundle is not available.",
        ) from exc
    return _load_bundle_cached(str(path), stat.st_mtime_ns)


def parse_catalog_ref(value: object) -> tuple[str, str, str] | None:
    """Parse <app>/<provider>@<semver> or return None."""
    if not isinstance(value, str):
        return None
    match = _CATALOG_REF_RE.fullmatch(value.strip())
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def catalog_app_id(entry: Mapping[str, object]) -> str | None:
    """Return the catalog app id from a server entry's catalog_ref."""
    ref = parse_catalog_ref(entry.get("catalog_ref"))
    return ref[0] if ref is not None else None


def provider_record(entry: Mapping[str, object]) -> Mapping[str, object] | None:
    """Return the bundle provider record for entry['catalog_ref'] if major version matches."""
    ref = parse_catalog_ref(entry.get("catalog_ref"))
    if ref is None:
        return None
    app_id, provider_id, version = ref
    if oauth_clients.is_excluded_oauth_name(app_id):
        return None
    try:
        record = load_bundle().providers.get((app_id, provider_id))
    except ConnectorCatalogError:
        return None
    if record is None:
        return None
    bundle_version = str(record.get("version", "")).split(".")[0]
    if bundle_version != version.split(".")[0]:
        return None
    return record


def oauth2_by_discovery(record: Mapping[str, object] | None) -> bool:
    """Return True when an oauth2 vendor MCP record supports DCR or CIMD discovery."""
    if not isinstance(record, Mapping) or record.get("kind") != "vendor_mcp":
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return False
    spec = auth.get("oauth2")
    app_id = record.get("app")
    if not isinstance(spec, Mapping) or not isinstance(app_id, str):
        return False
    if oauth_clients.is_excluded_oauth_name(app_id):
        return False
    registration = spec.get("registration")
    group = spec.get("clientGroup")
    if not isinstance(registration, list) or not isinstance(group, str | None):
        return False
    if oauth_clients.is_excluded_oauth_name(group):
        return False
    methods = {method for method in registration if isinstance(method, str)}
    return bool(methods & {"dcr", "cimd"})


def oauth2_by_org_app(record: Mapping[str, object] | None) -> bool:
    """Return True when an oauth2 vendor MCP record uses an org-registered OAuth app."""
    if not isinstance(record, Mapping) or record.get("kind") != "vendor_mcp":
        return False
    transport = record.get("transport")
    auth = record.get("auth")
    if not isinstance(transport, Mapping) or transport.get("kind") != "http":
        return False
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return False
    spec = auth.get("oauth2")
    app_id = record.get("app")
    modes = record.get("accountModes")
    if (
        not isinstance(spec, Mapping)
        or not isinstance(app_id, str)
        or not isinstance(modes, list)
    ):
        return False
    if oauth_clients.is_excluded_oauth_name(app_id):
        return False
    registration = spec.get("registration")
    group = spec.get("clientGroup")
    if not isinstance(registration, list) or not isinstance(group, str | None):
        return False
    if oauth_clients.is_excluded_oauth_name(group):
        return False
    methods = {method for method in registration if isinstance(method, str)}
    revocation = spec.get("revocation")
    revokes = revocation is None or (
        isinstance(revocation, Mapping)
        and revocation.get("method") == "POST"
        and revocation.get("tokenBody") == "form"
        and revocation.get("tokenField", "token") == "token"
        and revocation.get("clientAuth") == spec.get("clientAuth")
    )
    return (
        "preregistered" in methods
        and not (methods & {"dcr", "cimd"})
        and "user" in modes
        and isinstance(spec.get("authorizeUrl"), str)
        and isinstance(spec.get("tokenUrl"), str)
        and spec.get("tokenBody") == "form"
        and spec.get("clientAuth") in ("basic", "body")
        and revokes
    )


def parse_url_variables(
    template: str, raw_variables: Mapping[str, object] | None
) -> dict[str, URLVariable]:
    """Compile URL variable descriptors declared on a catalog provider."""
    declared = raw_variables if isinstance(raw_variables, Mapping) else {}
    referenced = set(_TEMPLATE_VAR_RE.findall(template))
    result: dict[str, URLVariable] = {}
    for name in sorted(referenced | set(declared.keys())):
        raw = declared.get(name)
        if not isinstance(raw, Mapping):
            pattern = _URL_VARIABLE_VALUE.pattern
            result[name] = URLVariable(
                name=name,
                description=name,
                pattern=pattern,
                regex=_URL_VARIABLE_VALUE,
                default=None,
            )
            continue
        raw_pattern = raw.get("pattern")
        pattern_str = (
            raw_pattern
            if isinstance(raw_pattern, str) and raw_pattern
            else _URL_VARIABLE_VALUE.pattern
        )
        try:
            compiled = re.compile(pattern_str)
        except re.error as exc:
            raise ConnectorInvalid(
                URL_VARIABLE_INVALID,
                f"url_variables.{name} has an invalid pattern",
                param=f"url_variables.{name}",
            ) from exc
        default = raw.get("default")
        description = raw.get("description")
        result[name] = URLVariable(
            name=name,
            description=description
            if isinstance(description, str) and description
            else name,
            pattern=pattern_str,
            regex=compiled,
            default=default if isinstance(default, str) else None,
        )
    return result


def render_url(
    template: str,
    variables: Mapping[str, URLVariable],
    supplied: Mapping[str, object],
) -> tuple[str, dict[str, str]]:
    """Render template with validated supplied URL variable values."""
    unknown = sorted(set(supplied) - set(variables))
    if unknown:
        raise ConnectorInvalid(
            URL_VARIABLE_UNKNOWN,
            f"url_variables: {', '.join(unknown)} is not a variable of this provider",
            param=f"url_variables.{unknown[0]}",
        )
    values: dict[str, str] = {}
    for name, variable in variables.items():
        value = supplied.get(name, variable.default)
        if value is None:
            raise ConnectorInvalid(
                URL_VARIABLE_MISSING,
                f"url_variables.{name} is required: {variable.description}",
                param=f"url_variables.{name}",
            )
        if not (
            isinstance(value, str)
            and _URL_VARIABLE_VALUE.fullmatch(value)
            and variable.regex.fullmatch(value)
        ):
            raise ConnectorInvalid(
                URL_VARIABLE_INVALID,
                f"url_variables.{name} must match {variable.pattern}",
                param=f"url_variables.{name}",
            )
        values[name] = value

    scheme, sep, rest = template.partition("://")
    if not sep or scheme not in ("https", "http"):
        raise ConnectorInvalid(
            URL_VARIABLE_INVALID,
            "Provider URL template must use https or http",
        )
    cut = min(
        (idx for idx in (rest.find("/"), rest.find("?")) if idx >= 0),
        default=len(rest),
    )
    host_template = rest[:cut]
    tail_template = rest[cut:]

    def _sub_host(match: re.Match[str]) -> str:
        return values[match.group(1)]

    def _sub_tail(match: re.Match[str]) -> str:
        return quote(values[match.group(1)], safe="")

    rendered_host = _TEMPLATE_VAR_RE.sub(_sub_host, host_template)
    rendered_tail = _TEMPLATE_VAR_RE.sub(_sub_tail, tail_template)
    rendered = f"{scheme}://{rendered_host}{rendered_tail}"
    parsed = urlsplit(rendered)
    hostname = (parsed.hostname or "").lower()
    if not hostname or not _DNS_HOST_RE.fullmatch(hostname):
        raise ConnectorInvalid(
            URL_VARIABLE_INVALID,
            "Rendered connector URL does not contain a valid host name",
        )
    return rendered, values


def _is_oauth_provider(record: Mapping[str, object]) -> bool:
    if record.get("kind") != "vendor_mcp":
        return False
    transport = record.get("transport")
    if not isinstance(transport, Mapping) or transport.get("kind") != "http":
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping):
        return False
    if auth.get("kind") == "mcp_oauth":
        return True
    return oauth2_by_discovery(record) or oauth2_by_org_app(record)


def resolve_oauth_plan(app_id: str, provider_id: str | None = None) -> OAuthPlan:
    """Resolve the OAuth configuration plan for app_id (and optional provider_id)."""
    if oauth_clients.is_excluded_oauth_name(app_id):
        raise ConnectorConflict(
            OAUTH_NOT_CONFIGURABLE,
            "This provider does not support MCP OAuth configuration.",
        )
    bundle = load_bundle()
    app = bundle.apps.get(app_id)
    if app is None:
        raise ConnectorNotFound(APP_NOT_FOUND, "No such catalogue app.")

    chosen: Mapping[str, object] | None = None
    if provider_id is not None:
        chosen = bundle.providers.get((app_id, provider_id))
        if chosen is None:
            raise ConnectorNotFound(PROVIDER_NOT_FOUND, "No such connector provider.")
    else:
        for candidate in bundle.providers_by_app.get(app_id, ()):
            if _is_oauth_provider(candidate):
                chosen = candidate
                break

    if chosen is None or not _is_oauth_provider(chosen):
        raise ConnectorConflict(
            OAUTH_NOT_CONFIGURABLE,
            "This provider does not support MCP OAuth configuration.",
        )

    transport = chosen.get("transport")
    assert isinstance(transport, Mapping)
    url_template = transport.get("url")
    if not isinstance(url_template, str) or not url_template:
        raise ConnectorConflict(
            OAUTH_NOT_CONFIGURABLE,
            "This provider has no HTTP MCP URL configured.",
        )
    raw_modes = chosen.get("accountModes")
    modes = tuple(
        m
        for m in (raw_modes if isinstance(raw_modes, list) else [])
        if isinstance(m, str)
    )
    if not modes:
        modes = ("user",)
    auth = chosen.get("auth")
    assert isinstance(auth, Mapping)
    oauth2_block = auth.get("oauth2") if isinstance(auth.get("oauth2"), Mapping) else {}
    raw_vars = transport.get("urlVariables")
    if not isinstance(raw_vars, Mapping) and isinstance(oauth2_block, Mapping):
        raw_vars = oauth2_block.get("urlVariables")
    variables = parse_url_variables(
        url_template, raw_vars if isinstance(raw_vars, Mapping) else None
    )
    version = str(chosen.get("version", "1.0.0"))
    chosen_id = str(chosen.get("id", "mcp"))
    raw_tools = chosen.get("tools")
    tools: list[str] = []
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if isinstance(item, str) and item:
                tools.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
                tools.append(str(item["name"]))
    timeout_raw = transport.get("timeoutMs")
    timeout_ms = (
        timeout_raw if isinstance(timeout_raw, int) and timeout_raw > 0 else None
    )
    raw_headers = transport.get("forwardHeaders")
    forward_headers = tuple(
        h
        for h in (raw_headers if isinstance(raw_headers, list) else [])
        if isinstance(h, str)
    )
    app_name = str(app.get("name") or app_id)
    variant = transport.get("variant")
    transport_str = "sse" if variant == "sse" else "http"
    raw_era = chosen.get("era")
    allowed_eras = {
        "auto",
        "2026-07-28",
        "2025-11-25",
        "2025-06-18",
        "2025-03-26",
        "2024-11-05",
    }
    era = raw_era if isinstance(raw_era, str) and raw_era in allowed_eras else "auto"
    return OAuthPlan(
        app_id=app_id,
        app_name=app_name,
        provider_id=chosen_id,
        catalog_ref=f"{app_id}/{chosen_id}@{version}",
        transport=transport_str,
        url_template=url_template,
        era=era,
        modes=modes,
        tools=tuple(tools),
        variables=variables,
        auth_kind=str(auth.get("kind", "")),
        timeout_ms=timeout_ms,
        forward_headers=forward_headers,
        provider_record=chosen,
    )


def active_mcp_config(org_id: uuid.UUID | str) -> dict[str, object]:
    """Return the active mcp config section dict for org_id."""
    active = (
        AgentccOrgConfig._base_manager.filter(
            organization_id=org_id, is_active=True, deleted=False
        )
        .only("mcp")
        .first()
    )
    if active is None or not isinstance(active.mcp, dict):
        return {}
    return active.mcp


def mcp_servers(mcp: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    """Return mcp['servers'] as a dict, or an empty dict."""
    servers = mcp.get("servers")
    if not isinstance(servers, Mapping):
        return {}
    return {
        str(k): v
        for k, v in servers.items()
        if isinstance(k, str) and isinstance(v, Mapping)
    }


def mcp_virtual_servers(mcp: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    """Return mcp['virtual_servers'] as a dict, or an empty dict."""
    vs = mcp.get("virtual_servers")
    if not isinstance(vs, Mapping):
        return {}
    return {
        str(k): v
        for k, v in vs.items()
        if isinstance(k, str) and isinstance(v, Mapping)
    }


def virtual_server_from_plan(plan: OAuthPlan) -> VirtualServerEntry:
    """Build a ``mcp.virtual_servers`` entry conforming to ``MCPVirtualServerConfig``."""
    entry: VirtualServerEntry = {
        "title": plan.app_name,
        "description": f"{plan.app_name} connector",
        "members": [plan.app_id],
    }
    if plan.tools:
        entry["tools"] = {"include": list(plan.tools)}
    return entry
