"""The public projection of a trace detail a share link returns.

Privacy settings act at ingestion, so a trace stored before its project
enabled privacy still holds raw content. Every trace detail that leaves
through a share link therefore passes through ``project_shared_trace_detail``,
which applies the trace project's CURRENT policy at read time:

- disabled: content as stored;
- ``mask_pii``: Presidio masks PII in every content field (strict mode);
- ``hide_io``: every content string is hidden, as ingestion's hide_io does.

A shared Error Feed issue's payload goes through ``project_shared_feed_payload``
under the same rules.

Content fields are found by allowlist: on the trace header, each span, each
span entry, its evaluations and the envelope, every key not named as
structural below is content. A key added to the trace detail later is
therefore redacted until it is listed.

Fail closed: when the policy cannot be read, or masking cannot run (engines
unavailable, ``PIIScrubError``, any other scrub failure), the detail is
projected with hide_io instead, so the link still opens with its structure
and without its content. The hide_io projection is pure Python and needs no
engine. Masking runs inside an unauthenticated request, so it is bounded:
past SHARED_MASK_MAX_CHARS scanned characters or SHARED_MASK_MAX_SECONDS a
value is hidden instead of masked, and a detail-limited (oversized) trace is
hidden whole.

Last, every value of every projection, in every mode, is passed through the
platform credential scrub (``tfc.logging.credential_scrub.scrub_value``),
independent of the project: provider keys and bearer values never leave
through a share link. The scrub is depth-capped, so it runs per span entry
and never over the span tree itself: a deep tree keeps every level. The
content one request scrubs is bounded (SHARED_SCRUB_MAX_CHARS,
SHARED_SCRUB_MAX_SECONDS): a value past the bound is hidden, the rest of the
page stays.
"""

import json
import time
from typing import Any

import structlog

from tracer.utils import pii_scrubber

logger = structlog.get_logger(__name__)

# The most a public request may mask: characters of distinct leaf strings
# handed to Presidio, and wall time from the first leaf. A value past either is
# hidden on its own. Presidio masks 25,000 to 40,000 characters a second, so the
# characters fit into the time.
SHARED_MASK_MAX_CHARS = 500_000
SHARED_MASK_MAX_SECONDS = 20.0
# The most content a public request may scrub of credentials: characters, and
# wall time from the first value. A value past either is hidden on its own. That
# many characters take one to three seconds as plain text and 8 to 22 seconds as
# JSON of many small entries, so they fit into the time. The time is longer than
# the one for masking, because both start together.
SHARED_SCRUB_MAX_CHARS = 25_000_000
SHARED_SCRUB_MAX_SECONDS = 30.0

_SCRUB_FAILED = "[hidden: scrub-failed]"
_HIDDEN_IO = "[hidden: io]"

# The trace header: the shared header (Postgres row or root span) and the
# canonical serializer's header on the Error Feed issue trace read.
_TRACE_STRUCTURAL_KEYS = frozenset(
    {
        "id",
        "name",
        "project",
        "project_id",
        "project_version",
        "error",
        "session",
        "external_id",
        "tags",
        "created_at",
    }
)

# A span as retrieve_trace_detail_ch and CHSpanReader.to_django_dict emit it.
# input, output, metadata, model_parameters, status_message, span_events,
# span_attributes (and any key not listed) are content.
_SPAN_STRUCTURAL_KEYS = frozenset(
    {
        "id",
        "project",
        "project_version",
        "trace",
        "parent_span_id",
        "name",
        "observation_type",
        "start_time",
        "end_time",
        "model",
        "latency_ms",
        "org_id",
        "org_user_id",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "response_time",
        "eval_id",
        "cost",
        "status",
        "tags",
        "provider",
        "provider_logo",
        "custom_eval_config",
        "eval_status",
        "prompt_version",
    }
)

# One entry of eval_scores. explanation and a free-text result are content;
# score labels and items are the eval's configured choices.
_EVAL_SCORE_STRUCTURAL_KEYS = frozenset(
    {
        "eval_config_id",
        "eval_name",
        "output_type",
        "template_type",
        "score",
        "score_label",
        "score_items",
        "status",
        "error",
        # A fixed code naming why the code sandbox could not run the eval.
        "error_code",
        "skipped",
        "target_type",
        "not_assessed",
    }
)
# Free text a link holder may see, redacted by the project's policy. A
# choices/pass-fail ``result`` is structural (see _eval_score). A skip reason
# can name the project's configured trace fields and keys, so it is text too.
_EVAL_SCORE_TEXT_KEYS = frozenset({"explanation", "result", "skipped_reason"})
# Everything else on a stored score (e.g. its write time, ``created_at``, which
# would add the owner's re-run timing to every link) is not shared at all.

# eval_rollup: {"scope", "evals": [...], "error"}; each eval carries per-span
# rows whose explanation is content (their value is a verdict, choices or a
# number).
_ROLLUP_STRUCTURAL_KEYS = frozenset({"scope", "error"})
_ROLLUP_EVAL_STRUCTURAL_KEYS = frozenset(
    {
        "eval_config_id",
        "eval_name",
        "output_type",
        "template_type",
        "target_type",
        "choices_map",
        "aggregate",
        "error",
    }
)
_ROLLUP_SPAN_STRUCTURAL_KEYS = frozenset(
    {"span_id", "span_name", "value", "error", "status", "eval_config_id"}
)

# Annotations reach only a restricted link (the view drops them for public
# links) and are human-authored, not stored trace content: they pass as built.
# annotation_unavailable is a flag: the annotations could not be read.
_ENTRY_PASSTHROUGH_KEYS = frozenset(
    {"annotations", "shared_annotations", "annotation_unavailable"}
)

# Derived from the span tree: counts, totals, span names, flags.
_ENVELOPE_PASSTHROUGH_KEYS = frozenset(
    {
        "summary",
        "graph",
        "capture_coverage",
        "detail_limited",
        "detail_limited_reason",
        "spans_truncated",
        "trace_span_count",
        "active_cluster_id",
    }
)
_ISSUE_STRUCTURAL_KEYS = frozenset(
    {"cluster_id", "severity", "status", "origin_span_id", "symptom_span_id"}
)


class _MaskBudgetExceeded(Exception):
    """Masking would scan more than one public request may."""


class _ScrubBudgetExceeded(Exception):
    """Credential scrubbing would scan more than one public request may."""


class _ScrubBudget:
    """Per-request character and wall-time budget for credential scrubbing."""

    def __init__(self) -> None:
        self.scanned = 0
        self.deadline = time.monotonic() + SHARED_SCRUB_MAX_SECONDS

    def account(self, value: Any) -> None:
        self._charge(value)
        if self.scanned > SHARED_SCRUB_MAX_CHARS or time.monotonic() > self.deadline:
            raise _ScrubBudgetExceeded()

    def _charge(self, value: Any) -> None:
        stack: list[Any] = [value]
        while stack:
            current = stack.pop()
            if isinstance(current, str):
                self.scanned += len(current)
            elif isinstance(current, dict):
                for key, item in current.items():
                    stack.append(item)
                    stack.append(key)
            elif isinstance(current, (list, tuple)):
                stack.extend(current)


class _Masker:
    """Strict Presidio masking under a budget, memoised per leaf string.

    JSON-encoded strings are walked as their structure (as
    ``scrub_pii_in_value`` does), so each distinct leaf string is scanned once
    however often it repeats. Each new leaf counts against
    SHARED_MASK_MAX_CHARS and the SHARED_MASK_MAX_SECONDS deadline; past
    either, ``_MaskBudgetExceeded`` is raised and the caller hides instead.
    """

    def __init__(self):
        self.memo = {}
        self.scanned = 0
        self.deadline = time.monotonic() + SHARED_MASK_MAX_SECONDS

    def __call__(self, value):
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, dict):
            return {key: self(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self(item) for item in value]
        return value

    def _text(self, value):
        if pii_scrubber._is_media_data_uri(value):
            return value
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(self(parsed))
        return self._leaf(value)

    def _leaf(self, value):
        if value in self.memo:
            return self.memo[value]
        scanned = self.scanned + len(value)
        if scanned > SHARED_MASK_MAX_CHARS or time.monotonic() > self.deadline:
            raise _MaskBudgetExceeded()
        self.scanned = scanned
        self.memo[value] = pii_scrubber.scrub_pii_in_string(value, strict=True)
        return self.memo[value]


def _hide_io(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return _HIDDEN_IO


class _KeepWithinBudget:
    """Content as stored while the request's scrub budget lasts.

    A value that no longer fits is hidden on its own, so a long trace keeps
    what fits and shows the rest as hidden. Every kept value still goes
    through the credential scrub.
    """

    def __init__(self) -> None:
        self._budget = _ScrubBudget()
        self._warned = False

    def __call__(self, value):
        scanned = self._budget.scanned
        try:
            self._budget.account(value)
        except _ScrubBudgetExceeded:
            self._budget.scanned = scanned
            if not self._warned:
                self._warned = True
                logger.warning("shared_trace_scrub_budget_exceeded")
            return _hide_io(value)
        return value


class _MaskWithinBudget:
    """Content with its PII masked while the request's mask budget lasts.

    A value that no longer fits is hidden on its own. Any other masking error
    is raised, and the caller hides the content of the whole projection.
    """

    def __init__(self) -> None:
        self._mask = _Masker()
        self._keep = _KeepWithinBudget()
        self._warned = False

    def __call__(self, value):
        try:
            masked = self._mask(value)
        except _MaskBudgetExceeded:
            if not self._warned:
                self._warned = True
                logger.warning("shared_trace_pii_mask_budget_exceeded")
            return _hide_io(value)
        return self._keep(masked)


def _scrubbed_pair(key, value, *, budget: _ScrubBudget | None = None):
    """``(key, value)`` credential-scrubbed as one mapping entry.

    The depth-capped scrub sees one entry at a time, so its depth restarts
    here and a deep span tree is never cut off; a credential-named key still
    hides its value.
    """
    from tfc.logging.credential_scrub import scrub_value

    if budget is not None:
        budget.account(key)
        budget.account(value)
    try:
        scrubbed = scrub_value({key: value}, mask_credential_keys=True)
    except Exception:  # noqa: BLE001 - fail closed to _SCRUB_FAILED
        return key, _SCRUB_FAILED
    if isinstance(scrubbed, dict) and len(scrubbed) == 1:
        return next(iter(scrubbed.items()))
    # scrub_value never raises; it returns its failure marker instead.
    return key, _SCRUB_FAILED


def _put(projected, key, value, budget=None):
    safe_key, safe_value = _scrubbed_pair(key, value, budget=budget)
    projected[safe_key] = safe_value


def _scrubbed(value, budget=None):
    """A non-mapping value where a record was expected, scrubbed on its own."""
    return _scrubbed_pair("value", value, budget=budget)[1]


def _record(record, structural, redact, budget=None):
    if not isinstance(record, dict):
        return record if record is None else _scrubbed(redact(record), budget)
    projected: dict[str, Any] = {}
    for key, value in record.items():
        _put(projected, key, value if key in structural else redact(value), budget)
    return projected


def _rollup(rollup, redact, budget=None):
    if not isinstance(rollup, dict):
        return rollup if rollup is None else _scrubbed(redact(rollup), budget)
    projected = {}
    for key, value in rollup.items():
        if key == "evals" and isinstance(value, list):
            projected[key] = [_rollup_eval(item, redact, budget) for item in value]
        else:
            structural = key in _ROLLUP_STRUCTURAL_KEYS
            _put(projected, key, value if structural else redact(value), budget)
    return projected


def _rollup_eval(item, redact, budget=None):
    if not isinstance(item, dict):
        return _scrubbed(redact(item), budget)
    projected = {}
    for key, value in item.items():
        if key == "spans" and isinstance(value, list):
            projected[key] = [
                _record(row, _ROLLUP_SPAN_STRUCTURAL_KEYS, redact, budget)
                for row in value
            ]
        else:
            structural = key in _ROLLUP_EVAL_STRUCTURAL_KEYS
            _put(projected, key, value if structural else redact(value), budget)
    return projected


def _eval_score(score, redact, budget=None):
    if not isinstance(score, dict):
        return _scrubbed(redact(score), budget)
    projected: dict[str, Any] = {}
    for key, value in score.items():
        # A choices/pass-fail result is the eval's own vocabulary; free text
        # (output_str) is content.
        structural = key in _EVAL_SCORE_STRUCTURAL_KEYS or (
            key == "result" and not isinstance(value, str)
        )
        if structural:
            _put(projected, key, value, budget)
        elif key in _EVAL_SCORE_TEXT_KEYS:
            _put(projected, key, redact(value), budget)
        # Any other key is left out: the shared view is an allow-list.
    return projected


def _entry(entry, redact, budget=None):
    # The tree keys (children here, observation_spans in _project) never reach
    # the depth-capped scrub: each span's own values are scrubbed instead.
    # Walk children iteratively so deep span chains never hit recursion limits.
    if not isinstance(entry, dict):
        return _scrubbed(redact(entry), budget)
    root_projected: dict[str, Any] = {}
    stack: list[tuple[dict[str, Any], dict[str, Any]]] = [(entry, root_projected)]
    while stack:
        current, projected = stack.pop()
        for key, value in current.items():
            if key == "observation_span":
                projected[key] = _record(value, _SPAN_STRUCTURAL_KEYS, redact, budget)
            elif key == "children" and isinstance(value, list):
                projected_children: list[Any] = [None] * len(value)
                projected[key] = projected_children
                for idx in range(len(value) - 1, -1, -1):
                    child = value[idx]
                    if isinstance(child, dict):
                        child_projected: dict[str, Any] = {}
                        projected_children[idx] = child_projected
                        stack.append((child, child_projected))
                    else:
                        projected_children[idx] = _scrubbed(redact(child), budget)
            elif key == "eval_scores" and isinstance(value, list):
                projected[key] = [_eval_score(score, redact, budget) for score in value]
            elif key == "eval_rollup":
                projected[key] = _rollup(value, redact, budget)
            elif key in _ENTRY_PASSTHROUGH_KEYS:
                _put(projected, key, value, budget)
            else:
                _put(projected, key, redact(value), budget)
    return root_projected


def _project(detail, redact, budget=None):
    projected = {}
    for key, value in detail.items():
        if key == "trace":
            projected[key] = _record(value, _TRACE_STRUCTURAL_KEYS, redact, budget)
        elif key == "observation_spans" and isinstance(value, list):
            projected[key] = [_entry(entry, redact, budget) for entry in value]
        elif key == "issues" and isinstance(value, list):
            projected[key] = [
                _record(item, _ISSUE_STRUCTURAL_KEYS, redact, budget) for item in value
            ]
        elif key in _ENVELOPE_PASSTHROUGH_KEYS:
            _put(projected, key, value, budget)
        else:
            _put(projected, key, redact(value), budget)
    return projected


def _redaction_mode(project_id):
    """None (disabled), "mask_pii" or "hide_io", from the primary database."""
    from tfc.routers import force_primary
    from tracer.models.project import Project

    # Primary: a policy enabled a moment ago must not be missed on a lagging
    # replica.
    with force_primary():
        rows = list(
            Project.no_workspace_objects.filter(id=project_id).values_list(
                "metadata", flat=True
            )[:1]
        )
    if not rows:
        raise LookupError("The shared trace's project is gone.")
    metadata = rows[0] if isinstance(rows[0], dict) else {}
    if not metadata.get("pii_redaction_enabled", False):
        return None
    return "hide_io" if metadata.get("pii_redaction_mode") == "hide_io" else "mask_pii"


def _policy_mode(project_id):
    try:
        return _redaction_mode(project_id)
    except Exception:  # noqa: BLE001 - fail closed to hide_io if privacy policy lookup fails
        logger.warning("shared_trace_privacy_policy_unavailable")
        return "hide_io"


def _projected(value, mode, project):
    """``project(value, redact)`` for ``mode``, falling back to hide_io."""
    if mode == "mask_pii":
        try:
            if not pii_scrubber._ensure_engines():
                raise pii_scrubber.PIIScrubError("PII engines unavailable.")
            return project(value, _MaskWithinBudget(), None)
        except Exception as exc:  # noqa: BLE001 - fail closed to hide_io if PII masking fails; never expose raw error
            # Never the value: a scrub error message may quote it.
            logger.warning(
                "shared_trace_pii_mask_failed", error_type=type(exc).__name__
            )
            mode = "hide_io"
    if mode == "hide_io":
        return project(value, _hide_io, None)
    # Privacy disabled: content as stored, still credential-scrubbed per value.
    return project(value, _KeepWithinBudget(), None)


def project_shared_trace_detail(detail, project_id):
    """``detail`` as a share link may return it, under the current policy."""
    if not isinstance(detail, dict):
        return detail
    mode = _policy_mode(project_id)
    if mode == "mask_pii" and detail.get("detail_limited"):
        # An oversized trace is not masked inside a public request: hidden.
        mode = "hide_io"
    return _projected(detail, mode, _project)


# A shared Error Feed issue's payload (tracer/serializers/feed.py) by
# allowlist, like the trace detail: a spec names a record's structural keys
# and the nested records to walk; every other key is trace content (or text
# derived from it, which can quote it) and is redacted.
def _spec(keep=(), **nested):
    return ("record", frozenset(keep), nested)


def _each(spec):
    return ("each", spec)


_PREVIEW_SPEC = _spec({"trace_id"})
# A reel step: {label, text, span, status, isFailure, raw, meta}.
_REEL_SPEC = _each(_spec({"label", "span", "status", "isFailure"}))
_FEED_SPEC = _spec(
    {"trends"},
    issue=_spec(
        {"row", "description"},
        success_trace=_PREVIEW_SPEC,
        representative_trace=_PREVIEW_SPEC,
        rca=_spec(
            {"confidence", "evidence_trace_ids", "analyzed_at", "failures_at_run"},
            trace=_each(_spec({"type", "call_id", "tool", "confidence"})),
        ),
    ),
    overview=_spec(
        {"events_over_time", "representative_total", "users_in_window"},
        pattern_summary=_spec({"insights"}, key_moments=_each(_spec())),
        representative_traces=_each(
            _spec(
                {"id", "status", "timestamp", "summary", "agent_flow"},
                evidence=_spec({"score"}, fail_reel=_REEL_SPEC, pass_reel=_REEL_SPEC),
                root_causes=_each(_spec({"rank", "title"})),
                recommendations=_each(
                    _spec({"id", "title", "priority", "root_cause_link"})
                ),
            )
        ),
    ),
    traces=_spec(
        {"aggregates", "total", "total_exact"},
        traces=_each(
            _spec({"id", "timestamp", "latency_ms", "tokens", "cost", "score", "turns"})
        ),
    ),
    sidebar=_spec(
        {"timeline", "ai_metadata", "co_occurring_issues"},
        evaluations=_each(_spec({"label", "type", "result", "score"})),
    ),
)


def _by_spec(value, spec, redact):
    if value is None:
        return None
    if spec[0] == "each":
        if not isinstance(value, list):
            return redact(value)
        return [_by_spec(item, spec[1], redact) for item in value]
    _, keep, nested = spec
    if not isinstance(value, dict):
        return redact(value)
    projected = {}
    for key, item in value.items():
        if key in keep:
            projected[key] = item
        elif key in nested:
            projected[key] = _by_spec(item, nested[key], redact)
        else:
            projected[key] = redact(item)
    return projected


def _project_feed(payload, redact, budget=None):
    projected: dict[str, Any] = {}
    # The payload is shallow: one credential scrub per tab.
    for key, value in _by_spec(payload, _FEED_SPEC, redact).items():
        _put(projected, key, value, budget)
    return projected


_SESSION_SPEC = _spec(
    {"session_id", "name"},
    project=_spec({"id", "name"}),
    traces=_each(_spec({"trace_id", "name", "start_time"})),
)


def _project_session(payload, redact, budget=None):
    projected: dict[str, Any] = {}
    for key, value in _by_spec(payload, _SESSION_SPEC, redact).items():
        _put(projected, key, value, budget)
    return projected


def project_shared_session_payload(payload, project_id):
    """A shared session's payload under its project's current policy.

    Ids, names and times are structural; each trace's input and output are
    content. The same policy lookup, fail-closed fallback, masking budget and
    credential scrub as ``project_shared_trace_detail``.
    """
    if not isinstance(payload, dict):
        return payload
    return _projected(payload, _policy_mode(project_id), _project_session)


def project_shared_feed_payload(payload, project_id):
    """A shared Error Feed issue's payload under its project's current policy.

    The same policy lookup, fail-closed fallback, masking budget and
    credential scrub as ``project_shared_trace_detail``.
    """
    if not isinstance(payload, dict):
        return payload
    return _projected(payload, _policy_mode(project_id), _project_feed)
