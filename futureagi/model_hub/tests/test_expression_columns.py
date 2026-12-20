"""API and service tests for POST /model-hub/develops/<dataset_id>/add_expression_column/."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models import Organization, Workspace
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.expression_language import Expression, ExpressionError
from model_hub.services.expression_rows import validate_expression_filter
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_dataset_fixture():
    org = Organization.objects.create(name=f"expr-org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"expr-ws-{uuid.uuid4().hex[:8]}", organization=org, is_active=True
    )
    owner = _make_workspace_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.ADMIN,
        prefix="expr-owner",
    )
    viewer = _make_workspace_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.VIEWER,
        prefix="expr-viewer",
    )

    other_org = Organization.objects.create(name=f"other-org-{uuid.uuid4().hex[:8]}")
    other_ws = Workspace.objects.create(
        name=f"other-ws-{uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_active=True,
    )
    outsider = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.ADMIN,
        prefix="expr-outsider",
    )

    dataset = Dataset.no_workspace_objects.create(
        name="expr-ds",
        organization=org,
        workspace=ws,
    )
    col_in = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )
    col_score = Column.no_workspace_objects.create(
        dataset=dataset,
        name="score",
        data_type="integer",
        source="OTHERS",
    )
    dataset.column_order = [str(col_in.id), str(col_score.id)]
    dataset.column_config = {
        str(col_in.id): {"is_visible": True, "is_frozen": None},
        str(col_score.id): {"is_visible": True, "is_frozen": None},
    }
    dataset.save(update_fields=["column_order", "column_config"])

    rows = []
    for idx, (text_val, score_val) in enumerate(
        [("hello", "2"), ("world", "5"), ("future", "10")]
    ):
        row = Row.no_workspace_objects.create(dataset=dataset, order=idx)
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=col_in, value=text_val, status="pass"
        )
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=col_score, value=score_val, status="pass"
        )
        rows.append(row)

    return {
        "org": org,
        "ws": ws,
        "other_org": other_org,
        "other_ws": other_ws,
        "owner": owner,
        "viewer": viewer,
        "outsider": outsider,
        "dataset": dataset,
        "col_in": col_in,
        "col_score": col_score,
        "rows": rows,
    }


def _client(user, org, ws):
    return _jwt_client(user, org, ws)


@pytest.mark.django_db
def test_expression_column_preview_and_create_and_edit_scopes():
    fx = _make_dataset_fixture()
    dataset = fx["dataset"]
    url = f"/model-hub/develops/{dataset.id}/add_expression_column/"

    # 1. Dry-run preview returns computed results without creating a column.
    preview_resp = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {
            "name": "upper_input",
            "expr": "upper(input)",
            "dry_run": True,
            "first_n_rows": 2,
        },
        format="json",
    )
    assert preview_resp.status_code == 200, preview_resp.data
    assert preview_resp.data["status"] is True
    assert preview_resp.data["result"]["data_type"] == "text"
    previews = preview_resp.data["result"]["preview_results"]
    assert len(previews) == 2
    assert [p["output"] for p in previews] == ["HELLO", "WORLD"]
    assert not Column.no_workspace_objects.filter(
        dataset=dataset, name="upper_input", deleted=False
    ).exists()

    # 2. Viewer (read-only workspace member) can preview dry_run=True...
    viewer_preview = _client(fx["viewer"], fx["org"], fx["ws"]).post(
        url,
        {"expr": "score * 2", "dry_run": True, "first_n_rows": 3},
        format="json",
    )
    assert viewer_preview.status_code == 200, viewer_preview.data
    assert viewer_preview.data["result"]["data_type"] == "integer"
    assert [p["output"] for p in viewer_preview.data["result"]["preview_results"]] == [
        "4",
        "10",
        "20",
    ]

    # ...but viewer is refused (403) when attempting to materialize (dry_run=False).
    viewer_write = _client(fx["viewer"], fx["org"], fx["ws"]).post(
        url,
        {"name": "doubled", "expr": "score * 2", "dry_run": False},
        format="json",
    )
    assert viewer_write.status_code == 403
    assert viewer_write.data["status"] is False

    # 3. Owner creates and materializes the expression column.
    create_resp = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {"name": "doubled", "expr": "score * 2", "dry_run": False},
        format="json",
    )
    assert create_resp.status_code == 200, create_resp.data
    result = create_resp.data["result"]
    assert result["data_type"] == "integer"
    assert result["cells"] == 3
    assert "message" in result
    col_id = result["column_id"]

    col = Column.no_workspace_objects.get(id=col_id)
    assert isinstance(col.metadata, dict)
    assert col.metadata["kind"] == "expression"
    assert col.metadata["expr"] == "score * 2"
    dataset.refresh_from_db()
    assert str(col.id) in dataset.column_order
    values_by_order = {
        cell.row.order: cell.value
        for cell in Cell.no_workspace_objects.filter(
            dataset=dataset, column=col, deleted=False
        ).select_related("row")
    }
    assert values_by_order == {0: "4", 1: "10", 2: "20"}

    # 4. Duplicate column name is refused with 400.
    dup_resp = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {"name": "doubled", "expr": "score + 1", "dry_run": False},
        format="json",
    )
    assert dup_resp.status_code == 400
    assert dup_resp.data["status"] is False

    # 5. Scoped re-run (scope="changed") skips unchanged inputs (0 cells) and updates modified rows (1 cell).
    noop_resp = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {
            "column_id": str(col.id),
            "name": "doubled",
            "expr": "score * 2",
            "scope": "changed",
        },
        format="json",
    )
    assert noop_resp.status_code == 200, noop_resp.data
    assert noop_resp.data["result"]["rows"] == 0

    Cell.no_workspace_objects.filter(
        dataset=dataset, row=fx["rows"][0], column=fx["col_score"]
    ).update(value="7", updated_at=timezone.now())
    changed_resp = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {
            "column_id": str(col.id),
            "name": "doubled",
            "expr": "score * 2",
            "scope": "changed",
        },
        format="json",
    )
    assert changed_resp.status_code == 200, changed_resp.data
    assert changed_resp.data["result"]["rows"] == 1
    row0_cell = Cell.no_workspace_objects.get(
        dataset=dataset, row=fx["rows"][0], column=col
    )
    assert row0_cell.value == "14"


@pytest.mark.django_db
def test_expression_column_error_handling_and_isolation():
    fx = _make_dataset_fixture()
    dataset = fx["dataset"]
    url = f"/model-hub/develops/{dataset.id}/add_expression_column/"

    # Invalid expression syntax -> 400.
    bad_expr = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {"name": "bad", "expr": "upper(", "dry_run": True},
        format="json",
    )
    assert bad_expr.status_code == 400
    assert bad_expr.data["status"] is False

    # Unknown request field rejected by StrictInputSerializer / validated_request -> 400.
    unknown_field = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {"name": "x", "expr": "input", "dry_run": True, "bogus": 1},
        format="json",
    )
    assert unknown_field.status_code == 400

    # Conflicting name & new_column_name -> 400.
    mismatch = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {"name": "a", "new_column_name": "b", "expr": "input", "dry_run": False},
        format="json",
    )
    assert mismatch.status_code == 400

    # Missing expression column_id -> 404.
    missing_col = _client(fx["owner"], fx["org"], fx["ws"]).post(
        url,
        {
            "column_id": str(uuid.uuid4()),
            "name": "missing",
            "expr": "input",
            "dry_run": False,
        },
        format="json",
    )
    assert missing_col.status_code == 404

    # Cross-org user cannot access dataset -> 404.
    outsider_resp = _client(fx["outsider"], fx["other_org"], fx["other_ws"]).post(
        url,
        {"expr": "input", "dry_run": True},
        format="json",
    )
    assert outsider_resp.status_code == 404


def test_expression_rows_validate_expression_filter():
    assert (
        validate_expression_filter(
            {"filter_type": "text", "filter_op": "equals", "filter_value": "score > 1"}
        )
        == "score > 1"
    )
    with pytest.raises(ExpressionError):
        validate_expression_filter(
            {"filter_type": "number", "filter_op": "equals", "filter_value": 1}
        )


def test_expression_language_non_ascii_digit_segment_and_adversarial_bounds():
    cols = [
        SimpleNamespace(id="c_arr", name="items", data_type="array", source="user"),
        SimpleNamespace(id="c_txt", name="text", data_type="text", source="user"),
    ]
    row = {"c_arr": ["alpha", "beta"], "c_txt": "a" * (600 * 1024)}

    # Non-ASCII digit segments (pass str.isdigit() but fail int()) and oversized
    # integer segments must resolve safely to None instead of raising ValueError/500.
    for expr_text in ("items.`²`", "items.`٢`", "items.`99999999999999999999`"):
        expr = Expression(expr_text, cols)
        assert expr.evaluate(row) is None

    # Valid ASCII array index still resolves cleanly.
    assert Expression("items.`1`", cols).evaluate(row) == "beta"

    # Dunder-like column names are rejected as unknown columns.
    with pytest.raises(ExpressionError):
        Expression("__class__", cols)

    # Length (> 2,000 chars) and deep nesting (> 32) caps are rejected cleanly.
    with pytest.raises(ExpressionError):
        Expression("1" + "+1" * 1005, cols)
    with pytest.raises(ExpressionError):
        Expression("(" * 40 + "1" + ")" * 40, cols)

    # Per-value 1 MiB allocation cap is rejected cleanly.
    oversized = Expression("text + text", cols)
    with pytest.raises(ExpressionError):
        oversized.evaluate(row)
