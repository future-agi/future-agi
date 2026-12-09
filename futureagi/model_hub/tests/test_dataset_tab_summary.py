"""Dataset Summary reads persisted evidence only within the authorized live scope."""

from concurrent.futures import Future
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.run_prompt import RunPrompter
from model_hub.models.score import Score
from model_hub.serializers.develop_annotations import (
    AnnotationSummaryResponseSerializer,
)
from model_hub.tests.test_dataset_stars import _workspace_actor
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db
ENDPOINTS = ("annotation-summary", "eval-stats", "run-prompt-stats")


class _InlineExecutor:
    """Keep real ORM/SQL aggregation on the test transaction's connection."""

    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def map(self, function, values):
        return map(function, values)

    def submit(self, function, *args):
        future = Future()
        try:
            future.set_result(function(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


@pytest.fixture
def scope(db, monkeypatch):
    # Only scheduling and feature admission are substituted, never summary data.
    monkeypatch.setattr(
        "model_hub.views.eval_runner.ThreadPoolExecutor", _InlineExecutor
    )
    monkeypatch.setattr("tfc.utils.functions.ThreadPoolExecutor", _InlineExecutor)
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    owner, foreign = _tenant("summary-owner"), _tenant("summary-foreign")
    clients = [_client(owner), _client(foreign)]
    yield owner, foreign, clients[0], clients[1]
    for client in clients:
        client.stop_workspace_injection()
    clear_workspace_context()


def _url(dataset, endpoint):
    return f"/model-hub/dataset/{dataset.id}/{endpoint}/"


def _result(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _label(owner, name="Quality", kind="numeric", **settings):
    defaults = {
        "numeric": {"step_size": 1, "display_type": "slider"},
        "text": {"placeholder": "Notes"},
        "categorical": {
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    }
    settings = {**defaults.get(kind, {}), **settings}
    return AnnotationsLabels.no_workspace_objects.create(
        organization=owner["org"],
        workspace=owner["workspace"],
        name=name,
        type=kind,
        settings=settings,
        metadata={},
    )


def _score(owner, row, label, value, **overrides):
    return Score.no_workspace_objects.create(
        **{
            "organization": owner["org"],
            "workspace": owner["workspace"],
            "source_type": "dataset_row",
            "dataset_row": row,
            "label": label,
            "value": value,
            "annotator": owner["user"],
            "score_source": "human",
            **overrides,
        }
    )


def _split(dataset, name, rows=()):
    split = DatasetSplit.objects.create(dataset=dataset, name=name)
    DatasetSplitMembership.objects.bulk_create(
        [DatasetSplitMembership(split=split, row=row) for row in rows]
    )
    return split


def _review(result, total, reviewed, annotators):
    assert result["review"] == {
        "total_rows": total,
        "reviewed_rows": reviewed,
        "annotators": annotators,
    }
    # Human inter-rater agreement is not evidence of judge/human agreement.
    assert "judge_agreement" in result
    assert result["judge_agreement"] is None


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "parent", ["foreign_organization", "foreign_workspace", "missing"]
)
def test_summary_parent_requires_authorized_organization_and_workspace(
    scope, endpoint, parent
):
    owner, foreign, client, _ = scope
    if parent == "foreign_organization":
        dataset = foreign["dataset"]
    elif parent == "foreign_workspace":
        workspace = Workspace.no_workspace_objects.create(
            organization=owner["org"],
            name="Private summary workspace",
            created_by=owner["user"],
        )
        dataset = Dataset.no_workspace_objects.create(
            organization=owner["org"],
            workspace=workspace,
            user=owner["user"],
            name="Private summary dataset",
        )
    else:
        dataset = SimpleNamespace(id=uuid4())
    response = client.get(_url(dataset, endpoint))
    assert response.status_code == 404, response.content


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "query",
    [
        {"unexpected": "value"},
        {"split_ids": "not-a-uuid"},
        {"split_ids": ""},
        {"split_ids": f"{uuid4()},"},
        {"version": "not-a-version"},
        {"version": ""},
        {"version": "-1"},
        {"version": "1.5"},
    ],
)
def test_summary_query_is_strict(scope, endpoint, query):
    owner, _, client, _ = scope
    response = client.get(_url(owner["dataset"], endpoint), query)
    assert response.status_code == 400, response.content


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("split_owner", ["foreign", "other_dataset", "missing"])
def test_summary_rejects_any_split_outside_its_parent(scope, endpoint, split_owner):
    owner, foreign, client, _ = scope
    own = _split(owner["dataset"], "own", owner["rows"][:1])
    if split_owner == "missing":
        bad_id = uuid4()
    else:
        dataset = foreign["dataset"]
        if split_owner == "other_dataset":
            dataset = Dataset.no_workspace_objects.create(
                organization=owner["org"],
                workspace=owner["workspace"],
                user=owner["user"],
                name="Another dataset",
            )
        bad_id = _split(dataset, "outside").id
    response = client.get(
        _url(owner["dataset"], endpoint),
        {"split_ids": f"{own.id},{bad_id}"},
    )
    assert response.status_code == 404, response.content


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("selector", ["id", "number"])
def test_summary_refuses_version_without_historical_evidence(scope, endpoint, selector):
    owner, _, client, _ = scope
    version = DatasetVersion.no_workspace_objects.create(dataset=owner["dataset"])
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=owner["rows"][0],
        input={"question": "Saved input, not saved summary evidence"},
    )
    label = _label(owner, min=0, max=10)
    _score(owner, owner["rows"][0], label, {"value": 9})
    response = client.get(
        _url(owner["dataset"], endpoint),
        {"version": str(version.id) if selector == "id" else "1"},
    )
    assert response.status_code == 409, response.content
    assert "histor" in str(response.json()).lower()


def test_annotation_preserves_exact_label_values_and_legacy_header(scope):
    owner, _, client, _ = scope
    quality = _label(owner, min=0, max=10)
    category = _label(
        owner,
        name="Topic",
        kind="categorical",
        options=[{"label": "A"}, {"label": "AA"}],
    )
    for row, value, selected in zip(owner["rows"], (2, 8), ("A", "AA"), strict=True):
        _score(owner, row, quality, {"value": value})
        _score(owner, row, category, {"selected": [selected]})
    result = _result(client.get(_url(owner["dataset"], "annotation-summary")))
    labels = {label["label_name"]: label for label in result["labels"]}
    assert set(labels) == {"Quality", "Topic"}
    numeric = labels["Quality"]
    assert numeric["label_id"] == str(quality.id)
    assert numeric["type"] == "numeric"
    assert numeric["count_records"] == 2
    assert numeric["sum_value"] == 10
    assert numeric["avg_value"] == 5
    assert numeric["range"] == "0-10"
    assert labels["Topic"]["count_records"] == 2
    assert labels["Topic"]["graph_data"] == {"A": 0.5, "AA": 0.5}
    assert result["header"] == {
        "dataset_coverage": 100.0,
        "completion_eta": None,
        "overall_agreement": None,
    }
    _review(result, total=2, reviewed=2, annotators=1)
    serialized = AnnotationSummaryResponseSerializer(
        instance={"status": True, "result": result}
    ).data["result"]
    _review(serialized, total=2, reviewed=2, annotators=1)
    assert serialized["labels"] == result["labels"]
    assert serialized["header"] == result["header"]


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        ("None", {"None": 1.0, "1e2": 0.0, "100.0": 0.0}),
        ("1e2", {"None": 0.0, "1e2": 1.0, "100.0": 0.0}),
        ("['None', '1e2']", {"None": 0.5, "1e2": 0.5, "100.0": 0.0}),
    ],
    ids=["null-like-option", "exponent-like-option", "serialized-list"],
)
def test_annotation_categorical_strings_preserve_exact_options(
    scope, selected, expected
):
    owner, _, client, _ = scope
    label = _label(
        owner,
        name="Literal options",
        kind="categorical",
        options=[{"label": option} for option in expected],
    )
    _score(owner, owner["rows"][0], label, {"selected": selected})
    result = _result(client.get(_url(owner["dataset"], "annotation-summary")))
    assert len(result["labels"]) == 1
    summary = result["labels"][0]
    assert summary["label_id"] == str(label.id)
    assert summary["count_records"] == 1
    assert summary["graph_data"] == expected


def test_annotation_review_counts_distinct_live_humans_with_repeated_queue_votes(scope):
    owner, foreign, client, _ = scope
    reviewer = _workspace_actor(owner, "Member", Level.MEMBER)["user"]
    excluded_reviewer = _workspace_actor(owner, "Member", Level.MEMBER)["user"]
    label = _label(owner, min=0, max=10)
    row = owner["rows"][0]
    for name in ("First queue", "Second queue"):
        queue = AnnotationQueue.no_workspace_objects.create(
            name=name,
            organization=owner["org"],
            workspace=owner["workspace"],
            dataset=owner["dataset"],
        )
        item = QueueItem.no_workspace_objects.create(
            queue=queue,
            organization=owner["org"],
            workspace=owner["workspace"],
            source_type="dataset_row",
            dataset_row=row,
        )
        _score(owner, row, label, {"value": 4}, queue_item=item)
    _score(owner, row, label, {"value": 6}, annotator=reviewer)
    # These persisted records must not inflate either distinct human count.
    for source in ("auto", "api", "imported"):
        _score(
            owner,
            owner["rows"][1],
            _label(owner, name=source, min=0, max=10),
            {"value": 10},
            score_source=source,
            annotator=excluded_reviewer,
        )
    _score(owner, owner["rows"][1], label, {"value": 5}, annotator=None)
    _score(
        owner,
        owner["rows"][1],
        label,
        {"value": 9},
        annotator=excluded_reviewer,
        deleted=True,
    )
    deleted = Row.no_workspace_objects.create(
        dataset=owner["dataset"], order=3, deleted=True
    )
    _score(owner, deleted, label, {"value": 10}, annotator=excluded_reviewer)
    archived_label = _label(owner, name="Archived", min=0, max=10)
    archived_label.deleted = True
    archived_label.save(update_fields=["deleted"])
    _score(
        owner,
        owner["rows"][1],
        archived_label,
        {"value": 1},
        annotator=excluded_reviewer,
    )
    _score(foreign, row, label, {"value": 10})
    result = _result(client.get(_url(owner["dataset"], "annotation-summary")))
    _review(result, total=2, reviewed=1, annotators=2)


@pytest.mark.parametrize("population", ["selected", "empty", "deleted", "foreign_row"])
def test_annotation_split_population_never_falls_back_to_all_rows(scope, population):
    owner, foreign, client, _ = scope
    label = _label(owner, min=0, max=10)
    for row, value in zip(owner["rows"], (2, 8), strict=True):
        _score(owner, row, label, {"value": value})
    deleted = Row.no_workspace_objects.create(
        dataset=owner["dataset"], order=3, deleted=True
    )
    _score(owner, deleted, label, {"value": 10})
    rows = {
        "selected": owner["rows"][:1],
        "empty": [],
        "deleted": [deleted],
        "foreign_row": foreign["rows"],
    }[population]
    split = _split(owner["dataset"], "selection", rows)
    result = _result(
        client.get(
            _url(owner["dataset"], "annotation-summary"), {"split_ids": str(split.id)}
        )
    )
    if population == "selected":
        _review(result, total=1, reviewed=1, annotators=1)
        assert len(result["labels"]) == 1
        assert result["labels"][0]["count_records"] == 1
        assert result["labels"][0]["avg_value"] == 2
    else:
        _review(result, total=0, reviewed=0, annotators=0)
        assert result["labels"] == []
        assert result["annotators"] == []
        assert result["header"]["dataset_coverage"] == 0


def test_annotation_overlapping_splits_count_each_live_row_once(scope):
    owner, _, client, _ = scope
    label = _label(owner, min=0, max=10)
    for row, value in zip(owner["rows"], (2, 8), strict=True):
        _score(owner, row, label, {"value": value})
    first = _split(owner["dataset"], "first", owner["rows"][:1])
    second = _split(owner["dataset"], "second", owner["rows"])
    result = _result(
        client.get(
            _url(owner["dataset"], "annotation-summary"),
            {"split_ids": f"{first.id},{second.id}"},
        )
    )
    _review(result, total=2, reviewed=2, annotators=1)
    assert len(result["labels"]) == 1
    assert result["labels"][0]["count_records"] == 2
    assert result["labels"][0]["avg_value"] == 5


def test_annotation_empty_dataset_is_a_valid_empty_summary(scope):
    owner, _, client, _ = scope
    Row.no_workspace_objects.filter(dataset=owner["dataset"]).delete()
    result = _result(client.get(_url(owner["dataset"], "annotation-summary")))
    _review(result, total=0, reviewed=0, annotators=0)
    assert result["labels"] == []
    assert result["annotators"] == []
    assert result["header"]["dataset_coverage"] == 0


def test_annotation_get_does_not_persist_text_corpus_or_change_evidence(
    scope, monkeypatch
):
    owner, _, client, _ = scope
    label = _label(owner, name="Notes", kind="text", min_length=0, max_length=50)
    _score(owner, owner["rows"][0], label, {"text": "hello"})
    # Avoid NLP resources: this is the corpus returned from the persisted text,
    # not a replacement summary. The GET must not save it to label.metadata.
    monkeypatch.setattr(
        "model_hub.views.develop_annotations.corpus_builder",
        SimpleNamespace(
            build_annotation_corpus=lambda texts: (["hello"], [("hello", 1)], 5, 5, 5)
        ),
    )

    def stored():
        return [
            list(model.no_workspace_objects.order_by("pk").values())
            for model in (AnnotationsLabels, Score, Cell, Row)
        ]

    before = stored()
    with CaptureQueriesContext(connection) as queries:
        first = _result(client.get(_url(owner["dataset"], "annotation-summary")))
        second = _result(client.get(_url(owner["dataset"], "annotation-summary")))
    assert first == second
    assert first["labels"][0]["label_name"] == "Notes"
    assert first["labels"][0]["count_records"] == 1
    assert stored() == before
    writes = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE "))
    ]
    assert writes == []


@pytest.fixture
def stored_cells(scope):
    owner, foreign, _, _ = scope
    dataset = owner["dataset"]
    template = EvalTemplate.no_workspace_objects.create(
        name="Stored verdicts",
        organization=owner["org"],
        workspace=owner["workspace"],
        config={"output": "Pass/Fail"},
        eval_type="code",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Quality check",
        dataset=dataset,
        organization=owner["org"],
        workspace=owner["workspace"],
        template=template,
        config={},
    )
    prompt = RunPrompter.no_workspace_objects.create(
        name="Stored responses",
        dataset=dataset,
        organization=owner["org"],
        workspace=owner["workspace"],
        model="gpt-4",
        messages=[],
        run_prompt_config={},
    )
    columns = [
        Column.no_workspace_objects.create(
            dataset=dataset,
            name=name,
            source=source,
            source_id=str(source_id),
            data_type=DataTypeChoices.TEXT.value,
        )
        for name, source, source_id in (
            ("Verdict", SourceChoices.EVALUATION.value, metric.id),
            ("Response", SourceChoices.RUN_PROMPT.value, prompt.id),
        )
    ]

    def cells(row, value, tokens, elapsed, **extra):
        for column in columns:
            Cell.no_workspace_objects.create(
                dataset=dataset,
                row=row,
                column=column,
                value=value,
                status="pass",
                prompt_tokens=tokens,
                completion_tokens=tokens // 5,
                response_time=elapsed,
                **extra,
            )

    cells(owner["rows"][0], "passed", 10, 1.5)
    cells(owner["rows"][1], "failed", 30, 4.5)
    deleted_row = Row.no_workspace_objects.create(
        dataset=dataset, order=3, deleted=True
    )
    cells(deleted_row, "failed", 900, 90)
    # Keep live cell records on a deleted row, and deleted cells on a live row.
    cells(owner["rows"][0], "failed", 800, 80, deleted=True)
    # Legacy malformed links cannot import another parent's population.
    cells(foreign["rows"][0], "failed", 700, 70)
    return {
        "template": template,
        "metric": metric,
        "prompt": prompt,
        "selected": _split(dataset, "selected", owner["rows"][:1]),
        "empty": _split(dataset, "empty"),
        "deleted": _split(dataset, "deleted", [deleted_row]),
    }


@pytest.mark.parametrize("population", ["all", "selected", "empty", "deleted"])
def test_eval_summary_counts_real_live_cells_within_split(
    scope, stored_cells, population
):
    owner, _, client, _ = scope
    query = (
        {} if population == "all" else {"split_ids": str(stored_cells[population].id)}
    )
    result = _result(client.get(_url(owner["dataset"], "eval-stats"), query))
    entries = [entry for template in result for entry in template["result"]]
    expected_count = {"all": 2, "selected": 1, "empty": 0, "deleted": 0}[population]
    assert sum(entry["total_cells"] for entry in entries) == expected_count
    if expected_count:
        assert len(result) == 1
        assert result[0]["id"] == str(stored_cells["template"].id)
        assert result[0]["name"] == "Stored verdicts"
        assert result[0]["output_type"] == "Pass/Fail"
        assert len(entries) == 1
        assert str(entries[0]["id"]) == str(stored_cells["metric"].id)
        assert entries[0]["output"] == {
            "pass": 50.0 if population == "all" else 100.0,
            "fail": 50.0 if population == "all" else 0.0,
            "pass_count": 1,
            "fail_count": 1 if population == "all" else 0,
        }
        assert result[0]["total_pass_rate"] == entries[0]["output"]["pass"]


@pytest.mark.parametrize("malformed", ["1", "null"], ids=["scalar", "null"])
def test_eval_numeric_choices_retains_valid_stored_cells(
    scope, stored_cells, malformed
):
    owner, _, client, _ = scope
    template = stored_cells["template"]
    template.config = {"output": "choices"}
    template.name = "stored-verdicts"
    template.owner = OwnerChoices.USER.value
    template.choices = ["0", "1"]
    template.multi_choice = False
    template.save(update_fields=["config", "name", "owner", "choices", "multi_choice"])
    cells = Cell.no_workspace_objects.filter(
        dataset=owner["dataset"],
        column__source_id=str(stored_cells["metric"].id),
        deleted=False,
    )
    cells.filter(row=owner["rows"][0]).update(value='["1"]')
    cells.filter(row=owner["rows"][1]).update(value=malformed)

    result = _result(client.get(_url(owner["dataset"], "eval-stats")))
    assert len(result) == 1
    summary = result[0]
    assert summary["id"] == str(template.id)
    assert summary["output_type"] == "score"
    assert summary["is_numeric_eval"] is True
    assert summary["is_numeric_eval_percentage"] is True
    assert summary["total_avg"] == 100.0
    assert summary["result"] == [
        {
            "id": str(stored_cells["metric"].id),
            "name": "Quality check",
            "total_cells": 2,
            "output": {"0": 0, "1": 1},
        }
    ]


@pytest.mark.parametrize("population", ["all", "selected", "empty", "deleted"])
def test_prompt_summary_averages_real_live_cells_within_split(
    scope, stored_cells, population
):
    owner, _, client, _ = scope
    query = (
        {} if population == "all" else {"split_ids": str(stored_cells[population].id)}
    )
    result = _result(client.get(_url(owner["dataset"], "run-prompt-stats"), query))
    expected_tokens, expected_time = {
        "all": (24.0, 3.0),
        "selected": (12.0, 1.5),
        "empty": (0, 0),
        "deleted": (0, 0),
    }[population]
    assert result["avg_tokens"] == expected_tokens
    assert result["avg_time"] == expected_time
    if expected_tokens:
        assert result["prompts"] == [
            {
                "id": str(stored_cells["prompt"].id),
                "name": "Stored responses",
                "input_token": 20.0 if population == "all" else 10.0,
                "output_token": 4.0 if population == "all" else 2.0,
                "total_token": expected_tokens,
            }
        ]
    else:
        assert all(
            prompt["input_token"]
            == prompt["output_token"]
            == prompt["total_token"]
            == 0
            for prompt in result["prompts"]
        )


def test_eval_summary_omits_templates_without_summary_statistics(scope, stored_cells):
    owner, _, client, _ = scope
    unsupported = EvalTemplate.no_workspace_objects.create(
        name="Stored distances",
        organization=owner["org"],
        workspace=owner["workspace"],
        config={"output": "numeric"},
        eval_type="code",
    )
    UserEvalMetric.no_workspace_objects.create(
        name="Distance check",
        dataset=owner["dataset"],
        organization=owner["org"],
        workspace=owner["workspace"],
        template=unsupported,
        config={},
    )
    result = _result(client.get(_url(owner["dataset"], "eval-stats")))
    # A template the summary cannot aggregate is absent, never a null entry
    # that invalidates every other template's evidence.
    assert [entry["id"] for entry in result] == [str(stored_cells["template"].id)]
    assert result[0]["output_type"] == "Pass/Fail"


@pytest.mark.parametrize(
    "endpoint,selector",
    [("eval-stats", "column_ids"), ("run-prompt-stats", "prompt_ids")],
)
def test_summary_child_selection_is_authorized_before_version_refusal(
    scope, endpoint, selector
):
    owner, _, client, _ = scope
    DatasetVersion.no_workspace_objects.create(dataset=owner["dataset"])
    response = client.get(
        _url(owner["dataset"], endpoint), {selector: str(uuid4()), "version": "1"}
    )
    # An unknown selection is not found; it must not be reported as historical.
    assert response.status_code == 404, response.content


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_summary_malformed_dataset_id_is_not_found(scope, endpoint):
    _, _, client, _ = scope
    response = client.get(f"/model-hub/dataset/not-a-dataset/{endpoint}/")
    assert response.status_code == 404, response.content
