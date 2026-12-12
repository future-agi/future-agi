import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from django.db import connection, connections, transaction

from model_hub.models.run_prompt import PromptTemplate


@contextmanager
def capture_queries_with_params():
    queries = []

    def record(execute, sql, params, many, context):
        queries.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield queries


def assert_prompt_locks_before_write(queries, expected_ids):
    """Check the executed lock SQL, ignoring unrelated request middleware writes."""
    table = connection.ops.quote_name(PromptTemplate._meta.db_table)
    pk_field = PromptTemplate._meta.pk
    pk = connection.ops.quote_name(pk_field.column)
    locks = []
    for sql, params in queries:
        if sql.startswith(("UPDATE ", "INSERT INTO ", "DELETE FROM ")) and (
            '"agent_playground_' in sql or '"model_hub_prompt' in sql
        ):
            break
        if (
            sql.startswith("SELECT")
            and f"FROM {table}" in sql
            and ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql)
        ):
            locks.append((sql, params))
    else:
        raise AssertionError("Expected a graph or prompt write")

    assert len(locks) == 1, "Expected a single template lock query before any writes"
    lock, params = locks[0]
    expected = {pk_field.to_python(value) for value in expected_ids}
    placeholders = ", ".join(["%s"] * len(expected))
    predicate = f"{table}.{pk} IN ({placeholders})"
    if len(expected) == 1 and predicate not in lock:
        predicate = f"{table}.{pk} = %s"
    before, matched, _ = lock.partition(predicate)
    assert matched, "Expected the template lock to filter by primary key"
    # The PK filter must bound every locked row: it has to be ANDed into the
    # WHERE, not one side of an OR. Workspace scoping may use OR inside its
    # own group, which does not widen the PK restriction.
    assert _is_top_level_conjunct(lock, predicate), (
        "Expected the PK filter to restrict the whole lock"
    )
    # Ignore bindings for workspace and organization scoping, wherever they occur.
    start = before.count("%s")
    bound_ids = params[start : start + len(expected)]
    assert {pk_field.to_python(value) for value in bound_ids} == expected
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


def _is_top_level_conjunct(sql, predicate):
    """True when ``predicate`` is ANDed into the whole WHERE: neither the
    group holding it nor any group around it has an OR at its own level.
    An OR nested inside a sibling group (workspace scoping) is fine."""
    where = sql.split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
    at = where.find(predicate)
    if at < 0:
        return False
    depths = []
    depth = 0
    for ch in where:
        depths.append(depth)
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
    for level in range(depths[at], -1, -1):
        start = at
        while start > 0 and not (
            where[start - 1] == "(" and depths[start - 1] == level - 1
        ):
            start -= 1
        end = at
        while end < len(where) and not (where[end] == ")" and depths[end] == level):
            end += 1
        for i in range(start, end):
            if where.startswith(" OR ", i) and depths[i] == level:
                return False
    return True
