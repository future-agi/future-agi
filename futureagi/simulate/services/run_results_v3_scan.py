"""A run's per-call values for the unfiltered v3 calls page, read in one scan.

``run_calls_queryset`` derives every value in SQL, with correlated subqueries
per call. This reads the stored fields once and applies the same rules in
Python, including PostgreSQL's JSON text and NULL semantics, so its rows equal
``_call_values`` over that queryset.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any, TypedDict, cast

from django.core.cache import cache
from django.db import connections, router
from django.db.models import TextField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import CallExecution, HarnessSuiteMember, TestExecution
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.scenarios import Scenarios
from simulate.selectors.live_run_status import is_machine_scenario_name
from simulate.services.harness_scenarios import (
    AuthoredPick,
    authored_candidates,
    member_key,
)
from simulate.services.run_reliability_v3 import (
    ScenarioCounts,
    TrialPass,
    rollup_trial_outcome,
    run_ended,
    scenario_counts,
    scenario_result,
    stopped_skip,
    trial_number,
    trial_pass_from,
)
from simulate.services.run_results_v3 import _row_dimensions
from simulate.services.run_results_v3_expressions import (
    LABEL_SPACE_CLASS,
    NUMERIC_JSON_PATTERN,
    NUMERIC_TEXT_PATTERN,
    score_text_in_range,
)
from simulate.services.run_results_v3_queries import UNGROUPED, call_actor_keys
from simulate.services.run_results_v3_scoring import (
    CANCELLED_CALL_STATUSES,
    ERRORED_CALL_STATUSES,
    ERRORED_EVAL_STATUSES,
    HARNESS_ERROR,
    HARNESS_FAILED,
    HARNESS_INCONCLUSIVE,
    HARNESS_NO_SCORE,
    HARNESS_PASSED,
    IN_PROGRESS_CALL_STATUSES,
    NATIVE_FAILED,
    NATIVE_PASSED,
    QUEUED_CALL_STATUSES,
    SKIPPED_EVAL_STATUSES,
    SKIPPED_HARNESS_STATUSES,
    UNMEASURED_EVAL_STATUSES,
    WITHHELD_UNMEASURED_HARNESS_STATUSES,
    EvalScoringSpec,
    LiveEvals,
    judged_by_required_evals,
    live_eval_specs,
    live_eval_specs_by_run_test,
    score_tokens,
)
from simulate.services.scoring_status import SCORING_ROW_FIELDS, scoring_sql
from simulate.types import WORKER_SUBJECT_PREFIX
from simulate.utils.processing_outcomes import (
    REASON_INPUT_MISSING,
    is_concurrency_limit_failure,
)

# The orderings the scan reproduces, as ``apply_run_call_query`` writes them.
ORDERINGS = {
    "-started_at": "ce.started_at DESC, ce.id ASC",
    "started_at": "ce.started_at ASC, ce.id ASC",
}

# Terminal statuses are cached at the page/watermark layer in ``run_results_v3_page``;
# incremental per-call MVCC polling applies only to active/live runs.
_TERMINAL_EXECUTION_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)


class _Number(str):
    """A JSON number, kept as the text PostgreSQL printed."""


# A JSON path that does not exist: SQL NULL, unlike JSON ``null``.
MISSING: Any = object()
Truth = bool | None


def _loads(text: str) -> Any:
    return json.loads(text, parse_int=_Number, parse_float=_Number)


def _get(value: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return MISSING
        value = value[key]
    return value


def _dump(value: Any) -> str:
    """jsonb's text output for a parsed value."""
    if isinstance(value, _Number):
        return str(value)
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_dump(item) for item in value) + "]"
    return (
        "{"
        + ", ".join(
            f"{json.dumps(key, ensure_ascii=False)}: {_dump(item)}"
            for key, item in value.items()
        )
        + "}"
    )


def _text(value: Any) -> str | None:
    """``->>``: SQL NULL for a missing path or JSON null."""
    if value is MISSING or value is None:
        return None
    if isinstance(value, str):
        return str(value)
    return _dump(value)


def _type(value: Any) -> str | None:
    """``jsonb_typeof``."""
    if value is MISSING:
        return None
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, _Number):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _is_string(value: Any) -> bool:
    return isinstance(value, str) and not isinstance(value, _Number)


def _has_key(value: Any, key: str) -> Truth:
    """jsonb ``?``."""
    if value is MISSING:
        return None
    if isinstance(value, dict):
        return key in value
    if isinstance(value, list):
        return any(_is_string(item) and item == key for item in value)
    return _is_string(value) and value == key


def _and(*values: Truth) -> Truth:
    if any(value is False for value in values):
        return False
    return None if any(value is None for value in values) else True


def _or(*values: Truth) -> Truth:
    if any(value is True for value in values):
        return True
    return None if any(value is None for value in values) else False


def _not(value: Truth) -> Truth:
    return None if value is None else not value


def _equals(left: str | None, right: str) -> Truth:
    return None if left is None else left == right


def _normalized(text: str | None) -> str | None:
    """``lower(btrim(...))``."""
    # SQL lower() follows the database locale; this matches it for ASCII only.
    return None if text is None else text.strip(" ").lower()


def _not_empty(text: str | None) -> str | None:
    return None if text == "" else text


_STATUS_UNMEASURED = frozenset(UNMEASURED_EVAL_STATUSES)
_STATUS_ERRORED = frozenset(ERRORED_EVAL_STATUSES)
_STATUS_SKIPPED = frozenset(SKIPPED_EVAL_STATUSES)


def _status(evals: Any, eval_id: str) -> str:
    return _normalized(_not_empty(_text(_get(evals, eval_id, "status"))) or "")


def _measured(evals: Any, eval_id: str) -> Truth:
    """``_eval_measured_q``."""
    return _and(
        _has_key(evals, eval_id), _status(evals, eval_id) not in _STATUS_UNMEASURED
    )


def _has_status(evals: Any, eval_id: str, statuses: frozenset[str]) -> Truth:
    return _and(_has_key(evals, eval_id), _status(evals, eval_id) in statuses)


def _errored(evals: Any, eval_id: str) -> Truth:
    """``_eval_errored_q``."""
    return _has_status(evals, eval_id, _STATUS_ERRORED)


def _skipped(evals: Any, eval_id: str) -> Truth:
    """``_eval_skipped_q``."""
    return _has_status(evals, eval_id, _STATUS_SKIPPED)


def _input_missing(evals: Any, eval_id: str) -> Truth:
    """``_eval_input_missing_q``."""
    reason = _text(_get(evals, eval_id, "reason_code"))
    return _and(
        _has_key(evals, eval_id),
        None if reason is None else reason == REASON_INPUT_MISSING,
    )


def _not_scored(evals: Any, eval_id: str) -> Truth:
    """The ``errored_eval`` an outcome reads: an error, or an input that was empty."""
    return _or(_errored(evals, eval_id), _input_missing(evals, eval_id))


_NUMERIC_TEXT = re.compile(NUMERIC_TEXT_PATTERN)
_JSON_NUMBER_TEXT = re.compile(NUMERIC_JSON_PATTERN)
_SPACE = LABEL_SPACE_CLASS + "*"


def _numeric_score(normalized: str | None, pass_fail: bool) -> float | None:
    """``NormalizedEvalNumber``."""
    if normalized is None or not _NUMERIC_TEXT.fullmatch(normalized):
        return None
    if not score_text_in_range(normalized):
        return None
    number = float(normalized)
    if pass_fail:
        return 1.0 if number > 0.0 else 0.0
    if number > 1.0:
        number /= 100.0
    return min(max(number, 0.0), 1.0)


def _safe_float(text: str | None) -> float | None:
    """``_safe_json_float``."""
    return (
        float(text) if text is not None and _JSON_NUMBER_TEXT.fullmatch(text) else None
    )


def _strings(value: Any, depth: int = 3) -> Iterable[Any]:
    """The items a lax ``$[*] ? (@ like_regex ...)`` tests.

    The accessor, the filter and the regex each unwrap one array level.
    """
    if isinstance(value, list) and depth:
        for item in value:
            yield from _strings(item, depth - 1)
    else:
        yield value


def _matches_any(value: Any, pattern: re.Pattern[str]) -> Truth:
    """``jsonb_path_exists(value, '$[*] ? (@ like_regex ...)')`` in lax mode."""
    if value is MISSING:
        return None
    return any(
        _is_string(item) and pattern.fullmatch(item) is not None
        for item in _strings(value)
    )


_ZERO, _ONE = Decimal("0.0"), Decimal("1.0")
_MIN_SIG_DIGITS, _MAX_DISPLAY_SCALE = 16, 1000


def _numeric_literal(value: float) -> Decimal:
    """A Python float as the numeric literal PostgreSQL receives for it."""
    return Decimal(repr(value))


def _scale(value: Decimal) -> int:
    return max(0, -int(value.as_tuple().exponent))


def _leading_group(value: Fraction) -> tuple[int, int]:
    """Weight and value of the first non-zero base-10000 digit of a ``numeric``."""
    value = abs(value)
    if not value:
        return 0, 0
    weight = 0
    while value >= 10000:
        value /= 10000
        weight += 1
    while value < 1:
        value *= 10000
        weight -= 1
    return weight, int(value)


def _numeric_divide(dividend: Decimal, divisor: Decimal) -> Decimal:
    """``numeric / numeric`` at the scale PostgreSQL's ``select_div_scale`` picks."""
    # Mirrors select_div_scale in PostgreSQL's numeric.c, verified against 16.
    # TODO: drop if call scores are ever stored instead of computed.
    exact_dividend, exact_divisor = Fraction(dividend), Fraction(divisor)
    weight1, digit1 = _leading_group(exact_dividend)
    weight2, digit2 = _leading_group(exact_divisor)
    quotient_weight = weight1 - weight2 - (1 if digit1 <= digit2 else 0)
    scale = max(
        _MIN_SIG_DIGITS - quotient_weight * 4, _scale(dividend), _scale(divisor), 0
    )
    scale = min(scale, _MAX_DISPLAY_SCALE)
    scaled = exact_dividend / exact_divisor * 10**scale
    # Half away from zero, as numeric rounds.
    rounded = math.floor(abs(scaled) + Fraction(1, 2))
    return Decimal(-rounded if scaled < 0 else rounded).scaleb(-scale)


class _EvalScore:
    """``_expanded_eval_score`` for one evaluation."""

    def __init__(self, eval_id: str, spec: EvalScoringSpec | None):
        self.eval_id = eval_id
        self.spec = spec
        self.pass_fail = spec is not None and spec.output_type == "pass_fail"
        self.choice_scores = (
            spec.choice_scores
            if spec is not None and spec.output_type == "deterministic"
            else {}
        )
        positive, negative = score_tokens(spec)
        self.positive, self.negative = frozenset(positive), frozenset(negative)
        self.choice_patterns = {
            label: re.compile(_SPACE + re.escape(label) + _SPACE, re.IGNORECASE)
            for label in self.choice_scores
        }

    def __call__(self, evals: Any) -> float | None:
        if _not(_measured(evals, self.eval_id)) is True:
            return None
        output = _get(evals, self.eval_id, "output")
        raw_text = next(
            (
                text
                for key in ("score", "result", "output", "choice", "value")
                if (text := _text(_get(output, key))) is not None
            ),
            _text(output),
        )
        normalized = _normalized(raw_text)
        numeric = _numeric_score(normalized, self.pass_fail)
        if self.spec is None and _type(output) == "object":
            return numeric if _type(_get(output, "score")) == "number" else None
        if self.choice_scores:
            output_text = _normalized(_not_empty(_text(output)))
            choice_text = _normalized(_not_empty(_text(_get(output, "choice"))))
            no_choices = _not(_has_key(output, "choices"))
            for label, score in self.choice_scores.items():
                exact = _or(
                    _equals(output_text, label),
                    _and(_equals(choice_text, label), no_choices),
                )
                if exact is True:
                    return min(max(float(score), 0.0), 1.0)
        if normalized in self.positive:
            raw = 1.0
        elif normalized in self.negative:
            raw = 0.0
        else:
            raw = numeric
        if not self.choice_scores:
            return raw
        # The weights reach SQL as numeric literals, so this mean is numeric.
        weighted, count = _ZERO, _ZERO
        choices = _get(output, "choices")
        for label, weight in self.choice_scores.items():
            pattern = self.choice_patterns[label]
            if _or(_matches_any(output, pattern), _matches_any(choices, pattern)):
                weighted += _numeric_literal(weight)
                count += _ONE
        if count > _ZERO:
            return float(min(max(_numeric_divide(weighted, count), _ZERO), _ONE))
        return raw


Verdict = tuple[float | None, Truth, Truth]


class _ConfiguredVerdict:
    """``_configured_eval_verdict``: (score, passed, failed)."""

    def __init__(self, eval_id: str, spec: EvalScoringSpec):
        self.eval_id = eval_id
        self.spec = spec
        self.raw_score = (
            _EvalScore(eval_id, spec) if spec.threshold is not None else None
        )

    def __call__(self, evals: Any) -> Verdict:
        eval_id, spec = self.eval_id, self.spec
        output = _normalized(_not_empty(_text(_get(evals, eval_id, "output"))))
        failure = _get(evals, eval_id, "output", "failure")
        final_pass = _or(
            _equals(output, "passed"), None if failure is MISSING else failure is False
        )
        final_fail = _or(
            _equals(output, "failed"), None if failure is MISSING else failure is True
        )
        if spec.output_type != "pass_fail":
            stored_type = _normalized(
                _not_empty(_text(_get(evals, eval_id, "output_type")))
            )
            stored_verdict = (
                None
                if stored_type is None
                else stored_type in {"pass/fail", "pass_fail"}
            )
            final_pass = _and(final_pass, stored_verdict)
            final_fail = _and(final_fail, stored_verdict)
        measured = _measured(evals, eval_id)
        raw = self.raw_score(evals) if self.raw_score is not None else None
        if _not(measured) is True:
            score = None
        elif final_pass is True:
            score = 1.0
        elif final_fail is True:
            score = 0.0
        elif spec.reverse_output:
            score = None if raw is None else 1.0 - raw
        else:
            score = raw
        if spec.threshold is None:
            return score, _and(measured, final_pass), _and(measured, final_fail)
        if raw is None:
            raw_pass = raw_fail = None
        elif spec.output_type == "pass_fail":
            raw_pass, raw_fail = raw > 0.0, raw <= 0.0
        else:
            raw_pass, raw_fail = raw >= spec.threshold, raw < spec.threshold
        if final_pass is True:
            passed: Truth = True
        elif final_fail is True:
            passed = False
        else:
            passed = raw_fail if spec.reverse_output else raw_pass
        if final_fail is True:
            failed: Truth = True
        elif final_pass is True:
            failed = False
        else:
            failed = raw_pass if spec.reverse_output else raw_fail
        return score, _and(measured, passed), _and(measured, failed)


_NATIVE_PASSED = frozenset(NATIVE_PASSED)
_NATIVE_FAILED = frozenset(NATIVE_FAILED)


def _native_verdicts(entry: Any) -> tuple[bool, bool, bool]:
    """``_NativeHarnessVerdict`` for one unconfigured entry: (failed, errored, passed)."""
    if not isinstance(entry, dict) or _text(entry.get("source", MISSING)) != "harness":
        return False, False, False
    # lower() as in _normalized: equal to SQL's for ASCII only.
    status = (_text(entry.get("status", MISSING)) or "").strip(" ").lower()
    if status in _STATUS_ERRORED:
        return False, True, False
    output = entry.get("output", MISSING)
    if status in _STATUS_UNMEASURED or _type(output) not in {"string", "boolean"}:
        return False, False, False
    token = _normalized(_text(output))
    return token in _NATIVE_FAILED, False, token in _NATIVE_PASSED


_HARNESS_ERROR = frozenset(HARNESS_ERROR)
_HARNESS_FAILED = frozenset(HARNESS_FAILED)
_HARNESS_INCONCLUSIVE = frozenset(HARNESS_INCONCLUSIVE)
_HARNESS_PASSED = frozenset(HARNESS_PASSED)
_HARNESS_NO_SCORE = frozenset(HARNESS_NO_SCORE)
_WITHHELD_UNMEASURED_HARNESS_STATUSES = frozenset(WITHHELD_UNMEASURED_HARNESS_STATUSES)


def _outcome(
    status: str,
    harness_status: str | None,
    failed: Truth,
    errored: Truth,
    passed: Truth,
    failed_required: Truth = False,
    errored_required: Truth = False,
    skipped_required: Truth = False,
    *,
    agent_failed: bool = False,
    by_required: bool = False,
    withheld: bool = False,
    concurrency_limit_error: bool = False,
) -> str:
    """The ``result_outcome`` CASE, in its order."""
    if status in QUEUED_CALL_STATUSES:
        return "queued"
    if status in IN_PROGRESS_CALL_STATUSES:
        return "in_progress"
    if status in CANCELLED_CALL_STATUSES:
        return "error" if harness_status in SKIPPED_HARNESS_STATUSES else "cancelled"
    if harness_status in _HARNESS_ERROR and agent_failed:
        # The trial ended on the agent's own failure (it stalled, it hung up): the agent failed it.
        return "failed"
    if harness_status in _HARNESS_ERROR or status in ERRORED_CALL_STATUSES:
        return "error"
    if concurrency_limit_error:
        return "error"
    if status != "completed":
        return "inconclusive"
    if by_required:
        return _outcome_by_required(
            harness_status,
            failed,
            errored,
            passed,
            failed_required,
            errored_required,
            skipped_required,
            withheld=withheld,
        )
    if harness_status in _HARNESS_FAILED or failed is True:
        return "failed"
    if withheld:
        return "inconclusive"
    if harness_status in _HARNESS_NO_SCORE and passed is not True:
        return "no_score"
    if errored is True or harness_status in _HARNESS_INCONCLUSIVE:
        return "inconclusive"
    if harness_status in _HARNESS_PASSED or passed is True:
        return "passed"
    return "inconclusive"


def _outcome_by_required(
    harness_status: str | None,
    failed: Truth,
    errored: Truth,
    passed: Truth,
    failed_required: Truth,
    errored_required: Truth,
    skipped_required: Truth,
    *,
    withheld: bool = False,
) -> str:
    if harness_status in _HARNESS_FAILED:
        return "failed"
    if failed_required is True and (
        harness_status in _HARNESS_NO_SCORE
        or harness_status in _HARNESS_INCONCLUSIVE
        or harness_status in _HARNESS_PASSED
    ):
        return "failed"
    if withheld and (
        harness_status in _HARNESS_NO_SCORE
        or harness_status in _HARNESS_INCONCLUSIVE
        or harness_status in _HARNESS_PASSED
    ):
        return "inconclusive"
    if harness_status in _HARNESS_NO_SCORE:
        return "no_score"
    if harness_status in _HARNESS_INCONCLUSIVE:
        return "inconclusive"
    if harness_status in _HARNESS_PASSED:
        return (
            "inconclusive"
            if (errored_required is True or skipped_required is True)
            else "passed"
        )
    if failed is True:
        return "failed"
    if withheld:
        return "inconclusive"
    if errored is True or skipped_required is True:
        return "inconclusive"
    if passed is True:
        return "passed"
    return "inconclusive"


_ENTRY_KEYS = ("status", "output", "output_type", "source", "reason_code")
# Entry text a memo may hold before it starts over; it only saves re-judging.
_MEMO_TEXT_LIMIT = 16 * 1024 * 1024


class _Memo(dict[Any, Any]):
    """A memo keyed by entry text that empties once it holds too much text."""

    def __init__(self) -> None:
        super().__init__()
        self.text_size = 0

    def remember(self, key: Any, text: str | None, value: Any) -> Any:
        size = len(text) if text is not None else 0
        if self.text_size + size > _MEMO_TEXT_LIMIT:
            self.clear()
            self.text_size = 0
        self[key] = value
        self.text_size += size
        return value


class _Judge:
    """Scores and verdicts for a run's calls, memoised per stored entry.

    Calls of a run repeat the same few eval entries, so each distinct entry is
    judged once.
    """

    def __init__(
        self,
        specs: dict[str, EvalScoringSpec],
        column_ids: list[str],
        required: frozenset[str] = frozenset(),
    ):
        self.required = required
        self.verdicts = {
            eval_id: _ConfiguredVerdict(eval_id, spec)
            for eval_id, spec in specs.items()
        }
        self.column_ids = column_ids
        self.scores = {
            eval_id: _EvalScore(eval_id, None)
            for eval_id in column_ids
            if eval_id not in specs
        }
        self._parsed = _Memo()
        self._verdicts = _Memo()
        self._scores = _Memo()
        self._natives = _Memo()

    def _entry(self, text: str) -> Any:
        """One entry from its ``[status, output, output_type, source, reason_code]`` text."""
        if (entry := self._parsed.get(text, MISSING)) is MISSING:
            values = _loads(text)
            # Absent keys read as JSON null here; no rule below tells them apart.
            entry = self._parsed.remember(
                text, text, dict(zip(_ENTRY_KEYS, values, strict=True))
            )
        return entry

    def _single(self, eval_id: str, text: str | None) -> dict[str, Any]:
        return {} if text is None else {eval_id: self._entry(text)}

    def _verdict(self, eval_id: str, text: str | None) -> tuple[Verdict, Truth, Truth]:
        key = (eval_id, text)
        if (cached := self._verdicts.get(key)) is not None:
            return cast(tuple[Verdict, Truth, Truth], cached)
        evals = self._single(eval_id, text)
        judged = (
            self.verdicts[eval_id](evals),
            _not_scored(evals, eval_id),
            _skipped(evals, eval_id),
        )
        self._verdicts.remember(key, text, judged)
        return judged

    def _score(self, eval_id: str, text: str | None) -> float | None:
        key = (eval_id, text)
        if key not in self._scores:
            return self._scores.remember(
                key, text, self.scores[eval_id](self._single(eval_id, text))
            )
        return self._scores[key]

    def _native(self, text: str) -> tuple[bool, bool, bool]:
        if (judged := self._natives.get(text)) is None:
            judged = self._natives.remember(
                text, text, _native_verdicts(self._entry(text))
            )
        return judged

    def judge_entries(
        self, entries: dict[str, str]
    ) -> tuple[dict[str, float | None], Truth, Truth, Truth, Truth, Truth, Truth]:
        """Judge an object of entries: (scores, failed, errored, passed, failed_required,
        errored_required, skipped_required)."""
        judged = {
            eval_id: self._verdict(eval_id, entries.get(eval_id))
            for eval_id in self.verdicts
        }
        natives = [
            self._native(text)
            for key, text in entries.items()
            if key not in self.verdicts
        ]
        scores = {
            eval_id: (
                judged[eval_id][0][0]
                if eval_id in judged
                else self._score(eval_id, entries.get(eval_id))
            )
            for eval_id in self.column_ids
        }
        return (
            scores,
            _or(
                *(verdict[2] for verdict, _, _ in judged.values()),
                any(n[0] for n in natives),
            ),
            _or(
                *(errored for _, errored, _ in judged.values()),
                any(n[1] for n in natives),
            ),
            _or(
                *(verdict[1] for verdict, _, _ in judged.values()),
                any(n[2] for n in natives),
            ),
            _or(
                *(
                    verdict[2]
                    for eval_id, (verdict, _, _) in judged.items()
                    if eval_id in self.required
                ),
                False,
            ),
            _or(
                *(
                    errored
                    for eval_id, (_, errored, _) in judged.items()
                    if eval_id in self.required
                ),
                False,
            ),
            _or(
                *(
                    skipped
                    for eval_id, (_, _, skipped) in judged.items()
                    if eval_id in self.required
                ),
                False,
            ),
        )

    def judge_value(
        self, evals: Any
    ) -> tuple[dict[str, float | None], Truth, Truth, Truth, Truth, Truth, Truth]:
        """Judge eval outputs that are not an object, or SQL NULL as ``MISSING``."""
        judged = {eval_id: verdict(evals) for eval_id, verdict in self.verdicts.items()}
        scores = {
            eval_id: (
                judged[eval_id][0] if eval_id in judged else self.scores[eval_id](evals)
            )
            for eval_id in self.column_ids
        }
        # Only an object holds native checks.
        return (
            scores,
            _or(*(verdict[2] for verdict in judged.values()), False),
            _or(*(_not_scored(evals, eval_id) for eval_id in self.verdicts), False),
            _or(*(verdict[1] for verdict in judged.values()), False),
            _or(
                *(
                    verdict[2]
                    for eval_id, verdict in judged.items()
                    if eval_id in self.required
                ),
                False,
            ),
            _or(
                *(
                    _not_scored(evals, eval_id)
                    for eval_id in self.verdicts
                    if eval_id in self.required
                ),
                False,
            ),
            _or(
                *(
                    _skipped(evals, eval_id)
                    for eval_id in self.verdicts
                    if eval_id in self.required
                ),
                False,
            ),
        )


# Each eval entry is cut down to the keys the rules read, as one JSON array per
# entry, keyed and separated by control characters that JSON text escapes.
_ENTRIES_START, _ENTRY_SEPARATOR, _KEY_SEPARATOR = "\x1d", "\x1e", "\x1f"
_SCAN_BATCH_SIZE = 1000
_LIVE_ROW_CACHE_VERSION = "simulate:v3:live-scan:v2"
_LIVE_ROW_CACHE_TIMEOUT = 5 * 60
logger = logging.getLogger(__name__)
_VERSION_SCAN_SQL = """
SELECT ce.id,
  ce.xmin::text || ':' || ce.cmin::text || ':' || ce.ctid::text
    || ':' || s.xmin::text || ':' || s.cmin::text || ':' || s.ctid::text
FROM {calls_table} ce
JOIN {scenarios_table} s ON s.id = ce.scenario_id
WHERE ce.test_execution_id = %s AND NOT ce.deleted
ORDER BY {ordering}
"""
_HOSTED_LINKS_FP_SQL = """
SELECT
  (SELECT count(*)::text || ':' || COALESCE(
      sum(hashtext(id::text || ':' || xmin::text || ':' || cmin::text || ':' || ctid::text)::bigint), 0
    )::text
   FROM {scenario_reg_table}
   WHERE job_id = ANY(%s::uuid[])),
  (SELECT count(*)::text || ':' || COALESCE(
      sum(hashtext(id::text || ':' || xmin::text || ':' || cmin::text || ':' || ctid::text)::bigint), 0
    )::text
   FROM {harness_exec_table}
   WHERE job_id = ANY(%s::uuid[]))
"""
_SCAN_SQL = """
SELECT ce.id, ce.status, ce.surface_measurement_status, ce.duration_seconds,
  ce.avg_agent_latency_ms::float8, ce.customer_cost_cents::float8,
  ce.avg_stop_time_after_interruption_ms, ce.ai_interruption_count, ce.row_id,
  ce.scenario_id,
  NULLIF(ce.call_metadata #>> '{{hosted_harness_receipt,scenario_key}}', ''),
  ce.call_metadata ->> 'harness_trial_index',
  (ce.call_metadata #> '{{harness_call_actors,summary}}')::text,
  CASE WHEN jsonb_typeof(ce.call_metadata -> 'harness_outcome_status') = 'string'
    THEN ce.call_metadata ->> 'harness_outcome_status' END,
  COALESCE(ce.call_metadata -> 'harness_verdict_withheld' = 'true'::jsonb, false),
  COALESCE(
    (ce.call_metadata -> 'alk_visual_artifacts') ?| ARRAY['rlds_trajectory', 'timeline'],
    false
  ),
  ce.call_metadata #>> '{{hosted_harness_receipt,failure,domain}}',
  EXISTS (SELECT 1 FROM simulate_hosted_harness_scenario r WHERE r.call_execution_id = ce.id
    AND NOT r.deleted AND r.job_id = ANY(%s::uuid[])) OR
  EXISTS (SELECT 1 FROM simulate_hosted_harness_execution t WHERE t.call_execution_id = ce.id
    AND NOT t.deleted AND t.job_id = ANY(%s::uuid[])),
  NULLIF(ce.call_metadata ->> 'harness_scenario_key', ''),
  NULLIF(ce.call_metadata ->> 'use_case', ''),
  NULLIF(ce.call_metadata #>> '{{surface_task,category}}', ''),
  NULLIF(s.metadata #>> '{{surface_task,category}}', ''),
  (ce.call_metadata ? 'alk_visual_artifacts'),
  NULLIF(ce.call_metadata ->> 'goal', ''),
  NULLIF(ce.call_metadata #>> '{{row_data,use_case}}', ''),
  NULLIF(ce.call_metadata #>> '{{row_data,goal}}', ''),
  ce.conversation_metrics_data ->> 'avg_latency_ms',
  ce.conversation_metrics_data ->> 'turn_count',
  ce.conversation_metrics_data ->> 'bot_message_count',
  ce.conversation_metrics_data ->> 'total_tokens',
  ce.conversation_metrics_data ->> 'csat_score',
  CASE WHEN jsonb_typeof(ce.eval_outputs) = 'object' THEN chr(29) || COALESCE((
    SELECT string_agg(
      to_json(e.key)::text || chr(31) || '['
      || COALESCE((e.value -> 'status')::text, 'null') || ','
      || COALESCE((e.value -> 'output')::text, 'null') || ','
      || COALESCE((e.value -> 'output_type')::text, 'null') || ','
      || COALESCE((e.value -> 'source')::text, 'null') || ','
      || COALESCE((e.value -> 'reason_code')::text, 'null') || ']',
      chr(30))
    FROM jsonb_each(ce.eval_outputs) e
    -- A worker's own check is shown beside the task's verdict, never part of the call's outcome.
    WHERE left(COALESCE(e.value ->> 'subject', ''), {worker_prefix_length}) <> '{worker_prefix}'), '')
  ELSE ce.eval_outputs::text END,
  ce.ended_reason, ce.error_message,
  (ce.eval_outputs IS NULL OR ce.eval_outputs = '{{}}'::jsonb),
  NULLIF(s.metadata ->> 'use_case', ''), NULLIF(s.metadata ->> 'goal', ''),
  s.name, s.scenario_type, s.dataset_id,
  ce.ce_xmin::text || ':' || ce.ce_cmin::text || ':' || ce.ce_ctid::text
    || ':' || s.xmin::text || ':' || s.cmin::text || ':' || s.ctid::text,
  {scoring}
FROM (
  SELECT id, xmin AS ce_xmin, cmin AS ce_cmin, ctid AS ce_ctid,
    status, surface_measurement_status, duration_seconds, avg_agent_latency_ms, customer_cost_cents,
    avg_stop_time_after_interruption_ms, ai_interruption_count, row_id,
    scenario_id, started_at, conversation_metrics_data,
    created_at, completed_at, ended_at, overall_score,
    ended_reason, error_message,
    -- Decompress each large JSON column once per row, not once per reference.
    jsonb_path_query_first(call_metadata, '$') AS call_metadata,
    jsonb_path_query_first(eval_outputs, '$') AS eval_outputs
  FROM {calls_table}
  WHERE test_execution_id = %s AND NOT deleted{call_filter}
  -- Keeps the planner from inlining this subquery and undoing the single read.
  OFFSET 0
) ce
JOIN {scenarios_table} s ON s.id = ce.scenario_id
ORDER BY {ordering}
"""
_CALL_FILTER = " AND id = ANY(%s::uuid[])"
# ``scoring_values``' projection over the same row, in ``SCORING_ROW_FIELDS`` order
# after ``status``; NULLs when the caller reads no scoring field.
_SCORING_SQL = ", ".join(
    ("ce.created_at", "ce.completed_at", "ce.ended_at", "ce.overall_score")
    + scoring_sql("ce")
)
_SCORING_COLUMNS = 4 + len(scoring_sql("ce"))
_NO_SCORING_SQL = ", ".join(["NULL"] * _SCORING_COLUMNS)
_CALLS_TABLE = CallExecution._meta.db_table


def _member_values(content: Any) -> dict[str, Any]:
    """A pinned suite member's values, in the picked scenario's shape.

    The member is authoritative, as in the SQL read model: a value it lacks reads
    empty rather than falling back to the authored scenario's.
    """
    if not isinstance(content, dict):
        content = {}
    persona = content.get("persona") if isinstance(content.get("persona"), dict) else {}
    coverage = (
        content.get("coverage") if isinstance(content.get("coverage"), dict) else {}
    )
    surface_task = (
        content.get("surface_task")
        if isinstance(content.get("surface_task"), dict)
        else {}
    )
    sub_goals = content.get("sub_goals")
    return {
        "use_case": _text_or_none(content.get("use_case")),
        "surface_category": _text_or_none(surface_task.get("category")),
        "name": _text_or_none(content.get("name")),
        "instruction": _text_or_none(content.get("instruction")),
        "persona_name": _text_or_none(persona.get("name")),
        "sub_goals_text": None if sub_goals is None else json.dumps(sub_goals),
        "accent": _text_or_none(persona.get("accent")),
        "age_group": _text_or_none(persona.get("age_group")),
        "overlay": _text_or_none(coverage.get("overlay")),
        "task": _text_or_none(coverage.get("task")),
    }


def _text_or_none(value: Any) -> str | None:
    # The SQL read uses ->>, which renders non-strings as JSON text.
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value)


_SCENARIO_FIELDS = (
    "job_id",
    "scenario_key",
    "call_execution_id",
    "created_at",
    "use_case",
    "sub_goals_text",
    "accent",
    "age_group",
    "overlay",
    "task",
    "name",
    "instruction",
    "persona_name",
)


def _keeps_own_name(name: str, scenario_type: str, dataset_id: Any) -> bool:
    return bool(
        scenario_type != Scenarios.ScenarioTypes.DATASET
        and dataset_id is None
        and name
        and not is_machine_scenario_name(name)
    )


def _level(value: str | None) -> str:
    return UNGROUPED if value is None or value == "" else value


def _entries(text: str, keys: dict[str, str]) -> dict[str, str]:
    """An eval outputs object's entries by key, each as its entry text.

    ``keys`` memoises decoded keys, which repeat on every call of a run.
    """
    entries = {}
    if len(text) > 1:
        for part in text[1:].split(_ENTRY_SEPARATOR):
            key, _, entry = part.partition(_KEY_SEPARATOR)
            if (decoded := keys.get(key)) is None:
                decoded = keys[key] = json.loads(key)
            entries[decoded] = entry
    return entries


def _live_scan_cache_key(
    execution: TestExecution,
    columns: list[dict[str, str]],
    live_evals: LiveEvals,
    required: frozenset[str],
    jobs: list[tuple[Any, ...]],
) -> str:
    """Cache key for incremental per-call MVCC row reuse on active runs."""
    eval_specs = sorted(
        (
            eval_id,
            live.spec.output_type,
            live.spec.threshold,
            live.spec.reverse_output,
            sorted(live.spec.choice_scores.items()),
            eval_id in required,
        )
        for eval_id, live in live_evals.items()
    )
    job_specs = [
        (
            str(job_id),
            None if env_id is None else str(env_id),
            None if suite_id is None else str(suite_id),
            bool(deleted),
        )
        for job_id, env_id, suite_id, deleted in jobs
    ]
    payload = {
        "execution_status": str(execution.status),
        "columns": [str(column["id"]) for column in columns],
        "evals": eval_specs,
        "jobs": job_specs,
    }
    digest = hashlib.sha1(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()
    return f"{_LIVE_ROW_CACHE_VERSION}:{execution.id}:{digest}"


def _hosted_links_fingerprint(
    cursor: Any,
    scenario_jobs: Collection[Any],
    live_jobs: Sequence[str],
) -> tuple[str, str]:
    """MVCC fingerprint of hosted scenario/execution links for a run's jobs."""
    if not scenario_jobs and not live_jobs:
        return "", ""
    cursor.execute(
        _HOSTED_LINKS_FP_SQL.format(
            scenario_reg_table=HostedHarnessScenario._meta.db_table,
            harness_exec_table=HostedHarnessExecution._meta.db_table,
        ),
        [[str(job_id) for job_id in scenario_jobs], list(live_jobs)],
    )
    row = cursor.fetchone()
    return (str(row[0]), str(row[1])) if row else ("", "")


def _cell_fingerprint(cursor: Any, cell_row_ids: Sequence[str]) -> str:
    """MVCC fingerprint of dataset cells referenced by pending_goals fallbacks."""
    if not cell_row_ids:
        return ""
    from model_hub.models.develop_dataset import Cell

    cursor.execute(
        f"SELECT count(*)::text || ':' || COALESCE("
        f"sum(hashtext(id::text || ':' || xmin::text || ':' || cmin::text"
        f" || ':' || ctid::text)::bigint), 0)::text"
        f" FROM {Cell._meta.db_table} WHERE row_id = ANY(%s::uuid[])",
        [list(cell_row_ids)],
    )
    row = cursor.fetchone()
    return str(row[0]) if row else ""


def _scan_rows_from_db(
    execution: TestExecution,
    ordering: str,
    *,
    judge: _Judge,
    by_required: bool,
    own_jobs: set[Any],
    scenario_jobs: set[Any],
    pinned_suite_id: Any,
    live_jobs: list[str],
    call_ids: list[str] | None,
    scoring: bool,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """Run ``_SCAN_SQL`` for ``call_ids`` (or all calls if None).

    Returns ``(rows, row_versions_by_call_id, cell_row_id_by_call_id)``.
    """
    params: list[Any] = [live_jobs, live_jobs, str(execution.id)]
    if call_ids is not None:
        params.append([str(uuid.UUID(str(call_id))) for call_id in call_ids])
    row_versions: dict[str, str] = {}
    with connections[router.db_for_read(CallExecution)].cursor() as cursor:
        cursor.execute(
            _SCAN_SQL.format(
                ordering=ORDERINGS[ordering],
                calls_table=_CALLS_TABLE,
                scenarios_table=Scenarios._meta.db_table,
                call_filter="" if call_ids is None else _CALL_FILTER,
                scoring=_SCORING_SQL if scoring else _NO_SCORING_SQL,
                worker_prefix=WORKER_SUBJECT_PREFIX,
                worker_prefix_length=len(WORKER_SUBJECT_PREFIX),
            ),
            params,
        )
        rows = []
        keys: dict[str, str] = {}
        # Each row with what its authored scenario and goal still need; the
        # scenarios are read once every call's scenario key is known.
        unresolved = []
        # The driver holds the whole result; batches keep Python's copy small.
        while calls := cursor.fetchmany(_SCAN_BATCH_SIZE):
            for (
                (
                    call_id,
                    status,
                    surface_measurement_status,
                    duration,
                    latency,
                    cost,
                    stop_latency,
                    ai_interruptions,
                    row_id,
                    scenario_id,
                    receipt_key,
                    trial_index,
                    actors_text,
                    harness_status,
                    withheld,
                    has_step_trajectory,
                    failure_domain,
                    hosted,
                    scenario_key,
                    *metadata_goals,
                    metric_latency,
                    metric_turns,
                    metric_bot_messages,
                    metric_tokens,
                    metric_csat,
                    eval_text,
                    ended_reason,
                    error_message,
                    has_no_eval_outputs,
                    scenario_use_case,
                    scenario_goal,
                    scenario_name,
                    scenario_type,
                    scenario_dataset_id,
                    row_version,
                ),
                scoring_state,
            ) in ((one[:-_SCORING_COLUMNS], one[-_SCORING_COLUMNS:]) for one in calls):
                row_versions[str(call_id)] = str(row_version)
                (
                    scores,
                    failed,
                    errored,
                    passed,
                    failed_required,
                    errored_required,
                    skipped_required,
                ) = (
                    judge.judge_entries(_entries(eval_text, keys))
                    if eval_text is not None and eval_text.startswith(_ENTRIES_START)
                    else judge.judge_value(
                        MISSING if eval_text is None else _loads(eval_text)
                    )
                )
                turns = _safe_float(metric_turns)
                csat = _safe_float(metric_csat)
                outcome = _outcome(
                    status,
                    harness_status,
                    failed,
                    errored,
                    passed,
                    failed_required,
                    errored_required,
                    skipped_required,
                    agent_failed=failure_domain == "agent",
                    by_required=by_required,
                    withheld=bool(withheld),
                    concurrency_limit_error=bool(
                        has_no_eval_outputs
                        and is_concurrency_limit_failure(ended_reason, error_message)
                    ),
                )
                row = {
                    "id": str(call_id),
                    "duration_seconds": duration,
                    "result_latency_ms": (
                        latency if latency is not None else _safe_float(metric_latency)
                    ),
                    "result_turn_count": (
                        turns if turns is not None else _safe_float(metric_bot_messages)
                    ),
                    "result_tokens": _safe_float(metric_tokens),
                    "result_cost_cents": cost,
                    "result_csat": (
                        csat if csat is not None and 0.0 <= csat <= 10.0 else None
                    ),
                    "avg_stop_time_after_interruption_ms": stop_latency,
                    "ai_interruption_count": ai_interruptions,
                    # Set from the authored scenario below.
                    "result_goal": None,
                    "result_sub_goal": [],
                    "result_accent": UNGROUPED,
                    "result_age": UNGROUPED,
                    "result_attack": UNGROUPED,
                    "result_task": UNGROUPED,
                    "result_outcome": outcome,
                    "result_failure_domain": failure_domain or None,
                    "result_environment_error": bool(
                        hosted
                        and outcome == "error"
                        and harness_status in _HARNESS_ERROR
                        and failure_domain != "agent"
                    ),
                    # Twin: run_reliability_v3.stopped_skip_expression.
                    "result_stopped_skip": stopped_skip(
                        outcome, harness_status, execution.status
                    ),
                    "result_persona_name": UNGROUPED,
                    "result_scenario_name": "",
                    "result_shown_scenario": scenario_name,
                    "result_situation": "",
                    # Twin: the same fields in ``_call_values``; change both.
                    "result_scenario_ref": str(
                        scenario_key or receipt_key or row_id or scenario_id or call_id
                    ),
                    "result_trial_index": trial_number(trial_index),
                    "result_actors": call_actor_keys(
                        None if actors_text is None else json.loads(actors_text)
                    ),
                    "surface_measurement_status": surface_measurement_status,
                    "result_harness_passed": (
                        not bool(withheld) and harness_status in _HARNESS_PASSED
                    ),
                    "result_harness_failed": harness_status in _HARNESS_FAILED,
                    "result_verdict_withheld": bool(withheld),
                    "result_withheld_unmeasured": (
                        bool(withheld)
                        and harness_status in _WITHHELD_UNMEASURED_HARNESS_STATUSES
                    ),
                    "result_has_step_trajectory": bool(has_step_trajectory),
                    "scores": scores,
                }
                if scoring:
                    row.update(
                        zip(
                            SCORING_ROW_FIELDS,
                            (
                                status,
                                *scoring_state[:4],
                                # JSONField's own decoding, as ``scoring_values``.
                                *(
                                    None if value is None else json.loads(value)
                                    for value in scoring_state[4:]
                                ),
                            ),
                            strict=True,
                        )
                    )
                unresolved.append(
                    (
                        row,
                        call_id,
                        scenario_key,
                        metadata_goals,
                        row_id,
                        (scenario_use_case, scenario_goal),
                        _keeps_own_name(
                            scenario_name, scenario_type, scenario_dataset_id
                        ),
                    )
                )
                rows.append(row)

    scenarios = (
        authored_candidates(
            execution.id,
            # Every call of the run, as the SQL read model's subquery sees them.
            call_ids=CallExecution._base_manager.filter(
                test_execution_id=execution.id
            ).values("id"),
            keys={key for _, _, key, *_ in unresolved if key is not None},
        )
        .using(router.db_for_read(CallExecution))
        .annotate(
            sub_goals_text=Cast("sub_goals", TextField()),
            accent=KeyTextTransform("accent", "persona"),
            age_group=KeyTextTransform("age_group", "persona"),
            overlay=KeyTextTransform("overlay", "coverage"),
            task=KeyTextTransform("task", "coverage"),
            persona_name=KeyTextTransform("name", "persona"),
        )
        .values_list(*_SCENARIO_FIELDS, named=True)
        if unresolved
        else []
    )
    authored = AuthoredPick(scenarios, own_jobs, scenario_jobs)
    picks = [(entry, authored.pick(entry[1], entry[2])) for entry in unresolved]
    members = (
        dict(
            HarnessSuiteMember.no_workspace_objects.using(
                router.db_for_read(CallExecution)
            )
            .filter(
                suite_version_id=pinned_suite_id,
                scenario_key__in={
                    member_key(entry[2], scenario) for entry, scenario in picks
                }
                - {None},
            )
            .values_list("scenario_key", "content")
        )
        if pinned_suite_id and picks
        else {}
    )

    # Rows still without a goal, with their dataset row and scenario fallbacks.
    pending_goals = []
    for entry, scenario in picks:
        row, _, scenario_key, metadata_goals, row_id, fallbacks, own_name = entry
        key = member_key(scenario_key, scenario)
        values = (
            _member_values(members[key])
            if key in members
            else None
            if scenario is None
            else scenario._asdict()
        )
        if values is not None:
            row["result_sub_goal"] = (
                []
                if values["sub_goals_text"] is None
                else json.loads(values["sub_goals_text"])
            )
            row["result_accent"] = _level(values["accent"])
            row["result_age"] = _level(values["age_group"])
            row["result_attack"] = _level(values["overlay"])
            row["result_task"] = _level(values["task"])
            # Twin: the same fields in ``run_calls_queryset``; change both.
            row["result_persona_name"] = _level(values["persona_name"])
            row["result_scenario_name"] = values["name"] or ""
            if not own_name:
                row["result_shown_scenario"] = (
                    _not_empty(values["name"])
                    or values.get("scenario_key", key)
                    or row["result_shown_scenario"]
                )
            row["result_situation"] = values["instruction"] or ""
        # Twin: ``result_goal``'s Coalesce in run_results_v3_queries; change both.
        meta_use_case, meta_call_cat, meta_scen_cat, has_visual, *meta_tail = (
            metadata_goals
        )
        visual_name = _not_empty(row["result_shown_scenario"]) if has_visual else None
        row["result_goal"] = next(
            (
                value
                for value in (
                    None if values is None else _not_empty(values["use_case"]),
                    None
                    if values is None
                    else _not_empty(values.get("surface_category")),
                    meta_use_case,
                    meta_call_cat,
                    meta_scen_cat,
                    visual_name,
                    *meta_tail,
                )
                if value is not None
            ),
            None,
        )
        if row["result_goal"] is None:
            pending_goals.append((row, row_id, fallbacks))

    dimensions = _row_dimensions(
        [],
        {str(row_id) for _, row_id, _ in pending_goals if row_id},
        names=("use_case", "goal"),
        execution=execution,
    )
    cell_row_id_by_call: dict[str, str] = {}
    for row, row_id, fallbacks in pending_goals:
        if row_id:
            cell_row_id_by_call[row["id"]] = str(row_id)
        cells = dimensions.get(str(row_id), {})
        # ``dataset_goal`` takes the use_case cell even when its value is NULL.
        dataset_goal = cells["use_case"] if "use_case" in cells else cells.get("goal")
        row["result_goal"] = next(
            (value for value in (dataset_goal, *fallbacks) if value is not None),
            row["result_shown_scenario"],
        )
    return rows, row_versions, cell_row_id_by_call


def scan_call_values(
    execution: TestExecution,
    columns: list[dict[str, str]],
    ordering: str = "-started_at",
    *,
    live_evals: LiveEvals | None = None,
    call_ids: list[str] | None = None,
    scoring: bool = True,
) -> list[dict[str, Any]]:
    """``_call_values`` over ``run_calls_queryset(execution)``, in ``ordering``.

    ``call_ids`` narrows the scan to those of the run's calls. ``scoring=False``
    leaves out the scoring state, for a caller that reads no scoring field.

    For active (non-completed) whole-run scans, per-call rows are reused across
    polls keyed by PostgreSQL MVCC tuple versions (``xmin``, ``cmin``, ``ctid``)
    of each ``CallExecution`` and its ``Scenarios`` row, so unchanged calls are
    never detoasted or re-judged while any column write (even those skipping
    ``updated_at``) is observed immediately.
    """
    if ordering not in ORDERINGS:
        raise ValueError(
            f"Unknown ordering {ordering!r}; expected one of {sorted(ORDERINGS)}"
        )
    if live_evals is None:
        live_evals = live_eval_specs(execution.run_test_id)
    live_evals.warn_invalid_thresholds()
    required = live_evals.required_ids()
    by_required = judged_by_required_evals(required)
    judge = _Judge(
        {eval_id: live.spec for eval_id, live in live_evals.items()},
        [str(column["id"]) for column in columns],
        required,
    )
    jobs = list(
        HostedHarnessJob.all_objects.filter(test_execution_id=execution.id)
        .order_by("-created_at", "-id")
        .values_list("id", "environment_id", "suite_version_id", "deleted")
    )
    own_jobs = {job_id for job_id, *_ in jobs}
    scenario_jobs = own_jobs | {env_id for _, env_id, *_ in jobs if env_id}
    # A run pinned to a suite version shows that version's content; a deleted run job
    # pins nothing, as in the SQL read model.
    pinned_suite_id = next(
        (suite for _, _, suite, deleted in jobs if suite and not deleted), None
    )
    live_jobs = [str(job_id) for job_id, _, _, deleted in jobs if not deleted]

    use_incremental = (
        call_ids is None
        and scoring
        and execution.status not in _TERMINAL_EXECUTION_STATUSES
    )
    cache_key: str | None = None
    cached_payload: dict[str, Any] | None = None
    if use_incremental:
        cache_key = _live_scan_cache_key(execution, columns, live_evals, required, jobs)
        try:
            raw_cached = cache.get(cache_key)
        except Exception:  # noqa: BLE001 - fail open on cache outage
            logger.warning(
                "Could not read incremental scan cache for run %s",
                execution.id,
                exc_info=True,
            )
            raw_cached = None
        if isinstance(raw_cached, dict) and isinstance(raw_cached.get("rows"), dict):
            cached_payload = raw_cached

    if use_incremental and cached_payload is not None and cache_key is not None:
        with connections[router.db_for_read(CallExecution)].cursor() as cursor:
            cursor.execute(
                _VERSION_SCAN_SQL.format(
                    calls_table=_CALLS_TABLE,
                    scenarios_table=Scenarios._meta.db_table,
                    ordering=ORDERINGS[ordering],
                ),
                [str(execution.id)],
            )
            live_entries = [
                (str(cid), str(version)) for cid, version in cursor.fetchall()
            ]
            current_hosted_fp = _hosted_links_fingerprint(
                cursor, scenario_jobs, live_jobs
            )
            raw_cached_cells = cached_payload.get("cell_row_ids")
            cached_cells: dict[str, str] = (
                raw_cached_cells if isinstance(raw_cached_cells, dict) else {}
            )
            cell_ids_to_check = sorted(
                {row_id for cid, _ in live_entries if (row_id := cached_cells.get(cid))}
            )
            current_cell_fp = _cell_fingerprint(cursor, cell_ids_to_check)

        side_tables_valid = current_hosted_fp == cached_payload.get("hosted_fp") and (
            not cell_ids_to_check or current_cell_fp == cached_payload.get("cell_fp")
        )
        cached_rows_map: dict[str, tuple[str, dict[str, Any]]] = (
            cached_payload["rows"] if side_tables_valid else {}
        )
        dirty_ids = [
            cid
            for cid, ver in live_entries
            if cid not in cached_rows_map or cached_rows_map[cid][0] != ver
        ]
        if not dirty_ids:
            live_id_set = {cid for cid, _ in live_entries}
            if len(cached_rows_map) != len(live_id_set):
                pruned_rows = {
                    cid: cached_rows_map[cid]
                    for cid, _ in live_entries
                    if cid in cached_rows_map
                }
                pruned_cells = {
                    cid: row_id
                    for cid, row_id in cached_cells.items()
                    if cid in live_id_set
                }
                try:
                    cache.set(
                        cache_key,
                        {
                            "rows": pruned_rows,
                            "hosted_fp": current_hosted_fp,
                            "cell_row_ids": pruned_cells,
                            "cell_fp": current_cell_fp,
                        },
                        timeout=_LIVE_ROW_CACHE_TIMEOUT,
                    )
                except Exception:  # noqa: BLE001 - fail open on cache write failure
                    logger.warning(
                        "Could not prune incremental scan cache for run %s",
                        execution.id,
                        exc_info=True,
                    )
            return [dict(cached_rows_map[cid][1]) for cid, _ in live_entries]

        scanned_rows, scanned_versions, scanned_cells = _scan_rows_from_db(
            execution,
            ordering,
            judge=judge,
            by_required=by_required,
            own_jobs=own_jobs,
            scenario_jobs=scenario_jobs,
            pinned_suite_id=pinned_suite_id,
            live_jobs=live_jobs,
            call_ids=dirty_ids,
            scoring=scoring,
        )
        merged_rows: dict[str, tuple[str, dict[str, Any]]] = {
            cid: cached_rows_map[cid]
            for cid, ver in live_entries
            if cid in cached_rows_map and cached_rows_map[cid][0] == ver
        }
        merged_cells: dict[str, str] = {
            cid: cached_cells[cid] for cid in merged_rows if cid in cached_cells
        }
        for row in scanned_rows:
            cid = row["id"]
            merged_rows[cid] = (scanned_versions[cid], row)
            if cid in scanned_cells:
                merged_cells[cid] = scanned_cells[cid]
            else:
                merged_cells.pop(cid, None)

        all_cell_ids = sorted(set(merged_cells.values()))
        if all_cell_ids:
            with connections[router.db_for_read(CallExecution)].cursor() as cursor:
                updated_cell_fp = _cell_fingerprint(cursor, all_cell_ids)
        else:
            updated_cell_fp = ""

        try:
            cache.set(
                cache_key,
                {
                    "rows": merged_rows,
                    "hosted_fp": current_hosted_fp,
                    "cell_row_ids": merged_cells,
                    "cell_fp": updated_cell_fp,
                },
                timeout=_LIVE_ROW_CACHE_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - fail open on cache write failure
            logger.warning(
                "Could not update incremental scan cache for run %s",
                execution.id,
                exc_info=True,
            )
        return [
            dict(merged_rows[cid][1]) for cid, _ in live_entries if cid in merged_rows
        ]

    rows, row_versions, cell_row_id_by_call = _scan_rows_from_db(
        execution,
        ordering,
        judge=judge,
        by_required=by_required,
        own_jobs=own_jobs,
        scenario_jobs=scenario_jobs,
        pinned_suite_id=pinned_suite_id,
        live_jobs=live_jobs,
        call_ids=call_ids,
        scoring=scoring,
    )
    if use_incremental and cache_key is not None:
        hosted_fp = ("", "")
        cell_fp = ""
        if scenario_jobs or live_jobs or cell_row_id_by_call:
            with connections[router.db_for_read(CallExecution)].cursor() as cursor:
                hosted_fp = _hosted_links_fingerprint(cursor, scenario_jobs, live_jobs)
                cell_fp = _cell_fingerprint(
                    cursor, sorted(set(cell_row_id_by_call.values()))
                )
        try:
            cache.set(
                cache_key,
                {
                    "rows": {row["id"]: (row_versions[row["id"]], row) for row in rows},
                    "hosted_fp": hosted_fp,
                    "cell_row_ids": cell_row_id_by_call,
                    "cell_fp": cell_fp,
                },
                timeout=_LIVE_ROW_CACHE_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - fail open on cache write failure
            logger.warning(
                "Could not populate incremental scan cache for run %s",
                execution.id,
                exc_info=True,
            )
    return rows


_HARNESS_ERROR_SQL = ", ".join(f"'{value}'" for value in HARNESS_ERROR)
_NOT_COMPARABLE_STATES = frozenset({"differs", "unknown"})
_VERDICTS_SCAN_SQL = """
SELECT ce.test_execution_id, ce.id, ce.status, ce.row_id, ce.scenario_id,
  NULLIF(ce.call_metadata ->> 'harness_scenario_key', ''),
  NULLIF(ce.call_metadata #>> '{{hosted_harness_receipt,scenario_key}}', ''),
  CASE WHEN jsonb_typeof(ce.call_metadata -> 'harness_outcome_status') = 'string'
    THEN ce.call_metadata ->> 'harness_outcome_status' END,
  COALESCE(ce.call_metadata -> 'harness_verdict_withheld' = 'true'::jsonb, false),
  ce.call_metadata #>> '{{hosted_harness_receipt,failure,domain}}',
  ce.call_metadata #>> '{{{trial_state_key},start,state}}',
  CASE WHEN jsonb_typeof(ce.call_metadata -> 'harness_outcome_status') = 'string'
    AND (ce.call_metadata ->> 'harness_outcome_status') IN ({harness_error_sql})
    AND COALESCE(ce.call_metadata #>> '{{hosted_harness_receipt,failure,domain}}', '') <> 'agent'
    THEN (
      EXISTS (
        SELECT 1 FROM {scenario_reg_table} r
        INNER JOIN {harness_job_table} j ON j.id = r.job_id
        WHERE r.call_execution_id = ce.id AND NOT r.deleted
          AND j.test_execution_id = ce.test_execution_id AND NOT j.deleted
      ) OR EXISTS (
        SELECT 1 FROM {harness_exec_table} t
        INNER JOIN {harness_job_table} j ON j.id = t.job_id
        WHERE t.call_execution_id = ce.id AND NOT t.deleted
          AND j.test_execution_id = ce.test_execution_id AND NOT j.deleted
      )
    )
    ELSE FALSE END,
  CASE WHEN ce.status <> 'completed' THEN NULL
  WHEN jsonb_typeof(ce.eval_outputs) = 'object' THEN chr(29) || COALESCE((
    SELECT string_agg(
      to_json(e.key)::text || chr(31) || '['
      || COALESCE((e.value -> 'status')::text, 'null') || ','
      || COALESCE((e.value -> 'output')::text, 'null') || ','
      || COALESCE((e.value -> 'output_type')::text, 'null') || ','
      || COALESCE((e.value -> 'source')::text, 'null') || ','
      || COALESCE((e.value -> 'reason_code')::text, 'null') || ']',
      chr(30))
    FROM jsonb_each(ce.eval_outputs) e
    -- A worker's own check is shown beside the task's verdict, never part of the call's outcome.
    WHERE left(COALESCE(e.value ->> 'subject', ''), {worker_prefix_length}) <> '{worker_prefix}'), '')
  ELSE ce.eval_outputs::text END,
  ce.ended_reason, ce.error_message, ce.has_no_eval_outputs
FROM (
  SELECT id, test_execution_id, status, row_id, scenario_id,
    ended_reason, error_message,
    (eval_outputs IS NULL OR eval_outputs = '{{}}'::jsonb) AS has_no_eval_outputs,
    -- Decompress each large JSON column once per row, not once per reference.
    jsonb_path_query_first(call_metadata, '$') AS call_metadata,
    CASE WHEN status = 'completed'
      THEN jsonb_path_query_first(eval_outputs, '$') END AS eval_outputs
  FROM {calls_table}
  WHERE test_execution_id = ANY(%s::uuid[]) AND NOT deleted{exclude_filter}
  -- Keeps the planner from inlining this subquery and undoing the single read.
  OFFSET 0
) ce
"""
_EXCLUDE_CALLS_FILTER = " AND NOT (id = ANY(%s::uuid[]))"


class RunVerdictRollup(TypedDict):
    """All verdict-based counts for one run, computed in a single scan over its calls."""

    trial_pass: TrialPass
    scenario_outcomes: dict[str, list[str]]
    scenario_rollup_outcomes: dict[str, list[str]]
    scenario_counts: ScenarioCounts
    graded_passed: int
    graded_measured: int
    graded_pass_rate: float | None


def scan_run_verdicts(
    executions: Sequence[Any],
    specs: Mapping[Any, LiveEvals] | None = None,
    *,
    exclude_call_ids: Collection[Any] | None = None,
) -> dict[Any, RunVerdictRollup]:
    """Compute trial reliability, scenario outcomes/counts and graded pass rate for a batch of
    runs in one fixed-size SQL scan, applying the exact ``_Judge`` / ``_outcome`` rules.

    Replaces the multi-run ``CASE WHEN test_execution_id IN (...)`` ORM trees that otherwise
    repeat every run test's configured eval expressions into ~1 MB SQL statements per list call.
    """
    if not executions:
        return {}
    if specs is None:
        specs = live_eval_specs_by_run_test({one.run_test_id for one in executions})

    judges: dict[Any, tuple[_Judge, bool]] = {}
    exec_by_uuid: dict[uuid.UUID, Any] = {}
    for execution in executions:
        exec_uuid = (
            execution.id
            if isinstance(execution.id, uuid.UUID)
            else uuid.UUID(str(execution.id))
        )
        exec_by_uuid[exec_uuid] = execution
        test_id = execution.run_test_id
        if test_id not in judges:
            live_evals = specs.get(test_id) or LiveEvals()
            live_evals.warn_invalid_thresholds()
            required = live_evals.required_ids()
            judges[test_id] = (
                _Judge(
                    {eval_id: live.spec for eval_id, live in live_evals.items()},
                    [],
                    required,
                ),
                judged_by_required_evals(required),
            )

    comparable_outcomes: dict[uuid.UUID, Counter[str]] = defaultdict(Counter)
    excluded_not_comparable: dict[uuid.UUID, int] = defaultdict(int)
    by_scenario: dict[uuid.UUID, dict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    by_scenario_rollup: dict[uuid.UUID, dict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    all_outcomes: dict[uuid.UUID, Counter[str]] = defaultdict(Counter)
    env_errors: dict[uuid.UUID, int] = defaultdict(int)

    run_id_strs = [str(one) for one in exec_by_uuid]
    params: list[Any] = [run_id_strs]
    exclude_filter = ""
    if exclude_call_ids:
        exclude_filter = _EXCLUDE_CALLS_FILTER
        params.append([str(uuid.UUID(str(cid))) for cid in exclude_call_ids])

    keys: dict[str, str] = {}
    with connections[router.db_for_read(CallExecution)].cursor() as cursor:
        cursor.execute(
            _VERDICTS_SCAN_SQL.format(
                trial_state_key=TRIAL_STATE_KEY,
                harness_error_sql=_HARNESS_ERROR_SQL,
                scenario_reg_table=HostedHarnessScenario._meta.db_table,
                harness_exec_table=HostedHarnessExecution._meta.db_table,
                harness_job_table=HostedHarnessJob._meta.db_table,
                calls_table=_CALLS_TABLE,
                exclude_filter=exclude_filter,
                worker_prefix=WORKER_SUBJECT_PREFIX,
                worker_prefix_length=len(WORKER_SUBJECT_PREFIX),
            ),
            params,
        )
        while batch := cursor.fetchmany(_SCAN_BATCH_SIZE):
            for (
                exec_id,
                call_id,
                status,
                row_id,
                scenario_id,
                scenario_key,
                receipt_key,
                harness_status,
                withheld,
                failure_domain,
                start_state,
                hosted,
                eval_text,
                ended_reason,
                error_message,
                has_no_eval_outputs,
            ) in batch:
                exec_uuid = (
                    exec_id
                    if isinstance(exec_id, uuid.UUID)
                    else uuid.UUID(str(exec_id))
                )
                execution = exec_by_uuid[exec_uuid]
                judge, by_required = judges[execution.run_test_id]
                if status == "completed":
                    (
                        _,
                        failed,
                        errored,
                        passed,
                        failed_required,
                        errored_required,
                        skipped_required,
                    ) = (
                        judge.judge_entries(_entries(eval_text, keys))
                        if eval_text is not None
                        and eval_text.startswith(_ENTRIES_START)
                        else judge.judge_value(
                            MISSING if eval_text is None else _loads(eval_text)
                        )
                    )
                else:
                    failed = errored = passed = False
                    failed_required = errored_required = skipped_required = False
                outcome = _outcome(
                    status,
                    harness_status,
                    failed,
                    errored,
                    passed,
                    failed_required,
                    errored_required,
                    skipped_required,
                    agent_failed=failure_domain == "agent",
                    by_required=by_required,
                    withheld=bool(withheld),
                    concurrency_limit_error=bool(
                        has_no_eval_outputs
                        and is_concurrency_limit_failure(ended_reason, error_message)
                    ),
                )
                all_outcomes[exec_uuid][outcome] += 1
                is_env_error = (
                    hosted
                    and outcome == "error"
                    and harness_status in _HARNESS_ERROR
                    and failure_domain != "agent"
                )
                if is_env_error:
                    env_errors[exec_uuid] += 1
                if start_state in _NOT_COMPARABLE_STATES:
                    excluded_not_comparable[exec_uuid] += 1
                else:
                    comparable_outcomes[exec_uuid][outcome] += 1
                # Matches ``scenario_ref()`` Coalesce order verbatim.
                if scenario_key is not None:
                    ref = str(scenario_key)
                elif receipt_key is not None:
                    ref = str(receipt_key)
                elif row_id is not None:
                    ref = str(row_id)
                elif scenario_id is not None:
                    ref = str(scenario_id)
                else:
                    ref = str(call_id)
                by_scenario[exec_uuid][ref].append(outcome)
                by_scenario_rollup[exec_uuid][ref].append(
                    rollup_trial_outcome(
                        outcome,
                        environment_error=is_env_error,
                        stopped_skip=stopped_skip(
                            outcome, harness_status, execution.status
                        ),
                    )
                )

    rollups: dict[Any, RunVerdictRollup] = {}
    for exec_uuid, execution in exec_by_uuid.items():
        ended = run_ended(execution)
        scenarios_map = dict(by_scenario.get(exec_uuid) or {})
        rollup_map = dict(by_scenario_rollup.get(exec_uuid) or {})
        outcomes_counter = all_outcomes.get(exec_uuid) or Counter()
        passed_count = outcomes_counter["passed"]
        graded_failed = outcomes_counter["failed"] + max(
            outcomes_counter["error"] - env_errors.get(exec_uuid, 0), 0
        )
        measured = passed_count + graded_failed
        rollups[execution.id] = {
            "trial_pass": trial_pass_from(
                comparable_outcomes.get(exec_uuid) or {},
                excluded_not_comparable.get(exec_uuid, 0),
            ),
            "scenario_outcomes": scenarios_map,
            "scenario_rollup_outcomes": rollup_map,
            "scenario_counts": scenario_counts(
                scenario_result(one, ended=ended) for one in rollup_map.values()
            ),
            "graded_passed": passed_count,
            "graded_measured": measured,
            "graded_pass_rate": (
                round(passed_count / measured * 100, 2) if measured else None
            ),
        }
    return rollups
