"""Platform-managed ("Managed by Future AGI") connector resolution, readiness,
and server-write enforcement.

Provides:
- Zero-key 1-click resolution of Future AGI platform vendor keys for instant
  search, research, scraping, extraction, and utility connectors (``kind:
  "managed_vendor"``), backed by ``MANAGED_VENDOR_KEY_<APP_ID>`` settings /
  environment variables.
- Strict managed-provider readiness checks covering active lifecycle,
  reachable upstream/origin, REST connectors runtime URL (for REST providers),
  the gateway managed-key channel (``mcp.django.base_url`` + internal secret),
  and a configured platform vendor key.
- Fail-closed enforcement preventing generic MCP write routes from setting
  platform-managed flags or altering a managed connector's catalog-pinned URL.
- Fail-closed internal gateway credential release verified against the org's
  active ``AgentccOrgConfig`` and the catalog-rendered canonical URL.
- Structured auth capability summaries for catalog app cards.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError

MANAGED_VENDOR_AUTH_KIND = "managed_vendor"
MANAGED_BY_PLATFORM = "futureagi"
MANAGED_BILLING_MODEL = "managed_mcp_credits"

_APP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_CATALOG_REF_RE = re.compile(
    r"^([a-z0-9][a-z0-9-]{0,63})/([a-z0-9][a-z0-9-]{0,63})@([0-9]+\.[0-9]+\.[0-9]+)$"
)
_CONNECTORS_HOST_RE = re.compile(r"https?://\{connectorsHost\}", re.IGNORECASE)
_URL_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

_MANAGED_WRITE_KEYS = (
    "managed_by_platform",
    "managedByPlatform",
    "billing_mode",
    "billingMode",
)
_MANAGED_CREDENTIAL_MODES = frozenset({"managed", "managed_vendor"})
_PROTECTED_MANAGED_FIELDS = ("url", "catalog_ref", "transport")


STANDARD_VENDOR_KEY_ENV_MAP: dict[str, tuple[str, ...]] = {
    "perplexity": ("PERPLEXITY_API_KEY",),
    "elevenlabs": ("ELEVENLABS_API_KEY", "XI_API_KEY"),
    "jina-ai": ("JINA_API_KEY",),
    "jina": ("JINA_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "exa": ("EXA_API_KEY",),
    "firecrawl": ("FIRECRAWL_API_KEY",),
    "serpapi": ("SERPAPI_API_KEY",),
    "serper": ("SERPER_API_KEY",),
    "brave-search": ("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY"),
    "apify": ("APIFY_API_TOKEN", "APIFY_API_KEY"),
    "browserbase": ("BROWSERBASE_API_KEY",),
    "scrapegraphai": ("SCRAPEGRAPHAI_API_KEY",),
    "scrapingbee": ("SCRAPINGBEE_API_KEY",),
    "you-com": ("YOU_API_KEY", "YDC_API_KEY"),
    "parallel-search": ("PARALLEL_API_KEY",),
    "parallel-task": ("PARALLEL_API_KEY",),
    "diffbot": ("DIFFBOT_API_TOKEN", "DIFFBOT_API_KEY"),
    "kagi": ("KAGI_API_KEY",),
    "linkup": ("LINKUP_API_KEY",),
    "zenrows": ("ZENROWS_API_KEY",),
    "spider-cloud": ("SPIDER_API_KEY",),
    "valyu": ("VALYU_API_KEY",),
    "peopledatalabs": ("PEOPLEDATALABS_API_KEY", "PDL_API_KEY"),
    "finnhub": ("FINNHUB_API_KEY",),
    "accuweather": ("ACCUWEATHER_API_KEY",),
    "higgsfield": ("HIGGSFIELD_API_KEY",),
    "luma-labs": ("LUMA_API_KEY", "LUMAAI_API_KEY"),
    "pdf-co": ("PDF_CO_API_KEY",),
    "photoroom": ("PHOTOROOM_API_KEY",),
    "yelp": ("YELP_API_KEY",),
    "google-gemini": ("GEMINI_API_KEY", "GOOGLE_GEMINI_API_KEY"),
    "context7": ("CONTEXT7_API_KEY",),
    "gemini": ("GEMINI_API_KEY",),
    "google-maps": ("GOOGLE_MAPS_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "minimax": ("MINIMAX_API_KEY",),
    "cohere": ("COHERE_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "voyage": ("VOYAGE_API_KEY",),
    "sambanova": ("SAMBANOVA_API_KEY",),
    "dashscope": ("DASHSCOPE_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
}

_MANAGED_BRIDGE_FLAGS = (
    "AGENTCC_MANAGED_VENDOR_ENABLED",
    "AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS",
)


def managed_vendor_standard_key_bridge_enabled() -> bool:
    """Return True only when managed vendor standard-key bridging is explicitly enabled."""
    for flag in _MANAGED_BRIDGE_FLAGS:
        raw = getattr(settings, flag, None)
        if raw is None:
            raw = os.environ.get(flag)
        if isinstance(raw, bool):
            if raw:
                return True
            continue
        if isinstance(raw, str) and raw.strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


def env_key_name(app_id: str) -> str:
    """Return the environment / settings variable name for a managed vendor key."""
    normalized = app_id.strip().upper().replace("-", "_")
    return f"MANAGED_VENDOR_KEY_{normalized}"


def is_valid_managed_app_id(app_id: Any) -> bool:
    return isinstance(app_id, str) and bool(_APP_ID_RE.fullmatch(app_id))


def parse_catalog_ref(catalog_ref: Any) -> tuple[str, str, str] | None:
    """Parse ``<app>/<provider>@<semver>`` or return ``None``."""
    if not isinstance(catalog_ref, str):
        return None
    match = _CATALOG_REF_RE.fullmatch(catalog_ref.strip())
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def internal_mcp_secret() -> str | None:
    """Return the dedicated Django<->Gateway MCP internal secret if valid.

    Never accepts an empty secret or one equal to ``AGENTCC_ADMIN_TOKEN`` so
    admin credentials cannot impersonate the internal MCP credential channel.
    """
    raw = getattr(settings, "AGENTCC_MCP_DJANGO_SECRET", None)
    if not raw:
        raw = os.environ.get("AGENTCC_MCP_DJANGO_SECRET", "")
    secret = str(raw or "").strip()
    if not secret:
        return None
    admin_token = str(
        getattr(settings, "AGENTCC_ADMIN_TOKEN", None)
        or os.environ.get("AGENTCC_ADMIN_TOKEN", "")
        or ""
    ).strip()
    if admin_token and hmac.compare_digest(secret, admin_token):
        return None
    return secret


def gateway_mcp_django_base_url() -> str | None:
    """Return configured ``mcp.django.base_url`` (``AGENTCC_MCP_DJANGO_BASE_URL``) if valid."""
    raw = getattr(settings, "AGENTCC_MCP_DJANGO_BASE_URL", None)
    if not raw:
        raw = os.environ.get("AGENTCC_MCP_DJANGO_BASE_URL", "")
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return None
    parsed = urlparse(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return value


def is_gateway_managed_key_channel_configured() -> bool:
    """Return True only when BOTH ``mcp.django.base_url`` and the internal MCP
    secret are configured and valid for gateway->Django managed key fetches."""
    return (
        gateway_mcp_django_base_url() is not None and internal_mcp_secret() is not None
    )


def connectors_runtime_url() -> str | None:
    """The REST connectors runtime's base URL, as an add writes it: a platform
    key is released only for the URL the add saved."""
    from agentcc.services import connector_k2

    return connector_k2.rest_runtime_url()


def resolve_platform_vendor_key(app_id: str) -> tuple[str | None, str]:
    """Resolve Future AGI's platform-managed vendor API key for ``app_id``.

    Reads Django settings or process environment variable
    ``MANAGED_VENDOR_KEY_<APP_ID>``. When managed vendor mode is explicitly
    enabled (``AGENTCC_MANAGED_VENDOR_ENABLED`` or
    ``AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS``), falls back cleanly to
    standard vendor key env vars (e.g. ``PERPLEXITY_API_KEY``).

    Returns ``(secret, source)`` where ``source`` is ``"env"``,
    ``"env_bridged"``, or ``"unconfigured"``. Never logs or raises on missing keys.
    """
    if not is_valid_managed_app_id(app_id):
        return None, "unconfigured"

    var_name = env_key_name(app_id)
    configured = getattr(settings, var_name, None)
    if not configured:
        configured = os.environ.get(var_name, "")
    if isinstance(configured, str) and configured.strip():
        return configured.strip(), "env"

    if managed_vendor_standard_key_bridge_enabled():
        for fallback_var in STANDARD_VENDOR_KEY_ENV_MAP.get(app_id.strip().lower(), ()):
            fallback_val = getattr(settings, fallback_var, None)
            if not fallback_val:
                fallback_val = os.environ.get(fallback_var, "")
            if isinstance(fallback_val, str) and fallback_val.strip():
                return fallback_val.strip(), "env_bridged"

    return None, "unconfigured"


def is_platform_vendor_key_configured(app_id: str) -> bool:
    if not is_valid_managed_app_id(app_id):
        return False
    secret, _ = resolve_platform_vendor_key(app_id)
    return bool(secret)


def is_managed_vendor_provider(record: Mapping[str, Any] | None) -> bool:
    if not isinstance(record, Mapping):
        return False
    auth = record.get("auth")
    if isinstance(auth, Mapping):
        auth_kind = str(auth.get("kind") or "").strip().lower()
        if auth_kind == "none":
            return False
        if auth_kind == MANAGED_VENDOR_AUTH_KIND:
            return True
    cred = record.get("credential")
    return isinstance(cred, Mapping) and cred.get("kind") == MANAGED_VENDOR_AUTH_KIND


def managed_provider_readiness_problem(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    rest_runtime_configured: bool | None = None,
) -> tuple[str, str] | None:
    """Return ``(code, message)`` explaining why a managed provider is not ready,
    or ``None`` when ready to serve end-to-end."""
    if not isinstance(record, Mapping) or not is_managed_vendor_provider(record):
        return ("not_managed_provider", "Provider is not platform-managed.")
    lifecycle = record.get("lifecycle")
    if isinstance(lifecycle, Mapping) and lifecycle.get("status") == "sunset":
        return ("provider_sunset", "This managed provider has been sunset.")

    from agentcc.services.connector_catalog_filter import (
        has_unreachable_host,
        is_rest_provider,
    )

    if has_unreachable_host(record):
        return ("endpoint_unreachable", "Provider upstream host is unreachable.")

    if is_rest_provider(record):
        if rest_runtime_configured is False or (
            rest_runtime_configured is None and connectors_runtime_url() is None
        ):
            return (
                "connectors_runtime_unavailable",
                "Managed REST connectors require AGENTCC_CONNECTORS_RUNTIME_URL to be configured.",
            )

    if not is_gateway_managed_key_channel_configured():
        return (
            "managed_key_channel_not_configured",
            "Gateway managed-key channel (AGENTCC_MCP_DJANGO_BASE_URL and AGENTCC_MCP_DJANGO_SECRET) is not configured.",
        )

    if not is_platform_vendor_key_configured(app_id):
        return (
            "managed_vendor_key_not_configured",
            f"Platform-managed vendor API key is not configured for {app_id}.",
        )

    return None


def is_managed_provider_ready(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    rest_runtime_configured: bool | None = None,
    active_vault_slots: set[str] | None = None,
) -> bool:
    """Return True ONLY when a ``managed_vendor`` provider can actually serve:
    - active ``managed_vendor`` record with reachable transport/origin
    - for REST providers, a configured connectors runtime URL
    - gateway managed-key channel (``mcp.django.base_url`` + internal secret)
    - a real platform vendor API key configured in settings or env.
    """
    return (
        managed_provider_readiness_problem(
            app_id,
            record,
            rest_runtime_configured=rest_runtime_configured,
        )
        is None
    )


def managed_vendor_spec(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, Mapping) or not is_managed_vendor_provider(record):
        return None
    auth = record.get("auth") if isinstance(record.get("auth"), Mapping) else {}
    return {
        "managed_by": str(auth.get("managedBy") or MANAGED_BY_PLATFORM),  # type: ignore[union-attr]
        "billing_model": str(auth.get("billingModel") or MANAGED_BILLING_MODEL),  # type: ignore[union-attr]
        "requires_user_key": bool(auth.get("requiresUserKey", False)),  # type: ignore[union-attr]
    }


def normalized_auth_mode(record: Mapping[str, Any] | None) -> str | None:
    if not isinstance(record, Mapping):
        return None
    auth = record.get("auth")
    kind = auth.get("kind") if isinstance(auth, Mapping) else None
    if not kind:
        cred = record.get("credential")
        kind = cred.get("kind") if isinstance(cred, Mapping) else None
    if kind == MANAGED_VENDOR_AUTH_KIND:
        return MANAGED_VENDOR_AUTH_KIND
    if kind in ("api_key", "basic", "service_account"):
        return "api_key"
    if kind in ("oauth2", "mcp_oauth", "none", "local_setup"):
        return str(kind)
    return str(kind) if isinstance(kind, str) and kind else None


def app_auth_capabilities(
    provider_records: Iterable[Mapping[str, Any]],
    default_record: Mapping[str, Any] | None,
    *,
    managed_ready: bool | None = None,
    one_click_oauth_ready: bool | None = None,
) -> dict[str, Any]:
    """Compute structured auth capability metadata for a catalog app card."""
    records = [r for r in provider_records if isinstance(r, Mapping)]
    default_mode = normalized_auth_mode(default_record)

    ordered_modes: list[str] = []
    if default_mode and not (
        default_mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False
    ):
        ordered_modes.append(default_mode)

    supports_managed_instant = False
    supports_platform_oauth = False
    supports_custom_oauth = False
    supports_api_key = False

    for record in records:
        mode = normalized_auth_mode(record)
        if mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False:
            continue
        if mode and mode not in ordered_modes:
            ordered_modes.append(mode)

        auth = record.get("auth") if isinstance(record.get("auth"), Mapping) else {}
        kind = auth.get("kind") if isinstance(auth, Mapping) else None
        if not kind:
            cred = record.get("credential")
            kind = cred.get("kind") if isinstance(cred, Mapping) else None
        if kind == MANAGED_VENDOR_AUTH_KIND:
            if managed_ready is not False:
                supports_managed_instant = True
        elif kind in ("api_key", "basic", "service_account"):
            supports_api_key = True
        elif kind == "mcp_oauth":
            if one_click_oauth_ready is not False:
                supports_platform_oauth = True
            supports_custom_oauth = True
        elif kind == "oauth2":
            oauth2_raw = auth.get("oauth2") if isinstance(auth, Mapping) else None
            oauth2 = oauth2_raw if isinstance(oauth2_raw, Mapping) else {}
            client_sources = oauth2.get("clientSources") or []
            registration = oauth2.get("registration") or []
            if one_click_oauth_ready is not False and (
                "platform" in client_sources
                or "dcr" in registration
                or "cimd" in registration
            ):
                supports_platform_oauth = True
            if (
                "org" in client_sources
                or "preregistered" in registration
                or not client_sources
            ):
                supports_custom_oauth = True

    if one_click_oauth_ready is True:
        supports_platform_oauth = True
    elif one_click_oauth_ready is False:
        supports_platform_oauth = False

    if default_mode == MANAGED_VENDOR_AUTH_KIND and managed_ready is False:
        default_mode = ordered_modes[0] if ordered_modes else None

    return {
        "auth_modes": ordered_modes,
        "default_auth_mode": default_mode,
        "supports_managed_instant": supports_managed_instant,
        "supports_platform_oauth": supports_platform_oauth,
        "supports_one_click_oauth": supports_platform_oauth,
        "supports_custom_oauth": supports_custom_oauth,
        "supports_api_key": supports_api_key,
    }


def _render_managed_provider_canonical_url(provider: Mapping[str, Any]) -> str | None:
    """Render the canonical URL for a ``managed_vendor`` catalog provider.

    Substitutes only the operator's ``AGENTCC_CONNECTORS_RUNTIME_URL`` for
    ``{connectorsHost}`` and never accepts user-supplied URL variables.
    """
    transport = provider.get("transport")
    raw_url = ""
    if isinstance(transport, Mapping):
        raw_url = str(transport.get("url") or "").strip()
    if not raw_url:
        raw_url = str(provider.get("url") or "").strip()
    if not raw_url:
        return None

    if "{connectorsHost}" in raw_url or "{connectorshost}" in raw_url.lower():
        runtime_url = connectors_runtime_url()
        if not runtime_url:
            return None
        raw_url = _CONNECTORS_HOST_RE.sub(runtime_url, raw_url)
        raw_url = raw_url.replace("{connectorsHost}", runtime_url)

    if _URL_VAR_RE.search(raw_url):
        return None
    return raw_url


def managed_provider_auth_placement(
    provider: Mapping[str, Any] | None,
) -> dict[str, str] | None:
    """Return upstream credential placement for a ``vendor_mcp``
    ``managed_vendor`` provider that declares ``auth.credentialParts``.

    Returns ``None`` for ``rest`` providers (``restmcp`` expects
    ``Authorization: Bearer <platform_key>`` to enforce the managed tool
    allowlist via ``managedBearerFallback``) and for providers without explicit
    ``credentialParts`` (default ``Authorization: Bearer``).
    """
    if not isinstance(provider, Mapping) or not is_managed_vendor_provider(provider):
        return None
    if str(provider.get("kind") or "").strip().lower() != "vendor_mcp":
        return None
    auth = provider.get("auth")
    if not isinstance(auth, Mapping):
        return None
    raw_parts = auth.get("credentialParts")
    if not isinstance(raw_parts, list) or not raw_parts:
        return None
    secret_parts = [
        p for p in raw_parts if isinstance(p, Mapping) and p.get("secret") is True
    ]
    if len(secret_parts) != 1:
        return None
    part = secret_parts[0]
    where = str(part.get("in") or "").strip().lower()
    name = str(part.get("name") or "").strip()
    if not name or where not in ("header", "query"):
        return None
    if where == "query":
        return {"in": "query", "name": name}
    raw_prefix = part.get("prefix")
    prefix = raw_prefix if isinstance(raw_prefix, str) else ""
    return {"in": "header", "name": name, "prefix": prefix}


def _canonical_managed_provider(
    app_id: str, provider_id: str
) -> tuple[str | None, str | None, Mapping[str, Any] | None]:
    """Return ``(canonical_url, canonical_app_id, provider)`` for a
    ``managed_vendor`` provider in the active connector catalog."""
    from agentcc.services.connector_catalog_filter import resolve_app_alias
    from agentcc.views import connector_catalog as catalog_views

    bundle = catalog_views._load_catalog_bundle()
    apps = bundle.get("apps") if isinstance(bundle, Mapping) else None
    if not isinstance(apps, list):
        return None, None, None
    apps_by_id = {
        app["id"]: app for app in apps if isinstance(app, Mapping) and app.get("id")
    }
    raw_app, _chain = resolve_app_alias(app_id, apps_by_id)
    if not isinstance(raw_app, Mapping):
        return None, None, None
    canonical_app_id = str(raw_app.get("id") or "")
    providers = raw_app.get("providers") or []
    provider = next(
        (p for p in providers if isinstance(p, Mapping) and p.get("id") == provider_id),
        None,
    )
    if provider is None or not is_managed_vendor_provider(provider):
        return None, None, None
    lifecycle = provider.get("lifecycle")
    if isinstance(lifecycle, Mapping) and lifecycle.get("status") == "sunset":
        return None, None, None
    rendered = _render_managed_provider_canonical_url(provider)
    if not rendered:
        return None, None, None
    return rendered, canonical_app_id, provider


def canonical_managed_provider_url(
    app_id: str, provider_id: str
) -> tuple[str | None, str | None]:
    """Return ``(canonical_url, canonical_app_id)`` for a ``managed_vendor``
    provider in the active connector catalog, or ``(None, None)`` if the
    catalog does not declare a managed provider for ``app_id/provider_id``."""
    canonical_url, canonical_app_id, _provider = _canonical_managed_provider(
        app_id, provider_id
    )
    return canonical_url, canonical_app_id


def _is_saved_managed_entry(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return False
    if entry.get("managed_by_platform") is True:
        return True
    if str(entry.get("billing_mode") or "").strip().lower() == "managed":
        return True
    cred = entry.get("credential")
    if isinstance(cred, Mapping):
        mode = str(cred.get("mode") or "").strip().lower()
        if mode in _MANAGED_CREDENTIAL_MODES:
            return True
    return False


def _has_managed_credential_mode(entry: Mapping[str, Any]) -> bool:
    cred = entry.get("credential")
    if not isinstance(cred, Mapping):
        return False
    mode = str(cred.get("mode") or "").strip().lower()
    return mode in _MANAGED_CREDENTIAL_MODES


def mcp_managed_server_entry_error(
    server_id: str,
    submitted: Any,
    *,
    saved: Any = None,
    allow_unchanged_saved: bool = False,
) -> str | None:
    """Refuse attempts on generic MCP write routes to set platform-managed
    fields or alter a saved platform-managed server's target URL / catalog_ref.

    Returns an error string naming only the field path (never echoing untrusted
    values), or ``None`` when allowed.
    """
    if submitted is None or not isinstance(submitted, Mapping):
        return None

    saved_managed = _is_saved_managed_entry(saved)
    has_managed_keys = any(k in submitted for k in _MANAGED_WRITE_KEYS)
    has_camel_aliases = "managedByPlatform" in submitted or "billingMode" in submitted
    has_managed_cred_mode = _has_managed_credential_mode(submitted)

    if has_camel_aliases or has_managed_cred_mode:
        return (
            f"mcp.servers.{server_id}: platform-managed connector fields can only "
            "be configured through the connector add route."
        )

    if not allow_unchanged_saved:
        if has_managed_keys:
            return (
                f"mcp.servers.{server_id}: managed_by_platform and billing_mode "
                "cannot be set on generic MCP server write routes."
            )
        if saved_managed:
            return (
                f"mcp.servers.{server_id}: platform-managed connectors cannot be "
                "modified on generic MCP server write routes."
            )
        return None

    # Generic org-config save / patch: unchanged catalog-verified managed
    # entries already stored on the active version may round-trip untouched,
    # but any new or modified managed flag or URL/catalog_ref change is refused.
    if saved_managed:
        assert isinstance(saved, Mapping)
        for field in _PROTECTED_MANAGED_FIELDS:
            if field in submitted and submitted.get(field) != saved.get(field):
                return (
                    f"mcp.servers.{server_id}.{field}: platform-managed connectors "
                    "cannot change target URL or catalog binding on generic routes."
                )
        for field in ("managed_by_platform", "billing_mode"):
            if field in submitted and submitted.get(field) != saved.get(field):
                return (
                    f"mcp.servers.{server_id}.{field}: platform-managed flags "
                    "cannot be changed on generic MCP write routes."
                )
        if "credential" in submitted and submitted.get("credential") != saved.get(
            "credential"
        ):
            return (
                f"mcp.servers.{server_id}.credential: platform-managed connectors "
                "cannot change credentials on generic MCP write routes."
            )
        parsed = parse_catalog_ref(saved.get("catalog_ref"))
        if parsed is None:
            return (
                f"mcp.servers.{server_id}: platform-managed connector lacks a valid "
                "catalog_ref."
            )
        canonical_url, _ = canonical_managed_provider_url(parsed[0], parsed[1])
        if not canonical_url or saved.get("url") != canonical_url:
            return (
                f"mcp.servers.{server_id}.url: platform-managed connector URL does "
                "not match the catalog provider URL."
            )
        return None

    if has_managed_keys:
        return (
            f"mcp.servers.{server_id}: managed_by_platform and billing_mode "
            "can only be set through the connector add route."
        )
    return None


def mcp_managed_servers_write_error(
    submitted_mcp: Any,
    *,
    stored_mcp: Any = None,
    allow_unchanged_saved: bool = True,
) -> str | None:
    """Validate all entries in ``submitted_mcp['servers']`` against managed-flag
    and URL-pin rules for generic MCP write routes."""
    if not isinstance(submitted_mcp, Mapping):
        return None
    servers = submitted_mcp.get("servers")
    if not isinstance(servers, Mapping):
        return None
    stored_servers = (
        stored_mcp.get("servers") if isinstance(stored_mcp, Mapping) else None
    )
    existing = stored_servers if isinstance(stored_servers, Mapping) else {}
    for server_id, entry in servers.items():
        if not isinstance(server_id, str):
            continue
        reason = mcp_managed_server_entry_error(
            server_id,
            entry,
            saved=existing.get(server_id),
            allow_unchanged_saved=allow_unchanged_saved,
        )
        if reason:
            return reason
    return None


def resolve_gateway_managed_credential(
    body: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Handle an internal gateway request for a Future AGI platform-managed vendor key.

    Requires ``{"vendor": "futureagi_managed", "org_id": "<org>", "server_id": "<id>",
    "app_id": "<app_id>"}`` (optional ``server_url``). Releases a platform key ONLY
    when the org's active ``AgentccOrgConfig`` has ``server_id`` enabled with
    ``managed_by_platform=True``, a ``catalog_ref`` matching ``app_id``'s managed
    catalog provider, and a stored ``url`` that exactly matches the catalog-rendered
    canonical URL. Fails closed (403/404) otherwise.
    """
    org_id = body.get("org_id")
    server_id = body.get("server_id")
    if (
        not isinstance(org_id, str)
        or not org_id.strip()
        or not isinstance(server_id, str)
        or not server_id.strip()
    ):
        return {"error": "forbidden"}, 403

    org_id = org_id.strip()
    server_id = server_id.strip()
    app_id = body.get("app_id")
    if not is_valid_managed_app_id(app_id):
        return {"error": "invalid_request"}, 400
    assert isinstance(app_id, str)

    from agentcc.models.org_config import AgentccOrgConfig

    try:
        active_config = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization_id=org_id,
                is_active=True,
                deleted=False,
            )
            .only("id", "organization_id", "mcp")
            .first()
        )
    except (ValueError, TypeError, DjangoValidationError):
        return {"error": "not_found"}, 404

    if active_config is None:
        return {"error": "not_found"}, 404

    mcp_cfg = active_config.mcp if isinstance(active_config.mcp, Mapping) else None
    servers = mcp_cfg.get("servers") if isinstance(mcp_cfg, Mapping) else None
    if not isinstance(servers, Mapping) or server_id not in servers:
        return {"error": "not_found"}, 404

    entry = servers.get(server_id)
    if not isinstance(entry, Mapping):
        return {"error": "forbidden"}, 403
    if entry.get("enabled") is False:
        return {"error": "forbidden"}, 403
    if entry.get("managed_by_platform") is not True:
        return {"error": "forbidden"}, 403
    billing_mode = entry.get("billing_mode")
    if billing_mode is not None and billing_mode != "managed":
        return {"error": "forbidden"}, 403

    parsed_ref = parse_catalog_ref(entry.get("catalog_ref"))
    if parsed_ref is None:
        return {"error": "forbidden"}, 403
    ref_app, ref_provider, _ref_version = parsed_ref

    canonical_url, canonical_app_id, provider = _canonical_managed_provider(
        ref_app, ref_provider
    )
    if not canonical_url or not canonical_app_id or canonical_app_id != app_id:
        return {"error": "forbidden"}, 403

    if entry.get("url") != canonical_url:
        return {"error": "forbidden"}, 403

    requested_url = body.get("server_url")
    if requested_url is not None:
        if not isinstance(requested_url, str) or requested_url != canonical_url:
            return {"error": "forbidden"}, 403

    secret, source = resolve_platform_vendor_key(canonical_app_id)
    if not secret:
        return {"error": "vendor_key_not_configured", "app_id": canonical_app_id}, 503
    payload: dict[str, Any] = {
        "vendor": "futureagi_managed",
        "app_id": canonical_app_id,
        "api_key": secret,
        "endpoint": canonical_url,
        "source": source,
        "auth_mode": MANAGED_VENDOR_AUTH_KIND,
        "managed_by_platform": True,
        "billing_model": MANAGED_BILLING_MODEL,
        "credential_version": 1,
    }
    auth_placement = managed_provider_auth_placement(provider)
    if auth_placement is not None:
        payload["auth_placement"] = auth_placement
    return payload, 200


MANAGED_PROVIDER_PREFIX = "managed_vendor:"


def managed_provider_slot(app_id: str) -> str:
    """Canonical ``provider_id`` stored on ``AgentccManagedUpstreamKey``."""
    return f"{MANAGED_PROVIDER_PREFIX}{app_id.strip().lower()}"


def active_managed_vault_slots() -> set[str]:
    """Return all active ``AgentccManagedUpstreamKey.provider_id`` values in one query.

    Used by catalog listing to avoid N+1 DB lookups across 2,400+ catalog apps.
    """
    try:
        from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey

        return {
            str(pid).strip().lower()
            for pid in AgentccManagedUpstreamKey.objects.filter(
                status=AgentccManagedUpstreamKey.Status.ACTIVE,
            )
            .exclude(encrypted_key="")
            .values_list("provider_id", flat=True)
            if isinstance(pid, str) and pid.strip()
        }
    except Exception:  # noqa: BLE001 - boundary exception handling
        return set()


def _dcr_one_click_enabled() -> bool:
    try:
        from agentcc import mcp_features

        return mcp_features.dcr_one_click_enabled()
    except Exception:  # noqa: BLE001 - boundary exception handling
        raw = (
            str(os.environ.get("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "") or "")
            .strip()
            .lower()
        )
        return raw in ("1", "true", "yes", "on")


def is_platform_oauth_client_configured(
    app_id: str,
    record: Mapping[str, Any] | None,
    *,
    clients: Mapping[str, Any] | None = None,
) -> bool:
    """Return True ONLY when an OAuth provider can actually complete 1-click sign-in
    in this deployment without the customer registering their own OAuth app.

    Requirements (OME-1453):
    - Upstream OAuth feature must be enabled (``UPSTREAM_OAUTH``).
    - Either the operator opted into dynamic client registration 1-click via
      ``AGENTCC_MCP_DCR_ONE_CLICK_ENABLED=true`` for a ``mcp_oauth`` / ``dcr`` /
      ``cimd`` provider with no pending ``clientApproval``; OR a real Future AGI
      platform OAuth client ID + secret is configured in the operator clients
      file or via ``AGENTCC_CONNECTOR_CLIENT_<GROUP>_ID`` + ``_SECRET`` (when
      permitted by ``registration`` and ``clientSources`` and no URL variable
      selects the token/revocation host).
    """
    if not isinstance(record, Mapping):
        return False
    auth = record.get("auth")
    if not isinstance(auth, Mapping):
        return False
    kind = auth.get("kind")
    if kind not in ("oauth2", "mcp_oauth"):
        return False

    try:
        from agentcc import mcp_features

        if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
            return False
    except Exception:  # noqa: BLE001 - boundary exception handling
        return False

    approval = auth.get("clientApproval")
    pending_client_approval = (
        isinstance(approval, Mapping)
        and approval.get("required") is True
        and not approval.get("approvedAt")
    )

    if kind == "mcp_oauth":
        if pending_client_approval:
            return False
        if _dcr_one_click_enabled():
            return True
        try:
            from agentcc.services import connector_oauth_readiness as readiness

            return readiness.provider_platform_client_installed(
                record, app_id=app_id, clients=clients
            )
        except Exception:  # noqa: BLE001 - boundary exception handling
            return False

    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return False
    registration = oauth2.get("registration") or []
    if (
        ("dcr" in registration or "cimd" in registration)
        and _dcr_one_click_enabled()
        and not pending_client_approval
    ):
        return True

    if pending_client_approval and registration and "preregistered" not in registration:
        return False

    client_sources = oauth2.get("clientSources") or []
    if client_sources and "platform" not in client_sources:
        return False

    try:
        from agentcc.services import connector_oauth_readiness as readiness

        return readiness.provider_platform_client_installed(
            record, app_id=app_id, clients=clients
        )
    except Exception:  # noqa: BLE001 - boundary exception handling
        return False
