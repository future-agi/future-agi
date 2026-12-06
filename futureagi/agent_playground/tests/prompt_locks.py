from django.db import connection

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
