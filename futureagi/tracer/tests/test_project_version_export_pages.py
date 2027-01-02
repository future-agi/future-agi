"""The run export reads eval and annotation scores only for the runs it returns."""

import csv
import io
import uuid
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.models.choices import (
    AnnotationTypeChoices,
    QueueItemSourceType,
    ScoreSource,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.score import Score
from tfc.utils.pagination import MAX_PAGE_SIZE
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project_version import ProjectVersionWinner
from tracer.models.trace import Trace
from tracer.serializers.project import ProjectVersionExportSerializer
from tracer.tests.test_project_version_pagination import _seed_project_versions

EXPORT_URL = "/tracer/project-version/get_export_data/"
BY_NAME = [{"column_id": "run_name", "direction": "asc"}]
# Average eval score of each seeded run, in percent, and its annotation score.
EVAL_SCORES = [30.0, 50.0, 10.0, 40.0, 20.0]
LABEL_SCORES = [3.0, 5.0, 1.0, 4.0, 2.0]
# Winner rank of the first four seeded runs. The fifth is unranked, which reads 0.
RANKS = [2, 4, 1, 3]


def _post(client, project, query="", **body):
    return client.post(
        f"{EXPORT_URL}{query}", {"project_id": str(project.id), **body}, format="json"
    )


def _export(client, project, query="", **body):
    response = _post(client, project, query, **body)
    assert response.status_code == status.HTTP_200_OK
    text = b"".join(response.streaming_content).decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def _ids(rows):
    return [row["id"] for row in rows]


def _pages(client, project, count, **body):
    """Run ids of the first ``count`` pages of two runs."""
    return [
        _ids(_export(client, project, f"?page_number={page}&page_size=2", **body))
        for page in range(count)
    ]


def _score_reads(queries):
    return [
        query["sql"] for query in queries if f'"{Score._meta.db_table}"' in query["sql"]
    ]


def _run_ids_in_sql(run_ids, sql):
    """Match UUIDs in SQL rendered by psycopg3, which omits UUID hyphens."""
    return [
        run_id for run_id in run_ids if run_id in sql or uuid.UUID(run_id).hex in sql
    ]


def _filter(column_id, filter_op, filter_value, filter_type, col_type=None):
    config = {
        "filter_type": filter_type,
        "filter_op": filter_op,
        "filter_value": filter_value,
    }
    if col_type:
        config["col_type"] = col_type
    return {"column_id": column_id, "filter_config": config}


def _sort(column_id, direction, col_type=None):
    item = {"column_id": str(column_id), "direction": direction}
    if col_type:
        item["col_type"] = col_type
    return item


def _rank_runs(scored, ranks):
    """Store ``ranks`` for the seeded runs in order. Runs past the end get none."""
    return ProjectVersionWinner.objects.create(
        project=scored.project,
        eval_config={"avg_latency_ms": 1},
        winner_version=scored.versions[ranks.index(min(ranks))],
        version_mapper={
            run_id: {"score": 1.0, "rank": rank}
            for run_id, rank in zip(scored.ids, ranks, strict=False)
        },
    )


@pytest.fixture
def scored(db, organization, workspace, user):
    """Five runs, each with one span, one eval result and one annotation."""
    project, versions = _seed_project_versions(
        organization, workspace, len(EVAL_SCORES), with_spans=True
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="Export template",
        organization=organization,
        workspace=workspace,
        config={"type": "score"},
    )
    config = CustomEvalConfig.no_workspace_objects.create(
        name="Export eval",
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Export label",
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
        organization=organization,
        workspace=workspace,
        project=project,
    )
    spans = {
        span.project_version_id: span
        for span in ObservationSpan.no_workspace_objects.filter(project=project)
    }
    for version, eval_score, label_score in zip(
        versions, EVAL_SCORES, LABEL_SCORES, strict=True
    ):
        span = spans[version.id]
        EvalLogger.objects.create(
            trace_id=span.trace_id,
            observation_span=span,
            custom_eval_config=config,
            output_float=eval_score / 100,
        )
        Score.no_workspace_objects.create(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=span,
            label=label,
            value={"value": label_score},
            annotator=user,
            score_source=ScoreSource.HUMAN.value,
            organization=organization,
            workspace=workspace,
        )
    return SimpleNamespace(
        project=project,
        ids=[str(version.id) for version in versions],
        versions=versions,
        config=config,
        label=label,
    )


def test_run_selection_accepts_up_to_one_full_page():
    project_id = str(uuid.uuid4())
    run_ids = [str(uuid.uuid4()) for _ in range(MAX_PAGE_SIZE + 1)]

    largest = ProjectVersionExportSerializer(
        data={"project_id": project_id, "runs_ids": run_ids[:-1]}
    )
    too_large = ProjectVersionExportSerializer(
        data={"project_id": project_id, "runs_ids": run_ids}
    )

    assert largest.is_valid(), largest.errors
    assert not too_large.is_valid()
    assert set(too_large.errors) == {"runs_ids"}


@pytest.mark.django_db
class TestRunExportPages:
    def test_oversized_run_selection_is_refused(self, auth_client, scored):
        response = _post(
            auth_client,
            scored.project,
            runs_ids=[str(uuid.uuid4())] * (MAX_PAGE_SIZE + 1),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_scores_are_read_only_for_the_requested_page(self, auth_client, scored):
        with CaptureQueriesContext(connection) as queries:
            rows = _export(
                auth_client,
                scored.project,
                "?page_number=1&page_size=2",
                sort_params=BY_NAME,
            )

        assert _ids(rows) == scored.ids[2:4]
        assert [float(row[scored.config.name]) for row in rows] == EVAL_SCORES[2:4]
        assert [float(row[scored.label.name]) for row in rows] == LABEL_SCORES[2:4]

        score_reads = _score_reads(queries)
        assert len(score_reads) == 1
        assert f'"{EvalLogger._meta.db_table}"' in score_reads[0]
        scored_runs = _run_ids_in_sql(scored.ids, score_reads[0])
        assert scored_runs == scored.ids[2:4]

    def test_pages_cover_every_run_once_without_a_sort(self, auth_client, scored):
        pages = [
            _ids(
                _export(auth_client, scored.project, f"?page_number={page}&page_size=2")
            )
            for page in range(4)
        ]

        assert [len(page) for page in pages] == [2, 2, 1, 0]
        assert sorted(sum(pages, [])) == sorted(scored.ids)

    @pytest.mark.parametrize("kind", ["eval", "label"])
    @pytest.mark.parametrize("direction", ["asc", "desc"])
    def test_score_sort_orders_runs_across_pages(
        self, auth_client, scored, kind, direction
    ):
        column, col_type = {
            "eval": (scored.config, "EVAL_METRIC"),
            "label": (scored.label, "ANNOTATION_RUNS"),
        }[kind]
        sort_params = [
            {
                "column_id": str(column.id),
                "direction": direction,
                "col_type": col_type,
            }
        ]
        rows = []
        for page in range(3):
            rows += _export(
                auth_client,
                scored.project,
                f"?page_number={page}&page_size=2",
                sort_params=sort_params,
            )

        # The export lists the highest score first for "asc".
        expected = sorted(
            scored.ids,
            key=lambda run_id: EVAL_SCORES[scored.ids.index(run_id)],
            reverse=direction == "asc",
        )
        assert _ids(rows) == expected

    @pytest.mark.parametrize(
        ("direction", "expected"),
        [("asc", [4, 2, 0, 3, 1]), ("desc", [1, 3, 0, 2, 4])],
    )
    def test_rank_sort_orders_runs_across_pages(
        self, auth_client, scored, direction, expected
    ):
        _rank_runs(scored, RANKS)

        pages = _pages(
            auth_client,
            scored.project,
            3,
            sort_params=[*BY_NAME, _sort("rank", direction)],
        )

        assert [len(page) for page in pages] == [2, 2, 1]
        assert sum(pages, []) == [scored.ids[i] for i in expected]

    @pytest.mark.parametrize(
        ("name_direction", "expected"),
        [("asc", [0, 2, 4, 1, 3]), ("desc", [4, 2, 0, 3, 1])],
    )
    def test_other_sorts_order_runs_of_equal_rank(
        self, auth_client, scored, name_direction, expected
    ):
        _rank_runs(scored, [1, 2, 1, 2, 1])

        pages = _pages(
            auth_client,
            scored.project,
            3,
            sort_params=[_sort("rank", "asc"), _sort("run_name", name_direction)],
        )

        assert [len(page) for page in pages] == [2, 2, 1]
        assert sum(pages, []) == [scored.ids[i] for i in expected]

    @pytest.mark.parametrize("col_type", [None, "NORMAL", "SYSTEM_METRIC"])
    def test_rank_filter_fills_each_page(self, auth_client, scored, col_type):
        _rank_runs(scored, RANKS)

        pages = _pages(
            auth_client,
            scored.project,
            3,
            filters=[_filter("rank", "between", [1, 3], "number", col_type)],
            sort_params=BY_NAME,
        )

        assert pages == [[scored.ids[0], scored.ids[2]], [scored.ids[3]], []]

    def test_rank_filter_and_sort_combine_with_a_score_filter(
        self, auth_client, scored
    ):
        _rank_runs(scored, RANKS)

        pages = _pages(
            auth_client,
            scored.project,
            2,
            filters=[
                _filter("rank", "greater_than", 1, "number"),
                _filter(
                    str(scored.config.id), "greater_than", 25, "number", "EVAL_METRIC"
                ),
            ],
            sort_params=[_sort("rank", "desc")],
        )

        assert pages == [[scored.ids[1], scored.ids[3]], [scored.ids[0]]]

    def test_rank_sort_reads_scores_only_for_the_page(self, auth_client, scored):
        _rank_runs(scored, RANKS)

        with CaptureQueriesContext(connection) as queries:
            rows = _export(
                auth_client,
                scored.project,
                "?page_number=0&page_size=2",
                sort_params=[_sort("rank", "desc")],
            )

        page = [scored.ids[1], scored.ids[3]]
        assert _ids(rows) == page
        assert [int(row["rank"]) for row in rows] == [4, 3]
        score_reads = _score_reads(queries)
        assert len(score_reads) == 1
        assert _run_ids_in_sql(scored.ids, score_reads[0]) == page

    @pytest.mark.parametrize("direction", ["asc", "desc"])
    @pytest.mark.parametrize(
        ("column", "col_type"),
        [
            ("unknown", None),
            ("unknown", "EVAL_METRIC"),
            ("unknown", "ANNOTATION_RUNS"),
            ("unknown", "ANNOTATION"),
            ("unknown_choice", "EVAL_METRIC"),
            ("unknown_choice", "ANNOTATION_RUNS"),
            ("label", "EVAL_METRIC"),
            ("eval", "ANNOTATION_RUNS"),
            ("eval_path", "EVAL_METRIC"),
            ("eval", "SYSTEM_METRIC"),
        ],
    )
    def test_unknown_sort_column_is_refused(
        self, auth_client, scored, column, col_type, direction
    ):
        column_id = {
            "unknown": str(uuid.uuid4()),
            "unknown_choice": f"{uuid.uuid4()}**good",
            "label": str(scored.label.id),
            "eval": str(scored.config.id),
            "eval_path": f"{scored.config.id}__score",
        }[column]

        response = _post(
            auth_client,
            scored.project,
            sort_params=[_sort(column_id, direction, col_type)],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"] == {
            "sort_params": [f"Unknown sort column: {column_id}"]
        }

    @pytest.mark.parametrize("direction", ["asc", "desc"])
    def test_choice_sort_orders_runs_by_the_share_of_the_choice(
        self, auth_client, scored, direction
    ):
        template = scored.config.eval_template
        template.choices = ["good", "bad"]
        template.save(update_fields=["choices"])
        results = EvalLogger.objects.filter(custom_eval_config=scored.config)
        results.update(output_float=None, output_str_list=["bad"])
        good = scored.versions[1:4:2]
        results.filter(trace__project_version__in=good).update(output_str_list=["good"])

        pages = _pages(
            auth_client,
            scored.project,
            3,
            sort_params=[
                _sort(f"{scored.config.id}**good", direction, "EVAL_METRIC"),
                *BY_NAME,
            ],
        )

        expected = [0, 2, 4, 1, 3] if direction == "asc" else [1, 3, 0, 2, 4]
        assert sum(pages, []) == [scored.ids[i] for i in expected]

    def test_score_filter_applies_ahead_of_the_page(self, auth_client, scored):
        filters = [
            _filter(str(scored.config.id), "greater_than", 25, "number", "EVAL_METRIC")
        ]

        first, second = (
            _export(
                auth_client,
                scored.project,
                f"?page_number={page}&page_size=2",
                filters=filters,
                sort_params=BY_NAME,
            )
            for page in range(2)
        )

        assert _ids(first) == scored.ids[:2]
        assert _ids(second) == [scored.ids[3]]
        assert float(second[0][scored.label.name]) == LABEL_SCORES[3]

    def test_span_filter_also_limits_the_averages(self, auth_client, scored):
        version = scored.versions[0]
        trace = Trace.no_workspace_objects.get(project_version=version)
        ObservationSpan.no_workspace_objects.create(
            id=f"span-{uuid.uuid4().hex}",
            project=scored.project,
            project_version=version,
            trace=trace,
            name="failed root",
            observation_type="llm",
            latency_ms=90,
            status="ERROR",
        )
        run = {"runs_ids": [scored.ids[0]]}

        [every_span] = _export(auth_client, scored.project, **run)
        [ok_spans] = _export(
            auth_client,
            scored.project,
            filters=[_filter("status", "equals", "OK", "text", "SYSTEM_METRIC")],
            **run,
        )

        assert float(every_span["avg_latency"]) == 50.0
        assert float(ok_spans["avg_latency"]) == 10.0

    def test_spans_without_a_run_keep_their_row(self, auth_client, scored):
        trace = Trace.no_workspace_objects.create(
            project=scored.project, name="No run", metadata={}, input={}, output={}
        )
        ObservationSpan.no_workspace_objects.create(
            id=f"span-{uuid.uuid4().hex}",
            project=scored.project,
            trace=trace,
            name="root",
            observation_type="llm",
            latency_ms=70,
            status="OK",
        )

        rows = {row["id"]: row for row in _export(auth_client, scored.project)}

        assert set(rows) == {*scored.ids, "None"}
        assert float(rows["None"]["avg_latency"]) == 70.0

    def test_run_selection_is_paged(self, auth_client, scored):
        selection = {
            "runs_ids": [scored.ids[4], scored.ids[0], scored.ids[2]],
            "sort_params": BY_NAME,
        }

        first = _export(
            auth_client, scored.project, "?page_number=0&page_size=2", **selection
        )
        second = _export(
            auth_client, scored.project, "?page_number=1&page_size=2", **selection
        )

        assert _ids(first) == [scored.ids[0], scored.ids[2]]
        assert _ids(second) == [scored.ids[4]]

    @pytest.mark.parametrize("runs_ids", [None, []])
    def test_an_empty_selection_exports_every_run(self, auth_client, scored, runs_ids):
        rows = _export(
            auth_client, scored.project, runs_ids=runs_ids, sort_params=BY_NAME
        )

        assert _ids(rows) == scored.ids

    def test_an_export_without_matching_runs_is_empty(self, auth_client, scored):
        unknown_run = str(uuid.uuid4())

        assert _export(auth_client, scored.project, runs_ids=[unknown_run]) == []
        assert _export(auth_client, scored.project, "?page_number=9") == []
