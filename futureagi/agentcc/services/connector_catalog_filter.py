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

from agentcc.mcp_features import (
    dcr_one_click_enabled,
    k2_apps_enabled,
    upstream_oauth_enabled,
)
from agentcc.services.connector_oauth_readiness import (
    K2_PILOT_APPS,
    oauth2_registration_modes,
    provider_client_group,
    provider_platform_client_installed,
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

TASK_INTENT_SLUGS: tuple[str, ...] = (
    "send_email",
    "create_issue",
    "read_messages",
    "schedule_meeting",
    "search_web",
    "update_crm",
    "write_doc",
    "query_data",
    "generate_media",
)

_APP_TASK_INTENTS: dict[str, tuple[str, ...]] = {
    # Email
    "gmail": ("send_email",),
    "microsoft-outlook": ("send_email", "schedule_meeting"),
    "outlook": ("send_email", "schedule_meeting"),
    "resend": ("send_email",),
    "sendgrid": ("send_email",),
    "postmark": ("send_email",),
    "mailgun": ("send_email",),
    "agentmail": ("send_email",),
    "front": ("send_email", "read_messages"),
    "fastmail": ("send_email",),
    "brevo": ("send_email",),
    "mailchimp": ("send_email",),
    "loops": ("send_email",),
    # Issues & engineering workflows
    "linear": ("create_issue",),
    "jira": ("create_issue",),
    "atlassian": ("create_issue", "write_doc"),
    "github": ("create_issue",),
    "gitlab": ("create_issue",),
    "bitbucket": ("create_issue",),
    "asana": ("create_issue",),
    "clickup": ("create_issue",),
    "trello": ("create_issue",),
    "monday": ("create_issue",),
    "shortcut": ("create_issue",),
    "sentry": ("create_issue", "query_data"),
    "todoist": ("create_issue",),
    "basecamp": ("create_issue",),
    "height": ("create_issue",),
    "plane": ("create_issue",),
    "pagerduty": ("create_issue",),
    # Messaging & team chat
    "slack": ("read_messages",),
    "microsoft-teams": ("read_messages", "schedule_meeting"),
    "teams": ("read_messages", "schedule_meeting"),
    "discord": ("read_messages",),
    "intercom": ("read_messages", "update_crm"),
    "telegram": ("read_messages",),
    "whatsapp": ("read_messages",),
    "whatsapp-business": ("read_messages",),
    "mattermost": ("read_messages",),
    "twilio": ("read_messages",),
    "webex": ("read_messages", "schedule_meeting"),
    # Meetings & calendar
    "google-calendar": ("schedule_meeting",),
    "calendly": ("schedule_meeting",),
    "cal-com": ("schedule_meeting",),
    "calcom": ("schedule_meeting",),
    "google-meet": ("schedule_meeting",),
    "zoom": ("schedule_meeting", "read_messages"),
    "granola": ("schedule_meeting", "write_doc"),
    "fathom": ("schedule_meeting",),
    "fireflies": ("schedule_meeting",),
    "grain": ("schedule_meeting",),
    # Web search, research & scraping
    "perplexity": ("search_web",),
    "firecrawl": ("search_web",),
    "exa": ("search_web",),
    "tavily": ("search_web",),
    "serpapi": ("search_web",),
    "serper": ("search_web",),
    "brave-search": ("search_web",),
    "jina-ai": ("search_web",),
    "jina": ("search_web",),
    "apify": ("search_web",),
    "brightdata": ("search_web",),
    "browserbase": ("search_web",),
    "scrapegraphai": ("search_web",),
    "scrapingbee": ("search_web",),
    "you-com": ("search_web",),
    "parallel-search": ("search_web",),
    "parallel-task": ("search_web",),
    "diffbot": ("search_web",),
    "kagi": ("search_web",),
    "linkup": ("search_web",),
    "zenrows": ("search_web",),
    "spider-cloud": ("search_web",),
    "valyu": ("search_web",),
    "context7": ("search_web",),
    "deepwiki": ("search_web",),
    "aws-knowledge-mcp": ("search_web",),
    "cloudflare-docs-mcp": ("search_web",),
    "openalex": ("search_web",),
    "arxiv": ("search_web",),
    "wikipedia": ("search_web",),
    "hackernews": ("search_web",),
    "pubmed": ("search_web",),
    "microsoft-learn": ("search_web",),
    "astro-docs-mcp": ("search_web",),
    "svelte-docs-mcp": ("search_web",),
    "huggingface-mcp": ("search_web", "query_data"),
    "world-bank": ("query_data",),
    "wikidata": ("search_web",),
    "crossref": ("search_web",),
    "frankfurter-fx": ("query_data",),
    "rest-countries": ("query_data",),
    "usgs-earthquakes": ("query_data",),
    "nws-weather": ("query_data",),
    "crates-io": ("search_web",),
    "osv-vulns": ("query_data", "create_issue"),
    "semgrep": ("create_issue", "query_data"),
    # CRM, sales & commerce
    "hubspot": ("update_crm",),
    "salesforce": ("update_crm",),
    "pipedrive": ("update_crm",),
    "attio": ("update_crm",),
    "close": ("update_crm",),
    "zendesk": ("update_crm", "read_messages"),
    "freshdesk": ("update_crm",),
    "stripe": ("update_crm",),
    "apollo": ("update_crm", "search_web"),
    "hunter": ("update_crm", "search_web"),
    "peopledatalabs": ("update_crm", "search_web"),
    "clay": ("update_crm",),
    "shopify": ("update_crm",),
    "paypal": ("update_crm",),
    "square": ("update_crm",),
    "xero": ("update_crm",),
    "gong": ("update_crm", "schedule_meeting"),
    "capsule-crm": ("update_crm",),
    "ramp": ("update_crm",),
    "mercury": ("update_crm",),
    # Docs, knowledge & storage
    "notion": ("write_doc",),
    "confluence": ("write_doc",),
    "google-docs": ("write_doc",),
    "google-drive": ("write_doc",),
    "google-sheets": ("write_doc", "query_data"),
    "google-slides": ("write_doc",),
    "dropbox": ("write_doc",),
    "box": ("write_doc",),
    "airtable": ("write_doc", "query_data"),
    "coda": ("write_doc",),
    "miro": ("write_doc",),
    "figma": ("write_doc",),
    "webflow": ("write_doc",),
    "sanity": ("write_doc",),
    "microsoft-onedrive": ("write_doc",),
    "microsoft-sharepoint": ("write_doc",),
    "microsoft-excel": ("write_doc", "query_data"),
    "docusign": ("write_doc",),
    # Data, analytics & cloud infra
    "google-bigquery": ("query_data",),
    "bigquery": ("query_data",),
    "supabase": ("query_data",),
    "neon": ("query_data",),
    "postgres": ("query_data",),
    "postgresql": ("query_data",),
    "snowflake": ("query_data",),
    "databricks": ("query_data",),
    "posthog": ("query_data",),
    "mixpanel": ("query_data",),
    "grafana": ("query_data",),
    "honeycomb": ("query_data",),
    "datadog": ("query_data",),
    "cloudflare": ("query_data",),
    "vercel": ("query_data",),
    "netlify": ("query_data",),
    "railway": ("query_data",),
    "prisma": ("query_data",),
    "planetscale": ("query_data",),
    "upstash": ("query_data",),
    "statsig": ("query_data",),
    "launchdarkly": ("query_data",),
    "alphavantage": ("query_data",),
    "finnhub": ("query_data",),
    "twelvedata": ("query_data",),
    "coingecko": ("query_data",),
    "etherscan": ("query_data",),
    "google-analytics": ("query_data",),
    # Audio, media & AI generation
    "elevenlabs": ("generate_media",),
    "deepgram": ("generate_media",),
    "fal-ai": ("generate_media",),
    "higgsfield": ("generate_media",),
    "luma-labs": ("generate_media",),
    "canva": ("generate_media", "write_doc"),
    "photoroom": ("generate_media",),
    "openai": ("generate_media",),
    "gemini": ("generate_media",),
    "mistral": ("generate_media",),
    "deepseek": ("generate_media",),
    "openrouter": ("generate_media",),
    "minimax": ("generate_media",),
    "cohere": ("generate_media",),
    "groq": ("generate_media",),
    "replicate": ("generate_media",),
    "spotify": ("generate_media",),
    "youtube": ("generate_media",),
}

_CATEGORY_TO_INTENTS: dict[str, tuple[str, ...]] = {
    "email": ("send_email",),
    "project-management": ("create_issue",),
    "issue-tracking": ("create_issue",),
    "developer": ("create_issue",),
    "developer-tools": ("create_issue",),
    "communication": ("read_messages",),
    "messaging": ("read_messages",),
    "chat": ("read_messages",),
    "meetings": ("schedule_meeting",),
    "calendar": ("schedule_meeting",),
    "scheduling": ("schedule_meeting",),
    "web-search": ("search_web",),
    "web-scraping": ("search_web",),
    "research": ("search_web",),
    "search": ("search_web",),
    "crm": ("update_crm",),
    "sales": ("update_crm",),
    "ecommerce": ("update_crm",),
    "payments": ("update_crm",),
    "billing": ("update_crm",),
    "customer-support": ("update_crm", "read_messages"),
    "knowledge-base": ("write_doc",),
    "docs": ("write_doc",),
    "documentation": ("write_doc",),
    "storage": ("write_doc",),
    "design": ("write_doc",),
    "productivity": ("write_doc",),
    "data": ("query_data",),
    "analytics": ("query_data",),
    "observability": ("query_data",),
    "databases": ("query_data",),
    "database": ("query_data",),
    "cloud": ("query_data",),
    "finance": ("query_data",),
    "audio": ("generate_media",),
    "video": ("generate_media",),
    "media": ("generate_media",),
    "image-generation": ("generate_media",),
    "ai": ("generate_media",),
}

POPULAR_CONNECTOR_IDS: tuple[str, ...] = (
    "gmail",
    "github",
    "slack",
    "google-calendar",
    "notion",
    "linear",
    "hubspot",
    "salesforce",
    "google-drive",
    "google-sheets",
    "google-docs",
    "atlassian",
    "jira",
    "figma",
    "stripe",
    "sentry",
    "supabase",
    "posthog",
    "cloudflare",
    "vercel",
    "perplexity",
    "firecrawl",
    "tavily",
    "exa",
    "serpapi",
    "elevenlabs",
    "deepgram",
    "apify",
    "jina-ai",
    "brave-search",
    "asana",
    "dropbox",
    "box",
    "zoom",
    "intercom",
    "airtable",
    "neon",
    "netlify",
    "railway",
    "prisma",
    "confluence",
    "calendly",
    "cal-com",
    "miro",
    "clickup",
    "trello",
    "monday",
    "pipedrive",
    "zendesk",
    "discord",
    "microsoft-outlook",
    "microsoft-teams",
    "google-bigquery",
    "google-slides",
    "google-meet",
    "shopify",
    "snowflake",
    "datadog",
    "grafana",
    "honeycomb",
    "webflow",
    "todoist",
    "granola",
    "fathom",
    "fireflies",
    "mixpanel",
    "deepwiki",
    "context7",
    "aws-knowledge-mcp",
    "cloudflare-docs-mcp",
    "serper",
)

POPULAR_CONNECTOR_RANK: dict[str, int] = {
    app_id: idx for idx, app_id in enumerate(POPULAR_CONNECTOR_IDS)
}
_UNRANKED_POPULAR = len(POPULAR_CONNECTOR_IDS) + 1000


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
    auth = provider.get("auth")
    explicit_auth = (
        str(auth.get("kind") or "").strip().lower() if isinstance(auth, Mapping) else ""
    )
    if explicit_auth == "none":
        return "none"
    cred = provider.get("credential")
    raw = (
        (cred.get("kind") if isinstance(cred, Mapping) else None)
        or explicit_auth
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


def is_rest_oauth_unsupported(
    provider: Mapping[str, Any] | None,
    *,
    clients: Mapping[str, Any] | None = None,
) -> bool:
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
        if (
            provider.get("oauth_supported") is True
            or provider.get("oauth_flow_built") is True
        ):
            return False
        # A declared OAuth pilot is served by the K2 runtime even when no
        # FutureAGI platform client is installed. In that case readiness is
        # own_app_required, so the catalog remains usable for BYO org OAuth.
        from agentcc.services import connector_k2

        app_id = str(provider.get("app") or "").strip().lower()
        if (
            connector_k2.DECLARED_PILOTS.get(app_id) == provider.get("id")
            and provider.get("id") == connector_k2.PROVIDER_ID
        ):
            return False
        if _is_ready_k2_rest_oauth(provider, clients=clients):
            return False
        return True
    return False


def _is_ready_k2_rest_oauth(
    provider: Mapping[str, Any] | None,
    *,
    platform_client_checker=None,
    clients: Mapping[str, Any] | None = None,
    rest_runtime_configured: bool | None = None,
    k2_apps: bool | None = None,
) -> bool:
    """Return True when a REST OAuth2 provider is enabled by K2 + platform client."""
    if not isinstance(provider, Mapping) or not is_rest_provider(provider):
        return False
    k2_on = k2_apps_enabled() if k2_apps is None else bool(k2_apps)
    if not k2_on:
        return False
    if rest_runtime_configured is False:
        return False
    app_id = str(provider.get("app") or "").strip().lower()
    from agentcc.services import connector_k2
    from agentcc.services import microsoft_connect_gate as microsoft

    if microsoft.blocked(provider, app_id=app_id):
        return False
    gateway = provider.get("x-gateway")
    enablement = (
        gateway.get("connectionEnablement") if isinstance(gateway, Mapping) else None
    )
    if not (isinstance(enablement, Mapping) and enablement.get("enabled") is True):
        return False
    auth = provider.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    sources = oauth2.get("clientSources") if isinstance(oauth2, Mapping) else None
    if isinstance(sources, list) and sources and "platform" not in sources:
        return False
    if microsoft.is_microsoft(provider, app_id=app_id) and (
        not isinstance(sources, list) or "platform" not in sources
    ):
        return False

    if rest_runtime_configured is None and (
        connector_k2.rest_runtime_url() is None and connector_k2.runtime_url() is None
    ):
        return False
    return provider_platform_client_installed(
        provider,
        app_id=app_id,
        checker=platform_client_checker,
        clients=clients,
    )


def classify_oauth_readiness(
    provider: Mapping[str, Any] | None,
    *,
    platform_client_checker=None,
    clients: Mapping[str, Any] | None = None,
) -> str:
    """Return honest OAuth readiness for ``provider``.

    One of: ``"ready"``, ``"own_app_required"``, ``"oauth_not_built"``, or
    ``"not_oauth"``.
    """
    if not isinstance(provider, Mapping):
        return "not_oauth"
    if _provider_auth_kind(provider) not in _OAUTH_AUTH_KINDS:
        return "not_oauth"
    if is_rest_oauth_unsupported(provider, clients=clients):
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
        app_id = str(provider.get("app") or "").strip().lower()
        if not provider_platform_client_installed(
            provider,
            app_id=app_id,
            checker=platform_client_checker,
            clients=clients,
        ):
            return "own_app_required"

    return "ready"


def _credential_plan(
    provider: Mapping[str, Any] | None,
    *,
    app_id: str = "",
    platform_client_checker=None,
    clients: Mapping[str, Any] | None = None,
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
    has_platform_client = provider_platform_client_installed(
        provider,
        app_id=app_id,
        checker=platform_client_checker,
        clients=clients,
    )
    resolved_app = (
        str(
            app_id
            or (provider.get("app") if isinstance(provider, Mapping) else "")
            or ""
        )
        .strip()
        .lower()
    )

    if is_rest_oauth_unsupported(provider, clients=clients):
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
        provider, platform_client_checker=platform_client_checker, clients=clients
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


_TEMPLATE_VAR_NAME_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")


def _provider_has_required_url_variables(provider: Mapping[str, Any] | None) -> bool:
    """Return True when ``provider`` requires user-supplied URL variables without defaults."""
    if not isinstance(provider, Mapping):
        return False
    transport = provider.get("transport")
    url_template = ""
    raw_vars: Mapping[str, Any] = {}
    if isinstance(transport, Mapping):
        url_template = str(transport.get("url") or "")
        if isinstance(transport.get("urlVariables"), Mapping):
            raw_vars = transport["urlVariables"]
    if not url_template:
        url_template = str(provider.get("url_template") or provider.get("url") or "")
    auth = provider.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    if not raw_vars and isinstance(oauth2, Mapping):
        if isinstance(oauth2.get("urlVariables"), Mapping):
            raw_vars = oauth2["urlVariables"]

    referenced = {
        name
        for name in _TEMPLATE_VAR_NAME_RE.findall(url_template)
        if name.lower() != "connectorshost"
    }
    if isinstance(oauth2, Mapping):
        for ep_key in ("authorizeUrl", "tokenUrl"):
            ep = oauth2.get(ep_key)
            if isinstance(ep, str):
                referenced.update(_TEMPLATE_VAR_NAME_RE.findall(ep))
        rev = oauth2.get("revocation")
        if isinstance(rev, Mapping) and isinstance(rev.get("url"), str):
            referenced.update(_TEMPLATE_VAR_NAME_RE.findall(rev["url"]))

    all_names = referenced | {
        k for k in raw_vars if isinstance(k, str) and k.lower() != "connectorshost"
    }
    for name in all_names:
        raw_spec = raw_vars.get(name)
        spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
        default = spec.get("default")
        if not (isinstance(default, str) and default.strip()):
            return True
    return False


def _provider_supports_dcr_or_cimd(provider: Mapping[str, Any] | None) -> bool:
    if not isinstance(provider, Mapping):
        return False
    auth = provider.get("auth")
    raw_auth_kind = (
        str(auth.get("kind") or "").strip().lower() if isinstance(auth, Mapping) else ""
    )
    auth_kind = _provider_auth_kind(provider)
    if raw_auth_kind == "mcp_oauth" or auth_kind == "mcp_oauth":
        return True
    if raw_auth_kind in _OAUTH_AUTH_KINDS or auth_kind in _OAUTH_AUTH_KINDS:
        modes = set(oauth2_registration_modes(provider))
        return bool(modes & {"dcr", "cimd"})
    return False


ONE_CLICK_MODE_PRIORITY: Mapping[str, int] = {
    "instant": 0,
    "no_auth": 1,
    "oauth_platform": 2,
    "oauth_dcr": 3,
}


def classify_one_click_mode(
    app_id: str,
    provider: Mapping[str, Any] | None,
    *,
    rest_runtime_configured: bool | None = None,
    platform_client_checker=None,
    clients: Mapping[str, Any] | None = None,
    upstream_oauth: bool | None = None,
    dcr_enabled: bool | None = None,
    k2_apps: bool | None = None,
) -> str | None:
    """Return the truthful 1-click mode for a single provider, or ``None``.

    Modes:
    - ``"oauth_platform"``: Future AGI platform OAuth client installed (1-click redirect)
    - ``"oauth_dcr"``: DCR/CIMD Vendor MCP with DCR 1-click enabled (1-click redirect)
    - ``"instant"``: Managed vendor connector with platform key & channel ready
    - ``"no_auth"``: Zero-auth public MCP / API (1-click enable)
    """
    if not isinstance(provider, Mapping):
        return None
    if is_local_stdio_provider(provider) or has_unreachable_host(provider):
        return None
    if rest_runtime_configured is False and is_rest_provider(provider):
        return None
    if _provider_has_required_url_variables(provider):
        return None

    auth_kind = _provider_auth_kind(provider)
    if auth_kind == "none":
        return "no_auth"

    if auth_kind in ("managed", "managed_vendor", "instant"):
        if _is_marked_unready_managed(provider):
            return None
        if provider.get("managed_ready") is True:
            return "instant"
        cred = provider.get("credential")
        if isinstance(cred, Mapping) and cred.get("managed_ready") is True:
            return "instant"
        from agentcc.services import managed_connector_catalog as managed_catalog

        if managed_catalog.is_managed_provider_ready(
            app_id, provider, rest_runtime_configured=rest_runtime_configured
        ):
            return "instant"
        return None

    if auth_kind in _OAUTH_AUTH_KINDS:
        from agentcc.services import microsoft_connect_gate as microsoft

        if microsoft.blocked(provider, app_id=app_id):
            return None
        raw_auth = provider.get("auth")
        # Served cards carry an annotated ``credential.kind = "oauth"``, which
        # ``_provider_auth_kind`` prefers, so the approval guards below read the
        # kind the catalog declares.
        declared_kind = (
            str(raw_auth.get("kind") or "").strip().lower()
            if isinstance(raw_auth, Mapping)
            else ""
        ) or auth_kind
        approval = (
            raw_auth.get("clientApproval") if isinstance(raw_auth, Mapping) else None
        )
        pending_client_approval = (
            isinstance(approval, Mapping)
            and approval.get("required") is True
            and not approval.get("approvedAt")
        )
        if declared_kind == "mcp_oauth" and pending_client_approval:
            return None
        upstream_on = (
            upstream_oauth_enabled() if upstream_oauth is None else bool(upstream_oauth)
        )
        if not upstream_on:
            return None
        if is_rest_provider(provider):
            if (
                provider.get("oauth_supported") is True
                or provider.get("oauth_flow_built") is True
                or _is_ready_k2_rest_oauth(
                    provider,
                    platform_client_checker=platform_client_checker,
                    clients=clients,
                    rest_runtime_configured=rest_runtime_configured,
                    k2_apps=k2_apps,
                )
            ):
                return "oauth_platform"
            return None

        oauth2_spec = raw_auth.get("oauth2") if isinstance(raw_auth, Mapping) else None
        client_sources = (
            oauth2_spec.get("clientSources")
            if isinstance(oauth2_spec, Mapping)
            else None
        ) or []
        reg_modes = (
            oauth2_spec.get("registration")
            if isinstance(oauth2_spec, Mapping)
            else None
        ) or []
        platform_allowed_by_manifest = (
            not client_sources or "platform" in client_sources
        ) and (
            not pending_client_approval
            or declared_kind != "oauth2"
            or not reg_modes
            or "preregistered" in reg_modes
        )
        has_platform = platform_allowed_by_manifest and (
            provider_platform_client_installed(
                provider,
                app_id=app_id,
                checker=platform_client_checker,
                clients=clients,
            )
            or provider.get("platform_client_configured") is True
        )
        is_dcr = _provider_supports_dcr_or_cimd(provider)
        dcr_on = dcr_one_click_enabled() if dcr_enabled is None else bool(dcr_enabled)

        if has_platform and (requires_preregistered_client(provider) or not is_dcr):
            return "oauth_platform"
        if is_dcr:
            if dcr_on and not pending_client_approval:
                return "oauth_dcr"
            if has_platform:
                return "oauth_platform"
            return None
        if has_platform:
            return "oauth_platform"
        return None

    return None


def _app_categories(app: Mapping[str, Any]) -> list[str]:
    cats: list[str] = []
    single = app.get("category")
    if isinstance(single, str) and single.strip():
        cats.append(single.strip().lower())
    raw_multi = app.get("categories")
    if isinstance(raw_multi, (list, tuple)):
        for item in raw_multi:
            if isinstance(item, str) and item.strip():
                low = item.strip().lower()
                if low not in cats:
                    cats.append(low)
    return cats


def classify_task_intents(app: Mapping[str, Any]) -> list[str]:
    """Return canonical task-intent slugs for a catalog app card."""
    existing = app.get("task_intents")
    if isinstance(existing, (list, tuple)) and existing:
        valid = [str(s) for s in existing if str(s) in TASK_INTENT_SLUGS]
        if valid:
            return valid

    app_id = str(app.get("id") or "").strip().lower()
    canonical = canonical_product_key(app)
    intents: list[str] = []
    for key in (app_id, canonical):
        for slug in _APP_TASK_INTENTS.get(key, ()):
            if slug not in intents:
                intents.append(slug)

    for cat in _app_categories(app):
        for slug in _CATEGORY_TO_INTENTS.get(cat, ()):
            if slug not in intents:
                intents.append(slug)

    if not intents:
        raw_tags = app.get("tags")
        tags = (
            [str(t).strip().lower() for t in raw_tags if isinstance(t, str)]
            if isinstance(raw_tags, (list, tuple))
            else []
        )
        for tag in tags:
            for slug in _CATEGORY_TO_INTENTS.get(tag, ()):
                if slug not in intents:
                    intents.append(slug)
    return intents


def app_has_triggers(app: Mapping[str, Any]) -> bool:
    """Return True when the app or any active provider declares triggers."""
    if app.get("has_triggers") is True or bool(app.get("triggers")):
        return True
    for prov in app.get("providers") or ():
        if isinstance(prov, Mapping) and bool(prov.get("triggers")):
            return True
    return False


def enrich_app_one_click(
    app: Mapping[str, Any],
    *,
    rest_runtime_configured: bool | None = None,
    platform_client_checker=None,
    clients: Mapping[str, Any] | None = None,
    upstream_oauth: bool | None = None,
    dcr_enabled: bool | None = None,
    k2_apps: bool | None = None,
) -> dict[str, Any]:
    """Attach 1-click metadata, quick-connect URL, intents, and trigger flag to an app card."""
    result = dict(app)
    app_id = str(result.get("id") or "").strip()
    providers = [p for p in (result.get("providers") or []) if isinstance(p, Mapping)]
    is_held = str(result.get("status") or "").strip().lower() == "coming_soon"

    best_mode: str | None = None
    best_rank = 99
    has_instant = False
    has_one_click_oauth = False
    enriched_providers: list[dict[str, Any]] = []
    for prov in providers:
        prov_out = dict(prov)
        if not is_held:
            mode = classify_one_click_mode(
                app_id,
                prov,
                rest_runtime_configured=rest_runtime_configured,
                platform_client_checker=platform_client_checker,
                clients=clients,
                upstream_oauth=upstream_oauth,
                dcr_enabled=dcr_enabled,
                k2_apps=k2_apps,
            )
            if mode is not None:
                rank = ONE_CLICK_MODE_PRIORITY.get(mode, 98)
                if rank < best_rank:
                    best_mode = mode
                    best_rank = rank
                if mode in ("instant", "no_auth"):
                    has_instant = True
                if mode in ("oauth_dcr", "oauth_platform"):
                    existing_connect = prov_out.get("connect")
                    connect: dict[str, Any] = (
                        dict(existing_connect)
                        if isinstance(existing_connect, Mapping)
                        else {}
                    )
                    own_app = connect.get("own_app")
                    own_app_required = (
                        isinstance(own_app, Mapping) and own_app.get("required") is True
                    )
                    existing_state = str(connect.get("state") or "").strip().lower()
                    if (
                        connect.get("served") is not False
                        and not own_app_required
                        and existing_state != "registration_required"
                    ):
                        has_one_click_oauth = True
                        connect["served"] = True
                        connect["state"] = "ready"
                        connect["one_click_ready"] = True
                        connect.setdefault(
                            "registration",
                            "dcr" if mode == "oauth_dcr" else "platform",
                        )
                        prov_out["connect"] = connect
                        prov_out["one_click_ready"] = True
        enriched_providers.append(prov_out)

    if providers:
        result["providers"] = enriched_providers
    if has_one_click_oauth:
        result["supports_one_click_oauth"] = True
    result["one_click"] = best_mode is not None
    result["one_click_mode"] = best_mode
    result["instant"] = has_instant or best_mode in ("instant", "no_auth")
    result["quick_connect_url"] = (
        f"/agentcc/connectors/apps/{app_id}/quick-connect/" if app_id else ""
    )
    result["task_intents"] = classify_task_intents(result)
    result["has_triggers"] = app_has_triggers(result)
    return result


def _provider_tool_count(provider: Mapping[str, Any]) -> int:
    tools = provider.get("tools")
    if isinstance(tools, list):
        return len(tools)
    if isinstance(tools, Mapping):
        items = tools.get("items")
        if isinstance(items, list):
            return len(items)
    return 0


def _app_inline_tool_count(app: Mapping[str, Any]) -> int:
    total = 0
    for prov in app.get("providers") or ():
        if isinstance(prov, Mapping):
            total = max(total, _provider_tool_count(prov))
    raw_count = app.get("tool_count")
    if isinstance(raw_count, int) and raw_count > total:
        total = raw_count
    return total


def sort_catalog_apps(
    apps: Sequence[dict[str, Any]],
    *,
    sort: str = "popular",
) -> list[dict[str, Any]]:
    """Sort catalog apps for browse/discovery.

    Default ``popular`` / ``recommended`` order ranks:
    Connected -> 1-Click OAuth (Popular) -> 1-Click OAuth -> Instant -> No-Auth
    -> Own-App OAuth -> API Key -> Local-Only / Coming Soon.
    """
    mode = (sort or "popular").strip().lower()
    if mode in ("alpha", "a_z", "name"):
        return sorted(
            apps,
            key=lambda a: (
                str(a.get("name") or a.get("id") or "").lower(),
                str(a.get("id") or "").lower(),
            ),
        )
    if mode == "most_tools":
        return sorted(
            apps,
            key=lambda a: (
                0 if a.get("connected") else 1,
                -_app_inline_tool_count(a),
                POPULAR_CONNECTOR_RANK.get(
                    str(a.get("id") or "").lower(), _UNRANKED_POPULAR
                ),
                str(a.get("name") or a.get("id") or "").lower(),
            ),
        )

    def _bucket(app: Mapping[str, Any]) -> int:
        if str(app.get("status") or "").lower() == "coming_soon":
            return 8
        if app.get("local_only") is True:
            return 7
        app_id = str(app.get("id") or "").lower()
        is_pop = app_id in POPULAR_CONNECTOR_RANK
        oc_mode = app.get("one_click_mode")
        if oc_mode in ("oauth_platform", "oauth_dcr"):
            return 0 if is_pop else 1
        if oc_mode == "instant" or app.get("instant") is True and oc_mode != "no_auth":
            return 2
        if oc_mode == "no_auth":
            return 3
        if (
            app.get("auth_mode") == "oauth"
            and app.get("oauth_readiness") != "oauth_not_built"
        ):
            return 4
        if is_pop:
            return 5
        return 6

    def _is_verified(app: Mapping[str, Any]) -> bool:
        tier = str(app.get("tier") or "").strip().lower()
        if tier in _VERIFIED_TIERS:
            return True
        providers = app.get("providers") or []
        if providers and isinstance(providers[0], Mapping):
            ptier = str(providers[0].get("tier") or "").strip().lower()
            if ptier in _VERIFIED_TIERS:
                return True
        return False

    return sorted(
        apps,
        key=lambda a: (
            0 if a.get("connected") else 1,
            _bucket(a),
            POPULAR_CONNECTOR_RANK.get(
                str(a.get("id") or "").lower(), _UNRANKED_POPULAR
            ),
            0 if _is_verified(a) else 1,
            str(a.get("name") or a.get("id") or "").lower(),
        ),
    )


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
    clients: Mapping[str, Any] | None = None,
) -> list[Mapping[str, Any]]:
    """Order providers ready OAuth first, then ready managed, own-app OAuth,
    API key, unbuilt OAuth, and unready managed last.

    Within the same auth class, verified/optimized tiers sort ahead of listed.
    """

    def _auth_rank(prov: Mapping[str, Any]) -> int:
        mode = classify_auth_mode(prov)
        if mode == "oauth":
            readiness = classify_oauth_readiness(prov, clients=clients)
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
    clients: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a normalized app record with dead hosts removed and OAuth ranked first."""
    raw_providers = [p for p in (app.get("providers") or []) if isinstance(p, Mapping)]
    reachable = [
        p
        for p in raw_providers
        if not has_unreachable_host(p, extra_unreachable_hosts=extra_unreachable_hosts)
    ]
    ranked = rank_providers_oauth_first(
        reachable, managed_ready_fn=managed_ready_fn, clients=clients
    )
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
        if all(
            classify_oauth_readiness(p, clients=clients) == "oauth_not_built"
            for p in ranked
        ):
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
            result["oauth_readiness"] = classify_oauth_readiness(
                primary, clients=clients
            )
        elif all_unready_managed:
            result["status"] = "coming_soon"
            result["default_provider"] = None
            result["unavailable_reason"] = MANAGED_VENDOR_UNAVAILABLE_REASON
            primary = ranked[0]
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(
                primary, clients=clients
            )
        else:
            primary = ranked[0]
            result["default_provider"] = primary.get("id")
            result["auth_mode"] = classify_auth_mode(primary)
            result["oauth_readiness"] = classify_oauth_readiness(
                primary, clients=clients
            )
            runnable_modes = {
                classify_auth_mode(p)
                for p in ranked
                if classify_oauth_readiness(p, clients=clients) != "oauth_not_built"
            }
            if runnable_modes == {"api_key"}:
                result["api_key_only"] = True
                result["auth_label"] = "API key only"
            from agentcc.services import connector_k2

            # Connect starts the default provider, so a sign-in the gateway
            # refuses gives way to another provider. Without a runtime for
            # sign-ins FutureAGI's own is not connectable either: keep the first.
            if connector_k2.runtime_url() and connector_k2.sign_in_refused(primary):
                result["default_provider"] = next(
                    (
                        p.get("id")
                        for p in ranked
                        if not connector_k2.sign_in_refused(p)
                        and not is_local_stdio_provider(p)
                    ),
                    primary.get("id"),
                )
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
    one_click_count = 0
    instant_count = 0
    no_auth_count = 0
    has_triggers_count = 0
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

        if not is_held:
            if app.get("one_click") is True:
                one_click_count += 1
            if app.get("instant") is True:
                instant_count += 1
            if app.get("one_click_mode") == "no_auth":
                no_auth_count += 1
            if app_has_triggers(app):
                has_triggers_count += 1

        provider_count += len(providers)
        for prov in providers:
            inline_tools += _provider_tool_count(prov)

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
        "one_click": one_click_count,
        "instant": instant_count,
        "no_auth": no_auth_count,
        "has_triggers": has_triggers_count,
        "inline_tools": inline_tools,
        "product_count": total,
        "provider_count": provider_count,
        "vendor_count": len(vendors),
    }


def _matches_auth_filter(app: Mapping[str, Any], auth_filter: str) -> bool:
    if not auth_filter:
        return True
    if auth_filter == "oauth":
        if (
            app.get("oauth_readiness") == "oauth_not_built"
            or app.get("unavailable_reason") == OAUTH_NOT_BUILT_REASON
        ):
            return False
        if app.get("one_click_mode") in ("oauth_platform", "oauth_dcr"):
            return True
        return str(app.get("auth_mode") or "").lower() == "oauth"
    if auth_filter == "instant":
        return bool(app.get("instant")) or app.get("one_click_mode") in (
            "instant",
            "no_auth",
        )
    if auth_filter == "no_auth":
        if app.get("one_click_mode") == "no_auth":
            return True
        return any(
            isinstance(p, Mapping) and _provider_auth_kind(p) == "none"
            for p in (app.get("providers") or ())
        )
    if auth_filter == "managed":
        return str(app.get("auth_mode") or "").lower() == "managed" or bool(
            app.get("instant")
        )
    return str(app.get("auth_mode") or "").lower() == auth_filter


def search_and_paginate_catalog(
    apps: Sequence[Any],
    *,
    query: str = "",
    category: str = "",
    auth_mode: str = "",
    auth: str = "",
    one_click: bool | None = None,
    instant: bool | None = None,
    intent: str = "",
    has_triggers: bool | None = None,
    sort: str = "popular",
    page: int = 1,
    limit: int = 48,
    include_unreachable: bool = False,
    rest_runtime_configured: bool | None = None,
    pre_enriched: bool = False,
    clients: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Filter, enrich, rank, search, and paginate catalog records."""
    q = (query or "").strip().lower()
    cat = (category or "").strip().lower()
    mode_filter = (auth or auth_mode or "").strip().lower()
    intent_filter = (intent or "").strip().lower()
    safe_limit = max(1, min(int(limit or 48), 200))
    safe_page = max(1, int(page or 1))

    normalized: list[dict[str, Any]] = []
    for raw in apps:
        # A sunset app is a retired alias (for example grafana-mcp, replaced
        # by grafana): the product's own card lists its auth methods.
        if not isinstance(raw, Mapping) or is_sunset_app(raw):
            continue
        if pre_enriched:
            app = dict(raw)
        else:
            app = enrich_app_one_click(
                filter_app_providers(
                    raw,
                    rest_runtime_configured=rest_runtime_configured,
                    clients=clients,
                ),
                rest_runtime_configured=rest_runtime_configured,
                clients=clients,
            )
        if not include_unreachable and (
            app.get("unavailable_reason") == ENDPOINT_UNREACHABLE_REASON
        ):
            continue
        if cat and cat not in _app_categories(app):
            continue
        if mode_filter and not _matches_auth_filter(app, mode_filter):
            continue
        if one_click is not None and bool(app.get("one_click")) is not one_click:
            continue
        if instant is not None and bool(app.get("instant")) is not instant:
            continue
        if intent_filter and intent_filter not in (app.get("task_intents") or ()):
            continue
        if (
            has_triggers is not None
            and bool(app.get("has_triggers")) is not has_triggers
        ):
            continue
        if q:
            haystack = " ".join(
                (
                    str(app.get("id") or ""),
                    str(app.get("name") or ""),
                    str(app.get("description") or ""),
                    " ".join(_app_categories(app)),
                    " ".join(app.get("task_intents") or ()),
                )
            ).lower()
            if q not in haystack:
                continue
        normalized.append(app)

    ranked = sort_catalog_apps(normalized, sort=sort)

    total = len(ranked)
    total_pages = max(1, math.ceil(total / safe_limit)) if total else 1
    start = (safe_page - 1) * safe_limit
    end = start + safe_limit
    page_items = ranked[start:end]

    return {
        "results": page_items,
        "count": total,
        "page": safe_page,
        "limit": safe_limit,
        "total_pages": total_pages,
        "next": safe_page + 1 if safe_page < total_pages else None,
        "previous": safe_page - 1 if safe_page > 1 else None,
        "summary": summarize_catalog_counts(ranked),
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
