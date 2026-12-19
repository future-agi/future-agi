"""Connector catalog filtering, OAuth-first ranking, and fast search helpers.

Provides:
1. Dead-host and placeholder/demo host filtering so unreachable upstreams are
   never offered as connectable.
2. OAuth-first provider classification and ranking so OAuth/instant flows are
   preferred over manual API-key entry.
3. Fast in-memory search, pagination, and honest dynamic catalog summaries
   that never inflate verified counts for unreviewed ("listed") entries.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from agentcc.mcp_features import k2_apps_enabled, upstream_oauth_enabled
from agentcc.services.connector_oauth_readiness import (
    K2_PILOT_APPS,
    platform_client_installed,
    provider_client_group,
    requires_preregistered_client,
)
from agentcc.services.unreachable_hosts import UNREACHABLE_CONNECTOR_HOSTS

ENDPOINT_UNREACHABLE_REASON = "endpoint_unreachable"
OAUTH_NOT_BUILT = "connector_oauth_not_built"
OAUTH_NOT_BUILT_REASON = "oauth_not_built"
OAUTH_OWN_APP_REQUIRED_REASON = "registration_required"
REST_RUNTIME_NOT_CONFIGURED_REASON = "rest_runtime_not_configured"

_URL_HOST_RE = re.compile(r"^https?://([^/?#]+)", re.IGNORECASE)
_VERIFIED_TIERS = frozenset({"verified", "optimized"})
_OAUTH_AUTH_KINDS = frozenset({"oauth", "oauth2", "mcp_oauth"})
_MANAGED_AUTH_KINDS = frozenset({"managed", "managed_vendor", "none", "instant"})
_REST_PROVIDER_KINDS = frozenset({"rest", "rest_mcp", "openapi_rest"})
_LOCAL_STDIO_PROVIDER_KINDS = frozenset(
    {"vendor_local", "local_stdio", "stdio", "local"}
)
_OAUTH_NOT_BUILT_STATES = frozenset({"oauth_not_built", "not_built", "unsupported"})
_OWN_APP_REQUIRED_STATES = frozenset(
    {"registration_required", "own_app_required", "client_required"}
)


def extract_provider_host(url_template: str | None) -> str | None:
    """Extract normalized lowercase hostname from an HTTP(S) URL or template."""
    if not isinstance(url_template, str):
        return None
    raw = url_template.strip()
    if not raw or "{" in raw.split("/", 3)[2:3][0] if "/" in raw else False:
        return None
    match = _URL_HOST_RE.match(raw)
    if not match:
        return None
    authority = match.group(1)
    if "@" in authority:
        authority = authority.rsplit("@", 1)[-1]
    if "{" in authority or "}" in authority:
        return None
    host = authority.split(":", 1)[0].strip().lower().rstrip(".")
    return host or None


def is_placeholder_or_demo_host(
    host: str | None,
    *,
    include_example_domain: bool = False,
) -> bool:
    """Return True if host is a demo, sandbox, or placeholder origin."""
    h = host.strip().lower().rstrip(".") if isinstance(host, str) else ""
    if not h or h == "localhost" or h.endswith((".test", ".invalid", ".localhost")):
        return False
    if h == "moodledemo.net" or h.endswith(".moodledemo.net"):
        return True
    for label in h.split("."):
        if label in ("demo", "sandbox"):
            return True
        if include_example_domain and label == "example":
            return True
        if label.startswith(("demo-", "sandbox-", "your-")):
            return True
    return False


def provider_has_host_selector(provider: Mapping[str, Any] | None) -> bool:
    """Return True when the user supplies their own tenant host at connect time."""
    if not isinstance(provider, Mapping):
        return False
    cred = provider.get("credential")
    auth = provider.get("auth")
    parts: list[Any] = []
    if isinstance(cred, Mapping) and isinstance(cred.get("customer_parts"), list):
        parts.extend(cred["customer_parts"])
    if isinstance(auth, Mapping):
        if isinstance(auth.get("credentialParts"), list):
            parts.extend(auth["credentialParts"])
        if isinstance(auth.get("parts"), list):
            parts.extend(auth["parts"])
    return any(
        isinstance(part, Mapping) and part.get("kind") in ("host_selector", "host")
        for part in parts
    )


def _provider_auth_kind(provider: Mapping[str, Any] | None) -> str:
    if not isinstance(provider, Mapping):
        return ""
    cred = provider.get("credential")
    auth = provider.get("auth")
    raw = (
        (cred.get("kind") if isinstance(cred, Mapping) else None)
        or (auth.get("kind") if isinstance(auth, Mapping) else None)
        or provider.get("auth_kind")
        or ""
    )
    return str(raw).strip().lower()


def is_explicit_oauth_sandbox_provider(provider: Mapping[str, Any] | None) -> bool:
    """Allow explicit OAuth sandbox providers (e.g. Salesforce Sandbox OAuth)."""
    if not isinstance(provider, Mapping):
        return False
    pid = str(provider.get("id") or "").lower()
    return "sandbox" in pid and _provider_auth_kind(provider) in _OAUTH_AUTH_KINDS


def is_unreachable_or_placeholder_url(
    url_template: str | None,
    *,
    allow_sandbox: bool = False,
    has_host_selector: bool = False,
    extra_unreachable_hosts: frozenset[str] = frozenset(),
) -> bool:
    """Return True when a URL targets an audited dead or demo/placeholder host."""
    host = extract_provider_host(url_template)
    if not host:
        return False
    if host in UNREACHABLE_CONNECTOR_HOSTS or host in extra_unreachable_hosts:
        if allow_sandbox and host == "test.salesforce.com":
            return False
        return True
    if (
        not has_host_selector
        and not allow_sandbox
        and is_placeholder_or_demo_host(host)
    ):
        return True
    return False


def has_unreachable_host(
    provider: Mapping[str, Any] | None,
    *,
    extra_unreachable_hosts: frozenset[str] = frozenset(),
) -> bool:
    """Return True if any upstream URL on `provider` is unreachable or placeholder."""
    if not isinstance(provider, Mapping):
        return False
    allow_sandbox = is_explicit_oauth_sandbox_provider(provider)
    has_selector = provider_has_host_selector(provider)
    for key in ("url_template", "url", "base_url", "mcp_url"):
        candidate = provider.get(key)
        if candidate and is_unreachable_or_placeholder_url(
            candidate,
            allow_sandbox=allow_sandbox,
            has_host_selector=has_selector,
            extra_unreachable_hosts=extra_unreachable_hosts,
        ):
            return True
    return False


def _provider_transport_kind(provider: Mapping[str, Any] | None) -> str:
    if not isinstance(provider, Mapping):
        return ""
    transport = provider.get("transport")
    raw = (
        provider.get("kind")
        or provider.get("provider_kind")
        or (transport.get("kind") if isinstance(transport, Mapping) else None)
        or ""
    )
    return str(raw).strip().lower()


def is_rest_provider(provider: Mapping[str, Any] | None) -> bool:
    """Return True when ``provider`` requires the Future AGI REST connectors runtime."""
    return _provider_transport_kind(provider) in _REST_PROVIDER_KINDS


def is_local_stdio_provider(provider: Mapping[str, Any] | None) -> bool:
    """Return True when ``provider`` runs only as a local stdio process."""
    if not isinstance(provider, Mapping):
        return False
    kind = (
        str(provider.get("kind") or provider.get("provider_kind") or "").strip().lower()
    )
    if kind in _LOCAL_STDIO_PROVIDER_KINDS:
        return True
    transport = provider.get("transport")
    if isinstance(transport, Mapping):
        return str(transport.get("kind") or "").strip().lower() == "stdio"
    return str(transport or "").strip().lower() == "stdio"


def is_rest_oauth_unsupported(provider: Mapping[str, Any] | None) -> bool:
    """Return True when a provider declares OAuth but has no runnable OAuth flow.

    REST-kind OAuth2 providers do not have an interactive OAuth flow unless
    explicitly flagged ``oauth_supported=True`` or ``oauth_flow_built=True``.
    """
    if not isinstance(provider, Mapping):
        return False
    if _provider_auth_kind(provider) not in _OAUTH_AUTH_KINDS:
        return False
    if (
        provider.get("oauth_supported") is False
        or provider.get("oauth_flow_built") is False
    ):
        return True
    for key in ("oauth_readiness", "availability_state", "unavailable_reason", "state"):
        val = str(provider.get(key) or "").strip().lower()
        if val in _OAUTH_NOT_BUILT_STATES:
            return True
    if _provider_transport_kind(provider) in _REST_PROVIDER_KINDS:
        return not (
            provider.get("oauth_supported") is True
            or provider.get("oauth_flow_built") is True
        )
    return False


def classify_oauth_readiness(
    provider: Mapping[str, Any] | None,
    *,
    platform_client_checker=None,
) -> str:
    """Return honest OAuth readiness for ``provider``.

    One of: ``"ready"``, ``"own_app_required"``, ``"oauth_not_built"``, or
    ``"not_oauth"``.
    """
    if not isinstance(provider, Mapping):
        return "not_oauth"
    if _provider_auth_kind(provider) not in _OAUTH_AUTH_KINDS:
        return "not_oauth"
    if is_rest_oauth_unsupported(provider):
        return "oauth_not_built"

    own_app = provider.get("own_app")
    if isinstance(own_app, Mapping) and own_app.get("required") is True:
        return "own_app_required"

    for key in ("oauth_readiness", "readiness", "availability_state", "state"):
        val = str(provider.get(key) or "").strip().lower()
        if val in _OWN_APP_REQUIRED_STATES:
            return "own_app_required"

    if (
        provider.get("client_configured") is False
        or provider.get("platform_client_configured") is False
    ):
        return "own_app_required"

    auth = provider.get("auth")
    explicitly_configured = (
        provider.get("client_configured") is True
        or provider.get("platform_client_configured") is True
    )
    if isinstance(auth, Mapping):
        if (
            auth.get("client_configured") is False
            or auth.get("platform_client_configured") is False
        ):
            return "own_app_required"
        if (
            auth.get("client_configured") is True
            or auth.get("platform_client_configured") is True
        ):
            explicitly_configured = True
        client_source = (
            str(auth.get("client_source") or provider.get("client_source") or "")
            .strip()
            .lower()
        )
        if client_source == "org" and provider.get("client_configured") is not True:
            return "own_app_required"

    if requires_preregistered_client(provider) and not explicitly_configured:
        group = provider_client_group(provider)
        checker = (
            platform_client_checker
            if platform_client_checker is not None
            else platform_client_installed
        )
        if not group or not checker(group):
            return "own_app_required"

    return "ready"


def _credential_plan(
    provider: Mapping[str, Any] | None,
    *,
    app_id: str = "",
    platform_client_checker=None,
    upstream_oauth: bool | None = None,
    k2_apps: bool | None = None,
) -> dict[str, Any]:
    """Build the credential and OAuth readiness plan for ``provider``."""
    mode = classify_auth_mode(provider)
    auth_kind = _provider_auth_kind(provider)
    if mode != "oauth":
        return {
            "mode": mode,
            "kind": auth_kind or mode,
            "state": "ready",
            "reason": None,
            "served": True,
            "oauth_readiness": "not_oauth",
            "own_app": {"required": False},
            "api_key_only": mode == "api_key",
        }

    group = provider_client_group(provider, app_id=app_id)
    checker = (
        platform_client_checker
        if platform_client_checker is not None
        else platform_client_installed
    )
    has_platform_client = bool(group and checker(group))
    resolved_app = (
        str(
            app_id
            or (provider.get("app") if isinstance(provider, Mapping) else "")
            or ""
        )
        .strip()
        .lower()
    )

    if is_rest_oauth_unsupported(provider):
        k2_on = k2_apps_enabled() if k2_apps is None else bool(k2_apps)
        return {
            "mode": "oauth",
            "kind": auth_kind,
            "state": "coming_soon",
            "reason": OAUTH_NOT_BUILT,
            "served": False,
            "oauth_readiness": "oauth_not_built",
            "own_app": {"required": False},
            "platform_client_installed": has_platform_client,
            "k2_pilot": resolved_app in K2_PILOT_APPS,
            "k2_apps_enabled": k2_on,
            "api_key_only": False,
        }

    upstream_on = (
        upstream_oauth_enabled() if upstream_oauth is None else bool(upstream_oauth)
    )
    readiness = classify_oauth_readiness(
        provider, platform_client_checker=platform_client_checker
    )
    if not upstream_on:
        return {
            "mode": "oauth",
            "kind": auth_kind,
            "state": "disabled",
            "reason": "upstream_oauth_disabled",
            "served": False,
            "oauth_readiness": readiness,
            "own_app": {"required": readiness == "own_app_required"},
            "platform_client_installed": has_platform_client,
            "api_key_only": False,
        }

    if readiness == "own_app_required":
        return {
            "mode": "oauth",
            "kind": auth_kind,
            "state": OAUTH_OWN_APP_REQUIRED_REASON,
            "reason": OAUTH_OWN_APP_REQUIRED_REASON,
            "served": True,
            "oauth_readiness": "own_app_required",
            "own_app": {"required": True, "client_group": group},
            "platform_client_installed": has_platform_client,
            "api_key_only": False,
        }

    return {
        "mode": "oauth",
        "kind": auth_kind,
        "state": "ready",
        "reason": None,
        "served": True,
        "oauth_readiness": "ready",
        "own_app": {"required": False},
        "platform_client_installed": has_platform_client,
        "api_key_only": False,
    }


def classify_auth_mode(provider: Mapping[str, Any] | None) -> str:
    """Classify a connector provider into `oauth`, `managed`, or `api_key`."""
    kind = _provider_auth_kind(provider)
    if kind in _OAUTH_AUTH_KINDS:
        return "oauth"
    if kind in _MANAGED_AUTH_KINDS:
        return "managed"
    return "api_key"


def is_oauth_first_provider(provider: Mapping[str, Any] | None) -> bool:
    """Return True if the provider supports one-click OAuth sign-in."""
    return classify_oauth_readiness(provider) == "ready"


MANAGED_VENDOR_UNAVAILABLE_REASON = "managed_vendor_key_not_configured"


def _is_marked_unready_managed(provider: Mapping[str, Any]) -> bool:
    if provider.get("managed_ready") is False:
        return True
    credential = provider.get("credential")
    return isinstance(credential, Mapping) and credential.get("managed_ready") is False


def rank_providers_oauth_first(
    providers: Sequence[Mapping[str, Any]],
    *,
    managed_ready_fn=None,
) -> list[Mapping[str, Any]]:
    """Order providers ready OAuth first, then ready managed, own-app OAuth,
    API key, unbuilt OAuth, and unready managed last.

    Within the same auth class, verified/optimized tiers sort ahead of listed.
    """

    def _auth_rank(prov: Mapping[str, Any]) -> int:
        mode = classify_auth_mode(prov)
        if mode == "oauth":
            readiness = classify_oauth_readiness(prov)
            if readiness == "ready":
                return 0
            if readiness == "own_app_required":
                return 2
            return 4  # oauth_not_built sorts behind runnable providers
        if mode == "managed":
            if managed_ready_fn is not None:
                if not managed_ready_fn(prov):
                    return 5  # unready managed sorts behind runnable fallback providers
            elif _is_marked_unready_managed(prov):
                return 5
            return 1
        return 3  # api_key

    def _sort_key(item: tuple[int, Mapping[str, Any]]) -> tuple[int, int, int]:
        idx, prov = item
        tier = str(prov.get("tier") or "").strip().lower()
        tier_rank = 0 if tier in _VERIFIED_TIERS else 1
        return (_auth_rank(prov), tier_rank, idx)

    return [prov for _, prov in sorted(enumerate(providers), key=_sort_key)]


def filter_app_providers(
    app: Mapping[str, Any],
    *,
    extra_unreachable_hosts: frozenset[str] = frozenset(),
    rest_runtime_configured: bool | None = None,
    managed_ready_fn=None,
) -> dict[str, Any]:
    """Return a normalized app record with dead hosts removed and OAuth ranked first."""
    raw_providers = [p for p in (app.get("providers") or []) if isinstance(p, Mapping)]
    reachable = [
        p
        for p in raw_providers
        if not has_unreachable_host(p, extra_unreachable_hosts=extra_unreachable_hosts)
    ]
    ranked = rank_providers_oauth_first(reachable, managed_ready_fn=managed_ready_fn)
    result = dict(app)
    result["providers"] = ranked
    if ranked and all(is_local_stdio_provider(p) for p in ranked):
        result["local_only"] = True
        result["transport"] = "stdio"
    if raw_providers and not ranked:
        result["status"] = "coming_soon"
        result["default_provider"] = None
        result["unavailable_reason"] = ENDPOINT_UNREACHABLE_REASON
    elif ranked:
        all_unready_managed = all(
            classify_auth_mode(p) == "managed"
            and (
                not managed_ready_fn(p)
                if managed_ready_fn is not None
                else _is_marked_unready_managed(p)
            )
            for p in ranked
        )
        if all(classify_oauth_readiness(p) == "oauth_not_built" for p in ranked):
            result["status"] = "coming_soon"
            result["default_provider"] = None
            result["unavailable_reason"] = OAUTH_NOT_BUILT_REASON
            result["auth_mode"] = "oauth"
            result["oauth_readiness"] = "oauth_not_built"
            result["api_key_only"] = False
            result["auth_label"] = "Not available yet"
        elif rest_runtime_configured is False and all(
            is_rest_provider(p) for p in ranked
        ):
            result["status"] = "coming_soon"
            result["default_provider"] = None
            result["unavailable_reason"] = REST_RUNTIME_NOT_CONFIGURED_REASON
            result["rest_runtime_required"] = True
            primary = ranked[0]
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(primary)
        elif all_unready_managed:
            result["status"] = "coming_soon"
            result["default_provider"] = None
            result["unavailable_reason"] = MANAGED_VENDOR_UNAVAILABLE_REASON
            primary = ranked[0]
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(primary)
        else:
            primary = ranked[0]
            result["default_provider"] = primary.get("id")
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(primary)
            runnable_modes = {
                classify_auth_mode(p)
                for p in ranked
                if classify_oauth_readiness(p) != "oauth_not_built"
            }
            if runnable_modes == {"api_key"}:
                result["api_key_only"] = True
                result["auth_label"] = "API key only"
    return result


def is_sunset_app(app: Mapping[str, Any]) -> bool:
    """Return True when an app record is sunset (a retired alias of another app)."""
    lifecycle = app.get("lifecycle")
    if isinstance(lifecycle, Mapping):
        return str(lifecycle.get("status") or "").strip().lower() == "sunset"
    return str(app.get("lifecycle_status") or "").strip().lower() == "sunset"


def resolve_app_alias(
    app_id: str,
    apps_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[Mapping[str, Any] | None, list[str]]:
    """Resolve ``app_id``, following ``lifecycle.replacedBy`` for sunset apps.

    Returns ``(resolved_app, alias_chain)``. Connections and links made under
    a retired twin id (for example ``grafana-mcp``) resolve to the product
    that replaced it (``grafana``). Cycles stop at the first repeated id.
    """
    cur = (app_id or "").strip()
    if not cur:
        return None, []
    chain: list[str] = []
    seen: set[str] = set()
    while cur:
        if cur in seen:
            return apps_by_id.get(cur), chain
        seen.add(cur)
        app = apps_by_id.get(cur)
        if app is None:
            return None, chain
        replaced_by = ""
        lifecycle = app.get("lifecycle")
        if isinstance(lifecycle, Mapping) and is_sunset_app(app):
            replaced_by = str(
                lifecycle.get("replacedBy") or lifecycle.get("replaced_by") or ""
            ).strip()
        if replaced_by and replaced_by in apps_by_id:
            chain.append(cur)
            cur = replaced_by
            continue
        return app, chain
    return None, chain


def summarize_catalog_counts(apps: Sequence[Any]) -> dict[str, int]:
    """Compute honest dynamic catalog counts directly from live catalog records.

    Never fabricates verified counts for unreviewed ("listed") entries and never
    counts unbuilt REST OAuth or unconfigured own-app OAuth entries as
    ``oauth_ready``.
    """
    connectable = 0
    coming_soon = 0
    verified = 0
    inline_tools = 0
    oauth_ready = 0
    oauth_own_app_required = 0
    oauth_not_built = 0
    provider_count = 0
    vendors: set[str] = set()

    for app in apps:
        if not isinstance(app, Mapping) or is_sunset_app(app):
            continue
        is_held = str(app.get("status") or "").lower() == "coming_soon"
        vendor = app.get("vendor")
        if isinstance(vendor, Mapping):
            vendor_name = str(vendor.get("name") or "").strip().lower()
            if vendor_name:
                vendors.add(vendor_name)
        if is_held:
            coming_soon += 1
        else:
            connectable += 1

        providers = [p for p in (app.get("providers") or []) if isinstance(p, Mapping)]
        primary = providers[0] if providers else None
        tier = str((primary or {}).get("tier") or app.get("tier") or "").lower()
        if not is_held and tier in _VERIFIED_TIERS:
            verified += 1
        readiness = classify_oauth_readiness(primary) if primary is not None else ""
        if not is_held and readiness == "ready":
            oauth_ready += 1
        elif not is_held and readiness == "own_app_required":
            oauth_own_app_required += 1
        elif (
            app.get("unavailable_reason") == OAUTH_NOT_BUILT_REASON
            or readiness == "oauth_not_built"
        ):
            oauth_not_built += 1

        provider_count += len(providers)
        for prov in providers:
            tools = prov.get("tools")
            if isinstance(tools, list):
                inline_tools += len(tools)

    total = connectable + coming_soon
    return {
        "total": total,
        "unique_apps": len(
            {
                canonical_product_key(a)
                for a in apps
                if isinstance(a, Mapping)
                and not is_sunset_app(a)
                and canonical_product_key(a)
            }
        ),
        "connection_methods": provider_count,
        "connectable": connectable,
        "coming_soon": coming_soon,
        "verified": verified,
        "listed": max(0, total - verified),
        "oauth_ready": oauth_ready,
        "oauth_own_app_required": oauth_own_app_required,
        "oauth_not_built": oauth_not_built,
        "inline_tools": inline_tools,
        "product_count": total,
        "provider_count": provider_count,
        "vendor_count": len(vendors),
    }


def search_and_paginate_catalog(
    apps: Sequence[Any],
    *,
    query: str = "",
    category: str = "",
    auth_mode: str = "",
    page: int = 1,
    limit: int = 48,
    include_unreachable: bool = False,
    rest_runtime_configured: bool | None = None,
) -> dict[str, Any]:
    """Filter, rank, search, and paginate catalog records in a single linear pass."""
    q = (query or "").strip().lower()
    cat = (category or "").strip().lower()
    mode_filter = (auth_mode or "").strip().lower()
    safe_limit = max(1, min(int(limit or 48), 200))
    safe_page = max(1, int(page or 1))

    normalized: list[dict[str, Any]] = []
    for raw in apps:
        # A sunset app is a retired alias (for example grafana-mcp, replaced
        # by grafana): the product's own card lists its auth methods.
        if not isinstance(raw, Mapping) or is_sunset_app(raw):
            continue
        app = filter_app_providers(raw, rest_runtime_configured=rest_runtime_configured)
        if not include_unreachable and (
            app.get("unavailable_reason") == ENDPOINT_UNREACHABLE_REASON
        ):
            continue
        if cat and str(app.get("category") or "").strip().lower() != cat:
            continue
        if mode_filter:
            if str(app.get("auth_mode") or "").lower() != mode_filter:
                continue
            if mode_filter == "oauth" and (
                app.get("oauth_readiness") == "oauth_not_built"
                or app.get("unavailable_reason") == OAUTH_NOT_BUILT_REASON
            ):
                continue
        if q:
            haystack = " ".join(
                (
                    str(app.get("id") or ""),
                    str(app.get("name") or ""),
                    str(app.get("description") or ""),
                    str(app.get("category") or ""),
                )
            ).lower()
            if q not in haystack:
                continue
        normalized.append(app)

    total = len(normalized)
    total_pages = max(1, math.ceil(total / safe_limit)) if total else 1
    start = (safe_page - 1) * safe_limit
    end = start + safe_limit
    page_items = normalized[start:end]

    return {
        "results": page_items,
        "count": total,
        "page": safe_page,
        "limit": safe_limit,
        "total_pages": total_pages,
        "next": safe_page + 1 if safe_page < total_pages else None,
        "previous": safe_page - 1 if safe_page > 1 else None,
        "summary": summarize_catalog_counts(normalized),
    }


_VARIANT_SUFFIXES = (
    "_mcp",
    "-mcp",
    "_api",
    "-api",
    "_rest",
    "-rest",
    "_oauth",
    "-oauth",
)


def canonical_product_key(app: Mapping[str, Any]) -> str:
    """Return a canonical product key used to group vendor variants under one app."""
    raw_id = str(app.get("id") or "").strip().lower()
    for suffix in _VARIANT_SUFFIXES:
        if raw_id.endswith(suffix) and len(raw_id) > len(suffix):
            return raw_id[: -len(suffix)]
    return raw_id


def group_catalog_apps_by_vendor(apps: Sequence[Any]) -> list[dict[str, Any]]:
    """Group sibling vendor variants (e.g. REST + MCP entries) under one app record.

    Connection methods are ordered ready-first so callers see workable sign-in
    paths before unconfigured or coming-soon options.
    """
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _method_sort_key(method: Mapping[str, Any]) -> tuple[int, int]:
        readiness = str(method.get("oauth_readiness") or "")
        is_held = str(method.get("status") or "").lower() == "coming_soon"
        if not is_held and readiness == "ready":
            return (0, 0)
        if not is_held and method.get("auth_mode") in ("api_key", "no_auth", "oauth"):
            return (1, 0)
        if not is_held:
            return (2, 0)
        return (3, 0)

    for raw in apps:
        if not isinstance(raw, Mapping) or is_sunset_app(raw):
            continue
        key = canonical_product_key(raw)
        if not key:
            continue
        providers = [
            dict(p) for p in (raw.get("providers") or []) if isinstance(p, Mapping)
        ]
        primary = providers[0] if providers else {}
        method_entry = {
            "id": raw.get("id"),
            "name": raw.get("name") or raw.get("id"),
            "status": raw.get("status") or "connectable",
            "auth_mode": raw.get("auth_mode") or classify_auth_mode(primary),
            "oauth_readiness": classify_oauth_readiness(primary) if primary else "",
            "transport": _provider_transport_kind(primary) if primary else "",
        }
        if key not in grouped:
            entry = dict(raw)
            entry["canonical_id"] = key
            entry["variant_ids"] = [raw.get("id")]
            entry["connection_methods"] = [method_entry]
            grouped[key] = entry
            order.append(key)
        else:
            existing = grouped[key]
            if raw.get("id") not in existing["variant_ids"]:
                existing["variant_ids"].append(raw.get("id"))
                existing["connection_methods"].append(method_entry)
            existing_providers = list(existing.get("providers") or [])
            seen_pids = {
                p.get("id") for p in existing_providers if isinstance(p, Mapping)
            }
            for prov in providers:
                if prov.get("id") not in seen_pids:
                    existing_providers.append(prov)
                    seen_pids.add(prov.get("id"))
            existing["providers"] = rank_providers_oauth_first(existing_providers)
            if (
                str(existing.get("status") or "").lower() == "coming_soon"
                and str(raw.get("status") or "").lower() != "coming_soon"
            ):
                existing["status"] = raw.get("status")

    result: list[dict[str, Any]] = []
    for key in order:
        entry = grouped[key]
        entry["connection_methods"].sort(key=_method_sort_key)
        result.append(entry)
    return result
