"""Deterministic scoring for explicitly linked tool-call retries."""

import time
from collections import defaultdict

from agentic_eval.core_evals.fi_metrics.metric_type import MetricType
from agentic_eval.core_evals.fi_utils.evals_result import EvalResult, EvalResultMetric

from .base_evaluator import BaseEvaluator

_RETRY_ATTRIBUTE = "fi.tool.retry_of"
_TOOL_NAME_KEYS = {"tool.name", "gen_ai.tool.name"}


def _tool_name(span: dict) -> str | None:
    evidence = span.get("tool_call_evidence")
    if not isinstance(evidence, dict):
        return None

    names = {
        str(value).strip()
        for key, value in evidence.items()
        if (
            str(key).lower() in _TOOL_NAME_KEYS
            or str(key).lower().endswith(".tool.name")
            or str(key).lower().endswith(".tool_call.function.name")
        )
        and value is not None
        and str(value).strip()
    }

    if len(names) != 1:
        return None
    return next(iter(names))


def score_tool_call_recovery(trace_context: object) -> tuple[float | None, str]:
    """Score explicitly linked failed tool-call chains; None means unscored."""
    if not isinstance(trace_context, dict):
        return None, "Unscored: trace context is unavailable"

    if trace_context.get("span_evidence_available") is False:
        return None, "Unscored: trace span evidence is unavailable"

    if trace_context.get("spans_truncated"):
        return None, "Unscored: trace spans were truncated"

    spans = trace_context.get("spans")
    if not isinstance(spans, list) or not spans:
        return None, "Unscored: no span evidence is available"

    by_id: dict[str, list[dict]] = defaultdict(list)
    for span in spans:
        if not isinstance(span, dict):
            return None, "Unscored: malformed span evidence"
        span_id = span.get("id")
        if span_id is None or not str(span_id).strip():
            return None, "Unscored: a span is missing its identifier"
        by_id[str(span_id)].append(span)

    if any(len(matches) != 1 for matches in by_id.values()):
        return None, "Unscored: trace contains duplicate span identifiers"

    successor: dict[str, tuple[str, str]] = {}
    retry_ids = set()

    for retry_span in spans:
        evidence = retry_span.get("tool_call_evidence") or {}
        if not isinstance(evidence, dict):
            return None, "Unscored: malformed tool-call evidence"

        links = [
            value
            for key, value in evidence.items()
            if str(key).lower() == _RETRY_ATTRIBUTE
        ]
        if not links:
            continue
        if len(links) != 1 or links[0] is None or not str(links[0]).strip():
            return None, "Unscored: retry link is missing or ambiguous"

        previous_id = str(links[0])
        retry_id = str(retry_span["id"])
        previous_matches = by_id.get(previous_id, [])
        if len(previous_matches) != 1:
            return None, "Unscored: retry link does not identify exactly one span"
        if previous_id == retry_id:
            return None, "Unscored: retry link points to itself"
        if previous_id in successor:
            return None, "Unscored: a failed attempt has multiple linked retries"

        previous_span = previous_matches[0]
        if (
            previous_span.get("observation_type") != "tool"
            or retry_span.get("observation_type") != "tool"
        ):
            return None, "Unscored: linked spans are not tool observations"

        previous_status = previous_span.get("status")
        retry_status = retry_span.get("status")
        if previous_status not in {"ERROR", "OK"} or retry_status not in {
            "ERROR",
            "OK",
        }:
            return (
                None,
                "Unscored: linked retry spans have missing or unsupported status",
            )
        if previous_status != "ERROR":
            return None, "Unscored: retry link does not follow a failed attempt"

        previous_tool = _tool_name(previous_span)
        retry_tool = _tool_name(retry_span)
        if not previous_tool or not retry_tool or previous_tool != retry_tool:
            return None, "Unscored: linked spans do not identify the same tool"

        successor[previous_id] = (retry_id, retry_status)
        retry_ids.add(retry_id)

    if not successor:
        return None, "Unscored: no explicit tool retry links are available"

    # Validate every connected component, including disconnected cycles.
    visited = set()
    for start in successor:
        current = start
        path = set()
        while current in successor and current not in visited:
            if current in path:
                return None, "Unscored: retry links contain a cycle"
            path.add(current)
            current = successor[current][0]
        if current in path:
            return None, "Unscored: retry links contain a cycle"
        visited.update(path)

    roots = set(successor) - retry_ids
    if not roots:
        return None, "Unscored: retry links contain a cycle"

    recovered = 0
    for root in roots:
        current = root
        while current in successor:
            next_id, retry_status = successor[current]
            if retry_status == "OK":
                recovered += 1
                break
            current = next_id

    score = recovered / len(roots)
    reason = (
        f"Tool call recovery: {score:.3f} "
        f"({recovered}/{len(roots)} linked failure chains recovered)"
    )
    return float(score), reason


class ToolCallErrorRecovery(BaseEvaluator):
    """Score explicit recovery from failed tool calls using linked spans.

    JSON-RPC errors and non-HTTPX exceptions without status/retry evidence
    remain unscored.
    """

    @property
    def name(self) -> str:
        return "ToolCallErrorRecovery"

    @property
    def display_name(self) -> str:
        return "Tool Call Error Recovery"

    @property
    def metric_ids(self) -> list[str]:
        return [MetricType.SCORE.value]

    @property
    def required_args(self) -> list[str]:
        return ["trace_context"]

    @property
    def examples(self):
        return None

    def is_failure(self, score) -> bool | None:
        return None if score is None else score < 1.0

    def _evaluate(self, **kwargs) -> EvalResult:
        start_time = time.perf_counter()
        score, reason = score_tool_call_recovery(kwargs.get("trace_context"))
        metrics = (
            [EvalResultMetric(id=MetricType.SCORE.value, value=score)]
            if score is not None
            else []
        )
        runtime = int((time.perf_counter() - start_time) * 1000)
        return EvalResult(
            name=self.name,
            display_name=self.display_name,
            data=kwargs,
            reason=reason,
            runtime=runtime,
            model=None,
            metadata=None,
            metrics=metrics,
            failure=self.is_failure(score),
            datapoint_field_annotations=None,
        )
