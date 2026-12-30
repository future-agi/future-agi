"""Compare two runs scenario by scenario, on pass rates over trials.

A trial passes when every sub-goal check in its receipt held, and fails when the
run results fail it on a required eval, as they do the call. The verdict on a
scenario comes from the difference in pass rates and its Newcombe 95% interval
against a ±10-point margin; eval scores ride along as context only.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessNudge,
    HarnessSuiteMember,
    HarnessSuiteVersion,
)
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.hosted_harness_ingestion import SUB_GOAL_PASSED, sub_goal_result
from simulate.services.run_reliability_v3 import wilson
from simulate.services.run_results_v3_scoring import (
    HARNESS_ERROR,
    HARNESS_FAILED,
    HARNESS_INCONCLUSIVE,
    HARNESS_NO_SCORE,
    HARNESS_PASSED,
    required_eval_rule_on,
)
from simulate.types import is_worker_subject

# Two-sided 95%.
Z = 1.959963984540054
# Within this many points either way, a change is not meaningful.
MARGIN = 0.10
# Absorbs float noise, so a difference of exactly the margin reads as on it.
_EPSILON = 1e-9

IMPROVED = "improved"
REGRESSED = "regressed"
NO_MEANINGFUL_CHANGE = "no_meaningful_change"
INCONCLUSIVE = "inconclusive"
VERDICTS = (IMPROVED, REGRESSED, NO_MEANINGFUL_CHANGE, INCONCLUSIVE)

# Why two runs' verdicts are withheld.
DIFFERENT_VERSIONS = "different_versions"
DIFFERENT_SPLIT = "different_split"

PAIRED = "paired"
CRITERIA_CHANGED = "criteria_changed"
NEW = "new"
NOT_APPLICABLE = "not_applicable"

# A call that never ran to an end says nothing about the agent.
_UNRUN_OUTCOMES = ("queued", "in_progress", "error")
_FAILED_ONLY_BY_REQUIRED_EVAL = (
    *HARNESS_PASSED,
    *HARNESS_NO_SCORE,
    *HARNESS_INCONCLUSIVE,
)


def wilson_interval(passed: int, trials: int) -> tuple[float, float]:
    """The Wilson score interval of one proportion, without continuity correction."""
    low, high = wilson(passed, trials, Z) or (0.0, 100.0)
    return low / 100, high / 100


def newcombe_interval(
    passed: int, trials: int, other_passed: int, other_trials: int
) -> tuple[float, float]:
    """The 95% interval of ``p1 - p2``: Newcombe's hybrid score method (10)."""
    p1, p2 = passed / trials, other_passed / other_trials
    l1, u1 = wilson_interval(passed, trials)
    l2, u2 = wilson_interval(other_passed, other_trials)
    difference = p1 - p2
    low = difference - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)
    high = difference + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)
    return low, high


def verdict(
    passed: int,
    trials: int,
    other_passed: int,
    other_trials: int,
    undecided: int = 0,
    other_undecided: int = 0,
) -> tuple[str, tuple[float, float] | None]:
    """The current run (``passed``/``trials``) against the other, and the interval. Undecided trials could have gone
    either way: a regression holds only with every undecided trial read in its favour (the current run's as passes,
    the other's as failures), an improvement only with every one read against it; otherwise it is inconclusive."""
    if undecided or other_undecided:
        outcome, interval = verdict(passed, trials, other_passed, other_trials)
        if outcome == REGRESSED:
            bound = verdict(
                passed + undecided,
                trials + undecided,
                other_passed,
                other_trials + other_undecided,
            )[0]
            return (REGRESSED if bound == REGRESSED else INCONCLUSIVE), interval
        if outcome == IMPROVED:
            bound = verdict(
                passed,
                trials + undecided,
                other_passed + other_undecided,
                other_trials + other_undecided,
            )[0]
            return (IMPROVED if bound == IMPROVED else INCONCLUSIVE), interval
        return outcome, interval
    if not trials or not other_trials:
        return INCONCLUSIVE, None
    difference = passed / trials - other_passed / other_trials
    low, high = newcombe_interval(passed, trials, other_passed, other_trials)
    # Equal pass rates are no change, however few the trials.
    if abs(difference) <= _EPSILON:
        return NO_MEANINGFUL_CHANGE, (low, high)
    if low >= -MARGIN - _EPSILON and high <= MARGIN + _EPSILON:
        return NO_MEANINGFUL_CHANGE, (low, high)
    if low > 0 and difference > MARGIN + _EPSILON:
        return IMPROVED, (low, high)
    if high < 0 and difference < -MARGIN - _EPSILON:
        return REGRESSED, (low, high)
    return INCONCLUSIVE, (low, high)


def _required_eval_matches(
    harness_status: Any,
    call_outcome: Any,
    *,
    outcome: str,
    harness_statuses: Collection[str],
    judged: bool = True,
) -> bool:
    return (
        judged
        and required_eval_rule_on()
        and call_outcome == outcome
        and str(harness_status or "").lower() in harness_statuses
    )


def failed_by_required_eval(
    harness_status: Any, call_outcome: Any, judged: bool = True
) -> bool:
    return _required_eval_matches(
        harness_status,
        call_outcome,
        outcome="failed",
        harness_statuses=_FAILED_ONLY_BY_REQUIRED_EVAL,
        judged=judged,
    )


def inconclusive_by_required_eval(
    harness_status: Any, call_outcome: Any, judged: bool = True
) -> bool:
    return _required_eval_matches(
        harness_status,
        call_outcome,
        outcome="inconclusive",
        harness_statuses=HARNESS_PASSED,
        judged=judged,
    )


def trial_passed(
    sub_goals: Any,
    harness_status: Any,
    failure: Any = None,
    *,
    required_eval_failed: bool = False,
    required_eval_inconclusive: bool = False,
) -> bool | None:
    """Whether a trial passed: every sub-goal held. A failed check, or a trial graded failed with none (the world
    committed a write twice), fails it; else a check undecided or never verified leaves it undecided. Not applicable
    and inconclusive sub-goals are left out; no sub-goals reads the status. A failed required eval fails the trial
    whatever its sub-goals say; an unmeasured required eval on a passing harness call leaves it undecided."""
    if required_eval_failed:
        return False
    goals = [one for one in sub_goals or [] if isinstance(one, Mapping)]
    # A worker's own check sits beside the task's verdict, never in it.
    checks = [one for one in goals if not is_worker_subject(one.get("subject"))]
    results = [sub_goal_result(dict(one)) for one in checks]
    status = str(harness_status or "").lower()
    if status in HARNESS_ERROR:
        # Ended on a failure: the agent's fails it, ours (or one not known) decides nothing about the agent.
        return (
            False
            if isinstance(failure, Mapping) and failure.get("domain") == "agent"
            else None
        )
    if "fail" in results or status in HARNESS_FAILED:
        return False
    if required_eval_inconclusive:
        return None
    if goals and not checks:
        # Only worker checks: nothing measured the task itself.
        return None
    if checks:
        # A check nothing decided, or one never verified for this scenario, leaves the trial undecided: never a pass.
        if any(result in (None, "unmeasured") for result in results):
            return None
        held = [SUB_GOAL_PASSED[one] for one in results if one in SUB_GOAL_PASSED]
        return all(held) if held else None
    return True if status in HARNESS_PASSED else None


def trial_verdict(
    sub_goals: Any,
    receipt_status: Any,
    failure: Any = None,
    *,
    harness_status: Any,
    call_outcome: Any,
    judged: bool = True,
) -> bool | None:
    """Judge one trial from its sub-goals, receipt, and governing required evals."""
    return trial_passed(
        sub_goals,
        receipt_status,
        failure,
        required_eval_failed=failed_by_required_eval(
            harness_status, call_outcome, judged
        ),
        required_eval_inconclusive=inconclusive_by_required_eval(
            harness_status, call_outcome, judged
        ),
    )


@dataclass
class ScenarioTrials:
    label: str
    passed: int = 0
    decided: int = 0
    # Trials that ran to an end but nothing decided.
    undecided: int = 0
    eval_passed: int = 0
    eval_measured: int = 0
    sub_goals: set[str] = field(default_factory=set)

    def add(
        self,
        sub_goals: Any,
        harness_status: Any,
        call_outcome: Any,
        eval_outcome: Any,
        failure: Any = None,
        *,
        judged: bool = True,
    ) -> None:
        for one in sub_goals or []:
            if isinstance(one, Mapping) and one.get("name"):
                self.sub_goals.add(str(one["name"]))
        # A trial sealed on a failure ran: the agent's (it stalled, it hung up) fails it, ours (the judge left a check
        # open, the simulator broke) leaves it undecided, counted beside the decided ones, never dropped as unrun.
        sealed = isinstance(failure, Mapping) and bool(failure.get("domain"))
        unrun = call_outcome in _UNRUN_OUTCOMES and not (
            call_outcome == "error" and sealed
        )
        outcome = (
            None
            if unrun
            else trial_verdict(
                sub_goals,
                harness_status,
                failure,
                harness_status=harness_status,
                call_outcome=call_outcome,
                judged=judged,
            )
        )
        if outcome is not None:
            self.decided += 1
            self.passed += int(outcome)
        elif not unrun:
            self.undecided += 1
        if eval_outcome in ("passed", "failed"):
            self.eval_measured += 1
            self.eval_passed += int(eval_outcome == "passed")

    def side(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "trials": self.decided,
            "undecided": self.undecided,
            "pass_rate": _percent(self.passed, self.decided),
            "eval_pass_rate": _percent(self.eval_passed, self.eval_measured),
        }


def _percent(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 2) if whole else None


def _points(value: float) -> float:
    return round(value * 100, 2)


def changed_sub_goals(
    names: Iterable[str],
    digests: Mapping[str, Any] | None,
    other_digests: Mapping[str, Any] | None,
    *,
    policy: Collection[str] = (),
) -> list[str]:
    """The named sub-goals defined differently in the two environment versions, and
    those a policy rebuild between them changed the criteria of (``policy``)."""
    names = list(names)
    changed = {name for name in names if name in policy}
    if isinstance(digests, Mapping) and isinstance(other_digests, Mapping):
        changed |= {
            name for name in names if digests.get(name) != other_digests.get(name)
        }
    return sorted(changed)


def policy_changes_between(
    environment_version_ids: Iterable[Any],
) -> dict[frozenset[str], dict[str, set[str]]]:
    """For each pair of these environment versions on one ``parent`` line: the
    sub-goals, by scenario key, whose criteria a policy rebuild on the path between
    them changed (each version from the newer back to, not including, the older)."""
    ids = {str(one) for one in environment_version_ids if one}
    if len(ids) < 2:
        return {}
    rows = HarnessEnvironmentVersion.no_workspace_objects.filter(
        job_id__in=HarnessEnvironmentVersion.no_workspace_objects.filter(
            id__in=ids
        ).values("job_id")
    ).values_list("id", "parent_id", "nudge__change_kind", "nudge__facts__rule_changes")
    parents: dict[str, str | None] = {}
    touched: dict[str, dict[str, set[str]]] = {}
    for version_id, parent_id, kind, changes in rows:
        parents[str(version_id)] = str(parent_id) if parent_id else None
        if kind != HarnessNudge.ChangeKind.POLICY or not isinstance(changes, list):
            continue
        own = touched.setdefault(str(version_id), {})
        for change in changes:
            if not isinstance(change, Mapping):
                continue
            for key in change.get("scenario_keys") or []:
                own.setdefault(str(key), set()).update(
                    str(name) for name in change.get("sub_goals") or []
                )
    found: dict[frozenset[str], dict[str, set[str]]] = {}
    for newer in ids:
        path: list[str] = []
        current = newer if newer in parents else None
        while current and current not in path:
            path.append(current)
            current = parents.get(current)
            if current in ids:
                union: dict[str, set[str]] = {}
                for one in path:
                    for key, names in touched.get(one, {}).items():
                        union.setdefault(key, set()).update(names)
                if union:
                    found[frozenset({newer, current})] = union
    return found


def policy_sub_goals(
    policy: Mapping[frozenset[str], Mapping[str, Collection[str]]],
    environment_version_id: Any,
    other_id: Any,
    scenario_key: str,
) -> Collection[str]:
    """The sub-goals of one scenario that a policy rebuild between these two
    environment versions changed, in either order, from ``policy_changes_between``."""
    pair = frozenset({str(environment_version_id), str(other_id)})
    return (policy.get(pair) or {}).get(scenario_key, ())


def scenario_pairs(
    current: Mapping[str, ScenarioTrials],
    against: Mapping[str, ScenarioTrials],
    *,
    digests: Mapping[str, Any] | None = None,
    against_digests: Mapping[str, Any] | None = None,
    removed: Mapping[str, Mapping[str, Any]] | None = None,
    not_run: Collection[str] = (),
    against_is_newer: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Each scenario of either run as a pair, and the counts over them.

    A key only the newer run has is new; one only the older run has is not
    applicable, with the suite change that removed it from ``removed``:
    ``{"reason", "version"}``. A key in ``not_run`` was in the other run's suite
    but left out of that run, so it is not applicable either, with no reason.
    """
    removed = removed or {}
    pairs = []
    for key in sorted(current.keys() | against.keys()):
        now, then = current.get(key), against.get(key)
        pair: dict[str, Any] = {
            "scenario_key": key,
            "scenario": now.label if now else then.label if then else key,
            "band": PAIRED,
            "verdict": None,
            "difference": None,
            "interval": None,
            "current": now.side() if now else None,
            "against": then.side() if then else None,
            "changed_sub_goals": [],
            "reason": None,
            "removed_in": None,
        }
        if now is None or then is None:
            only_in_newer = (now is None) == against_is_newer
            if only_in_newer and key not in not_run:
                pair["band"] = NEW
            else:
                gone = removed.get(key) or {}
                pair.update(
                    band=NOT_APPLICABLE,
                    reason=gone.get("reason"),
                    removed_in=gone.get("version"),
                )
        else:
            changed = changed_sub_goals(
                now.sub_goals | then.sub_goals, digests, against_digests
            )
            outcome, interval = verdict(
                now.passed,
                now.decided,
                then.passed,
                then.decided,
                now.undecided,
                then.undecided,
            )
            pair.update(
                band=CRITERIA_CHANGED if changed else PAIRED,
                verdict=outcome,
                changed_sub_goals=changed,
            )
            if now.decided and then.decided:
                pair["difference"] = _points(
                    now.passed / now.decided - then.passed / then.decided
                )
            if interval is not None:
                pair["interval"] = {
                    "low": _points(interval[0]),
                    "high": _points(interval[1]),
                }
        pairs.append(pair)
    return pairs, _summary(pairs, current, against)


def _summary(
    pairs: list[dict[str, Any]],
    current: Mapping[str, ScenarioTrials],
    against: Mapping[str, ScenarioTrials],
) -> dict[str, Any]:
    def bands(band: str) -> int:
        return sum(pair["band"] == band for pair in pairs)

    def verdicts(outcome: str) -> int:
        # A pair judged on changed criteria is set apart, not counted as a change.
        return sum(
            pair["band"] == PAIRED and pair["verdict"] == outcome for pair in pairs
        )

    def rate(trials: Mapping[str, ScenarioTrials]) -> float | None:
        return _percent(
            sum(one.passed for one in trials.values()),
            sum(one.decided for one in trials.values()),
        )

    return {
        "paired": bands(PAIRED),
        "improved": verdicts(IMPROVED),
        "regressed": verdicts(REGRESSED),
        "no_meaningful_change": verdicts(NO_MEANINGFUL_CHANGE),
        "inconclusive": verdicts(INCONCLUSIVE),
        "criteria_changed": bands(CRITERIA_CHANGED),
        "new": bands(NEW),
        "not_applicable": bands(NOT_APPLICABLE),
        "current_pass_rate": rate(current),
        "against_pass_rate": rate(against),
        "margin": _points(MARGIN),
    }


def run_versions(
    execution_ids: Iterable[Any], labels: Mapping[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Each run's pinned ``{agent, environment, suite}`` with its ``split`` and
    ``locked_version``; an unpinned run's are null. ``labels`` are
    ``run_version_labels`` already read for these runs."""
    execution_ids = list(execution_ids)
    if labels is None:
        labels = run_version_labels(execution_ids)

    def pinned(held: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **{
                piece: held.get(f"{piece}_version")
                for piece in ("agent", "environment", "suite")
            },
            "split": held.get("split"),
            "locked_version": held.get("locked_version"),
        }

    return {
        str(one): pinned(labels.get(str(one)) or {}) for one in execution_ids if one
    }


def _pinned_id(versions: Mapping[str, Any], piece: str) -> Any:
    return (versions.get(piece) or {}).get("id")


def comparability(
    current: Mapping[str, Any], against: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Whether the verdicts between two runs mean better or worse, as ``run_versions``
    gives each. Runs without a split compare as always. A run of a split compares
    only with a run of the same split of the same environment and suite versions."""
    reasons = []
    if against is not None and (current.get("split") or against.get("split")):
        if any(
            _pinned_id(current, piece) != _pinned_id(against, piece)
            for piece in ("environment", "suite")
        ):
            reasons.append(DIFFERENT_VERSIONS)
        if current.get("split") != against.get("split"):
            reasons.append(DIFFERENT_SPLIT)
    return {"comparable": not reasons, "reasons": reasons}


def withhold_verdicts(pairs: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    """Clear every verdict and its count, keeping the pairs and their differences."""
    for pair in pairs:
        pair["verdict"] = None
    summary.update(dict.fromkeys(VERDICTS))


def sub_goal_digests(environment_version_ids: Iterable[Any]) -> dict[str, Any]:
    """Each environment version's ``documents.sub_goal_digests``, by id."""
    ids = [one for one in environment_version_ids if one]
    if not ids:
        return {}
    rows = HarnessEnvironmentVersion.no_workspace_objects.filter(
        id__in=ids
    ).values_list("id", "documents__sub_goal_digests")
    return {str(version_id): digests for version_id, digests in rows}


def changed_tests(
    suite_id: Any,
    other_suite_id: Any,
    environment_id: Any,
    other_environment_id: Any,
    keys: Iterable[str],
) -> set[str]:
    """Keys whose case is not the same test in the two runs: its content differs between the two
    suite versions, or the environment versions differ and a rule or file it cites changed."""
    from simulate.services.canonical_json import canonical_digest
    from simulate.services.harness_scenario_lifecycle import changed_refs

    keys = list(keys)
    if not keys:
        return set()

    def contents(suite: Any) -> dict[str, Any]:
        if not suite:
            return {}
        return dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=suite, scenario_key__in=keys
            ).values_list("scenario_key", "content")
        )

    now, then = contents(suite_id), contents(other_suite_id)
    changed = {
        key
        for key in now.keys() & then.keys()
        if canonical_digest(now[key] or {}) != canonical_digest(then[key] or {})
    }
    if (
        environment_id
        and other_environment_id
        and environment_id != other_environment_id
    ):
        versions = {
            str(one.id): one
            for one in HarnessEnvironmentVersion._base_manager.filter(
                id__in=[environment_id, other_environment_id]
            )
        }
        version, other = (
            versions.get(str(environment_id)),
            versions.get(str(other_environment_id)),
        )
        if version is not None and other is not None:
            changed |= set(
                changed_refs(version, now, parent_documents=other.documents or {})
            )
    return changed


def suite_members(suite_id: Any, keys: Iterable[str]) -> set[str]:
    """Which of ``keys`` are scenarios of this suite version."""
    keys = set(keys)
    if not suite_id or not keys:
        return set()
    return set(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_id, scenario_key__in=keys
        ).values_list("scenario_key", flat=True)
    )


def _suite_parents(suite_id: Any) -> dict[str, str | None]:
    """Each version of this suite's job, by id, with its ``parent``."""
    return {
        str(version_id): str(parent_id) if parent_id else None
        for version_id, parent_id in HarnessSuiteVersion.no_workspace_objects.filter(
            job_id__in=HarnessSuiteVersion.no_workspace_objects.filter(
                id=suite_id
            ).values("job_id")
        ).values_list("id", "parent_id")
    }


def _lineage(
    parents: Mapping[str, str | None], start: str, ancestor: str
) -> list[str] | None:
    """The versions from ``start`` up its parents to ``ancestor``, which is left
    out; ``None`` when the way never gets there."""
    chain: list[str] = []
    at: str | None = start
    while at != ancestor:
        if at is None or at not in parents or len(chain) >= len(parents):
            return None
        chain.append(at)
        at = parents[at]
    return chain


def suite_is_newer(suite_id: Any, other_suite_id: Any) -> bool | None:
    """Whether ``suite_id`` descends from ``other_suite_id`` along ``parent``.

    ``None`` when neither descends from the other, they are the same, or one is
    missing: their lineage can't order them.
    """
    if not suite_id or not other_suite_id or str(suite_id) == str(other_suite_id):
        return None
    parents = _suite_parents(suite_id)
    if _lineage(parents, str(suite_id), str(other_suite_id)):
        return True
    if _lineage(parents, str(other_suite_id), str(suite_id)):
        return False
    return None


def removed_keys(
    older_suite_id: Any, newer_suite_id: Any, keys: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Why each key left the suite: the version on the way whose diff removed it.

    The way is the newer suite's ``parent`` lineage back to the older suite; when
    it never gets there (a roll back branched off, a parent was deleted) nothing
    is named. A key still in the newer suite was left out of a run, not removed.
    """
    keys = set(keys) - suite_members(newer_suite_id, keys)
    if not keys or not older_suite_id or not newer_suite_id:
        return {}
    chain = _lineage(
        _suite_parents(newer_suite_id), str(newer_suite_id), str(older_suite_id)
    )
    if not chain:
        return {}
    diffs = {
        str(version_id): (number, diff)
        for version_id, number, diff in HarnessSuiteVersion.no_workspace_objects.filter(
            id__in=chain
        ).values_list("id", "version_number", "diff")
    }
    found: dict[str, dict[str, Any]] = {}
    # Oldest first, so a key removed, added back and removed again names the last.
    for version_id in reversed(chain):
        number, diff = diffs[version_id]
        removed = diff.get("removed") if isinstance(diff, Mapping) else None
        for item in removed or []:
            key = item.get("key") if isinstance(item, Mapping) else None
            if key in keys:
                found[key] = {
                    "reason": item.get("reason") or None,
                    "version": {"id": version_id, "label": f"v{number}"},
                }
    return found
