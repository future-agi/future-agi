"""Platform service boundary for URL-to-Gym source validation, dispatch, and provenance sync."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import structlog
from django.conf import settings
from django.db import DatabaseError
from rest_framework import serializers

from simulate.constants.remote_browser import (
    RemoteBrowserProvider,
    remote_browser_egress_domains,
)
from simulate.constants.url_gym import (
    MAX_URL_GYM_EXTRA_ORIGINS,
    MAX_URL_GYM_MAX_STATES,
    MAX_URL_GYM_OPENAPI_BYTES,
    MIN_URL_GYM_MAX_STATES,
    URL_GYM_DEFAULT_MAX_STATES,
    URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS,
    URL_GYM_MAX_URL_LENGTH,
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_REL_PATH,
    URL_GYM_PROVENANCE_SANDBOX_PATH,
    URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
    CaptureWritePolicy,
    UrlGymMode,
)
from simulate.models.url_gym import HarnessUrlGymBuild
from simulate.services.harness_environment_evidence import (
    _secret_safe,
    _secret_safe_url,
)
from simulate.services.hosted_harness_diagnostics import _redact
from tfc.utils.ssrf_guard import (
    IPClass,
    SsrfBlocked,
    assert_url_host_public,
    classify_ip,
)
from tfc.utils.ssrf_httpx import refuse_internal_name

logger = structlog.get_logger(__name__)

_PROVENANCE_CANDIDATE_PATHS = (
    URL_GYM_PROVENANCE_REL_PATH,
    URL_GYM_PROVENANCE_FILENAME,
)

_MAX_TRACK_REASON_LENGTH = 128
_URL_GYM_DNS_BUDGET_SECONDS = 5.0

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_SCHEME_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_PATH_KEY_VALUE_SECRET_RE = re.compile(
    r"(?i)^((?:access_|refresh_|id_|session_|auth_|reset_|csrf_|verify_|invite_)?token"
    r"|(?:api|access|secret|private|client|signing)?[_-]?key"
    r"|(?:client|api|app|webhook|signing)?[_-]?secret"
    r"|password|passwd|credential|sig|signature|code|jwt|nonce|ticket|otp|session|auth)"
    r"([:=])(.+)$"
)
_JWT_LIKE_SEGMENT_RE = re.compile(r"^eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)*$")
_LONG_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{24,}$")
_OPAQUE_TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9_~+/=-]+$")
_SENSITIVE_PATH_PREFIXES = frozenset(
    {
        "token",
        "tokens",
        "reset",
        "reset-password",
        "password-reset",
        "auth",
        "oauth",
        "callback",
        "session",
        "sessions",
        "verify",
        "confirm",
        "invite",
        "magic",
        "magic-link",
        "activate",
        "secret",
        "secrets",
        "apikey",
        "api-key",
        "sso",
        "ticket",
    }
)


def _has_forbidden_url_chars(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) or (
        "\\" in value
    )


def _check_public_url(url: str, host: str, *, deadline: float | None = None) -> None:
    """Validate host naming and public IP resolution once within a bounded deadline."""
    refuse_internal_name(host)
    literal = host.strip("[]")
    try:
        ip = ipaddress.ip_address(literal)
    except ValueError:
        ip = None
    if ip is not None:
        if classify_ip(ip) is not IPClass.PUBLIC:
            raise SsrfBlocked(
                f"URL host '{host}' resolves to a private/internal address."
            )
        return
    effective_deadline = (
        time.monotonic() + _URL_GYM_DNS_BUDGET_SECONDS if deadline is None else deadline
    )
    assert_url_host_public(url, deadline=effective_deadline)


def _validate_https_public_url(
    url: Any, *, deadline: float | None = None
) -> tuple[str | None, str | None]:
    """Validate an ``https://`` URL via syntax, no-userinfo, and bounded SSRF checks.

    Returns ``(normalized_host, error_message)``.
    """
    if not isinstance(url, str) or not url:
        return None, "URL must be a non-empty https:// URL"
    if len(url) > URL_GYM_MAX_URL_LENGTH:
        return None, f"URL must be at most {URL_GYM_MAX_URL_LENGTH} characters"
    if _has_forbidden_url_chars(url):
        return (
            None,
            "URL must not contain whitespace, control characters, or backslashes",
        )

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        return None, "URL must use https://"
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return None, "URL must not include username or password credentials"
    try:
        port = parsed.port
    except ValueError:
        return None, "URL has an invalid port"
    if port is not None and not (1 <= port <= 65535):
        return None, "URL port must be between 1 and 65535"

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None, "URL host is missing"

    try:
        _check_public_url(url, host, deadline=deadline)
    except (SsrfBlocked, ValueError, TimeoutError) as exc:
        return None, str(exc) or "URL failed outbound safety validation"
    return host, None


def _validate_extra_origin(entry: Any, *, deadline: float | None = None) -> str | None:
    """Validate one ``extra_origins`` entry with bounded SSRF checks. Returns an error message or ``None``."""
    if not isinstance(entry, str) or not entry:
        return "extra_origins entries must be non-empty strings"
    if _has_forbidden_url_chars(entry):
        return "extra_origins entries must not contain whitespace or control characters"
    if "@" in entry:
        return "extra_origins entries must not include username or password credentials"

    if "://" in entry:
        parsed = urlsplit(entry)
        if parsed.scheme.lower() != "https":
            return f"extra_origins entry {entry!r} must use https://"
        if parsed.username is not None or parsed.password is not None:
            return "extra_origins entries must not include username or password credentials"
        try:
            port = parsed.port
        except ValueError:
            return f"extra_origins entry {entry!r} has an invalid port"
        if port is not None and not (1 <= port <= 65535):
            return f"extra_origins entry {entry!r} has an invalid port"
        if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
            return f"extra_origins entry {entry!r} must be an origin or hostname without path or query"
        origin_host = (parsed.hostname or "").lower().rstrip(".")
        check_url = entry
    else:
        if any(sep in entry for sep in ("/", "?", "#")):
            return f"extra_origins entry {entry!r} must be an origin or hostname"
        parsed = urlsplit(f"https://{entry}")
        if parsed.username is not None or parsed.password is not None:
            return "extra_origins entries must not include username or password credentials"
        try:
            port = parsed.port
        except ValueError:
            return f"extra_origins entry {entry!r} has an invalid port"
        if port is not None and not (1 <= port <= 65535):
            return f"extra_origins entry {entry!r} has an invalid port"
        origin_host = (parsed.hostname or "").lower().rstrip(".")
        check_url = f"https://{entry}"

    if not origin_host:
        return f"extra_origins entry {entry!r} is missing a host"

    try:
        _check_public_url(check_url, origin_host, deadline=deadline)
    except (SsrfBlocked, ValueError, TimeoutError) as exc:
        return str(exc) or f"extra_origins entry {entry!r} failed safety validation"
    return None


def _has_matching_target_site_login_ref(
    alias: str,
    secret_refs: Sequence[Any] | Mapping[str, Any],
) -> bool:
    """Return True when ``secret_refs`` has an entry matching ``alias`` with purpose ``target_site_login``."""
    if isinstance(secret_refs, Mapping):
        ref = secret_refs.get(alias)
        return isinstance(ref, Mapping) and ref.get("purpose") == "target_site_login"
    for ref in secret_refs:
        if not isinstance(ref, Mapping):
            continue
        if ref.get("purpose") != "target_site_login":
            continue
        named = ref.get("alias") or ref.get("name") or ref.get("env_name")
        if named is not None:
            if named == alias:
                return True
        elif ref.get("key") == alias:
            return True
    return False


def validate_website_auth_secret_ref(
    data: Mapping[str, Any],
    *,
    secret_refs: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
) -> None:
    """Validate that ``auth_secret_alias``, if set, matches a ``target_site_login`` secret_ref."""
    raw_alias = data.get("auth_secret_alias")
    if raw_alias is None:
        return
    if not isinstance(raw_alias, str) or not raw_alias.strip():
        raise serializers.ValidationError(
            {"auth_secret_alias": "auth_secret_alias must be a non-empty string"}
        )
    alias = raw_alias.strip()
    if not _has_matching_target_site_login_ref(alias, secret_refs):
        raise serializers.ValidationError(
            {
                "auth_secret_alias": (
                    f"auth_secret_alias {alias!r} must reference a secret_ref "
                    "with purpose 'target_site_login'"
                )
            }
        )


def validate_website_source(
    data: Mapping[str, Any],
    *,
    secret_refs: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
    validate_secret_refs: bool = True,
) -> None:
    """Validate a ``website`` job source (SSRF, attestation, secret refs, sandbox_tenant rules)."""
    if not isinstance(data, Mapping):
        raise serializers.ValidationError(
            {"website": "website source must be an object"}
        )

    errors: dict[str, str] = {}
    dns_deadline = time.monotonic() + _URL_GYM_DNS_BUDGET_SECONDS

    _target_host, url_err = _validate_https_public_url(
        data.get("url"), deadline=dns_deadline
    )
    if url_err is not None:
        errors["url"] = url_err

    if data.get("authorization_attested") is not True:
        errors["authorization_attested"] = (
            "authorization_attested must be true to confirm authorization to capture this site"
        )

    mode = data.get("mode")
    if mode is not None and mode not in UrlGymMode.values:
        errors["mode"] = f"mode must be one of {', '.join(UrlGymMode.values)}"

    extra_origins = data.get("extra_origins")
    if extra_origins is not None:
        if isinstance(extra_origins, (str, bytes)) or not isinstance(
            extra_origins, Sequence
        ):
            errors["extra_origins"] = "extra_origins must be a list of origins"
        elif len(extra_origins) > MAX_URL_GYM_EXTRA_ORIGINS:
            errors["extra_origins"] = (
                f"extra_origins may contain at most {MAX_URL_GYM_EXTRA_ORIGINS} entries"
            )
        else:
            for origin in extra_origins:
                origin_err = _validate_extra_origin(origin, deadline=dns_deadline)
                if origin_err is not None:
                    errors["extra_origins"] = origin_err
                    break

    openapi_spec = data.get("openapi_spec")
    if openapi_spec is not None:
        if not isinstance(openapi_spec, str) or not openapi_spec.strip():
            errors["openapi_spec"] = "openapi_spec must be a non-empty string"
        elif len(openapi_spec.encode("utf-8")) > MAX_URL_GYM_OPENAPI_BYTES:
            errors["openapi_spec"] = (
                f"openapi_spec exceeds the {MAX_URL_GYM_OPENAPI_BYTES}-byte (1 MiB) limit"
            )

    raw_max_states = data.get("max_states", URL_GYM_DEFAULT_MAX_STATES)
    if (
        isinstance(raw_max_states, bool)
        or not isinstance(raw_max_states, int)
        or not (MIN_URL_GYM_MAX_STATES <= raw_max_states <= MAX_URL_GYM_MAX_STATES)
    ):
        errors["max_states"] = (
            f"max_states must be an integer between {MIN_URL_GYM_MAX_STATES} "
            f"and {MAX_URL_GYM_MAX_STATES}"
        )

    policy = data.get("capture_write_policy") or CaptureWritePolicy.BLOCK
    if policy not in CaptureWritePolicy.values:
        errors["capture_write_policy"] = (
            f"capture_write_policy must be one of {', '.join(CaptureWritePolicy.values)}"
        )

    raw_test_tenant = data.get("target_is_test_tenant", False)
    if not isinstance(raw_test_tenant, bool):
        errors["target_is_test_tenant"] = "target_is_test_tenant must be a boolean"
        target_is_test_tenant = False
    else:
        target_is_test_tenant = raw_test_tenant

    raw_alias = data.get("auth_secret_alias")
    auth_alias: str | None = None
    if raw_alias is not None:
        if not isinstance(raw_alias, str) or not raw_alias.strip():
            errors["auth_secret_alias"] = "auth_secret_alias must be a non-empty string"
        else:
            auth_alias = raw_alias.strip()

    if policy == CaptureWritePolicy.SANDBOX_TENANT:
        if not auth_alias or not target_is_test_tenant:
            errors["capture_write_policy"] = (
                "sandbox_tenant capture_write_policy requires both auth_secret_alias "
                "and target_is_test_tenant=true"
            )

    if (
        validate_secret_refs
        and auth_alias is not None
        and "auth_secret_alias" not in errors
    ):
        if not _has_matching_target_site_login_ref(auth_alias, secret_refs):
            errors["auth_secret_alias"] = (
                f"auth_secret_alias {auth_alias!r} must reference a secret_ref "
                "with purpose 'target_site_login'"
            )

    if errors:
        raise serializers.ValidationError(errors)


def _extract_job_payload(job: Any) -> Mapping[str, Any]:
    """Return the job's payload mapping from either a model/object or raw dict."""
    if isinstance(job, Mapping):
        for key in ("payload", "request_payload"):
            nested = job.get(key)
            if isinstance(nested, Mapping):
                return nested
        return job
    for attr in ("payload", "request_payload"):
        nested = getattr(job, attr, None)
        if isinstance(nested, Mapping):
            return nested
    return {}


def _job_source_kind(job: Any) -> str | None:
    payload = _extract_job_payload(job)
    source = payload.get("source")
    if not isinstance(source, Mapping) and not isinstance(job, Mapping):
        source = getattr(job, "source", None)
    if isinstance(source, Mapping):
        kind = source.get("kind")
        if isinstance(kind, str) and kind:
            return kind
    if not isinstance(job, Mapping):
        kind = getattr(job, "source_kind", None)
        if isinstance(kind, str) and kind:
            return kind
    return None


def is_website_job(job: Any) -> bool:
    """Return True when ``job`` (model or payload mapping) has ``source.kind == 'website'``."""
    return _job_source_kind(job) == "website"


def _extract_website_source(job: Any) -> Mapping[str, Any] | None:
    """Return the validated ``website`` source dict when ``job`` is a website build, else ``None``."""
    if not is_website_job(job):
        return None
    payload = _extract_job_payload(job)
    source = payload.get("source")
    if not isinstance(source, Mapping) and not isinstance(job, Mapping):
        source = getattr(job, "source", None)

    if isinstance(source, Mapping):
        website = source.get("website")
        if isinstance(website, Mapping):
            return website
        if "url" in source:
            return source

    if not isinstance(job, Mapping):
        website = getattr(job, "website", None)
        if isinstance(website, Mapping):
            return website
    return None


def dispatch_metadata(job: Any) -> dict[str, Any]:
    """Return URL-to-Gym dispatch metadata to merge into the harness job payload."""
    website = _extract_website_source(job)
    if not website or not website.get("url"):
        return {}

    raw_max_states = website.get("max_states")
    max_states = (
        int(raw_max_states)
        if isinstance(raw_max_states, int) and not isinstance(raw_max_states, bool)
        else URL_GYM_DEFAULT_MAX_STATES
    )
    request_payload: dict[str, Any] = {
        "url": str(website["url"]),
        "mode": str(website.get("mode") or UrlGymMode.AUTO),
        "extra_origins": list(website.get("extra_origins") or []),
        "max_states": max_states,
        "capture_write_policy": str(
            website.get("capture_write_policy") or CaptureWritePolicy.BLOCK
        ),
        "auth_secret_alias": website.get("auth_secret_alias") or None,
        "target_is_test_tenant": bool(website.get("target_is_test_tenant", False)),
        "authorization_attested": bool(website.get("authorization_attested", False)),
    }
    openapi_spec = website.get("openapi_spec")
    if openapi_spec is not None:
        request_payload["openapi_spec"] = str(openapi_spec)
    return {"url_gym_request": request_payload}


def effective_metadata(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return surface-merged metadata for ``payload`` without mutating it."""
    if (
        isinstance(payload.get("surface_overrides"), Mapping)
        and payload["surface_overrides"]
    ):
        from simulate.services.browser_surface import effective_surface_metadata

        return effective_surface_metadata(payload)
    metadata = payload.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def default_platform_remote_browser() -> dict[str, str] | None:
    """Return the first configured platform cloud browser provider, or ``None``."""
    configured = getattr(settings, "ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV", {}) or {}
    for raw_provider, env_name in configured.items():
        provider = str(raw_provider or "").strip().lower()
        if provider not in RemoteBrowserProvider.values or not env_name:
            continue
        if str(os.getenv(str(env_name), "") or "").strip():
            return {
                "provider": provider,
                "credential_alias": f"{provider.upper()}_API_KEY",
            }
    return None


def with_website_remote_browser(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a non-mutating copy of ``payload`` with the default platform remote
    browser attached when ``payload`` is a website job without an explicit remote browser."""
    if not is_website_job(payload):
        return dict(payload)
    if effective_metadata(payload).get("remote_browser") is not None:
        return dict(payload)
    default_rb = default_platform_remote_browser()
    if default_rb is None:
        return dict(payload)
    raw_metadata = payload.get("metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
    metadata["remote_browser"] = default_rb
    return {**payload, "metadata": metadata}


def authoring_egress(job: Any) -> frozenset[str]:
    """Return cloud browser provider API/WSS domains needed during website capture.

    Target site hosts are NEVER returned here: website capture runs through the
    remote cloud browser provider so the authoring sandbox only needs egress to
    the provider's API and WSS endpoints.
    """
    if not is_website_job(job):
        return frozenset()

    payload = _extract_job_payload(job)
    metadata: Any = effective_metadata(payload)
    if not metadata and not isinstance(job, Mapping):
        metadata = getattr(job, "metadata", None)

    if (
        isinstance(metadata, Mapping)
        and "remote_browser" in metadata
        and metadata.get("remote_browser") is not None
    ):
        return remote_browser_egress_domains(metadata)

    return URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS


def authoring_egress_domains(job: Any, *, gateway_host: str | None = None) -> list[str]:
    """Return the provider-only authoring egress host list for a website job.

    Excludes code-host and package-index domains (GitHub/PyPI) as well as the
    target website host.
    """
    domains = sorted(authoring_egress(job))
    if gateway_host and gateway_host not in domains:
        domains.insert(0, gateway_host)
    return domains


def build_website_authoring_message(job: Any) -> str | None:
    """Return the initial authoring prompt for a website job, or ``None`` for other jobs."""
    website = _extract_website_source(job)
    if website is None:
        return None
    target_label = str(website.get("url") or "").strip() or "the target website"
    scenario_count = getattr(job, "scenario_count", None)
    if scenario_count is None and isinstance(job, Mapping):
        scenario_count = job.get("scenario_count")
    return (
        f"Capture and build a sealed URL-to-Gym environment for {target_label}, "
        f"with {scenario_count} scenarios."
    )


def _is_opaque_token_segment(decoded: str, *, after_sensitive_prefix: bool) -> bool:
    if not _OPAQUE_TOKEN_CHARS_RE.fullmatch(decoded):
        return False
    has_lower = any(ch.islower() for ch in decoded)
    has_upper = any(ch.isupper() for ch in decoded)
    has_digit = any(ch.isdigit() for ch in decoded)
    class_count = int(has_lower) + int(has_upper) + int(has_digit)
    if after_sensitive_prefix:
        if len(decoded) >= 12 and has_digit and (has_lower or has_upper):
            return True
        if len(decoded) >= 16 and has_lower and has_upper and "-" not in decoded:
            return True
    if len(decoded) >= 24 and "-" not in decoded and class_count >= 2:
        return True
    if (
        len(decoded) >= 32
        and has_digit
        and (has_lower or has_upper)
        and decoded.count("-") <= 1
    ):
        return True
    return False


def _sanitize_url_path_segment(segment: str, *, prev_segment: str = "") -> str:
    """Redact credential-like or token-like path segments while preserving normal slugs."""
    if not segment:
        return segment
    decoded = unquote(segment)
    kv_match = _PATH_KEY_VALUE_SECRET_RE.match(decoded)
    if kv_match is not None:
        return f"{kv_match.group(1)}{kv_match.group(2)}[REDACTED]"
    redacted_decoded = _redact(decoded, ())
    if redacted_decoded != decoded:
        return redacted_decoded
    if _JWT_LIKE_SEGMENT_RE.match(decoded) or _LONG_HEX_TOKEN_RE.match(decoded):
        return "[REDACTED]"
    if _is_opaque_token_segment(
        decoded,
        after_sensitive_prefix=prev_segment.lower() in _SENSITIVE_PATH_PREFIXES,
    ):
        return "[REDACTED]"
    return segment


def _sanitize_provenance_url(value: str) -> str:
    """Strip userinfo, query string, fragment, and sensitive path tokens from a URL."""
    stripped = _secret_safe_url(value)
    if stripped == "[redacted]":
        return stripped
    address = stripped.rstrip(".,;!?)")
    suffix = stripped[len(address) :]
    try:
        parsed = urlsplit(address)
    except ValueError:
        return "[redacted]"
    if not parsed.scheme or not parsed.netloc:
        return str(_secret_safe(stripped))
    raw_segments = parsed.path.split("/")
    safe_segments: list[str] = []
    prev = ""
    for seg in raw_segments:
        safe_seg = _sanitize_url_path_segment(seg, prev_segment=prev)
        safe_segments.append(safe_seg)
        if seg:
            prev = seg
    safe_path = "/".join(safe_segments)
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, netloc, safe_path, "", "")) + suffix


def _sanitize_provenance_text(text: str) -> str:
    """Redact credentials, embedded URLs, and path tokens from a provenance string."""
    if _SCHEME_URL_RE.match(text) and not any(ch.isspace() for ch in text):
        return _sanitize_provenance_url(text)
    with_safe_urls = _URL_IN_TEXT_RE.sub(
        lambda match: _sanitize_provenance_url(match.group()),
        text,
    )
    return str(_secret_safe(with_safe_urls))


def _sanitize_provenance_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _sanitize_provenance_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_provenance_value(item) for item in value]
    if isinstance(value, str):
        return _sanitize_provenance_text(value)
    return value


def _strip_origin_credentials(value: str) -> str:
    if "://" in value:
        return _sanitize_provenance_url(value)
    cleaned = value.rsplit("@", 1)[-1].split("?", 1)[0].split("#", 1)[0]
    return _sanitize_provenance_text(cleaned)


def _sanitize_provenance_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a secret-safe copy of provenance data with URLs, path tokens, and reasons sanitized."""
    safe = _secret_safe(dict(data))
    if not isinstance(safe, dict):
        return {}
    safe = _sanitize_provenance_value(safe)
    if not isinstance(safe, dict):
        return {}
    raw_origins = safe.get("origins")
    if isinstance(raw_origins, list):
        safe["origins"] = [
            _strip_origin_credentials(item) if isinstance(item, str) else item
            for item in raw_origins
        ]
    raw_reasons = safe.get("reasons")
    if isinstance(raw_reasons, list):
        safe["reasons"] = [
            str(item)[:_MAX_TRACK_REASON_LENGTH]
            for item in raw_reasons
            if item is not None
        ]
    return safe


def _provenance_origins_count(data: Mapping[str, Any]) -> int:
    origins_count = data.get("origins_count")
    if isinstance(origins_count, int) and not isinstance(origins_count, bool):
        return origins_count
    raw_origins = data.get("origins")
    if isinstance(raw_origins, (list, tuple)):
        return len(raw_origins)
    if isinstance(raw_origins, int) and not isinstance(raw_origins, bool):
        return raw_origins
    return 0


def _provenance_summary(*, track: str, target_host: str, origins_count: int) -> str:
    parts = [track]
    if target_host:
        parts.append(target_host)
    if origins_count:
        parts.append(f"{origins_count} origins")
    return " · ".join(parts)


def build_stage_output_block(
    url_gym_provenance: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Build a secret-safe ``url_gym_provenance`` stage-output snapshot, or ``None``."""
    if not isinstance(url_gym_provenance, Mapping):
        return None
    if url_gym_provenance.get("kind") == "url_gym_provenance" and isinstance(
        url_gym_provenance.get("data"), Mapping
    ):
        raw_title = str(url_gym_provenance.get("title") or "URL-to-Gym provenance")
        raw_summary = str(url_gym_provenance.get("summary") or "")
        return {
            "id": URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
            "kind": "url_gym_provenance",
            "title": _sanitize_provenance_text(raw_title),
            "summary": _sanitize_provenance_text(raw_summary),
            "data": _sanitize_provenance_data(url_gym_provenance["data"]),
        }
    safe_data = _sanitize_provenance_data(url_gym_provenance)
    target_url = str(safe_data.get("target_url") or "")
    target_host = (urlsplit(target_url).hostname or "").lower().rstrip(".")
    summary = _sanitize_provenance_text(
        _provenance_summary(
            track=str(safe_data.get("track") or "unknown"),
            target_host=target_host,
            origins_count=_provenance_origins_count(safe_data),
        )
    )
    return {
        "id": URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
        "kind": "url_gym_provenance",
        "title": "URL-to-Gym provenance",
        "summary": summary,
        "data": safe_data,
    }


def _read_provenance_document(reader: Any) -> dict[str, Any] | None:
    """Attempt to read ``url-gym-provenance.json`` from ``reader`` across canonical relative paths."""
    if reader is None:
        return None
    for path in _PROVENANCE_CANDIDATE_PATHS:
        raw: Any = None
        try:
            if callable(reader):
                raw = reader(path)
            elif hasattr(reader, "read_json") and callable(reader.read_json):
                raw = reader.read_json(path)
            elif hasattr(reader, "read_text") and callable(reader.read_text):
                raw = reader.read_text(path)
            else:
                raise TypeError(
                    "reader must be a callable or expose read_json() / read_text()"
                )
        except (FileNotFoundError, KeyError, OSError):
            continue

        if raw is None:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, Mapping):
            raise ValueError("url-gym-provenance.json must contain a JSON object")
        return dict(raw)
    return None


def _resolved_structural_score(validated: Mapping[str, Any]) -> float | None:
    score = validated.get("structural_score")
    if score is not None:
        return float(score)
    scores = validated.get("structural_scores")
    if isinstance(scores, Mapping) and scores:
        values = [float(v) for v in scores.values()]
        return sum(values) / len(values)
    return None


def _prepare_validated_provenance(
    job: Any, raw: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], str, str, str, dict[str, Any]] | None:
    """Validate ``raw`` provenance, anchor to ``job.payload``, and return sanitized artifacts."""
    from simulate.serializers.harness_job import UrlGymProvenanceSerializer

    serializer = UrlGymProvenanceSerializer(data=raw)
    if not serializer.is_valid():
        logger.warning(
            "url_gym_provenance_validation_failed",
            job_id=str(getattr(job, "id", "")),
            errors=serializer.errors,
        )
        return None

    validated: dict[str, Any] = dict(serializer.validated_data)

    # Trust boundary: target_url, target_host, and requested_mode ALWAYS come
    # authoritatively from the submitted job payload, never the untrusted sandbox file.
    website = _extract_website_source(job) or {}
    auth_target_url_raw = str(website.get("url") or "").strip()
    target_url = (
        _sanitize_provenance_url(auth_target_url_raw)[:URL_GYM_MAX_URL_LENGTH]
        if auth_target_url_raw
        else ""
    )
    target_host = (
        (urlsplit(auth_target_url_raw).hostname or "").lower().rstrip(".")[:255]
    )
    raw_requested_mode = website.get("mode") or UrlGymMode.AUTO
    requested_mode = (
        str(raw_requested_mode)
        if raw_requested_mode in UrlGymMode.values
        else UrlGymMode.AUTO
    )

    safe_provenance = _sanitize_provenance_data(validated)
    safe_provenance["target_url"] = target_url
    safe_provenance["requested_mode"] = requested_mode
    if "mode" in safe_provenance:
        safe_provenance["mode"] = requested_mode

    summary = _sanitize_provenance_text(
        _provenance_summary(
            track=str(validated["track"]),
            target_host=target_host,
            origins_count=_provenance_origins_count(safe_provenance),
        )
    )
    stage_output = {
        "id": URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
        "kind": "url_gym_provenance",
        "title": _sanitize_provenance_text("URL-to-Gym provenance"),
        "summary": summary,
        "data": safe_provenance,
    }
    return (
        validated,
        safe_provenance,
        target_url,
        target_host,
        requested_mode,
        stage_output,
    )


def build_stage_output_from_archive(
    job: Any, raw_provenance: Any
) -> dict[str, Any] | None:
    """Validate, anchor to ``job.payload``, and sanitize archive provenance for a website job.

    Returns ``None`` immediately for non-website jobs (including ``job=None``),
    missing provenance, or schema-invalid payloads. Never writes to the database.
    """
    if not is_website_job(job):
        return None
    if not isinstance(raw_provenance, Mapping):
        return None
    prepared = _prepare_validated_provenance(job, raw_provenance)
    if prepared is None:
        return None
    return prepared[5]


def sync_provenance(job: Any, reader: Any) -> dict[str, Any] | None:
    """Read ``url-gym-provenance.json`` from authoring outputs and upsert ``HarnessUrlGymBuild``.

    Returns ``None`` immediately for non-website jobs (no reads, no DB writes).
    Malformed sandbox provenance or DB write errors log a structured warning and
    return ``None`` rather than breaking job polling. ``target_url``,
    ``target_host``, and ``requested_mode`` are always sourced authoritatively
    from ``job.payload``.
    """
    if not is_website_job(job):
        return None

    try:
        raw = _read_provenance_document(reader)
    except (UnicodeDecodeError, ValueError) as exc:
        logger.warning(
            "url_gym_provenance_parse_failed",
            job_id=str(getattr(job, "id", "")),
            error=str(exc),
        )
        return None
    if raw is None:
        return None

    prepared = _prepare_validated_provenance(job, raw)
    if prepared is None:
        return None
    (
        validated,
        safe_provenance,
        target_url,
        target_host,
        requested_mode,
        stage_output,
    ) = prepared

    structural_score = _resolved_structural_score(validated)
    track_reasons = [
        str(reason)[:_MAX_TRACK_REASON_LENGTH]
        for reason in (safe_provenance.get("reasons") or [])
    ]

    try:
        HarnessUrlGymBuild.objects.update_or_create(
            job=job,
            defaults={
                "target_url": target_url,
                "target_host": target_host,
                "requested_mode": requested_mode,
                "resolved_track": validated["track"],
                "track_reasons": track_reasons,
                "capture_epoch_ms": validated.get("capture_epoch_ms"),
                "miss_rate": validated.get("miss_rate"),
                "structural_score": structural_score,
                "provenance": safe_provenance,
            },
        )
    except DatabaseError as exc:
        logger.warning(
            "url_gym_provenance_db_write_failed",
            job_id=str(getattr(job, "id", "")),
            error=str(exc),
        )
        return None

    return stage_output


def sync_provenance_from_sandbox(
    job: Any, read_json: Callable[[str], Any]
) -> dict[str, Any] | None:
    """Read canonical provenance once from a sandbox JSON reader and sync it.

    Non-website jobs return ``None`` immediately with zero sandbox downloads.
    Website jobs read only the single canonical ``generic-harness/url-gym-provenance.json``
    path.
    """
    if not is_website_job(job):
        return None
    doc = read_json(URL_GYM_PROVENANCE_SANDBOX_PATH)
    if doc is None:
        return None
    return sync_provenance(job, lambda _path: doc)


__all__ = [
    "authoring_egress",
    "authoring_egress_domains",
    "build_stage_output_block",
    "build_stage_output_from_archive",
    "build_website_authoring_message",
    "dispatch_metadata",
    "is_website_job",
    "sync_provenance",
    "sync_provenance_from_sandbox",
    "validate_website_auth_secret_ref",
    "validate_website_source",
]
