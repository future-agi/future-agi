"""Platform service boundary for URL-to-Gym source validation, dispatch, and provenance sync."""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from rest_framework import serializers

from simulate.constants.remote_browser import remote_browser_egress_domains
from simulate.constants.url_gym import (
    MAX_URL_GYM_EXTRA_ORIGINS,
    MAX_URL_GYM_MAX_STATES,
    MAX_URL_GYM_OPENAPI_BYTES,
    MIN_URL_GYM_MAX_STATES,
    URL_GYM_DEFAULT_MAX_STATES,
    URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS,
    URL_GYM_MAX_URL_LENGTH,
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
    CaptureWritePolicy,
    UrlGymMode,
    UrlGymTrack,
)
from simulate.models.url_gym import HarnessUrlGymBuild
from tfc.utils.ssrf_guard import SsrfBlocked, assert_url_host_public
from tfc.utils.ssrf_httpx import check_outbound_url, refuse_internal_name

_PUBLIC_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$",
    re.ASCII,
)

# Common two-label public suffixes so sibling-domain matching never treats a
# shared country-code SLD (e.g. ``co.uk``) as a single registrable domain.
_TWO_LABEL_PUBLIC_SUFFIXES = frozenset(
    {
        "ac.uk",
        "co.il",
        "co.in",
        "co.jp",
        "co.kr",
        "co.nz",
        "co.uk",
        "co.za",
        "com.ar",
        "com.au",
        "com.br",
        "com.cn",
        "com.hk",
        "com.mx",
        "com.pl",
        "com.sg",
        "com.tr",
        "com.tw",
        "gov.uk",
        "ne.jp",
        "net.au",
        "net.in",
        "or.jp",
        "org.au",
        "org.in",
        "org.uk",
    }
)

_PROVENANCE_CANDIDATE_PATHS = (
    f"generic-harness/{URL_GYM_PROVENANCE_FILENAME}",
    URL_GYM_PROVENANCE_FILENAME,
    f"/work/authoring/generic-harness/{URL_GYM_PROVENANCE_FILENAME}",
    f"/work/authoring/{URL_GYM_PROVENANCE_FILENAME}",
)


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


def _registrable_domain(host: str) -> str | None:
    """Return the eTLD+1 registrable domain for a public hostname, or ``None``."""
    normalized = host.strip().lower().rstrip(".")
    if not _is_valid_public_hostname(normalized):
        return None
    labels = normalized.split(".")
    if len(labels) < 2:
        return None
    last_two = ".".join(labels[-2:])
    if last_two in _TWO_LABEL_PUBLIC_SUFFIXES:
        if len(labels) < 3:
            return None
        return ".".join(labels[-3:])
    return last_two


def _shares_registrable_domain(host_a: str, host_b: str) -> bool:
    reg_a = _registrable_domain(host_a)
    reg_b = _registrable_domain(host_b)
    return reg_a is not None and reg_a == reg_b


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
        return None, "URL must not contain whitespace, control characters, or backslashes"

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


def _validate_extra_origin(entry: Any, *, target_host: str | None) -> str | None:
    """Validate one ``extra_origins`` entry. Returns an error message or ``None``."""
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
        refuse_internal_name(origin_host)
    except SsrfBlocked as exc:
        return str(exc)

    if (
        target_host
        and _is_valid_public_hostname(origin_host)
        and _shares_registrable_domain(origin_host, target_host)
    ):
        return None

    try:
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
        raise serializers.ValidationError({"website": "website source must be an object"})

    errors: dict[str, str] = {}

    target_host, url_err = _validate_https_public_url(data.get("url"))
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
                origin_err = _validate_extra_origin(origin, target_host=target_host)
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

    if validate_secret_refs and auth_alias is not None and "auth_secret_alias" not in errors:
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


def _extract_website_source(job: Any) -> Mapping[str, Any] | None:
    """Return the validated ``website`` source dict when ``job`` is a website build, else ``None``."""
    payload = _extract_job_payload(job)
    source = payload.get("source")
    if not isinstance(source, Mapping) and not isinstance(job, Mapping):
        source = getattr(job, "source", None)

    source_kind = None
    if isinstance(source, Mapping):
        source_kind = source.get("kind")
    if not source_kind and not isinstance(job, Mapping):
        source_kind = getattr(job, "source_kind", None)

    if source_kind != "website":
        return None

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
    if _extract_website_source(job) is None:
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


class _FiniteFloatField(serializers.FloatField):
    """FloatField that rejects ``NaN`` and infinite values."""

    def to_internal_value(self, data: Any) -> float:
        value = super().to_internal_value(data)
        if not math.isfinite(value):
            raise serializers.ValidationError("Value must be a finite number.")
        return value


class UrlGymProvenanceSerializer(serializers.Serializer):
    """Typed schema validator for ``url-gym-provenance.json`` written by ALK authoring."""

    schema_version = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    track = serializers.ChoiceField(choices=UrlGymTrack.choices)
    reasons = serializers.ListField(
        child=serializers.CharField(max_length=128),
        required=False,
        default=list,
    )
    target_url = serializers.URLField(max_length=URL_GYM_MAX_URL_LENGTH)
    requested_mode = serializers.ChoiceField(
        choices=UrlGymMode.choices, required=False, allow_null=True
    )
    mode = serializers.ChoiceField(
        choices=UrlGymMode.choices, required=False, allow_null=True
    )
    capture_epoch_ms = serializers.IntegerField(
        min_value=0, required=False, allow_null=True
    )
    origins = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        default=list,
    )
    origins_count = serializers.IntegerField(
        min_value=0, required=False, allow_null=True
    )
    states = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    exchanges = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    miss_rate = _FiniteFloatField(
        min_value=0.0, max_value=1.0, required=False, allow_null=True
    )
    critic_iterations = serializers.IntegerField(
        min_value=0, required=False, allow_null=True
    )
    structural_score = _FiniteFloatField(
        min_value=0.0, max_value=1.0, required=False, allow_null=True
    )
    structural_scores = serializers.DictField(
        child=_FiniteFloatField(min_value=0.0, max_value=1.0),
        required=False,
        default=dict,
    )
    archive_digest = serializers.CharField(
        max_length=128, required=False, allow_blank=True, allow_null=True
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise serializers.ValidationError("provenance payload must be a JSON object")
        normalized = dict(data)
        raw_origins = normalized.get("origins")
        if isinstance(raw_origins, int) and not isinstance(raw_origins, bool):
            normalized.setdefault("origins_count", raw_origins)
            normalized["origins"] = []
        elif isinstance(raw_origins, list):
            coerced_origins: list[Any] = []
            for item in raw_origins:
                if isinstance(item, Mapping) and isinstance(item.get("host"), str):
                    coerced_origins.append(item["host"])
                else:
                    coerced_origins.append(item)
            normalized["origins"] = coerced_origins
        return super().to_internal_value(normalized)


def _read_provenance_document(reader: Any) -> dict[str, Any] | None:
    """Attempt to read ``url-gym-provenance.json`` from ``reader`` across known paths."""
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
            raise serializers.ValidationError(
                {"provenance": "url-gym-provenance.json must contain a JSON object"}
            )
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
    """Read ``url-gym-provenance.json`` from authoring outputs and upsert ``HarnessUrlGymBuild``."""
    raw = _read_provenance_document(reader)
    if raw is None:
        return None

    serializer = UrlGymProvenanceSerializer(data=raw)
    serializer.is_valid(raise_exception=True)
    validated: dict[str, Any] = dict(serializer.validated_data)

    target_url = str(validated["target_url"])
    target_host = (urlsplit(target_url).hostname or "").lower().rstrip(".")

    website = _extract_website_source(job) or {}
    requested_mode = (
        validated.get("requested_mode")
        or validated.get("mode")
        or website.get("mode")
        or UrlGymMode.AUTO
    )
    if requested_mode not in UrlGymMode.values:
        requested_mode = UrlGymMode.AUTO

    structural_score = _resolved_structural_score(validated)

    HarnessUrlGymBuild.objects.update_or_create(
        job=job,
        defaults={
            "target_url": target_url,
            "target_host": target_host,
            "requested_mode": requested_mode,
            "resolved_track": validated["track"],
            "track_reasons": list(validated.get("reasons") or []),
            "capture_epoch_ms": validated.get("capture_epoch_ms"),
            "miss_rate": validated.get("miss_rate"),
            "structural_score": structural_score,
            "provenance": validated,
        },
    )

    origins_count = validated.get("origins_count")
    if origins_count is None:
        origins_count = len(validated.get("origins") or [])
    summary_parts = [str(validated["track"])]
    if target_host:
        summary_parts.append(target_host)
    if origins_count:
        summary_parts.append(f"{origins_count} origins")

    return {
        "id": URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
        "kind": "url_gym_provenance",
        "title": "URL-to-Gym provenance",
        "summary": " · ".join(summary_parts),
        "data": validated,
    }


__all__ = [
    "UrlGymProvenanceSerializer",
    "authoring_egress",
    "dispatch_metadata",
    "sync_provenance",
    "validate_website_auth_secret_ref",
    "validate_website_source",
]
