"""Read-only Epoch context projection for live run snapshots."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import TypedDict

from simulate.constants.live_view import LiveEpochStep
from simulate.models import AgentFixIssueJob, AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import FixStep
from simulate.selectors.agent_fix import (
    VARIATIONS_LABEL,
    fix_lineage,
    is_outside_attempt,
)
from simulate.selectors.agent_fix_issue import live_issue
from simulate.selectors.agent_fix_verify import is_verify_change

_BASELINE_LABEL_RE = re.compile(r"^baseline(?:$|-)")
_CANDIDATE_LABEL_RE = re.compile(r"^c\d+(?:$|-)")
_VERIFY_LABEL_RE = re.compile(r"^verify(?:$|-)")
_VERIFY_LABEL_TOKENS = ("finalist", "held-back", "held_back", "must-pass", "must_pass")


class LiveRunEpoch(TypedDict):
    fix_run_id: str
    issue_id: str | None
    step: str
    url: str


def live_epoch_url(fix_run: AgentFixRun) -> str:
    """Build the app-relative path to the Epoch progress page."""
    return (
        f"/dashboard/simulate/environments/{fix_run.environment_id}"
        f"/improvements/{fix_run.id}"
    )


def resolve_live_epoch_step(
    fix_run: AgentFixRun,
    *,
    fix_label: str = "",
) -> LiveEpochStep:
    """Resolve a check run's Epoch step from its label first, falling back to parent fix_run."""
    label_step = _step_from_fix_label(fix_label)
    if label_step is not None:
        return label_step

    normalized_step = (fix_run.step or "").strip().lower()
    normalized_stage = (fix_run.stage or "").strip().lower()

    if normalized_step == FixStep.VARIATIONS.value:
        return LiveEpochStep.VARIATIONS
    if normalized_step == FixStep.REPRODUCE.value:
        return LiveEpochStep.REPRODUCE
    if normalized_step == LiveEpochStep.DIAGNOSE.value:
        return LiveEpochStep.DIAGNOSE
    if normalized_step == FixStep.VERIFY.value:
        return LiveEpochStep.VERIFY
    if normalized_step == FixStep.SEARCH.value:
        if _is_diagnosing(fix_run, normalized_stage):
            return LiveEpochStep.DIAGNOSE
        return LiveEpochStep.SEARCH

    if normalized_step == FixStep.DONE.value:
        return LiveEpochStep.VERIFY

    stage_step = _step_from_stage(fix_run, normalized_stage)
    if stage_step is not None:
        return stage_step

    if is_verify_change(fix_run):
        return LiveEpochStep.VERIFY
    request_payload = fix_run.request if isinstance(fix_run.request, Mapping) else {}
    if request_payload.get("variations_pending"):
        return LiveEpochStep.VARIATIONS
    return LiveEpochStep.REPRODUCE


def resolve_live_epoch(job: HostedHarnessJob | None) -> LiveRunEpoch | None:
    """Resolve strictly read-only run.epoch context from a HostedHarnessJob fix_run FK."""
    if job is None or job.fix_run_id is None:
        return None
    fix_run = _load_fix_run(job)
    if fix_run is None:
        return None
    step = resolve_live_epoch_step(fix_run, fix_label=job.fix_label or "")
    return {
        "fix_run_id": str(fix_run.id),
        "issue_id": _resolve_issue_id(fix_run),
        "step": step.value,
        "url": live_epoch_url(fix_run),
    }


def invalidate_live_snapshots_for_fix_run(
    fix_run_id: uuid.UUID | str | None,
) -> None:
    """Invalidate cached live snapshots for check runs belonging to an AgentFixRun."""
    if fix_run_id is None:
        return
    try:
        normalized_fix_run_id = (
            uuid.UUID(fix_run_id) if isinstance(fix_run_id, str) else fix_run_id
        )
    except ValueError:
        return
    from simulate.selectors.live_run import invalidate_live_run_snapshot

    execution_ids = list(
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run_id=normalized_fix_run_id,
            test_execution_id__isnull=False,
        ).values_list("test_execution_id", flat=True)
    )
    for execution_id in execution_ids:
        invalidate_live_run_snapshot(execution_id)


def _load_fix_run(job: HostedHarnessJob) -> AgentFixRun | None:
    fix_run_id = job.fix_run_id
    if fix_run_id is None:
        return None
    if "fix_run" in job._state.fields_cache:
        cached = job._state.fields_cache["fix_run"]
        if not isinstance(cached, AgentFixRun) or cached.deleted:
            return None
        fix_run: AgentFixRun | None = cached
    else:
        fix_run = (
            AgentFixRun.no_workspace_objects.select_related(
                "issue_job__evidence_import__source_issue",
            )
            .filter(id=fix_run_id)
            .first()
        )
    if fix_run is None:
        return None
    if (
        job.organization_id is not None
        and fix_run.organization_id != job.organization_id
    ):
        return None
    return fix_run


def _resolve_issue_id(fix_run: AgentFixRun) -> str | None:
    issue_job = _load_issue_job(fix_run)
    if issue_job is None or issue_job.deleted:
        return None
    evidence_import = issue_job.evidence_import
    if evidence_import is None or evidence_import.deleted:
        return None
    source_issue = evidence_import.source_issue
    if source_issue is None:
        return None
    resolved_issue = live_issue(source_issue)
    if resolved_issue is None:
        return None
    cluster_id = (resolved_issue.cluster_id or "").strip()
    return cluster_id or None


def _load_issue_job(fix_run: AgentFixRun) -> AgentFixIssueJob | None:
    issue_job: AgentFixIssueJob | None = None
    if "issue_job" in fix_run._state.fields_cache:
        cached = fix_run._state.fields_cache["issue_job"]
        if isinstance(cached, AgentFixIssueJob) and not cached.deleted:
            issue_job = cached
    else:
        issue_job = (
            AgentFixIssueJob.no_workspace_objects.select_related(
                "evidence_import__source_issue",
            )
            .filter(fix_run_id=fix_run.id)
            .first()
        )

    if issue_job is not None:
        return issue_job
    if fix_run.retried_from_id is None and fix_run.attempt_of_id is None:
        return None

    lineage = fix_lineage(fix_run)
    root_fix_run_id = lineage[-1] if lineage else fix_run.id
    if root_fix_run_id == fix_run.id:
        return None
    root_issue_job = (
        AgentFixIssueJob.no_workspace_objects.select_related(
            "evidence_import__source_issue",
        )
        .filter(fix_run_id=root_fix_run_id)
        .first()
    )
    return root_issue_job if isinstance(root_issue_job, AgentFixIssueJob) else None


def _can_diagnose(fix_run: AgentFixRun) -> bool:
    if is_outside_attempt(fix_run) or is_verify_change(fix_run):
        return False
    if fix_run.diagnosis is not None:
        return False
    return not fix_run.candidates.exists()


def _is_diagnosing(fix_run: AgentFixRun, normalized_stage: str) -> bool:
    # The improvement engine reports Diagnose under step="search" before any
    # diagnosis or candidate has landed (mirrors fixRunView.js stageOf).
    if not normalized_stage.startswith("diagnos"):
        return False
    return _can_diagnose(fix_run)


def _step_from_stage(
    fix_run: AgentFixRun,
    normalized_stage: str,
) -> LiveEpochStep | None:
    if not normalized_stage:
        return None
    if normalized_stage.startswith("variation"):
        return LiveEpochStep.VARIATIONS
    if normalized_stage.startswith(("reproduce", "baseline")):
        return LiveEpochStep.REPRODUCE
    if normalized_stage.startswith("diagnos"):
        return (
            LiveEpochStep.DIAGNOSE if _can_diagnose(fix_run) else LiveEpochStep.SEARCH
        )
    if normalized_stage.startswith(
        ("verify", "finalist", "held-back", "held_back", "select")
    ):
        return LiveEpochStep.VERIFY
    if normalized_stage.startswith(
        ("search", "propose", "screen", "coding", "judging")
    ):
        return LiveEpochStep.SEARCH
    return None


def _step_from_fix_label(fix_label: str) -> LiveEpochStep | None:
    normalized_label = (fix_label or "").strip().lower()
    if not normalized_label:
        return None
    if normalized_label == VARIATIONS_LABEL or normalized_label.startswith(
        f"{VARIATIONS_LABEL}-"
    ):
        return LiveEpochStep.VARIATIONS
    if _BASELINE_LABEL_RE.match(normalized_label):
        return LiveEpochStep.REPRODUCE
    if normalized_label.startswith("diagnos"):
        return LiveEpochStep.DIAGNOSE
    if _VERIFY_LABEL_RE.match(normalized_label) or any(
        token in normalized_label for token in _VERIFY_LABEL_TOKENS
    ):
        return LiveEpochStep.VERIFY
    if _CANDIDATE_LABEL_RE.match(normalized_label):
        return LiveEpochStep.SEARCH
    return None


__all__ = [
    "LiveRunEpoch",
    "invalidate_live_snapshots_for_fix_run",
    "live_epoch_url",
    "resolve_live_epoch",
    "resolve_live_epoch_step",
]
