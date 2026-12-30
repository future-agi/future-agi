"""Scoring rules shared by simulation call rows and database read models."""

from __future__ import annotations

import logging
import math
import re
import reprlib
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings

from evaluations.engine.instance import resolve_pass_threshold
from simulate.models import SimulateEvalConfig
from simulate.services.run_results_v3_expressions import (
    NUMERIC_TEXT_PATTERN,
    score_text_in_range,
)
from simulate.utils import numeric_scores

logger = logging.getLogger(__name__)

# Words the read models and call rows judge by, in the order the SQL lists them.
UNMEASURED_EVAL_STATUSES = ("pending", "skipped", "error", "failed")
ERRORED_EVAL_STATUSES = ("error", "failed")
SKIPPED_EVAL_STATUSES = ("skipped",)
NATIVE_PASSED = ("pass", "passed", "true", "success", "successful")
NATIVE_FAILED = ("fail", "failed", "false", "failure", "unsuccessful")
HARNESS_ERROR = ("error", "errored", "cancelled", "canceled")
HARNESS_FAILED = ("failed", "fail", "failure")
HARNESS_INCONCLUSIVE = ("inconclusive", "unknown", "skipped")
HARNESS_PASSED = ("passed", "pass", "success", "successful")
# No pass or fail: sub-goals not applicable or inconclusive, ungraded benchmark trial, and no eval decided.
HARNESS_NO_SCORE = ("no_score", "ungraded")
DECIDED_HARNESS_STATUSES = (
    *HARNESS_PASSED,
    *HARNESS_FAILED,
    *HARNESS_INCONCLUSIVE,
    *HARNESS_NO_SCORE,
)
# Per-item diagnostic breakdown and non-gating advisory checks emitted by corpus
# verifiers (e.g. ``field:bank_name`` alongside ``document_fields.v1`` = Passed, or
# ``diagnostic:asr_error_rate.v1`` alongside ``spoken_entities.v1`` = Passed). Shown
# in the evaluation breakdown for inspection, never allowed to overturn a passing
# primary verifier or harness verdict.
DIAGNOSTIC_HARNESS_NAME_PREFIXES: tuple[str, ...] = (
    "field:",
    "entity:",
    "diagnostic:",
)


def is_diagnostic_harness_name(name: str | None) -> bool:
    """Whether a check name is a diagnostic or advisory breakdown (``field:*`` / ``entity:*`` / ``diagnostic:*``)."""
    if not isinstance(name, str):
        return False
    normalized = name.strip(" ").lower()
    return any(
        normalized.startswith(prefix) for prefix in DIAGNOSTIC_HARNESS_NAME_PREFIXES
    )


def is_diagnostic_harness_check(eval_data: Any) -> bool:
    """Whether an unconfigured native harness eval output is a per-item diagnostic breakdown."""
    if not isinstance(eval_data, dict):
        return False
    if str(eval_data.get("source") or "").strip(" ").lower() != "harness":
        return False
    return is_diagnostic_harness_name(eval_data.get("name"))


WITHHELD_UNMEASURED_HARNESS_STATUSES = (
    *HARNESS_PASSED,
    *HARNESS_NO_SCORE,
    "inconclusive",
    "unknown",
)
QUEUED_CALL_STATUSES = ("pending", "queued")
IN_PROGRESS_CALL_STATUSES = ("ongoing", "analyzing")
ERRORED_CALL_STATUSES = ("failed", "cancelled")
# A call the user stopped: its own outcome, neither an error nor a failure. A skipped scenario
# is also stored cancelled, but nobody stopped it, so it stays an error.
CANCELLED_CALL_STATUSES = ("cancelled",)
SKIPPED_HARNESS_STATUSES = ("skipped",)


def required_eval_rule_on() -> bool:
    return bool(getattr(settings, "HARNESS_EVAL_SUGGESTIONS_ENABLED", False))


def judged_by_required_evals(required_ids: Collection[str]) -> bool:
    """Only a run with an eval marked required is graded by the required-eval rule,
    so turning the rule on leaves the runs made before it graded as they were."""
    return required_eval_rule_on() and bool(required_ids)


@dataclass(frozen=True)
class EvalScoringSpec:
    output_type: str
    threshold: float | None
    reverse_output: bool
    choice_scores: dict[str, float]


@dataclass(frozen=True)
class EvalJudgement:
    outcome: str | None
    score: float | None


def _binding_setting(config: SimulateEvalConfig, name: str, fallback: Any) -> Any:
    runtime = config.config if isinstance(config.config, dict) else {}
    run_config = runtime.get("run_config")
    if isinstance(run_config, dict) and run_config.get(name) is not None:
        return run_config[name]
    if runtime.get(name) is not None:
        return runtime[name]
    return fallback


def resolve_eval_scoring_spec(config: SimulateEvalConfig) -> EvalScoringSpec:
    template = config.eval_template
    template_config = template.config if isinstance(template.config, dict) else {}
    output_type = template.output_type_normalized or (
        "pass_fail"
        if str(template_config.get("output") or "").lower() == "pass/fail"
        else "percentage"
    )
    choices = _binding_setting(config, "choice_scores", template.choice_scores or {})
    choice_scores = {}
    if isinstance(choices, dict):
        for label, value in choices.items():
            if not isinstance(value, bool | int | float):
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(numeric):
                choice_scores[str(label).strip().lower()] = numeric
    configured_threshold = _binding_setting(
        config, "pass_threshold", getattr(template, "pass_threshold", None)
    )
    try:
        threshold = resolve_pass_threshold(template, config.config)
    except (TypeError, ValueError, OverflowError):
        threshold = None
    if threshold is not None and (
        isinstance(configured_threshold, bool)
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        threshold = None
    return EvalScoringSpec(
        output_type=output_type,
        threshold=threshold,
        reverse_output=bool(
            _binding_setting(
                config, "reverse_output", template_config.get("reverse_output", False)
            )
        ),
        choice_scores=choice_scores,
    )


def score_tokens(spec: EvalScoringSpec | None) -> tuple[list[str], list[str]]:
    """The texts a stored score reads as 1.0 and as 0.0 under ``spec``."""
    positive, negative = ["true"], ["false"]
    if spec is None or spec.output_type == "pass_fail":
        positive += ["pass", "yes", "success", "successful"]
        negative += ["fail", "no", "failure", "unsuccessful"]
    if spec is None:
        positive.append("passed")
        negative.append("failed")
    return positive, negative


def warn_invalid_eval_threshold(
    config: SimulateEvalConfig, spec: EvalScoringSpec
) -> None:
    if spec.threshold is None:
        configured_threshold = _binding_setting(
            config,
            "pass_threshold",
            getattr(config.eval_template, "pass_threshold", None),
        )
        logger.warning(
            "Invalid pass_threshold %s for evaluation config %s; "
            "threshold-dependent scores remain unmeasured",
            reprlib.repr(configured_threshold)[:200],
            getattr(config, "id", None),
        )


@dataclass(frozen=True)
class LiveEval:
    config: SimulateEvalConfig
    spec: EvalScoringSpec


class LiveEvals(dict[str, LiveEval]):
    """A run test's live eval configs by id, each with its scoring spec."""

    warned = False

    def required_ids(self) -> frozenset[str]:
        from simulate.services.harness_eval_suggestions import is_required

        return frozenset(
            eval_id for eval_id, live in self.items() if is_required(live.config)
        )

    def warn_invalid_thresholds(self) -> None:
        """Log each invalid threshold once per load, by the first read that scores."""
        if not self.warned:
            self.warned = True
            for live in self.values():
                warn_invalid_eval_threshold(live.config, live.spec)


def _live_evals(run_test_ids: list[Any]) -> Iterator[LiveEval]:
    for config in SimulateEvalConfig.objects.filter(
        run_test_id__in=run_test_ids, deleted=False
    ).select_related("eval_template"):
        yield LiveEval(config, resolve_eval_scoring_spec(config))


def live_eval_specs(run_test_id: Any) -> LiveEvals:
    return LiveEvals((str(live.config.id), live) for live in _live_evals([run_test_id]))


def live_eval_specs_by_run_test(run_test_ids: Iterable[Any]) -> dict[Any, LiveEvals]:
    """Each run test's live eval configs, read in one query, keyed by the ids as given."""
    specs = {run_test_id: LiveEvals() for run_test_id in run_test_ids}
    by_text = {str(run_test_id): evals for run_test_id, evals in specs.items()}
    for live in _live_evals(list(specs)):
        by_text[str(live.config.run_test_id)][str(live.config.id)] = live
    return specs


def normalized_numeric_score(value: Any, *, pass_fail: bool = False) -> float | None:
    score = numeric_scores.normalized_numeric_score(value, pass_fail=pass_fail)
    if score is None or isinstance(value, bool):
        return score
    # A stored number, as the read models range check it: jsonb's plain text.
    text = value
    if isinstance(value, int):
        text = format(Decimal(value), "f")
    elif isinstance(value, float):
        text = format(Decimal(float.__repr__(value)), "f")
    if isinstance(text, str):
        text = text.strip().lower()
        if re.fullmatch(NUMERIC_TEXT_PATTERN, text) and not score_text_in_range(text):
            return None
    return score


def _choice_score(value: Any, scores: dict[str, float]) -> float | None:
    if isinstance(value, dict):
        value = value.get("choices", value.get("choice"))
    if isinstance(value, str):
        return scores.get(value.strip().lower())
    if isinstance(value, list):
        # Multi-choice selections are sets: repeat labels do not add more votes.
        selected = {str(item).strip().lower() for item in value}
        picked = [scores[label] for label in selected if label in scores]
        return sum(picked) / len(picked) if picked else None
    return None


def _raw_score(value: Any, spec: EvalScoringSpec) -> float | None:
    if spec.output_type == "deterministic" and spec.choice_scores:
        choice = _choice_score(value, spec.choice_scores)
        if choice is not None:
            return max(0.0, min(1.0, choice))
    if isinstance(value, dict):
        value = next(
            (
                value[key]
                for key in ("score", "result", "output", "choice", "value")
                if value.get(key) is not None
            ),
            None,
        )
    if isinstance(value, str) and spec.output_type == "pass_fail":
        token = value.strip().lower()
        if token in {"pass", "true", "yes", "success", "successful"}:
            return 1.0
        if token in {"fail", "false", "no", "failure", "unsuccessful"}:
            return 0.0
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return 1.0 if value.strip().lower() == "true" else 0.0
    return normalized_numeric_score(value, pass_fail=spec.output_type == "pass_fail")


def judge_stored_eval(eval_data: Any, spec: EvalScoringSpec) -> EvalJudgement:
    if not isinstance(eval_data, dict):
        return EvalJudgement(None, None)
    status = str(eval_data.get("status") or "").strip().lower()
    if status in ERRORED_EVAL_STATUSES:
        return EvalJudgement("error", None)
    if status in {"pending", "skipped"}:
        return EvalJudgement(None, None)
    value = eval_data.get("output")
    stored_output_type = str(eval_data.get("output_type") or "").strip().lower()
    if spec.output_type == "pass_fail" or stored_output_type in {
        "pass/fail",
        "pass_fail",
    }:
        if isinstance(value, dict) and isinstance(value.get("failure"), bool):
            passed = not value["failure"]
            return EvalJudgement("passed" if passed else "failed", float(passed))
        if isinstance(value, str):
            final = value.strip().lower()
            if final in {"passed", "failed"}:
                return EvalJudgement(final, 1.0 if final == "passed" else 0.0)

    if spec.threshold is None:
        return EvalJudgement(None, None)

    score = _raw_score(value, spec)
    if score is None:
        return EvalJudgement(None, None)
    passed = score > 0 if spec.output_type == "pass_fail" else score >= spec.threshold
    if spec.reverse_output:
        passed = not passed
        score = 1.0 - score
    return EvalJudgement("passed" if passed else "failed", score)
