"""Production lanes are bound to the selected row's persisted Observe source."""

from model_hub.models.row_sources import RowSource
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.task_trace_steps import decoded
from tracer.services.clickhouse.v2.query_builders.session_detail import (
    build_session_detail_traces_query,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.trace_session_dict_reader import (
    resolve_session_fields,
)


def row_session_source(request, dataset, row_id):
    from tracer.views.trace import _project_queryset_for_request

    return (
        RowSource.objects.filter(
            dataset=dataset,
            row_id=row_id,
            row__deleted=False,
            row__dataset=dataset,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            project_id__in=_project_queryset_for_request(request).values("id"),
            session_missing=False,
        )
        .exclude(session_id__isnull=True)
        .exclude(session_id="")
        .first()
    )


def session_source(request, dataset, row_id, lane_id, *, deadline=None):
    source = row_session_source(request, dataset, row_id)
    if source is None:
        raise ResultsReadError("Session not found on this row", 404)
    try:
        fields = resolve_session_fields(
            [source.session_id],
            project_id=str(source.project_id),
            deadline=deadline,
        ).get(source.session_id)
    except Exception as exc:
        raise ResultsReadError("Session is temporarily unavailable", 503) from exc
    if (
        not fields
        or str(fields.get("project_id")) != str(source.project_id)
        or lane_id[8:]
        not in (
            source.session_id,
            fields.get("external_session_id"),
        )
    ):
        raise ResultsReadError("Session not found on this row", 404)
    return source, fields


def session_lane(request, dataset, row_id, rid, traces):
    from model_hub.services.task_comparison import text
    from tracer.views.trace_session import (
        _expand_session_group,
        _resolve_session_ids_to_canonical,
        _session_read_settings,
    )

    source, fields = session_source(
        request,
        dataset,
        row_id,
        rid,
        deadline=traces.deadline,
    )
    analytics = V2AnalyticsQueryService()
    try:
        canonical = _resolve_session_ids_to_canonical(
            analytics,
            [source.session_id],
            deadline=traces.deadline,
            settings=_session_read_settings(max_result_rows=1),
        ).get(source.session_id, source.session_id)
        group = _expand_session_group(
            analytics,
            canonical,
            deadline=traces.deadline,
        )
        sql, params = build_session_detail_traces_query(
            str(source.project_id),
            group,
            limit=33,
            offset=0,
        )
        rows = (
            analytics.execute_ch_query(
                sql,
                params,
                timeout_ms=traces.deadline.remaining_ms(3000),
                settings=_session_read_settings(max_result_rows=33),
            ).data
            or []
        )
    except Exception as exc:
        raise ResultsReadError("Session is temporarily unavailable", 503) from exc
    rows = list({r["trace_id"]: r for r in rows}.values())
    if not rows:
        raise ResultsReadError("Session not found on this row", 404)
    if len(rows) > 32:
        raise ResultsReadError("Session exceeds the trace read limit", 503)
    spans = []
    for row in rows:
        detail = traces.read(row["trace_id"], [str(source.project_id)])
        if detail is None:
            raise ResultsReadError("Session trace is unavailable", 503)
        spans.extend(s for s in detail.spans if str(s.get("trace_session_id")) in group)
    output = decoded(rows[-1].get("output"))
    trial = {
        "trial": 1,
        "outcome": "production",
        "trace_id": rows[0]["trace_id"],
        "trace_ids": [r["trace_id"] for r in rows],
        "output": output,
        "final_answer": text(output) if output is not None else None,
        "checks": [],
        "scores": {},
        "error": None,
        "project_id": str(source.project_id),
    }
    for name, column in (
        ("cost_usd", "total_cost"),
        ("wall_ms", "root_latency_ms"),
        ("tokens", "total_tokens"),
    ):
        values = [r.get(column) for r in rows]
        trial[name] = sum(values) if all(v is not None for v in values) else None
    traces.attach(trial, spans)
    return {
        "run_id": rid,
        "label": "Production",
        "name": fields["external_session_id"],
        "kind": "production",
        "color_index": 7,
        "ran_row": True,
        "selected_trial": 1,
        "trials": [trial],
        "sibling_run_ids": [rid],
        "session": {
            "id": source.session_id,
            "name": fields["external_session_id"],
            "started_at": fields.get("first_seen"),
            "user": None,
            "agent": None,
            "resolution": None,
            "resolution_reason": None,
        },
    }
