"""Platform service boundary for URL-to-Gym source validation, dispatch, and provenance sync."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import structlog
from publicsuffixlist import PublicSuffixList
from rest_framework import serializers

from simulate.constants.remote_browser import (
    _PUBLIC_HOST_RE,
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
from tfc.utils.ssrf_guard import SsrfBlocked, assert_url_host_public
from tfc.utils.ssrf_httpx import check_outbound_url, refuse_internal_name

logger = structlog.get_logger(__name__)

_PROVENANCE_CANDIDATE_PATHS = (
    URL_GYM_PROVENANCE_REL_PATH,
    URL_GYM_PROVENANCE_FILENAME,
)


@lru_cache(maxsize=1)
def _psl() -> PublicSuffixList:
    """Return the cached Public Suffix List including private suffixes (e.g. github.io, nip.io)."""
    return PublicSuffixList(only_icann=False)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _is_valid_public_hostname(host: str) -> bool:
    return (
        bool(host)
        and len(host) <= 253
        and not _is_ip_literal(host)
        and _PUBLIC_HOST_RE.fullmatch(host) is not None
    )


def _registrable_domain(host: str) -> str:
    """Return the PSL registrable domain (eTLD+1) for ``host``, or ``""`` for IP literals/invalid hosts."""
    normalized = host.strip().lower().rstrip(".")
    if (
        not normalized
        or _is_ip_literal(normalized)
        or not _is_valid_public_hostname(normalized)
    ):
        return ""
    return str(_psl().privatesuffix(normalized) or "")


def _shares_registrable_domain(host_a: str, host_b: str) -> bool:
    reg_a = _registrable_domain(host_a)
    reg_b = _registrable_domain(host_b)
    return bool(reg_a) and reg_a == reg_b


def _has_forbidden_url_chars(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) or (
        "\\" in value
    )


def _validate_https_public_url(url: Any) -> tuple[str | None, str | None]:
    """Validate an ``https://`` URL via syntax, no-userinfo, and SSRF checks.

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
        check_outbound_url(url)
        assert_url_host_public(url)
    except (SsrfBlocked, ValueError, TimeoutError) as exc:
        return None, str(exc) or "URL failed outbound safety validation"
    return host, None


def _validate_extra_origin(entry: Any) -> str | None:
    """Validate one ``extra_origins`` entry with full SSRF checks. Returns an error message or ``None``."""
    if not isinstance(entry, str) or not entry:
        return "extra_origins entries must be non-empty strings"
    if _has_forbidden_url_chars(entry):
        return "extra_origins entries must not contain whitespace or control characters"
    if "@" in entry:
        return (
            "extra_origins entries must not include username or password credentials"
        )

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
        refuse_internal_name(origin_host)
        check_outbound_url(check_url)
        assert_url_host_public(check_url)
    except (SsrfBlocked, ValueError, TimeoutError) as exc:
        return str(exc) or f"extra_origins entry {entry!r} failed safety validation"
    return None


def _has_matching_target_site_login_ref(
    alias: str,
    secret_refs: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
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

    _target_host, url_err = _validate_https_public_url(data.get("url"))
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
                origin_err = _validate_extra_origin(origin)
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


def authoring_egress(job: Any) -> frozenset[str]:
    """Return cloud browser provider API/WSS domains needed during website capture.

    Target site hosts are NEVER returned here: website capture runs through the
    remote cloud browser provider so the authoring sandbox only needs egress to
    the provider's API and WSS endpoints.
    """
    if not is_website_job(job):
        return frozenset()

    payload = _extract_job_payload(job)
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping) and not isinstance(job, Mapping):
        metadata = getattr(job, "metadata", None)

    if (
        isinstance(metadata, Mapping)
        and "remote_browser" in metadata
        and metadata.get("remote_browser") is not None
    ):
        return remote_browser_egress_domains(metadata)

    return URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS


def authoring_egress_domains(
    job: Any, *, gateway_host: str | None = None
) -> list[str]:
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


def _strip_origin_credentials(value: str) -> str:
    if "://" in value:
        return _secret_safe_url(value)
    return value.rsplit("@", 1)[-1].split("?", 1)[0].split("#", 1)[0]


def _sanitize_provenance_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a secret-safe copy of provenance data with query strings and userinfo stripped."""
    safe = _secret_safe(dict(data))
    if not isinstance(safe, dict):
        return {}
    raw_origins = safe.get("origins")
    if isinstance(raw_origins, list):
        safe["origins"] = [
            _strip_origin_credentials(item) if isinstance(item, str) else item
            for item in raw_origins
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


def _provenance_summary(
    *, track: str, target_host: str, origins_count: int
) -> str:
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
        return {
            "id": str(
                url_gym_provenance.get("id") or URL_GYM_PROVENANCE_STAGE_OUTPUT_ID
            ),
            "kind": "url_gym_provenance",
            "title": str(
                url_gym_provenance.get("title") or "URL-to-Gym provenance"
            ),
            "summary": str(url_gym_provenance.get("summary") or ""),
            "data": _sanitize_provenance_data(url_gym_provenance["data"]),
        }
    safe_data = _sanitize_provenance_data(url_gym_provenance)
    target_url = str(safe_data.get("target_url") or "")
    target_host = (urlsplit(target_url).hostname or "").lower().rstrip(".")
    summary = _provenance_summary(
        track=str(safe_data.get("track") or "unknown"),
        target_host=target_host,
        origins_count=_provenance_origins_count(safe_data),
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


def sync_provenance(job: Any, reader: Any) -> dict[str, Any] | None:
    """Read ``url-gym-provenance.json`` from authoring outputs and upsert ``HarnessUrlGymBuild``.

    Returns ``None`` immediately for non-website jobs (no reads, no DB writes).
    Malformed sandbox provenance logs a structured warning and returns ``None``
    rather than breaking job polling. ``target_url``, ``target_host``, and
    ``requested_mode`` are always sourced authoritatively from ``job.payload``.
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
        _secret_safe_url(auth_target_url_raw) if auth_target_url_raw else ""
    )
    target_host = (urlsplit(auth_target_url_raw).hostname or "").lower().rstrip(".")
    raw_requested_mode = website.get("mode") or UrlGymMode.AUTO
    requested_mode = (
        str(raw_requested_mode)
        if raw_requested_mode in UrlGymMode.values
        else UrlGymMode.AUTO
    )

    safe_provenance = _sanitize_provenance_data(validated)
    safe_provenance["target_url"] = target_url
    safe_provenance["requested_mode"] = requested_mode

    structural_score = _resolved_structural_score(validated)

    HarnessUrlGymBuild.objects.update_or_create(
        job=job,
        defaults={
            "target_url": target_url,
            "target_host": target_host,
            "requested_mode": requested_mode,
            "resolved_track": validated["track"],
            "track_reasons": list(safe_provenance.get("reasons") or []),
            "capture_epoch_ms": validated.get("capture_epoch_ms"),
            "miss_rate": validated.get("miss_rate"),
            "structural_score": structural_score,
            "provenance": safe_provenance,
        },
    )

    summary = _provenance_summary(
        track=str(validated["track"]),
        target_host=target_host,
        origins_count=_provenance_origins_count(safe_provenance),
    )
    return {
        "id": URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
        "kind": "url_gym_provenance",
        "title": "URL-to-Gym provenance",
        "summary": summary,
        "data": safe_provenance,
    }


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
    "build_website_authoring_message",
    "dispatch_metadata",
    "is_website_job",
    "sync_provenance",
    "sync_provenance_from_sandbox",
    "validate_website_auth_secret_ref",
    "validate_website_source",
]
