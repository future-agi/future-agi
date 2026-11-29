"""Exercise 0130 in a non-public tenant schema, including old-code writes."""

import uuid
from importlib import import_module

import pytest
from django.db import IntegrityError, OperationalError, connection
from django.db.migrations.state import ProjectState


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("interrupted", [None, "after_fk", "invalid_index"])
def test_evaluator_link_migrates_existing_queues_and_reverses(interrupted):
    migration = import_module(
        "model_hub.migrations.0130_add_queue_custom_eval_config"
    ).Migration
    (operation,) = migration.operations
    schema = f"queue_migration_{uuid.uuid4().hex}"
    fallback = f"{schema}_fallback"
    state = ProjectState()
    with connection.cursor() as cursor:
        cursor.execute("SHOW search_path")
        original_path = cursor.fetchone()[0]
        cursor.execute(f'CREATE SCHEMA "{schema}"')
        try:
            cursor.execute(f'CREATE SCHEMA "{fallback}"')
            cursor.execute(
                f'CREATE TABLE "{fallback}".tracer_custom_eval_config (id uuid PRIMARY KEY)'
            )
            cursor.execute(
                f'CREATE TABLE "{fallback}".model_hub_annotationqueue ('
                "id uuid, CONSTRAINT annotationqueue_eval_fk FOREIGN KEY (id) "
                f'REFERENCES "{fallback}".tracer_custom_eval_config (id))'
            )
            cursor.execute(
                "CREATE INDEX annotationqueue_eval_idx "
                f'ON "{fallback}".model_hub_annotationqueue (id)'
            )
            cursor.execute(f'SET search_path TO "{schema}", "{fallback}"')
            cursor.execute(
                "CREATE TABLE tracer_custom_eval_config (id uuid PRIMARY KEY)"
            )
            cursor.execute(
                "CREATE TABLE model_hub_annotationqueue (id integer PRIMARY KEY)"
            )
            cursor.execute(
                "INSERT INTO model_hub_annotationqueue SELECT generate_series(1, 10000)"
            )
            cursor.execute("SELECT pg_relation_filenode('model_hub_annotationqueue')")
            heap = cursor.fetchone()[0]
            with connection.schema_editor(atomic=False) as editor:
                cursor.execute("SHOW lock_timeout")
                default_timeout = cursor.fetchone()
                if interrupted is None:
                    blocker = connection.copy()
                    try:
                        blocker.set_autocommit(False)
                        with blocker.cursor() as lock_cursor:
                            lock_cursor.execute(
                                f'LOCK TABLE "{schema}".model_hub_annotationqueue '
                                "IN ACCESS SHARE MODE"
                            )
                            with pytest.raises(OperationalError) as error:
                                operation.database_operations[0].database_forwards(
                                    "model_hub", editor, state, state
                                )
                            assert error.value.__cause__.sqlstate == "55P03"
                            cursor.execute("SHOW lock_timeout")
                            assert cursor.fetchone() == default_timeout
                    finally:
                        blocker.close()
                if interrupted:
                    operation.database_operations[0].database_forwards(
                        "model_hub", editor, state, state
                    )
                    cursor.execute(
                        "SELECT convalidated FROM pg_constraint "
                        "WHERE conrelid = 'model_hub_annotationqueue'::regclass "
                        "AND conname = 'annotationqueue_eval_fk'"
                    )
                    assert cursor.fetchone() == (False,)
                if interrupted == "invalid_index":
                    # A failed concurrent build leaves a real invalid catalog entry.
                    with pytest.raises(IntegrityError):
                        cursor.execute(
                            "CREATE UNIQUE INDEX CONCURRENTLY annotationqueue_eval_idx "
                            "ON model_hub_annotationqueue ((1))"
                        )
                    cursor.execute(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid = 'annotationqueue_eval_idx'::regclass"
                    )
                    assert cursor.fetchone() == (False,)
                operation.database_forwards("model_hub", editor, state, state)
                cursor.execute("SHOW lock_timeout")
                assert cursor.fetchone() == default_timeout
                cursor.execute("SELECT 'annotationqueue_eval_idx'::regclass::oid")
                original_index = cursor.fetchone()
                operation.database_forwards("model_hub", editor, state, state)
                cursor.execute("SELECT 'annotationqueue_eval_idx'::regclass::oid")
                assert cursor.fetchone() == original_index
            cursor.execute(
                "SELECT count(*), count(custom_eval_config_id), "
                "pg_relation_filenode('model_hub_annotationqueue') FROM model_hub_annotationqueue"
            )
            assert cursor.fetchone() == (10000, 0, heap)
            cursor.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = 'annotationqueue_eval_idx'::regclass"
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                "SELECT convalidated, confrelid = to_regclass(%s) "
                "FROM pg_constraint WHERE conrelid = 'model_hub_annotationqueue'::regclass "
                "AND conname = 'annotationqueue_eval_fk'",
                [f"{schema}.tracer_custom_eval_config"],
            )
            assert cursor.fetchone() == (True, True)
            # An old writer still sends only the original columns.
            cursor.execute(
                "INSERT INTO model_hub_annotationqueue (id) VALUES (10001) "
                "RETURNING custom_eval_config_id"
            )
            assert cursor.fetchone() == (None,)
            evaluator = uuid.uuid4()
            cursor.execute(
                "INSERT INTO tracer_custom_eval_config VALUES (%s)", [evaluator]
            )
            cursor.execute(
                "UPDATE model_hub_annotationqueue SET custom_eval_config_id=%s WHERE id=1",
                [evaluator],
            )
            # Old code does not explicitly null out the newly-added relation.
            cursor.execute(
                "DELETE FROM tracer_custom_eval_config WHERE id=%s", [evaluator]
            )
            cursor.execute(
                "SELECT custom_eval_config_id FROM model_hub_annotationqueue WHERE id=1"
            )
            assert cursor.fetchone() == (None,)
            with connection.schema_editor(atomic=False) as editor:
                operation.database_backwards("model_hub", editor, state, state)
                operation.database_backwards("model_hub", editor, state, state)
            cursor.execute(
                "SELECT to_regclass(%s) IS NOT NULL",
                [f"{fallback}.annotationqueue_eval_idx"],
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                "SELECT * FROM model_hub_annotationqueue ORDER BY id LIMIT 1"
            )
            assert cursor.fetchone() == (1,)
            cursor.execute("SELECT count(*) FROM model_hub_annotationqueue")
            assert cursor.fetchone() == (10001,)
            with connection.schema_editor(atomic=False) as editor:
                operation.database_forwards("model_hub", editor, state, state)
            cursor.execute(
                "SELECT count(*), count(custom_eval_config_id), "
                "pg_relation_filenode('model_hub_annotationqueue') FROM model_hub_annotationqueue"
            )
            assert cursor.fetchone() == (10001, 0, heap)
        finally:
            cursor.execute(
                "SELECT set_config('search_path', %s, false)", [original_path]
            )
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            cursor.execute(f'DROP SCHEMA IF EXISTS "{fallback}" CASCADE')
