"""Read-only selectors for run-plan conversations, readiness lines, and preflight blockers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from simulate.constants.live_view import ReadinessLineStatus
from simulate.constants.run_plan import (
    RUN_PLAN_BLOCKER_CODE_ALIASES,
    RUN_PLAN_BLOCKER_ORDER,
    RUN_PLAN_BLOCKER_SPECS,
    RUN_PLAN_CANCEL_PREFIX,
    RUN_PLAN_DETAIL_MAX_LENGTH,
    RunPlanBlockerCode,
)
from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessSuiteMember,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.selectors.runs import validation_jobs
from simulate.services.harness_environment_evidence import _secret_safe
from simulate.services.harness_readiness.catalogue import (
    CATALOGUE,
    Pairing,
    Reading,
    RowView,
)
from simulate.services.harness_readiness.evidence import (
    cancel_connection,
    connection,
    pair_bundle,
    provider_label,
)
from simulate.services.harness_readiness.findings import preflight_findings
from simulate.services.harness_readiness.report import readiness_report
from simulate.services.harness_readiness.rules import consequence
from simulate.services.harness_readiness.selection import selection_report
from simulate.services.harness_tool_reach import (
    _version_documents,
    _version_scenarios,
)
from simulate.services.hosted_harness import HostedHarnessError, ResolvedPins
from simulate.services.scenario_faults import scenario_key as extract_scenario_key

_BLOCKER_TOKEN_PATTERN = re.compile(
    r"(?<![a-z0-9_])("
    + "|".join(
        re.escape(alias)
        for alias in sorted(RUN_PLAN_BLOCKER_CODE_ALIASES, key=len, reverse=True)
    )
    + r")(?![a-z0-9_])"
)
_INLINE_ASSIGNMENT_PATTERN = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;)}\]\"']+)"
)


def _sanitize_run_plan_text(value: object) -> str:
    """Redact inline KEY=value assignments, credentials, and URL secrets from run-plan copy."""
    if not isinstance(value, str):
        return ""
    stripped = _INLINE_ASSIGNMENT_PATTERN.sub(r"\1", value)
    safe = _secret_safe(stripped)
    return str(safe).strip()[:RUN_PLAN_DETAIL_MAX_LENGTH]


class RunPlanReadinessLine(TypedDict):
    check: str
    status: str
    detail: str


class RunPlanBlocker(TypedDict):
    code: str
    field: str | None
    message: str
    fix: str | None


class RunPlanAdditions(TypedDict):
    conversations: int
    readiness_lines: list[RunPlanReadinessLine]
    blockers: list[RunPlanBlocker]


def _normalize_blocker_code(value: object) -> RunPlanBlockerCode | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    return RUN_PLAN_BLOCKER_CODE_ALIASES.get(normalized)


def _extract_codes_from_text(value: object) -> list[RunPlanBlockerCode]:
    if not isinstance(value, str) or not value.strip():
        return []
    found: list[RunPlanBlockerCode] = []
    for match in _BLOCKER_TOKEN_PATTERN.findall(value.lower()):
        code = RUN_PLAN_BLOCKER_CODE_ALIASES.get(match)
        if code is not None and code not in found:
            found.append(code)
    return found


def _extract_missing_variable_names(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    names: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and "=" not in cleaned and cleaned not in names:
            names.append(cleaned)
    return names


def _record_code(
    collected: dict[RunPlanBlockerCode, list[str]],
    code: RunPlanBlockerCode,
    missing_variables: Sequence[str] = (),
) -> None:
    existing = collected.setdefault(code, [])
    if code == RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING:
        for variable_name in missing_variables:
            if variable_name not in existing:
                existing.append(variable_name)


def _scan_payload_mapping(
    source: Mapping[str, Any],
    collected: dict[RunPlanBlockerCode, list[str]],
) -> None:
    missing_variables = _extract_missing_variable_names(source.get("missing"))
    for key in ("error", "code", "cause"):
        direct = _normalize_blocker_code(source.get(key))
        if direct is not None:
            _record_code(collected, direct, missing_variables)
    for key in ("message", "detail", "excerpt", "error"):
        for code in _extract_codes_from_text(source.get(key)):
            _record_code(collected, code, missing_variables)


def _scan_preflight_report(
    report: Mapping[str, Any],
    collected: dict[RunPlanBlockerCode, list[str]],
) -> None:
    _scan_payload_mapping(report, collected)

    checks = report.get("checks")
    if isinstance(checks, Sequence) and not isinstance(checks, (str, bytes)):
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            if str(check.get("status") or "").strip().lower() != "failed":
                continue
            check_missing = _extract_missing_variable_names(check.get("missing"))
            if str(check.get("id") or "").strip().lower() == "continuity":
                _record_code(
                    collected, RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
                )
            for key in ("code", "id"):
                direct = _normalize_blocker_code(check.get(key))
                if direct is not None:
                    _record_code(collected, direct, check_missing)
            for key in ("detail", "message", "reason"):
                for code in _extract_codes_from_text(check.get(key)):
                    _record_code(collected, code, check_missing)

    findings = report.get("findings")
    if isinstance(findings, Sequence) and not isinstance(findings, (str, bytes)):
        _scan_findings(findings, collected)

    packaging = report.get("packaging")
    if isinstance(packaging, Mapping):
        candidates = packaging.get("candidates")
        if isinstance(candidates, Sequence) and not isinstance(
            candidates, (str, bytes)
        ):
            for candidate in candidates:
                if not isinstance(candidate, Mapping):
                    continue
                candidate_findings = candidate.get("findings")
                if isinstance(candidate_findings, Sequence) and not isinstance(
                    candidate_findings, (str, bytes)
                ):
                    _scan_findings(candidate_findings, collected)


def _scan_findings(
    findings: Sequence[Any],
    collected: dict[RunPlanBlockerCode, list[str]],
) -> None:
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("blocking") is False:
            continue
        _scan_payload_mapping(finding, collected)


def extract_run_plan_blockers(
    *,
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime | None = None,
    bundle: HarnessAssembledBundle | None = None,
    readiness_rows: Sequence[Mapping[str, Any]] = (),
) -> list[RunPlanBlocker]:
    """Map ALK preflight, bundle validation, and continuity failures into structured blockers."""
    collected: dict[RunPlanBlockerCode, list[str]] = {}

    if runtime is not None and isinstance(runtime.preflight_report, Mapping):
        _scan_preflight_report(runtime.preflight_report, collected)

    if bundle is not None and isinstance(bundle.error, Mapping):
        _scan_payload_mapping(bundle.error, collected)
        last_attempt = bundle.error.get("last_attempt")
        if isinstance(last_attempt, Mapping):
            _scan_payload_mapping(last_attempt, collected)

    env_failure = getattr(environment, "failure", None)
    if isinstance(env_failure, Mapping):
        _scan_payload_mapping(env_failure, collected)

    for row in readiness_rows:
        row_id = str(row.get("id") or "")
        row_status = str(row.get("status") or "")
        if row_id == "continuity" and row_status == ReadinessLineStatus.BLOCKED.value:
            _record_code(collected, RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING)
        if row_status == ReadinessLineStatus.BLOCKED.value:
            direct = _normalize_blocker_code(row.get("reason_code"))
            if direct is not None:
                _record_code(collected, direct)
            for code in _extract_codes_from_text(row.get("reason")):
                _record_code(collected, code)

    blockers: list[RunPlanBlocker] = []
    for code in RUN_PLAN_BLOCKER_ORDER:
        if code not in collected:
            continue
        spec = RUN_PLAN_BLOCKER_SPECS[code]
        missing_variables = sorted(collected[code])
        if (
            code == RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING
            and missing_variables
        ):
            message = (
                "Required runtime configuration is missing: "
                + ", ".join(missing_variables)
                + "."
            )[:RUN_PLAN_DETAIL_MAX_LENGTH]
        else:
            message = spec.message[:RUN_PLAN_DETAIL_MAX_LENGTH]
        blockers.append(
            {
                "code": code.value,
                "field": spec.field.value if spec.field is not None else None,
                "message": _sanitize_run_plan_text(message),
                "fix": _sanitize_run_plan_text(spec.fix)
                if spec.fix is not None
                else None,
            }
        )
    return blockers


def build_readiness_lines(
    rows: Sequence[Mapping[str, Any]],
    *,
    blockers: Sequence[RunPlanBlocker] = (),
) -> list[RunPlanReadinessLine]:
    """Project readiness catalogue rows into run-plan readiness lines."""
    blocker_by_check: dict[str, RunPlanBlocker] = {}
    for blocker in blockers:
        code = _normalize_blocker_code(blocker["code"])
        if code is None:
            continue
        check_id = RUN_PLAN_BLOCKER_SPECS[code].readiness_check
        blocker_by_check.setdefault(check_id, blocker)

    lines: list[RunPlanReadinessLine] = []
    for row in rows:
        if row.get("area") is None:
            continue
        check_id = str(row["id"])
        status = ReadinessLineStatus(str(row["status"]))
        if check_id == "cancel":
            summary = _sanitize_run_plan_text(
                str(row.get("consequence") or row.get("reason") or "")
            )
            detail = (
                _sanitize_run_plan_text(
                    f"{RUN_PLAN_CANCEL_PREFIX}: {status.value} — {summary}"
                )
                if summary
                else f"{RUN_PLAN_CANCEL_PREFIX}: {status.value}."
            )
        else:
            matching_blocker = blocker_by_check.get(check_id)
            if matching_blocker is not None:
                status = ReadinessLineStatus.BLOCKED
                detail = _sanitize_run_plan_text(matching_blocker["message"])
            else:
                detail = _sanitize_run_plan_text(
                    str(
                        row.get("reason")
                        or row.get("consequence")
                        or row.get("label")
                        or ""
                    )
                )
        lines.append(
            {
                "check": check_id,
                "status": status.value,
                "detail": detail,
            }
        )
    return lines


def _unversioned_cancel_reading(
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime | None,
) -> Reading:
    from django.db.models import F

    from simulate.services.harness_cancel import is_unchecked

    if not isinstance(environment, HostedHarnessJob):
        return Reading(  # type: ignore[unreachable]
            "not_run", "stop_not_observed", "No run of this agent stopped yet"
        )

    filters: dict[str, Any] = {
        "job__cancel_requested_at__isnull": False,
        "job__environment_id__isnull": False,
        "attempt_number": F("job__current_attempt_number"),
        "provider_ref__isnull": False,
    }
    env_agent_version_id = getattr(environment, "agent_version_id", None)
    if env_agent_version_id is not None:
        filters["job__agent_version_id"] = env_agent_version_id
    else:
        filters["job__environment_id"] = environment.id

    attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            ~validation_jobs("job__"), **filters
        )
        .exclude(provider_ref="")
        .exclude(provider_ref__startswith="pending:")
        .select_related("job")
        .order_by("-job__cancel_requested_at")
        .first()
    )
    if attempt is None or attempt.job.cancel_requested_at is None:
        return Reading(
            "not_run", "stop_not_observed", "No run of this agent stopped yet"
        )
    confirmed_by = attempt.job.cancel_confirmed_by
    if confirmed_by == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED:
        return Reading(
            "limited",
            "cleanup_failed",
            "The last Stop could not confirm that our test sandbox was removed",
        )
    if attempt.cleanup_verified_at is None:
        return Reading(
            "limited",
            "stop_unconfirmed",
            "The last Stop was asked for; our cleanup is not confirmed yet",
        )
    if connection(runtime) != "sandbox":
        if confirmed_by == HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED:
            return Reading("passed")
        if confirmed_by == HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_OPEN:
            return Reading(
                "limited",
                confirmed_by,
                "The last Stop ended our side; the provider did not confirm every call ended",
            )
        if is_unchecked(confirmed_by):
            return Reading(
                "not_run",
                "provider_unchecked",
                "The last Stop could not be checked with the provider",
            )
        return Reading(
            "limited",
            "stop_unconfirmed",
            "The last Stop ended our side; the agent's own side did not confirm it",
        )
    return Reading("passed")


def _reading_to_status(reading: Reading) -> ReadinessLineStatus:
    if reading.finding == "failed":
        return ReadinessLineStatus.BLOCKED
    if reading.finding == "not_applicable":
        return ReadinessLineStatus.UNAVAILABLE
    if reading.finding == "limited":
        return ReadinessLineStatus.PARTIAL
    if reading.finding == "passed":
        return ReadinessLineStatus.SUPPORTED
    return ReadinessLineStatus.UNTESTED


def _unversioned_readiness_rows(
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime | None,
) -> list[RowView]:
    preflight = preflight_findings(runtime)
    cancel_reading = _unversioned_cancel_reading(environment, runtime)
    where = cancel_connection(runtime)
    provider = provider_label(runtime)

    rows: list[RowView] = []
    for capability in CATALOGUE:
        if capability.area is None:
            continue
        reason: str | None
        if capability.id == "start" and preflight is not None:
            row_status = ReadinessLineStatus.BLOCKED
            reason_code = preflight.reason_code
            reason = _sanitize_run_plan_text(preflight.reason)
            finding = preflight.finding
        elif capability.id == "cancel":
            row_status = _reading_to_status(cancel_reading)
            reason_code = cancel_reading.reason_code
            reason = (
                _sanitize_run_plan_text(cancel_reading.reason)
                if cancel_reading.reason is not None
                else None
            )
            finding = cancel_reading.finding
        else:
            row_status = ReadinessLineStatus.UNTESTED
            reason_code = "not_run"
            reason = "Not checked yet"
            finding = "not_run"

        row: RowView = {
            "id": capability.id,
            "label": capability.label,
            "area": capability.area,
            "status": row_status.value,  # type: ignore[typeddict-item]
            "measured": capability.measured,
            "finding": finding,
            "reason_code": reason_code,
            "reason": reason,
            "targets": [],
            "blocked_by": None,
            "stale_because": None,
            "was": None,
            "evidence": [],
            "checked_at": None,
            "fix": None,
            "fix_group": None,
            "consequence": "",
        }
        row["consequence"] = consequence(row, where=where, provider=provider)
        rows.append(row)
    return rows


def _unversioned_runnable_count(
    environment: HostedHarnessJob,
    *,
    verdict: Mapping[str, Any],
    scenario_keys: list[str] | None,
    hidden: tuple[str, ...],
) -> int:
    if not isinstance(environment, HostedHarnessJob):
        if scenario_keys is not None:  # type: ignore[unreachable]
            return len(
                [key for key in dict.fromkeys(scenario_keys) if key not in hidden]
            )
        registrations = getattr(environment, "scenario_registrations", None)
        if registrations is not None and hasattr(registrations, "exclude"):
            return int(registrations.exclude(hidden_at__isnull=False).count())
        return 0
    archived_keys = set(
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, archived_at__isnull=False
        ).values_list("scenario_key", flat=True)
    )
    if scenario_keys is not None:
        selected = [key for key in dict.fromkeys(scenario_keys) if key not in hidden]
    else:
        version_keys = [
            extract_scenario_key(item)
            for item in _version_scenarios(
                environment, _version_documents(environment, None)
            )
        ]
        raw_keys = version_keys or list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, archived_at__isnull=True
            )
            .order_by("created_at", "id")
            .values_list("scenario_key", flat=True)
        )
        selected = [key for key in dict.fromkeys(raw_keys) if key not in hidden]
    blocked_by_tools = {
        scenario["key"]
        for tool in verdict["blocked_tools"]
        for scenario in tool["scenarios"]
    }
    return sum(
        1
        for key in selected
        if key not in archived_keys and key not in blocked_by_tools
    )


def latest_environment_blocker_candidate(
    environment: HostedHarnessJob,
    default_version: AgentVersion | None,
    *,
    statuses: frozenset[str],
) -> HarnessAgentVersionRuntime | None:
    """Return the newest applicable environment-specific AGENT_PAYLOAD candidate for ``default_version``."""
    if default_version is None:
        return None
    from simulate.services.harness_agent_versions import _turned_down
    from simulate.services.harness_versioning.read import _activation_outcome

    environment_id = str(environment.id)
    default_requested_at_map = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=default_version.id
        )
        .values_list("agent_payload__requested_at", flat=True)
        .first()
    )
    default_requested_at = str(
        (default_requested_at_map or {}).get(environment_id) or ""
    )
    candidates = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=default_version.agent_definition_id,
            trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
            agent_payload__requested_by_environments__contains=[environment_id],
            preflight_status__in=statuses,
        )
        .exclude(agent_version_id=default_version.id)
        .select_related("agent_version__agent_definition")
        .defer("credential_blob")
    )
    applicable: list[HarnessAgentVersionRuntime] = []
    for candidate in candidates:
        if _turned_down(environment, candidate.agent_version, candidate) is not None:
            continue
        payload = candidate.agent_payload or {}
        candidate_requested_at = str(
            (payload.get("requested_at") or {}).get(environment_id) or ""
        )
        if (
            default_requested_at
            and candidate_requested_at == default_requested_at
            and (default_version.version_number or 0)
            > (candidate.agent_version.version_number or 0)
        ):
            continue
        if (
            candidate.preflight_status
            == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            and _activation_outcome(candidate.preflight_report, environment_id)
            not in (None, "environment_busy", "failed", "validating")
        ):
            continue
        applicable.append(candidate)
    if not applicable:
        return None
    return max(
        applicable,
        key=lambda row: (
            str(
                ((row.agent_payload or {}).get("requested_at") or {}).get(
                    environment_id
                )
                or ""
            ),
            row.agent_version.version_number or 0,
            row.created_at,
        ),
    )


def build_run_plan_additions(
    environment: HostedHarnessJob,
    pins: ResolvedPins | None,
    *,
    verdict: Mapping[str, Any],
    scenario_keys: list[str] | None,
    hidden: tuple[str, ...] = (),
    trials: int = 1,
) -> RunPlanAdditions:
    """Compute conversations, readiness_lines, and blockers for GET .../run-plan/ without writes."""
    effective_trials = max(1, int(trials))

    if pins is not None:
        failed_candidate = (
            latest_environment_blocker_candidate(
                environment,
                pins.agent_version,
                statuses=frozenset(
                    {HarnessAgentVersionRuntime.PreflightStatus.FAILED.value}
                ),
            )
            if (
                pins.agent_version is not None
                and pins.agent_version.id
                == getattr(environment, "agent_version_id", None)
            )
            else None
        )
        if failed_candidate is not None:
            candidate_pairing = Pairing(
                environment=environment,
                agent_version=failed_candidate.agent_version,
                environment_version=pins.environment_version,
                suite_version=pins.suite_version,
                runtime=failed_candidate,
            )
            candidate_bundle = pair_bundle(candidate_pairing)
            candidate_rows = readiness_report(
                candidate_pairing, bundle=candidate_bundle
            )["rows"]
            candidate_blockers = extract_run_plan_blockers(
                environment=environment,
                runtime=failed_candidate,
                bundle=candidate_bundle,
                readiness_rows=candidate_rows,
            )
            return {
                "conversations": 0,
                "readiness_lines": build_readiness_lines(
                    candidate_rows, blockers=candidate_blockers
                ),
                "blockers": candidate_blockers,
            }

        pairing = Pairing(
            environment=environment,
            agent_version=pins.agent_version,
            environment_version=pins.environment_version,
            suite_version=pins.suite_version,
            runtime=pins.runtime,
        )
        bundle = pair_bundle(pairing)
        if scenario_keys is not None:
            effective_keys: list[str] | None = [
                key for key in dict.fromkeys(scenario_keys) if key not in hidden
            ]
        elif hidden:
            suite_keys = list(
                HarnessSuiteMember.no_workspace_objects.filter(
                    suite_version=pins.suite_version
                )
                .order_by("number", "scenario_key")
                .values_list("scenario_key", flat=True)
            )
            effective_keys = [
                key for key in dict.fromkeys(suite_keys) if key not in hidden
            ]
        else:
            effective_keys = None

        selection: Mapping[str, Any] | None = None
        rows: Sequence[Mapping[str, Any]]
        if effective_keys is not None and not effective_keys:
            rows = readiness_report(pairing, bundle=bundle)["rows"]
        else:
            try:
                selected_report = selection_report(
                    pairing, keys=effective_keys, trials=effective_trials
                )
                rows = selected_report["rows"]
                selection = selected_report["selection"]
            except HostedHarnessError as exc:
                if exc.status_code != 400:
                    raise
                rows = readiness_report(pairing, bundle=bundle)["rows"]

        blockers = extract_run_plan_blockers(
            environment=environment,
            runtime=pins.runtime,
            bundle=bundle,
            readiness_rows=rows,
        )
        readiness_lines = build_readiness_lines(rows, blockers=blockers)
        if blockers or not verdict["runnable"] or selection is None:
            runnable_scenarios = 0
        elif selection.get("next") == "run_unvalidated":
            runnable_scenarios = int(selection["requested"])
        else:
            runnable_scenarios = int(selection["running"])
        return {
            "conversations": runnable_scenarios * effective_trials,
            "readiness_lines": readiness_lines,
            "blockers": blockers,
        }

    env_agent_version_id = getattr(environment, "agent_version_id", None)
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=env_agent_version_id
        )
        .defer("credential_blob")
        .first()
        if env_agent_version_id is not None
        else None
    )
    fallback_rows = _unversioned_readiness_rows(environment, runtime)
    blockers = extract_run_plan_blockers(
        environment=environment,
        runtime=runtime,
        bundle=None,
        readiness_rows=fallback_rows,
    )
    readiness_lines = build_readiness_lines(fallback_rows, blockers=blockers)
    if blockers or not verdict["runnable"]:
        runnable_scenarios = 0
    else:
        runnable_scenarios = _unversioned_runnable_count(
            environment,
            verdict=verdict,
            scenario_keys=scenario_keys,
            hidden=hidden,
        )
    return {
        "conversations": runnable_scenarios * effective_trials,
        "readiness_lines": readiness_lines,
        "blockers": blockers,
    }


__all__ = [
    "RunPlanAdditions",
    "RunPlanBlocker",
    "RunPlanReadinessLine",
    "build_readiness_lines",
    "build_run_plan_additions",
    "extract_run_plan_blockers",
    "latest_environment_blocker_candidate",
]
