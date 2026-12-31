"""Regression tests for Wave 10 dataset backend fixes (P1-1, P1-2, P1-8, P2-6, P3)."""

import uuid
from unittest.mock import Mock, patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.row_generation import GenerationOutputError
from model_hub.tests.dataset_import_actors import login_client as _login_client
from model_hub.tests.dataset_import_actors import tenant as _tenant
from model_hub.views.develop_dataset import DatatypeConverter, _parse_datetime_value
from tfc.middleware.workspace_context import clear_workspace_context


def test_parse_datetime_value_accepts_iso8601_utc_and_offsets():
    dt_z = _parse_datetime_value("2024-03-01T10:30:00Z")
    assert dt_z is not None
    assert dt_z.strftime("%Y-%m-%d %H:%M:%S") == "2024-03-01 10:30:00"

    dt_offset = _parse_datetime_value("2024-03-01T12:30:00+02:00")
    assert dt_offset is not None
    assert dt_offset.strftime("%Y-%m-%d %H:%M:%S") == "2024-03-01 10:30:00"

    assert _parse_datetime_value("2024-02-31T10:30:00Z") is None
    assert _parse_datetime_value("0001-01-01T00:00:00+05:30") is None
    assert _parse_datetime_value("9999-12-31T23:59:59-05:30") is None


def test_parse_datetime_value_unix_timestamps_and_compact_digit_formats():
    cases = [
        ("1722101263", "2024-07-27 17:27:43"),
        ("1704067200", "2024-01-01 00:00:00"),
        ("1722101263000", "2024-07-27 17:27:43"),
        ("1704067200000", "2024-01-01 00:00:00"),
        ("20240727", "2024-07-27 00:00:00"),
        ("20240727123456", "2024-07-27 12:34:56"),
    ]
    for raw, expected in cases:
        parsed = _parse_datetime_value(raw)
        assert parsed is not None, f"Failed to parse {raw!r}"
        assert parsed.strftime("%Y-%m-%d %H:%M:%S") == expected


def test_converter_single_cell_rejects_corrupt_boolean_json_and_blank_array():
    from types import SimpleNamespace

    bool_converter = DatatypeConverter(DataTypeChoices.BOOLEAN.value)
    for bad in ("maybe", "", None):
        res = bool_converter._convert_single_cell(SimpleNamespace(id="c1", value=bad))
        assert res.success is False
        assert res.status == CellStatus.ERROR.value

    json_converter = DatatypeConverter(DataTypeChoices.JSON.value)
    for bad in ("{bad-json", "", None):
        res = json_converter._convert_single_cell(SimpleNamespace(id="c2", value=bad))
        assert res.success is False
        assert res.status == CellStatus.ERROR.value

    array_converter = DatatypeConverter(DataTypeChoices.ARRAY.value)
    for bad in ("", None):
        res = array_converter._convert_single_cell(SimpleNamespace(id="c3", value=bad))
        assert res.success is False
        assert res.status == CellStatus.ERROR.value


@pytest.mark.django_db
def test_get_dataset_table_returns_column_roles_and_edit_behavior_persists_them(
    auth_client, workspace
):
    dataset = Dataset.no_workspace_objects.create(
        name=f"Role dataset {uuid.uuid4()}",
        organization=workspace.organization,
        workspace=workspace,
        user=workspace.created_by,
        column_order=[],
        column_config={},
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    expected_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="answer",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    eval_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="score",
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.EVALUATION.value,
    )
    dataset.column_order = [str(input_col.id), str(expected_col.id), str(eval_col.id)]
    dataset.column_config = {
        str(input_col.id): {"is_visible": True, "is_frozen": None, "role": "input"},
        str(expected_col.id): {"is_visible": True, "is_frozen": None},
        # Generated columns must never expose a role even if config has one.
        str(eval_col.id): {"is_visible": True, "is_frozen": None, "role": "metadata"},
    }
    dataset.save(update_fields=["column_order", "column_config"])

    table_url = f"/model-hub/develops/{dataset.id}/get-dataset-table/"
    resp = auth_client.get(table_url, {"column_config_only": "true"})
    assert resp.status_code == status.HTTP_200_OK, resp.content
    by_id = {col["id"]: col for col in resp.json()["result"]["column_config"]}
    assert by_id[str(input_col.id)]["role"] == "input"
    assert by_id[str(expected_col.id)]["role"] is None
    assert by_id[str(eval_col.id)]["role"] is None

    behavior_url = f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/"
    set_resp = auth_client.put(
        behavior_url,
        {"column_config": {str(expected_col.id): {"role": "expected"}}},
        format="json",
    )
    assert set_resp.status_code == status.HTTP_200_OK, set_resp.content

    resp_after = auth_client.get(table_url, {"column_config_only": "true"})
    by_id_after = {
        col["id"]: col for col in resp_after.json()["result"]["column_config"]
    }
    assert by_id_after[str(expected_col.id)]["role"] == "expected"
    assert by_id_after[str(input_col.id)]["role"] == "input"

    clear_resp = auth_client.put(
        behavior_url,
        {"column_config": {str(input_col.id): {"role": "none"}}},
        format="json",
    )
    assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.content
    resp_cleared = auth_client.get(table_url, {"column_config_only": "true"})
    by_id_cleared = {
        col["id"]: col for col in resp_cleared.json()["result"]["column_config"]
    }
    assert by_id_cleared[str(input_col.id)]["role"] is None

    bad_role_resp = auth_client.put(
        behavior_url,
        {"column_config": {str(input_col.id): {"role": "bogus"}}},
        format="json",
    )
    assert bad_role_resp.status_code == status.HTTP_400_BAD_REQUEST

    non_user_resp = auth_client.put(
        behavior_url,
        {"column_config": {str(eval_col.id): {"role": "input"}}},
        format="json",
    )
    assert non_user_resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_lenient_conversion_preserves_bad_boolean_json_array_and_converts_iso_datetime(
    auth_client, workspace
):
    dataset = Dataset.no_workspace_objects.create(
        name=f"Convert dataset {uuid.uuid4()}",
        organization=workspace.organization,
        workspace=workspace,
        user=workspace.created_by,
        column_order=[],
        column_config={},
    )
    bool_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="flag",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    json_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="payload",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dt_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="created",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    r1 = Row.no_workspace_objects.create(dataset=dataset, order=1)
    r2 = Row.no_workspace_objects.create(dataset=dataset, order=2)
    r3 = Row.no_workspace_objects.create(dataset=dataset, order=3)

    b_ok = Cell.no_workspace_objects.create(
        dataset=dataset, column=bool_col, row=r1, value="true"
    )
    b_bad = Cell.no_workspace_objects.create(
        dataset=dataset, column=bool_col, row=r2, value="maybe"
    )
    b_empty = Cell.no_workspace_objects.create(
        dataset=dataset, column=bool_col, row=r3, value=""
    )

    j_ok = Cell.no_workspace_objects.create(
        dataset=dataset, column=json_col, row=r1, value='{"a": 1}'
    )
    j_bad = Cell.no_workspace_objects.create(
        dataset=dataset, column=json_col, row=r2, value="{bad-json"
    )
    j_empty = Cell.no_workspace_objects.create(
        dataset=dataset, column=json_col, row=r3, value=""
    )

    d_z = Cell.no_workspace_objects.create(
        dataset=dataset, column=dt_col, row=r1, value="2024-03-01T10:30:00Z"
    )
    d_off = Cell.no_workspace_objects.create(
        dataset=dataset, column=dt_col, row=r2, value="2024-03-01T12:30:00+02:00"
    )

    # Preview for ISO-8601 datetime succeeds with 0 invalid entries.
    preview_dt = auth_client.put(
        f"/model-hub/develops/{dataset.id}/update_column_type/{dt_col.id}/",
        {"new_column_type": DataTypeChoices.DATETIME.value, "preview": True},
        format="json",
    )
    assert preview_dt.status_code == status.HTTP_200_OK, preview_dt.content
    assert preview_dt.json()["result"]["invalid_count"] == 0

    with patch(
        "model_hub.views.develop_dataset.perform_conversion.apply_async",
        side_effect=RuntimeError("sync fallback"),
    ):
        for col, target_type in (
            (bool_col, DataTypeChoices.BOOLEAN.value),
            (json_col, DataTypeChoices.JSON.value),
            (dt_col, DataTypeChoices.DATETIME.value),
        ):
            res = auth_client.put(
                f"/model-hub/develops/{dataset.id}/update_column_type/{col.id}/",
                {
                    "new_column_type": target_type,
                    "preview": False,
                    "force_update": True,
                },
                format="json",
            )
            assert res.status_code == status.HTTP_200_OK, res.content

    for cell in (b_ok, b_bad, b_empty, j_ok, j_bad, j_empty, d_z, d_off):
        cell.refresh_from_db()

    assert (b_ok.value, b_ok.status) == ("true", CellStatus.PASS.value)
    assert (b_bad.value, b_bad.status) == ("maybe", CellStatus.ERROR.value)
    assert (b_empty.value, b_empty.status) == ("", CellStatus.ERROR.value)

    assert (j_ok.value, j_ok.status) == ('{"a": 1}', CellStatus.PASS.value)
    assert (j_bad.value, j_bad.status) == ("{bad-json", CellStatus.ERROR.value)
    assert (j_empty.value, j_empty.status) == ("", CellStatus.ERROR.value)

    assert (d_z.value, d_z.status) == ("2024-03-01 10:30:00", CellStatus.PASS.value)
    assert (d_off.value, d_off.status) == ("2024-03-01 10:30:00", CellStatus.PASS.value)


@pytest.mark.django_db
def test_dataset_imports_returns_400_on_generation_output_error(monkeypatch):
    from model_hub.services import dataset_imports

    actor = _tenant("gen-err-owner")
    clear_workspace_context()
    dataset = Dataset.no_workspace_objects.create(
        name=f"Gen err target {uuid.uuid4()}",
        organization=actor["org"],
        workspace=actor["workspace"],
        user=actor["user"],
    )
    Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    error_message = (
        "The model's answer was not JSON. No rows were added. "
        "Try again or choose another model."
    )
    monkeypatch.setattr(
        dataset_imports,
        "generate_batch",
        Mock(side_effect=GenerationOutputError(error_message)),
    )
    client = _login_client(actor)
    response = client.post(
        "/model-hub/datasets/imports/",
        {
            "op": "preview",
            "source": {
                "kind": "generate",
                "basis": "description",
                "description": "Short questions",
                "n": 2,
                "model": "test-model",
                "keep": [],
                "instructions": "",
            },
            "target": {"dataset_id": str(dataset.id)},
        },
        format="json",
    )
    clear_workspace_context()

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    assert body["status"] is False
    assert error_message in str(body)


@pytest.mark.django_db
def test_update_column_type_cross_org_and_missing_return_404(auth_client):
    org_b = Organization.objects.create(name="Foreign Org B")
    owner_b = User.objects.create_user(
        organization=org_b,
        name="Foreign Owner B",
        email=f"foreign-owner-{uuid.uuid4()}@example.test",
    )
    ws_b = Workspace.no_workspace_objects.create(
        organization=org_b,
        created_by=owner_b,
        name="Foreign Workspace B",
        is_default=True,
    )
    foreign_dataset = Dataset.no_workspace_objects.create(
        name=f"Org B dataset {uuid.uuid4()}",
        organization=org_b,
        workspace=ws_b,
        user=owner_b,
        column_order=[],
        column_config={},
    )
    foreign_column = Column.no_workspace_objects.create(
        dataset=foreign_dataset,
        name="secret_col",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )

    resp = auth_client.put(
        f"/model-hub/develops/{foreign_dataset.id}/update_column_type/{foreign_column.id}/",
        {
            "new_column_type": DataTypeChoices.INTEGER.value,
            "preview": False,
            "force_update": True,
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content

    missing_resp = auth_client.put(
        f"/model-hub/develops/{uuid.uuid4()}/update_column_type/{uuid.uuid4()}/",
        {"new_column_type": DataTypeChoices.INTEGER.value, "preview": True},
        format="json",
    )
    assert missing_resp.status_code == status.HTTP_404_NOT_FOUND, missing_resp.content
