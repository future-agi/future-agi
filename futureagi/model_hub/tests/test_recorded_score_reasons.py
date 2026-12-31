"""A recorded score keeps why its evaluator gave it, and the results reads show it."""

import json
from types import SimpleNamespace

import pytest
from django.urls import include, path
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator

from model_hub import urls
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services import results_catalog
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    MAX_SCORE_EXPLANATION,
    evaluator_reason,
)
from model_hub.services.results_catalog import ResultsReadError, bounded_list
from model_hub.services.results_grid import MAX_CELL_EXPLANATION
from model_hub.tests import test_native_run_binding as native_helpers
from model_hub.tests import test_native_run_recording as recording
from model_hub.tests import test_results_launch_reads as reads
from model_hub.views.eval_runner import NativeEvaluationRunner

native_world = native_helpers.native_world

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

REASON = "=The answer names the city the question asks for."


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"reason": "clear"}, "clear"),
        ({"reason": "", "explanation": "from code"}, "from code"),
        ({"reason": "a\x00b\ud800"}, "ab?"),
        ({"reason": "x" * 20000}, "x" * MAX_SCORE_EXPLANATION),
        ({"reason": "  "}, None),
        ({"reason": {"not": "text"}}, None),
        ({}, None),
        (None, None),
    ],
)
def test_the_reason_a_score_keeps(response, expected):
    assert evaluator_reason(response) == expected


def scored(world, monkeypatch, response, status=CellStatus.PASS.value, value="Passed"):
    """One row of a prompt experiment, scored by the runner recorded runs use."""
    metric, _ = native_helpers.add_native_eval(world)
    run = recording.prepared(world)
    link = recording.rows(world)[0]
    recording.start(world, run, link)
    runner = NativeEvaluationRunner(
        dataset=world["dataset"],
        run=run,
        binding=run.native_binding,
        pin=run.evaluator_versions[0],
    )

    def evaluated(row, mappings):
        column = runner._native_result_column()
        reason = runner._create_reason_column(runner.dataset, "", parent_column=column)
        runner._create_reason_cell(
            runner.dataset, reason, row, response, response.get("reason", ""), status
        )
        return response, status, value

    monkeypatch.setattr(runner, "_process_eval_result", evaluated)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **k: SimpleNamespace(allowed=True),
    )
    outcome = runner.evaluate_native_row(
        link.snapshot_row_id, values={}, columns=[], output="Paris", messages=[]
    )
    return run, link, str(metric.id), outcome


def finish(world, run, link, outcome):
    item = recording.record(world, run, link, output="Paris", score_refs=[outcome])
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(status="completed")
    return item


def page(client, world, run, **params):
    grid = reads.result(
        reads.read(
            client, world["dataset"], runs=str(run.id), baseline="none", **params
        )
    )
    return {row["example_id"]: row["results"][str(run.id)] for row in grid["rows"]}


def test_a_prompt_runs_score_keeps_and_shows_its_reason(
    native_world, auth_client, monkeypatch
):
    w = native_world
    run, link, key, outcome = scored(
        w, monkeypatch, {"reason": REASON, "failure": False}
    )
    assert (outcome["status"], outcome["value"]) == ("assessed", 1)
    assert outcome["explanation"] == REASON
    item = finish(w, run, link, outcome)
    assert item.score_refs[0]["explanation"] == REASON
    example = str(item.example_id)

    plain = page(auth_client, w, run)[example]
    assert REASON not in json.dumps(plain)
    assert "explanation" not in plain["scores"][key]

    asked = page(auth_client, w, run, reasons=True)[example]
    assert asked["scores"][key].pop("explanation") == REASON
    # Nothing else of the page changes with the option on.
    assert asked == plain

    whole = page(auth_client, w, run, example_id=example, full=True)[example]
    assert whole["scores"][key]["explanation"] == REASON
    assert whole["trials_detail"][0]["scores"][key]["explanation"] == REASON


def test_a_failed_evaluation_keeps_its_error_text(native_world, monkeypatch):
    _, _, _, outcome = scored(
        native_world,
        monkeypatch,
        {"reason": "Provider timeout" + "y" * 20000},
        status=CellStatus.ERROR.value,
        value=None,
    )
    assert outcome["status"] == "error"
    assert outcome["explanation"].startswith("Provider timeouty")
    assert len(outcome["explanation"]) == MAX_SCORE_EXPLANATION


def test_a_run_recorded_without_reasons_reads_its_own_cell_once_open(
    native_world, auth_client, monkeypatch
):
    w = native_world
    run, link, key, outcome = scored(
        w, monkeypatch, {"reason": REASON, "failure": True}, value="Failed"
    )
    outcome.pop("explanation")
    item = finish(w, run, link, outcome)
    example = str(item.example_id)

    def opened():
        cell = page(auth_client, w, run, example_id=example, full=True)[example]
        return cell["trials_detail"][0]["scores"][key]["explanation"]

    assert opened() == REASON
    listed = page(auth_client, w, run, reasons=True)[example]
    assert "explanation" not in listed["scores"][key]
    # A later run wrote the same cell: its text is not about this score.
    Cell.no_workspace_objects.filter(row_id=link.snapshot_row_id, value=REASON).update(
        value="About another answer", updated_at=timezone.now()
    )
    assert opened() is None


@pytest.fixture
def external(organization, workspace, user):
    dataset, version, examples = reads.seed(organization, workspace, user, 3)
    run, binding = reads.pinned_run(version, examples, user, trials=2)
    for number, example in enumerate(examples):
        for trial in (1, 2):
            reads.record(
                run,
                example,
                trial=trial,
                score_refs=[
                    {
                        "metric_id": str(binding.metric.id),
                        "evaluator_version_id": str(binding.version.id),
                        "status": "assessed",
                        "value": trial - 1,
                        "explanation": f"row {number} try {trial} " + "z" * 5000,
                    }
                ],
            )
    return dataset, run, str(binding.metric.id)


def test_each_try_has_its_reason_and_the_cell_shows_the_failing_ones(
    external, auth_client
):
    dataset, run, key = external
    query = {"runs": str(run.id), "baseline": "none"}
    grid = reads.result(
        reads.read(auth_client, dataset, **query, reasons=True, page_size=1, page=1)
    )
    (row,) = grid["rows"]
    text = row["results"][str(run.id)]["scores"][key]["explanation"]
    assert text.startswith("row 1 try 1 ") and len(text) == MAX_CELL_EXPLANATION
    full = reads.result(
        reads.read(
            auth_client, dataset, **query, example_id=row["example_id"], full=True
        )
    )
    tries = full["rows"][0]["results"][str(run.id)]["trials_detail"]
    assert [t["scores"][key]["explanation"][:11] for t in tries] == [
        "row 1 try 1",
        "row 1 try 2",
    ]


def test_reasons_do_not_count_against_a_reads_byte_limit(
    external, auth_client, monkeypatch
):
    dataset, run, key = external
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    # Six reasons of 5 kB; the scores themselves are far smaller.
    monkeypatch.setattr(results_catalog, "MAX_BYTES", 4 * 20000)
    rows = bounded_list(items.only("id", "score_refs"), ("score_refs",))
    assert sorted(row.score_refs[0]["value"] for row in rows) == [0, 0, 0, 1, 1, 1]
    assert all("explanation" not in row.score_refs[0] for row in rows)
    with pytest.raises(ResultsReadError):
        bounded_list(items, ("score_refs",), reasons=True)
    reads.result(reads.read(auth_client, dataset, runs=str(run.id), baseline="none"))


def test_an_endpoint_runs_second_copy_of_the_reasons_does_not_count_either(
    external, auth_client, monkeypatch
):
    dataset, run, key = external
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    kept = {"output": {"output": "echo"}}
    # As http_run_recording stores a row: its receipts are in the metadata too.
    for item in items:
        http = {**kept, "evaluations": {key: item.score_refs[0]}}
        item.metadata = {"code_sha": "abc", _RUN_KEY: {"http": http}}
        item.save(update_fields=["metadata"])
    monkeypatch.setattr(results_catalog, "MAX_BYTES", 4 * 20000)
    fields = ("score_refs", "metadata")
    rows = bounded_list(items, fields)
    assert len(rows) == 6
    for row in rows:
        assert "explanation" not in row.score_refs[0]
        assert row.metadata == {"code_sha": "abc", _RUN_KEY: {"http": kept}}
    with pytest.raises(ResultsReadError):
        bounded_list(items, fields, reasons=True)
    grid = reads.result(
        reads.read(
            auth_client, dataset, runs=str(run.id), baseline="none", reasons=True
        )
    )
    texts = [
        row["results"][str(run.id)]["scores"][key]["explanation"]
        for row in grid["rows"]
    ]
    assert [text[:11] for text in texts] == [f"row {n} try 1" for n in range(3)]
    # Metadata of another shape is read as stored.
    items.filter(pk=rows[0].pk).update(metadata=["kept"])
    found = {row.pk: row.metadata for row in bounded_list(items, fields)}
    assert found[rows[0].pk] == ["kept"]


@pytest.mark.parametrize("stopped", [True, False])
def test_a_stopped_rows_failed_evaluation_does_not_pass_its_raw_text(
    external, auth_client, stopped
):
    dataset, run, key = external
    raw = "Traceback (most recent call last): provider refused"
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    example = items.first().example_id
    first = items.get(example_id=example, trial_number=1)
    refs = [{**first.score_refs[0], "status": "error", "explanation": raw}]
    refs[0].pop("value")
    items.filter(pk=first.pk).update(score_refs=refs)
    if stopped:
        # The seal of a row whose run was stopped (http_run_recording._end_run).
        items.filter(example_id=example).update(
            status="failed", error={"code": "cancelled", "message": "Stopped."}
        )
    query = {"runs": str(run.id), "baseline": "none"}
    full = reads.result(
        reads.read(auth_client, dataset, **query, example_id=str(example), full=True)
    )
    cell = full["rows"][0]["results"][str(run.id)]
    failed, judged = (trial["scores"][key] for trial in cell["trials_detail"])
    # Only under the status "error" does the page know to word the text itself.
    assert (failed["status"], failed["explanation"]) == (
        ("not_assessed", None) if stopped else ("error", raw)
    )
    assert judged["explanation"].startswith("row ")
    assert cell["scores"][key]["explanation"].startswith("row ")
    grid = reads.result(reads.read(auth_client, dataset, **query, reasons=True))
    assert raw not in json.dumps(grid)


def test_only_the_results_read_publishes_the_reasons_parameter():
    """What scripts/generate-openapi-schema.sh writes for these two reads."""
    names = {"dataset-results", "dataset-result-column-values"}
    routes = [p for p in urls.urlpatterns if getattr(p, "name", None) in names]
    generator = OpenAPISchemaGenerator(
        openapi.Info(title="results", default_version="v1"),
        patterns=[path("model-hub/", include(routes))],
    )
    schema = generator.get_schema(request=None, public=True)
    published = {
        item["get"]["operationId"]: {p["name"]: p for p in item["get"]["parameters"]}
        for item in schema.paths.values()
    }
    assert len(published) == 2
    results = published.pop("dataset_results_read")
    # Declared like its neighbour, which the page already sends.
    for parameter in (results["reasons"], results["ids_only"]):
        assert (parameter["in"], parameter["type"]) == ("query", "boolean")
        assert parameter["required"] is False
    [column_values] = published.values()
    assert "draft" in column_values
    assert "reasons" not in column_values


def test_a_read_that_fits_is_left_as_it_is(external, django_assert_num_queries):
    _, run, _ = external
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    with django_assert_num_queries(3):
        rows = bounded_list(items, ("score_refs",))
    assert all("explanation" in row.score_refs[0] for row in rows)


def test_a_failed_scores_text_and_malformed_references_are_read_as_stored(
    external, monkeypatch
):
    _, run, _ = external
    # Too small for the texts, so they are left out.
    monkeypatch.setattr(results_catalog, "MAX_BYTES", 4 * 5000)
    first, second = ExperimentRunItem.no_workspace_objects.filter(run=run)[:2]
    failed = [{"status": "error", "explanation": "Provider timeout"}, 3, {"a": None}]
    ExperimentRunItem.no_workspace_objects.filter(pk=first.pk).update(score_refs=failed)
    ExperimentRunItem.no_workspace_objects.filter(pk=second.pk).update(score_refs=[])
    found = {
        row.pk: row.score_refs
        for row in bounded_list(
            ExperimentRunItem.no_workspace_objects.filter(run=run), ("score_refs",)
        )
    }
    assert found[first.pk] == failed
    assert found[second.pk] == []
