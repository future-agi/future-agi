"""Opt-in production-query benchmark. Only uses the disposable pytest database.

Run with TOPICS_PROBE_ROWS=1000000 and pytest -s -m benchmark. No paid model,
customer content, fake vector payloads or remote production services are used.
"""

import json
import os
from datetime import timedelta
from time import perf_counter

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)


@pytest.mark.benchmark
@pytest.mark.django_db
def test_live_overview_over_stored_assignments(
    _keep_service_state, auth_client, observe_project, settings, monkeypatch
):
    """Measure through DRF, the production read path and a PostgreSQL database."""
    switch_on(settings, monkeypatch)
    assert connection.vendor == "postgresql"
    size = int(os.getenv("TOPICS_PROBE_ROWS", "10000"))
    assert 1000 <= size <= 1_000_000
    live(observe_project, basic_only=True, reading_mode="basic")
    topic_ids = [topic(observe_project, f"Subject {n}").pk for n in range(20)]
    end = timezone.now().replace(microsecond=0)
    start = end - timedelta(days=7)
    pid = observe_project.pk
    with connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tracer_topic_session_fact (
                created_at,updated_at,deleted,id,unit,unit_id,user_id,
                started_at,last_seen_at,summary,lens_readings,outcome,feeling,
                failure_present,failure_mode,signals,no_tool,silent_failure,language,
                quotes,metrics,attrs,evals,embeddings,embed_model,reading_mode,reads,read_at,project_id
            )
            SELECT now(),now(),false,gen_random_uuid(),'sessions',i::text,
                   (i %% 50000)::text, t,t,'Synthetic request','{}','unclear','neutral',
                   false,'','{}',false,false,'en','[]',
                   jsonb_build_object('errors',(i %% 11 = 0)::int,'cost_usd',0.023,'duration_ms',300),
                   '{}','{}','{}','','basic',1,now(),%s
            FROM (SELECT i,%s::timestamptz - interval '60 days' * (i::float8 / %s) AS t
                  FROM generate_series(1,%s) AS s(i)) b
            """,
            (pid, end, size, size),
        )
        assert cur.rowcount == size
        cur.execute(
            """
            INSERT INTO tracer_topic_assignment (
                created_at,updated_at,deleted,id,lens,unit_id,started_at,assigned_by,
                taxonomy_version,fact_id,project_id,topic_id
            )
            SELECT now(),now(),false,gen_random_uuid(),'want',unit_id,started_at,'centroid',
                   1,id,project_id,(%s::uuid[])[1 + (unit_id::int %% 20)]
              FROM tracer_topic_session_fact WHERE project_id=%s
            """,
            (topic_ids, pid),
        )
        assert cur.rowcount == size
        cur.execute(
            """SELECT count(*) FROM tracer_topic_session_fact
               WHERE project_id=%s AND started_at >= %s AND started_at < %s""",
            (pid, start, end),
        )
        expected = cur.fetchone()[0]
        # A single uncommitted bulk load cannot be seen by autovacuum.
        # Give the planner statistics as it would have on a populated table.
        cur.execute("ANALYZE tracer_topic_assignment")
        cur.execute("ANALYZE tracer_topic_session_fact")
    cache.clear()
    params = {
        "project_id": str(pid),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "lens": "want",
        "measure": "error_share",
        "compare": "prev7",
    }
    samples = []
    for _ in range(4):
        with CaptureQueriesContext(connection) as queries:
            t0 = perf_counter()
            response = auth_client.get("/tracer/topics/overview/", params)
            elapsed = round((perf_counter() - t0) * 1000, 1)
        if not samples:
            for item in queries.captured_queries:
                if float(item["time"]) > 0.05:
                    print("TOPICS_SQL", item["time"], item["sql"][:120])
        assert response.status_code == 200, response.content[:300]
        result = response.json()["result"]
        assert len(result["topics"]) == len(topic_ids)
        assert sum(t["sessions"] for t in result["topics"]) == expected
        assert result["totals"]["matched_sessions"] == expected
        samples.append(
            {"ms": elapsed, "sql": len(queries), "bytes": len(response.content)}
        )
    print(
        "TOPICS_SCALE",
        json.dumps(
            {
                "facts": size,
                "assignments": size,
                "sessions_in_window": expected,
                "topics": len(topic_ids),
                "samples": samples,
            }
        ),
    )
