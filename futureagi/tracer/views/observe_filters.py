"""
The Observe filter panel's live counts.

POST /tracer/observe/filter-count/         how many rows the panel's filters
                                           keep, of the rows in the date range
                                           (the panel's "1,204 / 184,230")
POST /tracer/observe/filter-value-counts/  how many rows each listed value
                                           keeps when it is the only filter
                                           (the value picker's "312")

Both count with the grid's own count query (``instant_eval_rows`` through
``instant_eval_users.count_view``), so a number here is the number the list
shows for the same filters. They read and write nothing else, so Viewers
reach them, and they are gated like the trace list itself (signed in, the
project in the caller's organization).
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime

import structlog
from django.conf import settings
from django.core.cache import cache
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.serializers.filters import SessionFilterListField
from tracer.serializers.observe_filters import (
    ObserveFilterCountRequestSerializer,
    ObserveFilterCountResponseSerializer,
    ObserveFilterValueCountsRequestSerializer,
    ObserveFilterValueCountsResponseSerializer,
    refuse_users_filters,
)
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_users as users_service

logger = structlog.get_logger(__name__)

# Seconds a count is kept. The total moves only with the window; a filtered
# count is asked again on every settled edit, so it is kept briefly.
TOTAL_TTL = 60
MATCHED_TTL = 30
VALUE_TTL = 300
DEFAULT_VALUE_BUDGET_MS = 4000
WINDOW_COLUMNS = ("created_at", "start_time")
CANT_COUNT = "Couldn't count right now. Please retry."
CANT_COUNT_PROPERTY = "That property can't be counted."

ERRORS = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    422: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}

# What the panel itself sends for a property of each type, when the request
# does not say (a value picker row as a one-value filter).
_FILTER_TYPE = {
    "number": "number",
    "boolean": "boolean",
    "array": "array",
    "categorical": "categorical",
    "thumbs": "thumbs",
    "annotator": "annotator",
}
_FILTER_OP = {
    "array": "contains",
    "categorical": "equals",
    "thumbs": "equals",
    "annotator": "equals",
    "boolean": "equals",
    "number": "equals",
}


def _org(request):
    return getattr(request, "organization", None) or request.user.organization


def _project(request, project_id):
    return Project.objects.filter(
        id=project_id, organization=_org(request), deleted=False
    ).first()


def _now() -> float:
    return time.monotonic()


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _minute(value) -> str:
    return _iso(value.astimezone(UTC).replace(second=0, microsecond=0))


def _window_item(start, end) -> dict:
    """The date range as the grids send it: a created_at "between" item."""
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [_iso(start), _iso(end)],
        },
    }


def _is_window(item: dict) -> bool:
    config = item.get("filter_config") or {}
    return (
        item.get("column_id") in WINDOW_COLUMNS and config.get("filter_op") == "between"
    )


def _bound(request, filters: list[dict]) -> list[dict]:
    """The filters with "my annotations" bound to the caller, and without any
    date window of their own (start/end set the window)."""
    from tracer.services.filter_principal_context import (
        bind_request_my_annotations_principal,
    )

    bound = bind_request_my_annotations_principal(request, list(filters or []))
    return [item for item in bound or [] if not _is_window(item)]


def _key(*parts) -> str:
    raw = json.dumps(parts, sort_keys=True, default=str)
    return "observe-filter-count:" + hashlib.sha256(raw.encode()).hexdigest()


def _cached_count(key: str, ttl: int, count) -> tuple[int, bool]:
    """(rows, lower_bound), from the cache when the same count was read in
    the last ``ttl`` seconds. A lower bound is not kept: asking again carries
    on counting."""
    hit = cache.get(key)
    if hit is not None:
        return int(hit[0]), bool(hit[1])
    population = count()
    rows, lower = int(population.count or 0), bool(population.lower_bound)
    if not lower:
        cache.set(key, [rows, lower], ttl)
    return rows, lower


def _value_filter(prop: dict, value: str) -> dict:
    """One value of a property as the one-value filter the panel would send.
    Raises ValueError for a value its type can't hold (a number that isn't)."""
    key = prop.get("attribute_key")
    column = key or prop.get("column_id")
    kind = prop.get("type") or "string"
    col_type = prop.get("col_type") or ("SPAN_ATTRIBUTE" if key else "SYSTEM_METRIC")
    filter_type = prop.get("filter_type") or _FILTER_TYPE.get(kind, "text")
    filter_op = prop.get("filter_op") or _FILTER_OP.get(kind, "in")
    filter_value: list[str] | float | bool | str
    if filter_op in ("in", "contains"):
        filter_value = [value]
    elif kind == "number" or filter_type == "number":
        filter_value = float(value)
    elif kind == "boolean" or filter_type == "boolean":
        filter_value = value.strip().lower() == "true"
    else:
        filter_value = value
    item = {
        "column_id": column,
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
            "col_type": col_type,
        },
    }
    if prop.get("property_id"):
        item["property_id"] = prop["property_id"]
    return item


def _checked_item(prop: dict, value: str, unit: str) -> dict | None:
    """The value's filter after the list contract's own checks, or None when
    the value can't be read as one."""
    checked: dict
    try:
        item = _value_filter(prop, value)
        [checked] = SessionFilterListField().run_validation([item])
        if unit == "users":
            refuse_users_filters([checked])
    except (ValueError, TypeError, serializers.ValidationError):
        return None
    return checked


def _template(item: dict) -> dict:
    """The filter without its value: one cache identity per property."""
    config = {k: v for k, v in item["filter_config"].items() if k != "filter_value"}
    return {**item, "filter_config": config}


def _budget_s() -> float:
    ms = getattr(settings, "OBSERVE_VALUE_COUNT_BUDGET_MS", DEFAULT_VALUE_BUDGET_MS)
    return max(0.0, float(ms)) / 1000


# ─── E44: the panel's "N / M" ────────────────────────────────────────────────
@workspace_read_only
class ObserveFilterCountView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=ObserveFilterCountRequestSerializer,
        responses={200: ObserveFilterCountResponseSerializer, **ERRORS},
    )
    def post(self, request):
        """How many rows the filters keep, of the rows in the date range."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        pid, unit = str(project.id), data["unit"]
        start, end = data["start"], data["end"]
        filters = _bound(request, data.get("filters") or [])
        window = _window_item(start, end)
        try:
            total, total_lower = _cached_count(
                _key("total", pid, unit, _minute(start), _minute(end)),
                TOTAL_TTL,
                lambda: users_service.count_view(pid, unit, [window]),
            )
            if filters:
                matched, matched_lower = _cached_count(
                    _key("matched", pid, unit, filters, _minute(start), _minute(end)),
                    MATCHED_TTL,
                    lambda: users_service.count_view(pid, unit, [*filters, window]),
                )
            else:
                matched, matched_lower = total, total_lower
        except rows_service.PopulationUnavailable as exc:
            return self._gm.custom_error_response(
                422, str(exc), code="population_unavailable"
            )
        except Exception:  # noqa: BLE001 - any failed read is a retryable 503
            logger.exception("observe_filter_count_failed", project_id=pid, unit=unit)
            return self._gm.custom_error_response(503, CANT_COUNT)
        return self._gm.success_response(
            {
                "matched": matched,
                "total": total,
                "lower_bound": bool(total_lower or matched_lower),
            }
        )


# ─── E45: each value's count in the value picker ─────────────────────────────
@workspace_read_only
class ObserveFilterValueCountsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=ObserveFilterValueCountsRequestSerializer,
        responses={200: ObserveFilterValueCountsResponseSerializer, **ERRORS},
    )
    def post(self, request):
        """How many rows each value keeps when it is the only filter. Values
        are counted in order until the time budget is spent; a value not
        counted is left out."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        pid, unit = str(project.id), data["unit"]
        start, end = data["start"], data["end"]
        prop = data["property"]
        items = []
        for value in dict.fromkeys(data["values"]):
            item = _checked_item(prop, value, unit)
            if item is not None:
                items.append((value, item))
        if not items:
            return self._gm.bad_request(CANT_COUNT_PROPERTY)
        window = _window_item(start, end)
        deadline = _now() + _budget_s()
        counts: dict[str, int] = {}
        for index, (value, item) in enumerate(items):
            # The first value is always counted; the rest while time is left.
            if index and _now() >= deadline:
                break
            key = _key(
                "value",
                pid,
                unit,
                _template(item),
                value,
                _minute(start),
                _minute(end),
            )
            try:
                rows, lower_bound = _cached_count(
                    key,
                    VALUE_TTL,
                    lambda item=item: users_service.count_view(
                        pid, unit, [window, item]
                    ),
                )
            except rows_service.PopulationUnavailable as exc:
                if not counts:
                    return self._gm.custom_error_response(
                        422, str(exc), code="population_unavailable"
                    )
                break
            except Exception:  # noqa: BLE001 - a failed read stops the counting
                logger.exception(
                    "observe_filter_value_count_failed", project_id=pid, unit=unit
                )
                if not counts:
                    return self._gm.custom_error_response(503, CANT_COUNT)
                break
            # A count that did not finish is not this value's count (it can be
            # 0), and the response has no way to say so: the value is left out.
            if not lower_bound:
                counts[value] = rows
        return self._gm.success_response({"counts": counts})
