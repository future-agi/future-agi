import math
import re
from typing import Any

from model_hub.utils.constant import journey_operator_map
from tfc.utils.clickhouse import ClickHouseClientSingleton
from tfc.utils.functions import add_one_day_in_date
from tfc.utils.types import Environments

# Metric ids are UUIDs; performance metric filters carry one in ``key_id``.
_METRIC_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class PerformanceFilterError(ValueError):
    """A request filter could not be turned into a query and was refused."""


def _metric_key(metric_id, suffix):
    return f"metric_{metric_id}_{suffix}"


def _scalar_list(values):
    """Return filter values as a list of scalars, which bind as an array."""
    if not isinstance(values, list):
        raise PerformanceFilterError("Filter values must be a list.")
    for value in values:
        if not isinstance(value, (str, int, float)):
            raise PerformanceFilterError("Filter values must be strings or numbers.")
    return list(values)


def _numeric_operand(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PerformanceFilterError("Filter value must be a number.") from exc
    if not math.isfinite(result):
        raise PerformanceFilterError("Filter value must be a number.")
    return result


def _is_metric_id(value):
    return isinstance(value, str) and bool(_METRIC_ID_PATTERN.fullmatch(value))


def _eval_value(key_param):
    """``EvalResults`` value for the key held in parameter ``key_param``."""
    key = f"%({key_param})s"
    return f"arrayElement(EvalResults.Value, indexOf(EvalResults.Key, {key}))"


def _filter_clause(index, filter_spec, metric_id, params):
    """Build one filter clause; request values are passed as parameters.

    Parameter names come from the filter position only. The operator comes
    from the fixed ``journey_operator_map``.
    """
    filter_type = filter_spec["type"]
    filter_data_type = filter_spec["datatype"]
    filter_value = filter_spec["values"]
    filter_key_id = filter_spec["key_id"]
    filter_operator = journey_operator_map.get(filter_spec["operator"])
    if filter_operator is None:
        raise PerformanceFilterError("Filter operator is not supported.")

    key_param = f"filter_{index}_key"
    value_param = f"filter_{index}_value"

    if filter_type == "property":
        params[key_param] = filter_spec["key"]
        key_value = _eval_value(key_param)
        if filter_data_type == "string":
            params[value_param] = _scalar_list(filter_value)
            return (
                "arrayElement(Features.Value, indexOf(Features.Key, 'conversation_id'))"
                " IN (SELECT DISTINCT arrayElement(Features.Value,"
                " indexOf(Features.Key, 'conversation_id')) AS conv_id FROM events"
                f" WHERE hasAll(splitByString(';',{key_value}),%({value_param})s)"
                " AND NOT has(Features.Key, 'node_id') AND deleted = 0)"
            )
        params[value_param] = _numeric_operand(filter_value[0])
        return f"toFloat32({key_value}) {filter_operator} %({value_param})s"

    if filter_type == "performanceMetric":
        if filter_value[0] == "":
            return ""
        if not _is_metric_id(filter_key_id):
            raise PerformanceFilterError(
                "Performance metric filter key_id must be a metric id."
            )
        metric_score = _numeric_operand(filter_value[0]) / 10
        # Callers have always seen the scaled value written back into the list.
        filter_value[0] = str(metric_score)
        params[key_param] = _metric_key(filter_key_id, "score")
        params[value_param] = metric_score
        metric_value = _eval_value(key_param)
        return (
            f"if(isNotNull({metric_value}) AND {metric_value} != '',"
            f" toFloat32({metric_value}), 0) {filter_operator} %({value_param})s"
        )

    if filter_type == "performanceTag":
        params[key_param] = _metric_key(metric_id, "tags")
        params[value_param] = _scalar_list(filter_value)
        tags_value = _eval_value(key_param)
        return f"hasAll(splitByString(';',{tags_value}),%({value_param})s)"

    return ""


def _event_filter_query(
    org_id, model_id, dataset, filters, start_date, end_date, metric_id, params
):
    """Return the shared ``AND (...)`` filter text and fill ``params``.

    Every request-derived value is passed as a parameter.
    """
    params.update(
        {
            "model_id": str(model_id),
            "org_id": str(org_id),
            "version": dataset["version"],
            "environment": Environments.convert_to_type(dataset["environment"]),
            "start_date": start_date,
            "filter_end_date": add_one_day_in_date(end_date),
        }
    )
    prep_filters = [
        " AIModel = %(model_id)s ",
        " OrgID = %(org_id)s ",
        " ModelVersion = %(version)s ",
        " Environment = %(environment)s ",
        " EventDateTime BETWEEN %(start_date)s AND %(filter_end_date)s ",
        " deleted = 0 ",
    ]
    for index, filter_spec in enumerate(filters):
        clause = _filter_clause(index, filter_spec, metric_id, params)
        if clause.strip() != "":
            prep_filters.append(clause)
    return " AND " + "(" + " ) AND ( ".join(prep_filters) + ")"


def calculate_performance_details(
    org_id,
    model_id,
    dataset,
    filters,
    start_date,
    end_date,
    offset=None,
    limit=10,
    unpaginated=False,
):
    metric_id = dataset["metric_id"]

    params: dict[str, Any] = {}
    filter_query = _event_filter_query(
        org_id, model_id, dataset, filters, start_date, end_date, metric_id, params
    )
    params.update(
        {
            "end_date": end_date,
            "metric_score_key": _metric_key(metric_id, "score"),
            "metric_explanation_key": _metric_key(metric_id, "explanation"),
            "metric_tags_key": _metric_key(metric_id, "tags"),
        }
    )

    limit_query = ""
    offset_query = ""

    if unpaginated is False:
        limit_query = f"LIMIT {int(limit) + 1}"
        offset_query = f"OFFSET {int(offset or 0)}"

    metric_type_filter = " AND  has(Features.Key, 'node_id') "

    # if metric.metric_type == Metric.MetricTypes.STEPWISE_MODEL_INFERENCE:
    #     metric_type_filter = " AND  has(Features.Key, 'node_id') "

    # if metric.metric_type == Metric.MetricTypes.WHOLE_USER_OUTPUT:
    #     metric_type_filter = " AND NOT has(Features.Key, 'node_id') "

    order_query = ""
    # if orderOption == "latest":
    #     order_query = "ORDER BY EventDateTime DESC"
    # elif orderOption == "earliest":
    #     order_query = "ORDER BY EventDateTime ASC"
    # elif orderOption == "lowestScore":
    #     order_query = "ORDER BY metric_score ASC"
    # elif orderOption == "highestScore":
    #     order_query = "ORDER BY metric_score DESC"
    # else:
    #     order_query = "ORDER BY EventDateTime DESC"
    #     limit_query = "LIMIT 10000"

    final_query = ""
    # if metric == "accuracy":
    final_query = f"""
            WITH
                arrayElement(EvalResults.Value, indexOf(EvalResults.Key, %(metric_score_key)s)) AS raw_metric_score
            SELECT
                UUID,
                EventDateTime,
                if(isNotNull(raw_metric_score) AND raw_metric_score != '', toFloat32(raw_metric_score), 0) AS metric_score,
                arrayElement(EvalResults.Value, indexOf(EvalResults.Key, %(metric_explanation_key)s)) AS metric_explanation,
                arrayElement(Features.Value, indexOf(Features.Key, 'node_id')) AS input_node_id,
                arrayElement(PredictionLabel.Value, indexOf(PredictionLabel.Key, 'node_id')) AS output_node_id,
                arrayElement(EvalResults.Value, indexOf(EvalResults.Key, %(metric_tags_key)s)) AS metric_tags,
                arrayElement(Features.Value, indexOf(Features.Key, 'conversation_id')) AS conversation_id
            FROM events
            WHERE EventDateTime BETWEEN %(start_date)s AND %(end_date)s
                {filter_query}
                {metric_type_filter}
                AND deleted=0
            {order_query}
            {limit_query}
            {offset_query}
        """

    clickhouse_client = ClickHouseClientSingleton()  # Your ClickHouse client class
    results = clickhouse_client.execute_read(final_query, params)
    return results


def get_comparison_sign(desc):
    if desc == "equalTo":
        return " = "
    if desc == "notEqualTo":
        return " != "
    if desc == "greaterThan":
        return " > "
    if desc == "lessThan":
        return " < "
    if desc == "greaterThanEqualTo":
        return " >= "
    if desc == "lessThanEqualTo":
        return " <= "


def get_conversion_function(val_type):
    if val_type == "number":
        return "toFloat32"

    if val_type == "string":
        return "toString"


def get_performance_details_query(
    org_id, model_id, dataset, filters, agg_by, start_date, end_date
):
    metricId = dataset["metric_id"]

    params: dict[str, Any] = {}
    filter_query = _event_filter_query(
        org_id, model_id, dataset, filters, start_date, end_date, metricId, params
    )
    params.update(
        {
            "end_date": end_date,
            "agg_by": agg_by,
            "metric_score_key": _metric_key(metricId, "score"),
        }
    )

    final_query = f"""
        WITH
            toDateTime(%(start_date)s) AS start_date,
            toDateTime(%(end_date)s) AS end_date,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(start_date)
                WHEN %(agg_by)s = 'daily' THEN toDate(start_date)
                WHEN %(agg_by)s = 'weekly' THEN toStartOfWeek(toDate(start_date))
                WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(start_date)
            END AS interval_start,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(end_date)
                WHEN %(agg_by)s = 'daily' THEN toDate(end_date)
                WHEN %(agg_by)s = 'weekly' THEN toLastDayOfWeek(toDate(end_date))
                WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(end_date)
            END AS interval_end,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN 'hour'
                WHEN %(agg_by)s = 'daily' THEN 'day'
                WHEN %(agg_by)s = 'weekly' THEN 'week'
                WHEN %(agg_by)s = 'monthly' THEN 'month'
            END AS interval_type

        SELECT
            time_series.time_interval,
            (event_data.correct_predictions / 10) * 100 AS correct_predictions_percentage
        FROM (
            SELECT
                arrayJoin(arrayMap(x -> toDateTime(x),
                    range(toUInt32(interval_start), toUInt32(interval_end),
                        CASE
                            WHEN interval_type = 'hour' THEN 3600
                            WHEN interval_type = 'day' THEN 86400
                            WHEN interval_type = 'week' THEN 604800
                            WHEN interval_type = 'month' THEN 2592000
                        END
                    )
                )) AS time_interval
        ) AS time_series
        LEFT JOIN (
            SELECT
                agg_time AS time_interval,
                COUNT() AS total_events,
                AVG(if(isNotNull(metricValue) AND metricValue != '', toFloat32(metricValue), 0)) AS correct_predictions
            FROM (
                SELECT
                    UUID,
                    CASE
                        WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(EventDateTime)
                        WHEN %(agg_by)s = 'daily' THEN toDate(EventDate)
                        WHEN %(agg_by)s = 'weekly' THEN toStartOfWeek(EventDate)
                        WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(EventDate)
                    END AS agg_time,
                    arrayElement(EvalResults.Value, indexOf(EvalResults.Key, %(metric_score_key)s)) AS metricValue
                FROM events
                WHERE EventDateTime BETWEEN %(start_date)s AND %(end_date)s
                    {filter_query} AND has(EvalResults.Key, %(metric_score_key)s)
            )
            GROUP BY time_interval
        ) AS event_data ON time_series.time_interval = event_data.time_interval
        ORDER BY time_series.time_interval

    """

    clickhouse_client = ClickHouseClientSingleton()  # Your ClickHouse client class
    results = clickhouse_client.execute_read(final_query, params)
    return results


def get_all_tags_distribution(
    org_id, model_id, dataset, filters, agg_by, start_date, end_date, tag_type
):
    metric_id = dataset.get("metric_id", "")
    tag_prefix = "'POSITIVE'" if tag_type == "good" else "'NEGATIVE'"

    params: dict[str, Any] = {}
    filter_query = _event_filter_query(
        org_id, model_id, dataset, filters, start_date, end_date, metric_id, params
    )
    params.update(
        {
            "end_date": end_date,
            "agg_by": agg_by,
            "metric_tags_key": _metric_key(metric_id, "tags"),
        }
    )

    final_query = f"""
        WITH
            toDateTime(%(start_date)s) AS start_date,
            toDateTime(%(end_date)s) AS end_date,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(start_date)
                WHEN %(agg_by)s = 'daily' THEN toDate(start_date)
                WHEN %(agg_by)s = 'weekly' THEN toStartOfWeek(toDate(start_date))
                WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(start_date)
            END AS interval_start,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(end_date)
                WHEN %(agg_by)s = 'daily' THEN toDate(end_date)
                WHEN %(agg_by)s = 'weekly' THEN toLastDayOfWeek(toDate(end_date))
                WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(end_date)
            END AS interval_end,
            CASE
                WHEN %(agg_by)s = 'hourly' THEN 'hour'
                WHEN %(agg_by)s = 'daily' THEN 'day'
                WHEN %(agg_by)s = 'weekly' THEN 'week'
                WHEN %(agg_by)s = 'monthly' THEN 'month'
            END AS interval_type

        SELECT
            time_series.time_interval,
            (event_data.correct_predictions / 1) * 1 AS correct_predictions_percentage
        FROM (
            SELECT
                arrayJoin(arrayMap(x -> toDateTime(x),
                    range(toUInt32(interval_start), toUInt32(interval_end),
                        CASE
                            WHEN interval_type = 'hour' THEN 3600
                            WHEN interval_type = 'day' THEN 86400
                            WHEN interval_type = 'week' THEN 604800
                            WHEN interval_type = 'month' THEN 2592000
                        END
                    )
                )) AS time_interval
        ) AS time_series
        LEFT JOIN (
            SELECT
                agg_time AS time_interval,
                COUNT() AS total_events,
                sum(arraySum(metricValue)) AS correct_predictions
            FROM (
                SELECT
                    UUID,
                    CASE
                        WHEN %(agg_by)s = 'hourly' THEN toStartOfHour(EventDateTime)
                        WHEN %(agg_by)s = 'daily' THEN toDate(EventDate)
                        WHEN %(agg_by)s = 'weekly' THEN toStartOfWeek(EventDate)
                        WHEN %(agg_by)s = 'monthly' THEN toStartOfMonth(EventDate)
                    END AS agg_time,
                    arrayMap(
                        x -> length(arrayFilter(x -> startsWith(x, {tag_prefix}), splitByString(';', arrayElement(EvalResults.Value, indexOf(EvalResults.Key, toString(x))) ))),
                        [%(metric_tags_key)s]
                    ) AS metricValue
                FROM events
                WHERE EventDateTime BETWEEN %(start_date)s AND %(end_date)s
                    {filter_query} AND has(EvalResults.Key, %(metric_tags_key)s)
            )
            GROUP BY time_interval
        ) AS event_data ON time_series.time_interval = event_data.time_interval
        ORDER BY time_series.time_interval
    """

    clickhouse_client = ClickHouseClientSingleton()  # Your ClickHouse client class
    results = clickhouse_client.execute_read(final_query, params)
    return results


def get_top_tags_distribution(
    org_id, model_id, dataset, filters, start_date, end_date, tag_type
):
    metric_id = dataset.get("metric_id", "")
    tag_prefix = "'POSITIVE'" if tag_type == "good" else "'NEGATIVE'"

    params: dict[str, Any] = {}
    filter_query = _event_filter_query(
        org_id, model_id, dataset, filters, start_date, end_date, metric_id, params
    )
    params["metric_tags_key"] = _metric_key(metric_id, "tags")

    final_query = f"""
        SELECT
            tag,
            COUNT(*) AS tag_count
        FROM (
            SELECT
                UUID,
                arrayJoin(
                    arrayFlatten(
                        arrayMap(
                            x -> splitByString(';', arrayElement(EvalResults.Value, indexOf(EvalResults.Key, toString(x)))),
                            [%(metric_tags_key)s]
                        )
                    )
                ) AS tag
            FROM events
            WHERE startsWith(tag, {tag_prefix})
            {filter_query} AND has(EvalResults.Key, %(metric_tags_key)s)
        )
        GROUP BY tag
        ORDER BY tag_count DESC
        LIMIT 10
    """

    clickhouse_client = ClickHouseClientSingleton()  # Your ClickHouse client class
    results = clickhouse_client.execute_read(final_query, params)
    return results
