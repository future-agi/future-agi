"""Bounded span group-by, sharing the dashboard's catalog and query population."""

from copy import deepcopy

from tracer.services.trajectdb.query_service import TrajectDbQueryService

SCALAR_TYPES = ("string", "number", "boolean")


def bind_dashboard_group_by(
    config, *, organization_id=None, workspace_id=None, deadline=None, executor=None
):
    """Resolve an exact key in the authorized project catalog, never by search.

    Call only after dashboard project-scope authorization. The observed catalog
    is an inventory, not a time-window value scan; the metric query owns the
    requested time bounds. Mixed/structured types cannot become scalar groups.

    ``executor`` is a ``TrajectDbQueryService``. A failed read raises its
    ``TrajectDbError``: an unreadable catalog is not an unknown key.
    """
    group = config.get("group_by")
    if not group:
        return config
    result = deepcopy(config)
    if group["type"] == "tag":
        result["breakdowns"] = [
            {"type": "system_metric", "name": "tag", "source": "traces"}
        ]
        return result
    organization = organization_id or config.get("organization_id")
    workspace = workspace_id or config.get("workspace_id")
    projects = [str(project) for project in config.get("project_ids") or ()]
    if not organization or not workspace:
        raise ValueError("Group-by catalog requires organization and workspace scope.")
    rows = (
        (executor or TrajectDbQueryService())
        .execute(
            "SELECT attribute_type FROM fi_observed_attribute_keys "
            "WHERE organization_id = {organization_id:String} "
            "AND workspace_id = {workspace_id:String} "
            "AND project_id IN {project_ids:Array(String)} "
            "AND source_kind = 'custom_attribute' "
            "AND attribute_key = {group_by_key:String} "
            "GROUP BY attribute_type ORDER BY attribute_type LIMIT 2",
            {
                "organization_id": str(organization),
                "workspace_id": str(workspace),
                "project_ids": projects,
                "group_by_key": group["key"],
            },
            deadline=deadline,
        )
        .as_dicts()
    )
    types = [row["attribute_type"] for row in rows]
    if len(types) != 1 or types[0] not in SCALAR_TYPES:
        raise ValueError(
            "Group-by key must be a scalar attribute in this project's catalog."
        )
    result["breakdowns"] = [
        {
            "type": "custom_attribute",
            "name": group["key"],
            "source": "traces",
            "attribute_type": types[0],
        }
    ]
    return result


def grouped_span_sql(
    *,
    body,
    bucket,
    dimension,
    metric_value,
    aggregate,
    params,
    limit,
    max_rows,
    include_period_aggregate=False,
):
    """Rank by observation frequency over the full filtered window, ties by value.

    ``body`` is the FROM and WHERE that the ranking and the chart both read, so
    they count the identical scoped population. All SQL fragments are
    builder-owned expressions; user keys and limits are bindings. Aggregate raw
    observations AFTER ranking: summing averages or percentiles of discarded
    series would produce an incorrect Other value. Prefix retained values so a
    real value named 'other' cannot collide with the synthetic bucket.
    """
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Group-by limit must be between 1 and 10.")
    params = {**params, "group_by_limit": limit, "group_by_max_rows": max_rows}
    label = f"toString({dimension})"
    # The dimension of a tag is an arrayJoin, which must be evaluated once per
    # row: the ranking and the chart each derive their rows first.
    ranked = (
        "SELECT group_dimension AS top_value, 1 AS is_top FROM "
        f"(SELECT {label} AS group_dimension {body}) AS counted "
        "GROUP BY group_dimension ORDER BY count() DESC, group_dimension ASC "
        "LIMIT {group_by_limit:UInt64}"
    )
    rows = (
        "SELECT held.time_bucket AS time_bucket, held.group_metric_value AS "
        "group_metric_value, if(ifNull(top.is_top, 0) = 1, "
        "concat('value:', held.group_dimension), 'other') AS breakdown_value "
        f"FROM (SELECT {bucket} AS time_bucket, {label} AS group_dimension, "
        f"{metric_value} AS group_metric_value {body}) AS held "
        f"LEFT JOIN ({ranked}) AS top ON top.top_value = held.group_dimension"
    )

    def grouped(time_bucket, keys, period):
        flag = f", {period} AS is_period_aggregate" if include_period_aggregate else ""
        return (
            f"SELECT {time_bucket} AS time_bucket, breakdown_value, "
            f"{aggregate} AS value{flag} FROM ({rows}) AS grouped GROUP BY {keys}"
        )

    sql = grouped("time_bucket", "time_bucket, breakdown_value", 0)
    if include_period_aggregate:
        # The whole window is its own aggregation, never one of the buckets.
        sql = (
            f"SELECT * FROM ({sql} UNION ALL {grouped('0', 'breakdown_value', 1)}) "
            "AS both_rows"
        )
    sql += " ORDER BY time_bucket, breakdown_value LIMIT {group_by_max_rows:UInt64}"
    return sql, params


def group_by_series_label(value):
    # Escape the marker in actual values, making the label mapping injective.
    # In particular 'other', 'other (value)' and the synthetic bucket stay distinct.
    # 'total' is the renderer's ungrouped sentinel, not a real category label.
    if not value.startswith("value:"):
        return value
    label = value[len("value:") :]
    if not label:
        return "(empty)"
    if label in ("other", "total", "(empty)") or label.endswith(" (value)"):
        label += " (value)"
    return label
