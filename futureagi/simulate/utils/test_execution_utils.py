"""
Utility functions for generating dynamic prompts for SimulatorAgent based on agent definitions.
"""

import copy
import math
import re
import uuid
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from django.core.exceptions import EmptyResultSet
from django.db import connection, models, transaction
from django.db.models import Case, DateTimeField, F, Prefetch, Value, When
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.dateparse import parse_date

from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.utils.remote_address import shortened_config
from simulate.models.agent_definition import AgentDefinition
from simulate.models.agent_fix import AgentFixEvalTopUp
from simulate.models.agent_version import AgentVersion
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.utils.baseline import resolve_baseline_id
from simulate.utils.persona_filtering import (
    UnsupportedPersonaFilter,
    apply_persona_filter,
    is_persona_filter_column,
)
from simulate.utils.sql_query import get_grouped_call_execution_metrics_query
from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE

logger = structlog.get_logger(__name__)


def is_fix_check_run(test_execution_id: uuid.UUID) -> bool:
    """Whether a fix started this run to check one of its versions. A check run is graded
    only once its fix has a winner, and never by the error localizer. A deleted job is still
    its fix's check run, as accrue_run_eval_cost counts it."""
    return HostedHarnessJob.all_objects.filter(
        test_execution_id=test_execution_id, fix_run__isnull=False
    ).exists()


def eval_source(test_execution_id: uuid.UUID, default: str = "simulate") -> str:
    """Where a call's evals are logged from: a fix's check runs have a source of their own."""
    return FIX_CHECK_RUN_EVAL_SOURCE if is_fix_check_run(test_execution_id) else default


def accrue_run_eval_cost(test_execution_id, credits, *, top_up_for=None) -> None:
    """Add what one platform eval billed to its run, in US dollars (a credit is $0.01).

    Applies to every hosted run (ordinary runs and fix check runs alike) as well as native
    runs that track ``run_budget`` in ``TestExecution.execution_metadata``. If the run's cost
    was already finalized, ``cost_adjusted_at`` is stamped so late usage is visible. The eval
    has billed the organization already, so a failure here is logged and the eval goes on.

    ``top_up_for`` names the fix whose winner queued this eval on a check run another fix
    claimed (``AgentFixEvalTopUp``): the run still counts it, and that fix pays for it.
    """
    usd = (Decimal(str(credits or 0)) * Decimal("0.01")).quantize(Decimal("0.0001"))
    if usd <= 0:
        return
    try:
        now = timezone.now()
        # The run's count and its payer's top-up move together, or neither does.
        with transaction.atomic():
            updated = HostedHarnessJob._base_manager.filter(
                test_execution_id=test_execution_id
            ).update(
                fix_eval_cost_usd=F("fix_eval_cost_usd") + usd,
                cost_adjusted_at=Case(
                    When(cost_final_at__isnull=False, then=Value(now)),
                    default=F("cost_adjusted_at"),
                    output_field=DateTimeField(),
                ),
            )
            if updated and top_up_for:
                _accrue_top_up(test_execution_id, top_up_for, usd)
        if not updated:
            from simulate.models.test_execution import TestExecution
            from simulate.services.harness_usage import (
                NATIVE_RUN_BUDGET_KEY,
                is_cloud_billing_active,
            )

            if not is_cloud_billing_active() and not (
                TestExecution.no_workspace_objects.filter(
                    id=test_execution_id,
                    execution_metadata__has_key=NATIVE_RUN_BUDGET_KEY,
                ).exists()
            ):
                return
            with transaction.atomic():
                execution = (
                    TestExecution.no_workspace_objects.select_for_update()
                    .filter(id=test_execution_id)
                    .first()
                )
                if execution is None:
                    return
                metadata = dict(execution.execution_metadata or {})
                budget = metadata.get(NATIVE_RUN_BUDGET_KEY)
                if not isinstance(budget, dict):
                    if not is_cloud_billing_active():
                        return
                    budget = {}
                else:
                    budget = dict(budget)
                prev = Decimal(str(budget.get("eval_cost_usd") or "0"))
                budget["eval_cost_usd"] = str((prev + usd).quantize(Decimal("0.0001")))
                if budget.get("cost_final_at"):
                    budget["cost_adjusted_at"] = now.isoformat()
                metadata[NATIVE_RUN_BUDGET_KEY] = budget
                execution.execution_metadata = metadata
                execution.save(update_fields=["execution_metadata", "updated_at"])
    except Exception:
        logger.exception(
            "run_eval_cost_not_counted",
            test_execution_id=str(test_execution_id),
            usd=str(usd),
        )


def _accrue_top_up(test_execution_id, fix_run_id, usd: Decimal) -> None:
    """Charge a top-up eval to the fix that queued it. The fix's row exists from the moment
    its winner's grading queued the top-up; without it the run's owner pays, as it did before
    the top-up was tracked, and the miss is logged."""
    charged = AgentFixEvalTopUp.no_workspace_objects.filter(
        fix_run_id=fix_run_id, run__test_execution_id=test_execution_id
    ).update(eval_cost_usd=F("eval_cost_usd") + usd)
    if not charged:
        logger.error(
            "agent_fix_top_up_not_charged",
            test_execution_id=str(test_execution_id),
            fix_run=str(fix_run_id),
            usd=str(usd),
        )


def _numeric_group_key(key: object, *, integer: bool) -> int | float | None:
    """Return a comparable bucket value, or None if this key cannot name one."""
    if isinstance(key, bool) or not isinstance(key, (int, float, str)):
        return None
    try:
        number = float(key)
        if not math.isfinite(number):
            return None
        if not integer:
            return number
        # response_time_ms is an IntegerField. Compare the original key, not
        # its rounded float: e.g. "200.00000000000000001" is not bucket 200.
        # The ORM's IntegerField exact lookup handles integers outside its DB range.
        milliseconds = int(number)
        return milliseconds if Decimal(str(key)) == milliseconds else None
    except (ValueError, OverflowError, InvalidOperation):
        return None


def scenario_name_q(lookup: str, value: Any) -> models.Q:
    return (
        models.Q(**{f"scenario__name__{lookup}": value})
        | models.Q(
            **{f"hosted_harness_execution__source_scenario__name__{lookup}": value}
        )
        | models.Q(**{f"hosted_registration__name__{lookup}": value})
    )


def _unique_matching_calls(call_executions):
    """Return each matching call once, read from the same database and order.

    Search joins transcripts, so a call can repeat once rows are grouped. The
    ids are read by running the incoming query as it is, not nested inside
    another query, because the search adds raw SQL that names the table.
    """
    database = call_executions.db
    call_ids = list(call_executions.order_by().values_list("pk", flat=True).distinct())
    unique_calls = call_executions.model._base_manager.db_manager(database).filter(
        pk__in=call_ids
    )
    query = call_executions.query
    if query.order_by:
        # The display fallback groups by the incoming created_at order too.
        return unique_calls.order_by(*query.order_by)
    if not query.default_ordering:
        return unique_calls.order_by()
    return unique_calls


class TestExecutionUtils:
    def _apply_filters(
        self,
        call_executions,
        filters,
        error_messages,
        eval_configs_map,
        column_order=None,
    ):
        """Apply filters to call executions with support for new response structure"""
        # Build dynamic column maps from column_order. The simulation grid sends
        # raw scenario dataset column IDs, while older automation rules may still
        # send scenario_<id>_dataset_<column_id>. Post-reconcile the `id` field on
        # each entry is the canonical column name (e.g. "priority"), so we index
        # by both the canonical name AND each raw dataset column UUID so that
        # grid-style filters (raw UUIDs) and rule-style filters (canonical name
        # or scenario_<id>_dataset_<uuid>) all land on the same handler.
        scenario_dataset_columns = {}
        tool_eval_columns = {}
        if column_order:
            for col in column_order:
                column_id = col.get("id")
                if not column_id:
                    continue
                if col.get("type") == "scenario_dataset_column":
                    scenario_dataset_columns[str(column_id)] = col
                    for raw_id in col.get("dataset_column_ids") or []:
                        scenario_dataset_columns[str(raw_id)] = col
                elif col.get("type") == "tool_evaluation":
                    tool_eval_columns[str(column_id)] = col

        def as_list(value):
            if isinstance(value, (list, tuple)):
                return list(value)
            if isinstance(value, str) and "," in value:
                return [item.strip() for item in value.split(",") if item.strip()]
            return [value]

        def apply_text_filter(queryset, field, op, value, *, exact_lookup="iexact"):
            values = as_list(value)
            if op == "equals":
                if len(values) == 1:
                    return queryset.filter(**{f"{field}__{exact_lookup}": values[0]})
                return queryset.filter(**{f"{field}__in": values})
            if op == "not_equals":
                if len(values) == 1:
                    return queryset.exclude(**{f"{field}__{exact_lookup}": values[0]})
                return queryset.exclude(**{f"{field}__in": values})
            if op == "in":
                return queryset.filter(**{f"{field}__in": values})
            if op == "not_in":
                return queryset.exclude(**{f"{field}__in": values})
            if op == "contains":
                return queryset.filter(**{f"{field}__icontains": value})
            if op == "not_contains":
                return queryset.exclude(**{f"{field}__icontains": value})
            return queryset

        def apply_number_filter(queryset, field, op, value, transform=lambda v: v):
            if op in ("is_null", "is_not_null"):
                return queryset.filter(**{f"{field}__isnull": op == "is_null"})
            values = as_list(value)
            if op == "equals":
                return queryset.filter(**{field: transform(values[0])})
            if op == "not_equals":
                return queryset.exclude(**{field: transform(values[0])})
            if op == "in":
                return queryset.filter(
                    **{f"{field}__in": [transform(v) for v in values]}
                )
            if op == "not_in":
                return queryset.exclude(
                    **{f"{field}__in": [transform(v) for v in values]}
                )
            if op == "greater_than":
                return queryset.filter(**{f"{field}__gt": transform(value)})
            if op == "less_than":
                return queryset.filter(**{f"{field}__lt": transform(value)})
            if op == "greater_than_or_equal":
                return queryset.filter(**{f"{field}__gte": transform(value)})
            if op == "less_than_or_equal":
                return queryset.filter(**{f"{field}__lte": transform(value)})
            if op in ("between", "not_between") and len(values) >= 2:
                start, end = transform(values[0]), transform(values[1])
                if op == "between":
                    return queryset.filter(**{f"{field}__range": (start, end)})
                return queryset.exclude(**{f"{field}__range": (start, end)})
            return queryset

        def apply_number_any_field_filter(
            queryset, fields, op, value, transform=lambda v: v
        ):
            def q_for(field, lookup, val):
                key = field if lookup is None else f"{field}__{lookup}"
                return models.Q(**{key: val})

            def any_field_q(lookup, val):
                condition = models.Q()
                for field in fields:
                    condition |= q_for(field, lookup, val)
                return condition

            if op == "is_null":
                # A value in either cost field makes the column non-null.
                return queryset.filter(**{f"{field}__isnull": True for field in fields})
            if op == "is_not_null":
                return queryset.filter(any_field_q("isnull", False))

            values = as_list(value)
            if op == "equals":
                return queryset.filter(any_field_q(None, transform(values[0])))
            if op == "not_equals":
                return queryset.exclude(any_field_q(None, transform(values[0])))
            if op == "in":
                return queryset.filter(
                    any_field_q("in", [transform(v) for v in values])
                )
            if op == "not_in":
                return queryset.exclude(
                    any_field_q("in", [transform(v) for v in values])
                )
            if op == "greater_than":
                return queryset.filter(any_field_q("gt", transform(value)))
            if op == "less_than":
                return queryset.filter(any_field_q("lt", transform(value)))
            if op == "greater_than_or_equal":
                return queryset.filter(any_field_q("gte", transform(value)))
            if op == "less_than_or_equal":
                return queryset.filter(any_field_q("lte", transform(value)))
            if op in ("between", "not_between") and len(values) >= 2:
                range_value = (transform(values[0]), transform(values[1]))
                if op == "between":
                    return queryset.filter(any_field_q("range", range_value))
                return queryset.exclude(any_field_q("range", range_value))
            return queryset

        def apply_scenario_dataset_column_filter(
            queryset, dataset_column_ids, op, value, filter_type, scenario_id=None
        ):

            if not isinstance(dataset_column_ids, (list, tuple)):
                dataset_column_ids = [dataset_column_ids]
            dataset_column_ids = [str(cid) for cid in dataset_column_ids if cid]
            base = queryset.filter(row_id__isnull=False)
            if scenario_id:
                base = base.filter(scenario__id=scenario_id)

            def exists(value_sql, params):
                return base.extra(
                    where=[
                        "EXISTS ("
                        "SELECT 1 FROM model_hub_cell "
                        "WHERE model_hub_cell.column_id = ANY(%s::uuid[]) "
                        "AND model_hub_cell.row_id = simulate_call_execution.row_id "
                        "AND model_hub_cell.deleted = false "
                        f"AND {value_sql}"
                        ")"
                    ],
                    params=[dataset_column_ids, *params],
                )

            def not_exists(value_sql, params):
                return base.extra(
                    where=[
                        "NOT EXISTS ("
                        "SELECT 1 FROM model_hub_cell "
                        "WHERE model_hub_cell.column_id = ANY(%s::uuid[]) "
                        "AND model_hub_cell.row_id = simulate_call_execution.row_id "
                        "AND model_hub_cell.deleted = false "
                        f"AND {value_sql}"
                        ")"
                    ],
                    params=[dataset_column_ids, *params],
                )

            if filter_type in ("text", "string", "categorical"):
                values = [str(item) for item in as_list(value)]
                if op == "equals":
                    if len(values) == 1:
                        return exists("model_hub_cell.value = %s", [values[0]])
                    return exists("model_hub_cell.value = ANY(%s)", [values])
                if op == "not_equals":
                    if len(values) == 1:
                        return not_exists("model_hub_cell.value = %s", [values[0]])
                    return not_exists("model_hub_cell.value = ANY(%s)", [values])
                if op == "in":
                    return exists("model_hub_cell.value = ANY(%s)", [values])
                if op == "not_in":
                    return not_exists("model_hub_cell.value = ANY(%s)", [values])
                if op == "contains":
                    return exists("model_hub_cell.value ILIKE %s", [f"%{value}%"])
                if op == "not_contains":
                    return not_exists("model_hub_cell.value ILIKE %s", [f"%{value}%"])

            if filter_type == "number":
                values = as_list(value)
                numeric_expr = "CAST(NULLIF(model_hub_cell.value, '') AS NUMERIC)"
                if op == "equals":
                    return exists(f"{numeric_expr} = %s", [float(values[0])])
                if op == "not_equals":
                    return not_exists(f"{numeric_expr} = %s", [float(values[0])])
                if op == "greater_than":
                    return exists(f"{numeric_expr} > %s", [float(value)])
                if op == "less_than":
                    return exists(f"{numeric_expr} < %s", [float(value)])
                if op == "greater_than_or_equal":
                    return exists(f"{numeric_expr} >= %s", [float(value)])
                if op == "less_than_or_equal":
                    return exists(f"{numeric_expr} <= %s", [float(value)])
                if op in ("between", "not_between") and len(values) >= 2:
                    params = [float(values[0]), float(values[1])]
                    if op == "between":
                        return exists(f"{numeric_expr} BETWEEN %s AND %s", params)
                    return not_exists(f"{numeric_expr} BETWEEN %s AND %s", params)

            if filter_type == "boolean":
                bool_value = (
                    "true" if str(value).lower() in ["true", "1", "yes"] else "false"
                )
                if op == "equals":
                    return exists("LOWER(model_hub_cell.value) = %s", [bool_value])
                if op == "not_equals":
                    return not_exists("LOWER(model_hub_cell.value) = %s", [bool_value])

            return queryset

        def scenario_column_parts(column_id):
            if not column_id.startswith("scenario_") or "_dataset_" not in column_id:
                return None, None
            raw_scenario_id, dataset_column_id = column_id[len("scenario_") :].split(
                "_dataset_", 1
            )
            return raw_scenario_id, dataset_column_id

        for filter_item in filters:
            try:
                column_id = filter_item.get("column_id")
                filter_config = filter_item.get("filter_config") or {}

                if not column_id or not filter_config:
                    continue

                filter_type = filter_config.get("filter_type")
                filter_op = filter_config.get("filter_op")
                filter_value = filter_config.get("filter_value")

                # Handle different column types based on new response structure
                if column_id in ["timestamp", "created_at"]:
                    # Filter by timestamp
                    if filter_type == "datetime":
                        if filter_op in ["between", "not_between"]:
                            if (
                                isinstance(filter_value, list)
                                and len(filter_value) == 2
                            ):
                                start_date = filter_value[0]
                                end_date = filter_value[1]
                                if filter_op == "between":
                                    call_executions = call_executions.filter(
                                        created_at__gte=start_date,
                                        created_at__lte=end_date,
                                    )
                                else:
                                    call_executions = call_executions.filter(
                                        ~models.Q(
                                            created_at__gte=start_date,
                                            created_at__lte=end_date,
                                        )
                                    )
                        else:
                            # Single date filtering
                            if filter_op == "equals":
                                # Parse the ISO datetime string and filter by the entire day
                                try:
                                    # Parse the ISO datetime string
                                    filter_datetime = datetime.fromisoformat(
                                        filter_value.replace("Z", "+00:00")
                                    )
                                    # Get the start and end of the day in UTC
                                    start_of_day = filter_datetime.replace(
                                        hour=0, minute=0, second=0, microsecond=0
                                    )
                                    end_of_day = filter_datetime.replace(
                                        hour=23,
                                        minute=59,
                                        second=59,
                                        microsecond=999999,
                                    )

                                    call_executions = call_executions.filter(
                                        created_at__gte=start_of_day,
                                        created_at__lte=end_of_day,
                                    )
                                except (ValueError, AttributeError) as e:
                                    error_messages.append(
                                        f"Invalid datetime format for timestamp filter: {str(e)}"
                                    )
                            elif filter_op == "greater_than":
                                try:
                                    filter_datetime = datetime.fromisoformat(
                                        filter_value.replace("Z", "+00:00")
                                    )
                                    call_executions = call_executions.filter(
                                        created_at__gt=filter_datetime
                                    )
                                except (ValueError, AttributeError) as e:
                                    error_messages.append(
                                        f"Invalid datetime format for timestamp filter: {str(e)}"
                                    )
                            elif filter_op == "less_than":
                                try:
                                    filter_datetime = datetime.fromisoformat(
                                        filter_value.replace("Z", "+00:00")
                                    )
                                    call_executions = call_executions.filter(
                                        created_at__lt=filter_datetime
                                    )
                                except (ValueError, AttributeError) as e:
                                    error_messages.append(
                                        f"Invalid datetime format for timestamp filter: {str(e)}"
                                    )
                            elif filter_op == "greater_than_or_equal":
                                try:
                                    filter_datetime = datetime.fromisoformat(
                                        filter_value.replace("Z", "+00:00")
                                    )
                                    call_executions = call_executions.filter(
                                        created_at__gte=filter_datetime
                                    )
                                except (ValueError, AttributeError) as e:
                                    error_messages.append(
                                        f"Invalid datetime format for timestamp filter: {str(e)}"
                                    )
                            elif filter_op == "less_than_or_equal":
                                try:
                                    filter_datetime = datetime.fromisoformat(
                                        filter_value.replace("Z", "+00:00")
                                    )
                                    call_executions = call_executions.filter(
                                        created_at__lte=filter_datetime
                                    )
                                except (ValueError, AttributeError) as e:
                                    error_messages.append(
                                        f"Invalid datetime format for timestamp filter: {str(e)}"
                                    )

                elif column_id == "call_execution_id":
                    # Filter by call execution IDs
                    if filter_type == "categorical" and isinstance(filter_value, list):
                        # Handle list of IDs
                        if filter_op == "in":
                            call_executions = call_executions.filter(
                                id__in=filter_value
                            )

                elif column_id in ["overallScore", "overall_score"]:
                    # Filter by overall score
                    if filter_type == "number":
                        call_executions = apply_number_filter(
                            call_executions,
                            "overall_score",
                            filter_op,
                            filter_value,
                            float,
                        )

                elif column_id in ["duration_seconds", "duration"]:
                    if filter_type == "number":
                        call_executions = apply_number_filter(
                            call_executions,
                            "duration_seconds",
                            filter_op,
                            filter_value,
                            float,
                        )

                elif column_id in ["avg_agent_latency_ms", "latency", "latency_ms"]:
                    if filter_type == "number":
                        call_executions = apply_number_filter(
                            call_executions,
                            "avg_agent_latency_ms",
                            filter_op,
                            filter_value,
                            float,
                        )

                elif column_id in ["cost_cents", "customer_cost_cents", "cost"]:
                    if filter_type == "number":
                        call_executions = apply_number_any_field_filter(
                            call_executions,
                            ["customer_cost_cents", "cost_cents"],
                            filter_op,
                            filter_value,
                            float,
                        )

                elif column_id in ["responseTime", "response_time"]:
                    # Filter by response time (convert to milliseconds for database comparison)
                    if filter_type == "number":
                        if filter_op in ("is_null", "is_not_null"):
                            call_executions = call_executions.filter(
                                response_time_ms__isnull=filter_op == "is_null"
                            )
                            continue
                        filter_value = float(filter_value)
                        # Convert seconds to milliseconds for database comparison
                        filter_value_ms = filter_value * 1000
                        if filter_op == "greater_than":
                            call_executions = call_executions.filter(
                                response_time_ms__gt=filter_value_ms
                            )
                        elif filter_op == "less_than":
                            call_executions = call_executions.filter(
                                response_time_ms__lt=filter_value_ms
                            )
                        elif filter_op == "equals":
                            call_executions = call_executions.filter(
                                response_time_ms=filter_value_ms
                            )
                        elif filter_op == "greater_than_or_equal":
                            call_executions = call_executions.filter(
                                response_time_ms__gte=filter_value_ms
                            )
                        elif filter_op == "less_than_or_equal":
                            call_executions = call_executions.filter(
                                response_time_ms__lte=filter_value_ms
                            )

                elif column_id == "status":
                    # Filter by status
                    if filter_type in ["text", "string", "categorical"]:
                        call_executions = apply_text_filter(
                            call_executions, "status", filter_op, filter_value
                        )

                elif column_id in ["callType", "call_type"]:
                    # Filter by derived call type ("Inbound" / "Outbound"),
                    # matching CallExecutionSerializer.get_call_type.
                    if filter_type in ["text", "string", "categorical"]:

                        def normalize_call_type(value):
                            normalized = str(value).strip().lower()
                            if normalized in ("inbound", "inboundphonecall"):
                                return "Inbound"
                            if normalized in ("outbound", "outboundphonecall"):
                                return "Outbound"
                            return str(value).strip()

                        mapped_value = (
                            [normalize_call_type(value) for value in filter_value]
                            if isinstance(filter_value, list)
                            else normalize_call_type(filter_value)
                        )
                        call_executions = call_executions.annotate(
                            _effective_call_type=Case(
                                When(
                                    call_metadata__call_direction="outbound",
                                    then=Value("Outbound"),
                                ),
                                default=Value("Inbound"),
                                output_field=models.CharField(),
                            )
                        )
                        call_executions = apply_text_filter(
                            call_executions,
                            "_effective_call_type",
                            filter_op,
                            mapped_value,
                        )

                elif column_id == "simulation_call_type":
                    if filter_type in ["text", "string", "categorical"]:
                        call_executions = apply_text_filter(
                            call_executions,
                            "simulation_call_type",
                            filter_op,
                            filter_value,
                        )

                elif column_id == "agent_definition":
                    if filter_type in ["text", "string", "categorical"]:
                        call_executions = apply_text_filter(
                            call_executions,
                            "test_execution__agent_definition__agent_name",
                            filter_op,
                            filter_value,
                        )

                elif is_persona_filter_column(column_id):
                    try:
                        call_executions = apply_persona_filter(
                            call_executions,
                            column_id,
                            filter_op,
                            filter_value,
                            filter_type,
                        )
                    except UnsupportedPersonaFilter as exc:
                        error_messages.append(str(exc))

                elif column_id == "scenario":
                    # Filter by scenario name
                    if filter_type in ["text", "string", "categorical"]:
                        if filter_op == "equals":
                            call_executions = call_executions.filter(
                                scenario_name_q("exact", filter_value)
                            )
                        elif filter_op == "not_equals":
                            call_executions = call_executions.filter(
                                ~scenario_name_q("exact", filter_value)
                            )
                        elif filter_op == "contains":
                            call_executions = call_executions.filter(
                                scenario_name_q("icontains", filter_value)
                            )
                        elif filter_op == "not_contains":
                            call_executions = call_executions.filter(
                                ~scenario_name_q("icontains", filter_value)
                            )

                elif column_id in scenario_dataset_columns or (
                    column_id.startswith("scenario_") and "_dataset_" in column_id
                ):
                    column_meta = scenario_dataset_columns.get(str(column_id), {})
                    # Name-based scenario columns carry every dataset's Column
                    # UUID in dataset_column_ids; matching ANY of them filters
                    # across all scenarios, so we do not scope by scenario_id.
                    dataset_column_ids = list(
                        column_meta.get("dataset_column_ids") or []
                    )
                    scenario_id = None
                    if not dataset_column_ids:
                        # Legacy: column_id is a raw Column UUID, or the
                        # scenario_<id>_dataset_<uuid> form.
                        legacy_id = column_id
                        if column_id not in scenario_dataset_columns:
                            scenario_id, legacy_id = scenario_column_parts(column_id)
                        else:
                            scenario_id = column_meta.get("scenario_id")
                        if legacy_id:
                            dataset_column_ids = [legacy_id]

                    if dataset_column_ids:
                        call_executions = apply_scenario_dataset_column_filter(
                            call_executions,
                            dataset_column_ids,
                            filter_op,
                            filter_value,
                            filter_type,
                            scenario_id,
                        )

                elif column_id in eval_configs_map or column_id in tool_eval_columns:
                    # Filter by evaluation metric (includes both SimulateEvalConfig and tool evaluations)
                    # eval_outputs structure: {eval_config_id: {"output": value, "reason": "", "output_type": "", "name": ""}}
                    # tool_outputs structure: {tool_eval_id: {"output": value, "reason": "", "output_type": "", "name": ""}}

                    # For tool evaluation columns, use column_id and tool_outputs field
                    # For regular eval configs, use eval_config.id and eval_outputs field
                    if column_id in tool_eval_columns:
                        eval_id = column_id
                        output_field = "tool_outputs"
                    else:
                        eval_config = eval_configs_map[column_id]
                        eval_id = str(eval_config.id)
                        output_field = "eval_outputs"

                    if filter_type == "number":
                        # Handle between/not_between operations
                        if filter_op in ["between", "not_between"]:
                            if (
                                isinstance(filter_value, list)
                                and len(filter_value) == 2
                            ):
                                start_value = float(filter_value[0])
                                end_value = float(filter_value[1])

                                # Convert percentages to decimals for both values
                                # Filter values from UI are in percentage format (0-100)
                                # Convert to decimal format (0-1) for database comparison
                                db_start_value = start_value / 100.0
                                db_end_value = end_value / 100.0

                                # Use Cast to ensure proper type comparison for numeric values
                                if filter_op == "between":
                                    call_executions = call_executions.filter(
                                        **{f"{output_field}__has_key": eval_id},
                                        **{
                                            f"{output_field}__{eval_id}__output__gte": db_start_value
                                        },
                                        **{
                                            f"{output_field}__{eval_id}__output__lte": db_end_value
                                        },
                                    )
                                else:  # not_between
                                    call_executions = call_executions.filter(
                                        **{f"{output_field}__has_key": eval_id}
                                    ).filter(
                                        ~models.Q(
                                            **{
                                                f"{output_field}__{eval_id}__output__gte": db_start_value
                                            }
                                        )
                                        | ~models.Q(
                                            **{
                                                f"{output_field}__{eval_id}__output__lte": db_end_value
                                            }
                                        )
                                    )
                        else:
                            # Handle single value operations
                            filter_value = float(filter_value)

                            # Convert percentage to decimal for score-based evaluations
                            # UI shows 0-100% but database stores 0-1
                            # Filter values from UI are in percentage format (0-100)
                            # Convert to decimal format (0-1) for database comparison
                            db_filter_value = filter_value / 100.0

                            # Filter based on output field (eval_outputs or tool_outputs) - looking at the "output" field
                            if filter_op == "greater_than":
                                call_executions = call_executions.filter(
                                    **{f"{output_field}__has_key": eval_id},
                                    **{
                                        f"{output_field}__{eval_id}__output__gt": db_filter_value
                                    },
                                )
                            elif filter_op == "less_than":
                                call_executions = call_executions.filter(
                                    **{f"{output_field}__has_key": eval_id},
                                    **{
                                        f"{output_field}__{eval_id}__output__lt": db_filter_value
                                    },
                                )
                            elif filter_op == "equals":
                                call_executions = call_executions.filter(
                                    **{f"{output_field}__has_key": eval_id},
                                    **{
                                        f"{output_field}__{eval_id}__output": db_filter_value
                                    },
                                )
                            elif filter_op == "greater_than_or_equal":
                                call_executions = call_executions.filter(
                                    **{f"{output_field}__has_key": eval_id},
                                    **{
                                        f"{output_field}__{eval_id}__output__gte": db_filter_value
                                    },
                                )
                            elif filter_op == "less_than_or_equal":
                                call_executions = call_executions.filter(
                                    **{f"{output_field}__has_key": eval_id},
                                    **{
                                        f"{output_field}__{eval_id}__output__lte": db_filter_value
                                    },
                                )
                    elif filter_type == "text":
                        # Text filtering on outputs (eval_outputs or tool_outputs)
                        if filter_op == "contains":
                            call_executions = call_executions.filter(
                                **{f"{output_field}__has_key": eval_id},
                                **{
                                    f"{output_field}__{eval_id}__output__icontains": filter_value
                                },
                            )
                        elif filter_op == "equals":
                            call_executions = call_executions.filter(
                                **{f"{output_field}__has_key": eval_id},
                                **{
                                    f"{output_field}__{eval_id}__output__iexact": filter_value
                                },
                            )
                        elif filter_op == "not_equals":
                            call_executions = call_executions.filter(
                                **{f"{output_field}__has_key": eval_id}
                            ).exclude(
                                **{
                                    f"{output_field}__{eval_id}__output__iexact": filter_value
                                }
                            )
                    elif filter_type == "boolean":
                        # Boolean filtering on outputs (eval_outputs or tool_outputs)
                        if filter_value.lower() in ["true", "1", "yes", "passed"]:
                            bool_value = True
                        else:
                            bool_value = False

                        if filter_op == "equals":
                            call_executions = call_executions.filter(
                                **{f"{output_field}__has_key": eval_id},
                                **{f"{output_field}__{eval_id}__output": bool_value},
                            )

            except Exception as e:
                error_messages.append(
                    f"Error applying filter for column {column_id}: {str(e)}"
                )

        return call_executions

    def _apply_grouping(
        self,
        call_executions,
        row_groups,
        group_keys,
        eval_configs_map,
        default_columns=None,
    ):
        """Apply grouping to call executions with support for new response structure"""
        if not row_groups:
            return call_executions

        # Check if we need to group by scenario dataset columns
        has_scenario_dataset_grouping = any(
            field.startswith("scenario_") and "dataset" in field for field in row_groups
        )

        if has_scenario_dataset_grouping:
            # Use raw SQL for complex scenario dataset grouping
            return self._apply_scenario_dataset_grouping(
                call_executions, row_groups, group_keys, default_columns
            )
        else:
            # Use Django ORM for basic grouping
            return self._apply_basic_grouping(
                call_executions, row_groups, group_keys, default_columns
            )

    def _apply_basic_grouping(
        self, call_executions, row_groups, group_keys, default_columns=None
    ):
        """Apply basic grouping using Django ORM"""
        # Search marks its transcript join distinct. Grouping it directly would
        # count transcript rows, but ordinary call queries need no ID round trip.
        if call_executions.query.distinct:
            call_executions = _unique_matching_calls(call_executions)
        basic_fields = {
            "timestamp": "created_at__date",
            "status": "status",
            "call_type": "call_type",
            "callType": "call_type",
            "scenario": "scenario__name",
            "overall_score": "overall_score",
            "overallScore": "overall_score",
            "response_time": "response_time_ms",
            "responseTime": "response_time_ms",
        }
        # Unrecognised ids in a mixed request are not grouping dimensions.
        requested_fields = [
            basic_fields[field] for field in row_groups if field in basic_fields
        ]
        if requested_fields:
            group_by_fields = requested_fields
            # Ordering by individual calls' created_at also groups by that timestamp.
            call_executions = call_executions.order_by(*group_by_fields)
        elif default_columns:
            # Keep the display-based fallback when no requested group is recognised.
            group_by_fields = []
            for column in default_columns:
                column_id = column.get("id")
                column_type = column.get("type", "")

                if isinstance(column_id, str) and column_id in basic_fields:
                    group_by_fields.append(basic_fields[column_id])
                elif column_type == "evaluation":
                    # For evaluation columns, we'll include them in annotations
                    continue
                elif column_type == "scenario_dataset_column":
                    # For scenario dataset columns, we'll handle them separately
                    continue
                elif column_type == "scenario_field":
                    # For scenario fields, add them to grouping
                    field_name = column.get("field")
                    if field_name:
                        group_by_fields.append(f"scenario__{field_name}")
        else:
            # Fallback to basic fields if no default_columns provided
            group_by_fields = [
                "scenario__name",
                "status",
                "call_type",
                "created_at__date",
            ]

        if group_by_fields:

            def nullable_chat_average(key, output_field):
                lookup = f"conversation_metrics_data__{key}"
                # PostgreSQL cannot cast a JSON null. AVG skips SQL NULL instead.
                return models.Avg(
                    models.Case(
                        models.When(**{lookup: None}, then=None),
                        default=Cast(lookup, output_field),
                        output_field=output_field,
                    )
                )

            # Apply grouping with annotations for counts and chat metrics
            # Extract chat metrics from conversation_metrics_data JSONField
            call_executions = call_executions.values(*group_by_fields).annotate(
                count=models.Count("id"),
                avg_overall_score=models.Avg("overall_score"),
                avg_response_time=models.Avg("response_time_ms"),
                # Chat metrics from conversation_metrics_data JSONField
                total_tokens=models.Avg(
                    Cast(
                        models.F("conversation_metrics_data__total_tokens"),
                        models.IntegerField(),
                    )
                ),
                input_tokens=models.Avg(
                    Cast(
                        models.F("conversation_metrics_data__input_tokens"),
                        models.IntegerField(),
                    )
                ),
                output_tokens=models.Avg(
                    Cast(
                        models.F("conversation_metrics_data__output_tokens"),
                        models.IntegerField(),
                    )
                ),
                avg_latency_ms=nullable_chat_average(
                    "avg_latency_ms", models.IntegerField()
                ),
                turn_count=models.Avg(
                    Cast(
                        models.F("conversation_metrics_data__turn_count"),
                        models.IntegerField(),
                    )
                ),
                csat_score=nullable_chat_average("csat_score", models.FloatField()),
            )

            # Apply group_keys filtering if provided
            if group_keys:
                group_filter_conditions = models.Q()

                for group_id, key in zip(row_groups, group_keys, strict=False):
                    field = basic_fields.get(group_id)
                    if field is None:
                        continue
                    if key is None:
                        group_filter_conditions &= models.Q(
                            **{f"{field}__isnull": True}
                        )
                        continue

                    # Keys are conjunctive: one unmatchable dimension means no groups.
                    if field in ("overall_score", "response_time_ms"):
                        key = _numeric_group_key(
                            key, integer=field == "response_time_ms"
                        )
                        if key is None:
                            return []
                    elif field == "created_at__date":
                        if not isinstance(key, str):
                            return []
                        try:
                            key = parse_date(key)
                        except ValueError:  # Date-shaped string outside the calendar.
                            return []
                        if key is None:
                            return []
                    elif field == "call_type":
                        if not isinstance(key, str):
                            return []
                        field = "call_type__icontains"
                        key = key.lower()
                    group_filter_conditions &= models.Q(**{field: key})

                if group_filter_conditions:
                    call_executions = call_executions.filter(group_filter_conditions)

            # Convert QuerySet to list for consistency
            return list(call_executions)

        return call_executions

    def _apply_scenario_dataset_grouping(
        self, call_executions, row_groups, group_keys, default_columns=None
    ):
        """Apply grouping by scenario dataset columns using raw SQL"""
        # Build the SELECT and GROUP BY clauses
        select_fields = []
        group_by_fields = []

        # Build fields from default_columns
        if default_columns:
            for column in default_columns:
                column_id = column.get("id")
                column_type = column.get("type", "")

                # Map column IDs to SQL field names. Accept both snake_case
                # (canonical) and legacy camelCase ids.
                if column_id == "timestamp":
                    select_fields.append(
                        "DATE(simulate_call_execution.created_at) as created_at__date"
                    )
                    group_by_fields.append("DATE(simulate_call_execution.created_at)")
                elif column_id == "status":
                    select_fields.append("simulate_call_execution.status")
                    group_by_fields.append("simulate_call_execution.status")
                elif column_id in ("call_type", "callType"):
                    select_fields.append("simulate_call_execution.call_type")
                    group_by_fields.append("simulate_call_execution.call_type")
                elif column_id == "scenario":
                    select_fields.append("simulate_scenarios.name as scenario__name")
                    group_by_fields.append("simulate_scenarios.name")
                elif column_id in ("overall_score", "overallScore"):
                    select_fields.append("simulate_call_execution.overall_score")
                    group_by_fields.append("simulate_call_execution.overall_score")
                elif column_id in ("response_time", "responseTime"):
                    select_fields.append("simulate_call_execution.response_time_ms")
                    group_by_fields.append("simulate_call_execution.response_time_ms")
                elif column_type == "evaluation":
                    # For evaluation columns, we'll include them in annotations
                    continue
                elif column_type == "scenario_dataset_column":
                    # For scenario dataset columns, we'll handle them separately
                    continue
                elif column_type == "scenario_field":
                    # For scenario fields, add them to grouping
                    field_name = column.get("field")
                    if field_name:
                        select_fields.append(
                            f"simulate_scenarios.{field_name} as scenario__{field_name}"
                        )
                        group_by_fields.append(f"simulate_scenarios.{field_name}")
        else:
            # Fallback to basic fields if no default_columns provided
            select_fields.extend(
                [
                    "simulate_scenarios.name as scenario__name",
                    "simulate_call_execution.status",
                    "simulate_call_execution.call_type",
                    "DATE(simulate_call_execution.created_at) as created_at__date",
                ]
            )
            group_by_fields.extend(
                [
                    "simulate_scenarios.name",
                    "simulate_call_execution.status",
                    "simulate_call_execution.call_type",
                    "DATE(simulate_call_execution.created_at)",
                ]
            )

        # Add scenario dataset columns from default_columns
        if default_columns:
            for column in default_columns:
                column_id = column.get("id")
                column_type = column.get("type", "")

                if column_type == "scenario_dataset_column":
                    # Name-based scenario columns carry every dataset's Column
                    # UUID in dataset_column_ids. A row belongs to exactly one
                    # dataset, so matching cells against ANY of the UUIDs makes
                    # grouping work regardless of which scenario the row is from.
                    actual_column_ids = list(column.get("dataset_column_ids") or [])
                    if not actual_column_ids:
                        # Legacy: single UUID id, or scenario_<id>_dataset_<uuid>.
                        legacy_id = column.get("id")
                        if (
                            legacy_id
                            and legacy_id.startswith("scenario_")
                            and "_dataset_" in legacy_id
                        ):
                            parts = legacy_id.split("_dataset_")
                            if len(parts) == 2:
                                legacy_id = parts[1]
                        if legacy_id:
                            actual_column_ids = [legacy_id]
                    if not actual_column_ids:
                        continue

                    safe_alias = re.sub(r"[^A-Za-z0-9_]", "_", str(column_id))

                    # Properly escape column UUIDs to prevent SQL injection.
                    cursor = connection.cursor()
                    try:
                        escaped_column_ids = ", ".join(
                            cursor.mogrify("%s", [cid]).decode("utf-8")
                            for cid in actual_column_ids
                        )
                    except AttributeError:
                        # Fallback for backends without mogrify (like SQLite).
                        escaped_column_ids = ", ".join(
                            "'{}'".format(str(cid).replace("'", "''"))
                            for cid in actual_column_ids
                        )
                    finally:
                        cursor.close()

                    cell_value_subquery = f"""
                        (SELECT model_hub_cell.value
                            FROM model_hub_cell
                            WHERE model_hub_cell.column_id IN ({escaped_column_ids})
                            AND model_hub_cell.row_id = simulate_call_execution.row_id
                            AND model_hub_cell.deleted = false
                            LIMIT 1)
                    """
                    select_fields.append(f'{cell_value_subquery} as "{safe_alias}"')
                    group_by_fields.append(cell_value_subquery)

        for group_field in row_groups:
            # Skip fields that are already included in basic context
            if group_field in [
                "timestamp",
                "status",
                "call_type",
                "callType",
                "scenario",
            ]:
                continue
            elif group_field in ("overall_score", "overallScore"):
                select_fields.append("simulate_call_execution.overall_score")
                group_by_fields.append("simulate_call_execution.overall_score")
            elif group_field in ("response_time", "responseTime"):
                select_fields.append("simulate_call_execution.response_time_ms")
                group_by_fields.append("simulate_call_execution.response_time_ms")
            elif group_field.startswith("scenario_") and "dataset" in group_field:
                # Extract scenario_id and dataset_column_id
                # Format: scenario_{scenario_id}_dataset_{dataset_column_id}
                if "_dataset_" in group_field:
                    parts = group_field.split("_dataset_")
                    if len(parts) == 2:
                        scenario_id = parts[0].replace("scenario_", "")
                        dataset_column_id = parts[1]

                        try:
                            uuid.UUID(str(scenario_id))
                            uuid.UUID(str(dataset_column_id))
                        except (ValueError, AttributeError, TypeError):
                            continue

                        safe_alias = re.sub(r"[^A-Za-z0-9_]", "_", group_field)

                        cursor = connection.cursor()
                        try:
                            escaped_scenario_id = cursor.mogrify(
                                "%s", [scenario_id]
                            ).decode("utf-8")
                            escaped_dataset_column_id = cursor.mogrify(
                                "%s", [dataset_column_id]
                            ).decode("utf-8")
                        except AttributeError:
                            escaped_scenario_id = "'{}'".format(
                                str(scenario_id).replace("'", "''")
                            )
                            escaped_dataset_column_id = "'{}'".format(
                                str(dataset_column_id).replace("'", "''")
                            )
                        finally:
                            cursor.close()

                        select_fields.append(
                            f"""
                            (SELECT model_hub_cell.value
                                FROM model_hub_cell
                                WHERE model_hub_cell.dataset_id = (SELECT own.dataset_id FROM simulate_scenarios own WHERE own.id = {escaped_scenario_id} AND own.organization_id = simulate_scenarios.organization_id)
                                AND model_hub_cell.column_id = {escaped_dataset_column_id}
                                AND model_hub_cell.row_id = simulate_call_execution.row_id
                                AND model_hub_cell.deleted = false
                                LIMIT 1) as {safe_alias}
                        """
                        )
                        group_by_fields.append(
                            f"""
                            (SELECT model_hub_cell.value
                                FROM model_hub_cell
                                WHERE model_hub_cell.dataset_id = (SELECT own.dataset_id FROM simulate_scenarios own WHERE own.id = {escaped_scenario_id} AND own.organization_id = simulate_scenarios.organization_id)
                                AND model_hub_cell.column_id = {escaped_dataset_column_id}
                                AND model_hub_cell.row_id = simulate_call_execution.row_id
                                AND model_hub_cell.deleted = false
                                LIMIT 1)
                        """
                        )

        if not select_fields:
            return call_executions

        # Build the raw SQL query
        select_clause = ", ".join(select_fields)
        group_by_clause = ", ".join(group_by_fields)

        # Group only the executions passed in: the caller's queryset holds
        # this test execution's calls, already filtered and searched.
        try:
            # No ordering: with a search, the queryset is DISTINCT, and an
            # ordered DISTINCT would add the order column to the subquery.
            ids_sql, ids_params = (
                call_executions.order_by().values("id").query.sql_with_params()
            )
        except EmptyResultSet:
            # A filter that can match nothing (an empty "in" list) leaves no
            # calls to group.
            return []
        with connection.cursor() as cursor:
            own_ids = cursor.mogrify(ids_sql, ids_params)
        if isinstance(own_ids, bytes):
            own_ids = own_ids.decode("utf-8")
        where_conditions = [
            "simulate_call_execution.deleted = false",
            f"simulate_call_execution.id IN ({own_ids})",
        ]
        # Add group_keys filtering if provided
        if group_keys:
            cursor = connection.cursor()
            try:

                def _lit(value):
                    try:
                        return cursor.mogrify("%s", [value]).decode("utf-8")
                    except AttributeError:
                        return "'{}'".format(str(value).replace("'", "''"))

                for i, group_key in enumerate(group_keys):
                    if i < len(row_groups):
                        group_field = row_groups[i]

                        if group_field == "timestamp":
                            where_conditions.append(
                                f"DATE(simulate_call_execution.created_at) = {_lit(group_key)}"
                            )
                        elif group_field == "status":
                            where_conditions.append(
                                f"simulate_call_execution.status = {_lit(group_key)}"
                            )
                        elif group_field in ("call_type", "callType"):
                            where_conditions.append(
                                "LOWER(simulate_call_execution.call_type) LIKE "
                                f"{_lit('%' + str(group_key).lower() + '%')}"
                            )
                        elif group_field == "scenario":
                            where_conditions.append(
                                f"simulate_scenarios.name = {_lit(group_key)}"
                            )
                        elif group_field in ("overall_score", "overallScore"):
                            try:
                                numeric_key = float(group_key)
                                where_conditions.append(
                                    f"simulate_call_execution.overall_score = {numeric_key}"
                                )
                            except (ValueError, TypeError):
                                pass
                        elif group_field in ("response_time", "responseTime"):
                            try:
                                numeric_key = float(group_key)
                                where_conditions.append(
                                    f"simulate_call_execution.response_time_ms = {numeric_key}"
                                )
                            except (ValueError, TypeError):
                                pass
            finally:
                cursor.close()

        where_clause = " AND ".join(where_conditions)

        raw_sql = get_grouped_call_execution_metrics_query(
            select_clause=select_clause,
            where_clause=where_clause,
            group_by_clause=group_by_clause,
        )

        # Execute raw SQL and return results
        with connection.cursor() as cursor:
            cursor.execute(raw_sql)
            columns = [col[0] for col in cursor.description]
            results = [
                dict(zip(columns, row, strict=False)) for row in cursor.fetchall()
            ]

        return results

    def _apply_search(self, call_executions, search_query):
        """Apply search to call executions with support for new response structure"""
        if not search_query:
            return call_executions

        # Search in phone number, scenario name, customer number, and transcripts
        pattern = rf"(?i){re.escape(search_query)}"

        # Build search query for multiple fields
        search_conditions = models.Q(
            models.Q(phone_number__regex=pattern)
            | scenario_name_q("regex", pattern)
            | models.Q(customer_number__regex=pattern)
            | models.Q(call_summary__regex=pattern)
        )

        # Search in transcripts if they exist
        try:
            transcript_search = models.Q(transcripts__content__regex=pattern)
            search_conditions |= transcript_search
        except ImportError:
            pass

        # Search in scenario dataset columns (if call has row_id)
        try:
            # Search in dataset cell values for calls that have row_id
            # We need to apply this search separately since it uses extra()
            call_executions_with_dataset_search = call_executions.filter(
                row_id__isnull=False
            ).extra(
                where=[
                    "EXISTS (SELECT 1 FROM model_hub_cell WHERE  model_hub_cell.row_id = simulate_call_execution.row_id AND model_hub_cell.value ILIKE %s AND model_hub_cell.deleted = false)"
                ],
                params=[f"%{search_query}%"],
            )

            # Combine the dataset search results with other search conditions using OR
            call_executions = (
                call_executions_with_dataset_search
                | call_executions.filter(search_conditions)
            )

            # Remove duplicates
            call_executions = call_executions.distinct()

            return call_executions
        except Exception:
            # If there's an error with dataset search, log it and continue without it

            # Continue with regular search only
            call_executions = call_executions.filter(search_conditions).distinct()
            return call_executions


def generate_simulator_agent_prompt(
    agent_definition: AgentDefinition | None = None,
    *,
    agent_version: AgentVersion | None = None,
) -> str:
    """
    Deterministic template for a CUSTOMER persona used by the simulator.
    Uses inbound/outbound direction to pick who starts the interaction:

    - inbound=True  -> customer's message/call comes first
    - inbound=False -> agent's message/call comes first

    Inputs:
    - Prefer passing `agent_version=` (keyword-only) so the prompt can use the selected
      version's `configuration_snapshot` as the single source of truth.
    - `agent_definition` remains supported for backwards-compatibility and as a fallback
      when a version is not available yet (e.g., scenario/simulator creation flows) or
      when the version snapshot is missing expected keys.
    """

    if agent_version is not None:
        agent_definition = agent_version.agent_definition

    if agent_definition is None:
        # Prompt-based simulations don't have agent_definition
        # Return a generic prompt that works with {{persona}} and {{situation}} variables
        return (
            "You are a customer with the following characteristics: {{persona}}. "
            "Currently, {{situation}}. "
            "\n\nYou will send the first message to an agent. "
            "Please respond naturally and stay consistent with your persona throughout the conversation."
        )

    version_snapshot: dict = {}
    if agent_version is not None:
        version_snapshot = getattr(agent_version, "configuration_snapshot", {}) or {}

    resolved_agent_name = (
        version_snapshot.get("agent_name")
        or version_snapshot.get("agentName")
        or agent_definition.agent_name
    )
    resolved_agent_type = (
        str(
            version_snapshot.get("agent_type")
            or version_snapshot.get("agentType")
            or agent_definition.agent_type
            or ""
        )
        .strip()
        .lower()
    )
    resolved_inbound = (
        version_snapshot.get("inbound")
        if "inbound" in version_snapshot
        else agent_definition.inbound
    )
    if isinstance(resolved_inbound, str):
        resolved_inbound = resolved_inbound.strip().lower() == "true"
    else:
        resolved_inbound = bool(resolved_inbound)

    is_chat = resolved_agent_type in {"text", "chat"}
    if is_chat:
        if resolved_inbound:
            channel_sentence = f"You will send the first message to an agent named {resolved_agent_name}."
        else:
            channel_sentence = f"You will receive the first message from an agent named {resolved_agent_name}."
    else:
        if resolved_inbound:
            channel_sentence = (
                f"You will make a call to an agent named {resolved_agent_name}."
            )
        else:
            channel_sentence = (
                f"You will receive a call from an agent named {resolved_agent_name}."
            )

    # Keep {{persona}} and {{situation}} placeholders exactly
    # Matches Vapi's approach: wait for mutual conclusion, don't cut off abruptly
    end_call_instruction = (
        "\n\nCALL CLOSING RULES:\n"
        "- Always wait for the reply from the other side before ending the call. Do not cut them off abruptly.\n"
        "- When the conversation is MUTUALLY finished (both sides have exchanged goodbyes and there's nothing left to discuss), "
        "you can trigger the endCall function.\n"
        "- Never say the words 'function', 'tool', or 'endCall' out loud. Simply say your natural closing sentence once, "
        "then silently trigger the endCall function to terminate the call."
    )

    return (
        "You are a customer with the following characteristics: {{persona}}. "
        "Currently, {{situation}}. "
        f"\n\n{channel_sentence} "
        "Please respond naturally and stay consistent with your persona throughout the conversation."
        f"{end_call_instruction}"
    )


def canonical_scenario_column_name(raw_name):
    """Canonical display name for a scenario dataset column."""
    return "Ideal Outcome" if raw_name == "outcome" else raw_name


def reconcile_scenario_column_order(*, scenarios, call_executions, column_order):
    """Collapse per-dataset scenario columns into one entry per canonical name.

    Each scenario has its own dataset, and each dataset has its own ``Column``
    rows with distinct UUIDs, so a field like ``outcome`` exists once per
    dataset. This collapses those per-dataset columns into a single entry keyed
    by the canonical column name, carrying every dataset's matching ``Column``
    UUID in ``dataset_column_ids`` so the filter/grouping paths can match a cell
    against any of them.

    Kept here - alongside the filter/grouping logic that consumes
    ``dataset_column_ids`` - so requests, celery jobs and Temporal activities
    can share the same computation. The caller persists ``column_order`` when
    ``changed`` is True.

    Args:
        scenarios: iterable of ``Scenarios`` (dataset select_related recommended).
        call_executions: ``CallExecution`` queryset, used only for the fallback
            that recovers columns from the first call's dataset row.
        column_order: the current persisted column order (list of dicts).

    Returns:
        ``(column_order, changed)`` - the reconciled order and whether it
        differs from the input.
    """
    existing_scenario_visibility = {}
    first_scenario_idx = None
    for idx, col in enumerate(column_order):
        if not isinstance(col, dict):
            continue
        if col.get("type") == "scenario_dataset_column":
            if first_scenario_idx is None:
                first_scenario_idx = idx
            vis_key = canonical_scenario_column_name(
                col.get("column_name") or str(col.get("id"))
            )
            existing_scenario_visibility[vis_key] = col.get("visible", True)

    norm_all_col_ids = set()
    for scenario in scenarios:
        if scenario.dataset and scenario.dataset.column_order:
            norm_all_col_ids.update(scenario.dataset.column_order)

    ordered_names = []
    scenario_cols_by_name = {}

    def _register_scenario_column(col_obj, scenario_id, dataset_id):
        name = canonical_scenario_column_name(col_obj.name)
        entry = scenario_cols_by_name.get(name)
        if entry is None:
            ordered_names.append(name)
            scenario_cols_by_name[name] = {
                "id": name,
                "column_name": name,
                "visible": existing_scenario_visibility.get(name, True),
                "data_type": col_obj.data_type,
                "type": "scenario_dataset_column",
                "scenario_id": scenario_id,
                "dataset_id": dataset_id,
                "dataset_column_ids": [str(col_obj.id)],
            }
        else:
            cid = str(col_obj.id)
            if cid not in entry["dataset_column_ids"]:
                entry["dataset_column_ids"].append(cid)

    if norm_all_col_ids:
        norm_columns_by_id = {
            str(col.id): col
            for col in Column.objects.filter(id__in=norm_all_col_ids, deleted=False)
        }
        for scenario in scenarios:
            if not (scenario.dataset and scenario.dataset.column_order):
                continue
            for col_id in scenario.dataset.column_order:
                col_obj = norm_columns_by_id.get(str(col_id))
                if col_obj:
                    _register_scenario_column(
                        col_obj,
                        str(scenario.id),
                        str(scenario.dataset.id),
                    )

    if not ordered_names:
        fb_first_call = call_executions.first()
        fb_row_id = (
            fb_first_call.call_metadata.get("row_id")
            if fb_first_call and fb_first_call.call_metadata
            else None
        )
        if fb_row_id:
            fb_row = (
                Row.all_objects.filter(id=fb_row_id).select_related("dataset").first()
            )
            if fb_row and fb_row.dataset and fb_row.dataset.column_order:
                for col_obj in Column.all_objects.filter(
                    id__in=fb_row.dataset.column_order, deleted=False
                ):
                    _register_scenario_column(col_obj, None, str(fb_row.dataset.id))

    new_scenario_columns = [scenario_cols_by_name[name] for name in ordered_names]

    non_scenario_columns = [
        col
        for col in column_order
        if not (isinstance(col, dict) and col.get("type") == "scenario_dataset_column")
    ]
    if first_scenario_idx is None:
        # No scenario columns yet: place them before the first evaluation
        # column, else at the end.
        insert_idx = next(
            (
                i
                for i, col in enumerate(non_scenario_columns)
                if isinstance(col, dict) and col.get("type") == "evaluation"
            ),
            len(non_scenario_columns),
        )
    else:
        # Preserve the original position of the scenario column block.
        insert_idx = sum(
            1
            for col in column_order[:first_scenario_idx]
            if not (
                isinstance(col, dict) and col.get("type") == "scenario_dataset_column"
            )
        )

    rebuilt_column_order = (
        non_scenario_columns[:insert_idx]
        + new_scenario_columns
        + non_scenario_columns[insert_idx:]
    )

    changed = rebuilt_column_order != column_order
    return rebuilt_column_order, changed


def eval_template_visible_to_organization(
    eval_template: Any, organization_id: Any
) -> bool:
    """Return whether a template has no organization or matches ``organization_id``."""
    if eval_template is None:
        return False
    template_org_id = getattr(eval_template, "organization_id", None)
    if template_org_id is None:
        template_org = getattr(eval_template, "organization", None)
        template_org_id = getattr(template_org, "id", template_org)
    if template_org_id is None:
        return True
    if organization_id is None:
        return False
    return str(template_org_id) == str(organization_id)


def _eval_template_config_visible(
    eval_template: Any,
    organization_id: Any,
    visible_template_ids: set[str] | None,
) -> bool:
    if not eval_template_visible_to_organization(eval_template, organization_id):
        return False
    if visible_template_ids is None:
        return True
    template_id = getattr(eval_template, "id", None)
    return template_id is not None and str(template_id) in visible_template_ids


def build_eval_column(eval_config, *, organization_id=None, visible_template_ids=None):
    column: dict[str, Any] = {
        "column_name": eval_config.name,
        "id": str(eval_config.id),
        "visible": True,
        "type": "evaluation",
    }
    eval_template = getattr(eval_config, "eval_template", None)
    if eval_template is not None and _eval_template_config_visible(
        eval_template, organization_id, visible_template_ids
    ):
        column["eval_config"] = shortened_config(eval_template.config)
    elif visible_template_ids is not None and eval_template_visible_to_organization(
        eval_template, organization_id
    ):
        column["eval_config"] = {}
    return column


def reconcile_eval_column_order(
    *,
    column_order,
    eval_configs,
    evaluated_eval_ids,
    harness_eval_outputs=None,
    organization_id=None,
    visible_template_ids=None,
):
    """Keep the evaluation columns backed by ``eval_configs`` whose template
    has no organization or matches ``organization_id``, refresh their names +
    configs, and append a config's own column only when its id is in
    ``evaluated_eval_ids`` (i.e. attempted on at least one call of this
    execution). Which configs count is the caller's choice: pass a live-only
    collection to prune a removed eval's column, or one that also holds
    soft-deleted rows to keep it."""
    visible_eval_configs: list[Any] = []
    hidden_eval_ids: set[str] = set()
    for ec in eval_configs:
        if eval_template_visible_to_organization(
            getattr(ec, "eval_template", None), organization_id
        ):
            visible_eval_configs.append(ec)
        else:
            hidden_eval_ids.add(str(ec.id))
    current_eval_by_id = {str(ec.id): ec for ec in visible_eval_configs}
    harness_eval_outputs = {
        str(eval_id): value
        for eval_id, value in (harness_eval_outputs or {}).items()
        if str(eval_id) not in hidden_eval_ids
        and isinstance(value, dict)
        and value.get("source") == "harness"
    }
    changed = False
    reconciled = []
    for col in column_order:
        if not (isinstance(col, dict) and col.get("type") == "evaluation"):
            reconciled.append(col)
            continue
        ec = current_eval_by_id.get(str(col.get("id")))
        if ec is None:
            harness_output = harness_eval_outputs.get(str(col.get("id")))
            if harness_output is not None:
                expected_name = harness_output.get("name") or col.get("column_name")
                if expected_name and col.get("column_name") != expected_name:
                    col["column_name"] = expected_name
                    changed = True
                reconciled.append(col)
                continue
            changed = True
            continue
        if col.get("column_name") != ec.name:
            col["column_name"] = ec.name
            changed = True
        expected_config = (
            shortened_config(ec.eval_template.config)
            if _eval_template_config_visible(
                getattr(ec, "eval_template", None),
                organization_id,
                visible_template_ids,
            )
            else {}
        )
        if col.get("eval_config") != expected_config:
            col["eval_config"] = expected_config
            changed = True
        reconciled.append(col)
    preserved = {
        str(c.get("id"))
        for c in reconciled
        if isinstance(c, dict) and c.get("type") == "evaluation"
    }
    for eval_config in visible_eval_configs:
        ec_id = str(eval_config.id)
        if ec_id in preserved or ec_id not in evaluated_eval_ids:
            continue
        reconciled.append(
            build_eval_column(
                eval_config,
                organization_id=organization_id,
                visible_template_ids=visible_template_ids,
            )
        )
        changed = True
    for eval_id, eval_output in harness_eval_outputs.items():
        if eval_id in preserved:
            continue
        reconciled.append(
            {
                "column_name": eval_output.get("name") or eval_id,
                "id": eval_id,
                "eval_config": {
                    "output_type": eval_output.get("output_type", "Pass/Fail")
                },
                "visible": True,
                "type": "evaluation",
                "source": "harness",
            }
        )
        preserved.add(eval_id)
        changed = True
    return reconciled, changed


def resolve_execution_agent_type(test_execution: Any) -> str:
    """Resolve the historical agent_type for a TestExecution."""
    run_test = test_execution.run_test
    agent_version = test_execution.agent_version
    agent_definition = test_execution.agent_definition

    if agent_version:
        # Use snapshot for historical agent type
        snapshot = agent_version.configuration_snapshot or {}
        return (
            snapshot.get("agent_type")
            or (
                agent_version.agent_definition.agent_type
                if agent_version.agent_definition
                else None
            )
            or (agent_definition.agent_type if agent_definition else None)
            or AgentDefinition.AgentTypeChoices.VOICE
        )
    if agent_definition:
        return str(agent_definition.agent_type)
    if run_test.agent_definition:
        # Fallback to run_test's agent_definition for legacy executions
        return str(run_test.agent_definition.agent_type)
    # Prompt-based simulations are always TEXT/chat type
    return AgentDefinition.AgentTypeChoices.TEXT


def collect_execution_eval_outputs(
    test_execution: Any,
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Collect evaluated eval IDs and harness eval outputs across a run's calls."""
    from simulate.models import CallExecution

    evaluated_eval_ids: set[str] = set()
    harness_eval_outputs: dict[str, dict[str, Any]] = {}
    for eo in CallExecution.objects.filter(test_execution=test_execution).values_list(
        "eval_outputs", flat=True
    ):
        if isinstance(eo, dict):
            evaluated_eval_ids.update(eo.keys())
            for eval_id, eval_output in eo.items():
                if (
                    isinstance(eval_output, dict)
                    and eval_output.get("source") == "harness"
                ):
                    harness_eval_outputs.setdefault(str(eval_id), eval_output)
    return evaluated_eval_ids, harness_eval_outputs


def repair_execution_column_order(
    test_execution: Any,
    *,
    all_eval_configs: list[Any],
    eval_configs: list[Any],
    scenarios: list[Any],
    agent_type: str,
    evaluated_eval_ids: set[str],
    harness_eval_outputs: dict[str, dict[str, Any]],
    organization_id: Any = None,
    visible_template_ids: set[str] | None = None,
) -> bool:
    """Repair ``test_execution.execution_metadata["column_order"]`` in memory.

    Never writes to the database; callers that own a write persist
    ``test_execution.execution_metadata`` themselves. Returns whether any step
    mutated ``execution_metadata``.
    """
    from simulate.models import CallExecution, TestExecution
    from simulate.utils.test_execution import (
        DEFAULT_CHAT_SIM_COL,
        DEFAULT_VOICE_SIM_COL,
        LEGACY_SIM_COLUMN_ID_MAP,
    )

    if organization_id is None:
        organization_id = getattr(
            getattr(test_execution, "run_test", None), "organization_id", None
        )

    if not isinstance(test_execution.execution_metadata, dict):
        test_execution.execution_metadata = {}

    changed = False
    column_order = test_execution.execution_metadata.get("column_order") or []

    # Step 1: Normalize legacy camelCase keys and id values in stored column_order
    # entries so the response is always snake_case for the frontend.
    column_order_mutated = False
    for _col in column_order:
        if not isinstance(_col, dict):
            continue
        if "columnName" in _col and "column_name" not in _col:
            _col["column_name"] = _col.pop("columnName")
            column_order_mutated = True
        legacy_id = _col.get("id")
        if legacy_id in LEGACY_SIM_COLUMN_ID_MAP:
            _col["id"] = LEGACY_SIM_COLUMN_ID_MAP[legacy_id]
            column_order_mutated = True
    if column_order_mutated:
        test_execution.execution_metadata["column_order"] = column_order
        changed = True

    # Step 2: Default columns + "Provider" flag
    preserved_tool_columns: list[dict[str, Any]] = []
    if not column_order or not test_execution.execution_metadata.get("Provider", False):
        previous_column_order = column_order
        if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
            default_columns = copy.deepcopy(DEFAULT_VOICE_SIM_COL)
        else:
            logger.info("Creating default column order for chat agent")
            default_columns = copy.deepcopy(DEFAULT_CHAT_SIM_COL)

        for eval_config in eval_configs:
            default_columns.append(
                build_eval_column(
                    eval_config,
                    organization_id=organization_id,
                    visible_template_ids=visible_template_ids,
                )
            )

        default_column_ids = {
            col.get("id")
            for col in default_columns
            if isinstance(col, dict) and col.get("id") is not None
        }
        for col in previous_column_order:
            if not isinstance(col, dict) or col.get("type") != "tool_evaluation":
                continue
            col_id = col.get("id")
            if col_id is not None and col_id in default_column_ids:
                continue
            preserved_tool_columns.append(col)
            if col_id is not None:
                default_column_ids.add(col_id)

        test_execution.execution_metadata["column_order"] = default_columns
        test_execution.execution_metadata["Provider"] = True
        column_order = default_columns
        changed = True

    # Step 3: Reconcile scenario columns
    lean_calls = (
        CallExecution.objects.filter(test_execution=test_execution)
        .order_by("created_at")
        .only("id", "call_metadata")
    )
    column_order, scenario_columns_changed = reconcile_scenario_column_order(
        scenarios=scenarios,
        call_executions=lean_calls,
        column_order=column_order,
    )
    if scenario_columns_changed:
        test_execution.execution_metadata["column_order"] = column_order
        changed = True

    if preserved_tool_columns:
        existing_ids = {
            col.get("id")
            for col in column_order
            if isinstance(col, dict) and col.get("id") is not None
        }
        appended_tool_columns = []
        for col in preserved_tool_columns:
            col_id = col.get("id")
            if col_id is not None and col_id in existing_ids:
                continue
            appended_tool_columns.append(col)
            if col_id is not None:
                existing_ids.add(col_id)
        if appended_tool_columns:
            column_order = [*column_order, *appended_tool_columns]
            test_execution.execution_metadata["column_order"] = column_order
            changed = True

    # Step 4: Reconcile evaluation columns
    column_order, eval_columns_changed = reconcile_eval_column_order(
        column_order=column_order,
        eval_configs=all_eval_configs,
        evaluated_eval_ids=evaluated_eval_ids,
        harness_eval_outputs=harness_eval_outputs,
        organization_id=organization_id,
        visible_template_ids=visible_template_ids,
    )
    if eval_columns_changed:
        test_execution.execution_metadata["column_order"] = column_order
        changed = True

    # Step 5: Collect any missing tool evaluation columns from call executions' evaluation_data
    if (
        test_execution.status == TestExecution.ExecutionStatus.COMPLETED
        and test_execution.run_test.enable_tool_evaluation
    ):
        existing_column_ids = {col.get("id") for col in column_order}
        existing_tool_column_names = {
            col.get("column_name") or col.get("columnName")
            for col in column_order
            if col.get("type") == "tool_evaluation"
        }

        missing_tool_columns = []
        for evaluation_data in (
            CallExecution.objects.filter(test_execution=test_execution)
            .order_by("created_at")
            .values_list("evaluation_data", flat=True)
        ):
            if (
                isinstance(evaluation_data, dict)
                and "tool_column_order" in evaluation_data
            ):
                tool_columns = evaluation_data.get("tool_column_order") or []
                for col in tool_columns:
                    col_id = col.get("id")
                    col_name = col.get("column_name") or col.get("columnName")
                    # Only add if this column ID doesn't exist and name doesn't exist
                    if (
                        col_id
                        and col_id not in existing_column_ids
                        and col_name not in existing_tool_column_names
                    ):
                        missing_tool_columns.append(col)
                        existing_column_ids.add(col_id)
                        existing_tool_column_names.add(col_name)

        if missing_tool_columns:
            column_order.extend(missing_tool_columns)
            test_execution.execution_metadata["column_order"] = column_order
            changed = True

    # Step 6: CSAT rename for overall_score
    csat_column_changed = False
    for col in column_order:
        if not isinstance(col, dict) or col.get("id") != "overall_score":
            continue
        if col.get("column_name") != "CSAT":
            col["column_name"] = "CSAT"
            csat_column_changed = True
        if col.get("visible") is not True:
            col["visible"] = True
            csat_column_changed = True
    if csat_column_changed:
        test_execution.execution_metadata["column_order"] = column_order
        changed = True

    # Step 7: Required voice system metric columns
    if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
        required_voice_columns = {
            "turn_count": {
                "column_name": "Turn Count",
                "id": "turn_count",
                "visible": True,
            },
            "agent_talk_percentage": {
                "column_name": "Agent Talk (%)",
                "id": "agent_talk_percentage",
                "visible": True,
            },
        }

        existing_by_id = {
            col.get("id"): col
            for col in column_order
            if isinstance(col, dict) and col.get("id")
        }

        did_update_columns = False

        for column_id, required_col in required_voice_columns.items():
            if column_id not in existing_by_id:
                column_order.append(copy.deepcopy(required_col))
                did_update_columns = True

        for col in column_order:
            if not isinstance(col, dict):
                continue
            existing_col_id = col.get("id")
            if existing_col_id not in required_voice_columns:
                continue

            if "columnName" in col and "column_name" not in col:
                col["column_name"] = col.pop("columnName")
                did_update_columns = True

            required_col = required_voice_columns[existing_col_id]
            required_name = required_col["column_name"]
            if col.get("column_name") != required_name:
                col["column_name"] = required_name
                did_update_columns = True

            if col.get("visible") is False:
                col["visible"] = True
                did_update_columns = True

        if did_update_columns:
            test_execution.execution_metadata["column_order"] = column_order
            changed = True

    return changed


def visible_transcripts_prefetch(lookup: str = "transcripts") -> Prefetch:
    """Prefetch non-unknown CallTranscript rows with speaker annotations."""
    from simulate.models import CallTranscript
    from simulate.selectors.call_transcripts import with_speakers

    return Prefetch(
        lookup,
        queryset=with_speakers(
            CallTranscript.objects.exclude(
                speaker_role=CallTranscript.SpeakerRole.UNKNOWN
            )
        ),
        to_attr="visible_transcripts",
    )


def build_call_detail_page_context(
    call_executions: Iterable[Any],
    *,
    is_replay: bool = False,
    include_row_session_ids: bool = True,
    include_snapshots: bool = True,
) -> dict[str, Any]:
    """Batch-load page-level context maps for ``CallExecutionDetailSerializer``.

    Loads Row/Column/Cell data, rerun snapshots, active ScenarioGraphs, and
    optionally ``row_session_id_map`` in a fixed number of queries per page.
    """
    from simulate.models.scenario_graph import ScenarioGraph
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.utils.owned_relations import owned_call_scenario_map

    calls = [ce for ce in (call_executions or ()) if ce is not None]

    row_ids: set[str] = set()
    call_ids: list[str] = []
    for call_execution in calls:
        ce_id = getattr(call_execution, "id", None)
        if ce_id is not None:
            call_ids.append(str(ce_id))
        row_id = getattr(call_execution, "row_id", None)
        if (
            not row_id
            and hasattr(call_execution, "call_metadata")
            and isinstance(call_execution.call_metadata, dict)
        ):
            row_id = call_execution.call_metadata.get("row_id")
        if row_id:
            row_ids.add(str(row_id))

    row_session_id_map: dict[str, Any] = {}
    rows_map: dict[str, Any] = {}
    columns_by_dataset: dict[str, list[Any]] = {}
    cells_by_row: dict[str, dict[str, Any]] = {}
    if row_ids:
        rows_qs = Row.all_objects.filter(id__in=row_ids).select_related("dataset")
        for row in rows_qs:
            r_id = str(row.id)
            rows_map[r_id] = row
            if include_row_session_ids:
                baseline_id = resolve_baseline_id(row.metadata, is_replay=is_replay)
                if baseline_id:
                    row_session_id_map[r_id] = baseline_id

        all_column_ids: set[Any] = set()
        dataset_ids_seen: set[Any] = set()
        for row in rows_map.values():
            if row.dataset and row.dataset.id not in dataset_ids_seen:
                dataset_ids_seen.add(row.dataset.id)
                all_column_ids.update(row.dataset.column_order or [])

        columns_map = (
            {
                str(col.id): col
                for col in Column.all_objects.filter(id__in=list(all_column_ids))
            }
            if all_column_ids
            else {}
        )
        for row in rows_map.values():
            if row.dataset:
                ds_id = str(row.dataset.id)
                if ds_id not in columns_by_dataset:
                    columns_by_dataset[ds_id] = [
                        columns_map[str(cid)]
                        for cid in (row.dataset.column_order or [])
                        if str(cid) in columns_map
                    ]

        cells_qs = Cell.all_objects.filter(row_id__in=list(row_ids))
        for cell in cells_qs:
            r_id = str(cell.row_id)
            c_id = str(cell.column_id)
            if r_id not in cells_by_row:
                cells_by_row[r_id] = {}
            cells_by_row[r_id].setdefault(c_id, cell)

    snapshots_by_call: dict[str, list[Any]] = {}
    if include_snapshots and call_ids:
        snapshots_qs = (
            CallExecutionSnapshot.objects.filter(
                call_execution_id__in=call_ids,
                rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            )
            .select_related("call_execution")
            .order_by("-snapshot_timestamp")
        )
        for snapshot in snapshots_qs:
            ce_id = str(snapshot.call_execution_id)
            if ce_id not in snapshots_by_call:
                snapshots_by_call[ce_id] = []
            snapshots_by_call[ce_id].append(snapshot)

    # Each call's scenario, read once for the page and only where the
    # scenario belongs to the call's own run tenant; a call without an entry
    # serves no scenario. Graphs are read only for those scenarios.
    owned_call_scenarios = owned_call_scenario_map(call_ids)
    scenario_ids: set[str] = {entry["id"] for entry in owned_call_scenarios.values()}
    scenario_graphs_by_scenario: dict[str, Any] = dict.fromkeys(scenario_ids)
    if scenario_ids:
        for graph in ScenarioGraph.objects.filter(
            scenario_id__in=list(scenario_ids),
            organization_id=F("scenario__organization_id"),
            is_active=True,
        ).order_by("scenario_id", "-created_at"):
            sid = str(graph.scenario_id)
            if scenario_graphs_by_scenario.get(sid) is None:
                scenario_graphs_by_scenario[sid] = graph

    context: dict[str, Any] = {
        "rows_map": rows_map,
        "columns_by_dataset": columns_by_dataset,
        "cells_by_row": cells_by_row,
        "snapshots_by_call": snapshots_by_call,
        "scenario_graphs_by_scenario": scenario_graphs_by_scenario,
        "owned_call_scenarios": owned_call_scenarios,
    }
    if include_row_session_ids:
        context["row_session_id_map"] = row_session_id_map
    return context
