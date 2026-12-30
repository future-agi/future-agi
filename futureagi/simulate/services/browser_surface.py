"""Authoritative validation and projection for Browser & Computer-Use (CUA) surfaces.

Single source of truth shared by:
- ``HarnessJobCreateSerializer.validate_metadata`` (rejects SSRF / invalid types with 400),
- ``update_environment_surface_sites`` (service-layer atomic PATCH for allowed/simulated sites),
- ``environment_detail`` (projects ``world.surface`` for World & tools + Settings),
- ``build_call_execution_detail`` (projects ``visual_evidence`` for CallDrawer replay).
"""

from __future__ import annotations

import ipaddress
import re
import zoneinfo
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, TypedDict
from urllib.parse import urlsplit

from django.core.exceptions import ObjectDoesNotExist

from simulate.constants.remote_browser import (
    HARD_SESSION_CEILING_S,
    BrowserEgressPolicy,
    RemoteBrowserProvider,
    validate_remote_browser_endpoint,
)


class RemoteBrowserSummaryOutput(TypedDict):
    provider: str | None
    egress_policy: str
    solve_captcha: bool
    record_session: bool
    block_heavy_media: bool
    stealth: str
    verified: bool
    session_timeout_s: int


class UrlGymSummaryOutput(TypedDict):
    track: str | None
    mode: str | None
    target_url: str | None
    capture_epoch_ms: int | None
    archive_digest: str | None
    origins_count: int | None


class CuaGuardsSummary(TypedDict, total=False):
    passed_guards: bool
    egress_blocked_count: int
    cdp_blocked_count: int
    stuck_loop_detected: bool
    write_blocked_count: int
    ssrf_blocked_count: int
    agent_write_blocked_count: int
    agent_ssrf_blocked_count: int
    telemetry_write_blocked_count: int
    subresource_dropped_count: int
    telemetry_blocked_count: int
    blocked_actions: list[dict[str, Any]]
    cua_sublayers: list[str]
    live_web_health: dict[str, Any]


def _normalize_cua_guards(raw: Any) -> CuaGuardsSummary | None:
    if not isinstance(raw, Mapping):
        return None
    normalized: dict[str, Any] = dict(raw)
    if (
        "agent_write_blocked_count" in normalized
        and "write_blocked_count" not in normalized
    ):
        normalized["write_blocked_count"] = normalized["agent_write_blocked_count"]
    if (
        "agent_ssrf_blocked_count" in normalized
        and "ssrf_blocked_count" not in normalized
    ):
        normalized["ssrf_blocked_count"] = normalized["agent_ssrf_blocked_count"]
    return normalized  # type: ignore[return-value]


class CuaCertificationCheckOutput(TypedDict):
    name: str
    status: str
    passed: bool
    duration_ms: int
    detail: str


class CuaCertificationOutput(TypedDict):
    schema_version: str
    certified: bool
    passed_count: int
    total_checks: int
    checks: list[CuaCertificationCheckOutput]


class ProceduralCoverageOutput(TypedDict):
    schema_version: str
    total_variants: int
    kept_count: int
    dropped_impossible_count: int
    dropped_too_hard_count: int
    dropped_trivial_count: int
    dropped_ungraded_count: int
    k: int
    splits: dict[str, Any]


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_INTERNAL_SUFFIXES = (
    ".internal",
    ".local",
    ".localhost",
    ".home.arpa",
    ".intranet",
    ".corp",
    ".lan",
)
_EXACT_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$"
)
_WORKS_BY_CHOICES = frozenset({"page", "screen"})
_REMOTE_BROWSER_ALLOWED_KEYS = frozenset(
    {
        "provider",
        "credential_alias",
        "project_id",
        "endpoint",
        "session_timeout_s",
        "stealth",
        "verified",
        "proxy",
        "solve_captcha",
        "record_session",
        "block_heavy_media",
    }
)
_REMOTE_PROXY_ALLOWED_KEYS = frozenset({"mode", "country", "url_alias"})
_REMOTE_PROXY_MODES = frozenset({"none", "provider_residential", "byo"})
_REMOTE_STEALTH_CHOICES = frozenset({"off", "basic", "advanced"})
_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ISO_COUNTRY_RE = re.compile(r"^[A-Za-z]{2}$")
RESERVED_PLATFORM_SECRET_ALIASES = frozenset(
    {
        "FI_POLICY_API_KEY",
        "ALK_SIMULATOR_API_KEY",
        "AGENTCC_API_KEY",
        "AGENTCC_GEMINI_KEY",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "FUTURE_AGI_OBSERVABILITY_API_KEY",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_SIMULATION_INGEST_API_KEY",
        "FI_SIMULATION_INGEST_SECRET_KEY",
    }
)
_RESERVED_ALIAS_TLDS = frozenset(
    {"test", "local", "invalid", "internal", "example", "localhost"}
)
_DETERMINISM_ALLOWED_KEYS = frozenset(
    {"capture_epoch_ms", "seed", "timezone", "locale", "freeze_clock"}
)
_BCP47_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$", re.ASCII)

DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
MIN_VIEWPORT_W, MAX_VIEWPORT_W = 320, 3840
MIN_VIEWPORT_H, MAX_VIEWPORT_H = 240, 2160
MAX_ACTION_LIMIT = 500
MAX_PARALLEL_BROWSERS = 100
MAX_SIMULATED_PAGES = 500
MAX_RESET_SECONDS = 300.0
MAX_WRITE_PATTERNS = 64
MAX_WRITE_PATTERN_LENGTH = 512
MAX_SITE_HOST_ALIASES = 64
MAX_CAPTURE_EPOCH_MS = 8_640_000_000_000_000
MAX_DETERMINISM_SEED = 0xFFFFFFFF


@lru_cache(maxsize=1)
def _valid_iana_timezones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones()) | {"UTC"}


class SurfaceValidationError(ValueError):
    """Raised when browser/desktop surface metadata fails validation."""

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = dict(errors)
        super().__init__(", ".join(f"{k}: {v}" for k, v in self.errors.items()))


def is_ip_literal(host: str) -> bool:
    stripped = host.strip("[]")
    try:
        ipaddress.ip_address(stripped)
        return True
    except ValueError:
        return False


def is_internal_or_single_label(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h or "." not in h:
        return True
    if h in _LOOPBACK_HOSTS:
        return True
    if is_ip_literal(h):
        return True
    return any(h.endswith(suffix) for suffix in _INTERNAL_SUFFIXES)


# Backwards-compatible internal aliases.
_is_ip_literal = is_ip_literal
_is_internal_or_single_label = is_internal_or_single_label


def _is_exact_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h or len(h) > 253:
        return False
    if _is_internal_or_single_label(h):
        return False
    return bool(_EXACT_HOST_RE.match(h))


def _canonical_allowed_sites(raw_sites: Any) -> tuple[list[str] | None, str | None]:
    """Validate and normalize allowed sites through the single strict ``browser_sites`` validator."""
    from simulate.services.browser_sites import _in_one_form
    from simulate.services.hosted_harness import HostedHarnessError

    try:
        return _in_one_form(raw_sites), None
    except HostedHarnessError as exc:
        return None, exc.message


def _site_matches_allowed(host: str, allowed_sites: list[str]) -> bool:
    """Return True if normalized ``host`` matches an entry in ``allowed_sites``."""
    h = host.strip().lower().rstrip(".")
    for pattern in allowed_sites:
        p = pattern.strip().lower().rstrip(".")
        if p.startswith("*."):
            base = p[2:]
            if h.endswith(f".{base}") and h != base:
                return True
        elif h == p:
            return True
    return False


def _validate_start_url(
    raw_url: Any,
    *,
    simulated_hosts: set[str],
    allowed_sites: list[str],
    aliased_hosts: set[str] | None = None,
) -> str | None:
    """Validate ``browser_first_page`` start URL; return error message or ``None`` if valid."""
    if not isinstance(raw_url, str):
        return "must be an http:// or https:// URL"
    text = raw_url.strip()
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return "must be a valid http:// or https:// URL"
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return "start URL must not include username or password credentials"
    try:
        port = parsed.port
    except ValueError:
        return "start URL has an invalid port"
    if port is not None:
        default_port = 80 if scheme == "http" else 443
        if port != default_port:
            return f"start URL must use the default port for {scheme}://"
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return "must be a valid http:// or https:// URL"
    resolved_aliased_hosts = aliased_hosts or set()
    if hostname not in simulated_hosts and hostname not in resolved_aliased_hosts:
        from simulate.services.browser_sites import _one_form

        normalized_host = _one_form(hostname)
        if normalized_host is None:
            return (
                f"first page host {hostname!r} must be a public domain or a declared "
                "simulated website"
            )
        if allowed_sites and not _site_matches_allowed(normalized_host, allowed_sites):
            return (
                f"first page host {normalized_host!r} must match one of the configured "
                "allowed sites"
            )
    return None


_UNSAFE_MEDIA_URL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\\]")
_SAFE_RELATIVE_MEDIA_URL_RE = re.compile(r"^/[^/\\\x00-\x20\x7f]")


def _is_safe_media_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or _UNSAFE_MEDIA_URL_CHARS_RE.search(raw):
        return False
    if raw.startswith("/"):
        return bool(_SAFE_RELATIVE_MEDIA_URL_RE.match(raw))
    parsed = urlsplit(raw)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _parse_loopback_target(raw: str) -> str | None:
    """Validate ``host:port`` points strictly to loopback (blocks SSRF to 169.254/RFC1918)."""
    text = raw.strip()
    if not text or "://" in text or "/" in text or "@" in text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end == -1 or end + 1 >= len(text) or text[end + 1] != ":":
            return None
        host = text[1:end].lower()
        port_text = text[end + 2 :]
    else:
        if text.count(":") != 1:
            return None
        host, port_text = text.rsplit(":", 1)
        host = host.lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    if not port_text.isdigit():
        return None
    port = int(port_text)
    if port < 1 or port > 65535:
        return None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _validate_viewport(raw: Any, field_name: str, errors: dict[str, str]) -> None:
    if isinstance(raw, bool):
        errors[field_name] = "must be an object with integer width and height"
        return
    if not isinstance(raw, Mapping):
        errors[field_name] = "must be an object with integer width and height"
        return
    width = raw.get("width", DEFAULT_VIEWPORT["width"])
    height = raw.get("height", DEFAULT_VIEWPORT["height"])
    if (
        isinstance(width, bool)
        or not isinstance(width, int)
        or not (MIN_VIEWPORT_W <= width <= MAX_VIEWPORT_W)
    ):
        errors[field_name] = (
            f"width must be an integer between {MIN_VIEWPORT_W} and {MAX_VIEWPORT_W}"
        )
        return
    if (
        isinstance(height, bool)
        or not isinstance(height, int)
        or not (MIN_VIEWPORT_H <= height <= MAX_VIEWPORT_H)
    ):
        errors[field_name] = (
            f"height must be an integer between {MIN_VIEWPORT_H} and {MAX_VIEWPORT_H}"
        )


def _safe_int(
    value: Any, default: int, *, min_value: int = 1, max_value: int | None = None
) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < min_value:
        return default
    if max_value is not None and parsed > max_value:
        return max_value
    return parsed


def _safe_float(
    value: Any,
    default: float,
    *,
    min_value: float = 0.1,
    max_value: float = MAX_RESET_SECONDS,
) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed < min_value or parsed > max_value:
        return default
    return parsed


def _validate_remote_browser(raw: Any, errors: dict[str, str]) -> None:
    if not isinstance(raw, Mapping):
        errors["remote_browser"] = "must be an object"
        return
    unknown = sorted(str(k) for k in raw if k not in _REMOTE_BROWSER_ALLOWED_KEYS)
    if unknown:
        errors["remote_browser"] = f"contains unknown keys: {', '.join(unknown)}"
        return
    raw_provider = raw.get("provider")
    if not isinstance(raw_provider, str) or not raw_provider.strip():
        errors["remote_browser"] = "provider must be a non-empty string"
        return
    provider = raw_provider.strip().lower()
    if provider not in RemoteBrowserProvider.values:
        errors["remote_browser"] = (
            f"unknown provider {provider!r}; expected one of "
            f"{', '.join(RemoteBrowserProvider.values)}"
        )
        return
    raw_alias = raw.get("credential_alias")
    if raw_alias is not None:
        if not isinstance(raw_alias, str):
            errors["remote_browser"] = "credential_alias must be a string"
            return
        alias = raw_alias.strip()
        if not alias:
            if provider != RemoteBrowserProvider.REMOTE_CDP:
                errors["remote_browser"] = "credential_alias must be a non-empty string"
                return
        elif len(alias) > 128 or _ALIAS_RE.fullmatch(alias) is None:
            errors["remote_browser"] = (
                "credential_alias must be a valid environment-variable identifier"
            )
            return
        elif alias.upper() in RESERVED_PLATFORM_SECRET_ALIASES:
            errors["remote_browser"] = (
                f"credential_alias {alias!r} is reserved for platform-internal secrets"
            )
            return
    raw_project = raw.get("project_id")
    if raw_project is not None:
        if not isinstance(raw_project, str) or not raw_project.strip():
            errors["remote_browser"] = "project_id must be a non-empty string or null"
            return
    raw_endpoint = raw.get("endpoint")
    if raw_endpoint is None:
        if provider == RemoteBrowserProvider.REMOTE_CDP:
            errors["remote_browser"] = "endpoint is required for remote_cdp"
            return
    else:
        if provider == RemoteBrowserProvider.BROWSERBASE:
            errors["remote_browser"] = "endpoint is not permitted for browserbase"
            return
        _, endpoint_err = validate_remote_browser_endpoint(raw_endpoint)
        if endpoint_err is not None:
            errors["remote_browser"] = endpoint_err
            return
    raw_timeout = raw.get("session_timeout_s")
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, int)
            or not (1 <= raw_timeout <= HARD_SESSION_CEILING_S)
        ):
            errors["remote_browser"] = (
                f"session_timeout_s must be an integer between 1 and {HARD_SESSION_CEILING_S}"
            )
            return
    raw_stealth = raw.get("stealth")
    if raw_stealth is not None:
        if (
            not isinstance(raw_stealth, str)
            or raw_stealth not in _REMOTE_STEALTH_CHOICES
        ):
            errors["remote_browser"] = (
                "stealth must be one of 'off', 'basic', 'advanced'"
            )
            return
    for flag_key in (
        "verified",
        "solve_captcha",
        "record_session",
        "block_heavy_media",
    ):
        if flag_key in raw and raw[flag_key] is not None:
            if not isinstance(raw[flag_key], bool):
                errors["remote_browser"] = f"{flag_key} must be a boolean"
                return
    raw_proxy = raw.get("proxy")
    if raw_proxy is not None:
        if not isinstance(raw_proxy, Mapping):
            errors["remote_browser"] = "proxy must be an object"
            return
        unknown_proxy = sorted(
            str(k) for k in raw_proxy if k not in _REMOTE_PROXY_ALLOWED_KEYS
        )
        if unknown_proxy:
            errors["remote_browser"] = (
                f"proxy contains unknown keys: {', '.join(unknown_proxy)}"
            )
            return
        raw_mode = raw_proxy.get("mode")
        if raw_mode is None:
            proxy_mode = "none"
        elif isinstance(raw_mode, str) and raw_mode in _REMOTE_PROXY_MODES:
            proxy_mode = raw_mode
        else:
            errors["remote_browser"] = (
                "proxy.mode must be one of 'none', 'provider_residential', 'byo'"
            )
            return
        raw_country = raw_proxy.get("country")
        if raw_country is not None:
            if (
                not isinstance(raw_country, str)
                or _ISO_COUNTRY_RE.fullmatch(raw_country.strip()) is None
            ):
                errors["remote_browser"] = (
                    "proxy.country must be a 2-letter ISO country code or null"
                )
                return
        raw_url_alias = raw_proxy.get("url_alias")
        if proxy_mode == "byo":
            if (
                not isinstance(raw_url_alias, str)
                or not raw_url_alias.strip()
                or len(raw_url_alias.strip()) > 128
                or _ALIAS_RE.fullmatch(raw_url_alias.strip()) is None
            ):
                errors["remote_browser"] = (
                    "proxy.url_alias must be a valid non-empty secret alias when "
                    "proxy.mode is 'byo'"
                )
                return
            if raw_url_alias.strip().upper() in RESERVED_PLATFORM_SECRET_ALIASES:
                errors["remote_browser"] = (
                    f"proxy.url_alias {raw_url_alias.strip()!r} is reserved for "
                    "platform-internal secrets"
                )
                return
        elif raw_url_alias is not None:
            errors["remote_browser"] = (
                "proxy.url_alias is only allowed when proxy.mode is 'byo'"
            )
            return


def _validate_allowed_write_patterns(raw: Any, errors: dict[str, str]) -> None:
    if not isinstance(raw, list):
        errors["browser_allowed_write_patterns"] = (
            "must be a list of non-empty URL pattern strings"
        )
        return
    if len(raw) > MAX_WRITE_PATTERNS:
        errors["browser_allowed_write_patterns"] = (
            f"must contain at most {MAX_WRITE_PATTERNS} patterns"
        )
        return
    for idx, item in enumerate(raw):
        if not isinstance(item, str):
            errors["browser_allowed_write_patterns"] = (
                f"item {idx} must be a non-empty string"
            )
            return
        cleaned = item.strip()
        if (
            not cleaned
            or len(cleaned) > MAX_WRITE_PATTERN_LENGTH
            or any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned)
        ):
            errors["browser_allowed_write_patterns"] = (
                f"item {idx} must be a non-empty URL pattern up to "
                f"{MAX_WRITE_PATTERN_LENGTH} characters without whitespace"
            )
            return


def _validate_site_host_aliases(
    raw: Any,
    *,
    simulated_site_hosts: set[str],
    errors: dict[str, str],
) -> set[str]:
    """Validate ``site_host_aliases`` (hostname -> declared simulated_sites host).

    Returns the normalized valid alias keys on success, or an empty set when invalid.
    """
    if not isinstance(raw, Mapping):
        errors["site_host_aliases"] = (
            "must be an object mapping hostname -> simulated site host"
        )
        return set()
    if len(raw) > MAX_SITE_HOST_ALIASES:
        errors["site_host_aliases"] = (
            f"must contain at most {MAX_SITE_HOST_ALIASES} entries"
        )
        return set()
    valid_keys: set[str] = set()
    for raw_key, raw_target in raw.items():
        if not isinstance(raw_key, str) or not isinstance(raw_target, str):
            errors["site_host_aliases"] = "keys and targets must be strings"
            return set()
        key = raw_key.strip().lower()
        if key.endswith(".") and not key.endswith(".."):
            key = key[:-1]
        if (
            not key
            or len(key) > 253
            or key.startswith("*.")
            or any(ch.isspace() or ord(ch) < 0x20 for ch in key)
            or is_ip_literal(key)
            or key == "localhost"
            or key.endswith(".localhost")
            or key == "metadata"
            or key.startswith("metadata.")
        ):
            errors["site_host_aliases"] = f"invalid alias hostname {raw_key!r}"
            return set()
        tld = key.rsplit(".", 1)[-1]
        if tld in _RESERVED_ALIAS_TLDS or not _is_exact_host(key):
            errors["site_host_aliases"] = f"invalid alias hostname {raw_key!r}"
            return set()
        target = raw_target.strip().lower()
        if target.endswith(".") and not target.endswith(".."):
            target = target[:-1]
        if not target or target not in simulated_site_hosts:
            errors["site_host_aliases"] = (
                f"alias target {raw_target!r} for {key!r} must be a declared "
                "simulated_sites host"
            )
            return set()
        valid_keys.add(key)
    return valid_keys


def _validate_browser_determinism(raw: Any, errors: dict[str, str]) -> None:
    """Validate ``browser_determinism`` closed-schema determinism configuration."""
    if not isinstance(raw, Mapping):
        errors["browser_determinism"] = "must be an object"
        return
    unknown = sorted(str(k) for k in raw if k not in _DETERMINISM_ALLOWED_KEYS)
    if unknown:
        errors["browser_determinism"] = f"contains unknown keys: {', '.join(unknown)}"
        return
    if "capture_epoch_ms" not in raw:
        errors["browser_determinism"] = "capture_epoch_ms is required"
        return
    epoch_ms = raw["capture_epoch_ms"]
    if (
        isinstance(epoch_ms, bool)
        or not isinstance(epoch_ms, int)
        or not (0 <= epoch_ms <= MAX_CAPTURE_EPOCH_MS)
    ):
        errors["browser_determinism"] = (
            f"capture_epoch_ms must be an integer between 0 and {MAX_CAPTURE_EPOCH_MS}"
        )
        return
    if "seed" not in raw:
        errors["browser_determinism"] = "seed is required"
        return
    seed = raw["seed"]
    if (
        isinstance(seed, bool)
        or not isinstance(seed, int)
        or not (0 <= seed <= MAX_DETERMINISM_SEED)
    ):
        errors["browser_determinism"] = (
            f"seed must be an integer between 0 and {MAX_DETERMINISM_SEED}"
        )
        return
    if "timezone" in raw and raw["timezone"] is not None:
        tz = raw["timezone"]
        if (
            not isinstance(tz, str)
            or not tz
            or tz != tz.strip()
            or tz not in _valid_iana_timezones()
        ):
            errors["browser_determinism"] = (
                f"timezone {tz!r} is not a valid IANA timezone"
            )
            return
    if "locale" in raw and raw["locale"] is not None:
        locale = raw["locale"]
        if not isinstance(locale, str) or _BCP47_LOCALE_RE.fullmatch(locale) is None:
            errors["browser_determinism"] = (
                f"locale {locale!r} must be a valid BCP-47 locale tag"
            )
            return
    if "freeze_clock" in raw and raw["freeze_clock"] is not None:
        if not isinstance(raw["freeze_clock"], bool):
            errors["browser_determinism"] = "freeze_clock must be a boolean"
            return


def validate_surface_metadata(
    metadata: Mapping[str, Any] | None,
    *,
    allowed_sites: list[str] | None = None,
) -> None:
    """Validate Browser/CUA surface keys in job or environment metadata.

    Enforces exact ALK security boundaries at the Platform API edge:
    - ``browser_host_overrides``: exact public hostname -> loopback host:port only (SSRF-proof)
    - ``browser_local_world`` / ``browser_read_only_writes``: strict booleans
    - ``browser_allowed_sites``: validated strictly through ``browser_sites._in_one_form``
    - ``browser_first_page``: http/https public URL (or declared simulated/aliased host),
      no userinfo, default port only, and host must match allowed sites when configured
    - ``browser_viewport`` / ``desktop_environment``: bounded integer dimensions (rejects booleans)
    - ``surface_works_by``: ``"page"`` or ``"screen"``
    - ``simulated_sites``: validated host, name, seed, pages, and reset_seconds
    - ``site_host_aliases``: bounded mapping of public hostnames -> declared simulated_sites host
    - ``browser_determinism``: bounded epoch, seed, optional IANA timezone, BCP-47 locale, freeze_clock
    """
    if not isinstance(metadata, Mapping):
        return
    errors: dict[str, str] = {}

    for bool_key in ("browser_local_world", "browser_read_only_writes"):
        if bool_key in metadata and metadata[bool_key] is not None:
            if not isinstance(metadata[bool_key], bool):
                errors[bool_key] = "must be a boolean"

    normalized_allowed_sites: list[str] = list(allowed_sites or [])
    if (
        "browser_allowed_sites" in metadata
        and metadata["browser_allowed_sites"] is not None
    ):
        sites, err = _canonical_allowed_sites(metadata["browser_allowed_sites"])
        if err is not None:
            errors["browser_allowed_sites"] = err
        elif sites is not None:
            normalized_allowed_sites = sites

    simulated_hosts: set[str] = set()
    declared_simulated_site_hosts: set[str] = set()
    if (
        "browser_host_overrides" in metadata
        and metadata["browser_host_overrides"] is not None
    ):
        overrides = metadata["browser_host_overrides"]
        if not isinstance(overrides, Mapping):
            errors["browser_host_overrides"] = (
                "must be an object mapping hostname -> loopback host:port"
            )
        else:
            for raw_host, raw_target in overrides.items():
                if not isinstance(raw_host, str) or not isinstance(raw_target, str):
                    errors["browser_host_overrides"] = (
                        "keys and targets must be strings"
                    )
                    break
                host = raw_host.strip().lower()
                if host.startswith("*.") or not _is_exact_host(host):
                    errors["browser_host_overrides"] = (
                        f"invalid override hostname {raw_host!r}"
                    )
                    break
                if _parse_loopback_target(raw_target) is None:
                    errors["browser_host_overrides"] = (
                        f"override target for {host!r} must be loopback host:port "
                        f"(127.0.0.1, localhost, or ::1), got {raw_target!r}"
                    )
                    break
                simulated_hosts.add(host)

    if "simulated_sites" in metadata and metadata["simulated_sites"] is not None:
        sim = metadata["simulated_sites"]
        if not isinstance(sim, list):
            errors["simulated_sites"] = "must be a list of simulated site objects"
        else:
            for idx, item in enumerate(sim):
                if not isinstance(item, Mapping):
                    errors["simulated_sites"] = (
                        f"item {idx} must be an object with a valid host"
                    )
                    break
                host = str(item.get("host") or "").strip().lower().rstrip(".")
                if not _is_exact_host(host):
                    errors["simulated_sites"] = (
                        f"item {idx} has invalid host {item.get('host')!r}"
                    )
                    break
                if (
                    "name" in item
                    and item["name"] is not None
                    and not isinstance(item["name"], str)
                ):
                    errors["simulated_sites"] = f"item {idx} name must be a string"
                    break
                if (
                    "seed" in item
                    and item["seed"] is not None
                    and not isinstance(item["seed"], str)
                ):
                    errors["simulated_sites"] = f"item {idx} seed must be a string"
                    break
                if "pages" in item and item["pages"] is not None:
                    pages = item["pages"]
                    if (
                        isinstance(pages, bool)
                        or not isinstance(pages, int)
                        or not (1 <= pages <= MAX_SIMULATED_PAGES)
                    ):
                        errors["simulated_sites"] = (
                            f"item {idx} pages must be an integer between 1 and {MAX_SIMULATED_PAGES}"
                        )
                        break
                if "reset_seconds" in item and item["reset_seconds"] is not None:
                    rs = item["reset_seconds"]
                    if (
                        isinstance(rs, bool)
                        or not isinstance(rs, (int, float))
                        or not (0.1 <= float(rs) <= MAX_RESET_SECONDS)
                    ):
                        errors["simulated_sites"] = (
                            f"item {idx} reset_seconds must be a number between 0.1 and {MAX_RESET_SECONDS}"
                        )
                        break
                simulated_hosts.add(host)
                declared_simulated_site_hosts.add(host)

    aliased_hosts: set[str] = set()
    if "site_host_aliases" in metadata and metadata["site_host_aliases"] is not None:
        aliased_hosts = _validate_site_host_aliases(
            metadata["site_host_aliases"],
            simulated_site_hosts=declared_simulated_site_hosts,
            errors=errors,
        )

    if (
        "browser_determinism" in metadata
        and metadata["browser_determinism"] is not None
    ):
        _validate_browser_determinism(metadata["browser_determinism"], errors)

    if "browser_first_page" in metadata and metadata["browser_first_page"]:
        url_error = _validate_start_url(
            metadata["browser_first_page"],
            simulated_hosts=simulated_hosts,
            allowed_sites=normalized_allowed_sites,
            aliased_hosts=aliased_hosts,
        )
        if url_error is not None:
            errors["browser_first_page"] = url_error

    if "browser_viewport" in metadata and metadata["browser_viewport"] is not None:
        _validate_viewport(metadata["browser_viewport"], "browser_viewport", errors)

    if (
        "desktop_environment" in metadata
        and metadata["desktop_environment"] is not None
    ):
        raw_de = metadata["desktop_environment"]
        if not isinstance(raw_de, bool):
            _validate_viewport(raw_de, "desktop_environment", errors)

    if "surface_works_by" in metadata and metadata["surface_works_by"] is not None:
        wb = str(metadata["surface_works_by"]).strip().lower()
        if wb not in _WORKS_BY_CHOICES:
            errors["surface_works_by"] = "must be 'page' or 'screen'"

    if "action_limit" in metadata and metadata["action_limit"] is not None:
        lim = metadata["action_limit"]
        if (
            isinstance(lim, bool)
            or not isinstance(lim, int)
            or not (1 <= lim <= MAX_ACTION_LIMIT)
        ):
            errors["action_limit"] = (
                f"must be an integer between 1 and {MAX_ACTION_LIMIT}"
            )

    if (
        "max_parallel_browsers" in metadata
        and metadata["max_parallel_browsers"] is not None
    ):
        mp = metadata["max_parallel_browsers"]
        if (
            isinstance(mp, bool)
            or not isinstance(mp, int)
            or not (1 <= mp <= MAX_PARALLEL_BROWSERS)
        ):
            errors["max_parallel_browsers"] = (
                f"must be an integer between 1 and {MAX_PARALLEL_BROWSERS}"
            )

    for reserved_key in ("cua_certification", "procedural_coverage"):
        if reserved_key in metadata and metadata[reserved_key] is not None:
            errors[reserved_key] = (
                "managed by harness certification; cannot be self-asserted"
            )

    has_remote_browser = (
        "remote_browser" in metadata and metadata["remote_browser"] is not None
    )
    if has_remote_browser:
        _validate_remote_browser(metadata["remote_browser"], errors)

    egress_policy = BrowserEgressPolicy.STRICT.value
    if (
        "browser_egress_policy" in metadata
        and metadata["browser_egress_policy"] is not None
    ):
        raw_policy = metadata["browser_egress_policy"]
        if (
            not isinstance(raw_policy, str)
            or raw_policy not in BrowserEgressPolicy.values
        ):
            errors["browser_egress_policy"] = (
                f"must be one of {', '.join(BrowserEgressPolicy.values)}"
            )
        else:
            egress_policy = raw_policy

    if (
        "browser_allowed_write_patterns" in metadata
        and metadata["browser_allowed_write_patterns"] is not None
    ):
        _validate_allowed_write_patterns(
            metadata["browser_allowed_write_patterns"], errors
        )

    if has_remote_browser:
        desktop_true, desktop_false = _desktop_flag_state(
            metadata.get("desktop_environment")
        )
        works_by_screen = (
            str(metadata.get("surface_works_by") or "").strip().lower() == "screen"
        )
        desktop_enabled = desktop_true or (works_by_screen and not desktop_false)
        conflicts: list[str] = []
        if metadata.get("simulated_sites"):
            conflicts.append("simulated_sites")
        if metadata.get("browser_local_world") is True:
            conflicts.append("browser_local_world")
        if desktop_enabled:
            conflicts.append("desktop_environment")
        if metadata.get("browser_host_overrides"):
            conflicts.append("browser_host_overrides")
        if conflicts and "remote_browser" not in errors:
            errors["remote_browser"] = f"cannot be combined with {', '.join(conflicts)}"
    elif (
        egress_policy != BrowserEgressPolicy.STRICT.value
        and "browser_egress_policy" not in errors
    ):
        errors["browser_egress_policy"] = (
            "browser_egress_policy other than 'strict' requires remote_browser"
        )

    if (
        egress_policy == BrowserEgressPolicy.OPEN_READ_ONLY.value
        and metadata.get("browser_read_only_writes") is not True
        and "browser_egress_policy" not in errors
    ):
        errors["browser_egress_policy"] = (
            "browser_egress_policy='open_read_only' requires browser_read_only_writes=true"
        )

    if errors:
        raise SurfaceValidationError(errors)


def _safe_browser_sites_from_payload(payload: Mapping[str, Any]) -> list[str] | None:
    """Read canonical allowed sites from a payload via ``browser_sites_at_pin`` without crashing reads."""
    from simulate.services.browser_sites import browser_sites_at_pin
    from simulate.services.hosted_harness import HostedHarnessError

    has_canonical_site_key = (
        (
            isinstance(payload.get("surface_overrides"), Mapping)
            and "allowed_sites" in payload["surface_overrides"]
        )
        or (
            isinstance(payload.get("browser"), Mapping)
            and "allowed_sites" in payload["browser"]
        )
        or (
            isinstance(payload.get("surface"), Mapping)
            and "allowed_sites" in payload["surface"]
        )
    )
    if not has_canonical_site_key:
        return None
    try:
        return browser_sites_at_pin(payload)
    except HostedHarnessError:
        return None


def effective_surface_metadata(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge creation metadata with editable surface overrides without mutating creation provenance."""
    if not isinstance(payload, Mapping):
        return {}
    base_meta = payload.get("metadata")
    overrides = payload.get("surface_overrides")
    merged: dict[str, Any] = dict(base_meta) if isinstance(base_meta, Mapping) else {}
    if isinstance(overrides, Mapping):
        merged.update(overrides)
        if "surface_works_by" in overrides and "desktop_environment" not in overrides:
            wb = str(overrides.get("surface_works_by") or "").strip().lower()
            if wb == "screen" and not merged.get("desktop_environment"):
                merged["desktop_environment"] = merged.get("browser_viewport") or True
            elif wb == "page":
                merged["desktop_environment"] = False
    canonical_sites = _safe_browser_sites_from_payload(payload)
    if canonical_sites is not None:
        merged["browser_allowed_sites"] = canonical_sites
    return merged


def _desktop_flag_state(raw_desktop: Any) -> tuple[bool, bool]:
    """Return ``(explicit_true, explicit_false)`` for ``desktop_environment``."""
    if raw_desktop is True:
        return True, False
    if raw_desktop is False:
        return False, True
    if isinstance(raw_desktop, Mapping):
        if not raw_desktop:
            return False, False
        enabled = raw_desktop.get("enabled", True)
        if enabled is False:
            return False, True
        return bool(enabled), False
    return False, False


def detect_surface_kind(
    metadata_or_payload: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
    *,
    is_payload: bool = False,
) -> str | None:
    """Single canonical rule for ``"desktop"``, ``"browser"``, or ``None``.

    Handles ``desktop_environment={"enabled": False}`` and empty dicts consistently across
    dispatch routing, environment detail projection, and list filtering.
    """
    from simulate.services.browser_sites import contract_environment_needs

    if is_payload:
        meta = effective_surface_metadata(metadata_or_payload)
    else:
        meta = (
            dict(metadata_or_payload)
            if isinstance(metadata_or_payload, Mapping)
            else {}
        )

    raw_contract = meta.get("contract")
    contract_map: Mapping[str, Any] = (
        contract
        if isinstance(contract, Mapping)
        else (raw_contract if isinstance(raw_contract, Mapping) else {})
    )
    contract_needs = contract_environment_needs(contract_map)

    works_by = str(meta.get("surface_works_by") or "").strip().lower()
    desktop_true, desktop_false = _desktop_flag_state(meta.get("desktop_environment"))
    desktop_enabled = bool(
        desktop_true
        or works_by == "screen"
        or (
            ("desktop" in contract_needs or "computer" in contract_needs)
            and not desktop_false
            and works_by != "page"
        )
    )
    if desktop_enabled:
        return "desktop"

    browser_enabled = bool(
        "browser" in contract_needs
        or works_by == "page"
        or meta.get("browser_allowed_sites")
        or meta.get("browser_local_world")
        or meta.get("browser_host_overrides")
        or meta.get("browser_first_page")
        or meta.get("simulated_sites")
        or (
            isinstance(meta.get("remote_browser"), Mapping)
            and bool(meta["remote_browser"])
        )
    )
    if browser_enabled:
        return "browser"
    return None


def environment_needs_for_job(
    payload: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
) -> list[str]:
    """Derive E2B sandbox ``environment_needs`` (e.g. ``["desktop"]`` or ``["browser"]``) from job payload + contract."""
    kind = detect_surface_kind(payload, contract=contract, is_payload=True)
    return [kind] if kind else []


def has_live_sites(
    metadata_or_payload: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
    *,
    is_payload: bool = False,
) -> bool:
    """Return True when the environment targets any live (non-simulated) site.

    True if ``remote_browser`` is configured, if ``browser_allowed_sites`` contains any
    host not covered by ``simulated_sites`` (or ``browser_host_overrides`` / contract
    simulated sites), or if the authored contract declares any surface site with
    ``mode == "live"``.

    Replay aliases (``site_host_aliases``) targeting simulated sites terminate inside the
    local proxy and are never treated as live sites.
    """
    if is_payload:
        meta = effective_surface_metadata(metadata_or_payload)
    else:
        meta = (
            dict(metadata_or_payload)
            if isinstance(metadata_or_payload, Mapping)
            else {}
        )

    if isinstance(meta.get("remote_browser"), Mapping) and meta["remote_browser"]:
        return True

    simulated_hosts: set[str] = set()
    raw_explicit_sim = meta.get("simulated_sites")
    if isinstance(raw_explicit_sim, list):
        for item in raw_explicit_sim:
            if isinstance(item, Mapping) and item.get("host"):
                simulated_hosts.add(str(item["host"]).strip().lower().rstrip("."))
    raw_overrides = meta.get("browser_host_overrides")
    if isinstance(raw_overrides, Mapping):
        for host in raw_overrides:
            h = str(host).strip().lower().rstrip(".")
            if h:
                simulated_hosts.add(h)

    raw_contract = meta.get("contract")
    contract_map: Mapping[str, Any] = (
        contract
        if isinstance(contract, Mapping)
        else (raw_contract if isinstance(raw_contract, Mapping) else {})
    )
    surface_block = contract_map.get("surface")
    if isinstance(surface_block, Mapping):
        sites = surface_block.get("sites")
        if isinstance(sites, list):
            for site in sites:
                if not isinstance(site, Mapping):
                    continue
                mode = str(site.get("mode") or "simulated").strip().lower()
                host = str(site.get("host") or "").strip().lower().rstrip(".")
                if mode == "live":
                    return True
                if host:
                    simulated_hosts.add(host)

    raw_allowed = meta.get("browser_allowed_sites")
    allowed_sites = (
        [str(s).strip().lower().rstrip(".") for s in raw_allowed if str(s).strip()]
        if isinstance(raw_allowed, list)
        else []
    )
    if not allowed_sites:
        return False
    return any(site not in simulated_hosts for site in allowed_sites)


def normalize_cua_certification(
    raw: Mapping[str, Any] | None,
) -> CuaCertificationOutput | None:
    """Normalize raw ALK ``cua-certification.json`` into ``CuaCertificationOutput``.

    ``certified`` is True iff ``raw["certified"] is True`` and every named check passed.
    """
    if not isinstance(raw, Mapping) or not isinstance(raw.get("checks"), list):
        return None
    clean_checks: list[CuaCertificationCheckOutput] = []
    for chk in raw["checks"]:
        if not isinstance(chk, Mapping) or not chk.get("name"):
            continue
        raw_status = (
            str(
                chk.get("status")
                or ("passed" if chk.get("passed") is True else "failed")
            )
            .strip()
            .lower()
        )
        passed_flag = (
            bool(chk["passed"])
            if isinstance(chk.get("passed"), bool)
            else raw_status == "passed"
        )
        clean_checks.append(
            {
                "name": str(chk["name"]),
                "status": raw_status,
                "passed": passed_flag,
                "duration_ms": _safe_int(chk.get("duration_ms"), 0, min_value=0),
                "detail": str(chk.get("detail") or ""),
            }
        )
    if not clean_checks:
        return None
    passed_count = sum(1 for c in clean_checks if c["passed"])
    return {
        "schema_version": str(raw.get("schema_version") or "alk.cua-certification.v1"),
        "certified": raw.get("certified") is True and passed_count == len(clean_checks),
        "passed_count": passed_count,
        "total_checks": len(clean_checks),
        "checks": clean_checks,
    }


def is_cua_certification_passed(raw: Mapping[str, Any] | None) -> bool:
    """Return True iff ``raw`` represents a passing CUA certification payload."""
    if not isinstance(raw, Mapping):
        return False
    normalized = normalize_cua_certification(raw)
    if normalized is not None:
        return normalized["certified"]
    return raw.get("certified") is True and not isinstance(raw.get("checks"), list)


def _remote_browser_summary(
    meta: Mapping[str, Any],
) -> RemoteBrowserSummaryOutput | None:
    """Project safe, secret-free remote browser settings for UI/API summaries.

    Never echoes ``credential_alias``, ``proxy`` / ``url_alias``, ``endpoint``, or
    provider-specific tokens.
    """
    raw_rb = meta.get("remote_browser")
    if not isinstance(raw_rb, Mapping) or not raw_rb:
        return None
    raw_provider = raw_rb.get("provider")
    provider = (
        raw_provider.strip().lower()
        if isinstance(raw_provider, str) and raw_provider.strip()
        else None
    )
    raw_policy = meta.get("browser_egress_policy")
    egress_policy = (
        raw_policy
        if isinstance(raw_policy, str) and raw_policy in BrowserEgressPolicy.values
        else BrowserEgressPolicy.STRICT.value
    )
    raw_stealth = raw_rb.get("stealth")
    stealth = (
        raw_stealth
        if isinstance(raw_stealth, str) and raw_stealth in _REMOTE_STEALTH_CHOICES
        else "basic"
    )
    return {
        "provider": provider,
        "egress_policy": egress_policy,
        "solve_captcha": raw_rb.get("solve_captcha") is True,
        "record_session": (
            raw_rb["record_session"]
            if isinstance(raw_rb.get("record_session"), bool)
            else True
        ),
        "block_heavy_media": (
            raw_rb["block_heavy_media"]
            if isinstance(raw_rb.get("block_heavy_media"), bool)
            else True
        ),
        "stealth": stealth,
        "verified": raw_rb.get("verified") is True,
        "session_timeout_s": _safe_int(
            raw_rb.get("session_timeout_s"),
            600,
            min_value=1,
            max_value=HARD_SESSION_CEILING_S,
        ),
    }


def _url_gym_summary(meta: Mapping[str, Any]) -> UrlGymSummaryOutput | None:
    """Project safe, typed URL-to-Gym provenance summary when present."""
    raw_ug = meta.get("url_gym")
    if not isinstance(raw_ug, Mapping) or not raw_ug:
        return None
    raw_epoch = raw_ug.get("capture_epoch_ms")
    capture_epoch_ms: int | None = None
    if raw_epoch is not None and not isinstance(raw_epoch, bool):
        parsed_epoch = _safe_int(
            raw_epoch, -1, min_value=0, max_value=MAX_CAPTURE_EPOCH_MS
        )
        if parsed_epoch >= 0:
            capture_epoch_ms = parsed_epoch

    origins_count: int | None = None
    raw_origins_count = raw_ug.get("origins_count")
    if raw_origins_count is not None and not isinstance(raw_origins_count, bool):
        parsed_count = _safe_int(raw_origins_count, -1, min_value=0)
        if parsed_count >= 0:
            origins_count = parsed_count
    else:
        raw_origins = raw_ug.get("origins")
        if isinstance(raw_origins, list):
            origins_count = len(raw_origins)
        elif raw_origins is not None and not isinstance(raw_origins, bool):
            parsed_count = _safe_int(raw_origins, -1, min_value=0)
            if parsed_count >= 0:
                origins_count = parsed_count

    return {
        "track": _non_empty_text(raw_ug.get("track")),
        "mode": _non_empty_text(raw_ug.get("mode")),
        "target_url": _non_empty_text(raw_ug.get("target_url")),
        "capture_epoch_ms": capture_epoch_ms,
        "archive_digest": _non_empty_text(raw_ug.get("archive_digest")),
        "origins_count": origins_count,
    }


def surface_summary_from_metadata(
    metadata: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
    *,
    certification: Mapping[str, Any] | None = None,
    coverage: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Project a UI-ready ``world.surface`` summary from job metadata + ALK contract."""
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    kind = detect_surface_kind(meta, contract=contract, is_payload=False)
    if kind is None:
        return None
    has_desktop = kind == "desktop"

    works_by = "screen" if has_desktop else "page"
    raw_vp = meta.get("browser_viewport") or (
        meta.get("desktop_environment")
        if isinstance(meta.get("desktop_environment"), Mapping)
        else None
    )
    viewport = {
        "width": _safe_int(
            raw_vp.get("width") if isinstance(raw_vp, Mapping) else None,
            DEFAULT_VIEWPORT["width"],
            min_value=MIN_VIEWPORT_W,
            max_value=MAX_VIEWPORT_W,
        ),
        "height": _safe_int(
            raw_vp.get("height") if isinstance(raw_vp, Mapping) else None,
            DEFAULT_VIEWPORT["height"],
            min_value=MIN_VIEWPORT_H,
            max_value=MAX_VIEWPORT_H,
        ),
    }

    raw_overrides = meta.get("browser_host_overrides")
    overrides: Mapping[str, Any] = (
        raw_overrides if isinstance(raw_overrides, Mapping) else {}
    )
    raw_explicit_sim = meta.get("simulated_sites")
    explicit_sim: list[Any] = (
        raw_explicit_sim if isinstance(raw_explicit_sim, list) else []
    )
    simulated_sites: list[dict[str, Any]] = []
    seen_hosts: set[str] = set()
    for s in explicit_sim:
        if isinstance(s, Mapping) and s.get("host"):
            host = str(s["host"]).strip().lower()
            seen_hosts.add(host)
            raw_seed = s.get("seed")
            seed_val = (
                str(raw_seed).strip()
                if isinstance(raw_seed, str) and raw_seed.strip()
                else None
            )
            raw_reset = s.get("reset_seconds")
            reset_val = (
                _safe_float(raw_reset, -1.0)
                if raw_reset is not None and not isinstance(raw_reset, bool)
                else None
            )
            if reset_val is not None and reset_val < 0:
                reset_val = None
            simulated_sites.append(
                {
                    "name": str(s.get("name") or host),
                    "host": host,
                    "seed": seed_val,
                    "pages": _safe_int(
                        s.get("pages"), 1, min_value=1, max_value=MAX_SIMULATED_PAGES
                    ),
                    "reset_seconds": reset_val,
                }
            )
    for host in overrides:
        h = str(host).strip().lower()
        if h and h not in seen_hosts:
            simulated_sites.append(
                {
                    "name": h.split(".")[0].replace("-", " ").title(),
                    "host": h,
                    "seed": None,
                    "pages": None,
                    "reset_seconds": None,
                }
            )

    raw_allowed = meta.get("browser_allowed_sites")
    allowed_sites = (
        [str(s).strip().lower() for s in raw_allowed if str(s).strip()]
        if isinstance(raw_allowed, list)
        else []
    )

    # Only mark readiness checks passed when backed by actual verification or configuration.
    verified_readiness = meta.get("surface_readiness_verified")
    verified_map = verified_readiness if isinstance(verified_readiness, Mapping) else {}

    def _check_entry(
        check_id: str, label: str, configured_passed: bool | None
    ) -> dict[str, Any]:
        if check_id in verified_map and isinstance(verified_map[check_id], bool):
            return {
                "id": check_id,
                "label": label,
                "passed": verified_map[check_id],
                "status": "verified",
            }
        return {
            "id": check_id,
            "label": label,
            "passed": configured_passed,
            "status": "configured" if configured_passed is not None else "pending",
        }

    raw_max_parallel = meta.get("max_parallel_browsers")
    max_parallel_browsers = (
        _safe_int(
            raw_max_parallel,
            0,
            min_value=1,
            max_value=MAX_PARALLEL_BROWSERS,
        )
        if raw_max_parallel is not None and not isinstance(raw_max_parallel, bool)
        else None
    )
    if max_parallel_browsers == 0:
        max_parallel_browsers = None

    cua_certification = normalize_cua_certification(certification)

    raw_proc = coverage
    procedural_coverage: ProceduralCoverageOutput | None = None
    if isinstance(raw_proc, Mapping) and (
        raw_proc.get("total_variants") is not None
        or raw_proc.get("total_evaluated") is not None
        or raw_proc.get("kept_count") is not None
    ):
        procedural_coverage = {
            "schema_version": str(
                raw_proc.get("schema_version") or "alk.pass-at-k-filter.v1"
            ),
            "total_variants": _safe_int(
                raw_proc.get("total_variants")
                if raw_proc.get("total_variants") is not None
                else raw_proc.get("total_evaluated"),
                0,
                min_value=0,
            ),
            "kept_count": _safe_int(raw_proc.get("kept_count"), 0, min_value=0),
            "dropped_impossible_count": _safe_int(
                raw_proc.get("dropped_impossible_count"), 0, min_value=0
            ),
            "dropped_too_hard_count": _safe_int(
                raw_proc.get("dropped_too_hard_count"), 0, min_value=0
            ),
            "dropped_trivial_count": _safe_int(
                raw_proc.get("dropped_trivial_count"), 0, min_value=0
            ),
            "dropped_ungraded_count": _safe_int(
                raw_proc.get("dropped_ungraded_count"), 0, min_value=0
            ),
            "k": _safe_int(raw_proc.get("k"), 4, min_value=1),
            "splits": (
                dict(raw_proc["splits"])
                if isinstance(raw_proc.get("splits"), Mapping)
                else {}
            ),
        }

    live_sites = has_live_sites(meta, contract=contract, is_payload=False)
    rl_blocked_reason: str | None = None
    if live_sites:
        rl_blocked_reason = "live_site"
    elif cua_certification is not None and not cua_certification["certified"]:
        rl_blocked_reason = "cua_certification_failed"

    remote_browser_summary = _remote_browser_summary(meta)
    url_gym_summary = _url_gym_summary(meta)
    raw_aliases = meta.get("site_host_aliases")
    site_host_aliases: dict[str, str] = {}
    if isinstance(raw_aliases, Mapping):
        for raw_key, raw_target in raw_aliases.items():
            if (
                isinstance(raw_key, str)
                and isinstance(raw_target, str)
                and raw_key.strip()
                and raw_target.strip()
            ):
                site_host_aliases[raw_key.strip().lower().rstrip(".")] = (
                    raw_target.strip().lower().rstrip(".")
                )

    return {
        "kind": kind,
        "works_by": works_by,
        "viewport": viewport,
        "first_page": str(meta.get("browser_first_page") or ""),
        "local_world": bool(meta.get("browser_local_world", bool(simulated_sites))),
        "read_only_writes": bool(meta.get("browser_read_only_writes", False)),
        "allowed_sites": allowed_sites,
        "simulated_sites": simulated_sites,
        "site_host_aliases": site_host_aliases,
        "live_sites": live_sites,
        "rl_blocked_reason": rl_blocked_reason,
        "remote_browser": remote_browser_summary,
        "url_gym": url_gym_summary,
        "action_limit": _safe_int(
            meta.get("action_limit"), 30, min_value=1, max_value=MAX_ACTION_LIMIT
        ),
        "max_parallel_browsers": max_parallel_browsers,
        "cua_certification": cua_certification,
        "procedural_coverage": procedural_coverage,
        "readiness_checks": [
            _check_entry("opens_page", "Opens a page", None),
            _check_entry("isolated_browser", "One browser per task", None),
            _check_entry(
                "allowed_sites",
                "Stays on allowed sites",
                bool(
                    allowed_sites or simulated_sites or meta.get("browser_local_world")
                ),
            ),
        ],
    }


def _strip_untrusted_object_keys(value: Any) -> Any:
    """Recursively strip any ``object_key`` / ``*_object_key`` fields from untrusted guest JSON."""
    if isinstance(value, Mapping):
        return {
            k: _strip_untrusted_object_keys(v)
            for k, v in value.items()
            if not (
                isinstance(k, str)
                and (k.lower() == "object_key" or k.lower().endswith("_object_key"))
            )
        }
    if isinstance(value, list):
        return [_strip_untrusted_object_keys(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_strip_untrusted_object_keys(item) for item in value)
    return value


def _allowed_private_prefixes_for_call(
    call_execution: Any,
) -> tuple[str, ...] | None:
    """Return allowed private-storage object-key prefixes for ``call_execution``.

    Returns ``None`` only when ``call_execution`` carries neither organization nor
    hosted job identifiers (e.g. minimal unit-test stubs). When identifiers exist,
    private presigning is restricted to this call's org + job (or parent environment).
    """
    from simulate.services.harness_storage import TRIAL_MEDIA_PREFIX

    org_id: Any = None
    try:
        test_exec = getattr(call_execution, "test_execution", None)
        run_test = (
            getattr(test_exec, "run_test", None) if test_exec is not None else None
        )
        if run_test is not None:
            org_id = getattr(run_test, "organization_id", None)
    except (ObjectDoesNotExist, AttributeError):
        org_id = None

    job_id = _resolve_hosted_job_id_for_call(call_execution)
    candidate_job_ids: list[Any] = []
    if job_id is not None:
        candidate_job_ids.append(job_id)
        try:
            from simulate.models.hosted_harness import HostedHarnessJob

            row = (
                HostedHarnessJob._base_manager.filter(id=job_id)
                .values_list("organization_id", "environment_id")
                .first()
            )
            if row is not None:
                job_org_id, parent_env_id = row
                if org_id is None and job_org_id is not None:
                    org_id = job_org_id
                if parent_env_id is not None and parent_env_id != job_id:
                    candidate_job_ids.append(parent_env_id)
        except Exception:
            pass

    if org_id is None and not candidate_job_ids:
        return None
    if org_id is None or not candidate_job_ids:
        # Partial scope without both org and job: fail closed for private prefixes.
        return ()

    prefixes: list[str] = []
    for jid in candidate_job_ids:
        prefixes.append(f"{TRIAL_MEDIA_PREFIX}{org_id}/{jid}/")
        prefixes.append(f"{TRIAL_MEDIA_PREFIX}{org_id}/scenarios/{jid}/")
    return tuple(prefixes)


def _filter_object_key_for_call(
    object_key: Any,
    allowed_private_prefixes: tuple[str, ...] | None = None,
    *,
    require_private_scope: bool = False,
) -> str | None:
    """Validate an object key before presigning, blocking cross-tenant private keys."""
    if not isinstance(object_key, str):
        return None
    cleaned = object_key.strip()
    if not cleaned or "\\" in cleaned or ".." in cleaned.split("/"):
        return None

    from tfc.utils.storage_client import PRIVATE_PREFIXES

    if cleaned.startswith(PRIVATE_PREFIXES):
        if allowed_private_prefixes is not None:
            return cleaned if cleaned.startswith(allowed_private_prefixes) else None
        if require_private_scope:
            return None
    return cleaned


def _resolve_media_url(raw_url: str, object_key: str | None = None) -> str:
    """Resolve a safe browser-reachable URL for trial visual media.

    When ``object_key`` sits under a private storage prefix (e.g. ``harness-trial-media/``),
    mint a short-lived presigned URL on read via ``artifact_read_url``. Otherwise validate
    ``raw_url`` against safe HTTP(S) schemes.
    """
    if isinstance(object_key, str) and object_key.strip():
        from tfc.utils.storage_client import PRIVATE_PREFIXES

        if object_key.startswith(PRIVATE_PREFIXES):
            from simulate.services.hosted_harness_ingestion import artifact_read_url

            signed = artifact_read_url(object_key)
            return signed if _is_safe_media_url(signed) else ""
    return raw_url if _is_safe_media_url(raw_url) else ""


def _non_empty_text(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _humanize_scenario_key(value: Any) -> str | None:
    text = _non_empty_text(value)
    if not text:
        return None
    return re.sub(r"[-_]+", " ", text).strip() or None


def _non_empty_persona(value: Any) -> Any:
    if isinstance(value, Mapping) and value:
        return value
    if _non_empty_text(value):
        return value
    return None


def resolve_source_scenario(call_execution: Any) -> Any | None:
    """Resolve the per-scenario ``HostedHarnessScenario`` for a call, if any.

    Checks, in order:
    1. Direct ``source_scenario`` attribute (for callers/tests that attach it).
    2. ``hosted_harness_execution.source_scenario`` (selected/child harness runs).
    3. ``hosted_registration`` (direct hosted harness runs).

    Avoids raising ``RelatedObjectDoesNotExist`` when reverse OneToOne rows are absent.
    """
    direct = getattr(call_execution, "source_scenario", None)
    if direct is not None:
        return direct
    for relation, nested in (
        ("hosted_harness_execution", "source_scenario"),
        ("hosted_registration", None),
    ):
        try:
            target = getattr(call_execution, relation, None)
        except (ObjectDoesNotExist, AttributeError):
            target = None
        if target is None:
            continue
        if nested is not None:
            try:
                target = getattr(target, nested, None)
            except (ObjectDoesNotExist, AttributeError):
                target = None
        if target is not None:
            return target
    return None


def extract_source_scenario_task(
    source_scenario: Any,
    call_metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract the distinct per-scenario task text from a ``HostedHarnessScenario``.

    Reads per-scenario fields before any shared legacy ``Scenarios.description``
    (which holds the environment's ``one_liner`` for ALK runs).
    """
    if source_scenario is not None:
        for attr in ("situation", "instruction"):
            text = _non_empty_text(getattr(source_scenario, attr, None))
            if text:
                return text
        surface_task = getattr(source_scenario, "surface_task", None)
        if isinstance(surface_task, Mapping):
            for key in ("task", "situation", "instruction", "prompt", "goal"):
                text = _non_empty_text(surface_task.get(key))
                if text:
                    return text
        for attr in ("goal", "expected_outcome", "tests"):
            text = _non_empty_text(getattr(source_scenario, attr, None))
            if text:
                return text
        for container_attr in ("payload", "data"):
            container = getattr(source_scenario, container_attr, None)
            if isinstance(container, Mapping):
                for key in (
                    "situation",
                    "instruction",
                    "task",
                    "goal",
                    "expected_outcome",
                    "tests",
                ):
                    text = _non_empty_text(container.get(key))
                    if text:
                        return text

    if isinstance(call_metadata, Mapping):
        row_data = call_metadata.get("row_data")
        if isinstance(row_data, Mapping):
            for key in ("situation", "instruction", "task", "goal", "outcome"):
                text = _non_empty_text(row_data.get(key))
                if text:
                    return text

    if source_scenario is not None:
        name = _non_empty_text(getattr(source_scenario, "name", None))
        if name:
            return name
        humanized = _humanize_scenario_key(
            getattr(source_scenario, "scenario_key", None)
        )
        if humanized:
            return humanized

    return None


def _extract_source_scenario_persona(
    source_scenario: Any,
    call_metadata: Mapping[str, Any] | None = None,
) -> Any:
    if source_scenario is not None:
        persona = _non_empty_persona(getattr(source_scenario, "persona", None))
        if persona is not None:
            return persona
        for container_attr in ("payload", "data"):
            container = getattr(source_scenario, container_attr, None)
            if isinstance(container, Mapping):
                c_persona = _non_empty_persona(container.get("persona"))
                if c_persona is not None:
                    return c_persona
    if isinstance(call_metadata, Mapping):
        meta_persona = _non_empty_persona(call_metadata.get("persona"))
        if meta_persona is not None:
            return meta_persona
        row_data = call_metadata.get("row_data")
        if isinstance(row_data, Mapping):
            row_persona = _non_empty_persona(row_data.get("persona"))
            if row_persona is not None:
                return row_persona
    return None


_COMMON_SECRET_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "reference_proof",
        "gold_proof",
        "reference_solution",
        "marking_scheme",
        "reference_render",
        "reference_render_path",
        "truth",
        "expected",
        "gold",
        "answer",
    }
)

_DOCUMENT_GRADE_FORBIDDEN_KEYS: frozenset[str] = (
    _COMMON_SECRET_FORBIDDEN_KEYS
    | frozenset(
        {
            "reference",
            "reference_document",
            "reference_text",
            "reference_path",
            "reference_png",
            "secret_path",
            "secret_paths",
            "ground_truth",
            "ground_truth_document",
            "gt_document",
            "gt_text",
        }
    )
)

_PROOF_TRACE_FORBIDDEN_KEYS: frozenset[str] = _COMMON_SECRET_FORBIDDEN_KEYS | frozenset(
    {
        "ground_truth_solution",
        "oai_reference_proof",
        "oai_proof",
        "gold_solution",
    }
)

_AESTHETIC_FORBIDDEN_KEYS: frozenset[str] = (
    _DOCUMENT_GRADE_FORBIDDEN_KEYS | _PROOF_TRACE_FORBIDDEN_KEYS
)

_CORPUS_REVEAL_SPLITS: frozenset[str] = frozenset({"train", "validation"})

_CORPUS_MEDIA_KINDS: frozenset[str] = frozenset({"image", "audio"})

_CORPUS_REFERENCE_FORBIDDEN_KEYS: frozenset[str] = (
    _COMMON_SECRET_FORBIDDEN_KEYS
    | frozenset(
        {
            "reference",
            "reference_text",
            "reference_json",
            "reference_transcript",
            "reference_fields",
            "written_form",
            "spoken_form",
            "ground_truth",
            "ground_truth_text",
            "ground_truth_fields",
            "gt",
            "gt_text",
            "expected",
            "expected_text",
            "expected_value",
            "expected_fields",
            "target",
            "target_text",
            "gold_transcript",
            "answer_key",
        }
    )
)

_DESIGNWORLD_EDITORS: frozenset[str] = frozenset(
    {"figma", "canva", "photoshop", "powerpoint", "slides", "inkscape"}
)

VISUAL_EVIDENCE_WITHHOLD_KEYS: tuple[str, ...] = (
    "document_grade",
    "geo_replay",
    "proof_trace",
    "aesthetic_verdict",
    "corpus_episode",
)

_CAMEL_BOUNDARY_1_RE = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2_RE = re.compile(r"([a-z0-9])([A-Z])")


def _normalize_forbidden_key(key: str) -> str:
    """Normalize arbitrary key casing/separators (camelCase, kebab-case, UPPER) to snake_case."""
    snake = _CAMEL_BOUNDARY_1_RE.sub(r"\1_\2", key)
    snake = _CAMEL_BOUNDARY_2_RE.sub(r"\1_\2", snake)
    return re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")


def _strip_forbidden_keys(value: Any, forbidden: frozenset[str]) -> Any:
    """Recursively remove any mapping key whose normalized snake_case name is in ``forbidden``."""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _normalize_forbidden_key(key_str) in forbidden:
                continue
            cleaned[key_str] = _strip_forbidden_keys(item, forbidden)
        return cleaned
    if isinstance(value, list):
        return [_strip_forbidden_keys(item, forbidden) for item in value]
    if isinstance(value, tuple):
        return tuple(_strip_forbidden_keys(item, forbidden) for item in value)
    return value


def _finite_float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def _sanitize_document_grade(raw: Any) -> dict[str, Any] | None:
    """Sanitize DesignWorld ``document_grade`` payload; never leaks reference text or secret paths."""
    if not isinstance(raw, Mapping):
        return None
    stripped = _strip_forbidden_keys(raw, _DOCUMENT_GRADE_FORBIDDEN_KEYS)
    if not isinstance(stripped, dict):
        return None

    raw_elements = stripped.get("elements")
    elements: list[dict[str, Any]] = []
    if isinstance(raw_elements, list):
        for item in raw_elements[:200]:
            if not isinstance(item, Mapping):
                continue
            elem: dict[str, Any] = {
                "gt_id": str(item.get("gt_id") or ""),
                "matched_id": (
                    str(item["matched_id"])
                    if item.get("matched_id") is not None
                    else None
                ),
                "score": _finite_float_or_none(item.get("score")),
                "content": _finite_float_or_none(item.get("content")),
                "geometry": _finite_float_or_none(item.get("geometry")),
                "style": _finite_float_or_none(item.get("style")),
                "note": str(item.get("note") or ""),
            }
            elements.append(elem)

    raw_editor = str(stripped.get("editor") or "").strip().lower()
    editor = raw_editor if raw_editor in _DESIGNWORLD_EDITORS else (raw_editor or None)

    raw_terms = stripped.get("terms")
    terms_src = raw_terms if isinstance(raw_terms, Mapping) else stripped
    structure = _finite_float_or_none(
        stripped.get("structure", terms_src.get("structure"))
    )
    visual = _finite_float_or_none(stripped.get("visual", terms_src.get("visual")))
    order = _finite_float_or_none(stripped.get("order", terms_src.get("order")))
    background = _finite_float_or_none(
        stripped.get("background", terms_src.get("background"))
    )
    coverage = _finite_float_or_none(
        stripped.get("coverage", terms_src.get("coverage"))
    )
    gate = _finite_float_or_none(stripped.get("gate"))
    total = _finite_float_or_none(stripped.get("total", stripped.get("score")))

    out: dict[str, Any] = {
        "editor": editor,
        "total": total,
        "structure": structure,
        "visual": visual,
        "order": order,
        "background": background,
        "coverage": coverage,
        "gate": gate,
        "reward_version": str(stripped.get("reward_version") or "v1"),
        "elements": elements,
    }
    if stripped.get("effective_version"):
        out["effective_version"] = str(stripped["effective_version"])
    if stripped.get("mode"):
        out["mode"] = str(stripped["mode"])
    for count_key in ("n_gt", "n_submitted", "n_matched"):
        if count_key in stripped and not isinstance(stripped[count_key], bool):
            out[count_key] = _safe_int(stripped[count_key], 0, min_value=0)
    if isinstance(stripped.get("unmatched"), list):
        out["unmatched"] = [str(u) for u in stripped["unmatched"][:200]]
    out["terms"] = {
        "structure": structure,
        "visual": visual,
        "order": order,
        "background": background,
        "coverage": coverage,
    }
    return out


def _pin_mentions_truth(pin: Mapping[str, Any]) -> bool:
    for field_name in ("label", "kind", "type", "role"):
        raw_val = pin.get(field_name)
        if raw_val is not None and "truth" in str(raw_val).lower():
            return True
    return False


def _sanitize_geo_replay(
    raw: Any,
    *,
    allowed_private_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Sanitize GeoGuesser ``geo_replay`` payload with fail-closed terminal-only truth and mandatory attribution."""
    if not isinstance(raw, Mapping):
        return None

    raw_minimap = raw.get("minimap")

    # Fail-closed truth gate: reveal truth ONLY when is_terminal is explicitly True
    # and neither the payload nor the minimap explicitly requests hiding truth.
    reveal_truth = raw.get("is_terminal") is True
    if raw.get("reveal_truth") is False:
        reveal_truth = False
    if isinstance(raw_minimap, Mapping) and raw_minimap.get("reveal_truth") is False:
        reveal_truth = False

    minimap: dict[str, Any] | None = None
    if isinstance(raw_minimap, Mapping):
        if not reveal_truth and raw_minimap.get("reveal_truth") is True:
            # Minimap image itself was rendered with truth markers; withhold while non-terminal.
            minimap = None
        else:
            mm_key = _filter_object_key_for_call(
                raw_minimap.get("object_key"),
                allowed_private_prefixes,
                require_private_scope=True,
            )
            mm_url = _resolve_media_url(
                str(raw_minimap.get("url") or raw_minimap.get("render_url") or ""),
                mm_key,
            )
            minimap = {}
            if mm_url:
                minimap["url"] = mm_url
            if raw_minimap.get("width") is not None:
                minimap["width"] = _safe_int(raw_minimap.get("width"), 0, min_value=0)
            if raw_minimap.get("height") is not None:
                minimap["height"] = _safe_int(raw_minimap.get("height"), 0, min_value=0)
            if isinstance(raw_minimap.get("mime_type"), str):
                minimap["mime_type"] = raw_minimap["mime_type"]
            if isinstance(raw_minimap.get("sha256"), str):
                minimap["sha256"] = raw_minimap["sha256"]
            if isinstance(raw_minimap.get("reveal_truth"), bool):
                minimap["reveal_truth"] = (
                    raw_minimap["reveal_truth"] if reveal_truth else False
                )
            if (
                reveal_truth
                and isinstance(raw_minimap.get("png_base64"), str)
                and raw_minimap["png_base64"].strip()
            ):
                minimap["png_base64"] = raw_minimap["png_base64"].strip()
    elif isinstance(raw.get("minimap_url"), str) or isinstance(
        raw.get("minimap_object_key"), str
    ):
        mm_key = _filter_object_key_for_call(
            raw.get("minimap_object_key"),
            allowed_private_prefixes,
            require_private_scope=True,
        )
        mm_url = _resolve_media_url(
            str(raw.get("minimap_url") or ""),
            mm_key,
        )
        if mm_url:
            minimap = {"url": mm_url}

    pins: list[dict[str, Any]] = []
    if isinstance(raw.get("pins"), list):
        for pin in raw["pins"][:100]:
            if not isinstance(pin, Mapping):
                continue
            if not reveal_truth and _pin_mentions_truth(pin):
                continue
            lat = _finite_float_or_none(pin.get("lat"))
            lon = _finite_float_or_none(pin.get("lon"))
            if lat is None or lon is None:
                continue
            pin_out: dict[str, Any] = {"lat": lat, "lon": lon}
            if pin.get("label"):
                pin_out["label"] = str(pin["label"])
            pins.append(pin_out)

    guess_out: dict[str, Any] | None = None
    if isinstance(raw.get("guess"), Mapping):
        g = raw["guess"]
        guess_out = {
            "lat": _finite_float_or_none(g.get("lat")),
            "lon": _finite_float_or_none(g.get("lon")),
            "country": str(g["country"]) if g.get("country") else None,
        }
        confidence = _finite_float_or_none(g.get("confidence"))
        if confidence is not None:
            guess_out["confidence"] = confidence

    truth_out: dict[str, Any] | None = None
    raw_truth = raw.get("truth") or raw.get("truth_marker")
    if reveal_truth and isinstance(raw_truth, Mapping):
        truth_out = {
            "lat": _finite_float_or_none(raw_truth.get("lat")),
            "lon": _finite_float_or_none(raw_truth.get("lon")),
            "country": str(raw_truth["country"]) if raw_truth.get("country") else None,
            "subregion": (
                str(raw_truth["subregion"]) if raw_truth.get("subregion") else None
            ),
        }

    cost_ledger: dict[str, Any] | None = None
    if isinstance(raw.get("cost_ledger"), Mapping):
        sanitized_ledger = _strip_forbidden_keys(
            raw["cost_ledger"], _COMMON_SECRET_FORBIDDEN_KEYS
        )
        if isinstance(sanitized_ledger, Mapping):
            cost_ledger = {
                str(k): v
                for k, v in sanitized_ledger.items()
                if (isinstance(v, (int, float, str, bool)) or v is None)
                and (reveal_truth or "truth" not in _normalize_forbidden_key(str(k)))
            }

    raw_attr = raw.get("attribution")
    attribution: dict[str, Any]
    if isinstance(raw_attr, Mapping):
        credit_line = str(raw_attr.get("credit_line") or "").strip()
        creator = str(
            raw_attr.get("creator_username")
            or raw_attr.get("contributor")
            or "Mapillary contributors"
        ).strip()
        licence = str(
            raw_attr.get("licence") or raw_attr.get("license") or "CC-BY-SA-4.0"
        ).strip()
        source = str(raw_attr.get("source") or "Mapillary").strip()
        if not credit_line:
            credit_line = f"Imagery © {creator} / {source} ({licence})"
        attribution = {
            "creator_username": creator,
            "licence": licence,
            "source": source,
            "credit_line": credit_line,
        }
        if raw_attr.get("creator_id") is not None:
            attribution["creator_id"] = str(raw_attr["creator_id"])
    elif isinstance(raw_attr, str) and raw_attr.strip():
        attribution = {
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
            "credit_line": raw_attr.strip(),
        }
    else:
        attribution = {
            "licence": "CC-BY-SA-4.0",
            "source": "Mapillary",
            "credit_line": "Imagery © Mapillary contributors (CC BY-SA 4.0)",
        }

    return {
        "schema_version": str(raw.get("schema_version") or "futureagi.geo-replay.v1"),
        "minimap": minimap,
        "pins": pins,
        "guess": guess_out,
        "truth": truth_out,
        "distance_km": _finite_float_or_none(raw.get("distance_km"))
        if reveal_truth
        else None,
        "verdict": str(raw["verdict"]) if raw.get("verdict") else None,
        "country_hit": (
            bool(raw["country_hit"])
            if reveal_truth and isinstance(raw.get("country_hit"), bool)
            else None
        ),
        "region_hit": (
            bool(raw["region_hit"])
            if reveal_truth and isinstance(raw.get("region_hit"), bool)
            else None
        ),
        "base_score": _finite_float_or_none(raw.get("base_score")),
        "action_cost": _finite_float_or_none(raw.get("action_cost")),
        "reward": _finite_float_or_none(raw.get("reward")),
        "cost_ledger": cost_ledger,
        "attribution": attribution,
    }


def _sanitize_proof_trace(raw: Any) -> dict[str, Any] | None:
    """Sanitize Math/Lean ``proof_trace``; explicitly strips any reference/gold proof keys."""
    if not isinstance(raw, Mapping):
        return None
    stripped = _strip_forbidden_keys(raw, _PROOF_TRACE_FORBIDDEN_KEYS)
    if not isinstance(stripped, dict):
        return None

    raw_axioms_ok = stripped.get("permitted_axioms_ok")
    if not isinstance(raw_axioms_ok, bool):
        raw_axioms_ok = stripped.get("axiom_check_passed")
    permitted_axioms_ok = raw_axioms_ok if isinstance(raw_axioms_ok, bool) else None

    raw_kernel = stripped.get("kernel_result")
    if raw_kernel is None:
        if isinstance(stripped.get("kernel_replay_passed"), bool):
            raw_kernel = "passed" if stripped["kernel_replay_passed"] else "failed"
        elif stripped.get("outcome"):
            raw_kernel = str(stripped["outcome"])

    sorry_or_axiom_outcome = stripped.get("sorry_or_axiom_outcome") or stripped.get(
        "axiom_outcome"
    )

    permitted_axioms = (
        [str(ax) for ax in stripped["permitted_axioms"]]
        if isinstance(stripped.get("permitted_axioms"), list)
        else []
    )

    out: dict[str, Any] = {
        "kind": str(stripped.get("kind") or "openai_math_lean"),
        "verdict_line": (
            str(stripped["verdict_line"]) if stripped.get("verdict_line") else None
        ),
        "permitted_axioms": permitted_axioms,
        "permitted_axioms_ok": permitted_axioms_ok,
        "kernel_result": str(raw_kernel) if raw_kernel is not None else None,
        "sorry_or_axiom_outcome": (
            str(sorry_or_axiom_outcome) if sorry_or_axiom_outcome is not None else None
        ),
        "status": str(stripped["status"]) if stripped.get("status") else None,
        "outcome": str(stripped["outcome"]) if stripped.get("outcome") else None,
    }
    if stripped.get("challenge") and stripped.get("held_out") is False:
        out["challenge"] = str(stripped["challenge"])
    if isinstance(stripped.get("comparator_exit_code"), int) and not isinstance(
        stripped.get("comparator_exit_code"), bool
    ):
        out["comparator_exit_code"] = int(stripped["comparator_exit_code"])
    if isinstance(stripped.get("building_submission_reached"), bool):
        out["building_submission_reached"] = stripped["building_submission_reached"]
    if isinstance(stripped.get("retried_single_thread"), bool):
        out["retried_single_thread"] = stripped["retried_single_thread"]
    if stripped.get("failure_code"):
        out["failure_code"] = str(stripped["failure_code"])
    return out


def _sanitize_aesthetic_verdict(
    raw: Any,
    *,
    allowed_private_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Sanitize Watercolour ``aesthetic_verdict`` payload and resolve render URL."""
    if not isinstance(raw, Mapping):
        return None

    render_url: str | None = None
    raw_ref = raw.get("render_ref") or raw.get("render")
    if isinstance(raw_ref, Mapping):
        ref_key = _filter_object_key_for_call(
            raw_ref.get("object_key"),
            allowed_private_prefixes,
            require_private_scope=True,
        )
        render_url = _resolve_media_url(
            str(raw_ref.get("url") or raw_ref.get("render_url") or ""),
            ref_key,
        )
    elif isinstance(raw_ref, str) and raw_ref.strip():
        render_url = _resolve_media_url(raw_ref.strip(), None)
    elif isinstance(raw.get("render_url"), str) or isinstance(
        raw.get("render_object_key"), str
    ):
        ref_key = _filter_object_key_for_call(
            raw.get("render_object_key"),
            allowed_private_prefixes,
            require_private_scope=True,
        )
        render_url = _resolve_media_url(
            str(raw.get("render_url") or ""),
            ref_key,
        )

    raw_admissible = raw.get("admissible")
    if not isinstance(raw_admissible, bool) and isinstance(raw.get("passed"), bool):
        raw_admissible = raw["passed"]
    admissible = raw_admissible if isinstance(raw_admissible, bool) else False

    raw_violations = raw.get("violations")
    violations = (
        [str(v) for v in raw_violations if str(v).strip()]
        if isinstance(raw_violations, list)
        else []
    )

    out: dict[str, Any] = {
        "render_url": render_url or None,
        "render_sha256": (
            str(raw["render_sha256"]) if raw.get("render_sha256") else None
        ),
        "admissible": admissible,
        "violations": violations,
        "paint_fraction": _finite_float_or_none(raw.get("paint_fraction")),
        "judge_id": str(raw["judge_id"]) if raw.get("judge_id") else None,
        "judged": bool(raw.get("judged", False)),
        "quality_scored": bool(raw.get("quality_scored", False)),
    }
    if isinstance(raw.get("breakdown"), Mapping):
        sanitized_breakdown = _strip_forbidden_keys(
            raw["breakdown"], _AESTHETIC_FORBIDDEN_KEYS
        )
        if isinstance(sanitized_breakdown, dict):
            out["breakdown"] = sanitized_breakdown
    return out


_CORPUS_ARTIFACT_ID_RE = re.compile(r"^sha256:([0-9a-f]{64})$", re.IGNORECASE)
_CORPUS_MEDIA_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "screenshot",
        "scenario_image",
        "scenario_audio",
        "scenario_pdf",
        "scenario_media",
        "recording_combined",
        "recording_stereo",
        "recording_customer",
        "recording_assistant",
        "recording_video",
        "video",
    }
)
_CORPUS_AUDIO_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "scenario_audio",
        "recording_combined",
        "recording_stereo",
        "recording_customer",
        "recording_assistant",
    }
)


def _parse_corpus_media_artifact_id(value: Any) -> tuple[str | None, str | None]:
    """Return ``("sha256:<64hex>", "<64hex>")`` for a valid content-addressed artifact id."""
    if not isinstance(value, str):
        return None, None
    match = _CORPUS_ARTIFACT_ID_RE.match(value.strip())
    if not match:
        return None, None
    hex_digest = match.group(1).lower()
    return f"sha256:{hex_digest}", hex_digest


def _resolve_hosted_job_id_for_call(call_execution: Any) -> Any | None:
    """Resolve the owning ``HostedHarnessJob`` id for a call execution, if any."""
    direct_job_id = getattr(call_execution, "hosted_harness_job_id", None)
    if direct_job_id is not None:
        return direct_job_id
    for relation in (
        "hosted_harness_execution",
        "hosted_registration",
        "source_scenario",
    ):
        try:
            target = getattr(call_execution, relation, None)
        except (ObjectDoesNotExist, AttributeError):
            target = None
        if target is None:
            continue
        job_id = getattr(target, "job_id", None)
        if job_id is not None:
            return job_id
        job_obj = getattr(target, "job", None)
        if job_obj is not None and getattr(job_obj, "id", None) is not None:
            return job_obj.id
    if (
        getattr(call_execution, "_state", None) is not None
        and getattr(call_execution, "id", None) is not None
    ):
        from simulate.models.hosted_harness import (
            HostedHarnessExecution,
            HostedHarnessScenario,
        )

        call_id = call_execution.id
        job_id = (
            HostedHarnessExecution._base_manager.filter(call_execution_id=call_id)
            .values_list("job_id", flat=True)
            .first()
        )
        if job_id is not None:
            return job_id
        return (
            HostedHarnessScenario._base_manager.filter(call_execution_id=call_id)
            .values_list("job_id", flat=True)
            .first()
        )
    return None


def _lookup_materialized_scenario_for_call(
    call_execution: Any,
    meta: Mapping[str, Any],
    *,
    require_model: bool = True,
) -> Any:
    """Tenant/workspace/job-scoped lookup of the ``HostedHarnessScenario`` row for ``call_execution``."""
    if require_model and (
        getattr(call_execution, "_state", None) is None
        or getattr(call_execution, "id", None) is None
    ):
        return None

    scenario_key = _non_empty_text(meta.get("harness_scenario_key"))
    scenario_obj_id = getattr(call_execution, "scenario_id", None)
    if not scenario_key and scenario_obj_id is None:
        return None

    job_id = _resolve_hosted_job_id_for_call(call_execution)
    if job_id is None:
        return None

    from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario

    candidate_job_ids = [job_id]
    parent_env_id = (
        HostedHarnessJob._base_manager.filter(id=job_id)
        .values_list("environment_id", flat=True)
        .first()
    )
    if parent_env_id is not None and parent_env_id != job_id:
        candidate_job_ids.append(parent_env_id)

    qs = HostedHarnessScenario._base_manager.filter(
        job_id__in=candidate_job_ids,
        job__deleted=False,
    ).exclude(media_artifact_id="")
    try:
        test_exec = getattr(call_execution, "test_execution", None)
        run_test = (
            getattr(test_exec, "run_test", None) if test_exec is not None else None
        )
    except (ObjectDoesNotExist, AttributeError):
        run_test = None
    if run_test is not None:
        org_id = getattr(run_test, "organization_id", None)
        if org_id is not None:
            qs = qs.filter(job__organization_id=org_id)
        ws_id = getattr(run_test, "workspace_id", None)
        qs = (
            qs.filter(job__workspace_id=ws_id)
            if ws_id is not None
            else qs.filter(job__workspace_id__isnull=True)
        )

    reg: HostedHarnessScenario | None = None
    if scenario_key:
        rows = list(
            qs.filter(scenario_key=scenario_key).only(
                "job_id",
                "name",
                "media_kind",
                "media_artifact_id",
                "split",
                "materialization_spec",
            )
        )
        reg = next((r for r in rows if r.job_id == job_id), None) or (
            rows[0] if rows else None
        )
    if reg is None and scenario_obj_id is not None:
        rows = list(
            qs.filter(scenario_id=scenario_obj_id).only(
                "job_id",
                "name",
                "media_kind",
                "media_artifact_id",
                "split",
                "materialization_spec",
            )
        )
        reg = next((r for r in rows if r.job_id == job_id), None) or (
            rows[0] if rows else None
        )
    if reg is None or not _non_empty_text(getattr(reg, "media_artifact_id", None)):
        return None
    return reg


def _backfill_corpus_episode_from_scenario(
    call_execution: Any,
    meta: Mapping[str, Any],
    episode_payload: Any,
) -> tuple[Any, bool]:
    """Backfill ``media_pages`` / ``pdf_artifact_id`` from scoped ``HostedHarnessScenario.materialization_spec``.

    Returns ``(payload, suppress_scenario_pdf_fallback)``.
    Fail-closed version guard (P1-1):
    - Refuses backfill when the episode lacks a canonical ``media_artifact_id``.
    - Refuses backfill AND suppresses downstream scenario-key PDF fallback whenever the
      episode's primary ``media_artifact_id`` disagrees with the current scenario row OR
      any page digest already present on the episode is absent from the current scenario's
      ``media_pages`` (preventing same-cover v2 edits from bleeding onto v1 replays).
    """
    if not isinstance(episode_payload, Mapping):
        return episode_payload, False
    raw_media = episode_payload.get("media")
    media_map = raw_media if isinstance(raw_media, Mapping) else {}
    declared_media_kind = (
        str(episode_payload.get("media_kind") or media_map.get("kind") or "")
        .strip()
        .lower()
    )
    if declared_media_kind == "audio":
        return episode_payload, False
    has_pages = isinstance(episode_payload.get("media_pages"), list) and bool(
        episode_payload["media_pages"]
    )
    has_pdf = bool(
        _parse_corpus_media_artifact_id(
            episode_payload.get("pdf_artifact_id") or media_map.get("pdf_artifact_id")
        )[0]
    ) or any(
        _is_safe_media_url(str(candidate or ""))
        for candidate in (
            episode_payload.get("pdf_url"),
            media_map.get("pdf_url"),
        )
    )
    if has_pages and has_pdf:
        return episode_payload, False

    reg = _lookup_materialized_scenario_for_call(
        call_execution, meta, require_model=False
    )
    if reg is None:
        return episode_payload, False
    reg_mat_spec = getattr(reg, "materialization_spec", None)
    if not isinstance(reg_mat_spec, Mapping):
        return episode_payload, False

    ep_art_canonical, _ = _parse_corpus_media_artifact_id(
        episode_payload.get("media_artifact_id") or media_map.get("artifact_id")
    )
    reg_art_canonical, _ = _parse_corpus_media_artifact_id(
        getattr(reg, "media_artifact_id", None)
    )
    # Fail closed: never attach current scenario pages/PDF when episode lacks a primary digest.
    if not ep_art_canonical or not reg_art_canonical:
        return episode_payload, True
    # Never mix pages/PDF from a newer scenario version onto an older run's media digest.
    if ep_art_canonical != reg_art_canonical:
        return episode_payload, True

    sanitized_reg_pages: list[dict[str, Any]] = []
    if isinstance(reg_mat_spec.get("media_pages"), list):
        from simulate.services.harness_scenarios import _sanitize_scenario_media_pages

        sanitized_reg_pages = _sanitize_scenario_media_pages(
            reg_mat_spec.get("media_pages")
        )

    if has_pages:
        ep_page_digests = {
            page_canon
            for raw_page in episode_payload["media_pages"][:_MAX_CORPUS_MEDIA_PAGES]
            if isinstance(raw_page, Mapping)
            and (
                page_canon := _parse_corpus_media_artifact_id(
                    raw_page.get("media_artifact_id") or raw_page.get("artifact_id")
                )[0]
            )
        }
        reg_page_digests = {p["media_artifact_id"] for p in sanitized_reg_pages}
        # Same-cover v2 edit guard: if any episode page digest is absent from the current
        # scenario's media_pages, refuse backfill AND suppress scenario-key PDF fallback.
        if ep_page_digests and not ep_page_digests.issubset(reg_page_digests):
            return episode_payload, True

    merged = dict(episode_payload)
    changed = False
    if not has_pages and sanitized_reg_pages:
        merged["media_pages"] = sanitized_reg_pages
        changed = True
    if not has_pdf:
        pdf_canonical, _ = _parse_corpus_media_artifact_id(
            reg_mat_spec.get("pdf_artifact_id")
        )
        if pdf_canonical:
            merged["pdf_artifact_id"] = pdf_canonical
            changed = True
    return (merged if changed else episode_payload), False


def _resolve_materialized_scenario_corpus_episode(
    call_execution: Any,
    meta: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Synthesize a replay ``corpus_episode`` from a materialized ``HostedHarnessScenario``.

    Unified materialized runs store scenario media on ``HostedHarnessScenario`` rather than
    repeating it inside ``call_metadata["alk_visual_artifacts"]["corpus_episode"]``. Looking
    up the matching registered scenario lets the Run Replay ``CorpusEpisodePanel`` render the
    exact PNG/WAV input alongside deterministic verifier metrics while keeping INV-2 held-out
    redaction enforced downstream in ``sanitize_corpus_episode_evidence``.
    """
    reg = _lookup_materialized_scenario_for_call(
        call_execution, meta, require_model=True
    )
    if reg is None:
        return None

    episode: dict[str, Any] = {
        "media_artifact_id": str(reg.media_artifact_id).strip(),
        "split": _non_empty_text(getattr(reg, "split", None)) or "test",
    }
    media_kind = _non_empty_text(getattr(reg, "media_kind", None))
    if media_kind:
        episode["media_kind"] = media_kind.lower()
    caption = _non_empty_text(getattr(reg, "name", None))
    if caption:
        episode["caption"] = caption
    reg_mat_spec = getattr(reg, "materialization_spec", None)
    if isinstance(reg_mat_spec, Mapping):
        if isinstance(reg_mat_spec.get("media_pages"), list):
            from simulate.services.harness_scenarios import (
                _sanitize_scenario_media_pages,
            )

            sanitized_reg_pages = _sanitize_scenario_media_pages(
                reg_mat_spec.get("media_pages")
            )
            if sanitized_reg_pages:
                episode["media_pages"] = sanitized_reg_pages
        pdf_canonical, _ = _parse_corpus_media_artifact_id(
            reg_mat_spec.get("pdf_artifact_id")
        )
        if pdf_canonical:
            episode["pdf_artifact_id"] = pdf_canonical

    # Project verifier score & pass status from harness_evaluations (never ground truth).
    # Ingestion emits sub-goal checkpoints before verifier metrics, so resolve in two passes:
    # 1. verifier_id + score from the first metric eval (falling back to checkpoint only if
    #    no metric exists);
    # 2. passed from the checkpoint matching verifier_id -> harness_outcome_status -> first
    #    checkpoint.
    raw_evals = meta.get("harness_evaluations")
    eval_items = (
        [ev for ev in raw_evals if isinstance(ev, Mapping)]
        if isinstance(raw_evals, list)
        else []
    )
    metric_verifier_id: str | None = None
    for ev in eval_items:
        ev_kind = str(ev.get("kind") or "").strip().lower()
        if ev_kind != "metric":
            continue
        ev_name = _non_empty_text(ev.get("name"))
        if ev.get("score") is not None:
            score_val = _finite_float_or_none(ev.get("score"))
            if score_val is not None and "score" not in episode:
                episode["score"] = score_val
        if ev_name and metric_verifier_id is None:
            metric_verifier_id = re.sub(r"_score$", "", ev_name) or ev_name

    first_checkpoint_name: str | None = None
    first_checkpoint_passed: bool | None = None
    matching_checkpoint_passed: bool | None = None
    for ev in eval_items:
        ev_kind = str(ev.get("kind") or "").strip().lower()
        if ev_kind != "checkpoint" or not isinstance(ev.get("passed"), bool):
            continue
        ev_name = _non_empty_text(ev.get("name"))
        if ev_name and ev_name.strip().lower() == "subject":
            continue
        if first_checkpoint_passed is None:
            first_checkpoint_passed = ev["passed"]
        if first_checkpoint_name is None and ev_name:
            first_checkpoint_name = ev_name
        if (
            metric_verifier_id is not None
            and matching_checkpoint_passed is None
            and ev_name
            and (
                ev_name == metric_verifier_id
                or re.sub(r"_score$", "", ev_name) == metric_verifier_id
            )
        ):
            matching_checkpoint_passed = ev["passed"]

    if metric_verifier_id:
        episode["verifier_id"] = metric_verifier_id
    elif first_checkpoint_name:
        episode["verifier_id"] = first_checkpoint_name

    if matching_checkpoint_passed is not None:
        episode["passed"] = matching_checkpoint_passed
    else:
        outcome = str(meta.get("harness_outcome_status") or "").strip().lower()
        if outcome in {"passed", "pass"}:
            episode["passed"] = True
        elif outcome in {"failed", "fail", "error"}:
            episode["passed"] = False
        elif metric_verifier_id is None and first_checkpoint_passed is not None:
            episode["passed"] = first_checkpoint_passed

    return episode


_MAX_CORPUS_MEDIA_PAGES = 20
_ALLOWED_CORPUS_PAGE_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)


def _strip_untrusted_corpus_object_keys(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Remove raw object-key fields from untrusted corpus_episode payloads before sanitization."""
    cleaned = {
        k: v
        for k, v in payload.items()
        if k
        not in {
            "media_object_key",
            "played_media_object_key",
            "pdf_object_key",
            "object_key",
        }
    }
    raw_media = cleaned.get("media")
    if isinstance(raw_media, Mapping):
        cleaned["media"] = {
            k: v
            for k, v in raw_media.items()
            if k not in {"object_key", "played_object_key", "pdf_object_key"}
        }
    raw_pages = cleaned.get("media_pages")
    if isinstance(raw_pages, list):
        cleaned["media_pages"] = [
            _strip_untrusted_object_keys(page) if isinstance(page, Mapping) else page
            for page in raw_pages[:_MAX_CORPUS_MEDIA_PAGES]
        ]
    return cleaned


def _resolve_call_scenario_key(call_execution: Any) -> str | None:
    meta = getattr(call_execution, "call_metadata", None)
    if isinstance(meta, Mapping):
        key = _non_empty_text(meta.get("harness_scenario_key"))
        if key:
            return key
    try:
        hhe = getattr(call_execution, "hosted_harness_execution", None)
        if hhe is not None:
            key = _non_empty_text(getattr(hhe, "scenario_key", None))
            if key:
                return key
    except (ObjectDoesNotExist, AttributeError):
        pass
    return None


def _enrich_corpus_episode_media(
    call_execution: Any,
    episode_payload: Any,
    *,
    allow_scenario_pdf_fallback: bool = True,
) -> Any:
    """Resolve ``played_media_artifact_id`` and ``media_artifact_id`` against scoped ``HostedHarnessArtifact`` rows."""
    if not isinstance(episode_payload, Mapping):
        return episode_payload

    # Security (P1-3): NEVER trust raw *_object_key fields from untrusted visual_timeline
    # or world_state payloads; presigned URLs are minted ONLY from tenant/job-scoped DB rows.
    base_payload = _strip_untrusted_corpus_object_keys(episode_payload)

    raw_media = base_payload.get("media")
    media_map = raw_media if isinstance(raw_media, Mapping) else {}
    has_existing_url = any(
        _is_safe_media_url(str(candidate or ""))
        for candidate in (
            base_payload.get("media_url"),
            media_map.get("url"),
            base_payload.get("image_url"),
            base_payload.get("audio_url"),
        )
    )
    has_existing_played = any(
        _is_safe_media_url(str(candidate or ""))
        for candidate in (
            base_payload.get("played_media_url"),
            media_map.get("played_url"),
        )
    )
    has_existing_pdf = any(
        _is_safe_media_url(str(candidate or ""))
        for candidate in (
            base_payload.get("pdf_url"),
            media_map.get("pdf_url"),
        )
    )

    _initial_canonical, initial_hex = _parse_corpus_media_artifact_id(
        base_payload.get("media_artifact_id") or media_map.get("artifact_id")
    )
    _played_canonical, played_hex = _parse_corpus_media_artifact_id(
        base_payload.get("played_media_artifact_id")
        or media_map.get("played_artifact_id")
    )
    _pdf_canonical, pdf_hex = _parse_corpus_media_artifact_id(
        base_payload.get("pdf_artifact_id") or media_map.get("pdf_artifact_id")
    )

    need_initial = initial_hex is not None and not has_existing_url
    need_played = played_hex is not None and not has_existing_played
    need_pdf = pdf_hex is not None and not has_existing_pdf

    raw_pages = base_payload.get("media_pages")
    page_entries: list[tuple[dict[str, Any], str | None, bool]] = []
    if isinstance(raw_pages, list):
        for raw_page in raw_pages[:_MAX_CORPUS_MEDIA_PAGES]:
            if not isinstance(raw_page, Mapping):
                continue
            page_copy = dict(raw_page)
            has_page_url = _is_safe_media_url(
                str(page_copy.get("url") or page_copy.get("media_url") or "")
            )
            _page_canonical, page_hex = _parse_corpus_media_artifact_id(
                page_copy.get("media_artifact_id") or page_copy.get("artifact_id")
            )
            need_page = page_hex is not None and not has_page_url
            page_entries.append((page_copy, page_hex, need_page))

    need_pages = any(need_page for _, _, need_page in page_entries)
    call_scenario_key = _resolve_call_scenario_key(call_execution)
    declared_media_kind = (
        str(base_payload.get("media_kind") or media_map.get("kind") or "")
        .strip()
        .lower()
    )
    need_pdf_by_scenario = (
        allow_scenario_pdf_fallback
        and pdf_hex is None
        and not has_existing_pdf
        and bool(call_scenario_key)
        and declared_media_kind != "audio"
        and (bool(page_entries) or initial_hex is not None)
    )
    if (
        not need_initial
        and not need_played
        and not need_pages
        and not need_pdf
        and not need_pdf_by_scenario
    ):
        return base_payload

    job_id = _resolve_hosted_job_id_for_call(call_execution)
    if job_id is None:
        return base_payload

    from django.db.models import Q

    from simulate.models.hosted_harness import HostedHarnessArtifact, HostedHarnessJob
    from simulate.services.hosted_harness_ingestion import artifact_read_url

    candidate_job_ids = [job_id]
    parent_env_id = (
        HostedHarnessJob._base_manager.filter(id=job_id)
        .values_list("environment_id", flat=True)
        .first()
    )
    if parent_env_id is not None and parent_env_id != job_id:
        candidate_job_ids.append(parent_env_id)

    wanted_digests = list(
        dict.fromkeys(
            d
            for d in (
                played_hex if need_played else None,
                initial_hex if need_initial else None,
                pdf_hex if need_pdf else None,
                *(
                    page_hex
                    for _, page_hex, need_page in page_entries
                    if need_page and page_hex is not None
                ),
            )
            if d is not None
        )
    )
    artifact_filter = Q(pk__in=[])
    if wanted_digests:
        artifact_filter |= Q(
            sha256__in=wanted_digests,
            kind__in=_CORPUS_MEDIA_ARTIFACT_KINDS,
        )
    pdf_scenario_keys: tuple[str, ...] = ()
    if need_pdf_by_scenario and call_scenario_key:
        pdf_scenario_keys = (f"{call_scenario_key}#pdf", call_scenario_key)
        artifact_filter |= Q(
            kind="scenario_pdf",
            scenario_key__in=pdf_scenario_keys,
        )
    qs = HostedHarnessArtifact.no_workspace_objects.filter(
        artifact_filter,
        job_id__in=candidate_job_ids,
        job__deleted=False,
    )
    # P2-1: Do NOT filter the queryset on scenario_key. HostedHarnessArtifact.scenario_key
    # is nullable (None) and unique on (job, sha256), so NULL-key and shared-digest rows
    # belong to the same tenant/workspace/job with identical bytes. Exact scenario_key
    # preference is applied in _pick_artifact below.
    try:
        test_exec = getattr(call_execution, "test_execution", None)
        run_test = (
            getattr(test_exec, "run_test", None) if test_exec is not None else None
        )
    except (ObjectDoesNotExist, AttributeError):
        run_test = None
    if run_test is not None:
        org_id = getattr(run_test, "organization_id", None)
        if org_id is not None:
            qs = qs.filter(job__organization_id=org_id)
        ws_id = getattr(run_test, "workspace_id", None)
        qs = (
            qs.filter(job__workspace_id=ws_id)
            if ws_id is not None
            else qs.filter(job__workspace_id__isnull=True)
        )

    artifacts = list(
        qs.order_by("-created_at", "-id").only(
            "job_id", "sha256", "object_key", "kind", "content_type", "scenario_key"
        )
    )

    def _is_pdf_artifact(artifact_obj) -> bool:
        return str(artifact_obj.kind or "").strip().lower() == "scenario_pdf"

    def _pick_artifact(digest: str | None, *, pdf_only: bool = False):
        if not digest:
            return None
        matches = [
            a
            for a in artifacts
            if a.sha256 == digest
            and (_is_pdf_artifact(a) if pdf_only else not _is_pdf_artifact(a))
        ]
        if not matches:
            return None
        if call_scenario_key:
            preferred_keys = (
                (f"{call_scenario_key}#pdf", call_scenario_key)
                if pdf_only
                else (call_scenario_key,)
            )
            exact_scenario = [a for a in matches if a.scenario_key in preferred_keys]
            if exact_scenario:
                matches = exact_scenario
        return next((a for a in matches if a.job_id == job_id), None) or matches[0]

    played_artifact = _pick_artifact(played_hex) if need_played else None
    initial_artifact = _pick_artifact(initial_hex) if need_initial else None

    enriched = dict(base_payload)

    def _infer_media_kind(artifact_obj) -> str | None:
        art_kind = str(artifact_obj.kind or "").strip().lower()
        art_ct = str(artifact_obj.content_type or "").strip().lower()
        if art_kind in _CORPUS_AUDIO_ARTIFACT_KINDS or art_ct.startswith("audio/"):
            return "audio"
        if art_kind in {"screenshot", "scenario_image"} or art_ct.startswith("image/"):
            return "image"
        return None

    minted_url_cache: dict[str, str | None] = {}

    def _mint_safe_url(object_key: str) -> str | None:
        if object_key in minted_url_cache:
            return minted_url_cache[object_key]
        from tfc.utils.storage_client import PRIVATE_PREFIXES

        try:
            if object_key.startswith(PRIVATE_PREFIXES):
                url = _resolve_media_url("", object_key)
            else:
                url = artifact_read_url(object_key)
        except Exception:
            minted_url_cache[object_key] = None
            return None
        safe_url = url if _is_safe_media_url(url) else None
        minted_url_cache[object_key] = safe_url
        return safe_url

    if played_artifact is not None and isinstance(played_artifact.object_key, str):
        played_key = played_artifact.object_key.strip()
        if played_key:
            minted_played = _mint_safe_url(played_key)
            if minted_played:
                enriched["played_media_url"] = minted_played
            inferred_played_kind = _infer_media_kind(played_artifact)
            if inferred_played_kind:
                enriched["played_media_kind"] = inferred_played_kind
            if not _non_empty_text(
                enriched.get("played_media_mime")
            ) and _non_empty_text(played_artifact.content_type):
                enriched["played_media_mime"] = (
                    str(played_artifact.content_type).strip().lower()
                )

    if initial_artifact is not None and isinstance(initial_artifact.object_key, str):
        initial_key = initial_artifact.object_key.strip()
        if initial_key:
            minted_initial = _mint_safe_url(initial_key)
            if minted_initial:
                enriched["media_url"] = minted_initial
            if not _non_empty_text(enriched.get("media_kind")):
                inferred = _infer_media_kind(initial_artifact)
                if inferred:
                    enriched["media_kind"] = inferred
            if not _non_empty_text(enriched.get("media_mime")) and _non_empty_text(
                initial_artifact.content_type
            ):
                enriched["media_mime"] = (
                    str(initial_artifact.content_type).strip().lower()
                )

    if page_entries:
        resolved_pages: list[dict[str, Any]] = []
        for page_copy, page_hex, need_page in page_entries:
            if need_page and page_hex:
                page_artifact = _pick_artifact(page_hex)
                if (
                    page_artifact is not None
                    and isinstance(page_artifact.object_key, str)
                    and _infer_media_kind(page_artifact) == "image"
                ):
                    page_key = page_artifact.object_key.strip()
                    if page_key:
                        minted_page_url = _mint_safe_url(page_key)
                        if minted_page_url:
                            page_copy["url"] = minted_page_url
                            page_copy["media_kind"] = "image"
                            if not _non_empty_text(
                                page_copy.get("media_mime") or page_copy.get("mime")
                            ) and _non_empty_text(page_artifact.content_type):
                                page_copy["media_mime"] = (
                                    str(page_artifact.content_type).strip().lower()
                                )
            resolved_pages.append(page_copy)
        enriched["media_pages"] = resolved_pages
        if not _is_safe_media_url(str(enriched.get("media_url") or "")):
            first_page_url = next(
                (
                    str(p.get("url") or "").strip()
                    for p in resolved_pages
                    if _is_safe_media_url(str(p.get("url") or ""))
                ),
                "",
            )
            if first_page_url:
                enriched["media_url"] = first_page_url
                if not _non_empty_text(enriched.get("media_kind")):
                    enriched["media_kind"] = "image"

    pdf_artifact = None
    if need_pdf and pdf_hex:
        pdf_artifact = _pick_artifact(pdf_hex, pdf_only=True)
    elif need_pdf_by_scenario and pdf_scenario_keys:
        pdf_matches = [
            a
            for a in artifacts
            if _is_pdf_artifact(a) and a.scenario_key in pdf_scenario_keys
        ]
        if pdf_matches:
            preferred_pdf = [
                a for a in pdf_matches if a.scenario_key == pdf_scenario_keys[0]
            ]
            pool = preferred_pdf or pdf_matches
            pdf_artifact = next((a for a in pool if a.job_id == job_id), None) or pool[0]

    if pdf_artifact is not None and isinstance(pdf_artifact.object_key, str):
        pdf_key = pdf_artifact.object_key.strip()
        if pdf_key:
            minted_pdf = _mint_safe_url(pdf_key)
            if minted_pdf:
                enriched["pdf_url"] = minted_pdf
                if isinstance(pdf_artifact.sha256, str) and pdf_artifact.sha256.strip():
                    enriched["pdf_artifact_id"] = (
                        f"sha256:{pdf_artifact.sha256.strip().lower()}"
                    )

    return enriched


def _infer_media_kind_from_url(url: str) -> str | None:
    if not url:
        return None
    path = urlsplit(url).path.lower()
    if path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg")):
        return "image"
    if path.endswith((".wav", ".mp3", ".mpeg", ".ogg", ".m4a", ".flac", ".aac")):
        return "audio"
    return None


def sanitize_corpus_episode_evidence(
    episode_payload: Any,
    *,
    allowed_private_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Sanitize a synthetic corpus episode payload for browser replay.

    Fail-closed security invariant:
    - ``reference`` (and any ``written_form`` / ``ground_truth`` / ``expected`` keys,
      including inside ``field_matches``) is STRIPPED completely on the server whenever
      ``split`` is ``"test"``, ``"blind"``, unknown, or missing, and ``reference_redacted``
      is set to ``True``.
    - Only when ``split`` is explicitly ``"train"`` or ``"validation"`` may ``reference``
      be returned for debugging and inline diffs.
    """
    if not isinstance(episode_payload, Mapping):
        return None

    raw_split = episode_payload.get("split")
    split = (
        raw_split.strip().lower()
        if isinstance(raw_split, str) and raw_split.strip()
        else None
    )
    allow_reference = split in _CORPUS_REVEAL_SPLITS

    raw_media = episode_payload.get("media")
    media_map = raw_media if isinstance(raw_media, Mapping) else {}

    raw_kind = episode_payload.get("media_kind") or media_map.get("kind")
    media_kind = (
        raw_kind.strip().lower()
        if isinstance(raw_kind, str) and raw_kind.strip()
        else None
    )
    if media_kind not in _CORPUS_MEDIA_KINDS:
        if episode_payload.get("audio_url") or media_map.get("audio_url"):
            media_kind = "audio"
        elif episode_payload.get("image_url") or media_map.get("image_url"):
            media_kind = "image"
        else:
            media_kind = None

    raw_url = (
        episode_payload.get("media_url")
        or media_map.get("url")
        or episode_payload.get("image_url")
        or episode_payload.get("audio_url")
        or ""
    )
    raw_object_key = (
        episode_payload.get("media_object_key")
        or media_map.get("object_key")
        or episode_payload.get("object_key")
    )
    filtered_object_key = _filter_object_key_for_call(
        raw_object_key,
        allowed_private_prefixes,
        require_private_scope=False,
    )
    media_url = _resolve_media_url(
        str(raw_url or ""),
        filtered_object_key,
    )
    raw_played_url = (
        episode_payload.get("played_media_url") or media_map.get("played_url") or ""
    )
    # P1-3: NEVER presign raw played_media_object_key / media.played_object_key;
    # played_media_url must already be a safe URL (minted only via scoped DB lookup).
    played_media_url = (
        str(raw_played_url).strip()
        if _is_safe_media_url(str(raw_played_url or ""))
        else ""
    )
    media_artifact_id, _ = _parse_corpus_media_artifact_id(
        episode_payload.get("media_artifact_id") or media_map.get("artifact_id")
    )
    played_media_artifact_id, _ = _parse_corpus_media_artifact_id(
        episode_payload.get("played_media_artifact_id")
        or media_map.get("played_artifact_id")
    )
    raw_pdf_url = episode_payload.get("pdf_url") or media_map.get("pdf_url") or ""
    pdf_url = (
        str(raw_pdf_url).strip()
        if _is_safe_media_url(str(raw_pdf_url or ""))
        else ""
    )
    pdf_artifact_id, _ = _parse_corpus_media_artifact_id(
        episode_payload.get("pdf_artifact_id") or media_map.get("pdf_artifact_id")
    )

    def _clean_mime(raw_val: Any) -> str | None:
        text = _non_empty_text(raw_val)
        if text and re.fullmatch(
            r"[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}",
            text.lower(),
        ):
            return text.lower()
        return None

    media_mime = _clean_mime(
        episode_payload.get("media_mime") or media_map.get("mime_type")
    )
    if media_kind is None and media_mime:
        if media_mime.startswith("image/"):
            media_kind = "image"
        elif media_mime.startswith("audio/"):
            media_kind = "audio"
    if media_kind is None and media_url:
        media_kind = _infer_media_kind_from_url(media_url)

    played_media_mime = _clean_mime(
        episode_payload.get("played_media_mime") or media_map.get("played_mime_type")
    )
    raw_played_kind = episode_payload.get("played_media_kind")
    played_media_kind = (
        raw_played_kind.strip().lower()
        if isinstance(raw_played_kind, str)
        and raw_played_kind.strip().lower() in _CORPUS_MEDIA_KINDS
        else None
    )
    if played_media_kind is None and played_media_mime:
        if played_media_mime.startswith("image/"):
            played_media_kind = "image"
        elif played_media_mime.startswith("audio/"):
            played_media_kind = "audio"
    if played_media_kind is None and played_media_url:
        played_media_kind = _infer_media_kind_from_url(played_media_url)

    raw_prediction = episode_payload.get("prediction")
    prediction: Any = None
    if isinstance(raw_prediction, (str, int, float, bool)):
        prediction = raw_prediction
    elif isinstance(raw_prediction, (Mapping, list, tuple)):
        prediction = _strip_forbidden_keys(
            raw_prediction, _CORPUS_REFERENCE_FORBIDDEN_KEYS
        )

    raw_field_matches = episode_payload.get("field_matches")
    field_matches: list[dict[str, Any]] = []
    if isinstance(raw_field_matches, list):
        for item in raw_field_matches[:200]:
            if not isinstance(item, Mapping):
                continue
            source_item = (
                item
                if allow_reference
                else _strip_forbidden_keys(item, _CORPUS_REFERENCE_FORBIDDEN_KEYS)
            )
            if not isinstance(source_item, Mapping):
                continue
            field_name = (
                source_item.get("field")
                or source_item.get("key")
                or source_item.get("name")
            )
            row: dict[str, Any] = {
                "field": str(field_name) if field_name is not None else "",
            }
            if "predicted" in source_item or "prediction" in source_item:
                row["predicted"] = source_item.get(
                    "predicted", source_item.get("prediction")
                )
            if allow_reference:
                if "expected" in source_item:
                    row["expected"] = source_item["expected"]
                elif "reference" in source_item:
                    row["expected"] = source_item["reference"]
            raw_matched = source_item.get("matched")
            if not isinstance(raw_matched, bool) and isinstance(
                source_item.get("exact"), bool
            ):
                raw_matched = source_item["exact"]
            if isinstance(raw_matched, bool):
                row["matched"] = raw_matched
            row_score = _finite_float_or_none(source_item.get("score"))
            if row_score is not None:
                row["score"] = row_score
            field_matches.append(row)

    verifier_id = _non_empty_text(episode_payload.get("verifier_id"))
    score = _finite_float_or_none(episode_payload.get("score"))
    passed = (
        episode_payload["passed"]
        if isinstance(episode_payload.get("passed"), bool)
        else None
    )
    error_rate = _finite_float_or_none(episode_payload.get("error_rate"))
    error_unit = _non_empty_text(episode_payload.get("error_unit"))
    tts_backend = _non_empty_text(episode_payload.get("tts_backend"))
    license_spdx = _non_empty_text(episode_payload.get("license_spdx"))
    evaluation_only = (
        episode_payload["evaluation_only"]
        if isinstance(episode_payload.get("evaluation_only"), bool)
        else None
    )
    caption = _non_empty_text(
        episode_payload.get("media_caption") or episode_payload.get("caption")
    )
    prompt = _non_empty_text(episode_payload.get("prompt"))

    raw_media_pages = episode_payload.get("media_pages")
    sanitized_pages_by_num: dict[int, dict[str, Any]] = {}
    if isinstance(raw_media_pages, list):
        for raw_page in raw_media_pages[:_MAX_CORPUS_MEDIA_PAGES]:
            if not isinstance(raw_page, Mapping):
                continue
            raw_pnum = raw_page.get("page_number")
            if (
                not isinstance(raw_pnum, int)
                or isinstance(raw_pnum, bool)
                or raw_pnum < 1
                or raw_pnum > _MAX_CORPUS_MEDIA_PAGES
            ):
                continue
            raw_page_kind = _non_empty_text(
                raw_page.get("kind") or raw_page.get("media_kind")
            )
            if raw_page_kind is not None and raw_page_kind.lower() != "image":
                continue
            raw_page_url = str(
                raw_page.get("url") or raw_page.get("media_url") or ""
            ).strip()
            if not _is_safe_media_url(raw_page_url):
                continue
            page_mime = _clean_mime(
                raw_page.get("mime") or raw_page.get("media_mime")
            )
            if page_mime not in _ALLOWED_CORPUS_PAGE_MIMES:
                page_mime = ""
            page_art_id, _ = _parse_corpus_media_artifact_id(
                raw_page.get("artifact_id") or raw_page.get("media_artifact_id")
            )
            sanitized_pages_by_num.setdefault(
                raw_pnum,
                {
                    "page_number": raw_pnum,
                    "url": raw_page_url,
                    "mime": page_mime,
                    "kind": "image",
                    "artifact_id": page_art_id or "",
                },
            )
    sanitized_media_pages = [
        sanitized_pages_by_num[n] for n in sorted(sanitized_pages_by_num)
    ]

    serving_played = bool(played_media_url)
    effective_media_url = (
        played_media_url
        or media_url
        or (sanitized_media_pages[0]["url"] if sanitized_media_pages else None)
    )
    effective_media_kind = (
        (
            played_media_kind
            if played_media_kind is not None
            else (media_kind if played_media_mime is None else None)
        )
        if serving_played
        else (media_kind or ("image" if sanitized_media_pages else None))
    )
    # P2-7: Never inherit a mismatched initial media_mime when serving played media.
    effective_media_mime = played_media_mime if serving_played else media_mime
    effective_media_artifact_id = (
        played_media_artifact_id or media_artifact_id
        if serving_played
        else (
            media_artifact_id
            or (
                sanitized_media_pages[0]["artifact_id"] or None
                if sanitized_media_pages
                else None
            )
        )
    )
    has_signal = (
        any(
            value is not None
            for value in (
                effective_media_kind,
                effective_media_url,
                media_artifact_id,
                played_media_artifact_id,
                prediction,
                split,
                verifier_id,
                score,
                passed,
                error_rate,
                tts_backend,
                license_spdx,
                evaluation_only,
            )
        )
        or bool(field_matches)
        or bool(sanitized_media_pages)
    )
    if not has_signal:
        return None

    out: dict[str, Any] = {
        "media_kind": effective_media_kind,
        "media_url": effective_media_url,
        "prediction": prediction,
        "split": split,
        "reference_redacted": not allow_reference,
        "verifier_id": verifier_id,
        "score": score,
        "passed": passed,
        "error_rate": error_rate,
        "error_unit": error_unit,
        "field_matches": field_matches,
        "tts_backend": tts_backend,
        "license_spdx": license_spdx,
        "evaluation_only": evaluation_only,
    }
    if sanitized_media_pages:
        out["media_pages"] = sanitized_media_pages
    if pdf_url:
        out["pdf_url"] = pdf_url
    if pdf_artifact_id is not None:
        out["pdf_artifact_id"] = pdf_artifact_id
    if effective_media_artifact_id is not None:
        out["media_artifact_id"] = effective_media_artifact_id
    if effective_media_mime is not None:
        out["media_mime"] = effective_media_mime
    if serving_played:
        out["played_media_url"] = played_media_url
        if media_url and media_url != played_media_url:
            out["initial_media_url"] = media_url
        if media_artifact_id is not None and media_artifact_id != effective_media_artifact_id:
            out["initial_media_artifact_id"] = media_artifact_id
    if played_media_artifact_id is not None:
        out["played_media_artifact_id"] = played_media_artifact_id
    if played_media_mime is not None:
        out["played_media_mime"] = played_media_mime
    if caption is not None:
        out["caption"] = caption
    if prompt is not None:
        out["prompt"] = prompt
    if allow_reference and episode_payload.get("reference") is not None:
        out["reference"] = episode_payload["reference"]
    return out


_ATTACHED_MEDIA_HEADER_RE = re.compile(
    r"^(?:\[Attached (?:image|audio)(?:/[^\]]*)?:[^\]]*\][ \t]*(?:\r?\n|$))+",
    re.IGNORECASE,
)


def _strip_attached_media_header(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    stripped = _ATTACHED_MEDIA_HEADER_RE.sub("", text.lstrip())
    return _non_empty_text(stripped)


def _extract_first_user_chat_prompt(call_execution: Any) -> str | None:
    """Return the first verbatim ``user`` message sent in ``simulate_chat_message``,
    with any leading ``[Attached image/audio: ...]`` header line stripped."""
    if (
        getattr(call_execution, "_state", None) is None
        or getattr(call_execution, "id", None) is None
    ):
        return None

    from simulate.models.chat_message import ChatMessageModel

    rows = (
        ChatMessageModel.no_workspace_objects.filter(
            call_execution_id=call_execution.id,
            role=ChatMessageModel.RoleChoices.USER,
        )
        .order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
        .only("messages", "content")[:5]
    )
    for row in rows:
        texts = [
            msg for msg in (row.messages or []) if isinstance(msg, str) and msg.strip()
        ]
        if not texts and isinstance(row.content, list):
            texts = [
                item["content"]
                for item in row.content
                if isinstance(item, Mapping)
                and isinstance(item.get("content"), str)
                and item["content"].strip()
            ]
        for text in texts:
            cleaned = _strip_attached_media_header(text)
            if cleaned:
                return cleaned
    return None


def build_visual_evidence(call_execution: Any) -> dict[str, Any] | None:
    """Project ALK visual artifacts (video, timeline, screenshots, CUA guards) onto call detail.

    Returns ``None`` for standard voice/chat calls with no visual artifacts so existing
    call drawers remain completely unaffected. Validates all emitted media URLs and
    mints short-lived presigned URLs on read for objects under private storage prefixes.
    """
    meta = getattr(call_execution, "call_metadata", None)
    if not isinstance(meta, Mapping):
        return None

    visual = meta.get("alk_visual_artifacts")
    rec_artifacts = meta.get("alk_recording_artifacts")
    visual_map = dict(visual) if isinstance(visual, Mapping) else {}
    rec_map = dict(rec_artifacts) if isinstance(rec_artifacts, Mapping) else {}

    allowed_private_prefixes = _allowed_private_prefixes_for_call(call_execution)

    video_entry = visual_map.get("recording_video") or rec_map.get("recording_video")
    raw_video_url = ""
    video_object_key: str | None = None
    if isinstance(video_entry, Mapping):
        raw_video_url = str(
            video_entry.get("recording_url") or video_entry.get("url") or ""
        )
        video_object_key = _filter_object_key_for_call(
            video_entry.get("object_key"),
            allowed_private_prefixes,
            require_private_scope=False,
        )
    elif isinstance(visual_map.get("video_url"), str):
        raw_video_url = visual_map["video_url"]
    video_url = _resolve_media_url(raw_video_url, video_object_key)

    timeline = visual_map.get("timeline")
    raw_screenshots = visual_map.get("screenshots")
    cua_guards = visual_map.get("cua_guards")
    site_changes = visual_map.get("site_changes")
    if site_changes is None and isinstance(timeline, Mapping):
        site_changes = timeline.get("site_changes")
    allowed_sites = visual_map.get("allowed_sites")
    if allowed_sites is None and isinstance(timeline, Mapping):
        allowed_sites = timeline.get("allowed_sites")
    document_layers = visual_map.get("document_layers")
    if document_layers is None and isinstance(timeline, Mapping):
        document_layers = timeline.get("document_layers")

    world_state = meta.get("world_state")
    episode_ws = (
        world_state.get("episode")
        if isinstance(world_state, Mapping)
        and isinstance(world_state.get("episode"), Mapping)
        else {}
    )

    def _pick_panel(key: str) -> Any:
        val = visual_map.get(key)
        if val is not None:
            return val
        if isinstance(timeline, Mapping) and timeline.get(key) is not None:
            # P1-2: Guest-uploaded visual_timeline JSON must never supply private object keys.
            return _strip_untrusted_object_keys(timeline.get(key))
        if isinstance(episode_ws, Mapping) and episode_ws.get(key) is not None:
            return _strip_untrusted_object_keys(episode_ws.get(key))
        return None

    document_grade = _sanitize_document_grade(_pick_panel("document_grade"))
    geo_replay = _sanitize_geo_replay(
        _pick_panel("geo_replay"),
        allowed_private_prefixes=allowed_private_prefixes,
    )
    proof_trace = _sanitize_proof_trace(_pick_panel("proof_trace"))
    aesthetic_verdict = _sanitize_aesthetic_verdict(
        _pick_panel("aesthetic_verdict"),
        allowed_private_prefixes=allowed_private_prefixes,
    )
    raw_corpus_episode = _pick_panel("corpus_episode")
    if raw_corpus_episode is None:
        raw_corpus_episode = _pick_panel("corpus_evidence")
    if raw_corpus_episode is None and isinstance(world_state, Mapping):
        raw_ws_corpus = world_state.get("corpus_episode") or world_state.get(
            "corpus_evidence"
        )
        if raw_ws_corpus is not None:
            raw_corpus_episode = _strip_untrusted_object_keys(raw_ws_corpus)
    suppress_scenario_pdf_fallback = False
    if raw_corpus_episode is None:
        raw_corpus_episode = _resolve_materialized_scenario_corpus_episode(
            call_execution, meta
        )
    else:
        raw_corpus_episode, suppress_scenario_pdf_fallback = (
            _backfill_corpus_episode_from_scenario(
                call_execution, meta, raw_corpus_episode
            )
        )
    raw_corpus_episode = _enrich_corpus_episode_media(
        call_execution,
        raw_corpus_episode,
        allow_scenario_pdf_fallback=not suppress_scenario_pdf_fallback,
    )
    corpus_episode = sanitize_corpus_episode_evidence(
        raw_corpus_episode,
        allowed_private_prefixes=allowed_private_prefixes,
    )
    surface = visual_map.get("surface")

    screenshots: list[dict[str, Any]] = []
    if isinstance(raw_screenshots, list):
        for shot in raw_screenshots:
            if not isinstance(shot, Mapping):
                continue
            raw_shot_key = shot.get("object_key")
            shot_key = _filter_object_key_for_call(
                raw_shot_key,
                allowed_private_prefixes,
                require_private_scope=False,
            )
            raw_shot_url = str(shot.get("url") or "")
            resolved_shot_url = _resolve_media_url(raw_shot_url, shot_key)
            if (raw_shot_url or raw_shot_key) and not resolved_shot_url:
                continue
            shot_out = dict(shot)
            if resolved_shot_url:
                shot_out["url"] = resolved_shot_url
            screenshots.append(shot_out)

    final_render_url: str | None = None
    raw_final_render = visual_map.get("final_render")
    if isinstance(raw_final_render, Mapping):
        fr_key = _filter_object_key_for_call(
            raw_final_render.get("object_key"),
            allowed_private_prefixes,
            require_private_scope=False,
        )
        final_render_url = _resolve_media_url(
            str(raw_final_render.get("url") or ""),
            fr_key,
        )
    elif isinstance(visual_map.get("final_render_url"), str) or isinstance(
        visual_map.get("final_render_object_key"), str
    ):
        fr_key = _filter_object_key_for_call(
            visual_map.get("final_render_object_key"),
            allowed_private_prefixes,
            require_private_scope=False,
        )
        final_render_url = _resolve_media_url(
            str(visual_map.get("final_render_url") or ""),
            fr_key,
        )
    if not final_render_url:
        for shot in reversed(screenshots):
            if str(shot.get("frame_kind") or "").strip().lower() == "final_render":
                shot_url = shot.get("url")
                if isinstance(shot_url, str) and shot_url:
                    final_render_url = shot_url
                    break

    if not any(
        [
            video_url,
            timeline,
            screenshots,
            cua_guards,
            surface,
            document_layers,
            final_render_url,
            document_grade,
            geo_replay,
            proof_trace,
            aesthetic_verdict,
            corpus_episode,
        ]
    ):
        return None

    steps = (
        list(timeline.get("steps") or [])
        if isinstance(timeline, Mapping)
        else (list(timeline) if isinstance(timeline, list) else [])
    )
    action_counts: dict[str, int] = {}
    for step in steps:
        if isinstance(step, Mapping):
            act = str(step.get("action") or "other")
            action_counts[act] = action_counts.get(act, 0) + 1

    scenario_obj = getattr(call_execution, "scenario", None)
    source_scenario = resolve_source_scenario(call_execution)
    is_materialized_or_corpus = bool(corpus_episode) or bool(
        source_scenario is not None
        and isinstance(getattr(source_scenario, "materialization_spec", None), Mapping)
        and bool(getattr(source_scenario, "materialization_spec", None))
    )
    verbatim_prompt: str | None = None
    if is_materialized_or_corpus:
        verbatim_prompt = (
            _non_empty_text(corpus_episode.get("prompt"))
            if isinstance(corpus_episode, Mapping)
            else None
        ) or _extract_first_user_chat_prompt(call_execution)
    task_text = (
        verbatim_prompt
        or _non_empty_text(visual_map.get("task"))
        or (
            _non_empty_text(timeline.get("task"))
            if isinstance(timeline, Mapping)
            else None
        )
        or extract_source_scenario_task(source_scenario, meta)
        or _non_empty_text(getattr(scenario_obj, "prompt", None))
        or _non_empty_text(getattr(scenario_obj, "description", None))
        or ""
    )
    persona_raw = (
        _non_empty_persona(visual_map.get("persona"))
        or _non_empty_persona(
            timeline.get("persona") if isinstance(timeline, Mapping) else None
        )
        or _extract_source_scenario_persona(source_scenario, meta)
        or None
    )
    persona_out: dict[str, Any] | None = None
    if isinstance(persona_raw, Mapping):
        p_name = str(persona_raw.get("name") or persona_raw.get("label") or "").strip()
        p_role = str(
            persona_raw.get("role")
            or persona_raw.get("title")
            or persona_raw.get("occupation")
            or ""
        ).strip()
        p_desc = str(persona_raw.get("description") or "").strip()
        if p_name or p_role:
            persona_out = {"name": p_name or p_role}
            if p_role:
                persona_out["role"] = p_role
            if p_desc:
                persona_out["description"] = p_desc
    elif isinstance(persona_raw, str) and persona_raw.strip():
        persona_out = {"label": persona_raw.strip()}

    raw_checks = visual_map.get("expected_checks") or (
        timeline.get("expected_checks") if isinstance(timeline, Mapping) else []
    )
    normalized_checks: list[dict[str, Any]] = []
    if isinstance(raw_checks, list):
        for chk in raw_checks:
            if isinstance(chk, Mapping):
                chk_name = str(
                    chk.get("name") or chk.get("label") or chk.get("check") or ""
                ).strip()
                if not chk_name:
                    continue
                entry: dict[str, Any] = {"name": chk_name}
                if isinstance(chk.get("held"), bool):
                    entry["held"] = chk["held"]
                if isinstance(chk.get("judged"), bool):
                    entry["judged"] = chk["judged"]
                raw_reason = (
                    chk.get("reason") or chk.get("detail") or chk.get("message")
                )
                if isinstance(raw_reason, str) and raw_reason.strip():
                    entry["reason"] = raw_reason.strip()
                normalized_checks.append(entry)
            elif isinstance(chk, str) and chk.strip():
                normalized_checks.append({"name": chk.strip()})

    raw_vp = visual_map.get("viewport")
    viewport = {
        "width": _safe_int(
            raw_vp.get("width") if isinstance(raw_vp, Mapping) else None,
            DEFAULT_VIEWPORT["width"],
            min_value=MIN_VIEWPORT_W,
            max_value=MAX_VIEWPORT_W,
        ),
        "height": _safe_int(
            raw_vp.get("height") if isinstance(raw_vp, Mapping) else None,
            DEFAULT_VIEWPORT["height"],
            min_value=MIN_VIEWPORT_H,
            max_value=MAX_VIEWPORT_H,
        ),
    }

    raw_rlds = visual_map.get("rlds_trajectory")
    rlds_trajectory: dict[str, Any] | None = None
    if isinstance(raw_rlds, Mapping):
        rlds_key = raw_rlds.get("object_key")
        rlds_url = _resolve_media_url(
            str(raw_rlds.get("url") or ""),
            rlds_key if isinstance(rlds_key, str) else None,
        )
        rlds_entry: dict[str, Any] = {
            "schema_version": str(raw_rlds.get("schema_version") or "alk.rlds-verl.v1"),
            "format": str(raw_rlds.get("format") or "jsonl"),
        }
        if raw_rlds.get("step_count") is not None and not isinstance(
            raw_rlds.get("step_count"), bool
        ):
            rlds_entry["step_count"] = _safe_int(
                raw_rlds.get("step_count"), 0, min_value=0
            )
        if raw_rlds.get("unique_frames") is not None and not isinstance(
            raw_rlds.get("unique_frames"), bool
        ):
            rlds_entry["unique_frames"] = _safe_int(
                raw_rlds.get("unique_frames"), 0, min_value=0
            )
        if rlds_url:
            rlds_entry["url"] = rlds_url
        rlds_trajectory = rlds_entry

    from simulate.services.hosted_harness_ingestion import (
        extract_bot_challenge_step,
        extract_surface_measurement_status,
        sanitize_remote_browser_metadata,
    )

    raw_remote = visual_map.get("remote_browser")
    if raw_remote is None and isinstance(timeline, Mapping):
        raw_remote = timeline.get("remote_browser")
    remote_browser = sanitize_remote_browser_metadata(raw_remote)
    measurement_status = getattr(
        call_execution, "surface_measurement_status", None
    ) or extract_surface_measurement_status(meta)
    bot_challenge_step = extract_bot_challenge_step(meta)

    evidence: dict[str, Any] = {
        "surface": str(surface or "browser"),
        "works_by": str(
            visual_map.get("works_by") or ("screen" if surface == "desktop" else "page")
        ),
        "task": str(task_text).strip() or None,
        "persona": persona_out,
        "expected_checks": normalized_checks,
        "viewport": viewport,
        "video_url": video_url or None,
        "steps": steps,
        "step_count": len(steps),
        "screenshots": screenshots,
        "cua_guards": _normalize_cua_guards(cua_guards),
        "rlds_trajectory": rlds_trajectory,
        "site_changes": list(site_changes) if isinstance(site_changes, list) else [],
        "allowed_sites": list(allowed_sites or []),
        "action_counts": action_counts,
        "document_layers": document_layers,
        "final_render_url": final_render_url or None,
        "document_grade": document_grade,
        "geo_replay": geo_replay,
        "proof_trace": proof_trace,
        "aesthetic_verdict": aesthetic_verdict,
        "corpus_episode": corpus_episode,
    }
    if remote_browser is not None:
        evidence["remote_browser"] = remote_browser
    if measurement_status is not None:
        evidence["surface_measurement_status"] = measurement_status
    if bot_challenge_step is not None:
        evidence["bot_challenge_step"] = bot_challenge_step
    return evidence
