"""Hold back a third of an environment's scenarios from a coding agent, or its lock's
test split on a locked default pair, and verify an agent version on them in a run the
user's reads never show."""

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, TypeVar
from uuid import UUID, uuid4

import structlog
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, OperationalError, transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Concat, Now
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException

from simulate.authentication import CodingAgentNeedsSuiteVersion
from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import HarnessTaskSplit, TaskSplit
from simulate.pydantic_schemas.agent_fix import HELD_BACK_SHARE
from simulate.selectors.agent_environments import environment_jobs
from simulate.selectors.held_back import (
    VERIFY_HELD_BACK_TOTAL_KEY,
    VERIFY_LOCKED_VERSION_KEY,
    VERIFY_READ_LEFT_OUT_KEY,
    VERIFY_RETRYABLE_STATES,
    HeldBack,
    held_back,
    verify_result,
    version_verify,
)
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.harness_versioning.locked_versions import (
    LockedVersionSplits,
    locked_version_splits,
    pair_locked_version,
    pair_locked_version_id,
)
from simulate.services.harness_versioning.pair_exclusions import pair_exclusions
from simulate.services.harness_versioning.read import version_not_found
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
    fail_unscheduled_run,
    max_executions_per_run,
)
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.temporal.client import start_hosted_harness_gateway_workflow
from tfc.routers import force_primary

logger = structlog.get_logger(__name__)

_DEADLOCK_SQLSTATE = "40P01"
_DEADLOCK_MAX_ATTEMPTS = 3
_DEADLOCK_BACKOFF_SECONDS = 0.02
_T = TypeVar("_T")

# Scenario created_at uses the application clock; the read stamp uses the DB clock.
# A row dated slightly after a read might already have existed when it was served.
READ_STAMP_MARGIN = timedelta(minutes=10)


def is_deadlock_error(error: BaseException) -> bool:
    """Return True when ``error`` (or its driver cause) is a Postgres 40P01 deadlock."""
    for source in (getattr(error, "__cause__", None), error):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code == _DEADLOCK_SQLSTATE:
            return True
    return False


def retry_on_deadlock(
    fn: Callable[[], _T], *, max_attempts: int = _DEADLOCK_MAX_ATTEMPTS
) -> _T:
    """Retry a top-level atomic write on Postgres 40P01 deadlock, failing closed on
    exhaustion or non-deadlock errors.

    When already inside an outer ``transaction.atomic()`` block, Postgres aborts the
    whole outer transaction on 40P01, so do not swallow or retry here — let the
    outermost transaction boundary retry or fail closed.
    """
    if transaction.get_connection().in_atomic_block:
        return fn()
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except OperationalError as exc:
            if not is_deadlock_error(exc) or attempt >= max_attempts:
                raise
            logger.warning(
                "held_back_deadlock_retry",
                attempt=attempt,
                max_attempts=max_attempts,
            )
            time.sleep(_DEADLOCK_BACKOFF_SECONDS * attempt)
    raise AssertionError("unreachable")


def pick_held_back(seed: str, keys: Sequence[str]) -> list[str]:
    """About a third of ``keys``, picked by a stable hash of ``seed`` and each key: the
    same suite and seed always hold back the same cases. None of a single case."""
    return _pick(seed, keys, round(len(keys) / HELD_BACK_SHARE))


def _pick(seed: str, keys: Sequence[str], count: int) -> list[str]:
    ranked = sorted(keys, key=lambda key: sha256(f"{seed}:{key}".encode()).hexdigest())
    return sorted(ranked[:count])


def ensure_held_back(environment: HostedHarnessJob) -> HeldBack | None:
    """The environment's held-back cases, chosen from its default suite the first time
    they are needed and carried to each new default suite after that. On a locked
    default pair they are the lock's test split instead, chosen again whenever the
    pair's lock changes. ``None`` for an environment without a suite version, which
    has nothing to choose from. A malformed stored set raises ``held_back_invalid``
    and is never replaced."""
    chosen = held_back(environment)
    if not _behind(
        chosen,
        environment.suite_version_id,
        _pair_lock_id(environment),
        _permanent_test_keys(environment),
    ):
        return chosen
    return _stored(environment, frozenset(), read=False)


def _stored(
    environment: HostedHarnessJob,
    shown: frozenset[str],
    *,
    read: bool,
) -> HeldBack | None:
    """The set read again under the environment's lock, carried to its default suite
    or its pair's lock when behind, with ``shown`` among its seen cases; on a coding
    agent's call (``read``) every seen case is marked read. Stored when that changes
    it. The strict ``held_back`` read refuses a malformed set before anything is
    written."""

    def _attempt() -> tuple[HostedHarnessJob, HeldBack | None]:
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=environment.id
            )
            before = held_back(locked)
            chosen = _next(locked, before, shown, read=read)
            if chosen is not None and chosen != before:
                _save_held_back(locked, chosen)
        return locked, chosen

    locked, chosen = retry_on_deadlock(_attempt)
    environment.payload = locked.payload
    return chosen


def _save_held_back(locked: HostedHarnessJob, chosen: HeldBack) -> None:
    metadata = dict(locked.payload.get("metadata") or {})
    previous = metadata.get(HELD_BACK_METADATA_KEY)
    metadata[HELD_BACK_METADATA_KEY] = {
        **(previous if isinstance(previous, dict) else {}),
        "suite_version_id": str(chosen.suite_version_id),
        "scenario_keys": list(chosen.scenario_keys),
        "seen_keys": list(chosen.seen_keys),
        "read_keys": list(chosen.read_keys),
        "locked_version_id": (
            str(chosen.locked_version_id) if chosen.locked_version_id else None
        ),
    }
    locked.payload = {**locked.payload, "metadata": metadata}
    locked.save(update_fields=["payload", "updated_at"])


def _read_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if timezone.is_aware(stamp) else None


class ReadAccountingUnavailable(APIException):
    """An environment has nowhere to record a full-access read, so the call is refused
    and no such read is served without its stamp. The code is the one the closing mark
    of an MCP key request answers with."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "read_accounting_unavailable"
    default_detail = (
        "Full-access read accounting is unavailable because an environment's stored"
        " metadata is malformed."
    )


def _metadata_to_stamp(payload: object) -> dict[str, Any] | None:
    """The metadata a read stamp is added to: empty when absent or null, which hold
    nothing to keep. ``None`` when the payload or its metadata is any other value that
    is not a mapping, since a stamp would replace it."""
    if not isinstance(payload, dict):
        return None
    metadata = payload.get("metadata")
    if metadata is None:
        return {}
    return metadata if isinstance(metadata, dict) else None


def mark_full_scope_read(organization_id: UUID) -> None:
    """Stamp every reachable set, even before sampling or promoting a suite. Raises
    ``ReadAccountingUnavailable`` and leaves every row as stored when one of them
    cannot hold a stamp."""
    # Even an unversioned environment can already serve rows that a later suite adopts.
    locked_rows = (
        environment_jobs()
        .using(DEFAULT_DB_ALIAS)
        .filter(organization_id=organization_id)
        .annotate(read_at=Now())
        .select_for_update(of=("self",))
        .order_by("pk")
    )
    # durable=True rejects a caller's atomic block. Manual transaction management
    # outside atomic must not turn this commit into a savepoint either.
    connection = transaction.get_connection(DEFAULT_DB_ALIAS)
    if not connection.in_atomic_block and not connection.get_autocommit():
        raise RuntimeError("Full-access accounting requires a committed transaction")
    with transaction.atomic(using=DEFAULT_DB_ALIAS, durable=True):
        for locked in locked_rows.iterator():
            now: datetime = locked.read_at
            metadata = _metadata_to_stamp(locked.payload)
            if metadata is None:
                # Skipping the row would serve a read that nothing records, and a later
                # write can turn the stored value into a mapping without a stamp.
                logger.warning(
                    "malformed_environment_metadata", environment=str(locked.pk)
                )
                raise ReadAccountingUnavailable()
            stored = metadata.get(HELD_BACK_METADATA_KEY)
            if HELD_BACK_METADATA_KEY in metadata and not (
                isinstance(stored, dict)
                and isinstance(stored.get("suite_version_id"), str)
                and isinstance(stored.get("scenario_keys"), list)
            ):
                logger.warning(
                    "malformed_held_back_metadata", environment=str(locked.pk)
                )
            # Don't deserialize the set, even if present. A malformed set inside the
            # metadata cannot prevent this row or another from receiving its stamp.
            previous = _read_time(metadata.get(FULL_SCOPE_READ_AT))
            if previous is None and FULL_SCOPE_READ_AT in metadata:
                logger.warning(
                    "malformed_full_scope_read_time", environment=str(locked.pk)
                )
            if previous is not None and previous >= now:
                continue
            locked.payload = {
                **locked.payload,
                "metadata": {**metadata, FULL_SCOPE_READ_AT: now.isoformat()},
            }
            locked.save(using=DEFAULT_DB_ALIAS, update_fields=["payload", "updated_at"])
            logger.debug("full_scope_read_stamped", environment=str(locked.pk))


def _next(
    environment: HostedHarnessJob,
    chosen: HeldBack | None,
    shown: frozenset[str],
    *,
    read: bool,
) -> HeldBack | None:
    """The set ``_stored`` stores in place of ``chosen``: carried to the environment's
    default suite or its pair's lock when behind, with ``shown`` among its seen
    cases, and on a coding agent's call (``read``) every seen case marked read. Reads
    the database only; stores nothing."""
    permanent_test_keys = _permanent_test_keys(environment)
    lock_id = _pair_lock_id(environment)
    if _behind(chosen, environment.suite_version_id, lock_id, permanent_test_keys):
        lock = _pair_lock(environment) if lock_id is not None else None
        chosen = (
            _carried(environment, chosen, shown, permanent_test_keys)
            if lock is None
            else _test_split(chosen, lock, shown, permanent_test_keys)
        )
    elif chosen is not None:
        seen = set(chosen.seen_keys).union(shown - set(chosen.scenario_keys))
        chosen = replace(chosen, seen_keys=tuple(sorted(seen)))
    if read and chosen is not None:
        # Never forget a recorded read, even if a legacy set also hides that key.
        chosen = replace(
            chosen, read_keys=tuple(sorted({*chosen.read_keys, *chosen.seen_keys}))
        )
    return chosen


def _pair_lock_id(environment: HostedHarnessJob) -> UUID | None:
    """The live locked version ID of the environment's default pair, if any."""
    if (
        environment.environment_version_id is None
        or environment.suite_version_id is None
    ):
        return None
    return pair_locked_version_id(
        environment.environment_version_id, environment.suite_version_id
    )


def _pair_lock(environment: HostedHarnessJob) -> LockedVersionSplits | None:
    """The locked version of the environment's default pair, if it has one."""
    if (
        environment.environment_version_id is None
        or environment.suite_version_id is None
    ):
        return None
    return pair_locked_version(
        environment.environment_version_id, environment.suite_version_id
    )


def _permanent_test_keys(environment: HostedHarnessJob) -> frozenset[str]:
    """Scenarios any lock for this environment ever assigned to TEST."""
    return frozenset(
        HarnessTaskSplit.no_workspace_objects.filter(
            scenario__job_id=environment.id,
            split=TaskSplit.TEST,
        ).values_list("scenario__scenario_key", flat=True)
    )


def _behind(
    chosen: HeldBack | None,
    suite_version_id: UUID | None,
    lock: LockedVersionSplits | UUID | None,
    permanent_test_keys: frozenset[str] = frozenset(),
) -> bool:
    """Whether the set is still to be chosen from, or carried to, the default suite,
    or the default pair's lock or permanent TEST splits changed since it was chosen."""
    lock_id = lock if isinstance(lock, UUID) or lock is None else lock.id
    return suite_version_id is not None and (
        chosen is None
        or chosen.suite_version_id != suite_version_id
        or chosen.locked_version_id != lock_id
        or bool(permanent_test_keys - set(chosen.scenario_keys) - set(chosen.read_keys))
    )


def _suite_keys(suite_version_id: UUID) -> list[str]:
    return list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_version_id
        ).values_list("scenario_key", flat=True)
    )


def _pair_excluded_keys(
    environment: HostedHarnessJob, suite_version_id: UUID | None
) -> frozenset[str]:
    if suite_version_id is None:
        return frozenset()
    environment_version_id = getattr(environment, "environment_version_id", None)
    if environment_version_id is None:
        return frozenset()
    return frozenset(
        pair_exclusions(
            environment,
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
        )
    )


def _carried(
    environment: HostedHarnessJob,
    chosen: HeldBack | None,
    shown: frozenset[str] = frozenset(),
    permanent_test_keys: frozenset[str] = frozenset(),
) -> HeldBack:
    """The held-back cases for the environment's default suite. A case held back stays
    held back, even once a suite drops it. Any scenario permanently assigned to TEST by
    a prior lock is also held back (unless already read by a coding agent). A case of
    any suite the set was carried to, or one ``shown`` to a coding agent, stays shown,
    even when a revert brings it back. Only new cases can fill the remaining share of
    all cases encountered so far."""
    read = set(chosen.read_keys) if chosen is not None else set()
    held = (set(chosen.scenario_keys) if chosen is not None else set()) | (
        permanent_test_keys - read
    )
    seen = (set(chosen.seen_keys) if chosen is not None else set()).union(shown)
    suite_version_id = environment.suite_version_id
    if suite_version_id is None:
        raise ValueError("environment has no default suite_version_id")
    excluded = _pair_excluded_keys(environment, suite_version_id)
    keys = [key for key in _suite_keys(suite_version_id) if key not in excluded]
    new = [key for key in keys if key not in held and key not in seen]
    target = round(len(held.union(seen, new)) / HELD_BACK_SHARE)
    held.update(_pick(str(environment.id), new, max(0, target - len(held))))
    return HeldBack(
        suite_version_id=suite_version_id,
        scenario_keys=tuple(sorted(held)),
        seen_keys=tuple(sorted(seen.union(keys) - held)),
        read_keys=chosen.read_keys if chosen is not None else (),
        locked_version_id=None,
    )


def _test_split(
    chosen: HeldBack | None,
    lock: LockedVersionSplits,
    shown: frozenset[str],
    permanent_test_keys: frozenset[str] = frozenset(),
) -> HeldBack:
    """The held-back cases on a locked default pair: the lock's test split, so a verify
    proves a version only on cases its lock keeps out of training. Only a case the lock
    puts in train is released: one held back that the lock gives no split, or that the
    suite dropped, stays held back, since a later lock may test it. Any scenario
    permanently assigned to TEST by a prior lock also stays held back unless a coding
    agent already read it. Every case seen so far, or ``shown`` now, stays seen unless
    the lock tests it. A case a coding agent already read is never held back: it stays
    seen, and a verify leaves it out. The lock is the default pair's, so its suite is
    the default suite."""
    before = set(chosen.scenario_keys) if chosen is not None else set()
    seen = set(chosen.seen_keys) if chosen is not None else set()
    read = chosen.read_keys if chosen is not None else ()
    keys = set(_suite_keys(lock.suite_version_id))
    held = (
        set(lock.test_keys) | permanent_test_keys | (before - lock.train_keys)
    ) - set(read)
    return HeldBack(
        suite_version_id=lock.suite_version_id,
        scenario_keys=tuple(sorted(held)),
        seen_keys=tuple(sorted(seen.union(keys, shown) - held)),
        read_keys=read,
        locked_version_id=lock.id,
    )


def require_held_back(
    environment: HostedHarnessJob, shown: Iterable[str] = ()
) -> HeldBack:
    """``read_held_back`` for a coding agent's call that needs cases held back. Without
    a suite version nothing can be hidden, so the call is refused rather than served
    every case."""
    chosen = read_held_back(environment, shown)
    if chosen is None:
        raise no_held_back()
    return chosen


def read_held_back(
    environment: HostedHarnessJob, shown: Iterable[str] = ()
) -> HeldBack | None:
    """``ensure_held_back`` for a coding agent's call, which marks every case it may
    read as read, so no later lock holds one back. ``None`` without a suite version.

    ``shown``: cases the call shows the coding agent that no suite holds yet, as an
    evidence import's cases before they are added. They join the seen cases, so no
    suite they are added to later holds one back; a held-back case stays held back."""
    keys = frozenset(shown)
    chosen = held_back(environment)
    if chosen is None and environment.suite_version_id is None:
        return None
    if (
        chosen is not None
        and not _behind(
            chosen, environment.suite_version_id, _pair_lock_id(environment)
        )
        and set(chosen.seen_keys).issubset(chosen.read_keys)
        and keys.issubset({*chosen.scenario_keys, *chosen.seen_keys})
    ):
        return chosen
    # Marked under the lock before any carry, so the carry cannot hold one back.
    return _stored(environment, keys, read=True)


def preview_held_back(environment: HostedHarnessJob) -> HeldBack | None:
    """What ``read_held_back`` of ``environment`` with nothing ``shown`` would return
    now, read from ``environment`` as given, without marking or storing anything: a
    call that may still be refused reads the cases it may show from it first.
    ``None`` without a suite version."""
    chosen = held_back(environment)
    if chosen is None and environment.suite_version_id is None:
        return None
    return _next(environment, chosen, frozenset(), read=True)


def preview_required_held_back(environment: HostedHarnessJob) -> HeldBack:
    """``preview_held_back`` for a call ``require_held_back`` would refuse without a
    suite version: refused the same way, before anything is marked."""
    chosen = preview_held_back(environment)
    if chosen is None:
        raise no_held_back()
    return chosen


def require_default_suite(
    environment: HostedHarnessJob, suite_version_id: UUID | None
) -> HeldBack:
    """``require_held_back`` for a coding agent's read of, or pick from, a suite
    version. It may use only the default suite, so every case it ever saw is in a
    suite the set was carried to; any other version reads as one that does not exist.
    """
    chosen = require_held_back(environment)
    if suite_version_id is not None and suite_version_id != chosen.suite_version_id:
        raise version_not_found()
    return chosen


def no_held_back() -> HostedHarnessError:
    """The refusal of a coding agent's call when nothing can be held back from it; the
    same code a coding agent's key gets at authentication."""
    return HostedHarnessError(
        CodingAgentNeedsSuiteVersion.default_code,
        str(CodingAgentNeedsSuiteVersion.default_detail),
        status_code=CodingAgentNeedsSuiteVersion.status_code,
    )


_MAX_UNMEASURED_VERIFY_RETRIES = 1
DEFAULT_HARNESS_VERIFY_DAILY_LIMIT = 20
HARNESS_VERIFY_BUDGET_WINDOW = timedelta(hours=24)
VERIFY_BUDGET_USED_KEY = "verify_budget_used"
VERIFY_BUDGET_LIMIT_KEY = "verify_budget_limit"


def _verify_daily_limit() -> int:
    """Return the configured per-environment 24-hour held-back verify cap.

    Returns 0 when explicitly disabled (``<= 0``); falls back to
    ``DEFAULT_HARNESS_VERIFY_DAILY_LIMIT`` when unset or unparseable.
    """
    raw = getattr(
        settings,
        "HARNESS_VERIFY_DAILY_LIMIT",
        DEFAULT_HARNESS_VERIFY_DAILY_LIMIT,
    )
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HARNESS_VERIFY_DAILY_LIMIT
    return max(0, limit)


def _verify_budget_used(environment: Any, *, now: datetime | None = None) -> int:
    """Count non-retryable held-back verifies started for ``environment`` in
    the rolling 24-hour window."""
    if not isinstance(environment, HostedHarnessJob):
        return 0
    cutoff = (now or timezone.now()) - HARNESS_VERIFY_BUDGET_WINDOW
    return int(
        HostedHarnessJob.no_workspace_objects.filter(
            verify_of_id=environment.id,
            created_at__gte=cutoff,
        )
        .exclude(state__in=VERIFY_RETRYABLE_STATES)
        .count()
    )


def _all_verify_executions_sealed(run: HostedHarnessJob) -> bool:
    """Return True when every execution on ``run`` has a sealed receipt."""
    from simulate.models import HostedHarnessExecution
    from simulate.services.hosted_harness_ingestion import graded_call_receipt

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("call_execution")
        .only("call_execution", "call_execution__call_metadata")
    )
    if not executions:
        return False
    for execution in executions:
        call = getattr(execution, "call_execution", None)
        call_metadata = getattr(call, "call_metadata", None) or {}
        if not isinstance(graded_call_receipt(call_metadata), Mapping):
            return False
    return True


def _unmeasured_verify_retry_count(
    environment: HostedHarnessJob, agent_version_id: UUID
) -> int:
    return int(
        HostedHarnessJob.no_workspace_objects.filter(
            verify_of=environment,
            agent_version_id=agent_version_id,
            state=HostedHarnessJob.State.FAILED,
            failure__code="nothing_measured",
        ).count()
    )


def _is_unmeasured_completed_verify(
    run: HostedHarnessJob,
    *,
    environment: HostedHarnessJob,
    agent_version_id: UUID,
) -> bool:
    """Return True when a completed verify truly finished with every execution
    sealed, decided zero trials, and has not reached the unmeasured retry cap."""
    if run.state != HostedHarnessJob.State.COMPLETED:
        return False
    if not _all_verify_executions_sealed(run):
        return False
    result = verify_result(run)
    if not (result["total"] > 0 and (result["passed"] + result["failed"]) == 0):
        return False
    return (
        _unmeasured_verify_retry_count(environment, agent_version_id)
        < _MAX_UNMEASURED_VERIFY_RETRIES
    )


def _parse_uuid_or_none(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return UUID(value.strip())
    except (TypeError, ValueError, AttributeError):
        return None


def _earliest_timestamp(*timestamps: datetime | None) -> datetime | None:
    present = [ts for ts in timestamps if ts is not None]
    return min(present) if present else None


def _late_import_pre_stamp_case_pks(
    cases: Any,
    cutoff: datetime,
    *,
    organization_id: Any,
) -> set[UUID]:
    """Return PKs of post-cutoff import cases whose underlying source was already
    readable by ``cutoff`` (failing closed on missing Postgres-backed sources)."""
    kind = EvidenceImport.SourceKind
    late_rows = list(
        cases.filter(created_at__gt=cutoff)
        .exclude(evidence_import__source_kind=kind.TRANSCRIPT)
        .values_list(
            "pk",
            "evidence_import__source_kind",
            "evidence_import__source_issue_id",
            "source_id",
            "source_run_id",
            "source_issue_id",
        )
    )
    if not late_rows:
        return set()

    dataset_row_ids: set[UUID] = set()
    failing_run_ids: set[UUID] = set()
    error_issue_ids: set[UUID] = set()
    observe_session_ids: set[UUID] = set()
    observe_trace_ids: set[UUID] = set()

    for (
        _pk,
        source_kind,
        import_issue_id,
        source_id,
        source_run_id,
        case_issue_id,
    ) in late_rows:
        if source_kind == kind.DATASET:
            parsed = _parse_uuid_or_none(source_id)
            if parsed is not None:
                dataset_row_ids.add(parsed)
        elif source_kind == kind.FAILING_CASE:
            if source_run_id is not None:
                failing_run_ids.add(source_run_id)
        elif source_kind == kind.ERROR_FEED:
            issue_id = case_issue_id or import_issue_id
            if issue_id is not None:
                error_issue_ids.add(issue_id)
        elif source_kind == kind.SESSION:
            parsed = _parse_uuid_or_none(source_id)
            if parsed is not None:
                observe_session_ids.add(parsed)
        elif source_kind in (kind.TRACE, kind.CALL):
            parsed = _parse_uuid_or_none(source_id)
            if parsed is not None:
                observe_trace_ids.add(parsed)

    row_created: dict[UUID, datetime | None] = {}
    if dataset_row_ids:
        from model_hub.models.develop_dataset import Row

        row_created = dict(
            Row._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(id__in=dataset_row_ids, dataset__organization_id=organization_id)
            .values_list("id", "created_at")
        )

    run_created: dict[UUID, datetime | None] = {}
    if failing_run_ids:
        from simulate.models.test_execution import TestExecution

        run_created = dict(
            TestExecution._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(id__in=failing_run_ids, run_test__organization_id=organization_id)
            .values_list("id", "created_at")
        )

    issue_earliest: dict[UUID, datetime | None] = {}
    if error_issue_ids:
        from tracer.models.trace_error_analysis import TraceErrorGroup

        for issue_id, first_seen, created_at in (
            TraceErrorGroup._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(id__in=error_issue_ids, project__organization_id=organization_id)
            .values_list("id", "first_seen", "created_at")
        ):
            issue_earliest[issue_id] = _earliest_timestamp(first_seen, created_at)

    session_created: dict[UUID, datetime | None] = {}
    if observe_session_ids:
        from tracer.models.trace_session import TraceSession

        session_created = dict(
            TraceSession._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(
                id__in=observe_session_ids, project__organization_id=organization_id
            )
            .values_list("id", "created_at")
        )

    trace_created: dict[UUID, datetime | None] = {}
    if observe_trace_ids:
        from tracer.models.trace import Trace

        trace_created = dict(
            Trace._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(id__in=observe_trace_ids, project__organization_id=organization_id)
            .values_list("id", "created_at")
        )

    pre_stamp_pks: set[UUID] = set()
    for (
        pk,
        source_kind,
        import_issue_id,
        source_id,
        source_run_id,
        case_issue_id,
    ) in late_rows:
        if source_kind == kind.DATASET:
            parsed = _parse_uuid_or_none(source_id)
            origin_at = row_created.get(parsed) if parsed is not None else None
            if origin_at is None or origin_at <= cutoff:
                pre_stamp_pks.add(pk)
        elif source_kind == kind.FAILING_CASE:
            origin_at = (
                run_created.get(source_run_id) if source_run_id is not None else None
            )
            if origin_at is None or origin_at <= cutoff:
                pre_stamp_pks.add(pk)
        elif source_kind == kind.ERROR_FEED:
            issue_id = case_issue_id or import_issue_id
            origin_at = issue_earliest.get(issue_id) if issue_id is not None else None
            if origin_at is None or origin_at <= cutoff:
                pre_stamp_pks.add(pk)
        elif source_kind == kind.SESSION:
            parsed = _parse_uuid_or_none(source_id)
            origin_at = session_created.get(parsed) if parsed is not None else None
            if origin_at is not None and origin_at <= cutoff:
                pre_stamp_pks.add(pk)
        elif source_kind in (kind.TRACE, kind.CALL):
            parsed = _parse_uuid_or_none(source_id)
            origin_at = trace_created.get(parsed) if parsed is not None else None
            if origin_at is not None and origin_at <= cutoff:
                pre_stamp_pks.add(pk)
    return pre_stamp_pks


def _after_stamp(
    environment: HostedHarnessJob, rows: dict[str, datetime], stamp: datetime
) -> list[str]:
    unread = {
        key for key, created in rows.items() if created - stamp > READ_STAMP_MARGIN
    }
    if unread:
        cases = EvidenceImportCase._base_manager.using(DEFAULT_DB_ALIAS).filter(
            evidence_import__environment_id=environment.pk
        )
        # Any case of this environment's imports that existed by the margin (or whose
        # underlying org-readable source already existed by the margin), in any status,
        # deleted imports included: a full-access read could have served it.
        cutoff = stamp + READ_STAMP_MARGIN
        pre_stamp_pks = _late_import_pre_stamp_case_pks(
            cases, cutoff, organization_id=environment.organization_id
        )
        origin_filter = Q(created_at__lte=cutoff)
        if pre_stamp_pks:
            origin_filter |= Q(pk__in=pre_stamp_pks)
        origins = cases.filter(origin_filter)
        # An added case repeating such an origin re-imports what was exposed, however
        # late it was made: the same source (an Observe session or call by its project,
        # a dataset row by its dataset; evidence_import._source_key) or the same
        # non-blank conversation digest. A source id alone never matches, and a
        # transcript has no source, only its digest.
        kind = EvidenceImport.SourceKind
        observed = origins.exclude(
            evidence_import__source_kind__in=(kind.TRANSCRIPT, kind.DATASET)
        )
        same_observe_source = observed.filter(
            evidence_import__source_kind=OuterRef("evidence_import__source_kind"),
            evidence_import__project_id=OuterRef("evidence_import__project_id"),
            source_id=OuterRef("source_id"),
        )
        same_dataset_row = origins.filter(
            evidence_import__source_kind=kind.DATASET,
            evidence_import__dataset_id=OuterRef("evidence_import__dataset_id"),
            source_id=OuterRef("source_id"),
        )
        digests = origins.exclude(content_digest="").values("content_digest")
        exposed_cases = (
            cases.filter(status=EvidenceImportCase.Status.ADDED)
            .alias(
                same_source=Exists(same_observe_source),
                same_row=Exists(same_dataset_row),
            )
            .filter(
                Q(pk__in=origins.values("pk"))
                | Q(same_source=True)
                | Q(same_row=True)
                | (~Q(content_digest="") & Q(content_digest__in=digests))
            )
        )
        # An evidence add names the proposal folder in the suite document. Its
        # immutable member keeps that folder and points to the actual registration,
        # even when pairing derived a different key or a later edit moved the folder.
        # Members of every suite version count, not only the current one's.
        folders = exposed_cases.annotate(
            folder=Concat(Value("scenarios/"), "scenario_key")
        )
        exposed = (
            HarnessSuiteMember._base_manager.using(DEFAULT_DB_ALIAS)
            .filter(scenario__job_id=environment.pk, scenario__scenario_key__in=unread)
            .alias(proposal_folder=KT("content__folder"))
            .filter(
                Q(proposal_folder__in=folders.values("folder"))
                # Retain the conservative same-key check for records without a folder.
                | Q(scenario_key__in=exposed_cases.values("scenario_key"))
            )
            .values_list("scenario__scenario_key", flat=True)
            .distinct()
        )
        unread.difference_update(exposed)
    return sorted(unread)


def _unread_selection(environment: HostedHarnessJob) -> tuple[HeldBack, list[str]]:
    # held_back refuses a corrupt set (held_back_invalid), never resamples it.
    chosen = ensure_held_back(environment)
    if chosen is not None:
        # Off-roster cases stay hidden for future locks, but can't verify this one.
        candidates = set(chosen.scenario_keys)
        if chosen.locked_version_id is not None:
            candidates.intersection_update(
                locked_version_splits(chosen.locked_version_id).test_keys
            )
        candidates.difference_update(chosen.read_keys)
        candidates.difference_update(
            _pair_excluded_keys(environment, chosen.suite_version_id)
        )
        # Join through the member FK: a new suite/member can still contain an old row.
        rows = dict(
            HarnessSuiteMember.no_workspace_objects.using(DEFAULT_DB_ALIAS)
            .filter(
                suite_version_id=chosen.suite_version_id,
                scenario_key__in=candidates,
            )
            .values_list("scenario_key", "scenario__created_at")
        )
        if rows:
            metadata = environment.payload["metadata"]
            if FULL_SCOPE_READ_AT not in metadata:
                return chosen, sorted(rows)
            stamp = _read_time(metadata[FULL_SCOPE_READ_AT])
            if stamp is not None and (unread := _after_stamp(environment, rows, stamp)):
                return chosen, unread
            raise HostedHarnessError(
                "held_back_empty",
                "Every eligible held-back case counts as read because an agent "
                "session with full access used this organization, so there is nothing "
                "unread left to verify against.",
                status_code=409,
            )
    raise HostedHarnessError(
        "held_back_empty",
        "this environment's scenarios include no held-back case to verify on",
        status_code=409,
    )


def start_verify(
    environment: HostedHarnessJob, *, agent_version_id: UUID, trials: int
) -> HostedHarnessJob:
    """Run ``agent_version_id`` on the held-back cases of the default suite, pinned to
    that suite. A live verify or a completed verify with at least one measured execution
    is final: asking again returns it, whatever its trials, so the held-back cases cannot
    be sampled twice. After one that failed, was canceled, or completed with zero
    measured executions (up to the retry cap), asking again starts a new one.

    The advisory lock and ``version_verify`` keep a repeated request to one verify;
    the idempotency key is unique per verify, so no run a caller names can stand in
    for one."""
    with force_primary():
        if (existing := version_verify(environment, agent_version_id)) is not None:
            if not _is_unmeasured_completed_verify(
                existing, environment=environment, agent_version_id=agent_version_id
            ):
                return existing
        environment.refresh_from_db(
            using=DEFAULT_DB_ALIAS,
            fields=["payload", "suite_version", "environment_version"],
        )
        _unread_selection(environment)
    # Outside the transaction: the check may call the usage service.
    require_harness_call_usage(environment)
    # Scenario creation times, membership and lock splits must be as fresh as the
    # locked environment, including inside the helpers that carry its sampled set.
    with force_primary(), transaction.atomic(using=DEFAULT_DB_ALIAS):
        # Acquire environment-level budget lock before the per-version lock so
        # concurrent verifies across different versions cannot race past the
        # rolling 24-hour cap and lock ordering stays deadlock-free.
        advisory_xact_lock(f"harness-verify-budget:{environment.id}")
        # Same-version verifies take turns, so a concurrent one finds the first.
        advisory_xact_lock(f"harness-verify:{environment.id}:{agent_version_id}")
        if (existing := version_verify(environment, agent_version_id)) is not None:
            if not _is_unmeasured_completed_verify(
                existing, environment=environment, agent_version_id=agent_version_id
            ):
                return existing
            existing.state = HostedHarnessJob.State.FAILED
            existing.failure = {
                **(existing.failure or {}),
                "code": "nothing_measured",
                "message": "Verify finished without deciding any held-back trial.",
            }
            existing.save(update_fields=["state", "failure", "updated_at"])
        daily_limit = _verify_daily_limit()
        budget_used = _verify_budget_used(environment) if daily_limit > 0 else 0
        if daily_limit > 0 and budget_used >= daily_limit:
            raise HostedHarnessError(
                "verify_budget_exceeded",
                (
                    f"This environment reached its limit of {daily_limit} "
                    "held-back verifies in the last 24 hours. Wait for the "
                    "window to roll over before verifying another agent version."
                ),
                status_code=429,
            )
        # A dispatch can have committed after the caller loaded its environment,
        # including during the usage check. Serialize the final pick with the mark.
        environment = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            pk=environment.pk
        )
        chosen, cases = _unread_selection(environment)
        unread_cases = set(cases)
        # Fewer trials keep every held-back case inside a run's execution cap; when
        # even one trial per case exceeds the cap, freeze a deterministic sample of
        # ``cap`` cases (seeded by environment so every version checks the same subset)
        # and record the full held-back count in run metadata.
        cap = max_executions_per_run()
        held_back_total = len(cases)
        if held_back_total > cap:
            cases = _pick(f"{environment.id}:verify-cap", cases, cap)
            trials = 1
        else:
            trials = max(1, min(trials, cap // held_back_total))
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=cases,
            trials=trials,
            idempotency_key=f"verify:{agent_version_id}:{uuid4().hex}",
            picks=VersionPicks(
                agent_version_id=agent_version_id,
                suite_version_id=chosen.suite_version_id,
            ),
            verify=True,
            apply_policy=False,
        )
        if created:
            extra_meta: dict[str, Any] = {}
            if daily_limit > 0:
                extra_meta[VERIFY_BUDGET_USED_KEY] = budget_used + 1
                extra_meta[VERIFY_BUDGET_LIMIT_KEY] = daily_limit
            if chosen.locked_version_id is not None:
                # The verify result says the cases were the lock's test split, and
                # how many cases it left out for either kind of agent read.
                test_keys = locked_version_splits(chosen.locked_version_id).test_keys
                extra_meta[VERIFY_LOCKED_VERSION_KEY] = str(chosen.locked_version_id)
                extra_meta[VERIFY_READ_LEFT_OUT_KEY] = len(
                    test_keys.difference(unread_cases)
                )
            if held_back_total > len(cases):
                extra_meta[VERIFY_HELD_BACK_TOTAL_KEY] = held_back_total
            if extra_meta:
                metadata = {**run.payload["metadata"], **extra_meta}
                run.payload = {**run.payload, "metadata": metadata}
                run.save(update_fields=["payload", "updated_at"])
            transaction.on_commit(lambda: _dispatch(run))
    return run


def _dispatch(run: HostedHarnessJob) -> None:
    """Start the verify run's workflow; if it cannot start, the run fails at once instead
    of waiting queued for a workflow that will never come."""

    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            public_base_url(),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except HostedHarnessError as exc:
        fail_unscheduled_run(run, exc.message, code=exc.code)
    except Exception:
        logger.exception("harness_verify_dispatch_failed", run=str(run.id))
        fail_unscheduled_run(run, "the verify run could not be scheduled")
