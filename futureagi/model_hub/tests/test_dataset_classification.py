"""Classification HTTP contract over persisted immutable run evidence."""

import json
import uuid

import pytest
from django.apps import apps
from django.urls import resolve

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


# The per-dataset access layer (saved grants on top of the workspace role) ships
# with the dataset sharing routes; until secure_dataset_routes wraps this route,
# a workspace viewer is refused by the workspace write check.
def _dataset_acl_route_enabled(dataset) -> bool:
    callback = resolve(_url(dataset)).func
    view_cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
    if view_cls is None:
        return False
    return bool(
        getattr(view_cls, "_dataset_acl_boundary", False)
        or getattr(getattr(view_cls, "put", None), "_dataset_acl_boundary", False)
    )


def _url(dataset):
    return f"/model-hub/datasets/{dataset.id}/classification/"


def _stored(dataset):
    model = apps.get_model("model_hub", "DatasetClassification")
    return model.objects.filter(dataset=dataset)


@pytest.fixture
def classification_world(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Classification examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="Expected label",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        metadata={
            "capture": "http-append-v1",
            "columns": {
                str(column.id): str(column.id),
            },
        },
    )
    labels = [" YES ", "yes", "no", "no", "yes", None, "no"]
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            example_id=uuid.UUID(int=index + 1),
            input={"values": {str(column.id): label}},
        )
        for index, label in enumerate(labels)
    ]
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        expected_items=[(example.example_id, 1) for example in examples],
    )
    outputs = [
        {"intent": " YEP "},
        '```json\n{"intent":"no"}\n```',
        'Answer: {"intent":"NO"}',
        {"intent": "no"},
        {"other": "yes"},
        {"intent": "maybe"},
    ]
    # Seven examples but six outputs intentionally leave one trial missing.
    for index, (example, output) in enumerate(zip(examples, outputs, strict=False)):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            status="completed",
            output=output,
            error={"message": "failed"} if index == 3 else None,
        )
    setup = {
        "truth_column": str(column.id),
        "predicted": "output.intent",
        "positive": "yes",
        "label_map": {"yep": "yes"},
    }
    return dataset, column, run, examples, setup


def test_classification_route_is_registered(classification_world):
    dataset, *_ = classification_world
    assert resolve(_url(dataset)).url_name == "dataset-classification"


def test_unconfigured_read_and_persisted_replacement(
    auth_client,
    classification_world,
):
    dataset, column, run, _, setup = classification_world
    columns = [{"id": str(column.id), "name": "Expected label", "data_type": "text"}]
    response = auth_client.get(_url(dataset))
    assert response.status_code == 200
    assert response.json() == {
        "status": True,
        "result": {
            "setup": None,
            "columns": columns,
        },
    }
    assert _stored(dataset).count() == 0
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 200
    assert response.json()["result"] == {
        "setup": None,
        "columns": columns,
        "runs": {},
        "truth_labels": [],
        "predicted_labels": [],
    }
    response = auth_client.put(
        _url(dataset),
        {
            **setup,
            "positive": " YES ",
            "predicted": " output.intent ",
            "label_map": {" YEP ": " YES ", "same": "same", "blank": " "},
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    assert response.json() == {"status": True, "result": {"setup": setup}}
    assert auth_client.get(_url(dataset)).json()["result"]["setup"] == setup
    assert _stored(dataset).get().setup == setup
    replacement = {**setup, "predicted": "output", "positive": None, "label_map": {}}
    response = auth_client.put(_url(dataset), replacement, format="json")
    assert response.status_code == 200
    assert response.json()["result"] == {"setup": replacement}
    assert _stored(dataset).count() == 1
    assert _stored(dataset).get().setup == replacement


def test_legacy_dataset_setup_replacement(auth_client, classification_world):
    dataset, _, _, _, setup = classification_world
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=None)
    replacement = {**setup, "predicted": "output", "positive": None}
    for expected in (setup, replacement):
        response = auth_client.put(_url(dataset), expected, format="json")
        assert response.status_code == 200, response.content
        assert response.json() == {
            "status": True,
            "result": {"setup": expected},
        }
        assert _stored(dataset).count() == 1
        assert _stored(dataset).get().setup == expected
        assert auth_client.get(_url(dataset)).json()["result"]["setup"] == expected
    dataset.refresh_from_db()
    assert dataset.workspace_id is None


def test_preview_and_saved_metrics_have_exact_fields(
    auth_client,
    classification_world,
):
    dataset, column, run, examples, setup = classification_world
    params = {"runs": str(run.id), **setup, "label_map": json.dumps(setup["label_map"])}
    response = auth_client.get(_url(dataset), params)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert _stored(dataset).count() == 0
    assert result["setup"] == setup
    assert result["truth_labels"] == ["no", "yes"]
    assert result["predicted_labels"] == ["maybe", "no", "yep"]
    metric = result["runs"][str(run.id)]
    interval = metric["accuracy"]["ci"]
    assert {key: round(value, 12) for key, value in interval.items()} == {
        "low": 0.207654955126,
        "high": 0.938509684724,
    }
    assert metric == {
        "n": 3,
        "unparsed": 2,
        "correct": 2,
        "accuracy": {"value": 2 / 3, "ci": interval},
        "macro_f1": 2 / 3,
        "classes": [
            {
                "label": "yes",
                "precision": 1.0,
                "recall": 0.5,
                "f1": 2 / 3,
                "support": 2,
                "predicted": 1,
            },
            {
                "label": "no",
                "precision": 0.5,
                "recall": 1.0,
                "f1": 2 / 3,
                "support": 1,
                "predicted": 2,
            },
        ],
        "positive": {
            "label": "yes",
            "precision": 1.0,
            "recall": 0.5,
            "f1": 2 / 3,
            "support": 2,
        },
        "matrix": {
            "labels": ["yes", "no"],
            "cells": [
                {
                    "truth": "yes",
                    "predicted": "yes",
                    "count": 1,
                    "row_ids": [str(examples[0].example_id)],
                },
                {
                    "truth": "yes",
                    "predicted": "no",
                    "count": 1,
                    "row_ids": [str(examples[1].example_id)],
                },
                {
                    "truth": "no",
                    "predicted": "no",
                    "count": 1,
                    "row_ids": [str(examples[2].example_id)],
                },
            ],
        },
    }
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    saved = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert saved.status_code == 200
    assert saved.json() == response.json()
    Column.no_workspace_objects.filter(pk=column.id).update(name="Renamed label")
    assert (
        auth_client.get(_url(dataset), {"runs": str(run.id)}).json()["result"]["runs"]
        == result["runs"]
    )
    params["predicted"] = "output.other"
    assert auth_client.get(_url(dataset), params).status_code == 200
    assert _stored(dataset).get().setup == setup


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize("scope", ["organization", "workspace", "deleted"])
def test_invisible_dataset_returns_not_found(
    auth_client,
    classification_world,
    method,
    scope,
):
    dataset, _, _, _, setup = classification_world
    changes = {"deleted": True}
    if scope == "organization":
        changes = {"organization": Organization.objects.create(name="Other tenant")}
    elif scope == "workspace":
        changes = {
            "workspace": Workspace.objects.create(
                name="Other workspace",
                organization=dataset.organization,
                created_by=dataset.user,
            )
        }
    Dataset.no_workspace_objects.filter(pk=dataset.id).update(**changes)
    response = (
        auth_client.get(_url(dataset))
        if method == "get"
        else auth_client.put(_url(dataset), setup, format="json")
    )
    assert response.status_code == 404
    assert response.json()["result"] == "Dataset not found"


def test_all_run_references_are_authorized_even_without_setup(
    auth_client,
    classification_world,
):
    dataset, _, run, _, _ = classification_world
    foreign = Dataset.no_workspace_objects.create(
        name="Other tenant data",
        user=dataset.user,
        organization=Organization.objects.create(name="Other run tenant"),
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=foreign)
    other = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    response = auth_client.get(
        _url(dataset),
        {
            "runs": f"{run.id},{other.id}",
        },
    )
    assert response.status_code == 404
    assert response.json()["result"] == "Experiment run not found"


@pytest.mark.parametrize("target", ["run", "version"])
def test_deleted_run_evidence_is_not_visible(auth_client, classification_world, target):
    dataset, _, run, _, _ = classification_world
    obj = run if target == "run" else run.dataset_version
    type(obj).no_workspace_objects.filter(pk=obj.id).update(deleted=True)
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 404
    assert response.json()["result"] == "Experiment run not found"


def test_workspace_write_refusal_keeps_saved_setup(
    auth_client,
    classification_world,
    user,
):
    dataset, _, _, _, setup = classification_world
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    OrganizationMembership.no_workspace_objects.filter(
        user=user,
        organization=dataset.organization,
    ).update(role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER)
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=dataset.workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "is_active": True,
        },
    )
    assert user.can_write_to_workspace(dataset.workspace) is False
    assert auth_client.get(_url(dataset)).status_code == 200
    response = auth_client.put(
        _url(dataset),
        {**setup, "positive": None},
        format="json",
    )
    assert response.status_code == 403
    if _dataset_acl_route_enabled(dataset):
        assert response.json()["result"] == "You need edit access to this dataset."
        assert response.json()["missing_permission"] == "edit"
    else:
        # Without the per-dataset access layer the workspace role decides.
        assert response.json()["result"] == "Workspace write access required"
    assert _stored(dataset).get().setup == setup


@pytest.mark.parametrize(
    "extra",
    [
        {"predicted": "output[0]"},
        {"predicted": "output..label"},
        {"predicted": "output.label\nextra"},
        {"truth_column": str(uuid.UUID(int=999))},
        {"truth_column": "invalid"},
        {"label_map": []},
        {"label_map": {"x": {}}},
        {"unknown": True},
        {"positive": []},
    ],
)
def test_invalid_setup_never_replaces_persisted_configuration(
    auth_client,
    classification_world,
    extra,
):
    dataset, _, _, _, setup = classification_world
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    response = auth_client.put(_url(dataset), {**setup, **extra}, format="json")
    assert response.status_code == 400
    assert _stored(dataset).get().setup == setup


@pytest.mark.parametrize(
    "extra,message",
    [
        (
            {"predicted": "label"},
            "Predicted is `output` or a path into it, like output.intent.",
        ),
        ({"truth_column": str(uuid.UUID(int=999))}, "Pick the truth column."),
    ],
)
def test_setup_validation_preserves_caller_messages(
    auth_client,
    classification_world,
    extra,
    message,
):
    dataset, _, _, _, setup = classification_world
    response = auth_client.put(_url(dataset), {**setup, **extra}, format="json")
    assert response.status_code == 400
    assert response.json()["result"] == message


@pytest.mark.parametrize(
    "params",
    [
        {"runs": "bad"},
        {"runs": ","},
        {"runs": ",".join([str(uuid.UUID(int=1))] * 2)},
        {"runs": ",".join(str(uuid.UUID(int=n)) for n in range(1, 10))},
        {"unknown": "x"},
        {"label_map": "not JSON"},
        {"label_map": "[]"},
        {"predicted": "output[0]"},
    ],
)
def test_invalid_query_is_refused(auth_client, classification_world, params):
    dataset, *_ = classification_world
    assert auth_client.get(_url(dataset), params).status_code == 400


def test_foreign_and_deleted_truth_columns_are_rejected(
    auth_client,
    classification_world,
):
    dataset, column, _, _, setup = classification_world
    other = Dataset.no_workspace_objects.create(
        name="Other column owner",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
        column_order=[],
        column_config={},
    )
    foreign = Column.no_workspace_objects.create(
        dataset=other,
        name="Other label",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    for truth in (foreign.id, column.id):
        if truth == column.id:
            Column.no_workspace_objects.filter(pk=column.id).update(deleted=True)
        response = auth_client.put(
            _url(dataset),
            {
                **setup,
                "truth_column": str(truth),
            },
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["result"] == "Pick the truth column."
    assert _stored(dataset).count() == 0


def test_empty_evidence_keeps_null_metrics(auth_client, classification_world):
    dataset, _, run, _, setup = classification_world
    ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 200
    assert response.json()["result"]["runs"][str(run.id)] == {
        "n": 0,
        "unparsed": 0,
        "correct": 0,
        "accuracy": {"value": None, "ci": None},
        "macro_f1": None,
        "classes": [],
        "positive": {
            "label": "yes",
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "support": 0,
        },
        "matrix": {"labels": [], "cells": []},
    }


@pytest.mark.parametrize("damage", ["plan", "outside_plan", "capture"])
def test_incomplete_evidence_is_not_a_success(
    auth_client,
    classification_world,
    damage,
):
    dataset, _, run, _, setup = classification_world
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    if damage == "plan":
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(metadata={})
    elif damage == "capture":
        DatasetVersion.no_workspace_objects.filter(pk=run.dataset_version_id).update(
            metadata={},
        )
    else:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=uuid.uuid4(),
            status="completed",
            output="yes",
        )
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 409
    assert response.json()["result"] == (
        "Immutable run evidence is incomplete or incompatible with classification."
    )


def test_complete_projection_refuses_oversized_evidence(
    auth_client,
    classification_world,
):
    dataset, _, run, examples, setup = classification_world
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    ExperimentRunItem.no_workspace_objects.filter(
        run=run,
        example_id=examples[0].example_id,
    ).update(output="x" * (8 * 1024 * 1024 + 1))
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 503
    assert response.json()["result"] == (
        "Classification evidence exceeds the read bound."
    )


def test_trials_use_captured_truth_and_exact_row_identities(
    auth_client,
    classification_world,
    user,
):
    from model_hub.models.develop_dataset import Cell, Row

    dataset, column, _, examples, setup = classification_world
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, row=row, column=column, value="no")
    DatasetVersionItem.no_workspace_objects.filter(pk=examples[0].id).update(
        legacy_row=row,
    )
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=examples[0].dataset_version,
        created_by=user,
        task_kind="external",
        expected_items=[(examples[0].example_id, trial) for trial in (1, 2)],
    )
    for trial, output in [(1, " YES "), (2, "no")]:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=examples[0].example_id,
            trial_number=trial,
            status="completed",
            output=output,
        )
    response = auth_client.get(
        _url(dataset),
        {
            "runs": str(run.id),
            "truth_column": setup["truth_column"],
            "predicted": "output",
        },
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["truth_labels"] == ["yes"]
    metric = result["runs"][str(run.id)]
    assert (metric["n"], metric["unparsed"], metric["correct"]) == (2, 0, 1)
    assert metric["accuracy"]["value"] == 0.5
    assert metric["macro_f1"] == 1 / 3
    assert metric["positive"] is None
    assert metric["matrix"] == {
        "labels": ["yes", "no"],
        "cells": [
            {
                "truth": "yes",
                "predicted": "yes",
                "count": 1,
                "row_ids": [str(examples[0].example_id)],
            },
            {
                "truth": "yes",
                "predicted": "no",
                "count": 1,
                "row_ids": [str(examples[0].example_id)],
            },
        ],
    }
    from model_hub.serializers.dataset_classification import (
        ClassificationResponseSerializer,
    )

    serializer = ClassificationResponseSerializer(data=response.json())
    assert serializer.is_valid(), serializer.errors
    assert serializer.data == response.json()


def test_nested_output_paths_and_unmatched_positive_class(
    auth_client,
    classification_world,
):
    dataset, _, run, examples, setup = classification_world
    ExperimentRunItem.no_workspace_objects.filter(run=run).update(output=None)
    ExperimentRunItem.no_workspace_objects.filter(
        run=run,
        example_id=examples[0].example_id,
    ).update(output={"result": {"label": "YES"}})
    response = auth_client.get(
        _url(dataset),
        {
            "runs": str(run.id),
            "truth_column": setup["truth_column"],
            "predicted": "output.result.label",
            "positive": "unseen",
        },
    )
    assert response.status_code == 200
    metric = response.json()["result"]["runs"][str(run.id)]
    assert (metric["n"], metric["unparsed"], metric["correct"]) == (1, 4, 1)
    assert metric["accuracy"]["value"] == 1.0
    assert metric["macro_f1"] == 1.0
    assert metric["positive"] == {
        "label": "unseen",
        "precision": 0.0,
        "recall": 0.0,
        "f1": 0.0,
        "support": 0,
    }


def test_every_selected_run_receives_its_own_metrics(
    auth_client,
    classification_world,
    user,
):
    dataset, _, first, examples, setup = classification_world
    second = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=first.dataset_version,
        created_by=user,
        task_kind="external",
        expected_items=[(examples[0].example_id, 1)],
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=second,
        example_id=examples[0].example_id,
        status="completed",
        output={"intent": "yes"},
    )
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    response = auth_client.get(_url(dataset), {"runs": f"{first.id},{second.id}"})
    assert response.status_code == 200
    runs = response.json()["result"]["runs"]
    assert list(runs) == [str(first.id), str(second.id)]
    assert [item["n"] for item in runs.values()] == [3, 1]
    assert [item["accuracy"]["value"] for item in runs.values()] == [2 / 3, 1.0]


def test_oversized_plan_is_unavailable_not_partial(auth_client, classification_world):
    dataset, _, run, _, setup = classification_world
    assert auth_client.put(_url(dataset), setup, format="json").status_code == 200
    metadata = run.metadata
    plan = metadata["_futureagi_run_write"]["plan"]
    plan["identities"] = plan["identities"][:1] * 10001
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(metadata=metadata)
    response = auth_client.get(_url(dataset), {"runs": str(run.id)})
    assert response.status_code == 503
    assert response.json()["result"] == (
        "Run plan exceeds the S1 per-run bound of 10000 identities."
    )
