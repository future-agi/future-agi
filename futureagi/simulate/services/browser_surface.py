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
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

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

DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
MIN_VIEWPORT_W, MAX_VIEWPORT_W = 320, 3840
MIN_VIEWPORT_H, MAX_VIEWPORT_H = 240, 2160
MAX_ACTION_LIMIT = 500
MAX_PARALLEL_BROWSERS = 100
MAX_SIMULATED_PAGES = 500
MAX_RESET_SECONDS = 300.0


class SurfaceValidationError(ValueError):
    """Raised when browser/desktop surface metadata fails validation."""

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = dict(errors)
        super().__init__(", ".join(f"{k}: {v}" for k, v in self.errors.items()))


def _is_ip_literal(host: str) -> bool:
    stripped = host.strip("[]")
    try:
        ipaddress.ip_address(stripped)
        return True
    except ValueError:
        return False


def _is_internal_or_single_label(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h or "." not in h:
        return True
    if h in _LOOPBACK_HOSTS:
        return True
    if _is_ip_literal(h):
        return True
    return any(h.endswith(suffix) for suffix in _INTERNAL_SUFFIXES)


def _is_exact_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h or len(h) > 253:
        return False
    if _is_internal_or_single_label(h):
        return False
    return bool(_EXACT_HOST_RE.match(h))


def _is_site_pattern(pattern: str) -> bool:
    """Validate public hostname or ``*.sub.domain`` pattern (blocks IPs, internal suffixes, TLD wildcards)."""
    p = pattern.strip().lower().rstrip(".")
    if not p or len(p) > 253:
        return False
    if p.startswith("*."):
        base = p[2:]
        # Require at least two domain labels after "*." (e.g. *.stripe.com, NEVER *.com or *.io).
        if not base or base.count(".") < 1:
            return False
        return _is_exact_host(base)
    return _is_exact_host(p)


def _is_safe_media_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    if raw.startswith("/") and not raw.startswith("//"):
        return True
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


def validate_surface_metadata(metadata: Mapping[str, Any] | None) -> None:
    """Validate Browser/CUA surface keys in job or environment metadata.

    Enforces exact ALK security boundaries at the Platform API edge:
    - ``browser_host_overrides``: exact public hostname -> loopback host:port only (SSRF-proof)
    - ``browser_local_world`` / ``browser_read_only_writes``: strict booleans
    - ``browser_allowed_sites``: public domains or ``*.sub.domain`` (blocks IPs, internal suffixes, TLD wildcards)
    - ``browser_first_page``: http/https public URL (or declared simulated host), never metadata/private IP or file://
    - ``browser_viewport`` / ``desktop_environment``: bounded integer dimensions (rejects booleans)
    - ``surface_works_by``: ``"page"`` or ``"screen"``
    - ``simulated_sites``: validated host, name, seed, pages, and reset_seconds
    """
    if not isinstance(metadata, Mapping):
        return
    errors: dict[str, str] = {}

    for bool_key in ("browser_local_world", "browser_read_only_writes"):
        if bool_key in metadata and metadata[bool_key] is not None:
            if not isinstance(metadata[bool_key], bool):
                errors[bool_key] = "must be a boolean"

    if (
        "browser_allowed_sites" in metadata
        and metadata["browser_allowed_sites"] is not None
    ):
        sites = metadata["browser_allowed_sites"]
        if not isinstance(sites, list) or not all(isinstance(s, str) for s in sites):
            errors["browser_allowed_sites"] = "must be a list of domain patterns"
        else:
            for site in sites:
                cleaned = site.strip().lower()
                if not _is_site_pattern(cleaned):
                    errors["browser_allowed_sites"] = (
                        f"invalid or restricted site pattern {site!r} "
                        "(must be a public domain like app.example.com or *.example.com; "
                        "IP literals, internal hosts, and TLD wildcards are blocked)"
                    )
                    break

    simulated_hosts: set[str] = set()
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
                host = str(item.get("host") or "").strip().lower()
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

    if "browser_first_page" in metadata and metadata["browser_first_page"]:
        raw_url = metadata["browser_first_page"]
        if not isinstance(raw_url, str):
            errors["browser_first_page"] = "must be an http:// or https:// URL"
        else:
            parsed = urlsplit(raw_url.strip())
            hostname = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme.lower() not in ("http", "https") or not hostname:
                errors["browser_first_page"] = "must be a valid http:// or https:// URL"
            elif hostname not in simulated_hosts and not _is_exact_host(hostname):
                errors["browser_first_page"] = (
                    f"first page host {hostname!r} must be a public domain or a declared simulated website"
                )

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

    if errors:
        raise SurfaceValidationError(errors)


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
    return merged


def environment_needs_for_job(
    payload: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
) -> list[str]:
    """Derive E2B sandbox ``environment_needs`` (e.g. ``["desktop"]`` or ``["browser"]``) from job payload + contract."""
    meta = effective_surface_metadata(payload)
    raw_contract = meta.get("contract")
    contract_map: Mapping[str, Any] = (
        contract
        if isinstance(contract, Mapping)
        else (raw_contract if isinstance(raw_contract, Mapping) else {})
    )
    needs_raw = list(contract_map.get("environment_needs") or [])
    if not needs_raw and isinstance(contract_map.get("how_it_runs"), Mapping):
        needs_raw = list(contract_map["how_it_runs"].get("environment_needs") or [])
    contract_needs = {str(n).strip().lower() for n in needs_raw if str(n).strip()}

    works_by = str(meta.get("surface_works_by") or "").strip().lower()
    raw_desktop = meta.get("desktop_environment")
    desktop_enabled = bool(
        (raw_desktop is True)
        or (isinstance(raw_desktop, Mapping) and raw_desktop.get("enabled", True))
        or works_by == "screen"
        or (
            "desktop" in contract_needs
            and raw_desktop is not False
            and works_by != "page"
        )
    )
    if desktop_enabled:
        return ["desktop"]

    browser_enabled = bool(
        "browser" in contract_needs
        or works_by == "page"
        or meta.get("browser_allowed_sites")
        or meta.get("browser_local_world")
        or meta.get("browser_host_overrides")
        or meta.get("simulated_sites")
    )
    if browser_enabled:
        return ["browser"]
    return []


def surface_summary_from_metadata(
    metadata: Mapping[str, Any] | None,
    contract: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Project a UI-ready ``world.surface`` summary from job metadata + ALK contract."""
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    contract_map = dict(contract) if isinstance(contract, Mapping) else {}

    needs = list(contract_map.get("environment_needs") or [])
    if not needs and isinstance(contract_map.get("how_it_runs"), Mapping):
        needs = list(contract_map["how_it_runs"].get("environment_needs") or [])

    has_desktop = (
        "desktop" in needs
        or bool(meta.get("desktop_environment"))
        or meta.get("surface_works_by") == "screen"
    )
    has_browser = (
        "browser" in needs
        or has_desktop
        or bool(meta.get("browser_allowed_sites"))
        or bool(meta.get("browser_host_overrides"))
        or bool(meta.get("browser_local_world"))
        or bool(meta.get("browser_first_page"))
        or bool(meta.get("simulated_sites"))
        or meta.get("surface_works_by") == "page"
    )
    if not has_browser and not has_desktop:
        return None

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
            simulated_sites.append(
                {
                    "name": str(s.get("name") or host),
                    "host": host,
                    "seed": str(s.get("seed") or "Seed A"),
                    "pages": _safe_int(
                        s.get("pages"), 1, min_value=1, max_value=MAX_SIMULATED_PAGES
                    ),
                    "reset_seconds": _safe_float(s.get("reset_seconds"), 1.2),
                }
            )
    for host in overrides:
        h = str(host).strip().lower()
        if h and h not in seen_hosts:
            simulated_sites.append(
                {
                    "name": h.split(".")[0].replace("-", " ").title(),
                    "host": h,
                    "seed": "Seed A",
                    "pages": 1,
                    "reset_seconds": 1.2,
                }
            )

    allowed_sites = [
        str(s).strip().lower()
        for s in (meta.get("browser_allowed_sites") or [])
        if str(s).strip()
    ]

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

    return {
        "kind": "desktop" if has_desktop else "browser",
        "works_by": works_by,
        "viewport": viewport,
        "first_page": str(meta.get("browser_first_page") or ""),
        "local_world": bool(meta.get("browser_local_world", bool(simulated_sites))),
        "read_only_writes": bool(meta.get("browser_read_only_writes", False)),
        "allowed_sites": allowed_sites,
        "simulated_sites": simulated_sites,
        "action_limit": _safe_int(
            meta.get("action_limit"), 30, min_value=1, max_value=MAX_ACTION_LIMIT
        ),
        "max_parallel_browsers": _safe_int(
            meta.get("max_parallel_browsers"),
            25,
            min_value=1,
            max_value=MAX_PARALLEL_BROWSERS,
        ),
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


def _resolve_media_url(
    raw_url: str, object_key: str | None = None
) -> str:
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

    video_entry = visual_map.get("recording_video") or rec_map.get("recording_video")
    raw_video_url = ""
    video_object_key: str | None = None
    if isinstance(video_entry, Mapping):
        raw_video_url = str(
            video_entry.get("recording_url") or video_entry.get("url") or ""
        )
        raw_key = video_entry.get("object_key")
        if isinstance(raw_key, str) and raw_key.strip():
            video_object_key = raw_key.strip()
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
    surface = visual_map.get("surface")

    screenshots: list[dict[str, Any]] = []
    if isinstance(raw_screenshots, list):
        for shot in raw_screenshots:
            if not isinstance(shot, Mapping):
                continue
            shot_key = shot.get("object_key")
            raw_shot_url = str(shot.get("url") or "")
            resolved_shot_url = _resolve_media_url(
                raw_shot_url, shot_key if isinstance(shot_key, str) else None
            )
            if (raw_shot_url or shot_key) and not resolved_shot_url:
                continue
            shot_out = dict(shot)
            if resolved_shot_url:
                shot_out["url"] = resolved_shot_url
            screenshots.append(shot_out)

    if not any([video_url, timeline, screenshots, cua_guards, surface]):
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
    task_text = (
        visual_map.get("task")
        or (timeline.get("task") if isinstance(timeline, Mapping) else None)
        or getattr(scenario_obj, "prompt", None)
        or getattr(scenario_obj, "description", None)
        or ""
    )
    persona_text = (
        visual_map.get("persona")
        or (timeline.get("persona") if isinstance(timeline, Mapping) else None)
        or ""
    )
    expected_checks = visual_map.get("expected_checks") or (
        timeline.get("expected_checks") if isinstance(timeline, Mapping) else []
    )

    return {
        "surface": str(surface or "browser"),
        "works_by": str(
            visual_map.get("works_by") or ("screen" if surface == "desktop" else "page")
        ),
        "task": str(task_text).strip() or None,
        "persona": str(persona_text).strip() or None,
        "expected_checks": [str(c) for c in expected_checks if str(c).strip()]
        if isinstance(expected_checks, list)
        else [],
        "viewport": visual_map.get("viewport") or DEFAULT_VIEWPORT,
        "video_url": video_url or None,
        "steps": steps,
        "step_count": len(steps),
        "screenshots": screenshots,
        "cua_guards": dict(cua_guards) if isinstance(cua_guards, Mapping) else None,
        "site_changes": list(site_changes) if isinstance(site_changes, list) else [],
        "allowed_sites": list(allowed_sites or []),
        "action_counts": action_counts,
    }
