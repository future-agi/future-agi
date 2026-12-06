import time
from concurrent.futures import Future, ThreadPoolExecutor

import pytest
from django.db import connection, connections, transaction

from model_hub.models.run_prompt import PromptTemplate


def assert_prompt_locks_before_write(queries, expected_ids):
    """Check the executed lock SQL, ignoring unrelated request middleware writes."""
    table = connection.ops.quote_name(PromptTemplate._meta.db_table)
    pk = connection.ops.quote_name(PromptTemplate._meta.pk.column)
    locks = []
    for query in queries:
        sql = query["sql"]
        if sql.startswith(("UPDATE ", "INSERT INTO ", "DELETE FROM ")) and (
            '"agent_playground_' in sql or '"model_hub_prompt' in sql
        ):
            break
        if f"FROM {table}" in sql and (
            "FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql
        ):
            locks.append(sql)
    else:
        raise AssertionError("Expected a graph or prompt write")

    assert len(locks) == 1, "Expected a single template lock query before any writes"
    lock = locks[0]
    assert all(str(pk_value) in lock for pk_value in expected_ids)
    # Django can order by the projected PK's ordinal instead of its column name.
    assert f"ORDER BY {table}.{pk} ASC" in lock or (
        lock.startswith(f"SELECT {table}.{pk} ") and "ORDER BY 1 ASC" in lock
    )


def _finish_blocked_write(first_write, second_write):
    """Commit the first write only once PostgreSQL reports a waiting writer."""

    worker_pid = Future()

    def record_pid(execute, sql, params, many, context):
        # Capture the request's actual connection, after request_started.
        if not worker_pid.done():
            worker_pid.set_result(context["connection"].connection.info.backend_pid)
        return execute(sql, params, many, context)

    def worker():
        try:
            with connection.execute_wrapper(record_pid):
                return second_write()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            first_write()
            waiting = pool.submit(worker)
            deadline = time.monotonic() + 10
            with connection.cursor() as cursor:
                while not waiting.done():
                    if worker_pid.done():
                        cursor.execute(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                            [worker_pid.result()],
                        )
                        if cursor.fetchone()[0]:
                            break
                    assert time.monotonic() < deadline, "Second writer did not block"
                    time.sleep(0.02)
                else:
                    result = waiting.result()
                    pytest.fail(f"Second writer finished before commit: {result}")
        return waiting.result(timeout=10)
