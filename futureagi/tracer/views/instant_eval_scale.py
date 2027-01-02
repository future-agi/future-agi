"""
Instant eval at any size: from a view of 100 rows to one of 100,000.

POST /tracer/instant-eval/estimate/  how many rows a view holds and what reading
                                     a sample or all of them would cost
POST /tracer/instant-eval/start/     start a run over a view (or rows handed over,
                                     or a topic's units)
GET  /tracer/instant-eval/summary/   everything the charts draw, as counts
GET/POST /tracer/instant-eval/rows/   one page of rows, filtered like the charts
GET/POST /tracer/instant-eval/export/ every row the filter selects, as CSV
POST /tracer/instant-eval/control/   pause, resume, cancel, retry the failed
                                     rows, or read more of a sample

The server resolves a view's rows itself (``tracer.services.instant_eval_rows``)
instead of taking ids from the browser, reads a deterministic hash-ordered
sample of it when asked to, and keeps every row's facets in a table so the
summary and rows endpoints aggregate in SQL
(``tracer.services.instant_eval_summary``). Every read is scoped to a project
of the caller's organization.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import time
import uuid
from collections.abc import Mapping
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import NamedTuple, TypedDict

import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import TooManyFieldsSent
from django.db import transaction
from django.db.models import F, Prefetch
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.gzip import gzip_page
from drf_yasg import openapi
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from accounts.permissions import RefusesMcpKey, refuse_support_session
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    stream_while_member,
)
from agentcc.permissions import RefusesSupportWritesMixin
from tfc.routers import force_primary
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import StringOrObjectField
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import (
    RESUMABLE_TASK_STATUSES,
    EvalTask,
    EvalTaskStatus,
    RunType,
)
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.models.project import Project
from tracer.selectors.eval_tasks.scope import public_eval_config_scope
from tracer.serializers.filters import FilterListField, SessionFilterListField
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_summary as summary_service
from tracer.services import instant_eval_users as users_service
from tracer.services import instant_eval_version_split as version_split
from tracer.services.instant_eval_rows import is_instant_task as _is_instant_task
from tracer.services.instant_eval_run import (
    ACTIVE,
    DEFAULT_SAMPLE,
    FINISHED_SUMMARY_TTL,
    MAX_QUESTIONS,
    STALL_CHECK_TTL,
    STALLED,
    CreditCheckUnavailable,
    _credits,
    _in_flight,
    _iso,
    _live_summary_age,
    _question,
    _rows_for,
    _run_of,
    _status,
    _summary_key,
    _task_ids,
    _unit_of,
    _view,
    _workflow_gone,
    asked_order,
    check_credits,
    compute_split,
    compute_summary,
    credits_per_answer,
    max_rows,
    run_stamp,
    summary_finished,
    with_primary_evals,
)
from tracer.services.instant_eval_topic_scope import (
    TopicScopeError,
    counted_unit,
    resolve_topic_scope,
)
from tracer.services.user_filter_capabilities import (
    validate_users_filter_capabilities,
)
from tracer.views._license import InstantEvalLicenseRequired
from tracer.views.instant_eval import (
    INSTANT_TASK_PREFIX,
    MAX_ANSWER_ROWS,
    _org,
    _project,
)

logger = structlog.get_logger(__name__)

UNITS = ["traces", "spans", "sessions", "users"]
# The Observe date options a view's window comes from.
DATE_PRESETS = ["Today", "Yesterday", "7D", "30D", "3M", "6M", "12M", "Custom"]
SAMPLE_SIZES = (500, 1000, 2000, 5000)
MAX_HANDOVER_IDS = 5000
MAX_PAGE_SIZE = 200
MAX_COMPACT_PAGE = 1500


def confirm_rows() -> int:
    return int(getattr(settings, "INSTANT_EVAL_CONFIRM_ROWS", 5_000))


def row_count_allowed(rows: int) -> bool:
    return 0 < rows <= max_rows()


def row_count_needs_confirm(rows: int) -> bool:
    return rows > confirm_rows()


def max_active() -> int:
    return int(getattr(settings, "INSTANT_EVAL_MAX_ACTIVE_PER_ORG", 2))


def answers_per_minute() -> float:
    # What a run is assumed to drain at; the summary reports the real rate
    # once answers land.
    return float(getattr(settings, "INSTANT_EVAL_ASSUMED_ROWS_PER_MIN", 300))


ERRORS = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}


class InstantEvalBusyRunSerializer(serializers.Serializer):
    task_id = serializers.CharField()
    project_id = serializers.CharField()
    question = serializers.CharField(allow_blank=True)
    rows = serializers.IntegerField()
    started_by = serializers.CharField(allow_blank=True)
    started_at = serializers.CharField(allow_null=True)


class InstantEvalLimitDetailSerializer(serializers.Serializer):
    message = serializers.CharField()
    error_code = serializers.CharField()
    # A run waiting for its confirm: what it would read and cost (null where
    # Instant eval isn't billed).
    rows_to_read = serializers.IntegerField(required=False)
    credits_estimate = serializers.FloatField(required=False, allow_null=True)
    # Refused for credits: what is left, and the largest sample that fits.
    credits_left = serializers.FloatField(required=False, allow_null=True)
    sample_size = serializers.IntegerField(required=False, allow_null=True)
    # The organization's runs in flight, when it is at its limit.
    runs = InstantEvalBusyRunSerializer(many=True, required=False)


class InstantEvalLimitErrorSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=False)
    type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    detail = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    message = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    error = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    result = InstantEvalLimitDetailSerializer(required=False)


class InstantEvalRefusalField(StringOrObjectField):
    """A refusal's text, or for a question on Jev without the organization's
    TypeSafe key {"message", "error_code": "JEV_KEY_MISSING", "settings_path"}."""

    class Meta:
        swagger_schema_fields = {
            "x-string-or-object": True,
            "description": "String or JSON object.",
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "error_code": {"type": "string"},
                "settings_path": {"type": "string"},
            },
        }


class InstantEvalBadRequestSerializer(ApiErrorResponseSerializer):
    result = InstantEvalRefusalField(required=False)


LIMIT_ERRORS = {
    **ERRORS,
    400: InstantEvalBadRequestSerializer,
    402: InstantEvalLimitErrorSerializer,
    403: InstantEvalLimitErrorSerializer,
    409: InstantEvalLimitErrorSerializer,
    422: ApiErrorResponseSerializer,
    429: InstantEvalLimitErrorSerializer,
}


# The units a topic is asked about by: the ones Topics counts.
TOPIC_UNITS = ("sessions", "traces")
WINDOW_COLUMNS = ("created_at", "start_time")


def _is_window_filter(item) -> bool:
    """The view's date window: a created_at (or start_time) "between"."""
    if not isinstance(item, dict):
        return False
    config = item.get("filter_config")
    return (
        item.get("column_id") in WINDOW_COLUMNS
        and isinstance(config, dict)
        and config.get("filter_op") == "between"
    )


# ─── Serializers ─────────────────────────────────────────────────────────────
class InstantEvalTopicScopeSerializer(serializers.Serializer):
    # A topic of the project's Topics, in its lens. A merged topic is read as
    # the topic it went into.
    lens = serializers.CharField(max_length=64)
    topic_id = serializers.UUIDField()


class InstantEvalScopeSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit = serializers.ChoiceField(choices=UNITS)
    # The view's filters, as its grid sends them (the window included). The
    # session list's filter contract is the widest of the grids'.
    filters = SessionFilterListField(required=False, default=list)
    # Rows handed over by id (a selection, an Insights category).
    ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=MAX_HANDOVER_IDS,
    )
    # None (or absent) reads every row of the view. Up to the view's rows, and
    # the rows one run reads (``sample_error`` and the start's 400 say so).
    sample_size = serializers.IntegerField(
        min_value=1,
        required=False,
        allow_null=True,
        error_messages={"min_value": "Choose a sample of at least 1."},
    )
    # The view's date option and how its scope reads ("Past 7D · 2 filters"),
    # kept with the run so it can be asked again: the page re-anchors a
    # preset's window to now, and a custom window stays.
    date_preset = serializers.ChoiceField(
        choices=DATE_PRESETS, required=False, allow_null=True
    )
    # The API field is named label, as Field's own.
    label = serializers.CharField(  # type: ignore[assignment]
        max_length=300, required=False, allow_blank=True, allow_null=True
    )
    # The Users view's search text: a user question reads only the users it
    # finds.
    search = serializers.CharField(max_length=200, required=False, allow_blank=True)
    # Every unit Topics put in this topic in the view's window, resolved here
    # rather than handed over by id. Only the window applies to it.
    topic = InstantEvalTopicScopeSerializer(required=False, allow_null=True)

    def get_fields(self):
        fields = super().get_fields()
        initial = getattr(self, "initial_data", None)
        if isinstance(initial, Mapping) and initial.get("unit") == "users":
            fields["filters"] = FilterListField(required=False, default=list)
        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("topic"):
            self._validate_topic(attrs)
        if attrs["unit"] != "users" and (attrs.get("search") or "").strip():
            raise serializers.ValidationError(
                {"search": "Search text only narrows a question about users."}
            )
        if attrs["unit"] == "users":
            validate_users_filter_capabilities(attrs.get("filters") or [])
            if refused := users_service.unsupported_filter_message(
                attrs.get("filters") or []
            ):
                raise serializers.ValidationError(refused)
        # A window the lists would refuse is refused here too, instead of
        # falling back to the last 30 days.
        if problem := rows_service.window_problem(attrs.get("filters") or []):
            raise serializers.ValidationError(problem)
        return attrs

    @staticmethod
    def _validate_topic(attrs) -> None:
        """A topic is read in a date window, narrowed by the view's filters
        when it has any: no rows handed over and no search."""
        if attrs.get("ids"):
            raise serializers.ValidationError(
                {"ids": "Ask about a topic or about rows handed over, not both."}
            )
        if (attrs.get("search") or "").strip():
            raise serializers.ValidationError(
                {"search": "Search text doesn't narrow a topic."}
            )
        if attrs["unit"] not in TOPIC_UNITS:
            raise serializers.ValidationError(
                {"unit": "A topic is asked about by sessions or traces."}
            )


class InstantEvalEstimateRequestSerializer(InstantEvalScopeSerializer):
    questions = serializers.IntegerField(
        min_value=1, max_value=MAX_QUESTIONS, required=False, default=1
    )


class InstantEvalChoiceSerializer(serializers.Serializer):
    sample_size = serializers.IntegerField(allow_null=True)
    rows_to_read = serializers.IntegerField()
    # Null where Instant eval isn't billed (off Cloud, or no billing config),
    # as is every credit figure below.
    credits_estimate = serializers.FloatField(allow_null=True)
    seconds_estimate = serializers.IntegerField()
    needs_confirm = serializers.BooleanField()
    allowed = serializers.BooleanField()
    # More credits than the organization has left, or billing stops runs.
    credit_limited = serializers.BooleanField()


class InstantEvalCreditCheckSerializer(serializers.Serializer):
    # Whether the chosen size (at the questions asked) can start.
    allowed = serializers.BooleanField()
    # FREE_TIER_LIMIT, BUDGET_LIMIT, BUDGET_PAUSED, PAYMENT_REQUIRED, ...:
    # why the chosen size can't start, else why a larger run can't (the cap
    # ``credits_left`` is: the plan's, or a pause budget's), else null.
    error_code = serializers.CharField(allow_null=True)
    current_usage = serializers.FloatField(allow_null=True)
    limit = serializers.FloatField(allow_null=True)
    # Credits left this month, or None when no cap this view can reach.
    credits_left = serializers.FloatField(allow_null=True)
    # A paused budget or an unpaid invoice: no run can start.
    blocked = serializers.BooleanField()
    message = serializers.CharField(allow_null=True)


class InstantEvalSampleErrorSerializer(serializers.Serializer):
    # INSTANT_EVAL_SAMPLE_TOO_LARGE.
    error_code = serializers.CharField()
    message = serializers.CharField()
    # The largest sample, in the view's unit, that can run.
    sample_size = serializers.IntegerField()


class InstantEvalEstimateSerializer(serializers.Serializer):
    population = serializers.IntegerField()
    population_is_lower_bound = serializers.BooleanField()
    rows_to_read = serializers.IntegerField()
    questions = serializers.IntegerField()
    credits_estimate = serializers.FloatField(allow_null=True)
    # What Jev charges for one answer, in credits.
    credits_per_answer = serializers.FloatField(allow_null=True)
    seconds_estimate = serializers.IntegerField()
    needs_confirm = serializers.BooleanField()
    max_rows = serializers.IntegerField()
    confirm_rows = serializers.IntegerField()
    default_sample_size = serializers.IntegerField(allow_null=True)
    # Sessions read per user, for a user question.
    sessions_per_user = serializers.IntegerField(allow_null=True)
    choices = InstantEvalChoiceSerializer(many=True)
    # The organization's credit cap against the chosen size, and the
    # largest sample (in the view's unit) its credits left pay for.
    credit_check = InstantEvalCreditCheckSerializer()
    credit_max_sample = serializers.IntegerField(allow_null=True)
    # The absolute window the run reads: {"from", "to"}.
    window = serializers.JSONField()
    # Why the chosen sample size can't run (more than the view holds, or than
    # one run reads), or None. Starting it is refused with the same message.
    sample_error = InstantEvalSampleErrorSerializer(allow_null=True)
    # How Jev will authenticate and bill for this project/org ("byok",
    # "managed", or "unavailable") and who pays for model inference.
    credential_mode = serializers.ChoiceField(
        choices=("byok", "managed", "unavailable"), required=False, allow_null=True
    )
    payer = serializers.ChoiceField(
        choices=("own_provider_key", "future_agi_credits"),
        required=False,
        allow_null=True,
    )


class InstantEvalEstimateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalEstimateSerializer()


ORIGIN_KINDS = ("why", "topic", "view", "ask")
# What the question checks, when it is one Topics also measures: a "did it
# resolve?" question is compared with Topics' resolution rate.
ORIGIN_CHECKS = ("resolution",)


class InstantEvalOriginSplitSerializer(serializers.Serializer):
    # The split a change explanation's question asks for, as the summary's
    # ``split`` parameter reads it.
    by = serializers.ChoiceField(choices=summary_service.SPLIT_BY)
    value = serializers.CharField(max_length=255, required=False, allow_blank=True)
    at = serializers.CharField(max_length=64, required=False, allow_blank=True)
    # How the split's newer side is named ("Prompt v2.4"). The API field is
    # named label, as Field's own.
    label = serializers.CharField(max_length=200, required=False, allow_blank=True)  # type: ignore[assignment]


class InstantEvalOriginSerializer(serializers.Serializer):
    """Where a question came from, kept with its run so the run can lead back
    there and ask what its origin asked: a change explanation (its split by
    version), a topic, an Observe view, or another run."""

    kind = serializers.ChoiceField(choices=ORIGIN_KINDS)
    # The way back's words ("The explanation", the topic's name, "Sessions").
    # The API field is named label, as Field's own.
    label = serializers.CharField(max_length=200, required=False, allow_blank=True)  # type: ignore[assignment]
    # The way back: a path in this app.
    href = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    split = InstantEvalOriginSplitSerializer(required=False, allow_null=True)
    check = serializers.ChoiceField(
        choices=ORIGIN_CHECKS, required=False, allow_null=True
    )
    # The answer that means something went wrong ("Yes" to "Did this trace
    # fail?"); "No" when left out.
    problem = serializers.CharField(max_length=100, required=False, allow_blank=True)
    # A topic's question: the names Track as topic gives its Yes and its No
    # conversations ("said done while pending", "status reported correctly").
    track = serializers.ListField(
        child=serializers.CharField(max_length=60),
        min_length=2,
        max_length=2,
        required=False,
    )

    def validate_href(self, value):
        value = (value or "").strip()
        # Browsers read "\" as "/" and drop tabs and line breaks, so "/\host"
        # or "/<tab>/host" would leave the app just as "//host" does.
        if value and (
            not value.startswith("/")
            or value.startswith("//")
            or any(char == "\\" or char < " " for char in value)
        ):
            raise serializers.ValidationError("The way back is a path in this app.")
        return value

    def validate_split(self, value):
        if not value:
            return None
        raw = {key: value[key] for key in ("by", "value", "at") if value.get(key)}
        try:
            summary_service.parse_split(raw)
        except summary_service.BadFilter as exc:
            raise serializers.ValidationError(str(exc)) from None
        return value


def clean_origin(origin) -> dict | None:
    """The origin as a run keeps it: only the parts it said, blanks dropped."""
    if not origin:
        return None
    kept = {"kind": origin["kind"]}
    for key in ("label", "href", "check", "problem", "track"):
        if origin.get(key):
            kept[key] = origin[key]
    split = origin.get("split")
    if split:
        kept["split"] = {key: split[key] for key in split if split.get(key)}
    return kept


class InstantEvalStartRequestSerializer(InstantEvalScopeSerializer):
    config_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=MAX_QUESTIONS
    )
    confirm = serializers.BooleanField(required=False, default=False)
    # The rows the person confirmed (the browser's count). A start that would
    # read more than that asks again with the server's numbers, so a confirm
    # never covers more than it said.
    confirmed_rows = serializers.IntegerField(min_value=0, required=False)
    # Where the question came from (a change explanation, a topic, a view):
    # the run's way back, its split by version and what it checks.
    origin = InstantEvalOriginSerializer(required=False, allow_null=True)
    # A question asked of a topic: hand back the run that just started asking
    # it of the same rows, rather than read (and charge) them a second time.
    reuse_existing = serializers.BooleanField(required=False, default=False)


class InstantEvalStartSerializer(serializers.Serializer):
    task_id = serializers.CharField()
    # Whether an earlier start's run was handed back (``reuse_existing``), and
    # the questions it asks: that start may have saved its own.
    reused = serializers.BooleanField()
    config_ids = serializers.ListField(child=serializers.CharField())
    unit = serializers.CharField()
    population = serializers.IntegerField()
    rows_requested = serializers.IntegerField()
    is_sample = serializers.BooleanField()
    credits_estimate = serializers.FloatField(allow_null=True)
    date_preset = serializers.CharField(allow_null=True)
    # The API field is named label, as Field's own.
    label = serializers.CharField(allow_null=True, allow_blank=True)  # type: ignore[assignment]


class InstantEvalStartResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalStartSerializer()


class InstantEvalRunQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    eval_task_id = serializers.UUIDField()
    unit = serializers.ChoiceField(choices=UNITS, required=False)
    config_ids = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )
    # The viewer's IANA time zone: every time bucket is local to it.
    tz = serializers.CharField(max_length=64, required=False, default="UTC")


class InstantEvalSummaryQuerySerializer(InstantEvalRunQuerySerializer):
    # {"by": "model" | "prompt_version" | "window", "value"?, "at"?} as JSON:
    # the run's answers split in two as well (a run seeded from a change
    # explanation asks for it).
    split = serializers.CharField(max_length=1000, required=False, allow_blank=True)

    def validate_split(self, value):
        try:
            return summary_service.parse_split(value)
        except summary_service.BadFilter as exc:
            raise serializers.ValidationError(str(exc)) from None


class InstantEvalGroupListField(serializers.ListField):
    def get_value(self, dictionary):
        # Read POST preserves JSON values inside a QueryDict. Its getlist()
        # would otherwise wrap the JSON array as one nested list; GET still
        # reads repeated parameters through ListField's normal path.
        value = dictionary.get(self.field_name)
        if isinstance(value, list):
            return value
        return super().get_value(dictionary)


class InstantEvalRowsQuerySerializer(InstantEvalRunQuerySerializer):
    config_id = serializers.UUIDField(required=False)
    answer = serializers.CharField(max_length=500, required=False)
    # [{"config_id", "answer"}, ...] as JSON: every one must hold.
    answers = serializers.CharField(max_length=4000, required=False)
    time_from = serializers.CharField(max_length=64, required=False)
    time_to = serializers.CharField(max_length=64, required=False)
    # "<dim>:<key>"; repeat the parameter for any of several groups. A key is
    # taken whole (it may hold a comma). A pattern can select one key per
    # answered row, even when its custom range spans more than 400 days.
    group = InstantEvalGroupListField(
        child=serializers.CharField(max_length=300),
        required=False,
        max_length=max_rows(),
    )
    user = serializers.CharField(max_length=255, required=False)
    model = serializers.CharField(max_length=255, required=False)
    error = serializers.BooleanField(required=False, allow_null=True, default=None)
    unsure = serializers.BooleanField(required=False, default=False)
    q = serializers.CharField(max_length=200, required=False, allow_blank=True)
    cursor = serializers.CharField(max_length=500, required=False, allow_blank=True)
    page_size = serializers.IntegerField(
        min_value=1, max_value=MAX_COMPACT_PAGE, required=False, default=50
    )
    # Rows for the charts' squares: up to 1,500 a page, without explanations.
    compact = serializers.BooleanField(required=False, default=False)
    sort = serializers.ChoiceField(
        choices=["time", "-time", "confidence"], required=False, default="-time"
    )


class InstantEvalExportQuerySerializer(InstantEvalRowsQuerySerializer):
    # A user question's sessions, a line each, instead of a line per user.
    sessions = serializers.BooleanField(required=False, default=False)


class InstantEvalQuestionSerializer(serializers.Serializer):
    config_id = serializers.CharField()
    question = serializers.CharField(allow_blank=True)
    answer_type = serializers.CharField()
    labels = serializers.ListField(child=serializers.CharField())


class InstantEvalPersonSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    email = serializers.CharField(allow_blank=True)


class InstantEvalSampleSerializer(serializers.Serializer):
    population = serializers.IntegerField()
    population_is_lower_bound = serializers.BooleanField()
    requested = serializers.IntegerField()
    read = serializers.IntegerField()
    is_sample = serializers.BooleanField()
    can_extend = serializers.BooleanField()
    next_size = serializers.IntegerField()


class InstantEvalFailureSerializer(serializers.Serializer):
    # The explanation most of the run's failed answers carry, and whether
    # every one of them carries it.
    message = serializers.CharField()
    every = serializers.BooleanField()
    # A missing or rejected TypeSafe key, fixed under Settings → AI Providers.
    ai_providers = serializers.BooleanField()


class InstantEvalSummarySerializer(serializers.Serializer):
    status = serializers.CharField()
    unit = serializers.CharField()
    preparing = serializers.BooleanField()
    total = serializers.IntegerField()
    answered = serializers.IntegerField()
    failed = serializers.IntegerField()
    pending = serializers.IntegerField()
    not_read = serializers.IntegerField()
    started_at = serializers.CharField(allow_null=True)
    finished_at = serializers.CharField(allow_null=True)
    rate_per_min = serializers.FloatField(allow_null=True)
    eta_s = serializers.IntegerField(allow_null=True)
    created_by = InstantEvalPersonSerializer(allow_null=True)
    # Both null where Instant eval isn't billed.
    credits_estimate = serializers.FloatField(allow_null=True)
    # What the answers given so far cost (a failed answer isn't billed).
    credits_used = serializers.FloatField(allow_null=True)
    # Paused, with this many rows still being read (their answers will land).
    in_flight = serializers.IntegerField(allow_null=True)
    # Running, but no answer has landed for this many seconds (two minutes
    # or more): the workers are busy elsewhere, or coming back.
    waiting_s = serializers.IntegerField(allow_null=True)
    # A finished run that answered nothing: why, from its rows.
    failure = InstantEvalFailureSerializer(allow_null=True, required=False)
    # How long the run actually answered (minutes in which answers landed),
    # and how long it sat paused or stopped since it started.
    active_s = serializers.IntegerField(allow_null=True)
    idle_s = serializers.IntegerField(allow_null=True)
    sample = InstantEvalSampleSerializer()
    window = serializers.JSONField()
    scope = serializers.JSONField()
    questions = InstantEvalQuestionSerializer(many=True)
    counts = serializers.JSONField()
    unsure = serializers.JSONField()
    timeline = serializers.JSONField()
    groups = serializers.JSONField()
    cross = serializers.JSONField()
    # A user question's sessions read, behind its users; null otherwise.
    sessions_read = serializers.IntegerField(allow_null=True, required=False)
    # Only when asked for: {"by", "value", "at", "available", "with",
    # "without"}, each side {"n", "answers"}; the sides add up to the run.
    split = serializers.JSONField(required=False)


class InstantEvalSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalSummarySerializer()


class InstantEvalRowsResultSerializer(serializers.Serializer):
    rows = serializers.ListField(child=serializers.JSONField())
    next_cursor = serializers.CharField(allow_null=True)
    total = serializers.IntegerField()


class InstantEvalRowsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalRowsResultSerializer()


class InstantEvalControlRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    eval_task_id = serializers.UUIDField()
    action = serializers.ChoiceField(
        choices=["pause", "resume", "cancel", "retry_failed", "read_more"]
    )
    # read_more: how many more rows; absent or null reads the rest of the view.
    more = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    confirm = serializers.BooleanField(required=False, default=False)


class InstantEvalControlSerializer(serializers.Serializer):
    status = serializers.CharField()
    message = serializers.CharField()
    rows_requested = serializers.IntegerField(required=False)
    retried = serializers.IntegerField(required=False)


class InstantEvalControlResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InstantEvalControlSerializer()


# ─── Helpers ─────────────────────────────────────────────────────────────────


# Credit refusals that no smaller run gets past.
CREDIT_MESSAGES = {
    "BUDGET_PAUSED": (
        "Jev runs are paused by your budget limit. Raise or remove it in "
        "billing to run this."
    ),
    "PAYMENT_REQUIRED": (
        "Your subscription has unpaid invoices. Update your payment method "
        "in billing to run this."
    ),
    "JEV_CREDITS_EXHAUSTED": (
        "Not enough Future AGI credits to run Jev. Add credits in "
        "Settings → Billing, or add your own TypeSafe API key under "
        "Settings → AI Providers."
    ),
}


CREDIT_CHECK_UNAVAILABLE = (
    "Credits can't be checked right now, so the run wasn't started. "
    "Please retry in a moment."
)

# Refusals that say what is left, so a smaller run may fit: the free tier's
# credits (none, once the Developer plan's are used up), or a pause budget the
# run would cross.
CAP_CODES = ("FREE_TIER_LIMIT", "DEVELOPER_CREDITS_EXHAUSTED", "BUDGET_LIMIT")


def credit_check_unavailable(gm):
    return gm.custom_error_response(
        503, CREDIT_CHECK_UNAVAILABLE, code="credit_check_unavailable"
    )


def _credits_per_answer(org=None) -> float | None:
    """Read the rate for an organization, retaining compatibility with old
    zero-argument test doubles while the production helper accepts ``org``."""
    try:
        parameters = inspect.signature(credits_per_answer).parameters.values()
    except (TypeError, ValueError):
        # A callable without an inspectable signature should receive the
        # organization. Production billing helpers have a normal signature.
        return credits_per_answer(org)
    accepts_positional = any(
        parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for parameter in parameters
    ) or any(
        parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters
    )
    return credits_per_answer(org) if accepts_positional else credits_per_answer()


def shown_credits_per_answer(org=None) -> float | None:
    """The rate for what only shows credits (a run's summary, History): no
    credits shown, rather than a page that won't open, while a Cloud's
    billing config fails to load. Whatever starts answers refuses instead."""
    try:
        return _credits_per_answer(org)
    except CreditCheckUnavailable:
        return None


def _credits_left(*results) -> float | None:
    """Credits left this month, from whichever refusal reported the cap."""
    for result in results:
        if result is not None and result.error_code in CAP_CODES:
            return max(0.0, float(result.limit or 0) - float(result.current_usage or 0))
    return None


def _blocked(*results) -> bool:
    """Billing stops every run: a paused budget, an unpaid invoice."""
    return any(
        result is not None and result.error_code not in ("", *CAP_CODES)
        for result in results
    )


def _fits(
    left: float | None, unit: str, questions: int, population: int, rate: float | None
) -> int | None:
    """The largest sample, in the view's unit, that ``left`` credits pay for
    at ``rate`` credits per answer."""
    if left is None or not rate:
        return None
    per_unit = _rows_for(unit, 1) * max(1, questions) * rate
    return min(population, int((left + 1e-9) // per_unit))


def _usd_amount(credits: float) -> str:
    """Server credits ($0.01 each) formatted in US dollars, matching frontend
    ``creditsAsUsd`` ("$1.20", "<$0.01", "$0.00", "–")."""
    value = float(credits)
    if not math.isfinite(value):
        return "–"
    safe = max(0.0, value)
    if 0 < safe < 1:
        return "<$0.01"
    whole = math.trunc(safe)
    cents = whole + (1 if safe - whole >= 0.5 else 0)
    usd = Decimal(str(float(cents) / 100))
    with localcontext() as ctx:
        exp = usd.as_tuple().exponent
        extra = abs(exp) if isinstance(exp, int) else 0
        ctx.prec = max(ctx.prec, len(usd.as_tuple().digits) + extra + 10)
        quantized = usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"${quantized:,.2f}"


def _amount(credits: float) -> str:
    """Prose USD amount for left/budget copy: "$1.20", "under $0.01"."""
    text = _usd_amount(credits)
    return f"under {text[1:]}" if text.startswith("<") else text


def _credit_words(credits: float) -> str:
    """Prose USD estimate: "about $1.20", "under $0.01"."""
    text = _usd_amount(credits)
    return f"under {text[1:]}" if text.startswith("<") else f"about {text}"


def _credit_message(result, credits: float, left: float | None, fits, unit) -> str:
    if result.error_code == "JEV_CREDITS_EXHAUSTED":
        return result.reason or CREDIT_MESSAGES["JEV_CREDITS_EXHAUSTED"]
    if result.error_code == "DEVELOPER_CREDITS_EXHAUSTED":
        # Sign-up and added credits: none of them come back next month.
        return (
            f"This run needs {_credit_words(credits)}; your credits are used "
            "up. Add credits or upgrade your plan in billing to run it."
        )
    if result.error_code in CAP_CODES and left is not None:
        budget = result.error_code == "BUDGET_LIMIT"
        some = left >= 0.05
        if budget:
            have = f"your budget limit allows {_amount(left) if some else 'no'} more"
        else:
            have = f"you have {_amount(left) if some else 'none'} left"
        message = f"This run needs {_credit_words(credits)}; {have} this month."
        if fits:
            return f"{message} A sample of up to {fits:,} {unit} fits."
        if budget:
            return f"{message} Raise or remove it in billing to run this."
        return f"{message} Upgrade your plan in billing to run it."
    return CREDIT_MESSAGES.get(result.error_code) or (
        result.reason or "Your plan doesn't allow this run right now."
    )


def _credit_refusal(gm, refused, credits, unit, questions, population, rate):
    """Billing refused a run costing ``credits``: why, and the largest
    sample of ``population`` that fits what is left."""
    left = _credits_left(refused)
    fits = None if _blocked(refused) else _fits(left, unit, questions, population, rate)
    return gm.custom_error_response(
        402
        if refused.error_code
        in ("PAYMENT_REQUIRED", "JEV_CREDITS_EXHAUSTED", "BALANCE_EXHAUSTED")
        else 403,
        {
            "message": _credit_message(refused, credits, left, fits, unit),
            "error_code": refused.error_code or "INSTANT_EVAL_CREDITS",
            "credits_estimate": credits,
            "credits_left": left,
            "sample_size": fits or None,
            "rows_to_read": _rows_for(unit, fits) if fits else 0,
        },
        code="instant_eval_credits",
    )


def _confirm_response(gm, reading: str, rows: int, credits: float | None):
    """409 holding a large run for its confirm: "Reading 6,000 rows costs
    about $3.60. Confirm to start.", without the cost where the run isn't
    billed."""
    cost = f" costs {_credit_words(credits)}" if credits is not None else ""
    return gm.custom_error_response(
        409,
        {
            "message": f"{reading}{cost}. Confirm to start.",
            "error_code": "INSTANT_EVAL_CONFIRM",
            "rows_to_read": rows,
            "credits_estimate": credits,
        },
        code="confirm_required",
    )


def _seconds(rows: int, questions: int) -> int:
    return int(math.ceil(10 + rows * questions / answers_per_minute() * 60))


def _choice(
    unit: str,
    population: int,
    size: int | None,
    questions: int,
    rate: float | None,
    left: float | None = None,
    blocked: bool = False,
) -> dict:
    count = population if size is None else min(size, population)
    rows = _rows_for(unit, count)
    credits = _credits(rows, questions, rate)
    limited = blocked or (
        left is not None and credits is not None and credits > left + 1e-9
    )
    return {
        "sample_size": size,
        "rows_to_read": rows,
        "credits_estimate": credits,
        "seconds_estimate": _seconds(rows, questions),
        "needs_confirm": row_count_needs_confirm(rows),
        "allowed": row_count_allowed(rows) and not limited,
        "credit_limited": limited,
    }


SAMPLE_TOO_LARGE = "INSTANT_EVAL_SAMPLE_TOO_LARGE"


def _noun(unit: str, n: int) -> str:
    return unit[:-1] if n == 1 else unit


def _sample_error(
    unit: str, size: int | None, population: int, lower_bound: bool = False
) -> dict | None:
    """Why a chosen sample can't run, with the largest that can: more rows
    than one run reads, or (when that isn't the limit) more than the view
    holds. A user question's sample is in users and its rows are their
    sessions; a view still being counted is held to the rows alone."""
    if size is None or population <= 0:
        return None
    per_unit = _rows_for(unit, 1)
    cap = max_rows() // per_unit
    if lower_bound or population > cap:
        if size <= cap:
            return None
        largest = cap
        per = f" ({cap:,} users at {per_unit} sessions each)" if unit == "users" else ""
        message = (
            f"One run reads at most {max_rows():,} rows{per}; choose up to {cap:,}."
        )
    else:
        if size <= population:
            return None
        largest = population
        verb = "is" if population == 1 else "are"
        message = (
            f"There {verb} only {population:,} {_noun(unit, population)} in this "
            f"view; choose up to {population:,}."
        )
    return {"error_code": SAMPLE_TOO_LARGE, "message": message, "sample_size": largest}


def _active_runs(org):
    return list(
        InstantEvalRun.objects.filter(
            organization=org,
            cancelled_at__isnull=True,
            eval_task__deleted=False,
            eval_task__status__in=ACTIVE,
        )
        # A continuous task never finishes: it is not a run in flight.
        .exclude(eval_task__run_type=RunType.CONTINUOUS)
        .select_related("eval_task", "created_by")
        .order_by("created_at")
    )


def _busy_response(gm, runs):
    """Count organization-wide, but name only runs visible in this workspace."""
    visible_projects = set(
        Project.objects.filter(id__in=[run.project_id for run in runs]).values_list(
            "id", flat=True
        )
    )
    described = []
    for run in runs:
        if run.project_id not in visible_projects:
            continue
        name = (run.eval_task.name or "").removeprefix(f"{INSTANT_TASK_PREFIX} · ")
        who = run.created_by.name if run.created_by else "someone"
        described.append(
            {
                "task_id": str(run.eval_task_id),
                "project_id": str(run.project_id),
                "question": name,
                "rows": run.rows_requested,
                "started_by": who,
                "started_at": _iso(run.created_at),
            }
        )
    names = "; ".join(
        f"“{d['question']}” ({d['rows']:,} rows, started by {d['started_by']})"
        for d in described
    )
    message = (
        f"Your organization already has {len(runs)} Instant eval "
        f"run{'s' if len(runs) != 1 else ''} in progress, the most it runs at once."
    )
    if names:
        message += f" Visible runs: {names}."
    message += " Pause or cancel a run you can access, or wait for one to finish."
    return gm.custom_error_response(
        429,
        {"message": message, "error_code": "INSTANT_EVAL_BUSY", "runs": described},
        code="instant_eval_busy",
    )


JEV_KEY_MISSING = "JEV_KEY_MISSING"
AI_PROVIDERS_SETTINGS_PATH = "/dashboard/settings/ai-providers"


def _questions(task):
    """A task's questions with their templates, for the Jev key check."""
    return task.evals.select_related("eval_template")


def _jev_models_in(configs) -> list[str]:
    from model_hub.utils.jev_templates import binding_model
    from tfc.ee_gates import is_jev_model

    models = []
    for c in configs:
        model = binding_model(c.eval_template, model=c.model, runtime_config=c.config)
        if is_jev_model(model) and model not in models:
            models.append(model)
    return models


def _resolve_project_workspace_id(project):
    workspace_id = getattr(project, "workspace_id", None)
    if workspace_id:
        return workspace_id
    org_id = getattr(project, "organization_id", None)
    if not org_id:
        return None
    from accounts.models.workspace import Workspace

    try:
        return (
            Workspace.objects.filter(
                organization_id=org_id,
                is_default=True,
                is_active=True,
            )
            .values_list("id", flat=True)
            .first()
        )
    except Exception:  # noqa: BLE001 - pure unit tests without DB workspace rows
        return None


def _inspect_project_jev_route(project, org=None, *, model: str = "jev-latest") -> dict:
    from tfc.middleware.workspace_context import (
        get_current_workspace,
        set_workspace_context,
    )
    from tracer.ee_boundary import inspect_jev_route

    org_id = getattr(org, "id", None) or getattr(project, "organization_id", None)
    if not org_id:
        return {"credential_mode": "unavailable", "payer": None}
    scope = get_current_workspace()
    set_workspace_context(workspace=None)
    try:
        workspace_id = _resolve_project_workspace_id(project)
        return inspect_jev_route(
            str(org_id),
            str(workspace_id) if workspace_id else None,
            model=model,
        )
    finally:
        set_workspace_context(workspace=scope)


def _uses_managed_jev(project, configs) -> bool:
    jev_models = _jev_models_in(configs)
    if not jev_models:
        return False
    return any(
        _inspect_project_jev_route(project, model=model)["credential_mode"] == "managed"
        for model in jev_models
    )


def _check_jev_credits(org, credits, project, configs):
    """Run standard Jev credit checks plus the managed wallet check when Jev
    will run on Future AGI credits."""
    from tracer.ee_boundary import check_managed_jev_wallet

    refused = check_credits(org, credits)
    if refused is not None:
        return refused
    if org is not None and _uses_managed_jev(project, configs):
        return check_managed_jev_wallet(org.id)
    return None


def _jev_key_missing(gm, project, configs):
    """400 when a question runs on Jev and the organization has neither a saved
    TypeSafe key nor an eligible managed gateway route: every row would fail on
    it, so the run doesn't start. None when it can run."""
    jev_models = _jev_models_in(configs)
    if not jev_models:
        return None
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from tfc.middleware.workspace_context import (
        get_current_workspace,
        set_workspace_context,
    )
    from tracer.ee_boundary import resolve_jev_route

    # Read as the eval runner reads it, outside any request: in the project's
    # workspace (else the organization's default), falling back to a key saved
    # for the whole organization, which the request's workspace scope would
    # hide from a non-default workspace.
    scope = get_current_workspace()
    set_workspace_context(workspace=None)
    try:
        workspace_id = _resolve_project_workspace_id(project)
        for model in jev_models:
            resolve_jev_route(
                model,
                str(project.organization_id),
                str(workspace_id) if workspace_id else None,
            )
    except MissingProviderKeyError as missing:
        return gm.custom_error_response(
            400,
            {
                # Names the TypeSafe key, as every Jev answer's lookup would.
                "message": str(missing),
                "error_code": JEV_KEY_MISSING,
                "settings_path": AI_PROVIDERS_SETTINGS_PATH,
            },
            code=JEV_KEY_MISSING,
        )
    finally:
        set_workspace_context(workspace=scope)
    return None


def _start_workflow_on_commit(task, *, replace: bool) -> None:
    from tfc.temporal.eval_tasks.client import start_eval_task_workflow_sync

    def start():
        try:
            start_eval_task_workflow_sync(task, replace_existing=replace)
        except Exception:
            logger.exception("instant_eval_workflow_start_failed", task_id=str(task.id))
            # A failed dispatch never reached selection: drop any older reason.
            EvalTask.objects.filter(id=task.id).update(
                status=EvalTaskStatus.FAILED, failure_reason=None
            )

    transaction.on_commit(start)


class ResolvedScope(NamedTuple):
    population: rows_service.Population
    # The rows read by id: handed over, or a topic's units.
    ids: list[str] | None
    # A topic's {lens, topic_id, name}, when the question is about one.
    topic: dict[str, str] | None


# A topic narrowed by the view's filters reads at most this many of its units,
# as the Sessions and Trace lists narrow to a topic (their newest 10,000).
TOPIC_VIEW_IDS = 10_000
# An empty topic matches nothing rather than everything.
_NO_UNIT = "00000000-0000-0000-0000-000000000000"


def _topic_view(data, project) -> bool:
    """Whether a topic is read as a view: the question has filters besides
    its window, or asks about the traces of a topic of sessions (the Trace
    list narrowed to a topic). Otherwise Topics counts it alone."""
    if not all(_is_window_filter(item) for item in data.get("filters") or []):
        return True
    return data["unit"] == "traces" and counted_unit(project) == "sessions"


def _resolve_topic_view(
    request, data, project, *, window, pinned, topic_ids: bool
) -> ResolvedScope:
    """A topic narrowed by the view's filters: the view's rows among the
    topic's units in the window (up to TOPIC_VIEW_IDS of them, the newest
    when it holds more, which makes the count a lower bound; a longer window
    keeps every unit a shorter one does, so it never counts fewer). The
    traces of a topic of sessions are those of its sessions. The rows that
    match are handed over by id when a run starts, so a run reads exactly
    what was counted."""
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )

    unit = data["unit"]
    topic = data["topic"]
    counted = counted_unit(project)
    # The traces of a topic of sessions are read through their sessions. Any
    # other unit Topics doesn't count is refused, in Topics' own words.
    read_as = counted if unit == "traces" and counted == "sessions" else unit
    scope = resolve_topic_scope(
        request,
        project,
        read_as,
        lens=topic["lens"],
        topic_id=str(topic["topic_id"]),
        window=window,
        limit=TOPIC_VIEW_IDS,
        newest=True,
    )
    id_filter = {
        "column_id": "session_id" if read_as == "sessions" else "trace_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": list(scope.unit_ids) or [_NO_UNIT],
        },
    }
    filters = bind_request_my_annotations_principal(
        request, list(data.get("filters") or [])
    )
    project_id = str(data["project_id"])
    matched = users_service.count_view(project_id, unit, [*filters, id_filter])
    ids: list[str] = []
    if topic_ids and matched.count:
        picked = users_service.pick_view(
            project_id, unit, matched.filters, n=max_rows(), after=None
        )
        ids = [str(rid) for rid, _ in picked]
    truncated = scope.count > len(scope.unit_ids)
    return ResolvedScope(
        rows_service.Population(
            matched.count,
            bool(matched.lower_bound or truncated),
            window[0],
            window[1],
            pinned,
        ),
        ids,
        scope.ref(),
    )


def _resolve_scope(
    request, data, project, *, finish: bool = False, topic_ids: bool = True
) -> ResolvedScope:
    """The view's population: the handed-over ids, a topic's units in the
    view's window, or the grid's own count. Users handed over keep the view's
    window: their sessions are read in it. ``topic_ids`` False counts a
    topic's units without reading their ids."""
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )

    unit = data["unit"]
    topic = data.get("topic")
    if topic:
        window, since, until = rows_service._frozen_filters(
            list(data.get("filters") or []), rows_service.ROW_TYPE[unit]
        )
        if _topic_view(data, project):
            return _resolve_topic_view(
                request,
                data,
                project,
                window=(since, until),
                pinned=window,
                topic_ids=topic_ids,
            )
        scope = resolve_topic_scope(
            request,
            project,
            unit,
            lens=topic["lens"],
            topic_id=str(topic["topic_id"]),
            window=(since, until),
            limit=max_rows() if topic_ids else 0,
        )
        return ResolvedScope(
            rows_service.Population(scope.count, False, since, until, window),
            scope.unit_ids,
            scope.ref(),
        )
    ids = data.get("ids")
    if ids:
        ids = list(dict.fromkeys(str(i) for i in ids if i))
        pinned: list[dict]
        pinned, start, end = [], None, None
        if unit == "users":
            pinned, start, end = rows_service._frozen_filters(
                list(data.get("filters") or []), rows_service.ROW_TYPE[unit]
            )
        return ResolvedScope(
            rows_service.Population(len(ids), False, start, end, pinned), ids, None
        )
    filters = bind_request_my_annotations_principal(
        request, list(data.get("filters") or [])
    )
    population = users_service.count_view(
        str(data["project_id"]),
        unit,
        filters,
        search=data.get("search"),
        finish=finish,
    )
    return ResolvedScope(population, None, None)


def _topic_refusal(gm, refused: TopicScopeError):
    return gm.custom_error_response(refused.status, str(refused), code=refused.code)


def _window(population: rows_service.Population) -> dict:
    return {"from": _iso(population.date_from), "to": _iso(population.date_to)}


# ─── Estimate ────────────────────────────────────────────────────────────────
# A count and a price, open to Viewers: nothing is written or spent.
@workspace_read_only
class InstantEvalEstimateView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=InstantEvalEstimateRequestSerializer,
        responses={
            200: InstantEvalEstimateResponseSerializer,
            422: ApiErrorResponseSerializer,
            **ERRORS,
        },
    )
    def post(self, request):
        """How many rows a view holds, and what a sample or all of it costs."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        unit = data["unit"]
        try:
            # A topic is counted here; its ids are read when a run starts.
            population, ids, topic = _resolve_scope(
                request, data, project, topic_ids=False
            )
        except TopicScopeError as scope_error:
            return _topic_refusal(self._gm, scope_error)
        except rows_service.PopulationUnavailable as exc:
            return self._gm.custom_error_response(
                422, str(exc), code="population_unavailable"
            )
        except Exception:
            logger.exception("instant_eval_estimate_failed")
            return self._gm.custom_error_response(
                503, "The view can't be counted right now. Please retry."
            )
        # Rows handed over are read whole; a topic, like a view, is sampled.
        sampleable = not ids or topic is not None
        count, lower = population.count, population.lower_bound
        questions = data.get("questions") or 1
        size = data.get("sample_size")
        org = _org(request)
        chosen_rows = _rows_for(unit, count if size is None else min(size, count))
        # The chosen run, and the most the composer can ask (every row, every
        # question): a refusal of either reports the cap, so each choice and
        # any number of questions can be judged from it.
        jev_route = _inspect_project_jev_route(project, org)
        try:
            # Read once: every figure below is priced at it.
            rate = _credits_per_answer(org)
            chosen_credits = _credits(chosen_rows, questions, rate)
            refused = check_credits(org, chosen_credits)
            ceiling = check_credits(
                org, _credits(_rows_for(unit, count), MAX_QUESTIONS, rate)
            )
            if (
                refused is None
                and org is not None
                and jev_route["credential_mode"] == "managed"
            ):
                from tracer.ee_boundary import check_managed_jev_wallet

                managed_refused = check_managed_jev_wallet(org.id)
                if managed_refused is not None:
                    refused = managed_refused
        except CreditCheckUnavailable:
            return credit_check_unavailable(self._gm)
        left = _credits_left(refused, ceiling)
        blocked = _blocked(refused, ceiling)
        fits = None if blocked else _fits(left, unit, questions, count, rate)
        default = DEFAULT_SAMPLE if count > DEFAULT_SAMPLE and sampleable else None
        sizes = [s for s in SAMPLE_SIZES if s < count] if sampleable else []
        choices = [
            _choice(unit, count, s, questions, rate, left, blocked) for s in sizes
        ] + [_choice(unit, count, None, questions, rate, left, blocked)]
        chosen = _choice(unit, count, size, questions, rate, left, blocked)
        reported = refused or ceiling
        credit_check = {
            "allowed": refused is None,
            "error_code": reported.error_code if reported else None,
            "current_usage": getattr(reported, "current_usage", None),
            "limit": getattr(reported, "limit", None),
            "credits_left": left,
            "blocked": blocked,
            "message": (
                _credit_message(refused, chosen_credits, left, fits, unit)
                if refused
                else None
            ),
        }
        return self._gm.success_response(
            {
                "population": count,
                "population_is_lower_bound": lower,
                "rows_to_read": chosen["rows_to_read"],
                "questions": questions,
                "credits_estimate": chosen["credits_estimate"],
                "credits_per_answer": rate,
                "seconds_estimate": chosen["seconds_estimate"],
                "needs_confirm": chosen["needs_confirm"],
                "max_rows": max_rows(),
                "confirm_rows": confirm_rows(),
                "default_sample_size": default,
                "sessions_per_user": (
                    rows_service.SESSIONS_PER_USER if unit == "users" else None
                ),
                "choices": choices,
                "credit_check": credit_check,
                "credit_max_sample": fits,
                "window": _window(population),
                "sample_error": (
                    _sample_error(unit, size, count, lower) if sampleable else None
                ),
                "credential_mode": jev_route["credential_mode"],
                "payer": jev_route["payer"],
            }
        )


# ─── Start ───────────────────────────────────────────────────────────────────
# Two tabs, or two people, that start one step do so within this long.
_SAME_START = timedelta(minutes=10)


def _run_name(configs) -> str:
    """What a run is called: its first question, as far as a name holds it."""
    return f"{INSTANT_TASK_PREFIX} · {_question(configs[0])['question']}"[:255]


def _asked(configs) -> list[dict]:
    """The questions as they were saved: each in full, with its answers, their
    definitions, what it reads and its unit."""
    return [(config.config or {}).get("instant_eval") or {} for config in configs]


def _same_topic_runs(project, topic_id, configs) -> list:
    """The runs that started just now and ask the topic the same questions as
    ``configs``, newest first. A name holds only the start of a long question,
    so the questions themselves are compared; two people can each have saved
    the same one."""
    runs = (
        InstantEvalRun.objects.filter(
            project=project,
            cancelled_at__isnull=True,
            created_at__gt=timezone.now() - _SAME_START,
            eval_task__deleted=False,
            eval_task__name=_run_name(configs),
            eval_task__filters__instant_topic__topic_id=str(topic_id),
        )
        .exclude(eval_task__run_type=RunType.CONTINUOUS)
        .exclude(eval_task__status=EvalTaskStatus.FAILED)
        .select_related("eval_task")
        .prefetch_related(
            Prefetch(
                "eval_task__evals", queryset=CustomEvalConfig.objects.using("default")
            )
        )
        .order_by("-created_at")
    )
    asked = _asked(configs)
    return [
        run
        for run in runs
        if _asked(asked_order(run.eval_task, list(run.eval_task.evals.all()))) == asked
    ]


def _started(run, *, population, credits, reused=False) -> dict:
    """A started run, as Start answers it."""
    return {
        "task_id": str(run.eval_task_id),
        "reused": reused,
        "config_ids": (run.eval_task.filters or {}).get("instant_config_ids") or [],
        "unit": run.unit,
        "population": population,
        "rows_requested": run.rows_requested,
        "is_sample": run.rows_requested < population,
        "credits_estimate": credits,
        "date_preset": run.date_preset,
        "label": run.label,
    }


class InstantEvalStartView(
    RefusesSupportWritesMixin, InstantEvalLicenseRequired, APIView
):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=InstantEvalStartRequestSerializer,
        responses={200: InstantEvalStartResponseSerializer, **LIMIT_ERRORS},
    )
    def post(self, request):
        """Start a run: the server resolves the view's rows (or reads the rows
        handed over), enforces the size and concurrency limits, and starts the
        eval task. The rows are picked by the task's first step."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        org = _org(request)
        unit = data["unit"]
        wanted = [str(c) for c in data["config_ids"]]
        # Primary: the Ask page saves a new question and starts the run
        # straight away, before a replica has the question.
        configs = {
            str(c.id): c
            for c in CustomEvalConfig.objects.using("default")
            .filter(
                public_eval_config_scope(request),
                id__in=wanted,
                project=project,
                deleted=False,
            )
            .select_related("eval_template")
        }
        if len(configs) != len(set(wanted)) or not all(
            (c.config or {}).get("instant_eval") for c in configs.values()
        ):
            return self._gm.bad_request("Those questions aren't saved in this project.")
        if missing := _jev_key_missing(self._gm, project, configs.values()):
            return missing
        ordered = [configs[c] for c in dict.fromkeys(wanted)]
        reuses = data["reuse_existing"] and data.get("topic")
        active = _active_runs(org)
        if len(active) >= max_active() and not (
            reuses and _same_topic_runs(project, data["topic"]["topic_id"], ordered)
        ):
            return _busy_response(self._gm, active)
        try:
            # Every user the view lists is counted before a run starts.
            population, ids, topic = _resolve_scope(request, data, project, finish=True)
        except TopicScopeError as scope_error:
            return _topic_refusal(self._gm, scope_error)
        except users_service.UsersCountIncomplete as exc:
            # What was counted is kept: starting again carries on from there.
            return self._gm.custom_error_response(
                503, str(exc), code="users_still_counting"
            )
        except rows_service.PopulationUnavailable as exc:
            return self._gm.custom_error_response(
                422, str(exc), code="population_unavailable"
            )
        except Exception:
            logger.exception("instant_eval_start_count_failed")
            return self._gm.custom_error_response(
                503, "The view can't be read right now. Please retry."
            )
        count, lower = population.count, population.lower_bound
        # Rows handed over are read whole. A topic's units are read like a
        # view's: a hash-ordered sample of them, or every one.
        sampleable = not ids or topic is not None
        size = data.get("sample_size") if sampleable else None
        requested = count if size is None else min(size, count)
        questions = len(wanted)
        rows = _rows_for(unit, requested)
        if requested <= 0:
            return self._gm.bad_request(
                f"There are no {unit} in this view to ask about."
            )
        if refused := _sample_error(unit, size, count):
            return self._gm.custom_error_response(
                400, refused["message"], code=SAMPLE_TOO_LARGE.lower()
            )
        if not row_count_allowed(rows):
            return self._gm.custom_error_response(
                400,
                f"A run reads at most {max_rows():,} rows and this one would read {rows:,}. "
                "Read a sample, or narrow the view.",
                code="instant_eval_too_large",
            )
        try:
            rate = _credits_per_answer(org)
            credits = _credits(rows, questions, rate)
            refused = _check_jev_credits(org, credits, project, ordered)
        except CreditCheckUnavailable:
            return credit_check_unavailable(self._gm)
        if refused is not None:
            return _credit_refusal(
                self._gm, refused, credits, unit, questions, count, rate
            )
        confirmed = data.get("confirmed_rows")
        if row_count_needs_confirm(rows) and (
            not data.get("confirm") or (confirmed is not None and rows > confirmed)
        ):
            return _confirm_response(self._gm, f"Reading {rows:,} rows", rows, credits)
        filters = {
            "project_id": str(project.id),
            rows_service.RUN_MARKER: True,
            # The questions in the order they were asked.
            "instant_config_ids": [str(c.id) for c in ordered],
        }
        if ids or topic is not None:
            filters["instant_ids"] = ids or []
        label = (data.get("label") or "").strip()
        if topic is not None:
            # The run reads the topic as it stands now; it is named for it.
            filters["instant_topic"] = topic
            label = topic["name"]
        if origin := clean_origin(data.get("origin")):
            # Where it came from: its way back, its split and what it checks.
            filters["instant_origin"] = origin
        with transaction.atomic():
            # Two starts at once both passed the check above. The organization's
            # row lock serializes them, and the count is taken again under it.
            from accounts.models.organization import Organization

            Organization.objects.select_for_update(no_key=True).filter(
                id=org.id
            ).first()
            if reuses and topic is not None:
                for run in _same_topic_runs(project, topic["topic_id"], ordered):
                    if (run.date_from, run.date_to, run.rows_requested) == (
                        population.date_from,
                        population.date_to,
                        requested,
                    ):
                        return self._gm.success_response(
                            _started(
                                run, population=count, credits=credits, reused=True
                            )
                        )
            active = _active_runs(org)
            if len(active) >= max_active():
                return _busy_response(self._gm, active)
            task = EvalTask.objects.create(
                project=project,
                name=_run_name(ordered),
                filters=filters,
                sampling_rate=100,
                spans_limit=rows,
                run_type=RunType.HISTORICAL,
                row_type=rows_service.ROW_TYPE[unit],
                status=EvalTaskStatus.PENDING,
                last_run=timezone.now(),
            )
            task.evals.set(ordered)
            run = InstantEvalRun.objects.create(
                eval_task=task,
                project=project,
                organization=org,
                created_by=request.user if request.user.is_authenticated else None,
                unit=unit,
                row_type=rows_service.ROW_TYPE[unit],
                filters=population.filters,
                date_from=population.date_from,
                date_to=population.date_to,
                date_preset=data.get("date_preset"),
                label=label[:300] or None,
                search=(data.get("search") or "").strip(),
                population=count,
                population_is_lower_bound=lower,
                sample_size=size,
                rows_requested=requested,
                questions=questions,
                credits_estimate=credits or 0,
                # Its answers are recorded as they land.
                answers_synced=True,
            )
            _start_workflow_on_commit(task, replace=False)
        return self._gm.success_response(
            _started(run, population=count, credits=credits)
        )


# ─── Reading a run ───────────────────────────────────────────────────────────
def _load(request, params, gm):
    project = _project(request, params["project_id"])
    if project is None:
        return None, gm.not_found("Project not found")
    task = with_primary_evals(
        EvalTask.objects.filter(
            id=params["eval_task_id"], project=project, deleted=False
        )
    ).first()
    if task is None or not _is_instant_task(task):
        # Only an Instant eval run is read (and given a run record) here: a
        # read of any other eval task would write rows and a run for it, and
        # a continuous one would then count against the org's runs forever.
        return None, gm.not_found("Eval task not found")
    return task, None


# The read options a first read repeats in its write: ``versions`` only where
# Ask's split by version is on, else none.
class _FirstReadOptions(TypedDict, total=False):
    versions: bool


def _first_read_rows(task, unit: str):
    """Fetch legacy facets before taking the project's deletion lock: the
    ranked rows, their facets and the read options the write must repeat."""
    if InstantEvalRow.objects.using("default").filter(task_id=task.id).exists():
        return None
    row_type = rows_service.ROW_TYPE.get(unit, "traces")
    ids = _task_ids(task, unit)
    if not ids:
        key = {"traces": "trace_id", "spans": "observation_span_id"}.get(
            row_type, "trace_session_id"
        )
        # Primary: the run is prepared once from these rows, so rows a
        # replica has not applied yet would be left out of it for good.
        ids = [
            str(v)
            for v in EvalLogger.objects.using("default")
            .filter(eval_task_id=str(task.id), deleted=False)
            .exclude(**{f"{key}__isnull": True})
            .order_by()
            .values_list(key, flat=True)
            .distinct()[:MAX_ANSWER_ROWS]
        ]
    if not ids:
        return None
    # One decision for both the read and the write, as a run's own read makes.
    read: _FirstReadOptions = (
        {"versions": True}
        if version_split.enabled_for_id(task.project.organization_id)
        else {}
    )
    facets = rows_service.read_facets(str(task.project_id), row_type, ids, **read)
    return [(rid, i) for i, rid in enumerate(ids)], facets, read


# A rate the caller hasn't read: read only if it's needed.
_UNREAD = object()


def _prepared_run(task, params, rate=_UNREAD) -> InstantEvalRun | None:
    """Prepare a legacy task on its first read, unless it has been deleted."""
    run: InstantEvalRun | None = _run_of(task)
    if run is not None:
        return run
    if rate is _UNREAD:
        # The project's organization, by id: only its plan is looked up.
        org = task.project.organization_id
        rate = shown_credits_per_answer(org)
    unit = _unit_of(task, None, params)
    rows = _first_read_rows(task, unit)
    with force_primary(), transaction.atomic():
        project = (
            Project._base_manager.select_for_update(no_key=True, of=("self",))
            .filter(pk=task.project_id, deleted=False)
            .first()
        )
        if project is None:
            return None
        # A concurrent first read may have finished while we fetched facets.
        # Lock run before task, as Cancel and retention do.
        run = (
            InstantEvalRun.objects.select_for_update()
            .filter(eval_task_id=task.pk)
            .first()
        )
        live = EvalTask._base_manager.filter(pk=task.pk, project=project, deleted=False)
        if not live.select_for_update(no_key=True).exists():
            return None
        if run is not None:
            return run
        if rows is not None:
            ranked, facets, read = rows
            rows_service.write_rows(task.id, unit, ranked, facets, **read)
            # Retention can retire the task if its source changed or expired.
            if not live.exists():
                return None
        stored = InstantEvalRow.objects.filter(task_id=task.id).count()
        questions = task.evals.count() or 1
        run = InstantEvalRun.objects.create(
            eval_task=task,
            project=project,
            organization_id=project.organization_id,
            unit=unit,
            row_type=rows_service.ROW_TYPE.get(unit, "traces"),
            population=stored,
            rows_requested=stored,
            questions=questions,
            credits_estimate=_credits(stored, questions, rate) or 0,
        )
    # After commit: syncing every answer and analyzing can take long on a big
    # run, and must not hold the project or task row locks that deletion and
    # the control actions wait on.
    _ensure_answers(run)
    return run


def _ensure_answers(run) -> None:
    from tracer.services.instant_eval_answers import ensure_synced

    ensure_synced(run, check=False)


def _unanswered_rows(run) -> int:
    """Rows of a run still missing an answer to one of its questions."""
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM tracer_instant_eval_row r LEFT JOIN ("
            "SELECT row_id, count(*) AS c FROM tracer_instant_eval_answer "
            "WHERE task_id = %(task)s GROUP BY row_id) a ON a.row_id = r.id "
            "WHERE r.task_id = %(task)s AND COALESCE(a.c, 0) < %(k)s",
            {"task": str(run.eval_task_id), "k": max(1, run.questions)},
        )
        return int(cur.fetchone()[0])


def _rows_left(task, run) -> int:
    """The rows restarting a stopped run reads: those still missing an
    answer. Its first step picks the rows, so a run that stopped before
    storing any (it failed, was paused or lost its workflow first) reads
    every row it asked for, counted at the most that can be (a user's five
    sessions each) rather than read from ClickHouse here. A finished run may
    legitimately hold fewer rows, so its requested size is not treated as
    unfinished work."""
    if (
        task.status != EvalTaskStatus.COMPLETED
        and not InstantEvalRow.objects.filter(task_id=task.id).exists()
    ):
        return _rows_for(run.unit, run.rows_requested)
    return _unanswered_rows(run)


# The splits of one run kept at a time (per answers version); more are
# counted but not kept.
SPLITS_KEPT_MAX = 32
# How long one split count may hold its run's count slot.
SPLIT_COUNT_LOCK_S = 30
# New split counts of one run a minute, of every kind together.
SPLIT_COUNTS_PER_MINUTE = 12


def _split_key(task, run, view, split, versions: bool) -> str:
    at = split.at.isoformat() if split.at else ""
    raw = (
        f"{task.id}:{run.answers_version}:{run_stamp(run)}:{view.unit}:"
        f"{','.join(view.config_ids)}:{view.tz.key}:{split.by}:"
        f"{split.value or ''}:{at}:{int(versions)}"
    )
    return "ie-split:v3:" + hashlib.sha1(raw.encode()).hexdigest()


def _split_index(task, run) -> str:
    """Where the keys of a run's kept splits are listed."""
    return f"ie-split-keys:{task.id}:{run.answers_version}:{run_stamp(run)}"


def _kept_split(run, key: str, *, fresh: bool) -> dict | None:
    """The summary and split counted together and kept under ``key`` (with
    ``fresh``, only while a live run's count is still fresh)."""
    entry = cache.get(key)
    if not isinstance(entry, dict) or "payload" not in entry:
        return None
    status = entry["payload"]["status"]
    if fresh and not summary_finished(status):
        age = time.time() - entry["at"]
        limit = (
            STALL_CHECK_TTL
            if status == STALLED
            else _live_summary_age(run.rows_requested)
        )
        if age >= limit:
            return None
    return {**entry["payload"], "split": entry["split"]}


def _keep_split(task, run, key: str, entry: dict) -> None:
    """Keep a split with the summary it was counted with, up to
    ``SPLITS_KEPT_MAX`` of them per run; a split no longer kept frees its
    place. Called while holding the run's count slot."""
    index = _split_index(task, run)
    keys = cache.get(index) or []
    if key not in keys:
        if len(keys) >= SPLITS_KEPT_MAX:
            keys = [k for k in keys if cache.has_key(k)]
        if len(keys) >= SPLITS_KEPT_MAX:
            return
        keys = [*keys, key]
        cache.set(index, keys, FINISHED_SUMMARY_TTL)
    finished = summary_finished(entry["payload"]["status"])
    cache.set(key, entry, FINISHED_SUMMARY_TTL if finished else 60)


def _split_count_allowed(task) -> bool:
    """Whether the run may count one more new split this minute."""
    budget = f"ie-split-budget:{task.id}"
    cache.add(budget, 0, 60)
    try:
        return cache.incr(budget) <= SPLIT_COUNTS_PER_MINUTE
    except ValueError:
        # The minute ended in between.
        return True


def _split_payload(task, run, view, questions, price, split):
    """The summary with the run's answers split by ``split``, both from one
    count, or None when the split can't be counted now and none is kept to
    show: one split of a run is counted at a time, and at most
    ``SPLIT_COUNTS_PER_MINUTE`` a minute. Only a prompt version split asks
    whether the split by version is on."""
    versions = split.by == "prompt_version" and version_split.enabled_for_id(
        run.organization_id, run.created_by_id or None
    )
    key = _split_key(task, run, view, split, versions)
    kept = _kept_split(run, key, fresh=True)
    if kept is not None:
        return kept
    lock = f"ie-split-lock:{task.id}"
    token = uuid.uuid4().hex
    if not cache.add(lock, token, SPLIT_COUNT_LOCK_S):
        return _kept_split(run, key, fresh=False)
    try:
        if not _split_count_allowed(task):
            return _kept_split(run, key, fresh=False)
        payload, found, at = compute_split(
            task, run, view, questions, price, split, versions=versions
        )
        # Kept under the answers version it was counted at: copying the
        # answers over first moves it on.
        key = _split_key(task, run, view, split, versions)
        _keep_split(task, run, key, {"payload": payload, "split": found, "at": at})
    finally:
        # Only this count's own slot: past its time it may be another's.
        if cache.get(lock) == token:
            cache.delete(lock)
    return {**payload, "split": found}


def _can_read_workspace(user, project) -> bool:
    """Whether ``user`` may read the project's workspace (else its
    organization's default one); with neither, only a user who reads every
    workspace of the organization may."""
    from accounts.models.workspace import Workspace

    workspace = project.workspace
    if workspace is None:
        workspace = Workspace.objects.filter(
            organization_id=project.organization_id, is_default=True, is_active=True
        ).first()
    # Both checks return a bool (``accounts.models.user``); the locals say so.
    if workspace is None:
        global_access: bool = user.has_global_workspace_access(project.organization)
        return global_access
    can_access: bool = user.can_access_workspace(workspace)
    return can_access


# Hundreds of KB of counts every 2 s compress about tenfold.
@method_decorator(gzip_page, name="dispatch")
class InstantEvalSummaryView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=InstantEvalSummaryQuerySerializer,
        responses={200: InstantEvalSummaryResponseSerializer, **ERRORS},
    )
    def get(self, request):
        """Everything the Ask page's charts draw for one run, as counts:
        progress, answer totals, a timeline in the viewer's time zone, and the
        counts per day, hour, user, model, turns and error. With ``split``,
        also the answers of the run's rows of a model, a prompt version or a
        window against the rest."""
        params = request.validated_query_data
        task, error = _load(request, params, self._gm)
        if error:
            return error
        # The run is read only by someone who may read its project's
        # workspace, before anything is prepared or read from the cache.
        if not _can_read_workspace(request.user, task.project):
            return self._gm.not_found("Project not found")
        # Read once per poll: the run's credits and what it has used so far.
        price = shown_credits_per_answer(_org(request))
        try:
            run = _prepared_run(task, params, price)
            if run is None:
                return self._gm.not_found("Eval task not found")
            view, questions = _view(task, run, params)
        except summary_service.BadFilter as exc:
            return self._gm.bad_request(str(exc))
        except Exception:
            logger.exception(
                "instant_eval_summary_prepare_failed", task_id=str(task.id)
            )
            return self._gm.custom_error_response(
                503, "The run's answers can't be read right now. Please retry."
            )
        if run.last_tz != view.tz.key:
            InstantEvalRun.objects.filter(id=run.id).update(last_tz=view.tz.key)
        status = _status(task, run)
        live = view.live
        split = params.get("split")
        if split is not None:
            return self._split(request, task, run, view, questions, price, split)
        # A finished run's summary never changes. A live run is counted again
        # at most every few seconds, shared by everyone watching it, so
        # polling costs one count per window, not one per poll.
        max_age = _live_summary_age(run.rows_requested) if live else None
        stale = None
        for kept in (status, STALLED):
            cached = cache.get(_summary_key(task, run, kept, view))
            if cached is None:
                continue
            age = time.time() - cached["at"]
            if kept == STALLED:
                fresh = age < STALL_CHECK_TTL
            else:
                fresh = not live or age < max_age
            if fresh:
                return self._etagged(request, cached["payload"])
            stale = stale or cached
        # One request counts at a time (per run, time zone and questions);
        # the others show the last count rather than count it again.
        lock = "ie-summary-lock:" + _summary_key(task, run, status, view)
        counting = cache.add(lock, 1, 30)
        if not counting and stale is not None:
            return self._etagged(request, stale["payload"])
        try:
            payload = compute_summary(task, run, view, questions, price)
        except summary_service.BadFilter as exc:
            return self._gm.bad_request(str(exc))
        except Exception:
            logger.exception("instant_eval_summary_failed", task_id=str(task.id))
            return self._gm.custom_error_response(
                503, "The run's answers can't be read right now. Please retry."
            )
        finally:
            if counting:
                cache.delete(lock)
        return self._etagged(request, payload)

    def _split(self, request, task, run, view, questions, price, split):
        """The summary and its answers split in two, counted together."""
        try:
            payload = _split_payload(task, run, view, questions, price, split)
        except summary_service.BadFilter as exc:
            return self._gm.bad_request(str(exc))
        except Exception:
            logger.exception("instant_eval_split_failed", task_id=str(task.id))
            payload = None
        if payload is None:
            return self._gm.custom_error_response(
                503, "The run's answers can't be read right now. Please retry."
            )
        return self._etagged(request, payload)

    def _etagged(self, request, payload):
        body = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        etag = '"' + hashlib.sha1(body.encode()).hexdigest() + '"'
        if request.headers.get("If-None-Match") == etag:
            response = Response(status=304)
        else:
            response = self._gm.success_response(payload)
        response["ETag"] = etag
        response["Cache-Control"] = "private, no-cache"
        return response


def _row_filter(params) -> summary_service.RowFilter:
    answers: list[tuple[str | None, str]] = []
    if params.get("answer"):
        answers.append(
            (
                str(params["config_id"]) if params.get("config_id") else None,
                params["answer"],
            )
        )
    if params.get("answers"):
        try:
            extra = json.loads(params["answers"])
        except ValueError:
            raise summary_service.BadFilter("Unreadable answers filter") from None
        if not isinstance(extra, list):
            raise summary_service.BadFilter("Unreadable answers filter")
        for item in extra[:10]:
            if isinstance(item, dict) and item.get("answer"):
                answers.append(
                    (str(item.get("config_id") or "") or None, str(item["answer"]))
                )
    groups = [str(g) for g in params.get("group") or [] if g]
    return summary_service.RowFilter(
        answers=answers,
        unsure=bool(params.get("unsure")),
        unsure_config=str(params["config_id"]) if params.get("config_id") else None,
        time_from=summary_service.parse_time(params.get("time_from")),
        time_to=summary_service.parse_time(params.get("time_to")),
        groups=groups,
        user=params.get("user") or None,
        model=params.get("model"),
        error=params.get("error"),
        q=(params.get("q") or "").strip() or None,
    )


class _InstantEvalSelectionView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def handle_exception(self, exc):
        if isinstance(exc, TooManyFieldsSent):
            return self._gm.bad_request(
                "Too many selection parameters. Send this query using POST "
                "with a JSON body instead."
            )
        return super().handle_exception(exc)


@method_decorator(gzip_page, name="dispatch")
class InstantEvalRowsView(_InstantEvalSelectionView):
    @validated_request(
        read_post=True,
        query_serializer=InstantEvalRowsQuerySerializer,
        responses={200: InstantEvalRowsResponseSerializer, **ERRORS},
    )
    def get(self, request):
        """One page of a run's rows with their answers, filtered by what the
        charts select: an answer, a time range, a group, unsure answers or text."""
        params = request.validated_query_data
        task, error = _load(request, params, self._gm)
        if error:
            return error
        try:
            run = _prepared_run(task, params)
            if run is None:
                return self._gm.not_found("Eval task not found")
            _ensure_answers(run)
            view, _ = _view(task, run, params)
            limit = MAX_COMPACT_PAGE if params.get("compact") else MAX_PAGE_SIZE
            page = summary_service.rows_page(
                view,
                _row_filter(params),
                cursor=params.get("cursor") or None,
                page_size=min(params["page_size"], limit),
                compact=bool(params.get("compact")),
                sort=params["sort"],
                sort_config=(
                    str(params["config_id"]) if params.get("config_id") else None
                ),
            )
        except summary_service.BadFilter as exc:
            return self._gm.bad_request(str(exc))
        except Exception:
            logger.exception("instant_eval_rows_failed", task_id=str(task.id))
            return self._gm.custom_error_response(
                503, "The run's rows can't be read right now. Please retry."
            )
        return self._gm.success_response(page)

    # Large chart selections carry the same query in JSON, without a URL limit.
    post = get


class InstantEvalExportView(_InstantEvalSelectionView):
    # Streams traced inputs and outputs, which can be simulation transcripts.
    permission_classes = [IsAuthenticated, RefusesMcpKey]

    @validated_request(
        read_post=True,
        query_serializer=InstantEvalExportQuerySerializer,
        responses={
            200: openapi.Response(
                description="Every selected row with its answers, as CSV.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            **ERRORS,
        },
    )
    def get(self, request):
        """Every row the filter selects, with each question's answer,
        confidence and explanation, streamed as CSV. A user question writes
        a line per user (their rolled-up answers and the sessions behind
        them), or with ``sessions`` a line per session of those users."""
        params = request.validated_query_data
        task, error = _load(request, params, self._gm)
        if error:
            return error
        try:
            run = _prepared_run(task, params)
            if run is None:
                return self._gm.not_found("Eval task not found")
            _ensure_answers(run)
            view, questions = _view(task, run, params)
            row_filter = _row_filter(params)
        except summary_service.BadFilter as exc:
            return self._gm.bad_request(str(exc))
        sessions = bool(params.get("sessions")) and view.by_user
        lines = summary_service.marked_export(
            summary_service.iter_export(
                view,
                row_filter,
                questions,
                sessions=sessions,
                sort=params["sort"],
                sort_config=(
                    str(params["config_id"]) if params.get("config_id") else None
                ),
            )
        )
        response = IncrementalStreamingHttpResponse(
            # Once the requester leaves the organization the export stops, on
            # the line that says it is incomplete.
            stream_while_member(
                lines, request, _org(request), ended=summary_service.EXPORT_INCOMPLETE
            ),
            content_type="text/csv",
        )
        part = "-sessions" if sessions else "-users" if view.by_user else ""
        response["Content-Type"] = "text/csv; charset=utf-8"
        response["Content-Disposition"] = (
            f'attachment; filename="instant-eval-{task.id}{part}.csv"'
        )
        return response

    post = get


# ─── Control ─────────────────────────────────────────────────────────────────
class InstantEvalControlView(InstantEvalLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=InstantEvalControlRequestSerializer,
        responses={200: InstantEvalControlResponseSerializer, **LIMIT_ERRORS},
    )
    def post(self, request):
        """Pause, resume or cancel a run, retry the rows Jev failed on, or
        read more of a sample. Resuming, retrying and reading more count
        against the organization's runs in flight."""
        data = request.validated_data
        # A session support started for the user may only pause: that stops the
        # spending and can be resumed. The rest spend credits or end the run.
        if data["action"] != "pause":
            refuse_support_session(request)
        task, error = _load(request, data, self._gm)
        if error:
            return error
        run = _run_of(task)
        action = data["action"]
        handler = getattr(self, f"_{action}")
        try:
            return handler(request, task, run, data)
        except CreditCheckUnavailable:
            return credit_check_unavailable(self._gm)

    def _ok(self, task, message, **extra):
        task.refresh_from_db(fields=["status"])
        run = _run_of(task)
        return self._gm.success_response(
            {"status": _status(task, run), "message": message, **extra}
        )

    def _restarted(self, task, message, **extra):
        """The run started again, or (its workflow couldn't start, and the
        task was marked failed) a 503 that says so: never a success that
        reports the run failed."""
        task.refresh_from_db(fields=["status"])
        if task.status == EvalTaskStatus.FAILED:
            return self._gm.custom_error_response(
                503,
                "The run couldn't be started again right now. Resume it to carry on.",
                code="instant_eval_restart_failed",
            )
        return self._ok(task, message, **extra)

    def _cancelled(self):
        return self._gm.custom_error_response(
            409,
            {
                "message": "This run was cancelled. Use Run again to ask these "
                "questions again.",
                "error_code": "INSTANT_EVAL_CANCELLED",
            },
            code="instant_eval_cancelled",
        )

    def _busy(self, request, task):
        others = [r for r in _active_runs(_org(request)) if r.eval_task_id != task.id]
        return _busy_response(self._gm, others) if len(others) >= max_active() else None

    def _busy_locked(self, request, task):
        """``_busy`` counted again in the transaction that restarts the run,
        under the organization's row lock: two restarts (or a restart and a
        start) at once both passed the first count, and the lock serializes
        them as it does starts."""
        from accounts.models.organization import Organization

        # A legacy first read may hold the task lock while inserting a run
        # that references this organization. Don't block its FK check.
        Organization.objects.select_for_update(no_key=True).filter(
            id=_org(request).id
        ).first()
        return self._busy(request, task)

    def _pause(self, request, task, run, data):
        from tfc.temporal.eval_tasks.client import signal_pause_eval_task_workflow

        if task.status not in ACTIVE:
            return self._gm.bad_request(
                f"The run is {task.status}; only a running run can be paused."
            )
        EvalTask.objects.filter(id=task.id).update(
            status=EvalTaskStatus.PAUSED, failure_reason=None
        )
        if run is not None:
            InstantEvalRun.objects.filter(id=run.id).update(
                answers_version=F("answers_version") + 1
            )
        try:
            signal_pause_eval_task_workflow(task.id)
        except Exception:
            # The paused status is what the workflow checks at every batch.
            logger.warning("instant_eval_pause_signal_failed", task_id=str(task.id))
        return self._ok(task, "Paused. Answers already being read will still land.")

    def _restart(self, task):
        EvalTask.objects.filter(id=task.id).update(
            status=EvalTaskStatus.PENDING, failure_reason=None
        )
        task.status = EvalTaskStatus.PENDING
        task.failure_reason = None
        _start_workflow_on_commit(task, replace=True)

    def _resume(self, request, task, run, data):
        if run is not None and run.cancelled_at:
            return self._cancelled()
        resumable = task.status in RESUMABLE_TASK_STATUSES
        if not resumable and run is not None:
            # A run that stopped before finishing: its workflow is gone while
            # the task says running, or it finished with rows unanswered.
            if task.status in ACTIVE:
                cache.delete(f"ie-wf-gone:{task.id}")
                resumable = _workflow_gone(task)
            elif task.status == EvalTaskStatus.COMPLETED:
                resumable = _unanswered_rows(run) > 0
        if not resumable:
            return self._gm.bad_request(
                f"The run is {task.status}; only a paused or stopped run can be resumed."
            )
        if busy := self._busy(request, task):
            return busy
        # Checked again: the key may have gone since the run started.
        questions_list = list(_questions(task))
        if missing := _jev_key_missing(self._gm, task.project, questions_list):
            return missing
        if run is not None:
            rate = _credits_per_answer(_org(request))
            left = _rows_left(task, run)
            credits = _credits(left, run.questions, rate)
            if refused := _check_jev_credits(
                _org(request), credits, task.project, questions_list
            ):
                return _credit_refusal(
                    self._gm, refused, credits, run.unit, run.questions, left, rate
                )
        with transaction.atomic():
            if busy := self._busy_locked(request, task):
                return busy
            if run is not None:
                InstantEvalRun.objects.filter(id=run.id).update(
                    answers_version=F("answers_version") + 1
                )
            # The fresh run reads only the rows still without an answer.
            self._restart(task)
        cache.delete(f"ie-wf-gone:{task.id}")
        return self._restarted(task, "Resumed.")

    def _cancel(self, request, task, run, data):
        from tfc.temporal.eval_tasks.client import signal_pause_eval_task_workflow

        if run is None:
            return self._gm.bad_request(
                "Only a run started from the Ask page can be cancelled."
            )
        if run.cancelled_at:
            return self._ok(task, "Already cancelled.")
        if task.status == EvalTaskStatus.COMPLETED:
            return self._gm.bad_request("The run has finished.")
        with transaction.atomic():
            InstantEvalRun.objects.filter(id=run.id).update(
                cancelled_at=timezone.now(), answers_version=F("answers_version") + 1
            )
            EvalTask.objects.filter(id=task.id).update(
                status=EvalTaskStatus.PAUSED, failure_reason=None
            )
        try:
            signal_pause_eval_task_workflow(task.id)
        except Exception:
            logger.warning("instant_eval_cancel_signal_failed", task_id=str(task.id))
        return self._ok(
            task, "Cancelled. Rows not read yet won't be read; the answers so far stay."
        )

    def _retry_failed(self, request, task, run, data):
        with force_primary():
            while True:
                response = self._try_retry_failed(request, task, run)
                if response is not None:
                    return response
                # A run appeared. Repeat preflight (credits and rows left)
                # after releasing the task lock, never lock task -> run.
                task.refresh_from_db(using="default")
                run = _run_of(task)

    def _try_retry_failed(self, request, task, run):
        if run is not None and run.cancelled_at:
            return self._cancelled()
        # Primary for every use: the check, the credits, the ids whose answers
        # are dropped and the update must all see the same failures (the
        # update always runs on the primary).
        failed = EvalLogger.objects.using("default").filter(
            eval_task_id=str(task.id),
            deleted=False,
            status__in=[EvalEntryStatus.ERRORED, EvalEntryStatus.SKIPPED],
        )
        if not failed.exists():
            return self._gm.bad_request("No rows failed.")
        # A stalled run (it says running, but no workflow drains it) is
        # restarted, or nothing would answer the requeued rows.
        running = task.status in ACTIVE and not _workflow_gone(task)
        if not running and (stopped := self._stopped_with_rows_left(task, run)):
            return stopped
        if not running and (busy := self._busy(request, task)):
            return busy
        # Checked again: the key may have gone since the run started.
        questions_list = list(_questions(task))
        if missing := _jev_key_missing(self._gm, task.project, questions_list):
            return missing
        if run is not None:
            # Each failed entry is one answer to read again.
            rate = _credits_per_answer(_org(request))
            credits = _credits(failed.count(), 1, rate)
            if refused := _check_jev_credits(
                _org(request), credits, task.project, questions_list
            ):
                return _credit_refusal(self._gm, refused, credits, run.unit, 1, 0, rate)
        from tracer.services.instant_eval_answers import forget_answers

        with transaction.atomic():
            if not running and (busy := self._busy_locked(request, task)):
                return busy
            runs = InstantEvalRun.objects.filter(eval_task_id=task.pk)
            if run is not None:
                run = runs.select_for_update().first()
                if run is None:
                    return self._gm.not_found("Run not found")
                if run.cancelled_at:
                    return self._cancelled()
            live = EvalTask._base_manager.filter(pk=task.pk, deleted=False)
            if not live.select_for_update(no_key=True).exists():
                return self._gm.not_found("Eval task not found")
            if run is None:
                # First-read creation also locks the task. If it won, don't
                # touch entries on the strength of the preflight miss.
                appeared = runs.first()
                if appeared is not None:
                    if appeared.cancelled_at:
                        return self._cancelled()
                    # Release the task lock even if this block is a savepoint.
                    transaction.set_rollback(True)
                    return None
            ids = list(failed.values_list("id", flat=True))
            retried = failed.update(
                status=EvalEntryStatus.PENDING,
                error=False,
                error_message=None,
                skipped_reason=None,
                attempts=0,
            )
            if not retried:
                return self._gm.bad_request("No rows failed.")
            # Their rows wait for an answer again.
            forget_answers(task.id, ids)
            if run is not None:
                InstantEvalRun.objects.filter(id=run.id).update(
                    answers_version=F("answers_version") + 1
                )
            # A run still draining claims the requeued rows itself.
            if not running:
                self._restart(task)
        return self._restarted(task, f"Retrying {retried:,} answers.", retried=retried)

    def _stopped_with_rows_left(self, task, run):
        """A 409 for a run that stopped with rows still to read (every row,
        if it stopped before picking them): paused, or stalled (its task
        ended, or its workflow is gone). Restarting it for a retry or "read
        more" would read all of them, past what that action checked and
        confirmed. Resuming is the way on: it checks them all."""
        if run is None or not _rows_left(task, run):
            return None
        message = (
            "This run is paused. Resume it to read the rest first."
            if task.status == EvalTaskStatus.PAUSED
            else "This run stopped before reading every row. Resume it to read "
            "the rest first."
        )
        return self._gm.custom_error_response(
            409,
            # The code the Ask page reads as "resume first", stalled or paused.
            {"message": message, "error_code": "INSTANT_EVAL_PAUSED"},
            code="instant_eval_paused",
        )

    def _read_more(self, request, task, run, data):
        # Refused before any work: a run still answering (or one paused with
        # answers still landing) reads more once it is done.
        if run is not None and run.cancelled_at:
            return self._cancelled()
        if task.status in ACTIVE or _in_flight(task):
            return self._gm.custom_error_response(
                409,
                {
                    "message": "This run is still answering; read more once it finishes.",
                    "error_code": "INSTANT_EVAL_STILL_ANSWERING",
                },
                code="instant_eval_still_answering",
            )
        if run is None or run.rows_requested >= run.population:
            return self._gm.bad_request("This run already reads every row of its view.")
        if stopped := self._stopped_with_rows_left(task, run):
            return stopped
        if busy := self._busy(request, task):
            return busy
        questions_list = list(_questions(task))
        if missing := _jev_key_missing(self._gm, task.project, questions_list):
            return missing
        more = data.get("more")
        target = (
            run.population
            if more is None
            else min(run.population, run.rows_requested + more)
        )
        added = target - run.rows_requested
        rows = _rows_for(run.unit, target)
        if rows > max_rows():
            return self._gm.custom_error_response(
                400,
                f"A run reads at most {max_rows():,} rows; this would read {rows:,}.",
                code="instant_eval_too_large",
            )
        rate = _credits_per_answer(_org(request))
        credits = _credits(_rows_for(run.unit, added), run.questions, rate)
        if refused := _check_jev_credits(
            _org(request), credits, task.project, questions_list
        ):
            return _credit_refusal(
                self._gm, refused, credits, run.unit, run.questions, added, rate
            )
        if _rows_for(run.unit, added) > confirm_rows() and not data.get("confirm"):
            return _confirm_response(
                self._gm,
                f"Reading {added:,} more rows",
                _rows_for(run.unit, added),
                credits,
            )
        with transaction.atomic():
            if busy := self._busy_locked(request, task):
                return busy
            InstantEvalRun.objects.filter(id=run.id).update(
                rows_requested=target,
                # The sample's size stays the size of each "Read more".
                sample_size=None if target >= run.population else run.sample_size,
                credits_estimate=run.credits_estimate + (credits or 0),
                answers_version=F("answers_version") + 1,
            )
            EvalTask.objects.filter(id=task.id).update(spans_limit=rows)
            # The restart sizes its batches from the new limit.
            task.spans_limit = rows
            self._restart(task)
        return self._restarted(task, f"Reading {added:,} more.", rows_requested=target)
