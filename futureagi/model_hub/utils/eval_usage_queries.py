"""Read-only SQL queries for the Evaluations > Usage template grid."""

from accounts.models.workspace import Workspace
from model_hub.utils.SQL_queries import EVAL_TEMPLATE_SORT_COLUMNS, SQLQueryHandler


def get_all_usage_templates(
    used_template_ids,
    search_name,
    org_id,
    sort_order,
    sort_by,
    limit,
    offset,
    workspace_id=None,
):
    sort_order = sort_order if sort_order else "DESC"
    if sort_order not in ("ASC", "DESC"):
        raise ValueError("Unsupported eval template sort order")
    sort_by = sort_by if sort_by else "last_30_run"
    if sort_by not in EVAL_TEMPLATE_SORT_COLUMNS:
        raise ValueError("Unsupported eval template sort column")
    sort_by = EVAL_TEMPLATE_SORT_COLUMNS[sort_by]
    limit = limit if limit else 10
    offset = offset if offset else 0
    # Keep explicit LIKE patterns on the original search path. Only plain
    # phrases get additional literal separator spellings.
    underscored = hyphenated = None
    if (
        search_name
        and " " in search_name
        and not any(char in search_name for char in "%_\\")
    ):
        underscored = SQLQueryHandler.build_ilike_pattern(
            search_name.replace(" ", "_")
        )
        hyphenated = SQLQueryHandler.build_ilike_pattern(
            search_name.replace(" ", "-")
        )

    query = f"""
    WITH filtered_templates AS (
        SELECT *
        FROM model_hub_evaltemplate
        WHERE NOT deleted
        AND name != 'deterministic_evals'
        AND (%s IS NULL OR name ILIKE '%%' || %s || '%%'
             OR name ILIKE %s OR name ILIKE %s)
        AND (%s IS NULL OR id = ANY(%s))
        AND (owner = 'system' OR organization_id = %s)
    ),
    filtered_logs AS (
        SELECT *
        FROM usage_apicalllog
        WHERE NOT deleted
        AND organization_id = %s
        AND (
            %s IS NULL
            OR workspace_id = %s
            OR (%s::boolean = TRUE AND workspace_id IS NULL)
        )
        AND created_at >= (CURRENT_DATE - INTERVAL '30 days')
        AND status = 'success'
    ),
    joined AS (
        SELECT
            t.id AS template_id,
            t.name AS template_name,
            t.updated_at AS template_updated_at,
            l.id AS log_id,
            l.status,
            t.config as template_config,
            t.multi_choice as template_multi_choice
        FROM filtered_templates t
        LEFT JOIN filtered_logs l
            ON t.id::text = l.source_id
    ),
    agg AS (
        SELECT
            template_id,
            template_name,
            COUNT(log_id) AS last30run,
            template_updated_at AS updated_at,
            template_config,
            template_multi_choice
        FROM joined
        GROUP BY template_id, template_name, template_updated_at, template_config, template_multi_choice
    )
    SELECT
        template_id AS id,
        template_name AS "evalTemplateName",
        last30run AS "last30Run",
        updated_at AS "updatedAt",
        COUNT(*) OVER() AS total_count
    FROM agg
    ORDER BY {sort_by} {sort_order}, updated_at {sort_order}
    LIMIT %s
    OFFSET %s;
    """
    is_default_ws = None
    if workspace_id:
        ws = Workspace.objects.filter(id=workspace_id).first()
        is_default_ws = ws.is_default if ws else None

    params = [
        search_name,  # search (for IS NULL)
        search_name,  # search (for ILIKE)
        underscored,
        hyphenated,
        (
            used_template_ids if used_template_ids else None
        ),  # Check if the list is empty
        used_template_ids if used_template_ids else None,
        org_id,  # template org scope
        org_id,  # org_id
        workspace_id,  # ws filter: parameter 1
        workspace_id,  # ws filter: parameter 2
        is_default_ws,  # ws filter: is default -> include NULLs
        limit,  # limit
        offset,  # offset
    ]

    return SQLQueryHandler.execute_query(query, params)
