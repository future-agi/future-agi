"""Read services for the RL training UI (support, scenarios, pass rules, attempts, logs)."""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.db.models import Count, Q

from simulate.models import (
    CallLogEntry,
    ChatMessageModel,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RlSession,
    RlTrainingRun,
)
from simulate.models.harness_versioning import HarnessLockedVersion, TaskSplit
from simulate.selectors import rl_ready
from simulate.services import rl_built, rl_credits, rl_runs, rl_sessions
from simulate.services.harness_environment import environment_sub_goals
from simulate.services.hosted_harness import HostedHarnessError

_DEFAULT_PAGE_SIZE = 50
_MAX_PAGE_SIZE = 200
_PASS_REWARD_THRESHOLD = 1.0


@dataclass(frozen=True)
class _UiTarget:
    """Resolved environment or ready suite release for an RL UI request."""

    environment: HostedHarnessJob | None
    lock: HarnessLockedVersion | None
    suite_release: Any
    playable: rl_sessions.Playable | None
    ready_sessions: Any = None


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
    require_lock: bool = True,
) -> _UiTarget:
    """Resolve an authored environment (with optional lock) or ready suite release."""
    if suite_release_id is not None:
        found = rl_ready.ready_access_release(request, suite_release_id)
        if found is None:
            raise HostedHarnessError(
                "environment_not_found", "No such environment.", status_code=404
            )
        suite, sessions = found
        playable = rl_sessions.Playable.of_release(suite)
        return _UiTarget(
            environment=None,
            lock=None,
            suite_release=suite,
            playable=playable,
            ready_sessions=sessions,
        )

    environment = (
        rl_sessions._rl_environments(request).filter(id=environment_id).first()
    )
    if environment is None:
        raise HostedHarnessError(
            "environment_not_found", "No such environment.", status_code=404
        )
    lock = (
        HarnessLockedVersion.no_workspace_objects.filter(
            environment=environment, unlocked_at__isnull=True
        )
        .select_related("environment_version", "suite_version")
        .order_by("-locked_at")
        .first()
    )
    if lock is None:
        if require_lock:
            raise _not_locked()
        return _UiTarget(
            environment=environment,
            lock=None,
            suite_release=None,
            playable=None,
        )
    return _UiTarget(
        environment=environment,
        lock=lock,
        suite_release=None,
        playable=rl_sessions.Playable.of(lock),
    )


def _parse_pagination(request) -> tuple[int, int]:
    """Parse ``page`` (>= 1) and ``page_size`` (1..200) query params."""
    try:
        page = max(1, int(request.query_params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        raw_size = int(request.query_params.get("page_size") or _DEFAULT_PAGE_SIZE)
    except (TypeError, ValueError):
        raw_size = _DEFAULT_PAGE_SIZE
    page_size = max(1, min(_MAX_PAGE_SIZE, raw_size))
    return page, page_size


def _paginate(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "count": total,
        "page": page,
        "page_size": page_size,
        "results": items[start:end],
    }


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
    target: _UiTarget,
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
        if run_id is None or target.lock is None:
            raise _run_not_found()
        hosted = (
            rl_runs._path_b_runs()
            .filter(locked_version=target.lock, id=run_id)
            .first()
        )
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
            org = getattr(request, "organization", None) or getattr(
                request.user, "organization", None
            )
            if org is None:
                raise _run_not_found()
            qs = qs.filter(organization=org, suite_release=target.suite_release)
        else:
            raise _run_not_found()
        training_run = qs.first()
        if training_run is None:
            raise _run_not_found()
        return _RunFilter(
            kind="labelled", training_run=training_run, checkpoint=clean_ckpt
        )
    raise _run_not_found()


def _base_sessions_qs(target: _UiTarget):
    """All train-split, non-evaluation outside-agent sessions for ``target``.

    Every ``RlSession`` read in the RL UI MUST filter ``test_evaluation__isnull=True``
    and ``split="train"`` so blind test trials never leak.
    """
    if target.ready_sessions is not None:
        qs = target.ready_sessions.filter(
            test_evaluation__isnull=True, split=TaskSplit.TRAIN
        )
    else:
        qs = RlSession.no_workspace_objects.filter(
            locked_version=target.lock,
            test_evaluation__isnull=True,
            split=TaskSplit.TRAIN,
        )
    return qs.exclude(task="")


def _filtered_sessions_and_runs(
    target: _UiTarget,
    run_filter: _RunFilter,
) -> tuple[list[RlSession], list[HostedHarnessJob]]:
    """Return outside-agent sessions and hosted-agent runs matching ``run_filter``."""
    sessions_qs = _base_sessions_qs(target)
    runs_qs = (
        rl_runs._path_b_runs().filter(locked_version=target.lock)
        if target.lock is not None
        else HostedHarnessJob.no_workspace_objects.none()
    )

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


def _train_scenario_keys(target: _UiTarget) -> set[str]:
    if target.playable is None:
        return set()
    return {
        key
        for key, split in target.playable.roster.items()
        if split == TaskSplit.TRAIN
    }


def _scenario_metadata(
    target: _UiTarget, keys: Iterable[str]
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


def _sub_goal_metadata(target: _UiTarget) -> dict[str, dict[str, str]]:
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


def _session_result(session: RlSession) -> tuple[str, bool, bool, str | None]:
    """Return ``(result, scored, passed, not_scored_reason)`` for an ``RlSession``."""
    outcome = session.outcome
    if outcome in ("complete", "step_limit"):
        if session.reward is None:
            return "not_scored", False, False, "grading_error"
        passed = float(session.reward) >= _PASS_REWARD_THRESHOLD
        return ("passed" if passed else "failed"), True, passed, None
    if outcome == "running":
        return "running", False, False, None
    if outcome == "cancelled":
        return "cancelled", False, False, session.cancel_reason or "cancelled"
    return "not_scored", False, False, "grading_error"


def _hosted_result(
    run: HostedHarnessJob, execution: HostedHarnessExecution
) -> tuple[str, float | None, bool, bool, str | None]:
    """Return ``(result, reward, scored, passed, not_scored_reason)`` for a hosted episode."""
    status, value, reason = rl_runs._attempt_status(run, execution)
    if status == "complete" and value is not None:
        passed = float(value) >= _PASS_REWARD_THRESHOLD
        return ("passed" if passed else "failed"), float(value), True, passed, None
    if status == "running":
        return "running", None, False, False, None
    if status == "cancelled":
        return "cancelled", None, False, False, reason or "cancelled"
    return "not_scored", None, False, False, reason or "grading_error"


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
        splits = list(target.playable.roster.values())
        return {
            "locked": True,
            "lock": {
                "label": target.suite_release.name,
                "train_tasks": splits.count(TaskSplit.TRAIN),
                "test_tasks": splits.count(TaskSplit.TEST),
            },
            "outside_agent": {
                "supported": True,
                "reason_code": None,
                "reason": None,
                "unserved_scenarios": {"known": False, "count": 0, "items": []},
            },
            "hosted_agent": {
                "supported": False,
                "reason_code": "policy_agent_not_source",
                "reason": "Ready catalogue environments run outside agents only.",
            },
            "held_out": {
                "available": True,
                "reason_code": None,
                "reason": None,
            },
        }

    assert target.environment is not None
    if target.lock is None or target.playable is None:
        outside_payload: dict[str, Any] = {
            "supported": False,
            "reason_code": "not_served",
            "reason": "Lock this environment to train an outside agent.",
            "unserved_scenarios": {"known": False, "count": 0, "items": []},
        }
        lock_payload = None
    else:
        splits = list(target.playable.roster.values())
        lock_payload = {
            "label": target.lock.label,
            "train_tasks": splits.count(TaskSplit.TRAIN),
            "test_tasks": splits.count(TaskSplit.TEST),
        }
        served = target.playable.servable
        if target.playable.built:
            known = rl_built.unserved_known(target.lock)
            raw_unserved = rl_built.unserved(target.lock) if known else {}
            items = [
                {"scenario": key, "why": why}
                for key, why in sorted(raw_unserved.items())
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

    policy_on = bool(
        getattr(settings, "RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY", False)
    )
    hosted_on = bool(getattr(settings, "RL_TEST_EVALUATION_HOSTED_AGENT", False))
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

    return {
        "locked": target.lock is not None,
        "lock": lock_payload,
        "outside_agent": outside_payload,
        "hosted_agent": hosted_payload,
        "held_out": held_out_payload,
    }


# --- 2.4 Scenarios tab -------------------------------------------------------------------


def scenarios(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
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
    sessions, runs = _filtered_sessions_and_runs(target, run_filter)
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

    # Collect (opened_at_iso, passed_or_None, scored, sub_goals, reasons) per scenario.
    per_scenario: dict[str, list[tuple[str, int | None, bool, dict[str, bool | None], dict[str, str]]]] = {
        key: [] for key in train_keys
    }

    for session in sessions:
        key = session.task
        if key not in train_keys:
            continue
        _, scored, passed, _ = _session_result(session)
        goals, reasons = _session_sub_goals(session) if scored else ({}, {})
        opened = session.created_at.isoformat() if session.created_at else ""
        val = (1 if passed else 0) if scored else None
        per_scenario.setdefault(key, []).append((opened, val, scored, goals, reasons))

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if key not in train_keys:
            continue
        _, _, scored, passed, _ = _hosted_result(run, execution)
        goals, reasons = (
            _hosted_sub_goals(execution, lock=target.lock) if scored else ({}, {})
        )
        opened = (
            execution.created_at.isoformat()
            if getattr(execution, "created_at", None)
            else (run.created_at.isoformat() if run.created_at else "")
        )
        val = (1 if passed else 0) if scored else None
        per_scenario.setdefault(key, []).append((opened, val, scored, goals, reasons))

    meta = _scenario_metadata(target, per_scenario.keys())
    goal_meta = _sub_goal_metadata(target)

    rows: list[dict[str, Any]] = []
    for key, entries in per_scenario.items():
        entries.sort(key=lambda item: item[0], reverse=True)
        attempts_count = len(entries)
        scored_count = sum(1 for item in entries if item[2])
        passed_count = sum(1 for item in entries if item[1] == 1)
        not_scored_count = attempts_count - scored_count
        pass_rate = (
            round(passed_count / scored_count, 6) if scored_count > 0 else None
        )
        last_20 = [item[1] for item in entries[:20]]

        missed_counts: Counter[str] = Counter()
        missed_sentences: dict[str, list[str]] = {}
        for _, _, is_scored, goals, reasons in entries:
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
    page, page_size = _parse_pagination(request)
    return _paginate(rows, page, page_size)


# --- 2.5 Pass rules tab ------------------------------------------------------------------


def _aggregate_rules(
    sessions: list[RlSession],
    executions: list[tuple[HostedHarnessJob, HostedHarnessExecution]],
    train_keys: set[str],
    *,
    lock=None,
) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}

    def _record(scenario_key: str, goals: dict[str, bool | None], reasons: dict[str, str]):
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
        if session.task not in train_keys:
            continue
        _, scored, _, _ = _session_result(session)
        if not scored:
            continue
        goals, reasons = _session_sub_goals(session)
        _record(session.task, goals, reasons)

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if key not in train_keys:
            continue
        _, _, scored, _, _ = _hosted_result(run, execution)
        if not scored:
            continue
        goals, reasons = _hosted_sub_goals(execution, lock=lock)
        _record(key, goals, reasons)

    return stats


def _previous_run_rule_rates(
    target: _UiTarget,
    run_filter: _RunFilter,
    train_keys: set[str],
) -> dict[str, float]:
    """Return previous run's ``{rule: pass_rate}`` for same ``trains``, if one exists."""
    if run_filter.kind == "hosted" and run_filter.hosted_run is not None:
        prev_run = (
            rl_runs._path_b_runs()
            .filter(
                locked_version=target.lock,
                created_at__lt=run_filter.hosted_run.created_at,
            )
            .order_by("-created_at")
            .first()
        )
        if prev_run is None:
            return {}
        prev_stats = _aggregate_rules(
            [], _executions_for_runs([prev_run]), train_keys, lock=target.lock
        )
        return {
            rule: bucket["passed"] / bucket["checked"]
            for rule, bucket in prev_stats.items()
            if bucket["checked"] > 0
        }
    if run_filter.kind == "labelled" and run_filter.training_run is not None:
        tr = run_filter.training_run
        prev_tr = (
            RlTrainingRun.no_workspace_objects.filter(
                organization=tr.organization,
                target_key=tr.target_key,
                trains=tr.trains,
                created_at__lt=tr.created_at,
            )
            .order_by("-created_at")
            .first()
        )
        if prev_tr is None:
            return {}
        prev_sessions = list(_base_sessions_qs(target).filter(training_run=prev_tr))
        prev_runs = (
            list(
                rl_runs._path_b_runs().filter(
                    locked_version=target.lock,
                    payload__metadata__training_run_id=str(prev_tr.id),
                )
            )
            if target.lock is not None
            else []
        )
        prev_stats = _aggregate_rules(
            prev_sessions,
            _executions_for_runs(prev_runs),
            train_keys,
            lock=target.lock,
        )
        return {
            rule: bucket["passed"] / bucket["checked"]
            for rule, bucket in prev_stats.items()
            if bucket["checked"] > 0
        }
    return {}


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
    sessions, runs = _filtered_sessions_and_runs(target, run_filter)
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

    stats = _aggregate_rules(sessions, executions, train_keys, lock=target.lock)
    prev_rates = _previous_run_rule_rates(target, run_filter, train_keys)
    goal_meta = _sub_goal_metadata(target)

    results: list[dict[str, Any]] = []
    for rule, bucket in stats.items():
        checked = bucket["checked"]
        passed = bucket["passed"]
        pass_rate = round(passed / checked, 6) if checked > 0 else None
        prev_rate = prev_rates.get(rule)
        delta = (
            round(pass_rate - prev_rate, 6)
            if pass_rate is not None and prev_rate is not None
            else None
        )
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
                "change_vs_previous": delta,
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


def _hosted_step_counts(executions: list[tuple[HostedHarnessJob, HostedHarnessExecution]]) -> dict[uuid.UUID, int]:
    call_ids = [
        ex.call_execution_id
        for _, ex in executions
        if ex.call_execution_id is not None
    ]
    if not call_ids:
        return {}
    rows = (
        ChatMessageModel.objects.filter(call_execution_id__in=call_ids)
        .values("call_execution_id")
        .annotate(cnt=Count("id"))
    )
    return {row["call_execution_id"]: row["cnt"] for row in rows}


def attempts(
    request,
    *,
    environment_id=None,
    suite_release_id=None,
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

    sessions, runs = _filtered_sessions_and_runs(target, run_filter)
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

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

    rows: list[dict[str, Any]] = []
    for session in sessions:
        if session.task not in train_keys:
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
                "status": session.outcome,
                "not_scored_reason": not_scored_reason,
                "steps": len(session.moves or []),
                "credits": rl_credits.format_credits(
                    session_credits_map.get(session.id)
                ),
                "opened_at": (
                    session.created_at.isoformat() if session.created_at else None
                ),
                "finished_at": (
                    session.finished_at.isoformat() if session.finished_at else None
                ),
            }
        )

    for run, execution in executions:
        key = execution.source_scenario.scenario_key
        if key not in train_keys:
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
                "status": status,
                "not_scored_reason": not_scored_reason,
                "steps": hosted_steps_map.get(execution.call_execution_id, 0),
                "credits": rl_credits.format_credits(
                    hosted_credits_map.get(execution.id)
                ),
                "opened_at": opened,
                "finished_at": finished,
            }
        )

    rows.sort(key=lambda row: row["opened_at"] or "", reverse=True)
    page, page_size = _parse_pagination(request)
    return _paginate(rows, page, page_size)


def _resolve_attempt(
    target: _UiTarget, attempt_ref: str
) -> tuple[str, RlSession | None, tuple[HostedHarnessJob, HostedHarnessExecution] | None]:
    """Resolve ``s_<uuid>`` or ``e_<uuid>`` scoped to ``target``, never test-split."""
    if attempt_ref.startswith("s_"):
        uid = _parse_uuid(attempt_ref[2:])
        if uid is None:
            raise _attempt_not_found()
        session = _base_sessions_qs(target).filter(id=uid).first()
        if session is None:
            raise _attempt_not_found()
        train_keys = _train_scenario_keys(target)
        if session.task not in train_keys:
            raise _attempt_not_found()
        return "outside_agent", session, None

    if attempt_ref.startswith("e_"):
        if target.lock is None:
            raise _attempt_not_found()
        uid = _parse_uuid(attempt_ref[2:])
        if uid is None:
            raise _attempt_not_found()
        execution = (
            HostedHarnessExecution.no_workspace_objects.filter(
                call_execution_id=uid,
                job__in=rl_runs._path_b_runs().filter(locked_version=target.lock),
            )
            .select_related("job", "source_scenario", "receipt", "call_execution")
            .first()
        )
        if execution is None:
            raise _attempt_not_found()
        train_keys = _train_scenario_keys(target)
        if execution.source_scenario.scenario_key not in train_keys:
            raise _attempt_not_found()
        return "hosted_agent", None, (execution.job, execution)

    raise _attempt_not_found()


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
        args = move.get("arguments") or {}
        if tool == speech_tool:
            agent_msg = args.get("message") if isinstance(args, Mapping) else None
            if agent_msg:
                replay.append({"role": "agent", "text": str(agent_msg)})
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
                    "output": move.get("output"),
                }
            )
    return replay


def _hosted_replay(execution: HostedHarnessExecution) -> list[dict[str, Any]]:
    """Build replay steps from hosted episode chat messages and transcripts."""
    call = execution.call_execution
    if call is None:
        return []
    replay: list[dict[str, Any]] = []
    chat_rows = list(
        call.chat_messages.order_by("created_at", "id").only("role", "content")
    )
    if chat_rows:
        pending_tools: list[dict[str, Any]] = []
        for row in chat_rows:
            for item in row.content or []:
                if not isinstance(item, Mapping):
                    continue
                kind = item.get("kind")
                if kind == "tool_calls":
                    calls = item.get("tool_calls") or item.get("calls") or []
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
                    elif item.get("name") or item.get("tool"):
                        entry = {
                            "role": "tool",
                            "tool": str(item.get("name") or item.get("tool") or ""),
                            "arguments": item.get("arguments") or {},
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
                    raw_role = str(item.get("role") or row.role or "").lower()
                    role = "customer" if raw_role in ("user", "customer") else "agent"
                    text = item.get("content") or ""
                    if text:
                        replay.append({"role": role, "text": str(text)})
        return replay

    for line in call.transcripts.order_by("start_time_ms", "id").only(
        "speaker_role", "content"
    ):
        raw_role = (line.speaker_role or "").lower()
        role = "customer" if raw_role in ("user", "customer") else "agent"
        if line.content:
            replay.append({"role": role, "text": str(line.content)})
    return replay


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
        grading = session.grading or {}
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
            "reward_version": grading.get("reward_definition")
            or (session.release or {}).get("reward_version"),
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
        }

    assert hosted_pair is not None
    run, execution = hosted_pair
    key = execution.source_scenario.scenario_key
    result_label, value, _, _, not_scored_reason = _hosted_result(run, execution)
    goals, reasons = _hosted_sub_goals(execution, lock=target.lock)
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
    has_log = (
        execution.call_execution_id is not None
        and CallLogEntry.objects.filter(
            call_execution_id=execution.call_execution_id
        ).exists()
    )
    run_meta = (run.payload or {}).get("metadata") or {}
    return {
        "attempt_ref": f"e_{execution.call_execution_id}",
        "kind": "hosted_agent",
        "scenario": key,
        "title": title,
        "result": result_label,
        "reward": value,
        "reward_version": rl_runs.REWARD_DEFINITION,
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
    }


# --- 2.7 Logs ----------------------------------------------------------------------------


def _read_session_log_lines(log_key: str) -> list[dict[str, Any]]:
    from tfc.settings.settings import UPLOAD_BUCKET_NAME
    from tfc.utils.storage_client import get_storage_client

    client = get_storage_client()
    obj = client.get_object(UPLOAD_BUCKET_NAME, log_key)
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
            lines.append({"at": None, "level": "info", "text": raw_line})
            continue
        if isinstance(row, Mapping):
            lines.append(
                {
                    "at": row.get("at") or row.get("timestamp"),
                    "level": str(row.get("level") or "info").lower(),
                    "text": str(
                        row.get("text")
                        or row.get("message")
                        or row.get("msg")
                        or ""
                    ),
                }
            )
        else:
            lines.append({"at": None, "level": "info", "text": str(row)})
    return lines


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
        try:
            lines = _read_session_log_lines(session.log_key)
        except Exception as exc:  # noqa: BLE001
            raise _log_not_kept() from exc
        return {"lines": lines, "truncated": bool(session.log_truncated)}

    assert hosted_pair is not None
    _, execution = hosted_pair
    if execution.call_execution_id is None:
        raise _log_not_kept()
    entries = list(
        CallLogEntry.objects.filter(call_execution_id=execution.call_execution_id)
        .order_by("logged_at", "created_at")
        .only("logged_at", "severity_text", "body")
    )
    if not entries:
        raise _log_not_kept()
    return {
        "lines": [
            {
                "at": entry.logged_at.isoformat() if entry.logged_at else None,
                "level": (entry.severity_text or "info").lower(),
                "text": entry.body or "",
            }
            for entry in entries
        ],
        "truncated": False,
    }


def run_logs(
    request,
    run_ref: str,
    *,
    environment_id=None,
    suite_release_id=None,
) -> dict[str, Any]:
    """Return paginated list of attempts in ``run_ref`` that have a stored log."""
    target = _resolve_target(
        request, environment_id=environment_id, suite_release_id=suite_release_id
    )
    run_filter = _resolve_run_filter(request, target, run_ref)
    if run_filter.kind == "all":
        raise _run_not_found()
    sessions, runs = _filtered_sessions_and_runs(target, run_filter)
    executions = _executions_for_runs(runs)
    train_keys = _train_scenario_keys(target)

    rows: list[dict[str, Any]] = []
    logged_sessions = [
        s
        for s in sessions
        if s.log_key and s.task in train_keys
    ]
    for session in logged_sessions:
        result_label, _, _, _ = _session_result(session)
        rows.append(
            {
                "attempt_ref": f"s_{session.id}",
                "scenario": session.task,
                "result": result_label,
                "errors": 0,
                "finished_at": (
                    session.finished_at.isoformat() if session.finished_at else None
                ),
                "_log_key": session.log_key,
                "_sort": (
                    session.finished_at.isoformat()
                    if session.finished_at
                    else (session.created_at.isoformat() if session.created_at else "")
                ),
            }
        )

    call_ids = [
        ex.call_execution_id
        for _, ex in executions
        if ex.call_execution_id is not None
        and ex.source_scenario.scenario_key in train_keys
    ]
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
        for run, execution in executions:
            counts = log_counts.get(execution.call_execution_id)
            if not counts or counts[0] == 0:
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
                    "errors": counts[1],
                    "finished_at": finished,
                    "_sort": finished or "",
                }
            )

    rows.sort(key=lambda row: row["_sort"], reverse=True)
    page, page_size = _parse_pagination(request)
    paged = _paginate(rows, page, page_size)
    for row in paged["results"]:
        log_key = row.pop("_log_key", None)
        row.pop("_sort", None)
        if log_key:
            try:
                lines = _read_session_log_lines(log_key)
                row["errors"] = sum(
                    1
                    for line in lines
                    if line.get("level") in ("error", "critical", "fatal")
                )
            except Exception:  # noqa: BLE001
                row["errors"] = 0
    return paged
