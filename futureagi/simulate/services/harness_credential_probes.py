"""Live, read-only checks that a target-provider credential is accepted by its provider.

Presence of an alias says nothing about whether the key is right; a wrong key otherwise
surfaces from the agent's own startup or first call, minutes and one sandbox later. Each
provider here is one table row: the aliases it needs and the single cheapest request that
only succeeds with a valid key. Adding a provider means adding a row, nothing else.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import idna
import requests
import structlog
from google.protobuf import json_format

from agentcc.services.url_safety import (
    ensure_public_http_url,
    private_provider_urls_allowed,
)
from tfc.utils.lazy_extras import load_extra
from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    BodyTooLarge,
    HostNotResolved,
    SsrfBlocked,
    assert_url_host_public,
    safe_fetch,
)

logger = structlog.get_logger(__name__)

PROBE_TIMEOUT_SECONDS = 8
PROBE_ALL_MAX_WORKERS = 6
PROBE_ALL_BUDGET_SECONDS = 12.0
LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS = 25
LIVEKIT_AGENT_POLL_SECONDS = 1
LIVEKIT_ALIASES = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
LIVEKIT_PROBE_BUDGET_SECONDS = 40
LIVEKIT_MAX_RESPONSE_BYTES = 1024 * 1024
LIVEKIT_TOKEN_TTL = timedelta(seconds=60)
LIVEKIT_URL_REFUSED_MESSAGE = "Use the https or wss URL of a public LiveKit server."
LIVEKIT_CHECK_FAILED_MESSAGE = "Could not validate these LiveKit credentials."
LIVEKIT_KEYS_REJECTED_MESSAGE = "LiveKit rejected LIVEKIT_API_KEY + LIVEKIT_API_SECRET"
TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429})
SCOPE_BODY_BYTES = 4096
_PROBE_USER_AGENT = "futureagi-preflight/1.0"
_SAFE_ERROR_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# The variables an SDK reads to reach the provider through a compatible gateway, first wins.
OPENAI_BASE_ALIASES = ("OPENAI_BASE_URL", "OPENAI_API_BASE")
ANTHROPIC_BASE_ALIASES = ("ANTHROPIC_BASE_URL",)
GEMINI_BASE_ALIASES = ("GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL")
# The Vercel AI SDK's Google provider has its own key and takes its base with the version in it.
GOOGLE_GENERATIVE_AI_BASE_ALIASES = ("GOOGLE_GENERATIVE_AI_BASE_URL",)
GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
GEMINI_FALLBACK_MODEL = "gemini-3.7-flash"
_GEMINI_MODEL_ALIASES = (
    "GOOGLE_GENAI_MODEL",
    "GEMINI_MODEL",
    "GOOGLE_GENERATIVE_AI_MODEL",
    "GOOGLE_MODEL",
    "ADK_MODEL",
    "MODEL_NAME",
    "LLM_MODEL",
    "MODEL",
)
_GEMINI_MODEL_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_GEMINI_PROVIDER_PREFIXES = ("vertex_ai/", "google/", "gemini/")
# Linear-time, ReDoS-free patterns identifying an HTTP 403 refusal caused by a
# key's model allowlist on a custom Gemini gateway (never provider-wide refusal
# or generic key disablement). Gated by the live invalid-key control check
# (HTTP 401 / API_KEY_INVALID) before ever treating a key as valid.
_GEMINI_FALLBACK_MODEL_SCOPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'\bmodel\s+(?:["\']?[^\s"\']{1,128}["\']?\s+)?'
        r"(?:is\s+not\s+available\s+for\s+this\s+api\s+key|"
        r"is\s+routed\s+to\s+a\s+model\s+that\s+is\s+not\s+available\s+for\s+this\s+api\s+key|"
        r"is\s+not\s+permitted|"
        r"is\s+not\s+allowed|"
        r"not\s+allowed\s+for\s+this\s+(?:api\s+)?key)\b"
    ),
    re.compile(
        r"\b(?:does\s+not\s+have\s+access\s+to\s+model|"
        r"not\s+allowed\s+to\s+(?:access|use)\s+model|"
        r"model_not_permitted)\b"
    ),
)
AGENTCC_BASE_ALIASES = ("AGENTCC_BASE_URL",)
AGENTCC_DEFAULT_HOST = "gateway.futureagi.com"
AGENTCC_DEFAULT_BASE_URL = f"https://{AGENTCC_DEFAULT_HOST}"
AGENTCC_DEPLOYMENT_BASE_URL_ENVS: Mapping[str, str] = {
    "US": "AGENTCC_DEFAULT_BASE_URL_US",
    "EU": "AGENTCC_DEFAULT_BASE_URL_EU",
    "DEV": "AGENTCC_DEFAULT_BASE_URL_DEV",
}
_AGENTCC_REGION_TOKEN = re.compile(r"^[A-Z0-9_]{1,32}$")


def _django_setting(name: str) -> tuple[bool, Any]:
    """Return ``(configured, value)`` from Django settings when configured."""
    try:
        from django.conf import settings
    except ImportError:
        return False, None
    if settings.configured:
        return True, getattr(settings, name, None)
    return False, None


def _deployment_setting_or_env(name: str) -> str:
    """Read deployment/region selectors from Django settings when configured,
    falling back to process environment when Django is not configured."""
    configured, value = _django_setting(name)
    if configured:
        return str(value or "").strip()
    return str(os.environ.get(name) or "").strip()


def _url_env_or_setting(name: str) -> str:
    """Read a URL configuration value from process env first, then Django settings."""
    env_val = str(os.environ.get(name) or "").strip()
    if env_val:
        return env_val
    configured, value = _django_setting(name)
    if configured and isinstance(value, str):
        return value.strip()
    return ""


def _normalize_agentcc_default_base_url(raw: str) -> str | None:
    """Normalize a configured default AgentCC gateway URL or bare hostname to
    ``scheme://host[:port][path]`` without trailing slash, or None if invalid."""
    candidate = str(raw or "").strip()
    if not candidate or any(char.isspace() for char in candidate) or "#" in candidate:
        return None
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    try:
        parsed = urlparse(candidate)
        port = parsed.port  # raises ValueError on malformed ports
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunparse((parsed.scheme, netloc, parsed.path.rstrip("/"), "", "", ""))


def _active_agentcc_region() -> str:
    """Active deployment/region key (e.g. ``US``, ``EU``, ``DEV``).

    ``CLOUD_DEPLOYMENT`` takes precedence over ``REGION`` so DEV deployments that
    retain ``REGION=us`` still resolve the DEV gateway configuration.
    """
    deployment = _deployment_setting_or_env("CLOUD_DEPLOYMENT").upper()
    if deployment:
        return deployment
    return _deployment_setting_or_env("REGION").upper()


def _regional_agentcc_base_url(region: str) -> str:
    """Return the configured per-region AgentCC default gateway URL for ``region``."""
    if not region or not _AGENTCC_REGION_TOKEN.fullmatch(region):
        return ""
    env_name = AGENTCC_DEPLOYMENT_BASE_URL_ENVS.get(
        region, f"AGENTCC_DEFAULT_BASE_URL_{region}"
    )
    direct = _url_env_or_setting(env_name)
    if direct:
        return direct
    configured, mapping = _django_setting("AGENTCC_DEFAULT_BASE_URLS")
    if configured and isinstance(mapping, Mapping):
        for key, value in mapping.items():
            if str(key or "").strip().upper() == region and isinstance(value, str):
                candidate = value.strip()
                if candidate:
                    return candidate
    return ""


def default_agentcc_base_url() -> str:
    """Resolve the default AgentCC gateway base URL for the active deployment/region.

    Precedence (first valid http(s) URL or hostname wins):
    1. Region/deployment-specific override (``AGENTCC_DEFAULT_BASE_URL_US``,
       ``AGENTCC_DEFAULT_BASE_URL_EU``, ``AGENTCC_DEFAULT_BASE_URL_DEV``, or
       ``settings.AGENTCC_DEFAULT_BASE_URLS``).
    2. Generic explicit override (``AGENTCC_DEFAULT_BASE_URL``).
    3. Deployment gateway settings (``ALK_HOSTED_AGENTCC_BASE_URL``,
       ``AGENTCC_GATEWAY_PUBLIC_URL``, ``AGENTCC_BASE_URL``).
    4. Cloud gateway setting (``FUTUREAGI_CLOUD_GATEWAY_URL``).
    5. Fallback constant (``AGENTCC_DEFAULT_BASE_URL``).
    """
    region = _active_agentcc_region()
    candidates = (
        _regional_agentcc_base_url(region),
        _url_env_or_setting("AGENTCC_DEFAULT_BASE_URL"),
        _url_env_or_setting("ALK_HOSTED_AGENTCC_BASE_URL"),
        _url_env_or_setting("AGENTCC_GATEWAY_PUBLIC_URL"),
        _url_env_or_setting("AGENTCC_BASE_URL"),
        _url_env_or_setting("FUTUREAGI_CLOUD_GATEWAY_URL"),
    )
    for raw in candidates:
        normalized = _normalize_agentcc_default_base_url(raw)
        if normalized:
            return normalized
    return AGENTCC_DEFAULT_BASE_URL


def default_agentcc_host() -> str:
    """Hostname of the resolved default AgentCC gateway for this deployment/region."""
    parsed = urlparse(default_agentcc_base_url())
    return (parsed.hostname or AGENTCC_DEFAULT_HOST).strip().lower().rstrip(".")


def agentcc_gateway_hosts() -> frozenset[str]:
    """All configured regional/deployment AgentCC gateway hosts plus the fallback host."""
    hosts = {AGENTCC_DEFAULT_HOST, default_agentcc_host()}
    raw_urls: list[str] = [
        _url_env_or_setting(env_name)
        for env_name in AGENTCC_DEPLOYMENT_BASE_URL_ENVS.values()
    ]
    configured, mapping = _django_setting("AGENTCC_DEFAULT_BASE_URLS")
    if configured and isinstance(mapping, Mapping):
        raw_urls.extend(
            str(value) for value in mapping.values() if isinstance(value, str)
        )
    for env_name in (
        "AGENTCC_DEFAULT_BASE_URL",
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_GATEWAY_PUBLIC_URL",
        "AGENTCC_BASE_URL",
        "FUTUREAGI_CLOUD_GATEWAY_URL",
    ):
        raw_urls.append(_url_env_or_setting(env_name))
    for raw in raw_urls:
        normalized = _normalize_agentcc_default_base_url(raw)
        if not normalized:
            continue
        host = (urlparse(normalized).hostname or "").strip().lower().rstrip(".")
        if host:
            hosts.add(host)
    return frozenset(hosts)


def _probe_host_label(url: str) -> str:
    """Secret-safe host (with explicit port if present) of a probed URL."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return ""
    if not host:
        return ""
    host_display = f"[{host}]" if ":" in host else host
    return f"{host_display}:{port}" if port is not None else host_display


class BaseUrlRefused(ValueError):
    """A configured base URL the probe will not call; the message names its variable."""


def number_spelled_host(host: str) -> bool:
    """A host that is an address spelled other than canonically (2130706433,
    0x7f000001, 0177.0.0.1): no egress list names it, so a base URL may not use it.
    A canonical IP address and a name (its last label a word) are fine."""
    try:
        return str(ipaddress.ip_address(host)) != host
    except ValueError:
        return not re.fullmatch(r"[a-z][a-z0-9-]*", host.rsplit(".", 1)[-1].lower())


@dataclass(frozen=True)
class ProbeRequest:
    method: str
    url: str
    headers: Mapping[str, str]


@dataclass(frozen=True)
class ProviderProbe:
    label: str
    aliases: tuple[str, ...]
    build: Callable[[Mapping[str, str]], ProbeRequest]
    # Statuses that mean "the key is wrong" rather than "the request is wrong".
    rejected_statuses: frozenset[int] = frozenset({401, 403})
    base_aliases: tuple[str, ...] = ()
    rejected_reasons: frozenset[str] = frozenset()
    # Asked when the agent's own base answers the first check with a request error rather than a key
    # error: many provider-compatible endpoints (another vendor's OpenAI-compatible API, a gateway) serve
    # the calls the agent makes but not the model list. Only a key rejection on this call fails the key.
    compatible_fallback: Callable[[Mapping[str, str]], ProbeRequest | None] | None = (
        None
    )
    # Optional second fallback request tried when ``compatible_fallback`` answers HTTP 404
    # (or HTTP 403 when ``fallback_on_forbidden_base`` is True), e.g. a Gemini gateway that
    # routes by ``provider/model`` instead of a bare model name.
    compatible_fallback_retry: (
        Callable[[Mapping[str, str]], ProbeRequest | None] | None
    ) = None
    # Whether HTTP 404 on the compatible fallback call should be checked against an invalid
    # key (Gemini encodes the model name in the URL path, so a gateway that authenticates the
    # key before model lookup answers 404 for an unmapped model and 401/API_KEY_INVALID for a
    # bad key, whereas a wrong base URL answers 404 for both).
    fallback_not_found_control: bool = False
    # Statuses that refuse the key on the compatible fallback call when they differ from the primary
    # probe (e.g. a restricted key can get 403 on GET /models while chat completions still works,
    # whereas 403 on the fallback chat call itself refuses the key).
    fallback_rejected_statuses: frozenset[int] | None = None
    # When True and the caller configured a custom base URL, HTTP 403 on the primary
    # model-list probe (or bare-model fallback) triggers the compatible fallback /
    # prefixed retry unless ``rejected_reasons`` already identified a bad key. Direct
    # provider calls (no custom base) still treat 403 as ``auth_rejected``.
    fallback_on_forbidden_base: bool = False
    # Statuses that count as an invalid-key refusal on the control request (defaults to
    # ``_rejected_statuses(spec, fallback=True)`` when None). Narrowing to ``{401}`` prevents
    # a WAF/ACL 403 on the invalid-key control from producing a false-positive pass.
    control_rejected_statuses: frozenset[int] | None = None
    # The URL is on the agent's own server (its host checked as the URL is built):
    # the request goes to the address checked as it connects, with no proxy.
    own_server: bool = False
    # Lower-case text in a refusal's body that means the key is valid but lacks a
    # permission or scope this check's endpoint needs, not that the key is wrong.
    scope_limited_markers: tuple[str, ...] = ()
    # Compiled patterns matched against bounded refusal error text on a custom-base
    # fallback HTTP 403 (e.g. a model-scoped gateway key refused for the probed model).
    # Unlike ``scope_limited_markers``, a match NEVER passes on its own: the live
    # invalid-key control request must also be refused by ``_control_key_refused``.
    fallback_scope_limited_patterns: tuple[re.Pattern[str], ...] = ()
    # Non-secret env vars the probe reads as routing/model hints (e.g. Gemini model
    # aliases) that callers filtering values for a targeted probe should retain without
    # treating them as credential aliases that trigger probing on their own.
    context_aliases: tuple[str, ...] = ()
    # Alternative variable names for a single-key provider; each distinct value supplied
    # is checked so every name an agent might read is verified.
    alternate_aliases: tuple[str, ...] = ()

    def applies(self, values: Mapping[str, str]) -> bool:
        if all(str(values.get(alias) or "").strip() for alias in self.aliases):
            return True
        return len(self.aliases) == 1 and any(
            str(values.get(alias) or "").strip() for alias in self.alternate_aliases
        )


@dataclass(frozen=True)
class ProbeResult:
    provider: str
    label: str
    aliases: tuple[str, ...]
    ok: bool
    message: str
    # The name the provider holds for a looked-up target, so a build can be
    # labelled by it instead of by the opaque ID the user pasted.
    target_name: str = ""
    retryable: bool = False
    rejected: bool = False
    # Not passed because the provider could not tell this key from a bad one, not because it refused it.
    unverified: bool = False
    # Secret-safe closed-set reason code for failed checks (never carries raw values).
    reason_code: str = ""

    def as_dict(self) -> dict[str, Any]:
        result = {
            "provider": self.provider,
            "label": self.label,
            "aliases": list(self.aliases),
            "ok": self.ok,
            "message": self.message,
        }
        if self.target_name:
            result["target_name"] = self.target_name
        if self.retryable:
            result["retryable"] = True
        if self.rejected:
            result["rejected"] = True
        if self.unverified:
            result["unverified"] = True
        if self.reason_code:
            result["reason_code"] = self.reason_code
        return result


def _is_transient_status(status: int) -> bool:
    return status >= 500 or status in TRANSIENT_HTTP_STATUSES


def _scope_limited(response: Any, markers: tuple[str, ...]) -> bool:
    """Whether a refusal's body says the key lacks a permission the check needs."""
    content = getattr(response, "content", b"")
    if not markers or not isinstance(content, bytes):
        return False
    text = content[:SCOPE_BODY_BYTES].decode("utf-8", "replace").lower()
    return any(marker in text for marker in markers)


def _error_body_text(response: Any) -> str:
    """Extract bounded, lower-cased error text from a JSON or plain-text refusal body.

    Prefers structured JSON error fields (which unescape JSON quotes), falling back
    to bounded raw ``response.content`` bytes whenever JSON parsing does not yield a
    dict with non-empty text (covering ``Mock(content=...)``, truncated 4 KiB
    ``SsrfResponse`` bodies, and plain-text gateway errors).
    """
    body = _parse_json_body(response)
    if isinstance(body, dict):
        parts: list[str] = []
        error = body.get("error")
        if isinstance(error, dict):
            for field in ("code", "message", "status"):
                val = error.get(field)
                if isinstance(val, str) and val.strip():
                    parts.append(val)
        elif isinstance(error, str) and error.strip():
            parts.append(error)
        detail = body.get("detail")
        if isinstance(detail, dict):
            for field in ("code", "message", "status"):
                val = detail.get(field)
                if isinstance(val, str) and val.strip():
                    parts.append(val)
        elif isinstance(detail, str) and detail.strip():
            parts.append(detail)
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            parts.append(message)
        if parts:
            return "\n".join(parts)[:SCOPE_BODY_BYTES].lower()
    raw = getattr(response, "content", b"")
    if isinstance(raw, (bytes, bytearray)) and raw:
        decoded = raw[:SCOPE_BODY_BYTES].decode("utf-8", "replace")
        return decoded.replace('\\"', '"').lower()
    return ""


def _fallback_scope_limited(
    response: Any, patterns: tuple[re.Pattern[str], ...]
) -> bool:
    """Whether a custom-base fallback 403 body indicates model-scope restriction."""
    if not patterns:
        return False
    text = _error_body_text(response)
    if not text:
        return False
    return any(pattern.search(text) is not None for pattern in patterns)


def configured_base(
    values: Mapping[str, str], names: tuple[str, ...]
) -> tuple[str, str]:
    """The first base variable the agent sets, and its value without a trailing slash."""
    for name in names:
        base = str(values.get(name) or "").strip().rstrip("/")
        if base:
            return name, base
    return "", ""


def _at_base(
    default_base: str | Callable[[], str],
    path: str,
    base_aliases: tuple[str, ...],
):
    """The probe URL, under the agent's own base when it sets one.

    A configured base often already ends in ``/v1``, so the version is not added twice.
    """

    def url(values: Mapping[str, str]) -> str:
        name, base = configured_base(values, base_aliases)
        if not name:
            resolved_default = (
                default_base() if callable(default_base) else default_base
            ).rstrip("/")
            parsed_default = urlparse(resolved_default)
            base_path = parsed_default.path.rstrip("/")
            tail, _, query = path.partition("?")
            if base_path.endswith("/v1") and tail.startswith("/v1/"):
                tail = tail[len("/v1") :]
            return urlunparse(
                parsed_default._replace(
                    path=base_path + tail,
                    query="&".join(one for one in (parsed_default.query, query) if one),
                )
            )
        try:
            parsed = urlparse(base)
            parsed.port  # noqa: B018 - raises on a malformed port
        except ValueError:
            parsed = None
        if (
            parsed is None
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
        ):
            raise BaseUrlRefused(f"{name} is not an http(s) URL")
        if parsed.fragment or base.endswith("#"):
            raise BaseUrlRefused(f"{name} has a fragment (#...); remove it")
        if number_spelled_host(parsed.hostname):
            raise BaseUrlRefused(
                f"{name} spells its host as a number; use a name or a plain IP address"
            )
        try:
            ensure_public_http_url(
                base, name, allow_private=private_provider_urls_allowed()
            )
        except ValueError:
            raise BaseUrlRefused(
                f"{name} does not resolve to an address this check may call"
            ) from None
        base_path = parsed.path.rstrip("/")
        tail, _, query = path.partition("?")
        if base_path.endswith("/v1") and tail.startswith("/v1/"):
            tail = tail[len("/v1") :]
        # The path goes into the path; the base's query and the probe's follow it.
        return urlunparse(
            parsed._replace(
                path=base_path + tail,
                query="&".join(one for one in (parsed.query, query) if one),
            )
        )

    return url


def _url(
    url: str | Callable[[Mapping[str, str]], str], values: Mapping[str, str]
) -> str:
    return url(values) if callable(url) else url


def _bearer(url, alias: str, **extra_headers: str):
    def build(values: Mapping[str, str]) -> ProbeRequest:
        return ProbeRequest(
            "GET",
            _url(url, values),
            {"Authorization": f"Bearer {values[alias].strip()}", **extra_headers},
        )

    return build


def _gemini_fallback_models(values: Mapping[str, str]) -> tuple[str, str | None]:
    """Return ``(bare_model, prefixed_model)`` for Gemini compatible-gateway fallback.

    ``bare_model`` strips provider prefixes (Google's direct API and bare-model gateways
    expect ``/models/gemini-...``); ``prefixed_model`` keeps a configured
    ``provider/gemini-...`` name (e.g. ``vertex_ai/gemini-3.7-flash``) for gateways that
    route by ``provider/model`` and answer the bare name with 404.
    """
    for alias in _GEMINI_MODEL_ALIASES:
        raw = str(values.get(alias) or "").strip()
        if not raw:
            continue
        candidate = raw[len("models/") :] if raw.startswith("models/") else raw
        prefix = next(
            (item for item in _GEMINI_PROVIDER_PREFIXES if candidate.startswith(item)),
            "",
        )
        bare = candidate[len(prefix) :]
        if bare.startswith("models/"):
            bare = bare[len("models/") :]
        if (
            bare.startswith("gemini-")
            and ".." not in bare
            and _GEMINI_MODEL_NAME.fullmatch(bare)
        ):
            return bare, (f"{prefix}{bare}" if prefix else None)
    return GEMINI_FALLBACK_MODEL, None


def _gemini_fallback_builder(
    key_alias: str,
    default_base: str,
    path: str,
    base_aliases: tuple[str, ...],
    *,
    prefixed: bool = False,
) -> Callable[[Mapping[str, str]], ProbeRequest | None]:
    def build(values: Mapping[str, str]) -> ProbeRequest | None:
        bare, provider_prefixed = _gemini_fallback_models(values)
        model = provider_prefixed if prefixed else bare
        if not model:
            return None
        return ProbeRequest(
            "POST",
            _at_base(default_base, path.format(model=model), base_aliases)(values),
            {
                "x-goog-api-key": values[key_alias].strip(),
                "Content-Type": "application/json",
            },
        )

    return build


def _header(url, alias: str, header: str, **extra_headers: str):
    def build(values: Mapping[str, str]) -> ProbeRequest:
        return ProbeRequest(
            "GET", _url(url, values), {header: values[alias].strip(), **extra_headers}
        )

    return build


class LiveKitUnreadable(ValueError):
    pass


def livekit_https_origin(url: str) -> str:
    """Return the HTTPS origin. The caller must check its destination at lookup."""
    url = str(url or "")
    if "\\" in url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise SsrfBlocked(LIVEKIT_URL_REFUSED_MESSAGE)
    try:
        parsed = urlparse(url.strip())
        port = parsed.port
        host = parsed.hostname or ""
        if not host.isascii():
            host = idna.encode(host, uts46=True).decode("ascii")
    except ValueError:
        raise SsrfBlocked(LIVEKIT_URL_REFUSED_MESSAGE) from None
    if (
        parsed.scheme not in ("https", "wss")
        or not host
        or host.rstrip(".") in METADATA_HOSTNAMES
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise SsrfBlocked(LIVEKIT_URL_REFUSED_MESSAGE)
    host = f"[{host}]" if ":" in host else host
    return f"https://{host}" + (f":{port}" if port else "")


def _livekit_base_url(url: str) -> str:
    base = livekit_https_origin(url)
    try:
        assert_url_host_public(base)
    except ValueError:
        raise SsrfBlocked(LIVEKIT_URL_REFUSED_MESSAGE) from None
    return base


def _livekit_call(
    base: str,
    headers: Mapping[str, str],
    service: str,
    method: str,
    body: Mapping[str, Any],
    deadline: float,
) -> dict[str, Any]:
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise requests.Timeout("the LiveKit check ran out of time")
    try:
        # The connection goes to the address checked as it is made, with no proxy
        # from the environment; a redirect comes back as it is, never followed,
        # and only a 2xx body is read. The lookup, the connection and every read
        # of the answer end by the deadline.
        response = safe_fetch(
            f"{base}/twirp/livekit.{service}/{method}",
            method="POST",
            timeout=min(PROBE_TIMEOUT_SECONDS, remaining),
            total_timeout=remaining,
            max_bytes=LIVEKIT_MAX_RESPONSE_BYTES,
            headers=dict(headers),
            body=json.dumps(dict(body)).encode(),
            follow_redirects=False,
        )
    except BodyTooLarge:
        raise LiveKitUnreadable("the response is larger than 1 MiB") from None
    except TimeoutError:
        raise requests.Timeout("the LiveKit check ran out of time") from None
    except HostNotResolved as exc:
        raise requests.ConnectionError(str(exc)) from None
    except SsrfBlocked:
        raise
    except ValueError as exc:
        # The connection or a read of the answer failed (``safe_fetch`` reports
        # it so).
        raise requests.ConnectionError(str(exc)) from None
    if response.status_code >= 300:
        # Callers read the status from the error, as from requests' own.
        answered = requests.Response()
        answered.status_code = response.status_code
        what = "redirected" if response.status_code < 400 else "returned an error"
        raise requests.HTTPError(
            f"LiveKit {what} (HTTP {response.status_code})", response=answered
        )
    content = response.content
    listing = json.loads(content) if content else {}
    if not isinstance(listing, dict):
        raise LiveKitUnreadable("the response is not a JSON object")
    return listing


def _livekit_token(livekit_api: Any, values: Mapping[str, str]) -> Any:
    return livekit_api.AccessToken(
        values["LIVEKIT_API_KEY"].strip(), values["LIVEKIT_API_SECRET"].strip()
    ).with_ttl(LIVEKIT_TOKEN_TTL)


def _livekit(values: Mapping[str, str]) -> ProbeRequest:
    # LiveKit is the customer's own server: sign a room-list grant and call RoomService.
    from livekit import api as livekit_api

    token = (
        _livekit_token(livekit_api, values)
        .with_grants(livekit_api.VideoGrants(room_list=True))
        .to_jwt()
    )
    return ProbeRequest(
        "POST",
        f"{_livekit_base_url(values['LIVEKIT_URL'])}/twirp/livekit.RoomService/ListRooms",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


# Transport providers first (they decide how the simulator reaches the agent), then the
# model/speech vendors an agent commonly needs at runtime.
PROVIDER_PROBES: dict[str, ProviderProbe] = {
    "livekit": ProviderProbe(
        "LiveKit",
        ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
        _livekit,
        own_server=True,
    ),
    "vapi": ProviderProbe(
        "Vapi",
        ("VAPI_API_KEY",),
        _bearer("https://api.vapi.ai/assistant?limit=1", "VAPI_API_KEY"),
    ),
    "retell": ProviderProbe(
        "Retell",
        ("RETELL_API_KEY",),
        lambda values: ProbeRequest(
            "POST",
            "https://api.retellai.com/v2/list-agents",
            {
                "Authorization": f"Bearer {values['RETELL_API_KEY'].strip()}",
                "Content-Type": "application/json",
            },
        ),
    ),
    "openai": ProviderProbe(
        "OpenAI",
        ("OPENAI_API_KEY",),
        _bearer(
            _at_base("https://api.openai.com/v1", "/models", OPENAI_BASE_ALIASES),
            "OPENAI_API_KEY",
        ),
        # A restricted OpenAI project key (e.g. chat-only without api.model.read) gets 403 on
        # GET /v1/models while still working for chat completions; invalid keys answer 401.
        rejected_statuses=frozenset({401}),
        base_aliases=OPENAI_BASE_ALIASES,
        compatible_fallback=lambda values: ProbeRequest(
            "POST",
            _at_base(
                "https://api.openai.com/v1", "/chat/completions", OPENAI_BASE_ALIASES
            )(values),
            {
                "Authorization": f"Bearer {values['OPENAI_API_KEY'].strip()}",
                "Content-Type": "application/json",
            },
        ),
        fallback_rejected_statuses=frozenset({401, 403}),
        # A restricted key without "List models" read access.
        scope_limited_markers=("missing scopes",),
    ),
    "anthropic": ProviderProbe(
        "Anthropic",
        ("ANTHROPIC_API_KEY",),
        _header(
            _at_base(
                "https://api.anthropic.com",
                "/v1/models?limit=1",
                ANTHROPIC_BASE_ALIASES,
            ),
            "ANTHROPIC_API_KEY",
            "x-api-key",
            **{"anthropic-version": "2023-06-01"},
        ),
        # Anthropic answers an invalid key with 401; 403 is permission_error on the resource.
        rejected_statuses=frozenset({401}),
        base_aliases=ANTHROPIC_BASE_ALIASES,
    ),
    "gemini": ProviderProbe(
        "Gemini",
        ("GEMINI_API_KEY",),
        _header(
            _at_base(
                GEMINI_DEFAULT_BASE_URL,
                "/v1beta/models?pageSize=1",
                GEMINI_BASE_ALIASES,
            ),
            "GEMINI_API_KEY",
            "x-goog-api-key",
        ),
        base_aliases=GEMINI_BASE_ALIASES,
        # Google answers an invalid key with 400 and the reason API_KEY_INVALID, not 401.
        rejected_reasons=frozenset({"API_KEY_INVALID"}),
        compatible_fallback=_gemini_fallback_builder(
            "GEMINI_API_KEY",
            GEMINI_DEFAULT_BASE_URL,
            "/v1beta/models/{model}:generateContent",
            GEMINI_BASE_ALIASES,
        ),
        compatible_fallback_retry=_gemini_fallback_builder(
            "GEMINI_API_KEY",
            GEMINI_DEFAULT_BASE_URL,
            "/v1beta/models/{model}:generateContent",
            GEMINI_BASE_ALIASES,
            prefixed=True,
        ),
        fallback_not_found_control=True,
        fallback_on_forbidden_base=True,
        control_rejected_statuses=frozenset({401}),
        # Never set ``scope_limited_markers`` on Gemini rows: that branch runs without
        # an invalid-key control and would fail open on direct-Google 403 refusals.
        fallback_scope_limited_patterns=_GEMINI_FALLBACK_MODEL_SCOPE_PATTERNS,
        context_aliases=_GEMINI_MODEL_ALIASES,
    ),
    "google_generative_ai": ProviderProbe(
        "Gemini",
        ("GOOGLE_GENERATIVE_AI_API_KEY",),
        _header(
            _at_base(
                f"{GEMINI_DEFAULT_BASE_URL}/v1beta",
                "/models?pageSize=1",
                GOOGLE_GENERATIVE_AI_BASE_ALIASES,
            ),
            "GOOGLE_GENERATIVE_AI_API_KEY",
            "x-goog-api-key",
        ),
        base_aliases=GOOGLE_GENERATIVE_AI_BASE_ALIASES,
        rejected_reasons=frozenset({"API_KEY_INVALID"}),
        compatible_fallback=_gemini_fallback_builder(
            "GOOGLE_GENERATIVE_AI_API_KEY",
            f"{GEMINI_DEFAULT_BASE_URL}/v1beta",
            "/models/{model}:generateContent",
            GOOGLE_GENERATIVE_AI_BASE_ALIASES,
        ),
        compatible_fallback_retry=_gemini_fallback_builder(
            "GOOGLE_GENERATIVE_AI_API_KEY",
            f"{GEMINI_DEFAULT_BASE_URL}/v1beta",
            "/models/{model}:generateContent",
            GOOGLE_GENERATIVE_AI_BASE_ALIASES,
            prefixed=True,
        ),
        fallback_not_found_control=True,
        fallback_on_forbidden_base=True,
        control_rejected_statuses=frozenset({401}),
        # Never set ``scope_limited_markers`` on Gemini rows (see ``gemini`` above).
        fallback_scope_limited_patterns=_GEMINI_FALLBACK_MODEL_SCOPE_PATTERNS,
        context_aliases=_GEMINI_MODEL_ALIASES,
    ),
    "deepgram": ProviderProbe(
        "Deepgram",
        ("DEEPGRAM_API_KEY",),
        lambda values: ProbeRequest(
            "GET",
            "https://api.deepgram.com/v1/projects",
            {"Authorization": f"Token {values['DEEPGRAM_API_KEY'].strip()}"},
        ),
        # Scoped Deepgram keys (e.g. usage:write) get 403 on /v1/projects; invalid keys answer 401.
        rejected_statuses=frozenset({401}),
        # A key whose role cannot read projects.
        scope_limited_markers=("insufficient permissions",),
    ),
    "cartesia": ProviderProbe(
        "Cartesia",
        ("CARTESIA_API_KEY",),
        _bearer(
            "https://api.cartesia.ai/voices?limit=1",
            "CARTESIA_API_KEY",
            **{"Cartesia-Version": "2025-04-16"},
        ),
        rejected_statuses=frozenset({401}),
    ),
    "elevenlabs": ProviderProbe(
        "ElevenLabs",
        ("ELEVENLABS_API_KEY",),
        _header(
            "https://api.elevenlabs.io/v1/user", "ELEVENLABS_API_KEY", "xi-api-key"
        ),
        # Scoped ElevenLabs keys without user_read get 403 on /v1/user; invalid keys answer 401.
        rejected_statuses=frozenset({401}),
        # A key limited to some endpoints, without user_read.
        scope_limited_markers=("missing_permissions",),
        # LiveKit's ElevenLabs plugin reads ELEVEN_API_KEY; check each key supplied.
        alternate_aliases=("ELEVEN_API_KEY",),
    ),
    "agentcc": ProviderProbe(
        "Agent Command Center",
        ("AGENTCC_API_KEY",),
        _bearer(
            _at_base(
                default_agentcc_base_url,
                "/v1/models",
                AGENTCC_BASE_ALIASES,
            ),
            "AGENTCC_API_KEY",
        ),
        base_aliases=AGENTCC_BASE_ALIASES,
    ),
}

_ADD_IT = "is missing. Add it to connect and build."
_ADD_THEM = "are missing. Add them to connect and build."
_LLM_KEY = ("{} key for the agent's LLM", _ADD_IT)
_TTS_KEY = ("{} key for text-to-speech", _ADD_IT)
_TARGET_CREDENTIALS = ("{} credentials to reach the agent", _ADD_THEM)
_PROBE_PURPOSES = {
    "livekit": _TARGET_CREDENTIALS,
    "vapi": _TARGET_CREDENTIALS,
    "retell": _TARGET_CREDENTIALS,
    "openai": _LLM_KEY,
    "anthropic": _LLM_KEY,
    "gemini": _LLM_KEY,
    "google_generative_ai": _LLM_KEY,
    "agentcc": _LLM_KEY,
    "deepgram": ("{} key for speech-to-text", _ADD_IT),
    "cartesia": _TTS_KEY,
    "elevenlabs": _TTS_KEY,
}
_ALTERNATE_KEY_NAMES = {
    alternate: name
    for name, spec in PROVIDER_PROBES.items()
    for alternate in spec.alternate_aliases
}
_KEY_PROBES = {
    **{alias: name for name, spec in PROVIDER_PROBES.items() for alias in spec.aliases},
    **_ALTERNATE_KEY_NAMES,
}


def probed_names(provider: str) -> tuple[str, ...]:
    """Every name a provider's probe reads: its keys, its base URLs and the
    alternate names its key goes by."""
    spec = PROVIDER_PROBES[provider]
    return (
        *spec.aliases,
        *spec.base_aliases,
        *(alt for alt, name in _ALTERNATE_KEY_NAMES.items() if name == provider),
    )


def probe_context_names(provider: str) -> tuple[str, ...]:
    """Every env name a provider's probe reads when run, including model/routing hints."""
    spec = PROVIDER_PROBES[provider]
    return (*probed_names(provider), *spec.context_aliases)


def _credential_purpose(name: str) -> tuple[str, str, str]:
    label = PROVIDER_PROBES[name].label
    purpose, missing = _PROBE_PURPOSES[name]
    return label, purpose.format(label), f"{purpose.format(label)} {missing}"


_EXTRA_MODEL_PURPOSES: dict[str, tuple[str, str, str]] = {
    "AZURE_OPENAI_API_KEY": (
        "Azure OpenAI",
        "Azure OpenAI key for the agent's LLM",
        f"Azure OpenAI key for the agent's LLM {_ADD_IT}",
    ),
    "CEREBRAS_API_KEY": (
        "Cerebras",
        "Cerebras key for the agent's LLM",
        f"Cerebras key for the agent's LLM {_ADD_IT}",
    ),
    "CO_API_KEY": (
        "Cohere",
        "Cohere key for the agent's LLM",
        f"Cohere key for the agent's LLM {_ADD_IT}",
    ),
    "DEEPSEEK_API_KEY": (
        "DeepSeek",
        "DeepSeek key for the agent's LLM",
        f"DeepSeek key for the agent's LLM {_ADD_IT}",
    ),
    "FIREWORKS_API_KEY": (
        "Fireworks",
        "Fireworks key for the agent's LLM",
        f"Fireworks key for the agent's LLM {_ADD_IT}",
    ),
    "GOOGLE_API_KEY": (
        "Google",
        "Google key for the agent's LLM",
        f"Google key for the agent's LLM {_ADD_IT}",
    ),
    "GROQ_API_KEY": (
        "Groq",
        "Groq key for the agent's LLM",
        f"Groq key for the agent's LLM {_ADD_IT}",
    ),
    "MISTRAL_API_KEY": (
        "Mistral",
        "Mistral key for the agent's LLM",
        f"Mistral key for the agent's LLM {_ADD_IT}",
    ),
    "MOONSHOT_API_KEY": (
        "Moonshot",
        "Moonshot key for the agent's LLM",
        f"Moonshot key for the agent's LLM {_ADD_IT}",
    ),
    "OPENROUTER_API_KEY": (
        "OpenRouter",
        "OpenRouter key for the agent's LLM",
        f"OpenRouter key for the agent's LLM {_ADD_IT}",
    ),
    "PERPLEXITY_API_KEY": (
        "Perplexity",
        "Perplexity key for the agent's LLM",
        f"Perplexity key for the agent's LLM {_ADD_IT}",
    ),
    "TOGETHER_API_KEY": (
        "Together",
        "Together key for the agent's LLM",
        f"Together key for the agent's LLM {_ADD_IT}",
    ),
    "XAI_API_KEY": (
        "xAI",
        "xAI key for the agent's LLM",
        f"xAI key for the agent's LLM {_ADD_IT}",
    ),
}

CREDENTIAL_PURPOSES: dict[str, tuple[str, str, str]] = {
    **{
        alias: _credential_purpose(name)
        for alias, name in _KEY_PROBES.items()
        if name in _PROBE_PURPOSES
    },
    **_EXTRA_MODEL_PURPOSES,
}
VALIDATED_API_KEYS = frozenset(
    alias for alias in _KEY_PROBES if alias.endswith("_API_KEY")
)

LLM_API_KEYS: frozenset[str] = frozenset(
    alias
    for alias, name in _KEY_PROBES.items()
    if name in ("openai", "anthropic", "gemini", "google_generative_ai", "agentcc")
)

MODEL_PROVIDER_API_KEYS: frozenset[str] = LLM_API_KEYS | frozenset(
    _EXTRA_MODEL_PURPOSES
)


def _request(
    method: str,
    url: str,
    *,
    base_name: str,
    timeout: float,
    own_server: bool = False,
    **kwargs: Any,
) -> Any:
    """Send one probe. A URL under a base the agent set (``base_name``), or on the
    agent's own server (``own_server``), is resolved again on the same rules and the
    connection goes to that checked address with no proxy, the host kept for TLS
    and ``Host``, never redirected. Otherwise the provider's own URL is sent as is.
    An own-server address refused here raises ``SsrfBlocked``."""
    if not base_name and not own_server:
        return requests.request(method, url, timeout=timeout, **kwargs)
    try:
        headers = dict(kwargs.get("headers") or {})
        if not any(str(k).lower() == "user-agent" for k in headers):
            headers["User-Agent"] = _PROBE_USER_AGENT
        body = None
        if kwargs.get("json") is not None:
            # A JSON body goes through the checked connection as bytes; nothing else is a body here.
            body = json.dumps(kwargs["json"]).encode()
            headers.setdefault("Content-Type", "application/json")
        elif method not in ("GET", "HEAD"):
            raise ValueError(
                f"{method} without a JSON body is not sent to a configured base URL."
            )
        return safe_fetch(
            url,
            method=method,
            timeout=timeout,
            headers=headers,
            follow_redirects=False,
            # The opt-in covers configured provider bases, not the agent's server.
            allow_private=bool(base_name) and private_provider_urls_allowed(),
            body=body,
            read_error_body_max_bytes=SCOPE_BODY_BYTES,
        )
    except HostNotResolved as exc:
        raise requests.ConnectionError(str(exc)) from None
    except SsrfBlocked:
        if not base_name:
            raise
        raise BaseUrlRefused(
            f"{base_name} does not resolve to an address this check may call"
        ) from None
    except ValueError as exc:
        # The connection itself failed (``safe_fetch`` reports it so).
        raise requests.ConnectionError(str(exc)) from None


# A key no provider issues: what a base answers it with is what it answers any key it does not accept.
INVALID_PROBE_KEY = "fagi-preflight-invalid-key-0000000000"


def _send_fallback_request(fallback: ProbeRequest, base_name: str) -> Any:
    return _request(
        fallback.method,
        fallback.url,
        base_name=base_name,
        headers=dict(fallback.headers),
        json={},
        timeout=PROBE_TIMEOUT_SECONDS,
        allow_redirects=False,
    )


def _fallback_call(
    spec: ProviderProbe,
    values: Mapping[str, str],
    base_name: str,
    builder: Callable[[Mapping[str, str]], ProbeRequest | None] | None = None,
) -> Any:
    build = builder or spec.compatible_fallback
    assert build is not None
    fallback = build(values)
    assert fallback is not None
    return _send_fallback_request(fallback, base_name)


def _invalid_key_control_response(
    provider: str,
    spec: ProviderProbe,
    values: Mapping[str, str],
    base_name: str,
    builder: Callable[[Mapping[str, str]], ProbeRequest | None] | None = None,
) -> Any:
    invalid = {**values, **dict.fromkeys(spec.aliases, INVALID_PROBE_KEY)}
    try:
        return _fallback_call(spec, invalid, base_name, builder=builder)
    except Exception as exc:  # noqa: BLE001 - an unanswered control is no proof
        logger.warning(
            "credential_probe_control_failed",
            provider=provider,
            error=type(exc).__name__,
        )
        return None


def _verdict_against_an_invalid_key(
    provider: str,
    spec: ProviderProbe,
    values: Mapping[str, str],
    base_name: str,
    named: str,
    at: str,
    status: int,
    builder: Callable[[Mapping[str, str]], ProbeRequest | None] | None = None,
) -> ProbeResult:
    """The real key's chat call was refused as a bad request. Passed only when the same call with a key that
    cannot be valid is refused as a key error; anything else could not tell a good key from a bad one."""
    control_resp = _invalid_key_control_response(
        provider, spec, values, base_name, builder=builder
    )
    if control_resp is not None and _control_key_refused(spec, control_resp):
        return ProbeResult(
            provider,
            spec.label,
            spec.aliases,
            True,
            f"{spec.label}{at} accepted {named} (it has no model list; checked with a chat call)",
        )
    control = getattr(control_resp, "status_code", None)
    logger.warning(
        "credential_probe_unverified", provider=provider, status=status, control=control
    )
    return ProbeResult(
        provider,
        spec.label,
        spec.aliases,
        False,
        f"{spec.label}{at} could not verify {named}: it answers its chat call with HTTP {status} whether or"
        " not the key is valid; check the key and the base URL",
        unverified=True,
    )


def _parse_json_body(response: Any) -> Any:
    try:
        if callable(getattr(response, "json", None)):
            return response.json()
        raw = getattr(response, "content", b"") or b""
        return (
            json.loads(raw)
            if isinstance(raw, (bytes, bytearray, str)) and raw
            else None
        )
    except (ValueError, TypeError):
        return None


def _error_reasons(response: Any) -> set[str]:
    body = _parse_json_body(response)
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    return {
        str(item["reason"])
        for item in (details if isinstance(details, list) else [])
        if isinstance(item, dict) and item.get("reason")
    }


def _safe_error_diagnostics(
    response: Any, *, submitted_values: Iterable[str] = ()
) -> dict[str, str]:
    """Extract secret-safe MIME type and closed-shape JSON error code/status for logs."""
    diag: dict[str, str] = {}
    headers = getattr(response, "headers", None)
    if isinstance(headers, Mapping):
        raw_ct = headers.get("content-type") or headers.get("Content-Type") or ""
        if isinstance(raw_ct, str) and raw_ct.strip():
            mime = raw_ct.split(";", 1)[0].strip().lower()
            if (
                mime
                and len(mime) <= 64
                and all(c.isascii() and not c.isspace() for c in mime)
            ):
                diag["content_type"] = mime
    secrets = tuple(
        s for raw in submitted_values if isinstance(raw, str) and (s := raw.strip())
    )

    def _safe_id(val: Any) -> str | None:
        if not isinstance(val, str) or not _SAFE_ERROR_IDENTIFIER.fullmatch(val):
            return None
        if any(s in val or val in s for s in secrets if len(s) >= 6):
            return None
        return val

    body = _parse_json_body(response)
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        for field in ("code", "status"):
            if safe := _safe_id(error.get(field)):
                diag[f"error_{field}"] = safe
    elif safe := _safe_id(error):
        diag["error_code"] = safe
    return diag


def _rejected_statuses(
    spec: ProviderProbe, *, fallback: bool = False
) -> frozenset[int]:
    if fallback and spec.fallback_rejected_statuses is not None:
        return spec.fallback_rejected_statuses
    return spec.rejected_statuses


def _key_refused_by_reason(spec: ProviderProbe, response: Any) -> bool:
    return (
        response.status_code >= 400
        and bool(spec.rejected_reasons)
        and bool(spec.rejected_reasons.intersection(_error_reasons(response)))
    )


def _key_refused(spec: ProviderProbe, response: Any, *, fallback: bool = False) -> bool:
    return response.status_code in _rejected_statuses(
        spec, fallback=fallback
    ) or _key_refused_by_reason(spec, response)


def _control_key_refused(spec: ProviderProbe, response: Any) -> bool:
    statuses = (
        spec.control_rejected_statuses
        if spec.control_rejected_statuses is not None
        else _rejected_statuses(spec, fallback=True)
    )
    return response.status_code in statuses or _key_refused_by_reason(spec, response)


def _builds_unset_url(spec: ProviderProbe, values: Mapping[str, str], url: str) -> bool:
    """Whether ``url``, built under a configured base, is the very URL the probe builds
    with no base set: the provider's own address."""
    unset = {
        name: value for name, value in values.items() if name not in spec.base_aliases
    }
    try:
        return spec.build(unset).url == url
    except (KeyError, ValueError):
        return False


def _key_groups(
    spec: ProviderProbe, values: Mapping[str, str]
) -> list[tuple[tuple[str, ...], str]]:
    """Group present primary and alternate aliases by stripped key value."""
    by_value: dict[str, list[str]] = {}
    for alias in (*spec.aliases, *spec.alternate_aliases):
        raw = str(values.get(alias) or "").strip()
        if raw:
            by_value.setdefault(raw, []).append(alias)
    return [(tuple(aliases), value) for value, aliases in by_value.items()]


def _values_for_primary(
    spec: ProviderProbe, values: Mapping[str, str], value: str
) -> dict[str, str]:
    """Copy ``values`` with one key under ``spec.aliases[0]`` and alternates removed."""
    scoped = {
        key: val for key, val in values.items() if key not in spec.alternate_aliases
    }
    scoped[spec.aliases[0]] = value
    return scoped


def _relabel_result(
    result: ProbeResult, spec: ProviderProbe, aliases: tuple[str, ...]
) -> ProbeResult:
    if aliases == spec.aliases or len(spec.aliases) != 1:
        return result
    primary = spec.aliases[0]
    if primary not in result.aliases:
        return result
    remapped: list[str] = []
    for alias in result.aliases:
        if alias == primary:
            remapped.extend(aliases)
        else:
            remapped.append(alias)
    named = " + ".join(aliases)
    return replace(
        result,
        aliases=tuple(remapped),
        message=result.message.replace(primary, named),
    )


def _merge_probe_outcomes(
    provider: str, spec: ProviderProbe, outcomes: Sequence[ProbeResult]
) -> ProbeResult:
    if len(outcomes) == 1:
        return outcomes[0]
    failed = [result for result in outcomes if not result.ok]
    if not failed:
        aliases = tuple(
            dict.fromkeys(alias for result in outcomes for alias in result.aliases)
        )
        if any("lacks permission for this check" in r.message for r in outcomes):
            message = "; ".join(result.message for result in outcomes)
        else:
            message = f"{spec.label} accepted {' and '.join(aliases)}"
        return ProbeResult(provider, spec.label, aliases, True, message)
    rejected = any(result.rejected for result in failed)
    retryable = all(result.retryable for result in failed) and not rejected
    unverified = all(result.unverified for result in failed) and not rejected
    source = [result for result in failed if result.rejected] if rejected else failed
    reason_code = next(
        (
            result.reason_code
            for result in source
            if not result.retryable and result.reason_code
        ),
        next(
            (
                result.reason_code
                for result in failed
                if not result.retryable and result.reason_code
            ),
            next((result.reason_code for result in failed if result.reason_code), ""),
        ),
    )
    aliases = tuple(
        dict.fromkeys(alias for result in source for alias in result.aliases)
    )
    message = "; ".join(dict.fromkeys(result.message for result in failed))
    return ProbeResult(
        provider,
        spec.label,
        aliases,
        False,
        message,
        retryable=retryable,
        rejected=rejected,
        unverified=unverified,
        reason_code=reason_code,
    )


def probe(provider: str, values: Mapping[str, str]) -> ProbeResult:
    """Exercise one provider's credentials (callers pass providers that ``applies``).

    For a provider with alternate key names, each distinct non-empty value is checked
    once and the outcomes are combined; a shared value sends one request and names every
    alias that holds it.
    """
    spec = PROVIDER_PROBES[provider]
    if spec.alternate_aliases and len(spec.aliases) == 1:
        groups = _key_groups(spec, values)
        if groups:
            outcomes = [
                _relabel_result(
                    _probe_single(
                        provider, spec, _values_for_primary(spec, values, value)
                    ),
                    spec,
                    aliases,
                )
                for aliases, value in groups
            ]
            return _merge_probe_outcomes(provider, spec, outcomes)
    return _probe_single(provider, spec, values)


def _probe_single(
    provider: str, spec: ProviderProbe, values: Mapping[str, str]
) -> ProbeResult:
    named = " + ".join(spec.aliases)
    base_name, _ = configured_base(values, spec.base_aliases)
    at = f" at {base_name}" if base_name else ""
    # A base that cannot be called or answers off the API is the base's fault, not the key's.
    base_fault = (base_name,) if base_name else spec.aliases

    def failed(
        aliases: tuple[str, ...],
        message: str,
        *,
        retryable: bool = False,
        rejected: bool = False,
        url_refused: bool = False,
        reason_code: str = "",
    ) -> ProbeResult:
        if provider == "livekit":
            if url_refused:
                message = LIVEKIT_URL_REFUSED_MESSAGE
            elif rejected:
                message = LIVEKIT_KEYS_REJECTED_MESSAGE
            else:
                message = LIVEKIT_CHECK_FAILED_MESSAGE
        return ProbeResult(
            provider,
            spec.label,
            aliases,
            False,
            message,
            retryable=retryable,
            rejected=rejected,
            reason_code=reason_code,
        )

    sent_base = base_name
    try:
        request = spec.build(values)
        if base_name and _builds_unset_url(spec, values, request.url):
            # The provider's own address, as an unset base builds it: sent the same
            # way, so the provider's answer reads the same.
            sent_base = ""
        response = _request(
            request.method,
            request.url,
            base_name=sent_base,
            own_server=spec.own_server,
            headers=dict(request.headers),
            json={} if request.method == "POST" else None,
            timeout=PROBE_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except (BaseUrlRefused, ConnectionError) as exc:
        return failed(base_fault, f"{spec.label} check could not run: {exc}")
    except SsrfBlocked as exc:
        return failed(
            spec.aliases,
            f"{spec.label} URL refused: {exc}",
            url_refused=True,
        )
    except requests.RequestException as exc:
        logger.warning(
            "credential_probe_unreachable",
            provider=provider,
            error=type(exc).__name__,
        )
        return failed(
            base_fault,
            (
                f"{spec.label} is unreachable{at} ({type(exc).__name__}); "
                f"check {base_name}"
                if base_name
                else f"Couldn't reach {spec.label} ({type(exc).__name__}); try again"
            ),
            retryable=True,
            reason_code="unreachable",
        )
    # A malformed URL/secret must not 500 preflight.
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "credential_probe_could_not_run",
            provider=provider,
            error=type(exc).__name__,
        )
        return failed(
            spec.aliases,
            f"{spec.label} check could not run ({type(exc).__name__}); check {named}",
            reason_code="provider_error",
        )
    compatible_checked = False
    fallback_builder: Callable[[Mapping[str, str]], ProbeRequest | None] | None = (
        spec.compatible_fallback
    )
    fallback_failed: str | None = None
    first_status = response.status_code
    if (
        sent_base
        and spec.compatible_fallback is not None
        and response.status_code >= 400
        and not _is_transient_status(response.status_code)
        and (
            not _key_refused(spec, response)
            or (
                spec.fallback_on_forbidden_base
                and response.status_code == 403
                and not _key_refused_by_reason(spec, response)
            )
        )
    ):
        # The base answered the model list with a request error, not a key error. Ask the call the
        # agent itself makes; an empty body is enough to learn whether the key is accepted.
        try:
            response = _fallback_call(spec, values, base_name)
            compatible_checked = True
            if (
                spec.compatible_fallback_retry is not None
                and not _key_refused_by_reason(spec, response)
                and (
                    response.status_code == 404
                    or (spec.fallback_on_forbidden_base and response.status_code == 403)
                )
            ):
                retry_req = spec.compatible_fallback_retry(values)
                if retry_req is not None:
                    fallback_builder = spec.compatible_fallback_retry
                    response = _send_fallback_request(retry_req, base_name)
        except Exception as exc:  # noqa: BLE001 - reported below, never a pass
            logger.warning(
                "credential_probe_fallback_failed",
                provider=provider,
                error=type(exc).__name__,
            )
            compatible_checked = False
            fallback_failed = type(exc).__name__
    elif response.status_code in {401, 403} and _scope_limited(
        response, spec.scope_limited_markers
    ):
        logger.info(
            "credential_probe_scope_limited",
            provider=provider,
            status=response.status_code,
        )
        return ProbeResult(
            provider,
            spec.label,
            spec.aliases,
            True,
            f"{spec.label}{at} recognised {named}, but the key lacks permission "
            f"for this check (HTTP {response.status_code}); treated as valid",
        )
    if 300 <= response.status_code < 400:
        return failed(
            base_fault,
            f"{spec.label}{at} redirected the check (HTTP {response.status_code});"
            f" check {base_name or named}",
            reason_code="provider_error",
        )
    if (
        compatible_checked
        and spec.fallback_on_forbidden_base
        and response.status_code == 403
        and not _key_refused_by_reason(spec, response)
        and _fallback_scope_limited(response, spec.fallback_scope_limited_patterns)
    ):
        control_resp = _invalid_key_control_response(
            provider, spec, values, base_name, builder=fallback_builder
        )
        if control_resp is not None and _control_key_refused(spec, control_resp):
            logger.info(
                "credential_probe_scope_limited",
                provider=provider,
                status=response.status_code,
                **_safe_error_diagnostics(response, submitted_values=values.values()),
            )
            return ProbeResult(
                provider,
                spec.label,
                spec.aliases,
                True,
                f"{spec.label}{at} recognised {named}, but the key lacks permission "
                f"for this check (HTTP {response.status_code}); treated as valid",
            )
        if control_resp is None:
            return failed(
                base_fault,
                f"{spec.label}{at} returned HTTP {response.status_code} for {named}, "
                f"and the verification check could not run; check {base_name}",
                retryable=True,
                reason_code="unreachable",
            )
        if _is_transient_status(control_resp.status_code):
            logger.warning(
                "credential_probe_transient_status",
                provider=provider,
                status=control_resp.status_code,
            )
            return failed(
                base_fault,
                f"{spec.label}{at} returned HTTP {control_resp.status_code}; try again",
                retryable=True,
                reason_code="provider_error",
            )
    if _key_refused(spec, response, fallback=compatible_checked):
        logger.warning(
            "credential_probe_rejected",
            provider=provider,
            status=response.status_code,
            **_safe_error_diagnostics(response, submitted_values=values.values()),
        )
        if provider == "agentcc":
            probed_host = _probe_host_label(request.url)
            host_note = f" ({probed_host})" if probed_host else ""
            rejection_message = (
                f"{spec.label}{at}{host_note} rejected {named} "
                f"(HTTP {response.status_code}); set AGENTCC_BASE_URL if using a "
                "different gateway"
            )
        else:
            rejection_message = (
                f"{spec.label}{at} rejected {named} (HTTP {response.status_code})"
            )
        return failed(
            spec.aliases,
            rejection_message,
            rejected=True,
            reason_code="auth_rejected",
        )
    if _is_transient_status(response.status_code):
        logger.warning(
            "credential_probe_transient_status",
            provider=provider,
            status=response.status_code,
        )
        return failed(
            base_fault,
            f"{spec.label}{at} returned HTTP {response.status_code}; try again",
            retryable=True,
            reason_code="provider_error",
        )
    if compatible_checked and response.status_code < 400:
        return ProbeResult(
            provider,
            spec.label,
            spec.aliases,
            True,
            f"{spec.label}{at} accepted {named} (it has no model list; checked with a chat call)",
        )
    if compatible_checked and response.status_code in {400, 422}:
        # An empty body is refused with a request error whether or not the key is good on some providers.
        # The same call with a key that cannot be valid tells them apart: only a base that refuses that one
        # as a key error has said the real key was accepted.
        return _verdict_against_an_invalid_key(
            provider,
            spec,
            values,
            base_name,
            named,
            at,
            response.status_code,
            builder=fallback_builder,
        )
    if (
        compatible_checked
        and spec.fallback_not_found_control
        and response.status_code == 404
    ):
        control_resp = _invalid_key_control_response(
            provider, spec, values, base_name, builder=fallback_builder
        )
        if control_resp is not None and _control_key_refused(spec, control_resp):
            return ProbeResult(
                provider,
                spec.label,
                spec.aliases,
                True,
                f"{spec.label}{at} accepted {named} (it has no model list; checked with a chat call)",
            )
    if fallback_failed is not None:
        return failed(
            base_fault,
            f"{spec.label}{at} returned HTTP {first_status} for its model list, and the chat-call check of"
            f" {named} could not run ({fallback_failed}); check {base_name}",
            retryable=True,
            reason_code="unreachable",
        )
    if response.status_code >= 400:
        logger.warning(
            "credential_probe_http_error",
            provider=provider,
            status=response.status_code,
        )
        return failed(
            base_fault,
            f"{spec.label}{at} returned HTTP {response.status_code} for {named}",
            reason_code="provider_error",
        )
    return ProbeResult(
        provider, spec.label, spec.aliases, True, f"{spec.label}{at} accepted {named}"
    )


def _probe_timed_out(
    provider: str,
    values: Mapping[str, str],
    *,
    aliases: tuple[str, ...] | None = None,
) -> ProbeResult:
    spec = PROVIDER_PROBES[provider]
    base_name, _ = configured_base(values, spec.base_aliases)
    at = f" at {base_name}" if base_name else ""
    base_fault = (base_name,) if base_name else (aliases or spec.aliases)
    logger.warning("credential_probe_timed_out", provider=provider)
    if provider == "livekit":
        message = LIVEKIT_CHECK_FAILED_MESSAGE
    elif base_name:
        message = f"{spec.label}{at} did not answer in time; check {base_name}"
    else:
        message = f"{spec.label} did not answer in time; try again"
    return ProbeResult(provider, spec.label, base_fault, False, message, retryable=True)


def _probe_tasks(
    values: Mapping[str, str],
) -> tuple[list[str], list[tuple[str, Mapping[str, str], tuple[str, ...]]]]:
    providers: list[str] = []
    tasks: list[tuple[str, Mapping[str, str], tuple[str, ...]]] = []
    for name, spec in PROVIDER_PROBES.items():
        if spec.alternate_aliases and len(spec.aliases) == 1:
            groups = _key_groups(spec, values)
            if not groups:
                continue
            providers.append(name)
            for aliases, value in groups:
                tasks.append((name, _values_for_primary(spec, values, value), aliases))
        elif spec.applies(values):
            providers.append(name)
            tasks.append((name, values, spec.aliases))
    return providers, tasks


def probe_all(values: Mapping[str, str]) -> list[ProbeResult]:
    """Probe every provider whose credentials are present, concurrently within a
    bounded wall-clock budget. Order follows the registry. A key given under an
    alternate name is probed as its provider's and reported under the name given;
    distinct values under multiple aliases for the same provider are each probed."""
    return _probe_all(values)


def _probe_all(values: Mapping[str, str]) -> list[ProbeResult]:
    providers, tasks = _probe_tasks(values)
    if not tasks:
        return []
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=min(len(tasks), PROBE_ALL_MAX_WORKERS)
    )
    submitted = [
        (name, task_values, aliases, executor.submit(probe, name, task_values))
        for name, task_values, aliases in tasks
    ]
    done: set[concurrent.futures.Future[ProbeResult]] = set()
    all_done = False
    try:
        done, not_done = concurrent.futures.wait(
            [future for _, _, _, future in submitted],
            timeout=PROBE_ALL_BUDGET_SECONDS,
        )
        all_done = not not_done
    finally:
        executor.shutdown(wait=all_done, cancel_futures=True)
    by_provider: dict[str, list[ProbeResult]] = {name: [] for name in providers}
    for name, task_values, aliases, future in submitted:
        spec = PROVIDER_PROBES[name]
        if future in done:
            try:
                outcome = _relabel_result(future.result(), spec, aliases)
            except Exception as exc:  # noqa: BLE001 - never 500 preflight
                logger.warning(
                    "credential_probe_could_not_run",
                    provider=name,
                    error=type(exc).__name__,
                )
                message = LIVEKIT_CHECK_FAILED_MESSAGE
                if name != "livekit":
                    message = (
                        f"{spec.label} check could not run ({type(exc).__name__}); "
                        f"check {' + '.join(aliases)}"
                    )
                outcome = ProbeResult(name, spec.label, aliases, False, message)
        else:
            outcome = _probe_timed_out(name, task_values, aliases=aliases)
        by_provider[name].append(outcome)
    return [
        _merge_probe_outcomes(name, PROVIDER_PROBES[name], by_provider[name])
        for name in providers
    ]


def _dispatched_identities(livekit_api: Any, listing: dict[str, Any]) -> set[str]:
    response = json_format.ParseDict(
        listing, livekit_api.ListAgentDispatchResponse(), ignore_unknown_fields=True
    )
    return {
        job.state.participant_identity
        for dispatch in response.agent_dispatches
        for job in dispatch.state.jobs
        if job.state.participant_identity
    }


def probe_livekit_agent(
    agent_name: str, values: Mapping[str, str]
) -> ProbeResult | None:
    agent_name = str(agent_name or "").strip()
    if not agent_name or not all(
        str(values.get(alias) or "").strip() for alias in LIVEKIT_ALIASES
    ):
        return None

    def result(
        ok: bool, message: str, retryable: bool = False, rejected: bool = False
    ) -> ProbeResult:
        return ProbeResult(
            "livekit_target",
            "LiveKit agent",
            LIVEKIT_ALIASES,
            ok,
            message,
            agent_name if ok else "",
            retryable,
            rejected,
        )

    try:
        livekit_api = load_extra("livekit.api", "voice")
    except ImportError:
        logger.warning("livekit_agent_probe_unavailable", exc_info=True)
        return result(False, "Install the voice extra to check LiveKit.")

    room = f"_preflight_agent_{uuid.uuid4().hex[:8]}"
    try:
        base = _livekit_base_url(values["LIVEKIT_URL"])
    except ValueError:
        return result(False, LIVEKIT_URL_REFUSED_MESSAGE)
    token = (
        _livekit_token(livekit_api, values)
        .with_grants(
            livekit_api.VideoGrants(
                room_create=True, room_admin=True, room_list=True, room=room
            )
        )
        .to_jwt()
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    budget = time.perf_counter() + LIVEKIT_PROBE_BUDGET_SECONDS

    def call(
        service: str, method: str, body: dict[str, Any], deadline: float = 0.0
    ) -> dict[str, Any]:
        return _livekit_call(base, headers, service, method, body, deadline or budget)

    try:
        call(
            "RoomService",
            "CreateRoom",
            {"name": room, "empty_timeout": LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS + 15},
        )
        try:
            dispatch = call(
                "AgentDispatchService",
                "CreateDispatch",
                {"agent_name": agent_name, "room": room},
            )
            dispatch_id = dispatch.get("id") or ""
            deadline = time.monotonic() + LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS
            while dispatch_id and time.monotonic() < deadline:
                identities = _dispatched_identities(
                    livekit_api,
                    call(
                        "AgentDispatchService",
                        "ListDispatch",
                        {"dispatch_id": dispatch_id, "room": room},
                    ),
                )
                if identities:
                    listing = call("RoomService", "ListParticipants", {"room": room})
                    if any(
                        item.get("identity") in identities
                        for item in listing.get("participants") or []
                    ):
                        return result(
                            True, f"LiveKit agent '{agent_name}' joined a test room"
                        )
                time.sleep(LIVEKIT_AGENT_POLL_SECONDS)
        finally:
            try:
                call(
                    "RoomService",
                    "DeleteRoom",
                    {"room": room},
                    time.perf_counter() + PROBE_TIMEOUT_SECONDS,
                )
            except (requests.RequestException, ValueError):
                logger.warning(
                    "livekit_agent_probe_room_cleanup_failed", room=room, exc_info=True
                )
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 0
        if status in {401, 403}:
            return ProbeResult(
                "livekit_target",
                "LiveKit agent",
                LIVEKIT_ALIASES,
                False,
                LIVEKIT_KEYS_REJECTED_MESSAGE,
                rejected=True,
                reason_code="auth_rejected",
            )
        logger.warning("livekit_agent_probe_http_error", status=status, exc_info=True)
        return ProbeResult(
            "livekit_target",
            "LiveKit agent",
            LIVEKIT_ALIASES,
            False,
            LIVEKIT_CHECK_FAILED_MESSAGE,
            retryable=_is_transient_status(status),
            reason_code="provider_error",
        )
    except SsrfBlocked:
        return result(False, LIVEKIT_URL_REFUSED_MESSAGE)
    except (ValueError, json_format.ParseError):
        logger.warning("livekit_agent_probe_bad_response", exc_info=True)
        return ProbeResult(
            "livekit_target",
            "LiveKit agent",
            LIVEKIT_ALIASES,
            False,
            LIVEKIT_CHECK_FAILED_MESSAGE,
            retryable=True,
            reason_code="provider_error",
        )
    except requests.RequestException:
        logger.warning("livekit_agent_probe_unreachable", exc_info=True)
        return ProbeResult(
            "livekit_target",
            "LiveKit agent",
            LIVEKIT_ALIASES,
            False,
            LIVEKIT_CHECK_FAILED_MESSAGE,
            retryable=True,
            reason_code="unreachable",
        )
    logger.warning("livekit_agent_probe_no_join", agent_name=agent_name)
    return ProbeResult(
        "livekit_target",
        "LiveKit agent",
        LIVEKIT_ALIASES,
        False,
        f"No agent named '{agent_name}' joined a test room within "
        f"{LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS}s; check the agent name and that "
        "the agent is running on this LiveKit project, or try again if it just "
        "started",
        retryable=True,
        reason_code="worker_not_joined",
    )


LIVEKIT_ROUTING_ALIASES = (*LIVEKIT_ALIASES, "LIVEKIT_AGENT_NAME")
LIVEKIT_KEY_ALIASES = ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
# Twirp answers a service the server does not expose with 404 (bad_route) or 501
# (unimplemented); self-hosted LiveKit has no PhoneNumberService.
_LIVEKIT_NO_PHONE_NUMBER_SERVICE = frozenset({404, 501})


@dataclass(frozen=True)
class CloudPhoneNumber:
    e164: str
    rule_ids: frozenset[str]


def _cloud_phone_numbers(items: list[dict[str, Any]]) -> list[CloudPhoneNumber]:
    numbers = []
    for item in items:
        rule_ids = [
            item.get("sip_dispatch_rule_id"),
            *(item.get("sip_dispatch_rule_ids") or []),
        ]
        numbers.append(
            CloudPhoneNumber(
                str(item.get("e164_format") or "").strip(),
                frozenset(str(rule_id) for rule_id in rule_ids if rule_id),
            )
        )
    return numbers


def _accepts_caller(allowed: Iterable[str], caller_number: str) -> bool:
    allowed = list(allowed)
    return not caller_number or not allowed or caller_number in allowed


def _rule_pin(rule: Any) -> str:
    kind = rule.rule.WhichOneof("rule")
    return str(getattr(rule.rule, kind).pin) if kind else ""


def _phone_routing_verdict(
    phone_number: str,
    agent_name: str,
    caller_number: str,
    cloud_numbers: Sequence[CloudPhoneNumber],
    trunks: Sequence[Any],
    rules: Sequence[Any],
) -> tuple[bool, str]:
    """Decide, from a LiveKit project's listings, whether a number reaches one agent.

    ``trunks`` and ``rules`` are LiveKit ``SIPInboundTrunkInfo`` and
    ``SIPDispatchRuleInfo`` messages. Trunk selection follows LiveKit's own order: a
    trunk that lists the number wins; otherwise the project's default trunk (one that
    lists no numbers) takes every call.
    """
    owned = [item for item in cloud_numbers if item.e164 == phone_number]
    listing = [trunk for trunk in trunks if phone_number in trunk.numbers]
    holding = listing or [trunk for trunk in trunks if not trunk.numbers]
    if not owned and not holding:
        return False, (
            f"{phone_number} is not on this LiveKit project: no LiveKit phone "
            "number or inbound trunk lists or accepts it"
        )
    if len(holding) > 1:
        names = ", ".join(sorted(trunk.name or trunk.sip_trunk_id for trunk in holding))
        what = "list" if listing else "accept any number, including"
        return False, (
            f"{len(holding)} inbound trunks {what} {phone_number} ({names}); keep "
            "one so LiveKit knows where to send our call"
        )
    for trunk in holding:
        if not _accepts_caller(trunk.allowed_numbers, caller_number):
            return False, (
                f"inbound trunk {trunk.name or trunk.sip_trunk_id} only accepts "
                f"calls from its allowed numbers; add {caller_number}, the number "
                "we call from"
            )
    trunk_ids = {trunk.sip_trunk_id for trunk in holding}
    assigned = (
        frozenset().union(*(item.rule_ids for item in owned)) if owned else frozenset()
    )
    candidates = [
        rule for rule in rules if _accepts_caller(rule.inbound_numbers, caller_number)
    ]
    specific = [
        rule
        for rule in candidates
        if rule.sip_dispatch_rule_id in assigned
        or phone_number in rule.numbers
        or trunk_ids & set(rule.trunk_ids)
    ]
    catch_all = [rule for rule in candidates if not rule.trunk_ids and not rule.numbers]
    applying = specific or catch_all
    if not applying:
        return False, (
            f"no dispatch rule routes calls to {phone_number}, so our call would "
            "ring into an empty room"
        )
    if any(_rule_pin(rule) for rule in applying):
        return False, (
            f"the dispatch rule for {phone_number} asks callers for a PIN, which "
            "our simulator cannot enter; use a rule without a PIN"
        )
    agents = {
        agent.agent_name.strip()
        for rule in applying
        for agent in rule.room_config.agents
        if agent.agent_name.strip()
    }
    if not agents:
        return False, (
            f"the dispatch rule for {phone_number} names no agent; add "
            f"'{agent_name}' to the rule's agents"
        )
    if agent_name not in agents:
        return False, (
            f"calls to {phone_number} go to {', '.join(sorted(agents))}, "
            f"not '{agent_name}'"
        )
    if len(agents) > 1:
        others = ", ".join(sorted(agents - {agent_name}))
        return False, (
            f"calls to {phone_number} also go to {others}; route this number "
            f"to '{agent_name}' only"
        )
    message = f"calls to {phone_number} are dispatched to '{agent_name}' only"
    if holding:
        message += (
            "; your carrier must also forward this number to LiveKit, which only "
            "a call can prove"
        )
    return True, message


def probe_livekit_phone_routing(
    phone_number: str, values: Mapping[str, str], caller_number: str = ""
) -> ProbeResult | None:
    phone_number = str(phone_number or "").strip()
    agent_name = str(values.get("LIVEKIT_AGENT_NAME") or "").strip()
    if (
        not phone_number
        or not agent_name
        or not all(str(values.get(alias) or "").strip() for alias in LIVEKIT_ALIASES)
    ):
        return None

    def result(
        ok: bool, message: str, retryable: bool = False, rejected: bool = False
    ) -> ProbeResult:
        return ProbeResult(
            "livekit_routing",
            "LiveKit phone routing",
            LIVEKIT_KEY_ALIASES if rejected else LIVEKIT_ROUTING_ALIASES,
            ok,
            message,
            agent_name if ok else "",
            retryable,
            rejected,
        )

    try:
        livekit_api = load_extra("livekit.api", "voice")
    except ImportError:
        logger.warning("livekit_routing_probe_unavailable", exc_info=True)
        return result(False, "Install the voice extra to check LiveKit.")

    try:
        base = _livekit_base_url(values["LIVEKIT_URL"])
    except ValueError:
        return result(False, LIVEKIT_URL_REFUSED_MESSAGE)
    token = (
        _livekit_token(livekit_api, values)
        .with_sip_grants(livekit_api.SIPGrants(admin=True))
        .to_jwt()
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    budget = time.perf_counter() + LIVEKIT_PROBE_BUDGET_SECONDS

    def listing(service: str, method: str) -> dict[str, Any]:
        return _livekit_call(base, headers, service, method, {}, budget)

    try:
        trunks = json_format.ParseDict(
            listing("SIP", "ListSIPInboundTrunk"),
            livekit_api.ListSIPInboundTrunkResponse(),
            ignore_unknown_fields=True,
        ).items
        rules = json_format.ParseDict(
            listing("SIP", "ListSIPDispatchRule"),
            livekit_api.ListSIPDispatchRuleResponse(),
            ignore_unknown_fields=True,
        ).items
        try:
            cloud_numbers = _cloud_phone_numbers(
                list(
                    listing("PhoneNumberService", "ListPhoneNumbers").get("items") or []
                )
            )
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            # The key already listed trunks and rules, so a 401/403 here means it
            # lacks phone-number access, not that it is wrong.
            if status not in _LIVEKIT_NO_PHONE_NUMBER_SERVICE | {401, 403}:
                raise
            cloud_numbers = []
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 0
        if status in {401, 403}:
            return result(False, LIVEKIT_KEYS_REJECTED_MESSAGE, rejected=True)
        logger.warning("livekit_routing_probe_http_error", status=status, exc_info=True)
        return result(False, LIVEKIT_CHECK_FAILED_MESSAGE, _is_transient_status(status))
    except SsrfBlocked:
        return result(False, LIVEKIT_URL_REFUSED_MESSAGE)
    except (ValueError, json_format.ParseError):
        logger.warning("livekit_routing_probe_bad_response", exc_info=True)
        return result(False, LIVEKIT_CHECK_FAILED_MESSAGE, retryable=True)
    except requests.RequestException:
        logger.warning("livekit_routing_probe_unreachable", exc_info=True)
        return result(False, LIVEKIT_CHECK_FAILED_MESSAGE, retryable=True)
    ok, message = _phone_routing_verdict(
        phone_number, agent_name, caller_number, cloud_numbers, trunks, rules
    )
    return result(ok, message)


def probe_provider_target(
    connector: str, target_id: str, values: Mapping[str, str]
) -> ProbeResult | None:
    """Verify that a connected provider target exists and belongs to this key.

    A list endpoint only proves that the credential is valid. It says nothing
    about the assistant/agent ID the user entered, which otherwise fails much
    later inside the guest runtime. Keep this read-only and provider-generic:
    each supported connector contributes only its target lookup endpoint.
    """
    connector = str(connector or "").strip().lower()
    target_id = str(target_id or "").strip()
    if not target_id:
        return None
    if connector == "livekit":
        return probe_livekit_agent(target_id, values)

    escaped_id = quote(target_id, safe="")
    if connector == "vapi":
        label = "Vapi assistant"
        alias = "VAPI_API_KEY"
        url = f"https://api.vapi.ai/assistant/{escaped_id}"
    elif connector == "retell":
        label = "Retell voice agent"
        alias = "RETELL_API_KEY"
        url = f"https://api.retellai.com/get-agent/{escaped_id}"
    elif connector == "retell_chat":
        label = "Retell chat agent"
        alias = "RETELL_API_KEY"
        url = f"https://api.retellai.com/get-chat-agent/{escaped_id}"
    else:
        return None

    api_key = str(values.get(alias) or "").strip()
    if not api_key:
        return None

    aliases = (alias,)
    provider = f"{connector}_target"
    try:
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        return ProbeResult(
            provider,
            label,
            aliases,
            False,
            f"{label} lookup is unreachable ({type(exc).__name__}); retry Preflight",
            retryable=True,
            reason_code="unreachable",
        )

    if response.status_code == 404:
        return ProbeResult(
            provider,
            label,
            aliases,
            False,
            f"{label} ID was not found or is not accessible with {alias}",
            reason_code="not_found",
        )
    if response.status_code in {401, 403}:
        return ProbeResult(
            provider,
            label,
            aliases,
            False,
            f"{label} lookup rejected {alias} (HTTP {response.status_code})",
            rejected=True,
            reason_code="auth_rejected",
        )
    if response.status_code >= 400:
        return ProbeResult(
            provider,
            label,
            aliases,
            False,
            f"{label} ID could not be validated (HTTP {response.status_code})",
            reason_code="provider_error",
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    name_field = "name" if connector == "vapi" else "agent_name"
    target_name = (
        str(body.get(name_field) or "").strip()[:255] if isinstance(body, dict) else ""
    )
    return ProbeResult(
        provider,
        label,
        aliases,
        True,
        f"{label} ID exists and is accessible with {alias}",
        target_name,
    )
