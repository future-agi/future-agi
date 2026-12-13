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

ENDPOINT_UNREACHABLE_REASON = "endpoint_unreachable"
OAUTH_NOT_BUILT_REASON = "oauth_not_built"
OAUTH_OWN_APP_REQUIRED_REASON = "registration_required"
UNVALIDATED_REST_SPEC_REASON = "unvalidated_rest_spec"

_URL_HOST_RE = re.compile(r"^https?://([^/?#]+)", re.IGNORECASE)
_VERIFIED_TIERS = frozenset({"verified", "optimized"})
_OAUTH_AUTH_KINDS = frozenset({"oauth", "oauth2", "mcp_oauth"})
_MANAGED_AUTH_KINDS = frozenset({"managed", "none", "instant"})
_REST_PROVIDER_KINDS = frozenset({"rest", "rest_mcp", "openapi_rest"})
_OAUTH_NOT_BUILT_STATES = frozenset({"oauth_not_built", "not_built", "unsupported"})
_OWN_APP_REQUIRED_STATES = frozenset(
    {"registration_required", "own_app_required", "client_required"}
)

# Representative audited hosts known to fail DNS resolution (NXDOMAIN/NODATA)
# or point at dead vendor origins. Callers can also extend via extra_hosts.
UNREACHABLE_CONNECTOR_HOSTS: frozenset[str] = frozenset(
    {
        "admin.cloud-ara.tyk.io",
        "api.acryldata.io",
        "api.acumatica.com",
        "api.ada.cx",
        "api.agiloft.com",
        "api.alation.com",
        "api.anaqua.com",
        "api.anomalo.com",
        "api.appdynamics.com",
        "api.asknicely.com",
        "api.auditboard.com",
        "api.bardeen.ai",
        "api.benchling.com",
        "api.beyondtrustcloud.com",
        "api.blackline.com",
        "api.blueprismcloud.com",
        "api.camunda.io",
        "api.chronosphere.io",
        "api.collibra.com",
        "api.coupahost.com",
        "api.cyberark.com",
        "api.dataiku.com",
        "api.delighted.com",
        "api.docebo.com",
        "api.gainsightcloud.com",
        "api.glean.com",
        "api.gooddata.com",
        "api.humanloop.com",
        "api.icertis.com",
        "api.immuta.com",
        "api.instana.io",
        "api.jitterbit.com",
        "api.kubecost.com",
        "api.lakefs.cloud",
        "moodledemo.net",
        "test.salesforce.com",
    }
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


def classify_oauth_readiness(provider: Mapping[str, Any] | None) -> str:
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
    if isinstance(auth, Mapping):
        if (
            auth.get("client_configured") is False
            or auth.get("platform_client_configured") is False
        ):
            return "own_app_required"
        client_source = (
            str(auth.get("client_source") or provider.get("client_source") or "")
            .strip()
            .lower()
        )
        if client_source == "org" and provider.get("client_configured") is not True:
            return "own_app_required"

    return "ready"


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


def rank_providers_oauth_first(
    providers: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Order providers ready OAuth first, then managed, own-app OAuth, API key,
    and unbuilt OAuth last.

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
) -> dict[str, Any]:
    """Return a normalized app record with dead hosts removed and OAuth ranked first."""
    raw_providers = [p for p in (app.get("providers") or []) if isinstance(p, Mapping)]
    reachable = [
        p
        for p in raw_providers
        if not has_unreachable_host(p, extra_unreachable_hosts=extra_unreachable_hosts)
    ]
    ranked = rank_providers_oauth_first(reachable)
    result = dict(app)
    result["providers"] = ranked
    if raw_providers and not ranked:
        result["status"] = "coming_soon"
        result["default_provider"] = None
        result["unavailable_reason"] = ENDPOINT_UNREACHABLE_REASON
    elif ranked:
        if all(classify_oauth_readiness(p) == "oauth_not_built" for p in ranked):
            result["status"] = "coming_soon"
            result["default_provider"] = None
            result["unavailable_reason"] = OAUTH_NOT_BUILT_REASON
            result["auth_mode"] = "oauth"
            result["oauth_readiness"] = "oauth_not_built"
        else:
            primary = ranked[0]
            result["default_provider"] = primary.get("id")
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(primary)
    return result


_DOUBLED_WORD_RE = re.compile(r"\b([A-Za-z]{2,})\s+\1\b", re.IGNORECASE)
_ENGLISH_DOUBLED_WORDS = frozenset({"that", "had", "is", "in", "to"})


def is_sunset_app(app: Mapping[str, Any]) -> bool:
    """Return True when an app has been sunset into a canonical replacement."""
    lifecycle = app.get("lifecycle")
    if isinstance(lifecycle, Mapping):
        return str(lifecycle.get("status") or "").strip().lower() == "sunset"
    return str(app.get("lifecycle_status") or "").strip().lower() == "sunset"


def resolve_app_alias(
    app_id: str,
    apps_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[Mapping[str, Any] | None, list[str]]:
    """Resolve ``app_id``, following ``lifecycle.replacedBy`` for sunset twins.

    Returns ``(resolved_app, alias_chain)`` with cycle protection so existing
    connections created under retired twin IDs (for example ``grafana-mcp``)
    continue to resolve to their canonical app (``grafana``).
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
        lifecycle = app.get("lifecycle")
        replaced_by = ""
        if isinstance(lifecycle, Mapping):
            if str(lifecycle.get("status") or "").strip().lower() == "sunset":
                replaced_by = str(
                    lifecycle.get("replacedBy") or lifecycle.get("replaced_by") or ""
                ).strip()
        if replaced_by and replaced_by in apps_by_id:
            chain.append(cur)
            cur = replaced_by
            continue
        return app, chain
    return None, chain


def _is_likely_html_docs_url(raw_url: str | None) -> bool:
    """Return True if ``raw_url`` looks like a docs site root or HTML page."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False
    cleaned = raw_url.strip()
    if "://" not in cleaned:
        return False
    after_scheme = cleaned.split("://", 1)[1]
    if "?" in after_scheme:
        path_part, query_part = after_scheme.split("?", 1)
    else:
        path_part, query_part = after_scheme, ""
    if "/" not in path_part:
        return not query_part
    path = "/" + path_part.split("/", 1)[1]
    lowered = path.lower().strip()
    if lowered.endswith((".html", ".htm")):
        return True
    return lowered in ("", "/") and not query_part


def _has_template_doubled_word(text: str | None) -> bool:
    if not isinstance(text, str) or not text:
        return False
    for match in _DOUBLED_WORD_RE.finditer(text):
        if match.group(1).lower() not in _ENGLISH_DOUBLED_WORDS:
            return True
    return False


def is_unvalidated_rest_provider(provider: Mapping[str, Any]) -> bool:
    """Return True if a REST provider lacks a machine-readable spec or reviewed tools.

    Catches template-generated long-tail REST providers whose ``upstream.spec.url``
    is a bare docs root / HTML page or whose inline tool titles repeat words
    (e.g. ``"List Abacum abacum datasets"``). Verified/optimized providers with
    reviewed ``tools.yaml`` or spec fixtures are always allowed.
    """
    kind = str(provider.get("kind") or "").strip().lower()
    if kind not in _REST_PROVIDER_KINDS:
        return False
    quality = provider.get("quality")
    tier = ""
    if isinstance(quality, Mapping):
        tier = str(quality.get("tier") or "").strip().lower()
    if not tier:
        tier = str(provider.get("tier") or "").strip().lower()
    if tier in _VERIFIED_TIERS:
        return False
    upstream = provider.get("upstream")
    if isinstance(upstream, Mapping):
        spec = upstream.get("spec")
        if isinstance(spec, Mapping) and _is_likely_html_docs_url(spec.get("url")):
            return True
    tools = provider.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, Mapping) and _has_template_doubled_word(
                tool.get("title")
            ):
                return True
    return False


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
            vname = str(vendor.get("name") or "").strip().lower()
            if vname:
                vendors.add(vname)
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
) -> dict[str, Any]:
    """Filter, rank, search, and paginate catalog records in a single linear pass."""
    q = (query or "").strip().lower()
    cat = (category or "").strip().lower()
    mode_filter = (auth_mode or "").strip().lower()
    safe_limit = max(1, min(int(limit or 48), 200))
    safe_page = max(1, int(page or 1))

    normalized: list[dict[str, Any]] = []
    for raw in apps:
        if not isinstance(raw, Mapping) or is_sunset_app(raw):
            continue
        app = filter_app_providers(raw)
        if not include_unreachable and (
            app.get("unavailable_reason") == ENDPOINT_UNREACHABLE_REASON
        ):
            continue
        if cat and str(app.get("category") or "").strip().lower() != cat:
            continue
        if mode_filter and str(app.get("auth_mode") or "").lower() != mode_filter:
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
