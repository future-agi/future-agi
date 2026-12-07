"""Hold back a third of an environment's scenarios from a coding agent, or its lock's
test split on a locked default pair, and verify an agent version on them in a run the
user's reads never show."""

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import structlog
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Concat, Now
from django.utils import timezone

from simulate.authentication import CodingAgentNeedsSuiteVersion
from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import HELD_BACK_SHARE
from simulate.selectors.agent_environments import environment_jobs
from simulate.selectors.held_back import (
    VERIFY_LOCKED_VERSION_KEY,
    VERIFY_READ_LEFT_OUT_KEY,
    HeldBack,
    held_back,
    version_verify,
)
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.harness_versioning.locked_versions import (
    LockedVersionSplits,
    locked_version_splits,
    pair_locked_version,
)
from simulate.services.harness_versioning.read import version_not_found
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
)
from simulate.temporal.client import start_hosted_harness_gateway_workflow
from tfc.routers import force_primary

logger = structlog.get_logger(__name__)

# Scenario created_at uses the application clock; the read stamp uses the DB clock.
# A row dated slightly after a read might already have existed when it was served.
READ_STAMP_MARGIN = timedelta(minutes=10)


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
    if not _behind(chosen, environment.suite_version_id, _pair_lock(environment)):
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
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        before = held_back(locked)
        chosen = _next(locked, before, _pair_lock(locked), shown, read=read)
        if chosen is not None and chosen != before:
            _save_held_back(locked, chosen)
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


def mark_full_scope_read(organization_id: UUID) -> None:
    """Stamp every reachable set, even before sampling or promoting a suite."""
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
            metadata = locked.payload.get("metadata", {})
            if not isinstance(metadata, dict):
                logger.warning(
                    "malformed_environment_metadata", environment=str(locked.pk)
                )
                metadata = {}
            stored = metadata.get(HELD_BACK_METADATA_KEY)
            if HELD_BACK_METADATA_KEY in metadata and not (
                isinstance(stored, dict)
                and isinstance(stored.get("suite_version_id"), str)
                and isinstance(stored.get("scenario_keys"), list)
            ):
                logger.warning(
                    "malformed_held_back_metadata", environment=str(locked.pk)
                )
            # Don't deserialize the set, even if present. Old caller-supplied
            # fields cannot prevent this row or another from receiving its stamp.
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
    lock: LockedVersionSplits | None,
    shown: frozenset[str],
    *,
    read: bool,
) -> HeldBack | None:
    """The set ``_stored`` stores in place of ``chosen``: carried to the environment's
    default suite or its pair's ``lock`` when behind, with ``shown`` among its seen
    cases, and on a coding agent's call (``read``) every seen case marked read. Reads
    the database only; stores nothing."""
    if _behind(chosen, environment.suite_version_id, lock):
        chosen = (
            _carried(environment, chosen, shown)
            if lock is None
            else _test_split(chosen, lock, shown)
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


def _behind(
    chosen: HeldBack | None,
    suite_version_id: UUID | None,
    lock: LockedVersionSplits | None,
) -> bool:
    """Whether the set is still to be chosen from, or carried to, the default suite,
    or the default pair's lock changed since it was chosen."""
    return suite_version_id is not None and (
        chosen is None
        or chosen.suite_version_id != suite_version_id
        or chosen.locked_version_id != (lock.id if lock is not None else None)
    )


def _suite_keys(suite_version_id: UUID) -> list[str]:
    return list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_version_id
        ).values_list("scenario_key", flat=True)
    )


def _carried(
    environment: HostedHarnessJob,
    chosen: HeldBack | None,
    shown: frozenset[str] = frozenset(),
) -> HeldBack:
    """The held-back cases for the environment's default suite. A case held back stays
    held back, even once a suite drops it. A case of any suite the set was carried to,
    or one ``shown`` to a coding agent, stays shown, even when a revert brings it back.
    Only new cases can fill the remaining share of all cases encountered so far."""
    held = set(chosen.scenario_keys) if chosen is not None else set()
    seen = (set(chosen.seen_keys) if chosen is not None else set()).union(shown - held)
    keys = _suite_keys(environment.suite_version_id)
    new = [key for key in keys if key not in held and key not in seen]
    target = round(len(held.union(seen, new)) / HELD_BACK_SHARE)
    held.update(_pick(str(environment.id), new, max(0, target - len(held))))
    return HeldBack(
        suite_version_id=environment.suite_version_id,
        scenario_keys=tuple(sorted(held)),
        seen_keys=tuple(sorted(seen.union(keys) - held)),
        read_keys=chosen.read_keys if chosen is not None else (),
        locked_version_id=None,
    )


def _test_split(
    chosen: HeldBack | None, lock: LockedVersionSplits, shown: frozenset[str]
) -> HeldBack:
    """The held-back cases on a locked default pair: the lock's test split, so a verify
    proves a version only on cases its lock keeps out of training. Only a case the lock
    puts in train is released: one held back that the lock gives no split, or that the
    suite dropped, stays held back, since a later lock may test it. Every case seen so
    far, or ``shown`` now, stays seen unless the lock tests it. A case a coding agent
    already read is never held back: it stays seen, and a verify leaves it out. The
    lock is the default pair's, so its suite is the default suite."""
    before = set(chosen.scenario_keys) if chosen is not None else set()
    seen = set(chosen.seen_keys) if chosen is not None else set()
    read = chosen.read_keys if chosen is not None else ()
    keys = set(_suite_keys(lock.suite_version_id))
    held = (set(lock.test_keys) | (before - lock.train_keys)) - set(read)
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
        and not _behind(chosen, environment.suite_version_id, _pair_lock(environment))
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
    return _next(environment, chosen, _pair_lock(environment), frozenset(), read=True)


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
        # Any case of this environment's imports that existed by the margin, in any
        # status, deleted imports included: a full-access read could have served it.
        origins = cases.filter(created_at__lte=stamp + READ_STAMP_MARGIN)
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
    that suite. A live or completed verify is final: asking again returns it, whatever
    its trials, so the held-back cases cannot be sampled twice. After one that failed
    or was canceled, asking again starts a new one.

    The advisory lock and ``version_verify`` keep a repeated request to one verify;
    the idempotency key is unique per verify, so no run a caller names can stand in
    for one."""
    with force_primary():
        if (existing := version_verify(environment, agent_version_id)) is not None:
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
        # Same-version verifies take turns, so a concurrent one finds the first.
        advisory_xact_lock(f"harness-verify:{environment.id}:{agent_version_id}")
        if (existing := version_verify(environment, agent_version_id)) is not None:
            return existing
        # A dispatch can have committed after the caller loaded its environment,
        # including during the usage check. Serialize the final pick with the mark.
        environment = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            pk=environment.pk
        )
        chosen, cases = _unread_selection(environment)
        cap = int(getattr(settings, "HARNESS_MAX_EXECUTIONS_PER_RUN", 200))
        trials = max(1, min(trials, cap // len(cases)))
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
            if chosen.locked_version_id is not None:
                # The verify result says the cases were the lock's test split, and
                # how many cases it left out for either kind of agent read.
                test_keys = locked_version_splits(chosen.locked_version_id).test_keys
                metadata = {
                    **run.payload["metadata"],
                    VERIFY_LOCKED_VERSION_KEY: str(chosen.locked_version_id),
                    VERIFY_READ_LEFT_OUT_KEY: len(test_keys.difference(cases)),
                }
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
            str(settings.HARNESS_PUBLIC_BASE_URL).rstrip("/"),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception:
        logger.exception("harness_verify_dispatch_failed", run=str(run.id))
        _fail_unscheduled(run)


def _fail_unscheduled(run: HostedHarnessJob) -> None:
    message = "the verify run could not be scheduled"
    now = timezone.now()
    with transaction.atomic():
        marked = HostedHarnessJob.no_workspace_objects.filter(
            id=run.id, state=HostedHarnessJob.State.QUEUED
        ).update(
            state=HostedHarnessJob.State.FAILED,
            current_stage="failed",
            terminal_at=now,
            failure={
                "domain": "infrastructure",
                "stage": "queued",
                "code": "scheduler_unavailable",
                "message": message,
            },
        )
        if marked:
            TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
                status=TestExecution.ExecutionStatus.FAILED,
                completed_at=now,
                error_reason=message,
            )
