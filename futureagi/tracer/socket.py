import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import numpy as np
import structlog
from channels.db import database_sync_to_async
from dateutil.relativedelta import relativedelta
from django.db import connection

from sockets.consumer import DataConsumer
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.utils.filters import FilterEngine, normalize_filter_item
from tracer.utils.workspace_scope import project_for_member

# from tracer.models.observation_span import ObservationSpan

logger = structlog.get_logger(__name__)


def _as_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _format_utc_timestamp(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_timestamp(value: str) -> datetime:
    normalized = value[:-1] if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


class GraphDataConsumer(DataConsumer):
    async def receive_json(self, content):
        if self._socket_closed():
            return
        if not await self._guard.ensure_live(inbound=True):
            return
        self.project_id = content.get("projectId")
        self.filters = content.get("filters", [])
        self.interval = content.get("interval", "hour")
        self.property = content.get("property", "")
        self.graph = content.get("graph", "")
        self.eval_id = (
            content.get("evalIds", [""])[0]
            if len(content.get("evalIds", [""])) > 0
            else ""
        )

        if not self.project_id:
            await self.close()
            return

        eval_ids = self._requested_eval_ids(content)
        if _as_uuid(self.project_id) is None:
            await self._refuse_frame("project")
            return
        if any(_as_uuid(eval_id) is None for eval_id in eval_ids):
            await self._refuse_frame("evaluation")
            return

        if self.scope.get("auth_scope") is not None:
            if not await self._authorize_saml_frame():
                return

        # Every session, SAML or not, reads only a project it may open.
        if not await self._authorize_frame(eval_ids):
            return
        if self._socket_closed():
            return

        await self.send_metrics_data()

    def _requested_eval_ids(self, content):
        requested = content.get("evalIds")
        values = requested if isinstance(requested, list) else [self.eval_id]
        return [value for value in values if value]

    async def _authorize_frame(self, eval_ids):
        project = await self._member_project(_as_uuid(self.project_id))
        if project is None:
            await self._refuse_frame("project")
            return False
        wanted = {_as_uuid(eval_id) for eval_id in eval_ids}
        if wanted and not await self._project_evals(project.id, wanted):
            await self._refuse_frame("evaluation")
            return False
        self.project_id = str(project.id)
        if self.eval_id:
            self.eval_id = str(_as_uuid(self.eval_id))
        return True

    @database_sync_to_async
    def _member_project(self, project_id):
        return project_for_member(
            self.user,
            self.organization_id,
            project_id,
            workspace_id=self.workspace_id,
        )

    @database_sync_to_async
    def _project_evals(self, project_id, eval_ids):
        found = CustomEvalConfig.no_workspace_objects.filter(
            id__in=eval_ids, project_id=project_id, deleted=False
        ).values_list("id", flat=True)
        return set(found) == set(eval_ids)

    async def _refuse_frame(self, requested_resource):
        logger.warning(
            "graph_frame_refused",
            requested_resource=requested_resource,
            transport="websocket",
        )
        await self.close(code=4003)

    async def _authorize_saml_frame(self):
        bound_org = self.scope["auth_scope"].org_id
        project = await self._saml_project(self.project_id, bound_org)
        if project is None:
            await self._deny_saml_scope("project")
            return False
        if self.eval_id and not await self._saml_eval(self.eval_id, bound_org):
            await self._deny_saml_scope("evaluation")
            return False
        self.project_id = str(project.id)
        return True

    @database_sync_to_async
    def _saml_project(self, project_id, bound_org):
        return (
            Project.objects.filter(id=project_id, organization_id=bound_org)
            .only("id")
            .first()
        )

    @database_sync_to_async
    def _saml_eval(self, eval_id, bound_org):
        return CustomEvalConfig.objects.filter(
            id=eval_id, project__organization_id=bound_org
        ).exists()

    async def _deny_saml_scope(self, requested_resource):
        import structlog

        structlog.get_logger("saml2_auth.security").warning(
            "saml_scope_conflict",
            requested_resource=requested_resource,
            transport="websocket",
        )
        await self.close(code=4003)

    async def _send_if_open(self, payload):
        if self._socket_closed():
            return
        if getattr(self, "scope", None) is not None:
            if not await self._guard.ensure_live(inbound=False):
                return
            if self._socket_closed():
                return
        await self.send_json(payload)

    async def send_metrics_data(self):
        if self._socket_closed():
            return
        if self.graph == "trace":
            await self.send_evaluation_data()
        elif self.graph == "charts":
            for step in (
                self.send_traffic_data,
                self.send_latency_data,
                self.send_cost_data,
                self.send_tokens_data,
                self.send_evaluation_data,
            ):
                if self._socket_closed():
                    return
                await step()

    async def generate_complete_timeline(self, data, value_key):
        # Determine the start and end range based on filters
        start_time, end_time = None, None
        for filter_item in self.filters:
            filter_config = filter_item.get("filter_config", {})
            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            if (
                filter_type == "datetime"
                and filter_op == "between"
                and isinstance(filter_value, list)
                and len(filter_value) == 2
            ):
                start_time, end_time = filter_value

        if not start_time or not end_time:
            return data

        start_time = datetime.strptime(start_time, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            minute=0, second=0
        )
        end_time = datetime.strptime(end_time, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            minute=0, second=0
        )

        if self.interval == "week":
            start_time -= timedelta(days=start_time.weekday())
            end_time -= timedelta(days=end_time.weekday())

        if self.interval == "month":
            start_time = start_time.replace(day=1)
            end_time = (end_time.replace(day=1) + relativedelta(months=1)) - timedelta(
                days=1
            )

        if self.interval != "hour":
            start_time = start_time.replace(hour=0)
            end_time = end_time.replace(hour=0)

        # Determine the interval step
        interval_map = {
            "hour": timedelta(hours=1),
            "day": timedelta(days=1),
            "week": timedelta(weeks=1),
            "month": relativedelta(months=1),
        }
        step = interval_map.get(self.interval)  # Default to daily if unknown

        # Create a dict for easy lookup, normalizing timestamps
        existing_data = {
            _parse_utc_timestamp(entry["timestamp"])
            .replace(minute=0, second=0, microsecond=0)
            .strftime("%Y-%m-%dT%H:%M:%SZ"): entry[value_key]
            for entry in data
        }

        # Generate full timeline
        filled_data = []
        current_time = start_time
        while current_time <= end_time:
            timestamp_str = current_time.strftime("%Y-%m-%dT%H:00:00Z")
            filled_data.append(
                {
                    "timestamp": timestamp_str,
                    value_key: existing_data.get(
                        timestamp_str, 0
                    ),  # Use existing value or default to 0
                }
            )
            current_time += step

        return filled_data

    async def handle_filters(self):
        query = ""
        params = []
        for filter_item in self.filters:
            filter_item.get("column_id")
            filter_config = filter_item.get("filter_config", {})
            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            if (
                filter_type == "datetime"
                and filter_op == "between"
                and isinstance(filter_value, list)
                and len(filter_value) == 2
            ):
                query += " AND time_bucket BETWEEN %s AND %s"
                params.extend(filter_value)

        return query, params

    async def send_traffic_data(self):
        if self.interval not in ["hour", "day", "week", "month"]:
            raise ValueError("Invalid interval")

        # Define filters for the query
        filters = {"project_id": self.project_id}

        # Define the keys expected in the response
        keys = ["timestamp", "traffic"]

        # Fetch traffic data
        traffic_data = await self.fetch_data(self.interval, keys, filters)

        # Fill missing timestamps if necessary
        traffic_data = await self.generate_complete_timeline(traffic_data, "traffic")

        # Send data as JSON
        await self._send_if_open(
            {
                "project_id": self.project_id,
                "interval": self.interval,
                "system_metrics": {"traffic": traffic_data},
            }
        )

    async def send_latency_data(self):
        if self.interval not in ["hour", "day", "week", "month"]:
            raise ValueError("Invalid interval")

        # Define filters for the query
        filters = {"project_id": self.project_id}

        latency_data = await self.fetch_data(
            self.interval, ["timestamp", "latency"], filters
        )
        latency_data = await self.generate_complete_timeline(latency_data, "latency")

        await self._send_if_open(
            {
                "project_id": self.project_id,
                "interval": self.interval,
                "system_metrics": {"latency": latency_data},
            }
        )

    async def send_cost_data(self):
        if self.interval not in ["hour", "day", "week", "month"]:
            raise ValueError("Invalid interval")

        # Define filters for the query
        filters = {"project_id": self.project_id}

        cost_data = await self.fetch_data(self.interval, ["timestamp", "cost"], filters)
        cost_data = await self.generate_complete_timeline(cost_data, "cost")

        await self._send_if_open(
            {
                "project_id": self.project_id,
                "interval": self.interval,
                "system_metrics": {"cost": cost_data},
            }
        )

    async def send_tokens_data(self):
        if self.interval not in ["hour", "day", "week", "month"]:
            raise ValueError("Invalid interval")

        # Define filters for the query
        filters = {"project_id": self.project_id}

        tokens_data = await self.fetch_data(
            self.interval, ["timestamp", "tokens"], filters
        )
        tokens_data = await self.generate_complete_timeline(tokens_data, "tokens")

        await self._send_if_open(
            {
                "project_id": self.project_id,
                "interval": self.interval,
                "system_metrics": {"tokens": tokens_data},
            }
        )

    def _created_at_bounds(self):
        """Return the caller's created_at predicates and the other filters.

        The predicates are built once, by the same FilterEngine code as the
        rest of the outer WHERE, as one SQL fragment on ``os.created_at`` with
        its parameters. Every created_at filter keeps its own operator, so
        strict and inclusive endpoints stay as sent. The fragment is empty
        when no created_at filter was sent.
        """
        created_at, other_filters = [], []
        for filter_item in self.filters or []:
            if normalize_filter_item(filter_item)["column_id"] == "created_at":
                created_at.append(filter_item)
            else:
                other_filters.append(filter_item)
        sql, params = FilterEngine.get_sql_filter_conditions_for_system_metrics(
            created_at, ""
        )
        return sql, params, other_filters

    async def send_evaluation_data(self):
        trunc_map = {
            "hour": "DATE_TRUNC('hour', os.created_at)",
            "day": "DATE_TRUNC('day', os.created_at)",
            "week": "DATE_TRUNC('week', os.created_at)",
            "month": "DATE_TRUNC('month', os.created_at)",
        }
        # The CTEs read spans by project. The caller's created_at predicates
        # are built once and added to each CTE and to the outer WHERE; the
        # outer WHERE applied them before, so results do not change.
        bound_sql, bound_params, other_filters = self._created_at_bounds()
        query = f"""
            WITH eval_configs AS (
            SELECT DISTINCT custom_eval_config_id
            FROM tracer_eval_logger
            WHERE observation_span_id IN (
                SELECT id
                FROM tracer_observation_span os
                WHERE project_id = %s{bound_sql}
            )
        ),
        eval_metrics AS (
            SELECT
                observation_span_id,
                custom_eval_config_id,
                ROUND(cast(AVG(output_float) * 100 as numeric), 2) AS float_score,
                ROUND(AVG(
                    CASE
                        WHEN output_bool = TRUE THEN 100
                        WHEN output_bool = FALSE THEN 0
                        ELSE NULL
                    END
                ), 2) AS bool_score
            FROM tracer_eval_logger
            WHERE observation_span_id IN (
                SELECT id
                FROM tracer_observation_span os
                WHERE project_id = %s{bound_sql}
            )
            AND (output_str IS NULL OR output_str != 'ERROR')
            GROUP BY observation_span_id, custom_eval_config_id
        ),
        distinct_str_values AS (
            SELECT DISTINCT jsonb_array_elements_text(output_str_list) AS value
            FROM tracer_eval_logger
            WHERE observation_span_id IN (
                SELECT id
                FROM tracer_observation_span os
                WHERE project_id = %s{bound_sql}
            )
            AND output_str_list IS NOT NULL
        ),
        str_list_avg AS (
            SELECT
                el.observation_span_id,
                el.custom_eval_config_id,
                dsv.value,
                ROUND(AVG(
                    CASE
                        WHEN el.output_str_list @> jsonb_build_array(dsv.value) THEN 100
                        ELSE 0
                    END
                ), 2) AS avg_score
            FROM tracer_eval_logger el
            JOIN tracer_observation_span os ON el.observation_span_id = os.id
            JOIN distinct_str_values dsv ON el.output_str_list @> jsonb_build_array(dsv.value)
            WHERE os.project_id = %s{bound_sql}
            GROUP BY el.observation_span_id, el.custom_eval_config_id, dsv.value
        ),
        str_list_scores AS (
            SELECT
                observation_span_id,
                custom_eval_config_id,
                jsonb_object_agg(value, jsonb_build_object('score', avg_score)) AS str_list_score
            FROM str_list_avg
            GROUP BY observation_span_id, custom_eval_config_id
        )
        SELECT
            {trunc_map[self.interval]} as timestamp,
            coalesce(em.custom_eval_config_id, sls.custom_eval_config_id) as config_id,
            jsonb_object_agg(
                'metric_' || COALESCE(em.custom_eval_config_id, sls.custom_eval_config_id),
                COALESCE(
                    CASE
                        WHEN em.float_score IS NOT NULL THEN jsonb_build_object('score', em.float_score)
                        WHEN em.bool_score IS NOT NULL THEN jsonb_build_object('score', em.bool_score)
                        WHEN sls.str_list_score IS NOT NULL THEN sls.str_list_score
                        ELSE jsonb_build_object('score', 0.0)
                    END,
                    jsonb_build_object('score', 0.0)
                )
            ) AS metrics,
            tcec.name
            {",t.id AS id_trace" if self.graph == "trace" else ""}
            {",os.id AS id_span" if self.graph == "span" else ""}
        FROM tracer_observation_span os
        JOIN tracer_trace t ON os.trace_id = t.id
        LEFT JOIN eval_metrics em ON os.id = em.observation_span_id
        LEFT JOIN str_list_scores sls ON os.id = sls.observation_span_id
        JOIN tracer_custom_eval_config tcec ON COALESCE(em.custom_eval_config_id, sls.custom_eval_config_id) = tcec.id
        WHERE os.project_id = %s{bound_sql}
        """

        query, system_params = (
            FilterEngine.get_sql_filter_conditions_for_system_metrics(
                other_filters, query
            )
        )
        query, eval_params, having, having_params = (
            FilterEngine.get_sql_filter_conditions_for_eval_metrics(self.filters, query)
        )
        query += f"""
        GROUP BY timestamp, config_id, tcec.name{", id_trace" if self.graph == "trace" else ""}{", id_span" if self.graph == "span" else ""}{";" if not having else " " + having}"""

        # Parameters follow placeholder order in the SQL text: the project id
        # and created_at values of each CTE and of the outer WHERE, then the
        # other WHERE filter values, then HAVING values.
        span_params = [self.project_id, *bound_params]
        params = span_params * 5 + system_params + eval_params + having_params
        rows = await self.fetch_raw_data(query, params)

        if self.eval_id:
            # Use parameterized query to prevent SQL injection.
            # The eval_id comes from the WebSocket message and must not be
            # interpolated directly into the SQL string. The name is read
            # only from this project, within the socket's organization.
            name_q = """SELECT tcec.name
                        FROM tracer_custom_eval_config tcec
                        JOIN tracer_project tp ON tp.id = tcec.project_id
                        WHERE tcec.id = %s
                        AND tcec.project_id = %s
                        AND tp.organization_id = %s
                        AND tcec.deleted = FALSE;"""
            selected_name = await self.fetch_raw_data(
                name_q, [self.eval_id, self.project_id, self.organization_id]
            )

        evaluations = {}

        primary_traffic = None
        if hasattr(self, "graph") and self.graph in ["trace", "span"]:
            primary_traffic = await self.get_primary_data()

        for row in rows:
            if self.graph == "trace" or self.graph == "span":
                timestamp, config_id, metrics, name, _ = row
            else:
                timestamp, config_id, metrics, name = row
            config_id_str = str(config_id)

            if self.eval_id and config_id_str != self.eval_id:
                continue

            if config_id_str not in evaluations:
                evaluations[config_id_str] = {"name": name, "data": []}

            metric_score = json.loads(metrics).get(f"metric_{config_id}")

            if "score" in metric_score:
                if not evaluations[config_id_str]["data"]:
                    evaluations[config_id_str]["data"].append(
                        {"name": name, "value": []}
                    )

                value_entry = {
                    "timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%S"),
                    "value": metric_score["score"],
                }

                evaluations[config_id_str]["data"][0]["value"].append(value_entry)
            else:
                data_entries = cast(
                    list[dict[str, Any]], evaluations[config_id_str]["data"]
                )
                for choice_name, value in metric_score.items():
                    value_entry = {
                        "timestamp": _format_utc_timestamp(timestamp),
                        "value": value.get("score"),
                    }

                    choice_entry = next(
                        (
                            entry
                            for entry in data_entries
                            if entry["name"] == choice_name
                        ),
                        None,
                    )
                    if choice_entry is None:
                        data_entries.append(
                            {"name": choice_name, "value": [value_entry]}
                        )
                    else:
                        choice_entry["value"].append(value_entry)

        if self.eval_id and self.eval_id not in evaluations:
            evaluations[self.eval_id] = {
                "name": "",
                "data": [
                    {
                        "name": selected_name[0][0] if selected_name else "",
                        "value": [],
                    }
                ],
            }

        if self.property:
            for _config_id, eval_data in evaluations.items():
                for item in eval_data["data"]:
                    all_values = [
                        entry["value"]
                        for entry in item["value"]
                        if entry["value"] is not None
                    ]

                    total_count = max(len(all_values), 1)
                    empty_count = sum(1 for v in all_values if v == 0)

                    property_calculations = {
                        "count": lambda tc=total_count: tc,
                        "percentile empty": lambda ec=empty_count, tc=total_count: (
                            round((ec / tc * 100), 2) if tc > 0 else 0
                        ),
                        "sum": lambda av=all_values: sum(av) if av else 0,
                        "average": lambda av=all_values, tc=total_count: (
                            round(sum(av) / tc, 2) if av else 0
                        ),
                        "standard deviation": lambda av=all_values: (
                            round(np.std(av), 2) if av else 0
                        ),
                        "p50": lambda av=all_values: (
                            round(np.median(av), 2) if av else 0
                        ),
                        "p75": lambda av=all_values: (
                            round(np.quantile(av, q=0.75), 2) if av else 0
                        ),
                        "p95": lambda av=all_values: (
                            round(np.quantile(av, q=0.95), 2) if av else 0
                        ),
                    }

                    computed_value = property_calculations.get(
                        self.property.lower(), lambda: 0
                    )()

                    for entry in item["value"]:
                        entry["value"] = computed_value

        for _config_id, eval_data in evaluations.items():
            for item in eval_data["data"]:
                item["value"] = await self.generate_complete_timeline(
                    item["value"], "value"
                )

        for _config_id, eval_data in evaluations.items():
            for item in eval_data["data"]:
                for entry in item["value"]:
                    value_entry_timestamp = entry["timestamp"]

                    if primary_traffic is not None:
                        matching_traffic = next(
                            (
                                t
                                for t in primary_traffic
                                if t["timestamp"] == value_entry_timestamp
                            ),
                            {"value": 0},
                        )
                        entry["primary_traffic"] = matching_traffic["value"]

        await self._send_if_open(
            {"type": "evaluations", "project_id": self.project_id, "data": evaluations}
        )

    async def get_primary_data(self):
        # Note: self.interval is validated against a whitelist in the callers
        # (send_traffic_data, etc.) so it is safe to interpolate here.
        # All user-supplied filter values use parameterized queries below.
        base_primary_query = f"""WITH truncated_eval_loggers AS (
                                    SELECT
                                        date_trunc('{self.interval}', tracer_eval_logger.created_at) AS interval,
                                        tracer_eval_logger.id
                                    FROM tracer_eval_logger
                                    JOIN tracer_trace ON tracer_eval_logger.trace_id = tracer_trace.id
                                    JOIN tracer_observation_span ON tracer_eval_logger.observation_span_id = tracer_observation_span.id
                                """
        condition = "WHERE tracer_trace.project_id = %s"
        params = [self.project_id]
        trace_id = None

        created_at_condition = ""
        if self.filters:
            for filter in self.filters:
                if filter.get("column_id") == "trace_id":
                    filter_config = filter.get("filter_config", {})
                    trace_id = filter_config.get("filter_value")
                    if trace_id:
                        try:
                            str(uuid.UUID(trace_id))
                        except ValueError:
                            continue
                        # Use parameterized query instead of string interpolation
                        condition += " AND tracer_eval_logger.trace_id = %s"
                        params.append(trace_id)
                elif filter.get("column_id") == "created_at":
                    filter_config = filter.get("filter_config", {})
                    start_date = filter_config.get("start_date")
                    end_date = filter_config.get("end_date")
                    if start_date and end_date:
                        # Use parameterized query instead of string interpolation
                        created_at_condition = (
                            "AND tracer_eval_logger.created_at BETWEEN %s AND %s"
                        )
                        params.extend([start_date, end_date])
                    break
        primary_data_q = (
            base_primary_query
            + condition
            + " "
            + created_at_condition
            + ")"
            + """
                            SELECT interval,
                                COUNT(id) AS log_count
                            FROM truncated_eval_loggers
                            GROUP BY interval
                            ORDER BY interval;"""
        )
        primary_traffic = await self.fetch_raw_data(
            primary_data_q, params if params else None
        )

        formatted_traffic = []
        for row in primary_traffic:
            timestamp, log_count = row
            formatted_traffic.append(
                {
                    "timestamp": _format_utc_timestamp(timestamp),
                    "value": log_count,
                }
            )

        return formatted_traffic

    @database_sync_to_async
    def fetch_data(self, interval, keys, filters):
        trunc_map = {
            "hour": "DATE_TRUNC('hour', created_at)",
            "day": "DATE_TRUNC('day', created_at)",
            "week": "DATE_TRUNC('week', created_at)",
            "month": "DATE_TRUNC('month', created_at)",
        }

        if interval not in trunc_map:
            raise ValueError("Invalid interval")

        # Map available columns to their respective names in the query
        column_map = {
            "timestamp": trunc_map[interval],
            "traffic": "COUNT(id)",
            "latency": "AVG(latency_ms)",
            "tokens": "SUM(total_tokens)",
            "cost": "SUM(prompt_tokens * 0.00000015 + completion_tokens * 0.0000006)",
        }

        # Select only the required columns
        selected_columns = [column_map[key] for key in keys if key in column_map]
        if not selected_columns:
            raise ValueError("Invalid keys provided")

        query = f"""
                SELECT {", ".join(selected_columns)}
                FROM tracer_observation_span
                WHERE project_id = %s
            """

        if keys[1] == "latency":
            query += """
            AND parent_span_id IS NULL"""

        query += f"""
            GROUP BY {column_map["timestamp"]}
            ORDER BY {column_map["timestamp"]};
        """
        params = [filters.get("project_id")]

        with connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()

        return [
            {
                keys[i]: (
                    _format_utc_timestamp(row[i])
                    if isinstance(row[i], datetime)
                    else float(row[i])
                    if isinstance(row[i], Decimal)
                    else row[i]
                )
                for i in range(len(keys))
            }
            for row in rows
        ]

    @database_sync_to_async
    def fetch_raw_data(self, query, params=None):
        with connection.cursor() as cursor:
            if params:
                cursor.execute(query, params)
            else:
                cursor.execute(query)
            rows = cursor.fetchall()
        return rows
