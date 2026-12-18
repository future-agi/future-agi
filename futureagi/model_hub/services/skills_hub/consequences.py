"""Record what happened after production and protected skill label moves.

A move is enrolled when it is written, under the skill lock, if its label is
production or protected at that moment. Later policy changes neither drop nor
add moves. A scheduled job reads the same runtime evidence as the comparison
projection and applies the one shared verdict rule (`regression_verdict`). An
outcome is written only when that rule has enough evidence: some agent meets
MIN_TRACES on both sides (and MIN_EVALUATED for evaluation metrics), or the
window has closed. A failed read never produces an outcome; it backs off to a
capped interval and keeps retrying while the move is inside the lookback. Held
and insufficient-evidence outcomes need every project in the workspace to have
been read. A workspace with more projects than one tick reads is scanned over
several ticks: each tick resumes after the last project read, on the clock the
scan started with, and adds to the scan's combined counts. A settled outcome is
never rewritten.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillLabelConsequence,
    HubSkillLabelEvent,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.types import SkillScope

logger = logging.getLogger(__name__)

# The comparison and move-card default window, so the recorded outcome matches
# what the card shows for the same move.
CONSEQUENCE_WINDOW_HOURS = 24
LOOKBACK = timedelta(days=8)
OPEN_RECHECK = timedelta(hours=1)
FIRST_BACKOFF = timedelta(minutes=15)
MAX_BACKOFF = timedelta(hours=6)
# How long one tick may spend reading; the activity's own limit is 120 s.
# A move is not started with less than BATCH_RESERVE seconds left, and a move
# stops reading project batches at the tick deadline.
TICK_BUDGET_SECONDS = 90
BATCH_RESERVE_SECONDS = 10
COVERAGE_INCOMPLETE = "coverage_incomplete"

Outcome = HubSkillLabelConsequence.Outcome

_COMPLETE_OUTCOMES = {
    "worse": Outcome.REGRESSED,
    "better": Outcome.HELD,
    "no_change": Outcome.HELD,
    "not_enough_data": Outcome.INSUFFICIENT_EVIDENCE,
}


def consequence_outcome(verdict: str, *, complete: bool) -> str | None:
    """Map a shared verdict to a recorded outcome, or None while still watching.

    `worse_so_far` already required eligible agents on both sides, so an open
    window can settle early as regressed. `watching` never settles.
    """
    if complete:
        outcome = _COMPLETE_OUTCOMES.get(verdict)
    else:
        outcome = Outcome.REGRESSED if verdict == "worse_so_far" else None
    return str(outcome) if outcome is not None else None


def trigger_summary(trigger: dict | None) -> dict | None:
    """The metric kind and agent count only.

    Per-agent keys carry project ids and service and agent names, and their
    values are project telemetry. Project access can change after a move, so
    the durable outcome keeps none of it; evaluation metrics drop their config
    id for the same reason. Live comparisons still show the per-agent detail
    under current project access.
    """
    if not trigger:
        return None
    metric = str(trigger.get("metric") or "")
    return {
        "metric": "eval" if metric.startswith("eval:") else metric,
        "agents": int(trigger.get("agents") or 0),
    }


def settled_payload(row: HubSkillLabelConsequence | None) -> dict | None:
    if row is None or row.outcome is None:
        return None
    return {
        "outcome": row.outcome,
        "verdict": row.verdict,
        "window_hours": row.window_hours,
        "window_complete": row.window_complete,
        "trigger": trigger_summary(row.trigger),
        "evidence": _evidence(row.evidence or {}),
        "evaluated_at": row.evaluated_at,
    }


def consequence_payload(event: HubSkillLabelEvent | None) -> dict | None:
    """The settled consequence of one move, or None. Pending rows stay private."""
    if event is None:
        return None
    # A reverse one-to-one with no row raises a subclass of AttributeError.
    return settled_payload(getattr(event, "consequence", None))


def _json_safe(value):
    def convert(item):
        if isinstance(item, Decimal):
            return float(item)
        return str(item)

    return json.loads(json.dumps(value, default=convert))


def _evidence(verdict: dict) -> dict:
    evidence: dict = _json_safe(
        {
            "before_traces": verdict.get("before_traces", 0),
            "after_traces": verdict.get("after_traces", 0),
            "agents": verdict.get("agents", 0),
            "truncated": bool(verdict.get("truncated", False)),
        }
    )
    return evidence


def is_watched_label(skill: HubSkill, label: str) -> bool:
    return label == "production" or label in (skill.protected_label_names or [])


def enrol_move_locked(
    *, skill: HubSkill, event: HubSkillLabelEvent
) -> HubSkillLabelConsequence | None:
    """Start watching a move the caller just wrote under the skill lock.

    Whether the move is watched is decided here, from the protection policy in
    force when it was written. First assignments have no earlier version to
    judge against and removals have no new version, so neither is watched. The
    new row is due at once and shares one queue with retries.
    """
    if (
        skill.kind != HubSkill.Kind.SKILL
        or event.from_version is None
        or event.to_version is None
        or not is_watched_label(skill, event.label)
    ):
        return None
    return HubSkillLabelConsequence.objects.create(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        label_event=event,
        window_hours=CONSEQUENCE_WINDOW_HOURS,
        next_attempt_at=event.created_at,
    )


def due_moves(now, *, limit: int) -> list[HubSkillLabelEvent]:
    """Enrolled recent moves with no settled outcome whose next read is due.

    Every condition is applied in the database before the limit, so moves that
    were never enrolled cannot crowd out due ones. New moves and retries are
    ordered together by when they became due.
    """
    rows = (
        HubSkillLabelConsequence.objects.filter(
            outcome__isnull=True,
            abandoned_at__isnull=True,
            next_attempt_at__lte=now,
            label_event__created_at__gte=now - LOOKBACK,
            label_event__created_at__lte=now,
            label_event__skill__kind=HubSkill.Kind.SKILL,
            label_event__skill__deleted=False,
        )
        .select_related("label_event__skill")
        .order_by("next_attempt_at", "id")[:limit]
    )
    return [row.label_event for row in rows]


def _locked_row(event: HubSkillLabelEvent) -> HubSkillLabelConsequence:
    skill = event.skill
    row, _ = HubSkillLabelConsequence.objects.select_for_update().get_or_create(
        label_event=event,
        defaults={
            "organization_id": skill.organization_id,
            "workspace_id": skill.workspace_id,
            "window_hours": CONSEQUENCE_WINDOW_HOURS,
        },
    )
    return row


def _scan_of(event: HubSkillLabelEvent) -> dict:
    """The stored in-progress scan for this move, or {}."""
    row = (
        HubSkillLabelConsequence.objects.filter(label_event=event)
        .values_list("scan", flat=True)
        .first()
    )
    return dict(row or {})


def _scan_clock(scan: dict, now):
    """The clock a resumed scan is pinned to, so its evidence window is fixed."""
    try:
        pinned = datetime.fromisoformat(scan["as_of"])
    except (KeyError, TypeError, ValueError):
        return None
    if pinned.utcoffset() is None or pinned > now:
        return None
    return pinned


def settle(
    event: HubSkillLabelEvent,
    outcome: str,
    verdict: dict,
    *,
    now,
    expected_scan: dict | None = None,
) -> bool:
    """Write the outcome once. Returns False when another run already settled it.

    With `expected_scan`, the outcome is written only while the stored scan is
    still the one this run resumed, so overlapping runs never combine twice.
    """
    with transaction.atomic():
        row = _locked_row(event)
        if row.outcome is not None:
            return False
        if expected_scan is not None and (row.scan or {}) != expected_scan:
            return False
        row.outcome = outcome
        row.verdict = verdict["verdict"]
        row.trigger = _json_safe(trigger_summary(verdict.get("trigger")))
        row.evidence = _evidence(verdict)
        row.window_hours = CONSEQUENCE_WINDOW_HOURS
        row.window_complete = bool(verdict["complete"])
        row.evaluated_at = now
        row.next_attempt_at = None
        row.last_error_code = ""
        row.scan = {}
        row.save()
        return True


def _record_progress(
    event: HubSkillLabelEvent, verdict: dict, *, now, as_of, expected_scan: dict
) -> bool:
    """Keep an unfinished scan: its pinned clock, cursor and combined counts.

    The move stays due, so the next tick resumes after the stored cursor. The
    write applies only if the stored scan is still the one this run resumed.
    """
    with transaction.atomic():
        row = _locked_row(event)
        if row.outcome is not None or (row.scan or {}) != expected_scan:
            return False
        row.scan = _json_safe(
            {
                "as_of": as_of.isoformat(),
                "after": verdict["after_project"],
                "counts": verdict["counts"],
            }
        )
        row.next_attempt_at = now
        row.verdict = verdict["verdict"]
        row.window_complete = bool(verdict.get("complete"))
        row.evidence = _evidence(verdict)
        row.attempts = 0
        row.last_error_code = COVERAGE_INCOMPLETE
        row.save()
        return True


def _record_pending(
    event: HubSkillLabelEvent,
    verdict: dict,
    *,
    now,
    incomplete: bool = False,
    expected_scan: dict | None = None,
) -> None:
    """Keep watching; `incomplete` means not every project could be read.

    The finished scan is cleared, so the next read starts a fresh one.
    """
    with transaction.atomic():
        row = _locked_row(event)
        if row.outcome is not None:
            return
        if expected_scan is not None and (row.scan or {}) != expected_scan:
            return
        row.scan = {}
        recheck = now + OPEN_RECHECK
        ends_at = verdict.get("ends_at")
        row.next_attempt_at = (
            min(recheck, ends_at)
            if ends_at and not verdict.get("complete")
            else recheck
        )
        row.verdict = verdict["verdict"]
        row.window_complete = bool(verdict.get("complete"))
        row.evidence = _evidence(verdict)
        row.attempts = 0
        row.last_error_code = COVERAGE_INCOMPLETE if incomplete else ""
        row.save()


def _record_failure(event: HubSkillLabelEvent, *, now, code: str) -> None:
    """Back off after a failed read, up to MAX_BACKOFF between tries.

    A failed read is never final: the move stays due at the capped interval
    until it leaves the lookback, so it settles once telemetry recovers.
    `attempts` and `last_error_code` show a move that keeps failing.
    """
    with transaction.atomic():
        row = _locked_row(event)
        if row.outcome is not None:
            return
        row.attempts += 1
        row.last_error_code = code[:64]
        # Cap the exponent too, so a long outage never builds a huge number.
        row.next_attempt_at = now + min(
            FIRST_BACKOFF * (2 ** min(row.attempts - 1, 10)), MAX_BACKOFF
        )
        row.save()


def _abandon(event: HubSkillLabelEvent, *, now, code: str) -> None:
    with transaction.atomic():
        row = _locked_row(event)
        if row.outcome is not None:
            return
        row.last_error_code = code
        row.abandoned_at = now
        row.save()


def evaluate_due_consequences(
    *, batch_size: int = 20, now=None, budget_seconds: float = TICK_BUDGET_SECONDS
) -> dict:
    if not getattr(settings, "SKILLS_LABEL_CONSEQUENCES_ENABLED", False):
        return {"enabled": False}
    from model_hub.services.skills_hub import runtime_api

    now = now or timezone.now()
    deadline = monotonic() + budget_seconds
    result = {
        "enabled": True,
        "examined": 0,
        "recorded": 0,
        "pending": 0,
        "incomplete": 0,
        "failed": 0,
        "abandoned": 0,
        "deferred": 0,
    }
    moves = due_moves(now, limit=min(max(batch_size, 1), 100))
    for index, event in enumerate(moves):
        if deadline - monotonic() < BATCH_RESERVE_SECONDS:
            # Out of time: the rest stay due and lead the next tick.
            result["deferred"] = len(moves) - index
            break
        result["examined"] += 1
        skill = event.skill
        workspace = Workspace.no_workspace_objects.filter(
            pk=skill.workspace_id,
            organization_id=skill.organization_id,
            is_active=True,
        ).first()
        if workspace is None:
            _abandon(event, now=now, code="workspace_inactive")
            result["abandoned"] += 1
            continue
        # An unfinished scan resumes after its cursor, on its pinned clock, so
        # every batch of one scan judges the same evidence window.
        scan = _scan_of(event)
        as_of = _scan_clock(scan, now)
        if as_of is None:
            scan_args = {}
            as_of = now
        else:
            scan_args = {
                "after_project": scan.get("after"),
                "counts": scan.get("counts") or {},
            }
        # The runtime read runs outside any transaction; only the row write locks.
        try:
            verdict = runtime_api.move_consequence_verdict(
                scope=SkillScope(skill.organization_id, skill.workspace_id),
                workspace=workspace,
                resource=skill,
                event=event,
                now=as_of,
                window_hours=CONSEQUENCE_WINDOW_HOURS,
                deadline=deadline,
                **scan_args,
            )
        except SkillsHubError as exc:
            result["failed"] += 1
            _record_failure(event, now=now, code=exc.code)
            continue
        except Exception as exc:  # noqa: BLE001 - per-event boundary
            # Identifiers and the exception class only; never telemetry values.
            logger.warning(
                "Skill label consequence read failed",
                extra={
                    "label_event_id": str(event.pk),
                    "error_class": type(exc).__name__,
                },
            )
            result["failed"] += 1
            _record_failure(event, now=now, code="runtime_error")
            continue
        outcome = consequence_outcome(verdict["verdict"], complete=verdict["complete"])
        if outcome == Outcome.REGRESSED:
            # A regression among the projects read so far is real.
            if settle(event, outcome, verdict, now=now, expected_scan=scan):
                result["recorded"] += 1
        elif verdict.get("finished") is False:
            # Held or insufficient evidence needs every project: keep the
            # cursor and counts, and read the rest on the next tick.
            _record_progress(event, verdict, now=now, as_of=as_of, expected_scan=scan)
            result["incomplete"] += 1
        elif verdict.get("truncated"):
            # Every batch ran, but a batch could not read all of its projects.
            _record_pending(
                event, verdict, now=now, incomplete=True, expected_scan=scan
            )
            result["incomplete"] += 1
        elif outcome is None:
            _record_pending(event, verdict, now=now, expected_scan=scan)
            result["pending"] += 1
        elif settle(event, outcome, verdict, now=now, expected_scan=scan):
            result["recorded"] += 1
    return result
