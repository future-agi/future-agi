# ruff: noqa: F811
"""Public trace delete API, round 4.

- Each tombstone page reads keys only (``trace_id``, ``id``,
  ``max(_version)``) under the GROUP BY, then fetches the full rows of those
  keys by ``(trace_id, id, _version)``; the grouped query carries no payload.
- After the bounded retries give up, the live count is read again; a trace
  with no live span left is deleted and audited.
- Eval results, scores, annotations and analysis copies of ClickHouse-only
  traces are retired too.

ClickHouse is the in-memory fake of the earlier rounds. No real data is
touched.
"""

import re
import uuid

import pytest
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.tests.test_public_trace_delete_r2 import (  # noqa: F401
    BASE,
    _pg_trace,
    key_client,
    world,
)
from tracer.tests.test_public_trace_delete_r3 import (  # noqa: F401
    PagedFakeClickHouse,
    pch,
)

pytestmark = pytest.mark.django_db


def _select_list(sql: str) -> str:
    match = re.search(r"SELECT(.*?)FROM", sql, re.S | re.I)
    assert match, sql
    return match.group(1)


def _audited_ids(project) -> list[str]:
    return [
        trace_id
        for entry in AuditLog.objects.filter(
            action=AuditAction.TRACES_DELETED, target_id=project.id
        )
        for trace_id in entry.metadata["trace_ids"]
    ]


class RecordingFake(PagedFakeClickHouse):
    def __init__(self):
        super().__init__()
        self.sql = []
        self.fail_insert_numbers = set()
        self.span_insert_calls = 0

    def execute_ch_query(self, sql, params=None, **kwargs):
        self.sql.append((sql, dict(params or {})))
        return super().execute_ch_query(sql, params, **kwargs)

    def insert_rows(self, table, rows, column_names):
        if table == "spans":
            self.span_insert_calls += 1
            if self.span_insert_calls in self.fail_insert_numbers:
                raise RuntimeError("clickhouse refused this insert")
        return super().insert_rows(table, rows, column_names)


@pytest.fixture
def rch(pch, monkeypatch):
    from tracer.services.clickhouse.v2 import trace_writer
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    fake = RecordingFake()
    monkeypatch.setattr(
        V2AnalyticsQueryService, "execute_ch_query", fake.execute_ch_query
    )
    monkeypatch.setattr(trace_writer, "insert_rows", fake.insert_rows)
    return fake


def _key_reads(fake):
    return [(s, p) for s, p in fake.sql if "GROUP BY" in s and "n_spans" not in s]


def _row_reads(fake):
    return [(s, p) for s, p in fake.sql if "span_row" in s]


class TestKeysOnlyPages:
    def test_the_grouped_page_query_selects_no_payload_columns(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=3)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        key_reads = _key_reads(rch)
        assert key_reads, "the page must read keys under a GROUP BY"
        payload = set(CH_INSERT_COLUMNS) - {"trace_id", "id", "project_id"}
        for sql, params in key_reads:
            selected = _select_list(sql)
            assert "tuple(" not in selected
            assert "span_row" not in selected
            names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", selected))
            assert not names & payload, names & payload
            assert "LIMIT" in sql and "HAVING" in sql
            assert params["limit"] == collector_tombstones._READ_CHUNK

    def test_full_rows_are_fetched_by_the_page_keys_without_grouping(
        self, key_client, world, rch, monkeypatch, django_capture_on_commit_callbacks
    ):
        monkeypatch.setattr(collector_tombstones, "_READ_CHUNK", 2)
        trace_id = rch.seed(world.project, n_spans=5)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        row_reads = _row_reads(rch)
        assert len(row_reads) == 3
        for sql, params in row_reads:
            assert "GROUP BY" not in sql
            assert "argMax" not in sql
            assert re.search(r"\(trace_id,\s*id,\s*_version\)\s+IN", sql)
            keys = params["keys"]
            assert 1 <= len(keys) <= 2
            assert all(len(k) == 3 for k in keys)
        assert rch.live_trace_ids(world.project) == set()


class TestAuditAfterPartialFailure:
    def test_1200_spans_with_the_third_insert_failing_once_is_deleted_and_audited(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=1200)
        rch.fail_insert_numbers = {3}

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert rch.live_trace_ids(world.project) == set()
        assert _audited_ids(world.project) == [trace_id]

    def test_bulk_reports_the_recovered_trace_as_deleted(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=1200)
        rch.fail_insert_numbers = {3}

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [trace_id]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["deleted"] == [trace_id]
        assert "failed" not in body
        assert _audited_ids(world.project) == [trace_id]

    def test_a_trace_still_live_after_the_give_up_stays_failed_and_unaudited(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        pg = _pg_trace(world.project)
        gone = rch.seed(world.project, n_spans=2)
        rch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [str(pg.id), gone]},
                format="json",
            )

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert response.json()["failed"] == [gone]
        assert _audited_ids(world.project) == [str(pg.id)]


@pytest.fixture
def attached(world, user, organization, workspace):
    """Eval result, score and annotation rows pointing at a trace id that has
    no Postgres ``Trace`` row (their FKs carry no DB constraint), written for
    ``project`` (default: the project the delete targets)."""
    from model_hub.models.choices import (
        AnnotationTypeChoices,
        QueueItemSourceType,
        ScoreSource,
    )
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score
    from tracer.models.eval_task import EvalTask
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace_annotation import TraceAnnotation

    def attach(trace_id, project=None):
        project = project or world.project
        label = AnnotationsLabels.no_workspace_objects.create(
            name=f"Quality {uuid.uuid4().hex[:6]}",
            type=AnnotationTypeChoices.NUMERIC.value,
            settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
            organization=organization,
            workspace=workspace,
            project=project,
        )
        task = EvalTask.no_workspace_objects.create(
            project=project, name=f"task {uuid.uuid4().hex[:6]}", filters={}
        )
        trace_uuid = uuid.UUID(trace_id)
        span_id = uuid.uuid4().hex[:16]
        evaluation = EvalLogger.no_workspace_objects.create(
            trace_id=trace_uuid,
            observation_span_id=span_id,
            eval_task_id=str(task.id),
            output_str="judge said no",
            eval_explanation="because",
        )
        score = Score.no_workspace_objects.create(
            source_type=QueueItemSourceType.TRACE.value,
            trace_id=trace_uuid,
            label=label,
            value={"value": 3},
            annotator=user,
            score_source=ScoreSource.HUMAN.value,
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
        )
        annotation = TraceAnnotation.no_workspace_objects.create(
            trace_id=trace_uuid,
            annotation_label=label,
            annotation_value_float=3.0,
            user=user,
            updated_by=str(user.id),
        )
        return evaluation, score, annotation

    return attach


def _deleted(*rows):
    return [type(r).all_objects.get(pk=r.pk).deleted for r in rows]


class TestClickHouseOnlyCascade:
    def test_evals_scores_annotations_and_analysis_of_a_ch_only_trace_are_retired(
        self,
        key_client,
        world,
        rch,
        attached,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from tracer.services import analysis_retention

        retired = []
        real = analysis_retention.retire_analysis_sources

        def spy(**kwargs):
            retired.append(kwargs)
            return real(**kwargs)

        monkeypatch.setattr(analysis_retention, "retire_analysis_sources", spy)
        trace_id = rch.seed(world.project, n_spans=2)
        rows = attached(trace_id)
        keep_trace = rch.seed(world.project, n_spans=1)
        keep_rows = attached(keep_trace)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(*rows) == [True, True, True]
        assert _deleted(*keep_rows) == [False, False, False]
        ch_calls = [
            call
            for call in retired
            if trace_id in [str(t) for t in call.get("trace_ids", ())]
        ]
        assert ch_calls, retired
        assert str(ch_calls[0]["project_id"]) == str(world.project.id)

    def test_a_ch_only_trace_that_failed_keeps_its_evals(
        self, key_client, world, rch, attached, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=2)
        rows = attached(trace_id)
        rch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _deleted(*rows) == [False, False, False]

    def test_the_docstring_no_longer_claims_evals_cannot_attach(self):
        from tracer.views import public_query

        doc = public_query._delete_traces.__doc__
        assert "cannot be attached" not in doc

    def test_rows_another_project_attached_to_the_same_trace_id_survive(
        self, key_client, world, rch, attached, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=2)
        mine = attached(trace_id)
        theirs = attached(trace_id, project=world.other)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(*mine) == [True, True, True]
        assert _deleted(*theirs) == [False, False, False]

    def test_a_failing_cascade_still_answers_and_audits_the_deletion(
        self,
        key_client,
        world,
        rch,
        attached,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from tracer.services import analysis_retention

        real = analysis_retention.retire_analysis_sources
        pg = _pg_trace(world.project)
        trace_id = rch.seed(world.project, n_spans=2)

        def broken(**kwargs):
            # only the CH-only cascade breaks; the Postgres path retires as usual
            if trace_id in [str(t) for t in kwargs.get("trace_ids", ())]:
                raise RuntimeError("analysis tables are locked")
            return real(**kwargs)

        monkeypatch.setattr(analysis_retention, "retire_analysis_sources", broken)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [str(pg.id), trace_id]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.json()["deleted"]) == sorted([str(pg.id), trace_id])
        assert sorted(_audited_ids(world.project)) == sorted([str(pg.id), trace_id])


class TestCascadeHardening:
    def test_unscoped_rows_of_another_project_survive_a_delete_in_this_one(
        self, key_client, world, rch, attached, django_capture_on_commit_callbacks
    ):
        from model_hub.models.develop_annotations import AnnotationsLabels
        from model_hub.models.score import Score

        trace_id = rch.seed(world.project, n_spans=2)
        theirs = attached(trace_id, project=world.other)
        _evaluation, score, annotation = theirs
        # Rows with no project of their own: a null tracer project and an
        # organization-level label.
        Score.no_workspace_objects.filter(pk=score.pk).update(tracer_project_id=None)
        AnnotationsLabels.no_workspace_objects.filter(
            pk=annotation.annotation_label_id
        ).update(project=None)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(*theirs) == [False, False, False]

    def test_a_cascade_that_failed_is_retried_durably(
        self,
        key_client,
        world,
        rch,
        attached,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from tracer.services import analysis_retention
        from tracer.tasks import trace_delete_cascade

        real = analysis_retention.retire_analysis_sources
        trace_id = rch.seed(world.project, n_spans=2)
        rows = attached(trace_id)
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("lock timeout")
            return real(**kwargs)

        queued = []
        monkeypatch.setattr(analysis_retention, "retire_analysis_sources", flaky)
        monkeypatch.setattr(
            trace_delete_cascade.retire_ch_only_dependents_task,
            "delay",
            lambda *args, **kwargs: queued.append((args, kwargs)),
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(*rows) == [False, False, False]
        # The retry carries the deletion time (round 6) and the spans of the trace.
        [(args, kwargs)] = queued
        assert args == (str(world.project.id), [trace_id])
        assert set(kwargs) == {"cutoff", "span_ids"}

        # the activity body; the wrapper would close the test's connection
        trace_delete_cascade.retire_ch_only_dependents_task._original_func(
            *queued[0][0], **queued[0][1]
        )

        assert _deleted(*rows) == [True, True, True]

    def test_the_postgres_path_also_retires_scores(
        self, key_client, world, attached, django_capture_on_commit_callbacks
    ):
        pg = _pg_trace(world.project)
        _evaluation, score, _annotation = attached(str(pg.id))

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{pg.id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(score) == [True]


FAILED_ACTION = "tracer.traces_delete_failed"


def _failed_entries(project):
    return list(AuditLog.objects.filter(action=FAILED_ACTION, target_id=project.id))


class TestFailedDeletesAreAudited:
    """A delete that could not be completed leaves its own audit row: the
    failed ids and count, the project and the source, never trace content.
    The deleted-traces entry keeps the deleted ids only."""

    def test_a_partly_failed_bulk_delete_audits_the_failed_ids(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        pg = _pg_trace(world.project)
        gone = rch.seed(world.project, n_spans=2)
        rch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.post(
                f"{BASE}/{world.project.id}/traces/delete",
                {"trace_ids": [str(pg.id), gone]},
                format="json",
            )

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        assert _audited_ids(world.project) == [str(pg.id)]
        [entry] = _failed_entries(world.project)
        assert entry.organization_id == world.project.organization_id
        assert entry.metadata["source"] == "public_api"
        assert entry.metadata["project_id"] == str(world.project.id)
        assert entry.metadata["trace_ids"] == [gone]
        assert entry.metadata["count"] == 1
        assert set(entry.metadata) == {
            "source",
            "project_id",
            "workspace_id",
            "api_key_id",
            "trace_ids",
            "count",
        }

    def test_a_single_delete_answering_503_still_audits_the_failure(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=2)
        rch.fail_inserts = True

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _audited_ids(world.project) == []
        [entry] = _failed_entries(world.project)
        assert entry.metadata["trace_ids"] == [trace_id]
        assert entry.metadata["count"] == 1

    def test_a_delete_that_completes_writes_no_failed_entry(
        self, key_client, world, rch, django_capture_on_commit_callbacks
    ):
        trace_id = rch.seed(world.project, n_spans=2)

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(f"{BASE}/{world.project.id}/traces/{trace_id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _audited_ids(world.project) == [trace_id]
        assert _failed_entries(world.project) == []
