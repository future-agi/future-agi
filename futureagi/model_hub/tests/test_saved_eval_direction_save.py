"""Saving score direction (higher_is_better) from the saved-evals Scoring editor.

Toggling direction to lower sends higher_is_better=False to
edit_and_run_user_eval with run=False. It is stored in the binding's
run_config without creating a new template version, read back by
get_evals_list, and admitted onto new native experiment run pins so Results
grade and colour scores in the saved direction.
"""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.experiments import ExperimentRun
from model_hub.services.results_catalog import metric_shape
from model_hub.services.results_root_causes import (
    pinned_metric_direction,
    pinned_score_passes,
)
from model_hub.tests.eval_version_rewrite import allow_content_rewrites
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from model_hub.tests.test_dataset_row_runs import result as api_result
from model_hub.tests.test_dataset_row_runs import tried
from model_hub.tests.test_native_run_binding import (
    add_native_eval,
    bind,
    native_world,  # noqa: F401
)
from model_hub.tests.test_saved_eval_scoring_save import (
    _list_row,
    _save,
    _state,
    make_saved_eval,  # noqa: F401
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures(
        "no_external_lookups", "urlconf_loaded_without_workspace_context"
    ),
]


def _direction_request(row, *, higher_is_better, pass_threshold=None):
    config = deepcopy(row["config"])
    config.setdefault("reason_column", False)
    body = {
        "config": config,
        "pinned_version_id": row["pinned_version_id"],
        "error_localizer": row["error_localizer"],
        "save_as_template": False,
        "run": False,
        "higher_is_better": higher_is_better,
    }
    if pass_threshold is not None:
        body["pass_threshold"] = pass_threshold
    return body


def test_saving_lower_is_better_persists_and_reads_back_in_eval_list(
    auth_client, make_saved_eval
):
    metric, (v1, _v2) = make_saved_eval(pinned=True)
    before = _state(metric)
    row = _list_row(auth_client, metric)
    assert row["higher_is_better"] is True
    assert row["pass_threshold"] == 0.7

    response = _save(
        auth_client, metric, _direction_request(row, higher_is_better=False)
    )

    assert response.status_code == 200, response.content
    after = _state(metric)
    expected_config = deepcopy(before["config"])
    expected_config["run_config"]["higher_is_better"] = False
    assert after["config"] == expected_config
    assert after["pinned_version_id"] == v1.id
    assert {k: v for k, v in after.items() if k != "config"} == {
        k: v for k, v in before.items() if k != "config"
    }

    read_back = _list_row(auth_client, metric)
    assert read_back["higher_is_better"] is False
    assert read_back["run_config"]["higher_is_better"] is False
    assert read_back["pass_threshold"] == 0.7
    assert read_back["pinned_version_id"] == str(v1.id)
    assert read_back["version"] == "v1"

    toggled_back = _save(
        auth_client, metric, _direction_request(read_back, higher_is_better=True)
    )
    assert toggled_back.status_code == 200, toggled_back.content
    after_higher = _list_row(auth_client, metric)
    assert after_higher["higher_is_better"] is True
    assert after_higher["run_config"]["higher_is_better"] is True


def test_saving_direction_and_threshold_together_stores_both_without_new_version(
    auth_client, make_saved_eval
):
    metric, (v1, _v2) = make_saved_eval(pinned=True)
    before = _state(metric)
    row = _list_row(auth_client, metric)

    response = _save(
        auth_client,
        metric,
        _direction_request(row, higher_is_better=False, pass_threshold=0.3),
    )

    assert response.status_code == 200, response.content
    after = _state(metric)
    assert after["versions"] == before["versions"] == 2
    assert after["pinned_version_id"] == v1.id
    assert after["config"]["run_config"]["higher_is_better"] is False
    assert after["config"]["run_config"]["pass_threshold"] == 0.3

    read_back = _list_row(auth_client, metric)
    assert read_back["higher_is_better"] is False
    assert read_back["pass_threshold"] == 0.3


@pytest.mark.parametrize("bad_value", ["not-a-bool", None])
def test_invalid_higher_is_better_is_refused_and_changes_nothing(
    auth_client, make_saved_eval, bad_value
):
    metric, _versions = make_saved_eval(pinned=True)
    before = _state(metric)
    row = _list_row(auth_client, metric)

    response = _save(
        auth_client, metric, _direction_request(row, higher_is_better=bad_value)
    )

    assert response.status_code == 400, response.content
    assert _state(metric) == before
    assert _list_row(auth_client, metric)["higher_is_better"] is True


def test_native_run_admits_saved_lower_is_better_direction_into_results(
    auth_client, native_world
):
    metric, version = add_native_eval(native_world)
    metric.model = "gpt-4o-mini"
    metric.save(update_fields=["model"])
    version.output_type_normalized = "percentage"
    version.pass_threshold = 0.5
    with allow_content_rewrites():
        version.save()

    dataset = native_world["dataset"]
    save_response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
        {
            "experiment_id": str(native_world["experiment"].id),
            "config": {
                "mapping": {},
                "reason_column": False,
                "run_config": {"pass_threshold": 0.5},
            },
            "pinned_version_id": str(version.id),
            "error_localizer": False,
            "save_as_template": False,
            "run": False,
            "higher_is_better": False,
        },
        format="json",
    )
    assert save_response.status_code == 200, save_response.content
    metric.refresh_from_db()
    assert metric.config["run_config"]["higher_is_better"] is False

    run = bind(native_world)
    pin = run.evaluator_versions[0]
    assert pin["higher_is_better"] is False
    assert pinned_metric_direction(pin) is False
    assert metric_shape(pin)["higher_is_better"] is False
    assert pinned_score_passes(0.1, pin) is True
    assert pinned_score_passes(0.9, pin) is False

    rows = native_world["source_rows"]
    items = [
        DatasetVersionItem.no_workspace_objects.get(
            dataset_version=run.dataset_version, legacy_row=row
        )
        for row in rows
    ]
    for item, score in zip(items, [0.1, 0.9], strict=True):
        tried(run, item, SimpleNamespace(metric=metric, version=version), score)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(status="completed")

    runs_meta = api_result(
        auth_client.get(reverse("dataset-results-runs", kwargs={"dataset_id": dataset.pk}))
    )
    assert runs_meta["metric_defs"][0]["higher_is_better"] is False

    matrix = api_result(
        auth_client.get(
            reverse("dataset-results", kwargs={"dataset_id": dataset.pk}),
            {"runs": str(run.pk), "baseline": "none", "shape": "matrix"},
        )
    )
    by_id = {row["row_id"]: row["cells"][str(run.pk)] for row in matrix["rows"]}
    assert by_id[str(items[0].example_id)]["trials"] == [True]
    assert by_id[str(items[1].example_id)]["trials"] == [False]

    analysis = api_result(
        auth_client.get(
            reverse("dataset-results-analysis", kwargs={"dataset_id": dataset.pk}),
            {"runs": str(run.pk), "baseline": "none"},
        )
    )
    assert analysis["metrics"][0]["higher_is_better"] is False
