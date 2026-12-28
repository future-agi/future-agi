"""Suite case expansion, admission readiness checks, and placeholder summary."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from simulate.certification.manifest.loader import CertificationManifestError


def expand_enabled_cases(
    normalized_suite: Mapping[str, Any],
    *,
    tier: str = "full",
    lanes: list[str] | None = None,
    case_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Produce normalized case specs for enabled entries matching tier & selection."""
    lane_filter = set(lanes) if lanes else None
    key_filter = set(case_keys) if case_keys else None
    specs: list[dict[str, Any]] = []
    for case in normalized_suite["cases"]:
        if not case["enabled"] or tier not in case["tiers"]:
            continue
        if lane_filter is not None and case["lane"] not in lane_filter:
            continue
        if key_filter is not None and case["case_key"] not in key_filter:
            continue
        spec: dict[str, Any] = {
            "case_key": case["case_key"],
            "lane": case["lane"],
            "name": case["name"],
            "runner": case["runner"],
            "verify": case["verify"],
            "expect": case["expect"],
            "authorization": case["authorization"],
            "scenario_count": case["scenario_count"],
        }
        for optional in (
            "source",
            "agent",
            "flow",
            "seed",
            "max_duration_seconds",
            "simulate",
            "known_issue",
            "notes",
        ):
            if optional in case:
                spec[optional] = case[optional]
        specs.append(spec)
    return specs


def _parse_timestamp(value: str, where: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CertificationManifestError(
            "authorization_unverified", f"{where}: invalid timestamp {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def require_admission_ready(
    normalized_suite: Mapping[str, Any], *, now: datetime | None = None
) -> None:
    """Production admission gate: selected tier must expose enabled, authorized cases."""
    cases = [c for c in normalized_suite["cases"] if c["enabled"]]
    if not cases:
        pending: dict[str, list[str]] = {}
        for c in normalized_suite["cases"]:
            for p in c.get("pending", []):
                pending.setdefault(p, []).append(c["case_key"])
        reasons = "; ".join(
            f"{reason}: {len(keys)} case(s)" for reason, keys in sorted(pending.items())
        )
        raise CertificationManifestError(
            "suite_not_admission_ready",
            f"suite {normalized_suite['suite_key']!r} has no enabled cases for "
            f"the selected tier; pending reasons — {reasons or 'none'}",
        )
    now = (now or datetime.now(UTC)).astimezone(UTC)
    for case in cases:
        authorization = case["authorization"]
        _parse_timestamp(
            authorization["approved_at"],
            f"case {case['case_key']}.authorization.approved_at",
        )
        if authorization.get("target_ownership") == "external":
            expires_at = _parse_timestamp(
                authorization["expires_at"],
                f"case {case['case_key']}.authorization.expires_at",
            )
            if expires_at <= now:
                raise CertificationManifestError(
                    "authorization_expired",
                    f"case {case['case_key']}: production-call approval expired at "
                    f"{expires_at.isoformat()}",
                )


def expiring_authorizations(
    normalized_suite: Mapping[str, Any],
    *,
    now: datetime | None = None,
    within: timedelta = timedelta(days=60),
) -> list[str]:
    """Return sorted enabled external case keys whose approval expires within ``within``."""
    cases = normalized_suite.get("cases") or []
    current = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current + within
    expiring: list[str] = []
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("enabled"):
            continue
        authorization = case.get("authorization") or {}
        if authorization.get("target_ownership") != "external":
            continue
        raw_expires = authorization.get("expires_at")
        if not isinstance(raw_expires, str) or not raw_expires:
            continue
        expires_at = _parse_timestamp(
            raw_expires,
            f"case {case.get('case_key', '<unknown>')}.authorization.expires_at",
        )
        if expires_at <= cutoff:
            expiring.append(str(case["case_key"]))
    return sorted(expiring)


def pending_summary(normalized_suite: Mapping[str, Any]) -> dict[str, Any]:
    """Machine-readable placeholder & quarantine report for APIs and campaigns."""
    enabled: list[str] = []
    disabled: dict[str, list[str]] = {}
    quarantined: dict[str, str] = {}
    for c in normalized_suite["cases"]:
        if c["enabled"]:
            enabled.append(c["case_key"])
            if c.get("known_issue"):
                quarantined[c["case_key"]] = c["known_issue"]["url"]
        else:
            disabled[c["case_key"]] = list(c.get("pending", []))
    return {"enabled": enabled, "disabled": disabled, "quarantined": quarantined}
