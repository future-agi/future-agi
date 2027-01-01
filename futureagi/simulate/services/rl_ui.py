"""Read services for the RL training UI (support, scenarios, pass rules, attempts, logs)."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Count, Func, IntegerField, Q

from simulate.models import (
    CallLogEntry,
    ChatMessageModel,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.services import (
    call_evidence,
    rl_built,
    rl_credits,
    rl_evaluations,
    rl_harness,
    rl_runs,
    rl_sessions,
    rl_ui_runs,
    sandbox_logs,
)
from simulate.services.harness_environment import environment_sub_goals
from simulate.services.harness_versioning.locked_versions import locked_version_splits
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import redact_log_text

logger = structlog.get_logger(__name__)


def _not_locked() -> HostedHarnessError:
    return HostedHarnessError(
        "not_locked",
        "This environment has no active lock.",
        status_code=409,
    )


def _run_not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "run_not_found",
        "No such training run.",
        status_code=404,
    )


def _attempt_not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "attempt_not_found",
        "No such attempt.",
        status_code=404,
    )


def _log_not_kept() -> HostedHarnessError:
    return HostedHarnessError(
        "log_not_kept",
        "No log kept for this attempt.",
        status_code=404,
    )


def _resolve_target(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
    # A run, its attempts and their logs stay readable after Unlock, like the run list.
    require_lock: bool = False,
) -> rl_ui_runs.UiTarget:
    return rl_ui_runs.resolve_ui_target(
        request,
        environment_id=environment_id,
        suite_release_id=suite_release_id,
        require_lock=require_lock,
    )


def _parse_pagination(request) -> tuple[int, int]:
    return rl_ui_runs.parse_pagination(request)


def _paginate(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    return rl_ui_runs.paginate_items(items, page, page_size)


def _parse_uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class _RunFilter:
    """Parsed ``?run=`` and ``?checkpoint=`` filter over one active lock."""

    kind: str  # "all", "untagged", "hosted", "labelled"
    hosted_run: HostedHarnessJob | None = None
    training_run: Any = None
    checkpoint: str | None = None


def _resolve_run_filter(
    request,
    target: rl_ui_runs.UiTarget,
    run_ref: str | None,
    checkpoint: str | None = None,
) -> _RunFilter:
    """Resolve ``?run=<run_ref>&checkpoint=<label>`` into a scoped filter."""
    clean_ref = (run_ref or "").strip()
    clean_ckpt = (checkpoint or "").strip() or None
    if not clean_ref:
        return _RunFilter(kind="all", checkpoint=clean_ckpt)
    if clean_ref == "untagged":
        return _RunFilter(kind="untagged", checkpoint=clean_ckpt)
    if clean_ref.startswith("hr_"):
        run_id = _parse_uuid(clean_ref[3:])
        if run_id is None or target.environment is None:
            raise _run_not_found()
        hosted = rl_ui_runs.target_hosted_jobs_qs(target).filter(id=run_id).first()
        if hosted is None:
            raise _run_not_found()
        return _RunFilter(kind="hosted", hosted_run=hosted, checkpoint=clean_ckpt)
    if clean_ref.startswith("tr_"):
        run_id = _parse_uuid(clean_ref[3:])
        if run_id is None:
            raise _run_not_found()
        qs = RlTrainingRun.no_workspace_objects.filter(id=run_id)
        if target.environment is not None:
            qs = qs.filter(
                organization=target.environment.organization,
                environment=target.environment,
            )
        elif target.suite_release is not None:
            if target.organization is None or target.workspace is None:
                raise _run_not_found()
            qs = qs.filter(
                Q(suite_release=target.suite_release)
                | Q(target_key=target.run_target_key),
                organization=target.organization,
                workspace=target.workspace,
            )
        else:
            raise _run_not_found()
        training_run = qs.first()
        if training_run is None:
            raise _run_not_found()
        return _RunFilter(
            kind="labelled", training_run=training_run, checkpoint=clean_ckpt
        )
    raise _run_not_found()


def delete_run(
    request, run_ref: str, *, environment_id=None, suite_release_id=None
) -> None:
    """Hide a named training run that is not running or being tested. Its attempts, held-out results and
    credits are kept, and shown nowhere; the trainer can use the name again."""
    target = _resolve_target(
        request,
        environment_id=environment_id,
        suite_release_id=suite_release_id,
        require_lock=False,
    )
    found = _resolve_run_filter(request, target, run_ref)
    if found.kind != "labelled":
        raise HostedHarnessError(
            "run_not_deletable",
            "Only a named training run can be deleted.",
            status_code=400,
        )
    with transaction.atomic():
        # Locked so a trainer's next attempt cannot reopen it mid-delete.
        run = (
            RlTrainingRun.no_workspace_objects.select_for_update()
            .filter(id=found.training_run.id)
            .first()
        )
        if run is None:
            raise _run_not_found()
        if run.state == RlTrainingRun.State.RUNNING:
            raise HostedHarnessError(
                "run_running",
                "This training run is still running. Finish or cancel it first.",
                status_code=409,
            )
        if RlEvaluation.no_workspace_objects.filter(
            training_run=run, state__in=rl_evaluations.UNFINISHED_STATES
        ).exists():
            raise HostedHarnessError(
                "held_out_running",
                "This run's held-out test is still running. Delete the run once it ends.",
                status_code=409,
            )
        run.delete()


class _JsonbArrayLength(Func):
    function = "jsonb_array_length"
    template = (
        "CASE WHEN jsonb_typeof(%(expressions)s) = 'array' "
        "THEN jsonb_array_length(%(expressions)s) ELSE 0 END"
    )
    output_field = IntegerField()


def _base_sessions_qs(
    target: rl_ui_runs.UiTarget,
    *,
    defer_fields: tuple[str, ...] = ("moves", "first_message"),
    annotate_moves_count: bool = False,
):
    qs = rl_ui_runs.target_sessions_qs(
        target, defer_fields=defer_fields
    ).select_related("locked_version")
    if annotate_moves_count:
        qs = qs.annotate(_moves_count=_JsonbArrayLength("moves"))
    return qs


def _filtered_sessions_and_runs(
    target: rl_ui_runs.UiTarget,
    run_filter: _RunFilter,
    *,
    defer_fields: tuple[str, ...] = ("moves", "first_message"),
    annotate_moves_count: bool = False,
) -> tuple[list[RlSession], list[HostedHarnessJob]]:
    """Return outside-agent sessions and hosted-agent runs matching ``run_filter``."""
    sessions_qs = _base_sessions_qs(
        target,
        defer_fields=defer_fields,
        annotate_moves_count=annotate_moves_count,
    )
    runs_qs = rl_ui_runs.target_hosted_jobs_qs(target)

    if run_filter.kind == "untagged":
        if run_filter.checkpoint is not None:
            return [], []
        return list(sessions_qs.filter(training_run__isnull=True)), []
    if run_filter.kind == "hosted":
        if run_filter.checkpoint is not None or run_filter.hosted_run is None:
            return [], []
        return [], [run_filter.hosted_run]
    if run_filter.kind == "labelled" and run_filter.training_run is not None:
        tr_sessions = sessions_qs.filter(training_run=run_filter.training_run)
        tr_runs = runs_qs.filter(
            payload__metadata__training_run_id=str(run_filter.training_run.id)
        )
        if run_filter.checkpoint is not None:
            tr_sessions = tr_sessions.filter(checkpoint=run_filter.checkpoint)
            tr_runs = tr_runs.filter(
                payload__metadata__checkpoint=run_filter.checkpoint
            )
        return list(tr_sessions), list(tr_runs)
    if run_filter.checkpoint is not None:
        sessions_qs = sessions_qs.filter(checkpoint=run_filter.checkpoint)
        runs_qs = runs_qs.filter(payload__metadata__checkpoint=run_filter.checkpoint)
    return list(sessions_qs), list(runs_qs)


def _is_allowed_train_key(
    key: str,
    *,
    locked_version_id: uuid.UUID | None,
    target: rl_ui_runs.UiTarget,
    active_train_keys: set[str],
    lock_obj=None,
) -> bool:
    if target.suite_release is not None or locked_version_id == getattr(
        target.lock, "id", None
    ):
        if target.playable is not None and isinstance(
            target.playable.roster, rl_sessions._CorpusRosterProtocol
        ):
            return bool(target.playable.roster.get(key) == TaskSplit.TRAIN)
        return key in active_train_keys
    if lock_obj is None:
        return False
    # Read once per lock and request: after Unlock every attempt is checked here.
    roster = target.past_rosters.get(lock_obj.id)
    if roster is None:
        roster = locked_version_splits(lock_obj.id).splits
        target.past_rosters[lock_obj.id] = roster
    return roster.get(key) == TaskSplit.TRAIN


def _train_scenario_keys(target: rl_ui_runs.UiTarget) -> set[str]:
    if target.playable is None:
        return set()
    if isinstance(target.playable.roster, rl_sessions._CorpusRosterProtocol):
        return set()
    return {
        key for key, split in target.playable.roster.items() if split == TaskSplit.TRAIN
    }


def _scenario_metadata(
    target: rl_ui_runs.UiTarget, keys: Iterable[str]
) -> dict[str, tuple[str, str | None]]:
    """Return ``{scenario_key: (title, category)}`` matching the environment's Scenarios tab."""
    key_set = set(keys)
    meta: dict[str, tuple[str, str | None]] = {key: (key, None) for key in key_set}
    if not key_set:
        return meta
    if target.suite_release is not None:
        for entry in (target.suite_release.manifest or {}).get("scenarios") or []:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key") or "")
            if key in key_set:
                title = str(entry.get("name") or key)
                category = str(entry.get("use_case")) if entry.get("use_case") else None
                meta[key] = (title, category)
        return meta
    if target.environment is not None:
        regs = (
            HostedHarnessScenario.no_workspace_objects.filter(
                job=target.environment, scenario_key__in=key_set
            )
            .select_related("scenario")
            .only("scenario_key", "name", "use_case", "scenario__name")
        )
        for reg in regs:
            platform_name = getattr(reg.scenario, "name", "") or ""
            title = reg.name or platform_name or reg.scenario_key
            category = reg.use_case or None
            meta[reg.scenario_key] = (str(title), str(category) if category else None)
    return meta


def _sub_goal_metadata(target: rl_ui_runs.UiTarget) -> dict[str, dict[str, str]]:
    """Return ``{rule_name: {"what": str, "kind": "code" | "judge"}}``."""
    if target.environment is None:
        return {}
    raw = environment_sub_goals(target.environment)
    return {
        name: {
            "what": str(entry.get("what") or ""),
            "kind": "judge" if entry.get("kind") == "judge" else "code",
        }
        for name, entry in raw.items()
    }


_session_result = rl_ui_runs.session_result
_hosted_result = rl_ui_runs.hosted_result


def _session_sub_goals(
    session: RlSession,
) -> tuple[dict[str, bool | None], dict[str, str]]:
    """Extract ``(sub_goals, sub_goal_reasons)`` from an ``RlSession``."""
    obs = (session.grading or {}).get("observations") or {}
    if not isinstance(obs, Mapping):
        return {}, {}
    raw_goals = obs.get("sub_goals") or {}
    raw_reasons = obs.get("sub_goal_reasons") or {}
    goals: dict[str, bool | None] = {}
    if isinstance(raw_goals, Mapping):
        for k, v in raw_goals.items():
            if isinstance(v, bool) or v is None:
                goals[str(k)] = v
    reasons: dict[str, str] = {}
    if isinstance(raw_reasons, Mapping):
        for k, v in raw_reasons.items():
            if v is not None and str(v).strip():
                reasons[str(k)] = str(v)
    return goals, reasons


def _hosted_sub_goals(
    execution: HostedHarnessExecution,
    *,
    lock=None,
) -> tuple[dict[str, bool | None], dict[str, str]]:
    """Extract ``(sub_goals, sub_goal_reasons)`` from a hosted episode's receipt."""
    receipt = getattr(execution, "receipt", None)
    if receipt is None:
        return {}, {}
    allow_reasons = rl_sessions.allows_failure_sentences_for_lock(lock)
    body = receipt.body or {}
    goals: dict[str, bool | None] = {}
    reasons: dict[str, str] = {}
    for goal in body.get("sub_goals") or []:
        if not isinstance(goal, Mapping):
            continue
        name = goal.get("name")
        if not name or goal.get("subject") not in (None, "task"):
            continue
        held = goal.get("held")
        goals[str(name)] = held if isinstance(held, bool) else None
        if allow_reasons:
            reason = goal.get("reason")
            if reason is not None and str(reason).strip():
                reasons[str(name)] = str(reason)
    return goals, reasons


def _executions_for_runs(
    runs: list[HostedHarnessJob],
) -> list[tuple[HostedHarnessJob, HostedHarnessExecution]]:
    if not runs:
        return []
    run_by_id = {run.id: run for run in runs}
    execs = (
        HostedHarnessExecution.no_workspace_objects.filter(job_id__in=run_by_id.keys())
        .select_related("source_scenario", "receipt", "call_execution")
        .order_by("job_id", "created_at", "trial_index", "id")
    )
    return [(run_by_id[ex.job_id], ex) for ex in execs]


def _pick_most_common_sentence(sentences: list[str]) -> str | None:
    if not sentences:
        return None
    counts = Counter(sentences)
    return min(counts.items(), key=lambda item: (-item[1], item[0]))[0]


# --- 2.1 Training support ----------------------------------------------------------------


def support(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
) -> dict[str, Any]:
    """Return training support, lock summary, unserved scenarios, and held-out availability."""
    target = _resolve_target(
        request,
        environment_id=environment_id,
        suite_release_id=suite_release_id,
        require_lock=False,
    )
    if target.suite_release is not None:
        if target.playable is None:
            raise _not_locked()
        counts = target.playable.split_counts()
        policy_on, _ = rl_evaluations.held_out_gates(is_ready=True)
        is_bench = bool(target.playable.is_bench)
        catalog_meta = rl_ui_runs.catalog_metadata_for_target(target)
        return {
            "locked": True,
            "lock": {
                "label": target.suite_release.name,
                "train_tasks": counts.get(TaskSplit.TRAIN, 0),
                "test_tasks": counts.get(TaskSplit.TEST, 0),
            },
            "outside_agent": {
                "supported": True,
                "reason_code": None,
                "reason": None,
                "unserved_scenarios": {"known": False, "count": 0, "items": []},
            },
            "hosted_agent": {
                "supported": False,
                "reason_code": (
                    "bench_release_policy_only"
                    if is_bench
                    else "policy_agent_not_source"
                ),
                "reason": (
                    "Benchmark catalogue releases run outside agents only."
                    if is_bench
                    else "Ready catalogue environments run outside agents only."
                ),
            },
            "held_out": {
                "available": policy_on,
                "reason_code": None if policy_on else "setting_off",
                "reason": None
                if policy_on
                else "Held-out evaluation is turned off for this environment.",
            },
            "world_runtime": target.playable.world_runtime or None,
            "unserved": dict(target.playable.unserved or {}),
            **catalog_meta,
        }

    if target.environment is None:
        raise HostedHarnessError(
            "environment_not_found", "No such environment.", status_code=404
        )
    if target.lock is None or target.playable is None:
        outside_payload: dict[str, Any] = {
            "supported": False,
            "reason_code": "not_served",
            "reason": "Lock this environment to train an outside agent.",
            "unserved_scenarios": {"known": False, "count": 0, "items": []},
        }
        lock_payload = None
    else:
        counts = target.playable.split_counts()
        lock_payload = {
            "label": target.lock.label,
            "train_tasks": counts.get(TaskSplit.TRAIN, 0),
            "test_tasks": counts.get(TaskSplit.TEST, 0),
        }
        served = target.playable.servable
        if target.playable.built:
            known = rl_built.unserved_known(target.lock)
            raw_unserved = rl_built.unserved(target.lock) if known else {}
            items = [
                {"scenario": key, "reason": reason}
                for key, reason in sorted(raw_unserved.items())
            ]
        else:
            known = False
            items = []
        outside_payload = {
            "supported": served,
            "reason_code": None if served else "not_served",
            "reason": (
                None
                if served
                else "No sealed release or built bundle is available for this lock."
            ),
            "unserved_scenarios": {
                "known": known,
                "count": len(items),
                "items": items,
            },
        }

    try:
        rl_runs._require_eligible(target.environment)
        hosted_payload: dict[str, Any] = {
            "supported": True,
            "reason_code": None,
            "reason": None,
        }
    except HostedHarnessError as exc:
        hosted_payload = {
            "supported": False,
            "reason_code": exc.code,
            "reason": exc.message,
        }

    policy_on, hosted_on = rl_evaluations.held_out_gates(is_ready=False)
    held_out_available = (outside_payload["supported"] and policy_on) or (
        hosted_payload["supported"] and hosted_on
    )
    held_out_payload = {
        "available": held_out_available,
        "reason_code": None if held_out_available else "setting_off",
        "reason": (
            None
            if held_out_available
            else "Held-out evaluation is turned off for this environment."
        ),
    }

    catalog_meta = rl_ui_runs.catalog_metadata_for_target(target)
    return {
        "locked": target.lock is not None,
        "lock": lock_payload,
        "outside_agent": outside_payload,
        "hosted_agent": hosted_payload,
        "held_out": held_out_payload,
        "world_runtime": (
            target.playable.world_runtime or None
            if target.playable is not None
            else None
        ),
        "unserved": (
            dict(target.playable.unserved or {}) if target.playable is not None else {}
        ),
        **catalog_meta,
    }


# --- 2.4 Scenarios tab -------------------------------------------------------------------


def scenarios(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """Return paginated per-scenario pass rates, last-20 outcomes, and top failure."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    run_filter = _resolve_run_filter(
        request,
        target,
        request.query_params.get("run"),
        request.query_params.get("checkpoint"),
    )
    sessions, runs = _filtered_sessions_and_runs(
        target, run_filter, defer_fields=("moves", "first_message")
    )
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

    # Collect (opened_at_iso, passed_or_None, scored, sub_goals, reasons, playing) per scenario.
    per_scenario: dict[
        str,
        list[
            tuple[str, int | None, bool, dict[str, bool | None], dict[str, str], bool]
        ],
    ] = {key: [] for key in train_keys}
    running: Counter[str] = Counter()

    for session in sessions:
        key = session.task
        if not _is_allowed_train_key(
            key,
            locked_version_id=session.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=session.locked_version,
        ):
            continue
        result, scored, passed, _ = _session_result(session)
        playing = result == "running"
        running[key] += playing
        goals, reasons = _session_sub_goals(session) if scored else ({}, {})
        opened = session.created_at.isoformat() if session.created_at else ""
        val = (1 if passed else 0) if scored else None
        per_scenario.setdefault(key, []).append(
            (opened, val, scored, goals, reasons, playing)
        )

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if not _is_allowed_train_key(
            key,
            locked_version_id=run.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=run.locked_version,
        ):
            continue
        result, _, scored, passed, _ = _hosted_result(run, execution)
        playing = result == "running"
        running[key] += playing
        goals, reasons = (
            _hosted_sub_goals(execution, lock=run.locked_version or target.lock)
            if scored
            else ({}, {})
        )
        opened = (
            execution.created_at.isoformat()
            if getattr(execution, "created_at", None)
            else (run.created_at.isoformat() if run.created_at else "")
        )
        val = (1 if passed else 0) if scored else None
        per_scenario.setdefault(key, []).append(
            (opened, val, scored, goals, reasons, playing)
        )

    meta = _scenario_metadata(target, per_scenario.keys())
    goal_meta = _sub_goal_metadata(target)

    rows: list[dict[str, Any]] = []
    for key, entries in per_scenario.items():
        entries.sort(key=lambda item: item[0], reverse=True)
        attempts_count = len(entries)
        scored_count = sum(1 for item in entries if item[2])
        passed_count = sum(1 for item in entries if item[1] == 1)
        not_scored_count = rl_ui_runs.not_scored(
            attempts_count, scored_count, running[key]
        )
        pass_rate = rl_ui_runs.pass_rate(passed_count, scored_count)
        # An attempt still being played has no dot yet, as it is not in not_scored.
        last_20 = [item[1] for item in entries if not item[5]][:20]

        missed_counts: Counter[str] = Counter()
        missed_sentences: dict[str, list[str]] = {}
        for _, _, is_scored, goals, reasons, _ in entries:
            if not is_scored:
                continue
            for rule, held in goals.items():
                if held is False:
                    missed_counts[rule] += 1
                    sentence = reasons.get(rule)
                    if sentence:
                        missed_sentences.setdefault(rule, []).append(sentence)

        if missed_counts:
            top_rule, top_missed = min(
                missed_counts.items(), key=lambda item: (-item[1], item[0])
            )
            info = goal_meta.get(top_rule, {})
            most_common_failure = {
                "rule": top_rule,
                "what": info.get("what", ""),
                "kind": info.get("kind", "code"),
                "missed": top_missed,
                "sentence": _pick_most_common_sentence(
                    missed_sentences.get(top_rule, [])
                ),
            }
        else:
            most_common_failure = None

        title, category = meta.get(key, (key, None))
        rows.append(
            {
                "scenario": key,
                "title": title,
                "category": category,
                "attempts": attempts_count,
                "scored": scored_count,
                "passed": passed_count,
                "not_scored": not_scored_count,
                "pass_rate": pass_rate,
                "last_20": last_20,
                "most_common_failure": most_common_failure,
            }
        )

    rows.sort(
        key=lambda row: (
            row["pass_rate"] is None,
            row["pass_rate"] if row["pass_rate"] is not None else 0.0,
            row["scenario"],
        )
    )
    if page is None or page_size is None:
        parsed_page, parsed_size = _parse_pagination(request)
        page = page if page is not None else parsed_page
        page_size = page_size if page_size is not None else parsed_size
    return _paginate(rows, page, page_size)


# --- 2.5 Pass rules tab ------------------------------------------------------------------


def _aggregate_rules(
    sessions: list[RlSession],
    executions: list[tuple[HostedHarnessJob, HostedHarnessExecution]],
    train_keys: set[str],
    *,
    target: rl_ui_runs.UiTarget,
    lock=None,
) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}

    def _record(
        scenario_key: str, goals: dict[str, bool | None], reasons: dict[str, str]
    ):
        for rule, held in goals.items():
            if held is None:
                continue
            bucket = stats.setdefault(
                rule,
                {"scenarios": set(), "checked": 0, "passed": 0, "sentences": []},
            )
            bucket["scenarios"].add(scenario_key)
            bucket["checked"] += 1
            if held is True:
                bucket["passed"] += 1
            else:
                sentence = reasons.get(rule)
                if sentence:
                    bucket["sentences"].append(sentence)

    for session in sessions:
        if not _is_allowed_train_key(
            session.task,
            locked_version_id=session.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=session.locked_version,
        ):
            continue
        _, scored, _, _ = _session_result(session)
        if not scored:
            continue
        goals, reasons = _session_sub_goals(session)
        _record(session.task, goals, reasons)

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if not _is_allowed_train_key(
            key,
            locked_version_id=run.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=run.locked_version,
        ):
            continue
        _, _, scored, _, _ = _hosted_result(run, execution)
        if not scored:
            continue
        goals, reasons = _hosted_sub_goals(execution, lock=run.locked_version or lock)
        _record(key, goals, reasons)

    return stats


def pass_rules(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
) -> dict[str, Any]:
    """Return per-rule pass rates and common failure sentences across scored train attempts."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    run_filter = _resolve_run_filter(
        request,
        target,
        request.query_params.get("run"),
        request.query_params.get("checkpoint"),
    )
    sessions, runs = _filtered_sessions_and_runs(
        target, run_filter, defer_fields=("moves", "first_message")
    )
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

    stats = _aggregate_rules(
        sessions, executions, train_keys, target=target, lock=target.lock
    )
    goal_meta = _sub_goal_metadata(target)

    results: list[dict[str, Any]] = []
    for rule, bucket in stats.items():
        checked = bucket["checked"]
        passed = bucket["passed"]
        pass_rate = rl_ui_runs.pass_rate(passed, checked)
        info = goal_meta.get(rule, {})
        results.append(
            {
                "rule": rule,
                "what": info.get("what", ""),
                "kind": info.get("kind", "code"),
                "scenarios": len(bucket["scenarios"]),
                "checked": checked,
                "passed": passed,
                "pass_rate": pass_rate,
                "common_sentence": _pick_most_common_sentence(bucket["sentences"]),
            }
        )

    results.sort(
        key=lambda row: (
            row["pass_rate"] is None,
            row["pass_rate"] if row["pass_rate"] is not None else 0.0,
            row["rule"],
        )
    )
    return {"results": results}


# --- 2.6 Attempts list and replay --------------------------------------------------------


def _hosted_step_counts(
    executions: list[tuple[HostedHarnessJob, HostedHarnessExecution]],
) -> dict[uuid.UUID, int]:
    call_ids = [
        ex.call_execution_id for _, ex in executions if ex.call_execution_id is not None
    ]
    if not call_ids:
        return {}
    rows = (
        ChatMessageModel.objects.filter(call_execution_id__in=call_ids)
        .values("call_execution_id")
        .annotate(cnt=Count("id"))
    )
    return {row["call_execution_id"]: row["cnt"] for row in rows}


def _weighted_reward_fields(session: RlSession | None) -> dict[str, Any]:
    """Extract the stored weighted_reward block and definition id for UI attempt payloads."""
    if session is None:
        return {"weighted_reward": None, "weighted_reward_definition": None}
    raw_weighted = (session.grading or {}).get(rl_sessions.WEIGHTED_REWARD_KEY)
    return {
        "weighted_reward": (
            dict(raw_weighted) if isinstance(raw_weighted, Mapping) else None
        ),
        "weighted_reward_definition": session.weighted_reward or None,
    }


def attempts(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """Return paginated attempts list across outside-agent and hosted-agent runs."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    run_filter = _resolve_run_filter(
        request,
        target,
        request.query_params.get("run"),
        request.query_params.get("checkpoint"),
    )
    scenario_filter = (request.query_params.get("scenario") or "").strip() or None
    result_filter = (request.query_params.get("result") or "").strip() or None

    sessions, runs = _filtered_sessions_and_runs(
        target,
        run_filter,
        defer_fields=("moves", "first_message"),
        annotate_moves_count=True,
    )
    executions = _executions_for_runs(runs)

    # Number 1-based within each run by opened_at ascending.
    sessions_by_group: dict[Any, list[RlSession]] = {}
    for s in sessions:
        sessions_by_group.setdefault(s.training_run_id, []).append(s)
    session_numbers: dict[uuid.UUID, int] = {}
    for group in sessions_by_group.values():
        group.sort(key=lambda s: (s.created_at or 0, str(s.id)))
        for idx, s in enumerate(group, start=1):
            session_numbers[s.id] = idx

    exec_numbers: dict[uuid.UUID, int] = {}
    by_run: dict[uuid.UUID, list[HostedHarnessExecution]] = {}
    for run, ex in executions:
        by_run.setdefault(run.id, []).append(ex)
    for run_execs in by_run.values():
        run_execs.sort(key=lambda ex: (ex.created_at or 0, ex.trial_index, str(ex.id)))
        for idx, ex in enumerate(run_execs, start=1):
            exec_numbers[ex.id] = idx

    session_credits_map = rl_credits.session_credits(sessions)
    hosted_credits_map = rl_credits.hosted_execution_credits(
        [ex for _, ex in executions]
    )
    hosted_steps_map = _hosted_step_counts(executions)

    all_keys = {s.task for s in sessions} | {
        ex.source_scenario.scenario_key for _, ex in executions
    }
    meta = _scenario_metadata(target, all_keys)

    train_keys = _train_scenario_keys(target)
    rows: list[dict[str, Any]] = []
    for session in sessions:
        if not _is_allowed_train_key(
            session.task,
            locked_version_id=session.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=session.locked_version,
        ):
            continue
        if scenario_filter and session.task != scenario_filter:
            continue
        result_label, scored, _, not_scored_reason = _session_result(session)
        if result_filter and result_label != result_filter:
            continue
        title, _ = meta.get(session.task, (session.task, None))
        rows.append(
            {
                "attempt_ref": f"s_{session.id}",
                "kind": "outside_agent",
                "number": session_numbers[session.id],
                "round": session.round,
                "checkpoint": session.checkpoint or None,
                "scenario": session.task,
                "title": title,
                "result": result_label,
                "reward": float(session.reward)
                if scored and session.reward is not None
                else None,
                **_weighted_reward_fields(session),
                "status": session.outcome,
                "not_scored_reason": not_scored_reason,
                "steps": int(getattr(session, "_moves_count", 0) or 0),
                "credits": rl_credits.format_credits(
                    session_credits_map.get(session.id)
                ),
                "opened_at": (
                    session.created_at.isoformat() if session.created_at else None
                ),
                "finished_at": (
                    session.finished_at.isoformat() if session.finished_at else None
                ),
                "harness": None,
            }
        )

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if not _is_allowed_train_key(
            key,
            locked_version_id=run.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=run.locked_version,
        ):
            continue
        if scenario_filter and key != scenario_filter:
            continue
        result_label, value, _, _, not_scored_reason = _hosted_result(run, execution)
        if result_filter and result_label != result_filter:
            continue
        status, _, _ = rl_runs._attempt_status(run, execution)
        receipt = getattr(execution, "receipt", None)
        opened = (
            execution.created_at.isoformat()
            if getattr(execution, "created_at", None)
            else (run.created_at.isoformat() if run.created_at else None)
        )
        finished = (
            receipt.created_at.isoformat()
            if receipt is not None and getattr(receipt, "created_at", None)
            else None
        )
        title, _ = meta.get(key, (key, None))
        run_meta = (run.payload or {}).get("metadata") or {}
        harness_name, _, _ = rl_harness.episode_harness_info(
            getattr(receipt, "body", None) if receipt is not None else None
        )
        rows.append(
            {
                "attempt_ref": f"e_{execution.call_execution_id}",
                "kind": "hosted_agent",
                "number": exec_numbers[execution.id],
                "round": run_meta.get("round"),
                "checkpoint": run_meta.get("checkpoint") or None,
                "scenario": key,
                "title": title,
                "result": result_label,
                "reward": value,
                **_weighted_reward_fields(None),
                "status": status,
                "not_scored_reason": not_scored_reason,
                "steps": hosted_steps_map.get(execution.call_execution_id, 0),
                "credits": rl_credits.format_credits(
                    hosted_credits_map.get(execution.id)
                ),
                "opened_at": opened,
                "finished_at": finished,
                "harness": harness_name,
            }
        )

    rows.sort(key=lambda row: row["opened_at"] or "", reverse=True)
    if page is None or page_size is None:
        parsed_page, parsed_size = _parse_pagination(request)
        page = page if page is not None else parsed_page
        page_size = page_size if page_size is not None else parsed_size
    return _paginate(rows, page, page_size)


def _resolve_attempt(
    target: rl_ui_runs.UiTarget, attempt_ref: str
) -> tuple[
    str, RlSession | None, tuple[HostedHarnessJob, HostedHarnessExecution] | None
]:
    """Resolve ``s_<uuid>`` or ``e_<uuid>`` scoped to ``target``, never test-split."""
    if attempt_ref.startswith("s_"):
        uid = _parse_uuid(attempt_ref[2:])
        if uid is None:
            raise _attempt_not_found()
        session = _base_sessions_qs(target, defer_fields=()).filter(id=uid).first()
        if session is None:
            raise _attempt_not_found()
        train_keys = _train_scenario_keys(target)
        if not _is_allowed_train_key(
            session.task,
            locked_version_id=session.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=session.locked_version,
        ):
            raise _attempt_not_found()
        return "outside_agent", session, None

    if attempt_ref.startswith("e_"):
        if target.environment is None:
            raise _attempt_not_found()
        uid = _parse_uuid(attempt_ref[2:])
        if uid is None:
            raise _attempt_not_found()
        execution = (
            HostedHarnessExecution.no_workspace_objects.filter(
                call_execution_id=uid,
                job__in=rl_ui_runs.target_hosted_jobs_qs(target),
            )
            .select_related("job", "source_scenario", "receipt", "call_execution")
            .first()
        )
        if execution is None:
            raise _attempt_not_found()
        train_keys = _train_scenario_keys(target)
        if not _is_allowed_train_key(
            execution.source_scenario.scenario_key,
            locked_version_id=execution.job.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=execution.job.locked_version,
        ):
            raise _attempt_not_found()
        return "hosted_agent", None, (execution.job, execution)

    raise _attempt_not_found()


def _json_value(value: Any) -> Any:
    """Moves store arguments and outputs as JSON text; read back an object or list, and keep any other text as is.

    Text such as ``null``, ``true`` or ``1e3`` stays a string, so plain replies aren't changed.
    """
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        return parsed if isinstance(parsed, (Mapping, list)) else value
    return value


def _outside_replay(session: RlSession) -> list[dict[str, Any]]:
    """Build replay steps from ``first_message``, ``speech_tool`` moves, and tool calls."""
    replay: list[dict[str, Any]] = []
    if session.first_message:
        replay.append({"role": "customer", "text": session.first_message})
    speech_tool = session.speech_tool or "say"
    for move in session.moves or []:
        if not isinstance(move, Mapping):
            continue
        tool = str(move.get("tool") or "")
        args = _json_value(move.get("arguments")) or {}
        if tool == speech_tool:
            agent_msg = args.get("message") if isinstance(args, Mapping) else None
            if agent_msg:
                replay.append({"role": "agent", "text": str(agent_msg)})
            customer_msg = _json_value(move.get("output"))
            if isinstance(customer_msg, Mapping) and "customer" in customer_msg:
                # A reply that only ends the conversation has an empty customer line; skip it.
                customer_msg = customer_msg.get("customer")
            elif isinstance(customer_msg, Mapping):
                customer_msg = move.get("output")
            if customer_msg:
                replay.append({"role": "customer", "text": str(customer_msg)})
        elif tool == "end_conversation":
            agent_msg = args.get("message") if isinstance(args, Mapping) else None
            if agent_msg:
                replay.append({"role": "agent", "text": str(agent_msg)})
            break
        else:
            replay.append(
                {
                    "role": "tool",
                    "tool": tool,
                    "arguments": args if isinstance(args, Mapping) else {},
                    "ok": bool(move.get("ok")),
                    "output": _json_value(move.get("output")),
                }
            )
    return replay


def _hosted_replay(execution: HostedHarnessExecution) -> list[dict[str, Any]]:
    """Build replay steps from hosted episode transcripts and chat messages via ``rl_runs._transcript``."""
    if not getattr(execution, "call_execution_id", None):
        return []
    call = execution.call_execution
    raw_items = rl_runs._transcript(call, include_tool_calls=True)
    replay: list[dict[str, Any]] = []
    pending_tools: list[dict[str, Any]] = []
    for item in raw_items:
        kind = item.get("kind")
        if kind == "tool_calls":
            calls = item.get("tool_calls") or []
            if isinstance(calls, list) and calls:
                for tc in calls:
                    if not isinstance(tc, Mapping):
                        continue
                    entry = {
                        "role": "tool",
                        "tool": str(tc.get("name") or tc.get("tool") or ""),
                        "arguments": tc.get("arguments") or {},
                        "ok": True,
                        "output": None,
                    }
                    replay.append(entry)
                    pending_tools.append(entry)
        elif kind == "tool_call_result":
            if pending_tools:
                target_entry = pending_tools.pop(0)
                target_entry["output"] = item.get("content")
                if item.get("is_error"):
                    target_entry["ok"] = False
            else:
                replay.append(
                    {
                        "role": "tool",
                        "tool": str(item.get("name") or ""),
                        "arguments": {},
                        "ok": not bool(item.get("is_error")),
                        "output": item.get("content"),
                    }
                )
        else:
            raw_role = str(item.get("role") or "").lower()
            role = "customer" if raw_role in ("user", "customer") else "agent"
            text = item.get("content") or ""
            if text:
                replay.append({"role": role, "text": str(text)})
    masked, _ = call_evidence._masked(replay)
    return list(masked)


def attempt_detail(
    request,
    attempt_ref: str,
    *,
    environment_id=None,
    suite_release_id=None,
) -> dict[str, Any]:
    """Return full attempt detail, pass rules, failure sentences, and replay."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    kind, session, hosted_pair = _resolve_attempt(target, attempt_ref)
    goal_meta = _sub_goal_metadata(target)

    if kind == "outside_agent" and session is not None:
        result_label, scored, _, not_scored_reason = _session_result(session)
        goals, reasons = _session_sub_goals(session)
        rules = [
            {
                "rule": rule,
                "what": goal_meta.get(rule, {}).get("what", ""),
                "kind": goal_meta.get(rule, {}).get("kind", "code"),
                "held": held,
                "sentence": reasons.get(rule),
            }
            for rule, held in goals.items()
        ]
        meta = _scenario_metadata(target, [session.task])
        title, _ = meta.get(session.task, (session.task, None))
        credits_map = rl_credits.session_credits([session])
        return {
            "attempt_ref": f"s_{session.id}",
            "kind": "outside_agent",
            "scenario": session.task,
            "title": title,
            "result": result_label,
            "reward": float(session.reward)
            if scored and session.reward is not None
            else None,
            "reward_version": rl_sessions.reward_version(session),
            **_weighted_reward_fields(session),
            "credits": rl_credits.format_credits(credits_map.get(session.id)),
            "round": session.round,
            "checkpoint": session.checkpoint or None,
            "run_ref": (
                f"tr_{session.training_run_id}"
                if session.training_run_id
                else "untagged"
            ),
            "rules": rules,
            "replay": _outside_replay(session),
            "not_scored_reason": not_scored_reason,
            "has_log": bool(session.log_key),
            "harness": None,
        }

    if hosted_pair is None:
        raise _attempt_not_found()
    run, execution = hosted_pair
    key = execution.source_scenario.scenario_key
    result_label, value, _, _, not_scored_reason = _hosted_result(run, execution)
    goals, reasons = _hosted_sub_goals(
        execution, lock=run.locked_version or target.lock
    )
    rules = [
        {
            "rule": rule,
            "what": goal_meta.get(rule, {}).get("what", ""),
            "kind": goal_meta.get(rule, {}).get("kind", "code"),
            "held": held,
            "sentence": reasons.get(rule),
        }
        for rule, held in goals.items()
    ]
    meta = _scenario_metadata(target, [key])
    title, _ = meta.get(key, (key, None))
    credits_map = rl_credits.hosted_execution_credits([execution])
    has_log = _hosted_has_log(execution)
    run_meta = (run.payload or {}).get("metadata") or {}
    receipt = getattr(execution, "receipt", None)
    harness_name, _, _ = rl_harness.episode_harness_info(
        getattr(receipt, "body", None) if receipt is not None else None
    )
    return {
        "attempt_ref": f"e_{execution.call_execution_id}",
        "kind": "hosted_agent",
        "scenario": key,
        "title": title,
        "result": result_label,
        "reward": value,
        "reward_version": rl_runs.scored_reward_definition(execution),
        **_weighted_reward_fields(None),
        "credits": rl_credits.format_credits(credits_map.get(execution.id)),
        "round": run_meta.get("round"),
        "checkpoint": run_meta.get("checkpoint") or None,
        "run_ref": (
            f"tr_{run_meta['training_run_id']}"
            if run_meta.get("training_run_id")
            else f"hr_{run.id}"
        ),
        "rules": rules,
        "replay": _hosted_replay(execution),
        "not_scored_reason": not_scored_reason,
        "has_log": has_log,
        "harness": harness_name,
    }


# --- 2.7 Logs ----------------------------------------------------------------------------


def _read_session_log_lines(log_key: str) -> list[dict[str, Any]]:
    from tfc.utils.private_storage import get_private_object
    from tfc.utils.storage_client import get_storage_client

    client = get_storage_client()
    obj = get_private_object(log_key, client=client)
    try:
        raw = obj.read()
    finally:
        obj.close()
        obj.release_conn()

    lines: list[dict[str, Any]] = []
    for raw_line in raw.decode("utf-8", errors="replace").splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            row = json.loads(raw_line)
        except ValueError:
            lines.append(
                {"at": None, "level": "info", "text": redact_log_text(raw_line)}
            )
            continue
        if isinstance(row, Mapping):
            normalized = rl_sessions.normalize_episode_log_row(row)
            normalized["text"] = redact_log_text(str(normalized.get("text") or ""))
            lines.append(normalized)
        else:
            lines.append(
                {"at": None, "level": "info", "text": redact_log_text(str(row))}
            )
    return lines


def _latest_hosted_attempts(
    job_ids: Iterable[uuid.UUID],
) -> dict[uuid.UUID, HostedHarnessAttempt]:
    """The latest attempt per job: the one the trial log reader in ``sandbox_logs`` reads."""
    latest: dict[uuid.UUID, HostedHarnessAttempt] = {}
    attempts = HostedHarnessAttempt.no_workspace_objects.filter(
        job_id__in=set(job_ids)
    ).order_by("job_id", "-attempt_number")
    for attempt in attempts.only(
        "id",
        "job_id",
        "attempt_number",
        "diagnostics_object_key",
        "diagnostics_captured_at",
    ):
        latest.setdefault(attempt.job_id, attempt)
    return latest


def _hosted_has_log(execution: HostedHarnessExecution) -> bool:
    """Whether ``attempt_log`` returns lines for this execution: call logs, or the trial's own harness lines."""
    if CallLogEntry.objects.filter(
        call_execution_id=execution.call_execution_id
    ).exists():
        return True
    call_exec = getattr(execution, "call_execution", None)
    # The reader adds the call's own error as a line even with no harness events, unless the trial's
    # logs have expired; so a call error only skips the cheap "nothing to read" exits, and the reader decides.
    has_call_error = call_exec is not None and bool(
        str(call_exec.error_message or "").strip()
    )
    if not has_call_error:
        attempt = _latest_hosted_attempts([execution.job_id]).get(execution.job_id)
        if attempt is None:
            return False
        if (
            not attempt.diagnostics_object_key
            and not attempt.events.filter(accepted=True).exists()
        ):
            return False
    return bool(_hosted_sandbox_log_lines(execution)[0])


def _hosted_sandbox_log_lines(
    execution: HostedHarnessExecution,
) -> tuple[list[dict[str, Any]], bool]:
    """Trial-scoped Path B harness log lines when CallLogEntry is absent, and whether the reader cut them.

    ``at`` is the reader's time of day (``HH:MM:SS.mmm``); the reader keeps no date per line.
    """
    call_exec = getattr(execution, "call_execution", None)
    if call_exec is None:
        return [], False
    trial_logs = sandbox_logs.build_trial_sandbox_logs(call_exec)
    if not trial_logs.get("available"):
        return [], False
    lines = [
        {
            "at": entry.get("ts") or None,
            "level": (entry.get("level") or "info").lower(),
            "text": entry.get("message") or "",
        }
        for step in trial_logs.get("steps") or []
        for entry in step.get("entries") or []
    ]
    return lines, bool(trial_logs.get("truncated"))


def _hosted_attempt_log_lines(
    execution: HostedHarnessExecution,
) -> tuple[list[dict[str, Any]], bool]:
    """Log lines for a hosted execution from CallLogEntry or the sandbox fallback, and whether they were cut."""
    entries = list(
        CallLogEntry.objects.filter(call_execution_id=execution.call_execution_id)
        .order_by("logged_at", "created_at")
        .only("logged_at", "severity_text", "body")
    )
    if entries:
        from simulate.services.hosted_harness_read_scrub import (
            resolve_job_read_scrub_context,
            scrub_log_text_for_read,
        )

        scrub_ctx = resolve_job_read_scrub_context(getattr(execution, "job", None))
        return [
            {
                "at": entry.logged_at.isoformat() if entry.logged_at else None,
                "level": (entry.severity_text or "info").lower(),
                "text": scrub_log_text_for_read(entry.body or "", scrub_ctx),
            }
            for entry in entries
        ], False
    return _hosted_sandbox_log_lines(execution)


def attempt_log(
    request,
    attempt_ref: str,
    *,
    environment_id=None,
    suite_release_id=None,
) -> dict[str, Any]:
    """Return the stored sandbox or call log for one attempt."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    kind, session, hosted_pair = _resolve_attempt(target, attempt_ref)

    if kind == "outside_agent" and session is not None:
        if not session.log_key:
            raise _log_not_kept()
        from minio.error import S3Error
        from urllib3.exceptions import HTTPError

        try:
            lines = _read_session_log_lines(session.log_key)
        except (S3Error, HTTPError, OSError) as exc:
            logger.warning(
                "rl_ui_attempt_log_read_failed",
                session_id=str(session.id),
                log_key=session.log_key,
                exc_info=True,
            )
            raise _log_not_kept() from exc
        return {"lines": lines, "truncated": bool(session.log_truncated)}

    if hosted_pair is None:
        raise _attempt_not_found()
    _, execution = hosted_pair
    lines, truncated = _hosted_attempt_log_lines(execution)
    if not lines:
        raise _log_not_kept()
    return {"lines": lines, "truncated": truncated}


def run_logs(
    request,
    run_ref: str,
    *,
    environment_id=None,
    suite_release_id=None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    """Return paginated list of attempts in ``run_ref`` that have a stored log."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    run_filter = _resolve_run_filter(request, target, run_ref)
    if run_filter.kind == "all":
        raise _run_not_found()
    sessions, runs = _filtered_sessions_and_runs(
        target, run_filter, defer_fields=("moves", "first_message")
    )
    executions = _executions_for_runs(runs)

    train_keys = _train_scenario_keys(target)
    rows: list[dict[str, Any]] = []
    logged_sessions = [
        s
        for s in sessions
        if s.log_key
        and _is_allowed_train_key(
            s.task,
            locked_version_id=s.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=s.locked_version,
        )
    ]
    for session in logged_sessions:
        result_label, _, _, _ = _session_result(session)
        rows.append(
            {
                "attempt_ref": f"s_{session.id}",
                "scenario": session.task,
                "result": result_label,
                "errors": session.log_error_count,
                "finished_at": (
                    session.finished_at.isoformat() if session.finished_at else None
                ),
                "_sort": (
                    session.finished_at.isoformat()
                    if session.finished_at
                    else (session.created_at.isoformat() if session.created_at else "")
                ),
            }
        )

    allowed_executions = [
        (run, ex)
        for run, ex in executions
        if ex.call_execution_id is not None
        and _is_allowed_train_key(
            ex.source_scenario.scenario_key,
            locked_version_id=run.locked_version_id,
            target=target,
            active_train_keys=train_keys,
            lock_obj=run.locked_version,
        )
    ]
    call_ids = [ex.call_execution_id for _, ex in allowed_executions]
    if call_ids:
        log_counts = {
            item["call_execution_id"]: (item["total"], item["errors"])
            for item in CallLogEntry.objects.filter(call_execution_id__in=call_ids)
            .values("call_execution_id")
            .annotate(
                total=Count("id"),
                errors=Count(
                    "id",
                    filter=Q(level__gte=40) | Q(severity_text__iexact="ERROR"),
                ),
            )
        }
        missing_execs = [
            (run, ex)
            for run, ex in allowed_executions
            if not (log_counts.get(ex.call_execution_id) or (0, 0))[0]
        ]
        fallback_counts = (
            sandbox_logs.count_trial_event_lines([ex for _, ex in missing_execs])
            if missing_execs
            else {}
        )
        for run, execution in allowed_executions:
            counts = log_counts.get(execution.call_execution_id)
            if counts and counts[0] > 0:
                error_count = counts[1]
            elif execution.call_execution_id in fallback_counts:
                error_count = fallback_counts[execution.call_execution_id].errors
            else:
                continue
            key = execution.source_scenario.scenario_key
            result_label, _, _, _, _ = _hosted_result(run, execution)
            receipt = getattr(execution, "receipt", None)
            finished = (
                receipt.created_at.isoformat()
                if receipt is not None and getattr(receipt, "created_at", None)
                else None
            )
            rows.append(
                {
                    "attempt_ref": f"e_{execution.call_execution_id}",
                    "scenario": key,
                    "result": result_label,
                    "errors": error_count,
                    "finished_at": finished,
                    "_sort": finished or "",
                }
            )

    # The name the Scenarios and Attempts tabs show: this list has no title of its own.
    meta = _scenario_metadata(target, {row["scenario"] for row in rows})
    rows.sort(key=lambda row: row["_sort"], reverse=True)
    for row in rows:
        row.pop("_sort", None)
        row["scenario"] = meta[row["scenario"]][0]
    if page is None or page_size is None:
        parsed_page, parsed_size = _parse_pagination(request)
        page = page if page is not None else parsed_page
        page_size = page_size if page_size is not None else parsed_size
    return _paginate(rows, page, page_size)
