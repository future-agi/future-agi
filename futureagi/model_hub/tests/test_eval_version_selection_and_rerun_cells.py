"""Tests for dataset eval version selection and dynamic-column rerun cell prep."""

import json
from uuid import uuid4

import pytest

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.dataset_eval_version_selection import (
    selected_dataset_eval_version,
)
from model_hub.services.rerun_cells import (
    MISSING_SOURCE_ERROR,
    give_every_rerun_row_a_cell,
    prepare_source_rerun_cells,
)

pytestmark = pytest.mark.django_db


def _make_template(organization, workspace, name: str) -> EvalTemplate:
    return EvalTemplate.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"config": {}},
    )


def _make_version(
    template: EvalTemplate, version_number: int, *, deleted: bool = False
) -> EvalTemplateVersion:
    return EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=version_number,
        config_snapshot={"config": {"v": version_number}},
        deleted=deleted,
    )


def test_selected_dataset_eval_version_resolves_none_latest_and_uuid(
    organization, workspace
):
    template = _make_template(organization, workspace, "versioned-eval")
    v1 = _make_version(template, 1)
    v2 = _make_version(template, 2)
    _make_version(template, 3, deleted=True)

    assert selected_dataset_eval_version(template, None) is None
    assert selected_dataset_eval_version(template, "latest") == v2
    assert selected_dataset_eval_version(template, str(v1.id)) == v1


def test_selected_dataset_eval_version_rejects_deleted_foreign_and_invalid(
    organization, workspace
):
    template = _make_template(organization, workspace, "primary-eval")
    other = _make_template(organization, workspace, "other-eval")
    deleted_v = _make_version(template, 1, deleted=True)
    other_v = _make_version(other, 1)

    with pytest.raises(ValueError, match="UUID or latest"):
        selected_dataset_eval_version(template, "not-a-uuid")
    with pytest.raises(ValueError, match="not found"):
        selected_dataset_eval_version(template, str(deleted_v.id))
    with pytest.raises(ValueError, match="not found"):
        selected_dataset_eval_version(template, str(other_v.id))
    with pytest.raises(ValueError, match="not found"):
        selected_dataset_eval_version(template, str(uuid4()))
    with pytest.raises(ValueError, match="not found"):
        selected_dataset_eval_version(template, "latest")


def test_give_every_rerun_row_a_cell_creates_missing_and_is_idempotent(
    organization, workspace, user
):
    dataset = Dataset.objects.create(
        name="Rerun Cells Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
    )
    dest_col = Column.objects.create(
        name="dest",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXTRACTED_JSON.value,
    )
    row1 = Row.objects.create(dataset=dataset, order=1)
    row2 = Row.objects.create(dataset=dataset, order=2)
    Cell.objects.create(
        dataset=dataset,
        column=dest_col,
        row=row1,
        value="existing",
        status=CellStatus.PASS.value,
    )

    give_every_rerun_row_a_cell([row1.id, row2.id, row2.id], dataset.id, dest_col.id)
    give_every_rerun_row_a_cell([row1.id, row2.id], dataset.id, dest_col.id)

    cells = {
        cell.row_id: cell
        for cell in Cell.objects.filter(column=dest_col, deleted=False)
    }
    assert set(cells.keys()) == {row1.id, row2.id}
    assert cells[row1.id].value == "existing"
    assert cells[row1.id].status == CellStatus.PASS.value
    assert cells[row2.id].value is None
    assert cells[row2.id].status == CellStatus.RUNNING.value


def test_prepare_source_rerun_cells_scopes_missing_source_finalization(
    organization, workspace, user
):
    dataset = Dataset.objects.create(
        name="Scoped Source Rerun Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
    )
    dest_col = Column.objects.create(
        name="dest",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXTRACTED_JSON.value,
    )
    row_with_source = Row.objects.create(dataset=dataset, order=1)
    row_missing_source = Row.objects.create(dataset=dataset, order=2)
    row_unselected = Row.objects.create(dataset=dataset, order=3)
    Cell.objects.create(
        dataset=dataset,
        column=dest_col,
        row=row_unselected,
        value="keep-me",
        status=CellStatus.PASS.value,
    )

    prepare_source_rerun_cells(
        [row_with_source.id],
        dataset.id,
        dest_col.id,
        selected_row_ids=[row_with_source.id, row_missing_source.id],
    )

    cells = {
        cell.row_id: cell
        for cell in Cell.objects.filter(column=dest_col, deleted=False)
    }
    assert cells[row_with_source.id].status == CellStatus.RUNNING.value
    assert cells[row_missing_source.id].status == CellStatus.ERROR.value
    assert json.loads(cells[row_missing_source.id].value_infos) == {
        "reason": MISSING_SOURCE_ERROR
    }
    assert cells[row_unselected.id].value == "keep-me"
    assert cells[row_unselected.id].status == CellStatus.PASS.value
