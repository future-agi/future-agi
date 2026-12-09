"""Side-by-side reads accept experiments without runs.

Older experiments keep outputs on the source table. Classic v2 experiments
keep them on the snapshot rows bound to the source examples at creation.
"""

import uuid
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
)
from model_hub.services.column_service import create_experiment_column
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.experiment_run_writes import _digest
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import workspace_context

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def make_dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def make_example(dataset, row, text):
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    return DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        example_id=DatasetVersionItem.example_id_for_legacy_row(row.id),
        legacy_row=row,
        input={"prompt": text},
        expected="expected answer",
        external_id="task-1",
    ), version


def legacy_experiment(dataset, user, row, name, variants):
    """An experiment with variants, each holding one output cell on the row."""
    experiment = ExperimentsTable.objects.create(
        name=name,
        dataset=dataset,
        user=user,
        prompt_config=[],
    )
    for index, (variant, answer) in enumerate(variants):
        table = ExperimentDatasetTable.objects.create(
            name=variant,
            experiment=experiment,
            legacy_prompt_config={"order": index},
        )
        experiment.experiments_datasets.add(table)
        column = Column.objects.create(
            name=f"{variant}-output",
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(table.id),
        )
        table.columns.add(column)
        Cell.objects.create(
            dataset=dataset,
            column=column,
            row=row,
            value=answer,
            status=CellStatus.PASS.value,
            prompt_tokens=7,
            completion_tokens=13,
            response_time=1.5,
        )
    return experiment


@pytest.fixture
def legacy(organization, workspace, user):
    dataset = make_dataset(organization, workspace, user)
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    example, version = make_example(dataset, row, "Hello")
    first = legacy_experiment(
        dataset, user, row, "Older", [("a", "old-a"), ("b", "old-b")]
    )
    second = legacy_experiment(dataset, user, row, "Newer", [("c", "new-c")])
    return dataset, row, example, version, first, second


@pytest.fixture
def classic_snapshot(auth_client, organization, workspace, user):
    """Create a classic v2 experiment and save outputs where its worker would."""
    dataset = make_dataset(organization, workspace, user)
    prompt = Column.objects.create(
        dataset=dataset,
        name="Script",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(prompt.id)]
    dataset.save(update_fields=["column_order"])
    rows = []
    for order in range(3):
        row = Row.no_workspace_objects.create(dataset=dataset, order=order)
        Cell.objects.create(
            dataset=dataset, column=prompt, row=row, value=f"Script {order + 1}"
        )
        rows.append(row)

    evaluator = EvalTemplate.no_workspace_objects.create(
        name="speech-output-check",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        criteria="Evaluate {{output}}",
        config={"output": "score", "eval_type_id": "Equals"},
    )
    name = "Classic speech experiment"
    messages = [{"role": "user", "content": "{{" + str(prompt.id) + "}}"}]
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow", return_value="stub"
    ) as start:
        response = auth_client.post(
            "/model-hub/experiments/v2/",
            {
                "name": name,
                "dataset_id": str(dataset.id),
                "experiment_type": "tts",
                "prompt_config": [
                    {
                        "model": model,
                        "messages": messages,
                        "output_format": "audio",
                    }
                    for model in ("test-voice-z", "test-voice-a")
                ],
                "user_eval_metrics": [
                    {
                        "name": evaluator.name,
                        "template_id": str(evaluator.id),
                        "config": {"mapping": {"output": "output"}},
                    }
                ],
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    start.assert_called_once()
    experiment = ExperimentsTable.no_workspace_objects.get(dataset=dataset, name=name)
    assert not ExperimentRun.no_workspace_objects.filter(experiment=experiment).exists()

    # The POST captures each source example and its binding to a snapshot row.
    bindings = {
        binding.source_row_id: binding
        for binding in NativeExampleBinding.objects.filter(
            snapshot__experiment=experiment,
            snapshot__snapshot_dataset=experiment.snapshot_dataset,
        ).select_related("version_item")
    }
    row_bindings = [bindings[row.id] for row in rows]
    variants = list(experiment.experiment_datasets.order_by("prompt_config__order"))
    assert len(variants) == 2
    for variant_number, variant in enumerate(variants, start=1):
        column = variant.columns.get(
            dataset=experiment.snapshot_dataset, source=SourceChoices.EXPERIMENT.value
        )
        for row_number, binding in enumerate(row_bindings, start=1):
            Cell.objects.create(
                dataset=experiment.snapshot_dataset,
                column=column,
                row_id=binding.snapshot_row_id,
                value=f"https://example.invalid/{row_number}-{variant_number}.mp3",
                status=CellStatus.PASS.value,
            )
    return dataset, experiment, row_bindings


@pytest.fixture
def snapshotted_legacy(organization, workspace, user):
    dataset = make_dataset(organization, workspace, user)
    input_column = Column.objects.create(
        name="Input",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    rows = []
    for index in range(3):
        row = Row.no_workspace_objects.create(dataset=dataset, order=index)
        Cell.objects.create(
            dataset=dataset, column=input_column, row=row, value="Same input"
        )
        rows.append(row)
    experiment = ExperimentsTable.objects.create(
        name="Snapshot experiment", dataset=dataset, user=user, prompt_config=[]
    )
    snapshot, _, row_map = create_dataset_snapshot(dataset, experiment)
    # Neither the input nor row order identifies the copied row.
    for row in rows:
        copied = row_map[row.id]
        copied.order = 2 - row.order
        copied.save(update_fields=["order"])
    for order, name in enumerate(("a", "b")):
        variant = ExperimentDatasetTable.objects.create(
            name=name, experiment=experiment, legacy_prompt_config={"order": order}
        )
        experiment.experiments_datasets.add(variant)
        column, _ = create_experiment_column(snapshot, variant.id, name)
        variant.columns.add(column)
        for row in rows:
            Cell.objects.create(
                dataset=snapshot,
                column=column,
                row=row_map[row.id],
                value=f"{name}-{row.order}",
            )
    return dataset, experiment, rows, row_map


def url(dataset):
    return f"/model-hub/datasets/{dataset.id}/task-compare/"


def lanes(*experiments):
    return ",".join(f"legacy:{e.id}" for e in experiments)


def test_two_legacy_experiments_compare(auth_client, legacy):
    dataset, _, example, _, first, second = legacy
    response = auth_client.get(
        url(dataset),
        {"row": str(example.example_id), "runs": lanes(first, second)},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["row"]["title"] == "Hello"
    assert [lane["run_id"] for lane in result["lanes"]] == [
        f"legacy:{first.id}",
        f"legacy:{second.id}",
    ]
    older, newer = result["lanes"]
    assert older["name"] == "Older"
    assert older["experiment_id"] == str(first.id)
    assert older["ran_row"] is True
    assert [t["final_answer"] for t in older["trials"]] == ["old-a", "old-b"]
    assert [t["trial"] for t in older["trials"]] == [1, 2]
    assert older["selected_trial"] == 1
    assert older["trials"][0]["tokens"] == 20
    assert older["trials"][0]["wall_ms"] == 1.5
    assert [t["final_answer"] for t in newer["trials"]] == ["new-c"]


@pytest.mark.parametrize("row_kind", ["example-id", "table-row-id"])
def test_classic_v2_legacy_lane_reads_snapshot_outputs(
    auth_client, classic_snapshot, row_kind
):
    dataset, experiment, row_bindings = classic_snapshot
    binding = row_bindings[1]
    row_id = (
        binding.version_item.example_id
        if row_kind == "example-id"
        else binding.source_row_id
    )
    response = auth_client.get(
        url(dataset), {"row": str(row_id), "runs": lanes(experiment)}
    )

    assert response.status_code == 200, response.content
    (lane,) = response.json()["result"]["lanes"]
    assert lane["ran_row"] is True
    assert [trial["final_answer"] for trial in lane["trials"]] == [
        "https://example.invalid/2-1.mp3",
        "https://example.invalid/2-2.mp3",
    ]


def test_legacy_compare_reads_the_bound_snapshot_row(auth_client, snapshotted_legacy):
    dataset, experiment, rows, _ = snapshotted_legacy
    snapshot = experiment.native_snapshot_binding
    assert not ExperimentRun.no_workspace_objects.filter(experiment=experiment).exists()
    example_ids = dict(
        snapshot.examples.values_list("source_row_id", "version_item__example_id")
    )
    for row in rows:
        for row_id in (example_ids[row.id], row.id):
            response = auth_client.get(
                url(dataset), {"row": str(row_id), "runs": lanes(experiment)}
            )
            assert response.status_code == 200, response.content
            result = response.json()["result"]
            assert result["row"]["id"] == str(example_ids[row.id])
            lane = result["lanes"][0]
            assert lane["ran_row"] is True
            assert [t["final_answer"] for t in lane["trials"]] == [
                f"a-{row.order}",
                f"b-{row.order}",
            ]


def test_legacy_compare_matches_a_snapshot_by_source_row_for_another_example(
    auth_client, snapshotted_legacy
):
    dataset, experiment, rows, _ = snapshotted_legacy
    row = rows[1]
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version, legacy_row=row, input={"prompt": "Another example"}
    )
    response = auth_client.get(
        url(dataset), {"row": str(example.example_id), "runs": lanes(experiment)}
    )
    assert response.status_code == 200, response.content
    lane = response.json()["result"]["lanes"][0]
    assert lane["ran_row"] is True
    assert [t["final_answer"] for t in lane["trials"]] == ["a-1", "b-1"]


def test_legacy_compare_without_a_snapshot_reads_the_source_row(
    auth_client, snapshotted_legacy, user
):
    dataset, _, rows, _ = snapshotted_legacy
    row = rows[0]
    older = legacy_experiment(dataset, user, row, "Older", [("a", "source answer")])
    assert not NativeExperimentSnapshot.objects.filter(experiment=older).exists()
    response = auth_client.get(url(dataset), {"row": str(row.id), "runs": lanes(older)})
    assert response.status_code == 200, response.content
    lane = response.json()["result"]["lanes"][0]
    assert lane["ran_row"] is True
    assert [t["final_answer"] for t in lane["trials"]] == ["source answer"]


@pytest.mark.parametrize("unavailable", ["dataset", "row"])
def test_legacy_compare_ignores_unavailable_snapshot_rows(
    auth_client, snapshotted_legacy, unavailable
):
    dataset, experiment, rows, row_map = snapshotted_legacy
    row = rows[0]
    if unavailable == "dataset":
        Dataset.no_workspace_objects.filter(pk=experiment.snapshot_dataset_id).update(
            deleted=True
        )
    else:
        Row.no_workspace_objects.filter(pk=row_map[row.id].id).update(deleted=True)
    response = auth_client.get(
        url(dataset), {"row": str(row.id), "runs": lanes(experiment)}
    )
    assert response.status_code == 200, response.content
    lane = response.json()["result"]["lanes"][0]
    assert lane["ran_row"] is False
    assert lane["trials"] == []


def test_legacy_compare_reads_nothing_when_the_examples_own_copy_is_gone(
    auth_client, snapshotted_legacy
):
    dataset, experiment, rows, row_map = snapshotted_legacy
    first, second = rows[0], rows[1]
    example_id = experiment.native_snapshot_binding.examples.get(
        source_row_id=first.id
    ).version_item.example_id
    # A later version names the same example id on another source row.
    later = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=later,
        example_id=example_id,
        legacy_row=second,
        input={"prompt": "Moved"},
    )
    Row.no_workspace_objects.filter(pk=row_map[first.id].id).update(deleted=True)
    response = auth_client.get(
        url(dataset), {"row": str(example_id), "runs": lanes(experiment)}
    )
    assert response.status_code == 200, response.content
    lane = response.json()["result"]["lanes"][0]
    assert lane["ran_row"] is False
    assert lane["trials"] == []


def test_legacy_lane_trial_selection(auth_client, legacy):
    dataset, _, example, _, first, second = legacy
    response = auth_client.get(
        url(dataset),
        {
            "row": str(example.example_id),
            "runs": lanes(first, second),
            "trials": f"legacy:{first.id}:2",
        },
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["lanes"][0]["selected_trial"] == 2
    missing = auth_client.get(
        url(dataset),
        {
            "row": str(example.example_id),
            "runs": lanes(first, second),
            "trials": f"legacy:{first.id}:3",
        },
    )
    assert missing.status_code == 400


def test_legacy_experiment_compares_with_a_native_run(auth_client, legacy):
    dataset, _, example, version, first, _ = legacy
    plan = [{"example_id": str(example.example_id), "trial_number": 1}]
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version,
        task_kind="external",
        status="completed",
        ordinal=1,
        evaluator_versions=[],
        metadata={
            "_futureagi_run_write": {
                "plan": {"identities": plan, "plan_hash": _digest(plan)}
            }
        },
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=example.example_id,
        trial_number=1,
        status="completed",
        output="native-answer",
        latency_ms=10,
        token_usage={"total_tokens": 20},
        score_refs=[],
    )
    response = auth_client.get(
        url(dataset),
        {"row": str(example.example_id), "runs": f"{run.id},legacy:{first.id}"},
    )
    assert response.status_code == 200, response.content
    native, old = response.json()["result"]["lanes"]
    assert native["run_id"] == str(run.id)
    assert native["trials"][0]["final_answer"] == "native-answer"
    assert old["run_id"] == f"legacy:{first.id}"
    assert [t["final_answer"] for t in old["trials"]] == ["old-a", "old-b"]


def test_legacy_lane_without_a_cell_on_the_row_did_not_run(
    auth_client, legacy, organization, workspace, user
):
    dataset, _, example, _, first, _ = legacy
    other_row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    other, _ = make_example(dataset, other_row, "World")
    response = auth_client.get(
        url(dataset),
        {"row": str(other.example_id), "runs": lanes(first)},
    )
    assert response.status_code == 200, response.content
    lane = response.json()["result"]["lanes"][0]
    assert lane["ran_row"] is False
    assert lane["trials"] == []
    assert lane["not_run_reason"] == "Experiment did not include this row"


def test_legacy_error_cell_is_an_error_trial(auth_client, legacy):
    dataset, row, example, _, first, _ = legacy
    Cell.objects.filter(row=row, value="old-a").update(
        status=CellStatus.ERROR.value, value="boom"
    )
    response = auth_client.get(
        url(dataset),
        {"row": str(example.example_id), "runs": lanes(first)},
    )
    assert response.status_code == 200, response.content
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["outcome"] == "error"
    assert trial["error"] == "boom"


def test_legacy_experiment_of_another_dataset_is_not_found(
    auth_client, legacy, organization, workspace, user
):
    dataset, _, example, _, first, _ = legacy
    other = make_dataset(organization, workspace, user)
    row = Row.no_workspace_objects.create(dataset=other, order=0)
    foreign = legacy_experiment(other, user, row, "Foreign", [("x", "x-out")])
    response = auth_client.get(
        url(dataset),
        {"row": str(example.example_id), "runs": lanes(first, foreign)},
    )
    assert response.status_code == 404


def test_legacy_experiment_in_another_workspace_is_not_found(
    auth_client, legacy, organization, user
):
    dataset, _, example, _, first, second = legacy
    dataset.workspace = Workspace.objects.create(
        organization=organization, name="Other", created_by=user
    )
    dataset.save()
    response = auth_client.get(
        url(dataset),
        {"row": str(example.example_id), "runs": lanes(first, second)},
    )
    assert response.status_code == 404


def test_deleted_or_unknown_legacy_experiment_is_not_found(auth_client, legacy):
    dataset, _, example, _, first, second = legacy
    second.deleted = True
    second.save()
    for runs in (
        lanes(first, second),
        f"legacy:{first.id},legacy:{uuid.uuid4()}",
    ):
        response = auth_client.get(
            url(dataset), {"row": str(example.example_id), "runs": runs}
        )
        assert response.status_code == 404


def test_malformed_legacy_lane_is_refused(auth_client, legacy):
    dataset, _, example, _, first, _ = legacy
    for runs in (f"legacy:{first.id},legacy:nope", f"legacy:,legacy:{first.id}"):
        response = auth_client.get(
            url(dataset), {"row": str(example.example_id), "runs": runs}
        )
        assert response.status_code == 400


def test_legacy_lanes_can_be_reviewed(auth_client, legacy):
    dataset, _, example, _, first, second = legacy
    params = {"row": str(example.example_id), "runs": lanes(first, second)}
    assert auth_client.get(url(dataset) + "review/", params).status_code == 200
    response = auth_client.post(
        url(dataset) + "review/",
        {
            "row_id": str(example.example_id),
            "run_ids": [f"legacy:{first.id}", f"legacy:{second.id}"],
            "viewed": True,
            "verdict": {
                "left_run_id": f"legacy:{first.id}",
                "right_run_id": f"legacy:{second.id}",
                "choice": "left",
            },
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["viewed"] is True


def test_legacy_compare_accepts_the_row_id_of_the_dataset_table(auth_client, legacy):
    dataset, row, example, _, first, second = legacy
    params = {"row": str(row.id), "runs": lanes(first, second)}
    response = auth_client.get(url(dataset), params)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["row"]["id"] == str(example.example_id)
    assert result["row"]["title"] == "Hello"
    assert auth_client.get(url(dataset) + "review/", params).status_code == 200


def test_legacy_compare_refuses_a_table_row_of_another_dataset(
    auth_client, legacy, organization, workspace, user
):
    dataset, _, _, _, first, second = legacy
    other = make_dataset(organization, workspace, user)
    stray = Row.no_workspace_objects.create(dataset=other, order=0)
    make_example(other, stray, "Elsewhere")
    response = auth_client.get(
        url(dataset), {"row": str(stray.id), "runs": lanes(first, second)}
    )
    assert response.status_code == 404


def tenant_classic_snapshot(dataset, owner):
    """Build the stored shape of an inline v2 experiment without an ExperimentRun."""
    with workspace_context(dataset.workspace, dataset.organization, owner):
        row = Row.objects.create(dataset=dataset, order=0)
        prompt = Column.objects.create(
            dataset=dataset,
            name="Input",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(dataset=dataset, row=row, column=prompt, value="Example")
        experiment = ExperimentsTable.objects.create(
            dataset=dataset, user=owner, name="Inline image", experiment_type="image"
        )
        snapshot, _, _ = create_dataset_snapshot(dataset, experiment)
        binding = NativeExampleBinding.objects.select_related(
            "version_item", "snapshot_row"
        ).get(snapshot__experiment=experiment, source_row_id=row.id)
        variant = ExperimentDatasetTable.objects.create(
            experiment=experiment, name="Inline variant"
        )
        ExperimentPromptConfig.objects.create(
            experiment_dataset=variant,
            name=variant.name,
            model="test-image-model",
            messages=[{"role": "user", "content": "Draw a circle"}],
        )
        output, _ = create_experiment_column(snapshot, variant.id, variant.name)
        variant.columns.add(output)
        Cell.objects.create(
            dataset=snapshot,
            row=binding.snapshot_row,
            column=output,
            value="snapshot-only-output",
            status=CellStatus.PASS.value,
        )
    return experiment, binding


@pytest.mark.parametrize("tenant", ["other-workspace", "other-organization"])
def test_foreign_classic_snapshot_experiment_is_not_found(
    auth_client, legacy, organization, user, tenant
):
    dataset, _, example, _, first, _ = legacy
    owner = user
    if tenant == "other-organization":
        organization = Organization.objects.create(name="Other organization")
        owner = User.objects.create_user(
            email=f"snapshot-{uuid.uuid4().hex}@example.com",
            name="Other owner",
            organization=organization,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=owner,
            organization=organization,
            defaults={"role": OrganizationRoles.OWNER, "level": Level.OWNER},
        )
    other_workspace = Workspace.objects.create(
        organization=organization, name="Other workspace", created_by=owner
    )
    foreign_dataset = make_dataset(organization, other_workspace, owner)
    foreign, _ = tenant_classic_snapshot(foreign_dataset, owner)

    response = auth_client.get(
        url(dataset), {"row": str(example.example_id), "runs": lanes(first, foreign)}
    )

    assert response.status_code == 404, response.content
    assert response.json()["detail"] == "Experiment not found on this dataset"


def test_classic_snapshot_compare_hides_source_moved_to_unreadable_workspace(
    auth_client, organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user)
    experiment, binding = tenant_classic_snapshot(dataset, user)
    other_workspace = Workspace.objects.create(
        organization=organization, name="Restricted workspace", created_by=user
    )
    # The stock caller is an org owner; make access depend on workspace membership.
    OrganizationMembership.no_workspace_objects.filter(
        organization=organization, user=user
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        workspace=workspace, user=user
    ).update(role=OrganizationRoles.WORKSPACE_MEMBER, level=Level.WORKSPACE_MEMBER)
    assert user.can_read_from_workspace(workspace)
    assert not user.can_read_from_workspace(other_workspace)

    params = {"row": str(binding.version_item.example_id), "runs": lanes(experiment)}
    before = auth_client.get(url(dataset), params)
    assert before.status_code == 200, before.content
    assert before.json()["result"]["lanes"][0]["ran_row"] is True
    dataset.workspace = other_workspace
    dataset.save(update_fields=["workspace"])

    response = auth_client.get(url(dataset), params)

    assert response.status_code == 404, response.content
    assert response.json()["detail"] == "Dataset not found"


@pytest.mark.parametrize("tenant_field", ["workspace", "organization"])
def test_classic_snapshot_compare_omits_output_from_mismatched_snapshot_tenant(
    auth_client, organization, workspace, user, tenant_field
):
    dataset = make_dataset(organization, workspace, user)
    experiment, binding = tenant_classic_snapshot(dataset, user)
    if tenant_field == "workspace":
        other = Workspace.objects.create(
            organization=organization, name="Other workspace", created_by=user
        )
    else:
        other = Organization.objects.create(name="Other organization")
    example_id = str(binding.version_item.example_id)
    params = {"row": example_id, "runs": lanes(experiment)}
    before = auth_client.get(url(dataset), params)
    assert before.status_code == 200, before.content
    assert [
        t["final_answer"] for t in before.json()["result"]["lanes"][0]["trials"]
    ] == ["snapshot-only-output"]
    # Snapshot capture refuses mismatched tenants. Change just one tenant field
    # after capture, leaving the binding and its output intact.
    updated = Dataset.no_workspace_objects.filter(
        pk=experiment.snapshot_dataset_id
    ).update(**{f"{tenant_field}_id": other.pk})
    assert updated == 1

    response = auth_client.get(url(dataset), params)

    # The source example and experiment stay visible; their foreign output doesn't.
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["row"]["id"] == example_id
    (lane,) = result["lanes"]
    assert lane["run_id"] == lanes(experiment)
    assert lane["ran_row"] is False
    assert lane["trials"] == []
