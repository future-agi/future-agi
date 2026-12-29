from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q
from django.utils import timezone

from tfc.routers import force_primary
from tracer.constants.grouping_versions import GROUPING_GATE_VERSION
from tracer.models.observability_provider import ObservabilityProvider
from tracer.models.project import Project
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationAttribution,
    TraceInvestigationAttributionEvidence,
    TraceInvestigationDelivery,
    TraceInvestigationEvidenceReceipt,
    TraceInvestigationFinding,
    TraceInvestigationFindingEvidence,
    TraceInvestigationGatewayCall,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJob,
    TraceInvestigationJobState,
    TraceInvestigationReport,
    TraceInvestigationRequirementCheck,
    TraceInvestigationRequirementEvidence,
    TraceInvestigationSource,
    TraceInvestigationVerificationReceipt,
)
from tracer.models.trace_scan import TraceScanConfig
from tracer.queries.grouping import groupable_findings
from tracer.queries.trace_scanner import is_trace_sampled
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ReadStateProbe,
    TrajectoryReadState,
)
from tracer.services.grouping_features import enqueue_grouping_features
from tracer.services.trace_investigation_billing import charge_trace_investigation

logger = structlog.get_logger(__name__)

CONTRACT_VERSION = "omega-investigation/v1"
_DEFAULT_LIMITS = {
    # On the benchmark 5 of 190 investigations took 180-230 s. One that runs
    # out of time is retried from the start, which costs a full rerun.
    "deadline_seconds": 300,
    "max_model_calls": 12,
    "max_children": 2,
    "max_parallel_children": 2,
    "max_input_tokens_total": 60_000,
    "max_output_tokens_total": 8_000,
    "max_evidence_bytes": 64 * 1024 * 1024,
    "max_tool_result_bytes": 16 * 1024,
    # Reader pipeline (worker readers.mjs): calls for the one-call readers that run
    # beside the investigation loop, calls for the final check that grades every
    # finding, and the lowest check score a reported finding needs. 0 calls = off.
    "max_reader_calls": 0,
    "max_check_calls": 0,
    "min_check_score": 5,
}
# ERROR_FEED_READER_PIPELINE turns the reader pipeline on for every claim; a project's
# omega_limits can still set these keys itself. Five reader passes and one check,
# each allowed one retry; the loop keeps max_model_calls. The deadline adds the
# check (one call over the whole record) to the loop's 300 s.
_READER_PIPELINE_LIMITS = {
    "deadline_seconds": 420,
    "max_reader_calls": 10,
    "max_check_calls": 2,
}
_LIMIT_CEILINGS = {
    "deadline_seconds": 600,
    "max_model_calls": 50,
    "max_children": 8,
    "max_parallel_children": 4,
    "max_input_tokens_total": 250_000,
    "max_output_tokens_total": 50_000,
    "max_evidence_bytes": 128 * 1024 * 1024,
    "max_tool_result_bytes": 1024 * 1024,
    "max_reader_calls": 20,
    "max_check_calls": 4,
    "min_check_score": 5,
}


def _default_limits() -> dict:
    limits = dict(_DEFAULT_LIMITS)
    if settings.ERROR_FEED_READER_PIPELINE:
        limits.update(_READER_PIPELINE_LIMITS)
    limits["min_check_score"] = settings.ERROR_FEED_READER_MIN_CHECK_SCORE
    return limits


# Delay before each automatic retry. A trace job stops after one more unread
# attempt in a row than there are delays.
_RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))
# Failures another attempt can clear. Codes that repeat for the same evidence
# (schema, citation and budget failures) are left out, because every attempt that
# reached the model is billed. "unreported" is a worker that predates failure codes.
_RETRYABLE_FAILURES = frozenset(
    {
        "clickhouse_read_failed",
        "gateway_rate_limited",
        "gateway_request_aborted",
        "gateway_response_invalid",
        "gateway_transport_failed",
        "gateway_upstream_error",
        "investigation_cancelled",
        "investigation_deadline",
        "lease_expired",
        "structured_output_empty",
        "structured_output_unparseable",
        "unreported",
    }
)
# Spans of one trace start within this long of its root's end, on either side.
# The worker reads again without the window when the result shows a gap.
_EVIDENCE_WINDOW = timedelta(hours=24)
# A held project is logged at most this often.
_TRACE_CLAIM_HOLD_LOG_INTERVAL = timedelta(minutes=5)
_trace_claim_hold_logged: dict[str, datetime] = {}


class InvestigationControlError(Exception):
    code = "invalid_request"


class InvestigationNotFound(InvestigationControlError):
    code = "not_found"


class InvestigationConflict(InvestigationControlError):
    code = "conflict"


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    return value


def _digest(value: object) -> str:
    encoded = json.dumps(
        _json_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _json_number(value: int | float) -> str:
    """Render finite JSON numbers the way JSON.stringify does for our wire shape."""
    if isinstance(value, int):
        if abs(value) > 9_007_199_254_740_991:
            raise InvestigationConflict("report contains an unsafe JSON integer")
        return str(value)
    if value != value or value in {float("inf"), float("-inf")}:
        raise InvestigationConflict("report contains a non-finite JSON number")
    if value == 0:
        return "0"

    negative = value < 0
    representation = repr(abs(value)).lower()
    mantissa, separator, exponent_text = representation.partition("e")
    exponent = int(exponent_text) if separator else 0
    integer, dot, fraction = mantissa.partition(".")
    raw_digits = integer + (fraction if dot else "")
    decimal_position = len(integer) + exponent
    leading_zeroes = len(raw_digits) - len(raw_digits.lstrip("0"))
    digits = raw_digits.lstrip("0") or "0"
    decimal_position -= leading_zeroes
    digits = digits.rstrip("0") or "0"

    if 0 < decimal_position <= 21:
        if decimal_position >= len(digits):
            rendered = digits + ("0" * (decimal_position - len(digits)))
        else:
            rendered = f"{digits[:decimal_position]}.{digits[decimal_position:]}"
    elif -6 < decimal_position <= 0:
        rendered = f"0.{('0' * -decimal_position)}{digits}"
    else:
        rendered = digits[0]
        if len(digits) > 1:
            rendered += f".{digits[1:]}"
        rendered += f"e{'+' if decimal_position - 1 >= 0 else ''}{decimal_position - 1}"
    return f"-{rendered}" if negative else rendered


def _canonical_wire_json(value: object) -> str:
    """Stable JSON shared with the Node worker for report content identity."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return _json_number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, (datetime, date, uuid.UUID, Decimal)):
        return _canonical_wire_json(_json_value(value))
    if isinstance(value, (list, tuple)):
        return f"[{','.join(_canonical_wire_json(item) for item in value)}]"
    if isinstance(value, Mapping):
        entries = []
        for key in sorted(value, key=lambda item: str(item)):
            entries.append(
                f"{_canonical_wire_json(str(key))}:{_canonical_wire_json(value[key])}"
            )
        return f"{{{','.join(entries)}}}"
    raise InvestigationConflict("report contains a non-JSON value")


def canonical_wire_result_digest(result: Mapping[str, object]) -> str:
    """Hash the report wire object, excluding its self-referential digest field."""
    content = {key: value for key, value in result.items() if key != "result_digest"}
    encoded = _canonical_wire_json(content).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _workspace_matches(actual: object, expected: object) -> bool:
    return (str(actual) if actual is not None else None) == (
        str(expected) if expected is not None else None
    )


def _project_for_event(value: Mapping[str, object]) -> Project:
    try:
        return Project.no_workspace_objects.get(
            id=value["project_id"],
            organization_id=value["organization_id"],
            workspace_id=value["workspace_id"],
            trace_type="observe",
        )
    except Project.DoesNotExist as exc:
        raise InvestigationNotFound("project scope was not found") from exc


def _pending(job: TraceInvestigationJob) -> dict[str, object]:
    return {
        "organization_id": job.organization_id,
        "workspace_id": job.workspace_id,
        "project_id": job.project_id,
        "trace_id": job.trace_id,
        "job_id": job.id,
        "generation": job.generation,
        "state": job.state,
        "not_before": job.not_before,
    }


def record_trace_notifications(
    *, deliveries: list[Mapping[str, object]]
) -> dict[str, object]:
    """Deduplicate one bounded broker batch and advance trace generations."""
    accepted = 0
    duplicates = 0
    pending: dict[uuid.UUID, dict[str, object]] = {}
    not_before = timezone.now() + timedelta(
        seconds=settings.ERROR_FEED_OMEGA_DELAY_SECONDS
    )

    with transaction.atomic():
        for delivery in deliveries:
            value = delivery["value"]
            project = _project_for_event(value)
            # Serialize notifications for one project so two new event IDs cannot
            # race the same trace generation.
            Project.no_workspace_objects.select_for_update().get(id=project.id)
            payload_digest = _digest(value)
            # Event IDs survive broker/topic recreation; offsets do not. Keep
            # broker coordinates as provenance, never as application identity.
            receipts = list(
                TraceInvestigationDelivery.no_workspace_objects.filter(
                    organization_id=value["organization_id"],
                    event_id=value["event_id"],
                )[:1]
            )
            if receipts:
                if len(receipts) != 1 or receipts[0].payload_digest != payload_digest:
                    raise InvestigationConflict(
                        "notification identity was reused with a different payload"
                    )
                duplicates += 1
            else:
                TraceInvestigationDelivery.no_workspace_objects.create(
                    organization_id=value["organization_id"],
                    workspace_id=value["workspace_id"],
                    project=project,
                    topic=delivery["topic"],
                    partition=delivery["partition"],
                    offset=delivery["offset"],
                    event_id=value["event_id"],
                    payload_digest=payload_digest,
                )
                accepted += 1

            config = TraceScanConfig.no_workspace_objects.filter(
                project=project, enabled=True
            ).first()
            if config is None:
                continue
            for trace in value["traces"]:
                if not is_trace_sampled(str(trace["trace_id"]), config.sampling_rate):
                    continue
                job = (
                    TraceInvestigationJob.no_workspace_objects.select_for_update()
                    .filter(project=project, trace_id=trace["trace_id"])
                    .first()
                )
                if job is None:
                    if receipts:
                        # An event sampled out on first delivery stays a no-op
                        # on retry, even if the configured rate later increases.
                        continue
                    job = TraceInvestigationJob.no_workspace_objects.create(
                        organization_id=value["organization_id"],
                        workspace_id=value["workspace_id"],
                        project=project,
                        trace_id=trace["trace_id"],
                        root_span_id=trace["root_span_id"],
                        root_end_time=trace["root_end_time"],
                        not_before=not_before,
                    )
                elif not receipts:
                    job.generation += 1
                    job.root_span_id = trace["root_span_id"]
                    job.root_end_time = trace["root_end_time"]
                    job.not_before = not_before
                    if job.state != TraceInvestigationJobState.RUNNING:
                        job.state = TraceInvestigationJobState.WAITING
                    job.save(
                        update_fields=[
                            "generation",
                            "root_span_id",
                            "root_end_time",
                            "not_before",
                            "state",
                            "updated_at",
                        ]
                    )
                pending[job.id] = _pending(job)

    return {
        "accepted_events": accepted,
        "duplicate_events": duplicates,
        "pending": list(pending.values()),
    }


def validate_investigation_memory(memory: object) -> tuple[list[dict], str]:
    """Normalize a bounded project memory value and return its content digest."""
    if not isinstance(memory, list) or len(memory) > 20:
        raise InvestigationConflict(
            "project Omega memory is invalid or exceeds 20 entries"
        )
    normalized_memory = []
    total_text = 0
    ids = set()
    for entry in memory:
        if not isinstance(entry, dict):
            raise InvestigationConflict("project Omega memory entry is invalid")
        entry_id = entry.get("id")
        text = entry.get("text")
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or len(entry_id) > 128
            or entry_id in ids
            or not isinstance(text, str)
            or not text
            or len(text) > 4000
        ):
            raise InvestigationConflict("project Omega memory entry is invalid")
        ids.add(entry_id)
        total_text += len(text.encode())
        normalized = {"id": entry_id, "text": text}
        source_feedback_id = entry.get("source_feedback_id")
        if source_feedback_id is not None:
            normalized["source_feedback_id"] = str(source_feedback_id)
        normalized_memory.append(normalized)
    if total_text > 32 * 1024:
        raise InvestigationConflict("project Omega memory exceeds 32 KiB")

    return normalized_memory, _digest(normalized_memory)


def _pinned_context(config: TraceScanConfig) -> tuple[str, str, list, dict]:
    memory, memory_digest = validate_investigation_memory(config.omega_memory)
    snapshot_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"omega-memory:{config.project_id}:{config.updated_at.isoformat()}:{memory_digest}",
    )
    configured_limits = config.omega_limits
    if not isinstance(configured_limits, dict) or set(configured_limits) - set(
        _DEFAULT_LIMITS
    ):
        raise InvestigationConflict("project Omega limits are invalid")
    limits = {**_default_limits(), **configured_limits}
    for key, value in limits.items():
        minimum = {
            "max_children": 0,
            "max_parallel_children": 0,
            "max_model_calls": 2,
            "max_tool_result_bytes": 512,
            "max_reader_calls": 0,
            "max_check_calls": 0,
        }.get(key, 1)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < minimum
            or value > _LIMIT_CEILINGS[key]
        ):
            raise InvestigationConflict(f"project Omega limit {key} is invalid")
    if limits["max_children"] > 0 and limits["max_parallel_children"] == 0:
        raise InvestigationConflict(
            "max_parallel_children must be positive when children are enabled"
        )
    if limits["max_parallel_children"] > limits["max_children"]:
        raise InvestigationConflict("max_parallel_children cannot exceed max_children")
    # Reader claims reach the report only through the check.
    if limits["max_reader_calls"] > 0 and limits["max_check_calls"] == 0:
        raise InvestigationConflict("max_reader_calls needs max_check_calls")

    return (
        str(snapshot_id),
        memory_digest,
        memory,
        limits,
    )


def _expire_claims(now: datetime) -> None:
    attempts = TraceInvestigationAttempt.no_workspace_objects.db_manager("default")
    jobs = TraceInvestigationJob.no_workspace_objects.db_manager("default")
    with force_primary(), transaction.atomic(using="default"):
        expired = list(
            attempts.select_for_update(skip_locked=True)
            .filter(
                status=TraceInvestigationAttemptStatus.CLAIMED,
                lease_expires_at__lte=now,
            )
            .order_by("lease_expires_at")[:500]
        )
        for attempt in expired:
            attempt.status = TraceInvestigationAttemptStatus.EXPIRED
            attempt.completed_at = now
            attempt.save(
                using="default",
                update_fields=["status", "completed_at", "updated_at"],
            )
            job = jobs.select_for_update().get(id=attempt.job_id)
            _settle_job(
                job,
                attempt,
                now,
                ended_as=TraceInvestigationJobState.CANCELLED,
                failure="lease_expired",
            )


def _evidence_window(root_end_time: datetime) -> dict[str, datetime]:
    """Whole-hour bounds on span start time for the worker's ClickHouse read."""
    hour = root_end_time.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return {
        "start": hour - _EVIDENCE_WINDOW,
        "end": hour + _EVIDENCE_WINDOW + timedelta(hours=1),
    }


def _claim_payload(attempt: TraceInvestigationAttempt, token: str) -> dict[str, object]:
    job = attempt.job
    claim = {
        "organization_id": job.organization_id,
        "organization_name": job.organization.display_name or job.organization.name,
        "workspace_id": job.workspace_id,
        "project_id": job.project_id,
        "project_name": job.project.name,
        "job_id": job.id,
        "generation": attempt.generation,
        "attempt_id": attempt.id,
        "lease_token": token,
        "lease_expires_at": attempt.lease_expires_at,
        "read_cutoff": attempt.read_cutoff,
        "engine_version": attempt.engine_version,
        "memory": {
            "snapshot_id": attempt.memory_snapshot_id,
            "digest": attempt.memory_digest,
            "entries": attempt.memory,
        },
        "limits": attempt.limits,
        "verification_capabilities": [],
        "feature_enabled": True,
    }
    if job.workload_type == InvestigationWorkload.SIMULATION_TEST_EXECUTION:
        claim.update(
            {
                "workload_type": InvestigationWorkload.SIMULATION_TEST_EXECUTION,
                "test_execution_id": job.test_execution_id,
                "contract_version": "omega-simulation/v1",
            }
        )
    else:
        claim.update(
            {
                "trace_id": job.trace_id,
                "contract_version": CONTRACT_VERSION,
            }
        )
        if job.root_end_time is not None:
            claim["evidence_window"] = _evidence_window(job.root_end_time)
        # A project fed by a voice provider holds call logs. The worker asks the
        # backend for their compact evidence first; other traces of the project
        # get no rows there and are read from the span store as before.
        if (
            ObservabilityProvider.no_workspace_objects.using("default")
            .filter(project_id=job.project_id)
            .exists()
        ):
            claim["evidence_source"] = "conversation"
    return claim


def _log_trace_claim_hold(key: str, event: str, now: datetime, **fields: str) -> None:
    last = _trace_claim_hold_logged.get(key)
    if last is not None and now - last < _TRACE_CLAIM_HOLD_LOG_INTERVAL:
        return
    _trace_claim_hold_logged[key] = now
    logger.warning(event, **fields)


def _trace_claim_read_state(now: datetime) -> TrajectoryReadState | None:
    """The trajectory read state for one claim pass, or None when it cannot be
    resolved: every trace claim then waits for a later pass."""
    try:
        return trajectory_sql.trajectory_read_state()
    except Exception:  # noqa: BLE001 - any failure holds every trace claim
        _log_trace_claim_hold(
            "", "trace_investigation_claims_held_read_state_unavailable", now
        )
        return None


def _failure_recording_probe(failures: list[str]) -> ReadStateProbe:
    """The span store's scope probe, noting each failed run, so one claim pass
    stops probing ClickHouse after its first error."""
    base = trajectory_hydration._default_probe()

    def run(
        sql: str, params: dict[str, Any], names: tuple[str, ...]
    ) -> list[tuple[Any, ...]]:
        try:
            return base.run(sql, params, names)
        except Exception:
            failures.append(base.endpoint)
            raise

    return ReadStateProbe(base.endpoint, run)


def _trace_claims_held(
    project_id: uuid.UUID,
    state: TrajectoryReadState,
    now: datetime,
    probe: ReadStateProbe | None,
    failures: list[str],
) -> bool:
    """Whether this project's trace claims must wait.

    The investigation worker reads spans as stored, so on a compacted span it
    would see only the preview. NOT_READY holds nothing and probes nothing.
    Otherwise a project whose scope can hold compacted rows, or whose probe
    fails, is held; its jobs stay waiting. A failure is also recorded in
    ``failures`` so the caller stops probing for the rest of the pass.
    """
    if state is TrajectoryReadState.NOT_READY:
        return False
    try:
        held = trajectory_sql.scope_has_compacted_content(
            [project_id], state=state, probe=probe
        )
    except Exception:  # noqa: BLE001 - any failure holds the project
        failures.append("scope_helper")
        held = True
    if held:
        _log_trace_claim_hold(
            str(project_id),
            "trace_investigation_claims_held",
            now,
            project_id=str(project_id),
        )
    return held


def claim_due_investigations(
    *, worker_id: str, engine_version: str, limit: int
) -> dict[str, object]:
    """Claim due generations while transactionally enforcing project capacity."""
    with force_primary():
        return _claim_due_investigations(
            worker_id=worker_id,
            engine_version=engine_version,
            limit=limit,
        )


def _claim_due_investigations(
    *, worker_id: str, engine_version: str, limit: int
) -> dict[str, object]:
    now = timezone.now()
    _expire_claims(now)
    attempts = TraceInvestigationAttempt.no_workspace_objects.db_manager("default")
    jobs_manager = TraceInvestigationJob.no_workspace_objects.db_manager("default")
    scan_configs = TraceScanConfig.no_workspace_objects.db_manager("default")
    projects = Project.no_workspace_objects.db_manager("default")
    simulation_concurrency = getattr(
        settings,
        "ERROR_FEED_OMEGA_SIMULATION_CONCURRENCY",
        max(20, settings.ERROR_FEED_OMEGA_PROJECT_CONCURRENCY),
    )
    due_jobs = jobs_manager.filter(
        project_id=OuterRef("project_id"),
        state=TraceInvestigationJobState.WAITING,
        not_before__lte=now,
    )
    saturated_observe_projects = (
        attempts.filter(
            status=TraceInvestigationAttemptStatus.CLAIMED,
            lease_expires_at__gt=now,
        )
        .values("job__project_id")
        .annotate(active_count=Count("id"))
        .filter(active_count__gte=settings.ERROR_FEED_OMEGA_PROJECT_CONCURRENCY)
        .values("job__project_id")
    )
    observe_candidates_qs = (
        scan_configs.filter(
            enabled=True,
            sampling_rate__gt=0,
            scan_version=engine_version,
            project__trace_type="observe",
            project__deleted=False,
        )
        .filter(Exists(due_jobs))
        .exclude(project_id__in=saturated_observe_projects)
    )
    # Claim interactive simulation runs before background Observe backlogs so a
    # user waiting on Debug failures is not serialized behind Observe queues,
    # while still reserving one slot for Observe when limit > 1. The reserved
    # slot is not handed back if the trajectory read-state gate below then
    # holds every Observe candidate; while the store ships off nothing is held.
    has_due_observe = limit > 1 and observe_candidates_qs.exists()
    simulation_claim_limit = limit - 1 if has_due_observe else limit
    claims = []
    if simulation_concurrency > 0 and simulation_claim_limit > 0:
        saturated_simulation_projects = (
            attempts.filter(
                status=TraceInvestigationAttemptStatus.CLAIMED,
                lease_expires_at__gt=now,
                job__workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            )
            .values("job__project_id")
            .annotate(active_count=Count("id"))
            .filter(active_count__gte=simulation_concurrency)
            .values("job__project_id")
        )
        # Rotate across due simulation projects so one large execution near its
        # cap cannot fill the candidate window and starve another execution.
        simulation_project_ids = list(
            jobs_manager.filter(
                workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
                state=TraceInvestigationJobState.WAITING,
                not_before__lte=now,
                project__deleted=False,
            )
            .exclude(project_id__in=saturated_simulation_projects)
            .values("project_id")
            .annotate(
                earliest_due=Min("not_before"), earliest_created=Min("created_at")
            )
            .order_by("earliest_due", "earliest_created", "project_id")
            .values_list("project_id", flat=True)[
                : min(simulation_claim_limit * 2, 100)
            ]
        )
        for project_id in simulation_project_ids:
            if len(claims) >= simulation_claim_limit:
                break
            with transaction.atomic(using="default"):
                # Lock Project (no_key) before TraceInvestigationJob to match
                # record_trace_notifications / soft_delete_projects lock order
                # and serialize per-project capacity checks under READ COMMITTED.
                project = (
                    projects.select_for_update(skip_locked=True, no_key=True)
                    .filter(id=project_id, deleted=False)
                    .first()
                )
                if project is None:
                    continue
                active = attempts.filter(
                    job__project_id=project_id,
                    status=TraceInvestigationAttemptStatus.CLAIMED,
                    lease_expires_at__gt=now,
                ).count()
                available = min(
                    simulation_concurrency - active,
                    simulation_claim_limit - len(claims),
                )
                if available <= 0:
                    continue
                jobs = list(
                    jobs_manager.select_for_update(skip_locked=True)
                    .filter(
                        project_id=project_id,
                        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
                        state=TraceInvestigationJobState.WAITING,
                        not_before__lte=now,
                    )
                    .order_by("not_before", "created_at", "id")[:available]
                )
                for sim_job in jobs:
                    if sim_job.test_execution_id is None:
                        continue
                    token = secrets.token_urlsafe(32)
                    memory: list[dict] = []
                    memory_digest = _digest(memory)
                    attempt = attempts.create(
                        job=sim_job,
                        generation=sim_job.generation,
                        worker_id=worker_id,
                        engine_version=engine_version,
                        lease_token_digest=_token_digest(token),
                        lease_expires_at=now
                        + timedelta(seconds=settings.ERROR_FEED_OMEGA_LEASE_SECONDS),
                        read_cutoff=now,
                        memory_snapshot_id=str(
                            uuid.uuid5(
                                uuid.NAMESPACE_URL, f"simulation-memory:{sim_job.id}"
                            )
                        ),
                        memory_digest=memory_digest,
                        memory=memory,
                        limits=_default_limits(),
                    )
                    sim_job.state = TraceInvestigationJobState.RUNNING
                    sim_job.save(
                        using="default",
                        update_fields=["state", "updated_at"],
                    )
                    claims.append(_claim_payload(attempt, token))
    if len(claims) >= limit:
        return {"claims": claims}
    # Rotate projects, not traces: one large old backlog must not monopolize
    # every free slot. The expensive pending ledger is probed with EXISTS.
    remaining = limit - len(claims)
    candidates = list(
        observe_candidates_qs.order_by(
            F("omega_last_claimed_at").asc(nulls_first=True), "project_id"
        ).values_list("id", "project_id")[: min(remaining * 2, 100)]
    )
    # The worker reads a trace's spans as stored. While compacted content can
    # exist, a project that may hold it gets no trace claim (see
    # _trace_claims_held). No trace claim is made while the state is unknown.
    # Simulation claims, made above, are not affected.
    read_state = _trace_claim_read_state(now) if candidates else None
    # After the first scope-probe failure the rest of the pass is held without
    # probing again or moving any project in the rotation, so a ClickHouse
    # outage costs one probe per pass, not one per candidate.
    probe_failures: list[str] = []
    scope_probe: ReadStateProbe | None = None
    if read_state is not None and read_state is not TrajectoryReadState.NOT_READY:
        scope_probe = _failure_recording_probe(probe_failures)
    for config_id, candidate_project_id in candidates:
        if read_state is None or len(claims) >= limit:
            break
        # Probed before any row lock is taken: the probe reads ClickHouse.
        held = _trace_claims_held(
            candidate_project_id, read_state, now, scope_probe, probe_failures
        )
        if probe_failures:
            break
        with transaction.atomic(using="default"):
            # Lock Project (no_key) before TraceScanConfig / TraceInvestigationJob
            # to match soft_delete_projects lock order and skip deleted projects.
            live_project = (
                projects.select_for_update(skip_locked=True, no_key=True)
                .filter(id=candidate_project_id, deleted=False)
                .first()
            )
            if live_project is None:
                continue
            config = (
                scan_configs.select_for_update(skip_locked=True)
                .filter(id=config_id)
                .first()
            )
            if config is None:
                continue
            if held:
                # The jobs stay waiting. The project moves to the back of the
                # rotation so held projects cannot fill every candidate slot.
                config.omega_last_claimed_at = now
                config.save(update_fields=["omega_last_claimed_at"])
                continue
            project_id = config.project_id
            job = (
                jobs_manager.select_for_update(skip_locked=True)
                .filter(
                    project_id=project_id,
                    state=TraceInvestigationJobState.WAITING,
                    not_before__lte=now,
                )
                .order_by("not_before", "created_at", "id")
                .first()
            )
            if job is None:
                continue
            if (
                job.state != TraceInvestigationJobState.WAITING
                or job.not_before > now
                or not config.enabled
                or config.sampling_rate <= 0
                or config.scan_version != engine_version
            ):
                continue
            if not is_trace_sampled(str(job.trace_id), config.sampling_rate):
                # A rate reduction must not leave an excluded head-of-queue job
                # blocking eligible work. No inference or success result is made.
                job.state = TraceInvestigationJobState.CANCELLED
                job.save(using="default", update_fields=["state", "updated_at"])
                config.omega_last_claimed_at = now
                config.save(using="default", update_fields=["omega_last_claimed_at"])
                continue
            active = attempts.filter(
                job__project_id=project_id,
                status=TraceInvestigationAttemptStatus.CLAIMED,
                lease_expires_at__gt=now,
            ).count()
            if active >= settings.ERROR_FEED_OMEGA_PROJECT_CONCURRENCY:
                continue
            snapshot_id, memory_digest, memory, limits = _pinned_context(config)
            token = secrets.token_urlsafe(32)
            attempt = attempts.create(
                job=job,
                generation=job.generation,
                worker_id=worker_id,
                engine_version=engine_version,
                lease_token_digest=_token_digest(token),
                lease_expires_at=now
                + timedelta(seconds=settings.ERROR_FEED_OMEGA_LEASE_SECONDS),
                read_cutoff=now,
                memory_snapshot_id=snapshot_id,
                memory_digest=memory_digest,
                memory=memory,
                limits=limits,
            )
            job.state = TraceInvestigationJobState.RUNNING
            job.save(using="default", update_fields=["state", "updated_at"])
            config.omega_last_claimed_at = now
            config.save(using="default", update_fields=["omega_last_claimed_at"])
            claims.append(_claim_payload(attempt, token))
    return {"claims": claims}


def _locked_attempt(
    *,
    attempt_id: uuid.UUID,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    lease_token: str,
) -> tuple[TraceInvestigationAttempt, TraceInvestigationJob]:
    try:
        attempt = (
            TraceInvestigationAttempt.no_workspace_objects.select_for_update().get(
                id=attempt_id
            )
        )
        job = TraceInvestigationJob.no_workspace_objects.select_for_update().get(
            id=attempt.job_id
        )
    except (
        TraceInvestigationAttempt.DoesNotExist,
        TraceInvestigationJob.DoesNotExist,
    ) as exc:
        raise InvestigationNotFound("attempt scope was not found") from exc
    if (
        job.id != job_id
        or job.organization_id != organization_id
        or job.project_id != project_id
        or not _workspace_matches(job.workspace_id, workspace_id)
        or not secrets.compare_digest(
            attempt.lease_token_digest, _token_digest(lease_token)
        )
    ):
        raise InvestigationNotFound("attempt scope was not found")
    return attempt, job


def _superseded_job_state(job: TraceInvestigationJob, now) -> str:
    """Keep a newer live claim running; otherwise queue its generation."""
    newer_claimed = (
        TraceInvestigationAttempt.no_workspace_objects.using("default")
        .filter(
            job=job,
            generation=job.generation,
            status=TraceInvestigationAttemptStatus.CLAIMED,
            lease_expires_at__gt=now,
        )
        .exists()
    )
    return (
        TraceInvestigationJobState.RUNNING
        if newer_claimed
        else TraceInvestigationJobState.WAITING
    )


def _retry_delay(job: TraceInvestigationJob) -> timedelta | None:
    """Delay before a trace job's next automatic attempt; None when none is left.

    Only attempts since the job's last accepted completed report count, so a
    trace that was read before keeps its retries when a later attempt fails.
    """
    if job.workload_type != InvestigationWorkload.TRACE:
        return None
    manager = TraceInvestigationAttempt.no_workspace_objects.using("default")
    attempts = manager.filter(job=job)
    last_read = attempts.filter(
        status=TraceInvestigationAttemptStatus.COMPLETED,
        report__execution_status="completed",
    ).aggregate(generation=Max("generation"))["generation"]
    unread = attempts.filter(generation__gt=last_read or 0).count()
    return _RETRY_DELAYS[unread - 1] if 0 < unread <= len(_RETRY_DELAYS) else None


def _settle_job(
    job: TraceInvestigationJob,
    attempt: TraceInvestigationAttempt,
    now: datetime,
    *,
    ended_as: str,
    failure: str | None = None,
) -> None:
    """Move a running job on once ``attempt`` has ended.

    A newer generation keeps its own claim or its place in the queue. ``failure``
    names why the attempt left no usable report: a retryable one runs again as a
    fresh generation while the job has a delay left. Reports are not touched, so
    the next publication supersedes the current one as usual.
    """
    if job.state != TraceInvestigationJobState.RUNNING:
        return
    superseded = job.generation > attempt.generation
    delay = None
    if superseded:
        job.state = _superseded_job_state(job, now)
    elif failure in _RETRYABLE_FAILURES and (delay := _retry_delay(job)) is not None:
        job.generation += 1
        job.state = TraceInvestigationJobState.WAITING
        job.not_before = now + delay
    else:
        job.state = ended_as
    if failure is not None and not superseded:
        logger.warning(
            "trace_investigation_attempt_unread",
            job_id=str(job.id),
            project_id=str(job.project_id),
            workload_type=job.workload_type,
            failure=failure,
            retry_in_seconds=int(delay.total_seconds()) if delay else None,
        )
    job.save(
        using="default",
        update_fields=[
            "generation",
            "state",
            "not_before",
            "current_report",
            "updated_at",
        ],
    )


def update_investigation_attempt(
    *,
    attempt_id: uuid.UUID,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    lease_token: str,
    action: str,
    reason: str,
) -> dict[str, object]:
    now = timezone.now()
    expired = False
    with transaction.atomic():
        attempt, job = _locked_attempt(
            attempt_id=attempt_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            project_id=project_id,
            job_id=job_id,
            lease_token=lease_token,
        )
        if attempt.status != TraceInvestigationAttemptStatus.CLAIMED:
            raise InvestigationConflict(f"attempt is already {attempt.status}")
        if attempt.lease_expires_at <= now:
            attempt.status = TraceInvestigationAttemptStatus.EXPIRED
            attempt.completed_at = now
            attempt.save(update_fields=["status", "completed_at", "updated_at"])
            _settle_job(
                job,
                attempt,
                now,
                ended_as=TraceInvestigationJobState.CANCELLED,
                failure="lease_expired",
            )
            expired = True
        elif action == "renew":
            attempt.lease_expires_at = now + timedelta(
                seconds=settings.ERROR_FEED_OMEGA_LEASE_SECONDS
            )
            attempt.save(update_fields=["lease_expires_at", "updated_at"])
        else:
            attempt.status = TraceInvestigationAttemptStatus.CANCELLED
            attempt.completed_at = now
            attempt.cancellation_reason = reason
            attempt.save(
                update_fields=[
                    "status",
                    "completed_at",
                    "cancellation_reason",
                    "updated_at",
                ]
            )
            _settle_job(
                job, attempt, now, ended_as=TraceInvestigationJobState.CANCELLED
            )

    if expired:
        raise InvestigationConflict("attempt lease has expired")

    return {
        "attempt_id": attempt.id,
        "status": attempt.status,
        "lease_expires_at": attempt.lease_expires_at,
        "cancellation_requested": attempt.status
        == TraceInvestigationAttemptStatus.CANCELLED,
        "job_state": job.state,
    }


def _publication_receipt(
    report: TraceInvestigationReport, *, duplicate: bool
) -> dict[str, object]:
    return {
        "status": "duplicate" if duplicate else "accepted",
        "report_id": report.id,
        "occurrence_ids": (
            list(report.findings.order_by("ordinal").values_list("id", flat=True))
            if report.grouping_status != TraceInvestigationGroupingStatus.STALE
            else []
        ),
        "grouping_status": report.grouping_status,
    }


def _extract_finding_omega_fields(
    row: Mapping[str, Any],
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    raw_rca = row.get("rca")
    rca_payload = dict(raw_rca) if isinstance(raw_rca, Mapping) and raw_rca else None
    raw_severity = row.get("severity")
    if not raw_severity and rca_payload is not None:
        raw_severity = rca_payload.get("severity")
    finding_severity = (
        raw_severity if isinstance(raw_severity, str) and raw_severity else None
    )
    raw_title = row.get("title")
    if not raw_title and rca_payload is not None:
        raw_title = rca_payload.get("title")
    finding_title = raw_title if isinstance(raw_title, str) and raw_title else None
    return finding_severity, finding_title, rca_payload


def _persist_investigation_details(
    report: TraceInvestigationReport, result: Mapping[str, object]
) -> None:
    """Persist the validated wire result as relational, report-scoped rows."""
    checks = {}
    for ordinal, row in enumerate(result["requirement_checks"]):
        requirement_id = row["requirement_id"]
        if requirement_id in checks:
            raise InvestigationConflict("duplicate requirement_id")
        checks[requirement_id] = TraceInvestigationRequirementCheck(
            report=report,
            requirement_id=requirement_id,
            ordinal=ordinal,
            requirement=row["requirement"],
            status=row["status"],
        )
    TraceInvestigationRequirementCheck.objects.bulk_create(checks.values())

    evidence = {}
    for ordinal, row in enumerate(result["evidence_receipts"]):
        evidence_id = row["evidence_id"]
        if evidence_id in evidence:
            raise InvestigationConflict("duplicate evidence_id")
        simulation = (
            result.get("workload_type")
            == InvestigationWorkload.SIMULATION_TEST_EXECUTION
        )
        call_execution_id = row.get("call_execution_id")
        if simulation:
            from simulate.models.test_execution import CallExecution

            if call_execution_id is None or row.get("span_id") is not None:
                raise InvestigationConflict(
                    "simulation receipt requires call_execution_id"
                )
            if not CallExecution.no_workspace_objects.filter(
                id=call_execution_id,
                test_execution_id=report.test_execution_id,
                deleted=False,
            ).exists():
                raise InvestigationConflict(
                    "simulation receipt is outside execution scope"
                )
        elif call_execution_id is not None or row.get("span_id") is None:
            raise InvestigationConflict("trace receipt requires span_id")
        evidence[evidence_id] = TraceInvestigationEvidenceReceipt(
            report=report,
            evidence_id=evidence_id,
            ordinal=ordinal,
            span_id=row.get("span_id"),
            call_execution_id=call_execution_id,
            parent_span_id=row.get("parent_span_id"),
            excerpt=row["excerpt"],
            end_time=row.get("end_time"),
        )
    TraceInvestigationEvidenceReceipt.objects.bulk_create(evidence.values())

    def cited_ids(row: Mapping[str, object]) -> list[str]:
        ids = row["evidence_ids"]
        if len(ids) != len(set(ids)) or any(item not in evidence for item in ids):
            raise InvestigationConflict("invalid evidence citation")
        return ids

    TraceInvestigationRequirementEvidence.objects.bulk_create(
        TraceInvestigationRequirementEvidence(
            requirement=check, evidence=evidence[evidence_id]
        )
        for row in result["requirement_checks"]
        for check in [checks[row["requirement_id"]]]
        for evidence_id in cited_ids(row)
    )

    findings = {}
    for ordinal, row in enumerate(result["findings"]):
        finding_id = row["finding_id"]
        if finding_id in findings:
            raise InvestigationConflict("duplicate finding_id")
        requirement_id = row.get("requirement_id")
        if requirement_id is not None and requirement_id not in checks:
            raise InvestigationConflict("unknown finding requirement_id")
        finding_severity, finding_title, rca_payload = _extract_finding_omega_fields(
            row
        )
        findings[finding_id] = TraceInvestigationFinding(
            id=uuid.uuid5(report.id, finding_id),
            report=report,
            finding_id=finding_id,
            ordinal=ordinal,
            kind=row["kind"],
            statement=row["statement"],
            recovery=row["recovery"],
            category=row.get("category"),
            group_label=row.get("group_label"),
            fix_layer=row.get("fix_layer"),
            confidence=row.get("confidence"),
            severity=finding_severity,
            title=finding_title,
            rca=rca_payload,
            requirement=checks.get(requirement_id),
        )
    TraceInvestigationFinding.objects.bulk_create(findings.values())
    TraceInvestigationFindingEvidence.objects.bulk_create(
        TraceInvestigationFindingEvidence(
            finding=findings[row["finding_id"]], evidence=evidence[evidence_id]
        )
        for row in result["findings"]
        for evidence_id in cited_ids(row)
    )

    attributions = []
    attribution_citations = []
    simulation = (
        result.get("workload_type") == InvestigationWorkload.SIMULATION_TEST_EXECUTION
    )
    for row in result["findings"]:
        finding = findings[row["finding_id"]]
        for role in ("origin", "decisive", "symptom"):
            value = row["attribution"][role]
            call_execution_id = value.get("call_execution_id")
            if simulation:
                from simulate.models.test_execution import CallExecution

                if value.get("span_id") is not None:
                    raise InvestigationConflict(
                        "simulation attribution cannot cite spans"
                    )
                if (
                    call_execution_id is not None
                    and not CallExecution.no_workspace_objects.filter(
                        id=call_execution_id,
                        test_execution_id=report.test_execution_id,
                        deleted=False,
                    ).exists()
                ):
                    raise InvestigationConflict(
                        "simulation attribution is outside execution scope"
                    )
            elif call_execution_id is not None:
                raise InvestigationConflict(
                    "trace attribution cannot cite simulation calls"
                )
            attribution = TraceInvestigationAttribution(
                finding=finding,
                role=role,
                status=value["status"],
                span_id=value.get("span_id"),
                call_execution_id=call_execution_id,
                explanation=value.get("explanation", ""),
            )
            attributions.append(attribution)
            attribution_citations.append((attribution, cited_ids(value)))
    TraceInvestigationAttribution.objects.bulk_create(attributions)
    TraceInvestigationAttributionEvidence.objects.bulk_create(
        TraceInvestigationAttributionEvidence(
            attribution=attribution, evidence=evidence[evidence_id]
        )
        for attribution, ids in attribution_citations
        for evidence_id in ids
    )

    receipts = {}
    for ordinal, row in enumerate(result["verification_receipts"]):
        receipt_id = row["receipt_id"]
        if receipt_id in receipts:
            raise InvestigationConflict("duplicate receipt_id")
        receipts[receipt_id] = TraceInvestigationVerificationReceipt(
            report=report,
            receipt_id=receipt_id,
            ordinal=ordinal,
            executed=row["executed"],
        )
    TraceInvestigationVerificationReceipt.objects.bulk_create(receipts.values())

    calls = []
    for ordinal, row in enumerate(result["gateway_accounting"]):
        raw = row.get("raw") or {}
        if not isinstance(raw, dict):
            raise InvestigationConflict("invalid gateway diagnostics")
        usage = raw.get("usage") or {}
        if not isinstance(usage, dict):
            raise InvestigationConflict("invalid gateway usage")
        prompt_details = usage.get("prompt_tokens_details") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        if not isinstance(prompt_details, dict) or not isinstance(
            completion_details, dict
        ):
            raise InvestigationConflict("invalid gateway token details")
        calls.append(
            TraceInvestigationGatewayCall(
                report=report,
                ordinal=ordinal,
                request_id=row.get("request_id"),
                model_used=row["model_used"],
                cost_usd=row.get("cost"),
                input_tokens=(
                    row["input_tokens"]
                    if row.get("input_tokens") is not None
                    else usage.get("prompt_tokens")
                ),
                output_tokens=(
                    row["output_tokens"]
                    if row.get("output_tokens") is not None
                    else usage.get("completion_tokens")
                ),
                total_tokens=usage.get("total_tokens"),
                cached_input_tokens=prompt_details.get("cached_tokens"),
                reasoning_output_tokens=completion_details.get("reasoning_tokens"),
                cache_status=raw.get("cache_status"),
                status=raw.get("status"),
                http_status=raw.get("http_status"),
                retry_of=raw.get("retry_of"),
                retry_delay_ms=raw.get("retry_delay_ms"),
            )
        )
    TraceInvestigationGatewayCall.objects.bulk_create(calls)


def publish_investigation(
    *,
    idempotency_key: str,
    lease_token: str,
    result: Mapping[str, object],
    wire_result_digest: str,
) -> dict[str, object]:
    """Accept one immutable report and update only its current job generation."""
    now = timezone.now()
    with transaction.atomic():
        attempt, job = _locked_attempt(
            attempt_id=result["attempt_id"],
            organization_id=result["organization_id"],
            workspace_id=result["workspace_id"],
            project_id=result["project_id"],
            job_id=result["job_id"],
            lease_token=lease_token,
        )
        simulation = (
            job.workload_type == InvestigationWorkload.SIMULATION_TEST_EXECUTION
        )
        identity_matches = (
            result.get("workload_type")
            == InvestigationWorkload.SIMULATION_TEST_EXECUTION
            and result.get("test_execution_id") == job.test_execution_id
            and result["contract_version"] == "omega-simulation/v1"
            if simulation
            else result.get("workload_type", "trace") == "trace"
            and result.get("trace_id") == job.trace_id
            and result["contract_version"] == CONTRACT_VERSION
        )
        if (
            not identity_matches
            or attempt.generation != result["generation"]
            or attempt.engine_version != result["engine_version"]
            or attempt.read_cutoff != result["read_cutoff"]
            or attempt.memory_snapshot_id != result["memory_snapshot_id"]
            or attempt.memory_digest != result["memory_digest"]
        ):
            raise InvestigationConflict("report does not match its claimed attempt")
        if simulation:
            from simulate.models.test_execution import CallExecution
            from tracer.services.simulation_investigation import (
                FINISHED_RUN_STATUSES,
            )

            execution = job.test_execution
            if execution is None or execution.status not in FINISHED_RUN_STATUSES:
                raise InvestigationConflict(
                    "simulation execution is no longer finished"
                )
            if result["coverage"]["read_complete"]:
                # A simulation job investigates exactly its own call.
                total_calls = CallExecution.no_workspace_objects.filter(
                    id=job.call_execution_id,
                    test_execution_id=execution.id,
                    status__in=(
                        CallExecution.CallStatus.COMPLETED,
                        CallExecution.CallStatus.FAILED,
                        CallExecution.CallStatus.CANCELLED,
                    ),
                    deleted=False,
                ).count()
                if result["coverage"]["observed_call_count"] != total_calls:
                    raise InvestigationConflict(
                        "simulation evidence coverage is incomplete"
                    )
        if result["result_digest"] != wire_result_digest:
            raise InvestigationConflict("result_digest does not match the wire result")

        existing = (
            TraceInvestigationReport.no_workspace_objects.filter(
                Q(attempt=attempt)
                | Q(
                    organization_id=job.organization_id,
                    idempotency_key=idempotency_key,
                )
            )
            .order_by("id")
            .first()
        )
        if existing:
            if (
                existing.attempt_id != attempt.id
                or existing.result_digest != result["result_digest"]
            ):
                raise InvestigationConflict(
                    "publication identity was reused with a different result"
                )
            transaction.on_commit(
                lambda report=existing: charge_trace_investigation(report)
            )
            return _publication_receipt(existing, duplicate=True)
        report_id = uuid.uuid4()
        on_time = (
            job.generation == attempt.generation
            and job.state == TraceInvestigationJobState.RUNNING
            and attempt.status == TraceInvestigationAttemptStatus.CLAIMED
            and attempt.lease_expires_at > now
        )
        # A completed trace report that lands after its lease ran out is still a
        # full read, so it is used unless a later attempt of the job was claimed.
        # Simulation reports keep the strict lease: debug analysis re-reads itself.
        late = (
            not on_time
            and not simulation
            and result["execution_status"] == "completed"
            and attempt.lease_expires_at <= now
            and attempt.status
            in (
                TraceInvestigationAttemptStatus.CLAIMED,
                TraceInvestigationAttemptStatus.EXPIRED,
            )
            and not TraceInvestigationAttempt.no_workspace_objects.filter(
                job=job, generation__gt=attempt.generation
            ).exists()
        )
        active = on_time or late
        grouping_status = (
            TraceInvestigationGroupingStatus.STALE
            if not active
            else TraceInvestigationGroupingStatus.NOT_REQUIRED
        )
        coverage = result["coverage"]
        usage = result["usage"]
        has_issues = None
        if result["execution_status"] == "completed":
            if result["outcome"] == "failure":
                has_issues = True
            elif result["outcome"] == "success" and not result["findings"]:
                has_issues = False
        # A failed report never replaces a completed one: the earlier read stays
        # the job's report and stays in the Feed.
        current = active and not (
            result["execution_status"] == "failed"
            and job.current_report_id is not None
            and job.current_report.execution_status == "completed"
        )
        old_current_report_id = job.current_report_id if current else None
        if current:
            superseded_reports = TraceInvestigationReport.no_workspace_objects.filter(
                project_id=job.project_id,
                is_current=True,
            )
            if simulation:
                # A run's reports are per call: only this call's earlier report goes.
                superseded_reports = superseded_reports.filter(job_id=job.id)
            else:
                superseded_reports = superseded_reports.filter(trace_id=job.trace_id)
            superseded_reports.update(is_current=False)
        report = TraceInvestigationReport.no_workspace_objects.create(
            id=report_id,
            project_id=job.project_id,
            organization_id=job.organization_id,
            source=TraceInvestigationSource.OMEGA,
            workspace_id=job.workspace_id,
            workload_type=job.workload_type,
            test_execution_id=job.test_execution_id if simulation else None,
            trace_id=None if simulation else job.trace_id,
            recorded_at=now,
            is_current=current,
            has_issues=has_issues,
            grouping_gate=GROUPING_GATE_VERSION,
            job=job,
            attempt=attempt,
            idempotency_key=idempotency_key,
            result_digest=result["result_digest"],
            contract_version=result["contract_version"],
            evidence_digest=result["evidence_digest"],
            execution_status=result["execution_status"],
            outcome=result["outcome"],
            error_message=result.get("error_message"),
            coverage_scope=coverage.get("scope") or "simulation_test_execution",
            observed_span_count=(
                None if simulation else coverage["observed_span_count"]
            ),
            observed_call_count=(
                coverage["observed_call_count"] if simulation else None
            ),
            read_complete=coverage["read_complete"],
            future_arrivals_known=(
                None if simulation else coverage["future_arrivals_known"]
            ),
            model_calls=usage["model_calls"],
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cost_usd=usage.get("cost_usd"),
            cost_status=usage["cost_status"],
            grouping_status=grouping_status,
        )
        _persist_investigation_details(report, result)
        if groupable_findings(report).exists():
            # An unrecovered finding is an issue even when every requirement was met.
            report.has_issues = True
            if current:
                report.grouping_status = TraceInvestigationGroupingStatus.PENDING
            report.save(update_fields=["has_issues", "grouping_status", "updated_at"])
        enqueue_grouping_features(report=report)
        transaction.on_commit(lambda report=report: charge_trace_investigation(report))
        if current:
            job.current_report = report

        if late or attempt.status == TraceInvestigationAttemptStatus.CLAIMED:
            attempt.status = (
                TraceInvestigationAttemptStatus.COMPLETED
                if active or attempt.lease_expires_at > now
                else TraceInvestigationAttemptStatus.EXPIRED
            )
            attempt.completed_at = now
            attempt.save(update_fields=["status", "completed_at", "updated_at"])
        failure = None
        if not active:
            failure = "lease_expired"
        elif report.execution_status == "failed":
            failure = (report.error_message or "").partition(":")[0] or "unreported"
        if late and job.state != TraceInvestigationJobState.RUNNING:
            # The lease was already written off. A job that gave up now has its
            # report. A queued run stays queued: it may hold a newer notification,
            # and its report supersedes this one.
            if job.state == TraceInvestigationJobState.CANCELLED:
                job.state = TraceInvestigationJobState.COMPLETED
            job.save(update_fields=["state", "current_report", "updated_at"])
        else:
            _settle_job(
                job,
                attempt,
                now,
                ended_as=(
                    TraceInvestigationJobState.COMPLETED
                    if active
                    else TraceInvestigationJobState.CANCELLED
                ),
                failure=failure,
            )
        if simulation and job.generation == attempt.generation:
            from tracer.services.simulation_investigation import retry_unread_call_once

            retry_unread_call_once(job, now)
        if current and old_current_report_id and old_current_report_id != report.id:
            from tracer.services.grouping.lifecycle import deproject_superseded_report

            deproject_superseded_report(
                old_report_id=old_current_report_id,
                successor_report_id=report.id,
            )
        return _publication_receipt(report, duplicate=False)


def requeue_unread_investigations(
    *, project_id: uuid.UUID, apply: bool = False, limit: int = 500
) -> dict[str, object]:
    """Preview, or queue again, a project's trace jobs that hold no usable report.

    That is a finished or cancelled job whose current report failed or is
    missing. A cancelled job that still holds a completed report is left alone.

    A queued job is claimed under the project's current scan config. Jobs the
    current sampling rate excludes are left alone, and a project with scanning
    off is refused, because the claim would cancel or never reach them.
    """
    if not 1 <= limit <= 5000:
        raise ValueError("limit must be between 1 and 5000")
    config = TraceScanConfig.no_workspace_objects.filter(project_id=project_id).first()
    rate = config.sampling_rate if config is not None and config.enabled else 0.0
    if apply and rate <= 0:
        raise InvestigationConflict(
            "scanning is off for this project; a requeued job is never claimed"
        )
    unread_states = (
        TraceInvestigationJobState.CANCELLED,
        TraceInvestigationJobState.COMPLETED,
    )
    unread = TraceInvestigationJob.no_workspace_objects.filter(
        Q(current_report__isnull=True) | Q(current_report__execution_status="failed"),
        state__in=unread_states,
        project_id=project_id,
        workload_type=InvestigationWorkload.TRACE,
    )
    # Every unread job is checked against the sampling rate before the limit
    # applies, so excluded jobs at the head of the queue cannot starve the rest.
    total = 0
    sampled = 0
    selected: list[uuid.UUID] = []
    for job_id, trace_id in (
        unread.order_by("created_at", "id").values_list("id", "trace_id").iterator()
    ):
        total += 1
        if is_trace_sampled(str(trace_id), rate):
            sampled += 1
            if len(selected) < limit:
                selected.append(job_id)
    requeued = 0
    if apply:
        now = timezone.now()
        # The selected rows are locked first and their eligibility is read again
        # under the lock, so a job that was queued, claimed or given a completed
        # report in the meantime is left alone. One UPDATE with the report filter
        # would not see a report that commits while it waits for the row.
        with transaction.atomic():
            locked = list(
                TraceInvestigationJob.no_workspace_objects.select_for_update()
                .filter(id__in=selected)
                .values_list("id", flat=True)
            )
            requeued = unread.filter(id__in=locked).update(
                generation=F("generation") + 1,
                state=TraceInvestigationJobState.WAITING,
                not_before=now,
                updated_at=now,
            )
    return {
        "project_id": str(project_id),
        "sampling_rate": rate,
        "scan_version": config.scan_version if config is not None else None,
        "unread": total,
        "selected": len(selected),
        "outside_sampling": total - sampled,
        "requeued": requeued,
    }
