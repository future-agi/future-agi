"""
Topics reads over a saved report run.

POST   /tracer/insights/runs/<id>/slice/        the run's sessions that match filters
POST   /tracer/insights/runs/<id>/evals/        eval results for the run's sessions

A report run has read at most 1,000 units. Narrowing it by Observe filters
reads only those units' sessions, inside the window the run read, with the
Sessions list's own filter compiler; the rest of the project is never walked.
Its eval results are read for its sessions inside its window: an eval of one
of those sessions counts when it was written up to
run_session_evals.EVAL_LATE_DAYS days after the window ends.
These reads are on only while Topics explore is on for the organization.
"""

import time
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from django.db.models import Max, Min
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.insights import InsightRun, InsightUnit
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_users as users_service
from tracer.services.clickhouse.query_builders.eval_metrics import (
    normalize_eval_output_type,
)
from tracer.services.clickhouse.v2.query_builders import run_session_evals
from tracer.services.topics_bridge.gate import topics_explore_gated
from tracer.services.user_filter_capabilities import (
    validate_users_filter_capabilities,
)
from tracer.utils.helper import eval_output_type_for_config
from tracer.utils.workspace_scope import project_workspace_scope_q
from tracer.views import insights as insight_views
from tracer.views._license import InsightsLicenseRequired

logger = structlog.get_logger(__name__)

# Filter edits narrowed per organization per hour: each reads ClickHouse.
SLICES_PER_HOUR = 600
# How long one narrowing may read for, over all of its statements.
SLICE_BUDGET_S = 30.0
# The server's cap on any one of those statements.
SLICE_STATEMENT_MS = 20_000
# Less time left than this, and a statement isn't started at all.
SLICE_STATEMENT_MIN_MS = 2_000
# The most session ids one statement binds, whatever the builder recommends.
MAX_BATCH = 200

ONLY_SESSIONS = "Only a report on sessions can be narrowed by filters."
NO_WINDOW = "This report has no date range, so filters can't narrow it."
TOO_SLOW = "These filters took too long to read. Narrow them and try again."

# The most evals one read compares.
MAX_EVALS = 5
# Eval reads per organization per hour: each reads ClickHouse once per eval.
EVAL_READS_PER_HOUR = 300
# How long one eval read may take, over all of its statements.
EVALS_BUDGET_S = 30.0
EVALS_ONLY_SESSIONS = "Only a report on sessions has eval results per session."
EVALS_NO_WINDOW = "This report has no date range to read eval results in."
UNKNOWN_EVAL = "Choose evals of this report's project."
CHOICE_EVAL = "An eval that returns choices has no pass rate or score to compare."
EVALS_TOO_SLOW = "These evals took too long to read. Try fewer at once."
EVALS_UNAVAILABLE = "Eval results can't be read right now. Please retry."


# ─── Serializers ─────────────────────────────────────────────────────────────
class InsightRunSliceRequestSerializer(serializers.Serializer):
    # Observe filters, as the Sessions view sends them. A date range among
    # them is set aside: the run's own window decides time.
    filters = serializers.ListField(
        child=serializers.JSONField(), required=False, default=list
    )


class InsightRunSliceResultSerializer(serializers.Serializer):
    unit_ids = serializers.ListField(child=serializers.CharField())
    matched = serializers.IntegerField()
    total = serializers.IntegerField()


class InsightRunSliceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InsightRunSliceResultSerializer()


class InsightRunEvalsRequestSerializer(serializers.Serializer):
    # Evals of the run's project, at most MAX_EVALS, each read once.
    config_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=MAX_EVALS
    )


class InsightRunEvalSessionSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    value = serializers.FloatField(allow_null=True)
    units = serializers.IntegerField()


class InsightRunEvalDaySerializer(serializers.Serializer):
    day = serializers.DateField()
    value = serializers.FloatField(allow_null=True)
    units = serializers.IntegerField()


class InsightRunEvalSerializer(serializers.Serializer):
    config_id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    # PASS_FAIL: ``value`` is the pass rate; SCORE: the mean score. Both in
    # percent, null when no row could be scored.
    output = serializers.ChoiceField(choices=sorted(run_session_evals.OUTPUTS))
    value = serializers.FloatField(allow_null=True)
    units = serializers.IntegerField()
    sessions = InsightRunEvalSessionSerializer(many=True)
    days = InsightRunEvalDaySerializer(many=True)


class InsightRunEvalsResultSerializer(serializers.Serializer):
    evals = InsightRunEvalSerializer(many=True)
    # The sessions the run kept, whether or not an eval scored them.
    total = serializers.IntegerField()


class InsightRunEvalsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = InsightRunEvalsResultSerializer()


# ─── Helpers ─────────────────────────────────────────────────────────────────
class SliceRefused(ValueError):
    """Filters a run can't be narrowed by, answered with their reason."""


class SliceTooSlow(Exception):
    """Reading the matches took longer than one narrowing may."""


def _first_error(detail) -> str:
    """The first message of a validation error, however deep it nests."""
    while isinstance(detail, (dict, list)):
        values = list(detail.values()) if isinstance(detail, dict) else detail
        if not values:
            return "These filters can't be read."
        detail = values[0]
    return str(detail)


def _narrowing_filters(raw: list) -> list[dict]:
    """The request's filters without their own date range."""
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("filter_config", {}), dict)
        or not isinstance(item.get("filterConfig", {}), dict)
        for item in raw
    ):
        raise SliceRefused("Each filter must be an object.")
    return [
        item
        for item in raw
        if item
        and not insight_views._is_date_item(item)
        and not BaseQueryBuilder.is_datetime_filter(item)
    ]


def _run_window(run) -> list | None:
    window = (run.scope or {}).get("window") or []
    return list(window) if len(window) == 2 else None


def _session_key(value) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _read(sql: str, params: dict, *, cap_ms: int) -> list[dict]:
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    result = V2AnalyticsQueryService().execute_ch_query(
        sql, params, timeout_ms=None, settings={}, server_execution_cap_ms=cap_ms
    )
    return result.data or []


def _matching_units(request, run, filters: list[dict], unit_ids: list[str]) -> set:
    """The run's units whose sessions match ``filters`` inside the window the
    filters already carry. Only those sessions are bound into each statement,
    a batch at a time, so a read never walks the project's other sessions."""
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )

    filters = bind_request_my_annotations_principal(request, filters)
    pinned, _, _ = rows_service._frozen_filters(filters, "sessions")
    try:
        builder, _ = rows_service._builder(str(run.project_id), "sessions", pinned)
        bounded = builder.supports_bounded_filter_scan()
        degraded = builder.bounded_filter_degraded_error_code()
    except rows_service.PopulationUnavailable:
        raise
    except (TypeError, ValueError) as exc:
        raise rows_service.PopulationUnavailable(
            "These filters can't be read on the server."
        ) from exc
    if not bounded:
        if degraded is not None:
            raise rows_service.PopulationUnavailable(
                "These filters can't narrow a report yet."
            )
        # Nothing is left to narrow by, such as a user filter that excludes
        # no one.
        return set(unit_ids)

    # A unit's id is its session id; one that isn't a UUID names no session.
    units_by_key: dict[str, list[str]] = {}
    for unit_id in unit_ids:
        key = _session_key(unit_id)
        if key is not None:
            units_by_key.setdefault(key, []).append(unit_id)
    candidates = list(units_by_key)
    size = int(builder.recommended_filter_classify_batch_size())
    size = max(1, min(MAX_BATCH, size))
    deadline = time.monotonic() + SLICE_BUDGET_S
    matched: set[str] = set()
    for start in range(0, len(candidates), size):
        left_ms = int((deadline - time.monotonic()) * 1000)
        if left_ms < SLICE_STATEMENT_MIN_MS:
            raise SliceTooSlow
        chunk = candidates[start : start + size]
        try:
            sql, params = builder.build_filter_match_query(chunk)
        except (TypeError, ValueError) as exc:
            raise rows_service.PopulationUnavailable(
                "These filters can't narrow a report yet."
            ) from exc
        if not sql:
            continue
        try:
            rows = _read(sql, params, cap_ms=min(left_ms, SLICE_STATEMENT_MS))
        except TimeoutError as exc:
            # The server stopped the statement at its cap.
            raise SliceTooSlow from exc
        for row in rows:
            key = _session_key(row.get("session_id"))
            if key is not None:
                matched.add(key)

    found = {u for key in matched & units_by_key.keys() for u in units_by_key[key]}
    strays = matched - units_by_key.keys()
    if strays:
        # A match is answered under the session's surviving id. A unit read
        # under an id since merged into another is found through the merge.
        unmatched = [
            unit_id
            for key, units in units_by_key.items()
            if key not in matched
            for unit_id in units
        ]
        if int((deadline - time.monotonic()) * 1000) < SLICE_STATEMENT_MIN_MS:
            raise SliceTooSlow
        try:
            askers, _ = rows_service._resolve("sessions", unmatched)
        except TimeoutError as exc:
            raise SliceTooSlow from exc
        for survivor, asked in askers.items():
            if _session_key(survivor) in strays:
                found.update(asked)
    return found


def _readable_run(request, run_id):
    """The report run the request may read, or None.

    The run belongs to the organization the request resolved and its project
    to the request's workspace scope. A request that resolved no workspace
    reads organization-wide, so only an Admin or Owner of that organization
    reads anything through it.
    """
    organization = getattr(request, "organization", None)
    if organization is None:
        return None
    if getattr(request, "workspace", None) is None:
        level = request.user.get_membership_level(organization)
        if level is None or level < Level.ADMIN:
            return None
    return (
        InsightRun.objects.filter(
            project_workspace_scope_q(request),
            id=run_id,
            organization=organization,
            deleted=False,
            project__deleted=False,
            test_execution__isnull=True,
        )
        .select_related("project")
        .first()
    )


def _kept_units(run) -> list[str]:
    """The units the run kept, in its order, at most MAX_SAMPLE."""
    return list(
        InsightUnit.objects.filter(run=run, status="done", included=True)
        .order_by("time", "id")
        .values_list("unit_id", flat=True)[: insight_views.MAX_SAMPLE]
    )


def _instant(value) -> datetime | None:
    try:
        parsed = (
            value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        )
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _eval_window(run) -> tuple[datetime, datetime] | None:
    """The window the run read; a run of rows handed over by id has none, so
    the whole UTC days its units fall on."""
    window = _run_window(run)
    if window is not None:
        start, end = (_instant(value) for value in window)
        if start and end and start < end:
            return start, end
        return None
    span = InsightUnit.objects.filter(
        run=run, status="done", included=True, time__isnull=False
    ).aggregate(first=Min("time"), last=Max("time"))
    if span["first"] is None:
        return None
    return _day_start(span["first"]), _day_start(span["last"]) + timedelta(days=1)


def _day_start(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _number(value) -> float | None:
    return None if value is None else float(value)


def _day(value) -> str:
    return (value.date() if isinstance(value, datetime) else value).isoformat()


def _eval_result(config, output, rows, units_by_key) -> dict:
    """One eval's rows as its overall value and its per-session and per-day
    values; a session read under no unit of the run is left out."""
    result = {
        "config_id": config.id,
        "name": config.name or "",
        "output": output,
        "value": None,
        "units": 0,
        "sessions": [],
        "days": [],
    }
    for row in rows:
        point = {"value": _number(row.get("value")), "units": int(row["units"])}
        session, day = row.get("session_id"), row.get("day")
        if session is None and day is None:
            result.update(point)
        elif day is None:
            for unit_id in units_by_key.get(_session_key(session), ()):
                result["sessions"].append({"unit_id": unit_id, **point})
        elif session is None:
            result["days"].append({"day": _day(day), **point})
    result["days"].sort(key=lambda point: point["day"])
    return result


def _read_evals(run, configs, outputs, units_by_key, window) -> list[dict]:
    """Each eval's results over the run's sessions, one bounded statement per
    eval. Raises SliceTooSlow when the read runs past its budget."""
    deadline = time.monotonic() + EVALS_BUDGET_S
    start, end = window
    results = []
    for config in configs:
        left_ms = int((deadline - time.monotonic()) * 1000)
        if left_ms < SLICE_STATEMENT_MIN_MS:
            raise SliceTooSlow
        sql, params = run_session_evals.run_session_evals_query(
            run.project_id,
            config.id,
            outputs[str(config.id)],
            list(units_by_key),
            start,
            end,
        )
        try:
            rows = _read(sql, params, cap_ms=min(left_ms, SLICE_STATEMENT_MS))
        except TimeoutError as exc:
            raise SliceTooSlow from exc
        results.append(
            _eval_result(config, outputs[str(config.id)], rows, units_by_key)
        )
    return results


# ─── Views ───────────────────────────────────────────────────────────────────
# A read: it narrows what the run already holds and writes nothing, so it is
# open to Viewers.
@workspace_read_only
class InsightRunSliceView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_explore_gated
    @validated_request(
        request_serializer=InsightRunSliceRequestSerializer,
        responses={
            200: InsightRunSliceResponseSerializer,
            422: ApiErrorResponseSerializer,
            **insight_views.ERROR_RESPONSES,
        },
    )
    def post(self, request, run_id):
        """The sessions a report run kept that also match Observe filters,
        in the run's order. The run's own window decides time. No filters
        give every session the run kept."""
        run = _readable_run(request, run_id)
        if run is None:
            return self._gm.not_found("Report run not found")
        unit_ids = _kept_units(run)
        try:
            filters = _narrowing_filters(request.validated_data.get("filters") or [])
        except SliceRefused as exc:
            return self._gm.bad_request(str(exc))
        if not filters:
            return self._result(unit_ids, unit_ids)

        window = _run_window(run)
        if window is None:
            return self._gm.bad_request(NO_WINDOW)
        try:
            filters = insight_views._scope_filters(
                {"filters": filters, "window": window},
                unit=run.unit,
            )
            if run.unit == "users":
                validate_users_filter_capabilities(filters)
                if refused := users_service.unsupported_filter_message(filters):
                    raise serializers.ValidationError(refused)
            if run.unit != "sessions":
                raise serializers.ValidationError(ONLY_SESSIONS)
        except serializers.ValidationError as exc:
            return self._gm.bad_request(_first_error(exc.detail))
        if not unit_ids:
            return self._result(unit_ids, unit_ids)

        if not insight_views._spend("slice", run.organization_id, SLICES_PER_HOUR):
            return insight_views._rate_limited(
                self._gm, "Too many filter changes this hour; try again later."
            )
        try:
            found = _matching_units(request, run, filters, unit_ids)
        except (SliceTooSlow, TimeoutError):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, TOO_SLOW, code="slice_too_slow"
            )
        except Exception as exc:  # noqa: BLE001 - request boundary; helper logs unknown errors
            return insight_views._population_error(self._gm, exc)
        return self._result([u for u in unit_ids if u in found], unit_ids)

    def _result(self, kept: list[str], unit_ids: list[str]):
        return self._gm.success_response(
            {"unit_ids": kept, "matched": len(kept), "total": len(unit_ids)}
        )


# A read like the slice: it writes nothing, so it is open to Viewers.
@workspace_read_only
class InsightRunEvalsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_explore_gated
    @validated_request(
        request_serializer=InsightRunEvalsRequestSerializer,
        responses={
            200: InsightRunEvalsResponseSerializer,
            **insight_views.ERROR_RESPONSES,
        },
    )
    def post(self, request, run_id):
        """Eval results for the sessions a report run kept, inside the
        window it read: per eval, the pass rate (pass/fail evals) or the mean
        score (score evals) in percent, over all of them, per session and
        per UTC day. A kept session's evals count when written up to
        run_session_evals.EVAL_LATE_DAYS days after the window's end, so a
        day can fall after the window."""
        run = _readable_run(request, run_id)
        if run is None:
            return self._gm.not_found("Report run not found")
        wanted = list(
            dict.fromkeys(str(c) for c in request.validated_data["config_ids"])
        )
        found = {
            str(config.id): config
            for config in CustomEvalConfig.objects.filter(
                id__in=wanted, project_id=run.project_id, deleted=False
            ).select_related("eval_template")
        }
        if len(found) != len(wanted):
            return self._gm.bad_request(UNKNOWN_EVAL)
        configs = [found[config_id] for config_id in wanted]
        outputs = {
            str(config.id): normalize_eval_output_type(
                eval_output_type_for_config(config)
            )
            for config in configs
        }
        if not set(outputs.values()) <= run_session_evals.OUTPUTS:
            return self._gm.bad_request(CHOICE_EVAL)
        if run.unit != "sessions":
            return self._gm.bad_request(EVALS_ONLY_SESSIONS)

        unit_ids = _kept_units(run)
        # A unit's id is its session id; one that isn't a UUID names no session.
        # Only the ids the run kept are read: rows written since under the id
        # a session was merged into are not.
        units_by_key: dict[str, list[str]] = {}
        for unit_id in unit_ids:
            key = _session_key(unit_id)
            if key is not None:
                units_by_key.setdefault(key, []).append(unit_id)
        if not units_by_key:
            evals = [_eval_result(c, outputs[str(c.id)], [], {}) for c in configs]
            return self._result(evals, unit_ids)
        window = _eval_window(run)
        if window is None:
            return self._gm.bad_request(EVALS_NO_WINDOW)

        if not insight_views._spend(
            "run-evals", run.organization_id, EVAL_READS_PER_HOUR
        ):
            return insight_views._rate_limited(
                self._gm, "Too many eval reads this hour; try again later."
            )
        try:
            evals = _read_evals(run, configs, outputs, units_by_key, window)
        except (SliceTooSlow, TimeoutError):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                EVALS_TOO_SLOW,
                code="evals_too_slow",
            )
        except Exception:
            logger.exception("insight_run_evals_failed", run_id=str(run.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, EVALS_UNAVAILABLE
            )
        return self._result(evals, unit_ids)

    def _result(self, evals: list[dict], unit_ids: list[str]):
        return self._gm.success_response({"evals": evals, "total": len(unit_ids)})
