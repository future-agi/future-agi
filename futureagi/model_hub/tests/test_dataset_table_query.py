"""The dataset grid and its row drawer: one filtered set, in one order."""

import json
from uuid import UUID, uuid4

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

ROW_SORT = "system:order"


class Seed:
    """A five-row dataset; ``column`` adds a column with one value per row."""

    def __init__(self, organization, workspace):
        self.dataset = Dataset.objects.create(
            name="Grid", organization=organization, workspace=workspace
        )
        self.rows = [
            Row.objects.create(dataset=self.dataset, order=i) for i in range(5)
        ]

    def column(self, name, data_type, values, **extra):
        column = Column.objects.create(
            name=name,
            dataset=self.dataset,
            data_type=data_type,
            source=extra.pop("source", SourceChoices.OTHERS.value),
        )
        for row, value in zip(self.rows, values, strict=False):
            if value is not MISSING:
                Cell.objects.create(
                    dataset=self.dataset, row=row, column=column, value=value, **extra
                )
        return column

    def index(self, row_id):
        return [str(row.id) for row in self.rows].index(row_id)


MISSING = object()


@pytest.fixture
def seed(organization, workspace):
    return Seed(organization, workspace)


def grid(client, seed, filters=(), sort=(), **params):
    return client.get(
        f"/model-hub/develops/{seed.dataset.id}/get-dataset-table/",
        {
            "filters": json.dumps(list(filters)),
            "sort": json.dumps(list(sort)),
            "page_size": 500,
            "current_page_index": 0,
            **params,
        },
    )


def drawer(client, seed, row, filters=(), sort=()):
    return client.post(
        f"/model-hub/develops/{seed.dataset.id}/get-row-data/",
        {"row_id": str(row.id), "filters": list(filters), "sort": list(sort)},
        format="json",
    )


def walk(client, seed, filters=(), sort=()):
    """Row numbers the grid shows, after checking the drawer walks the same."""
    response = grid(client, seed, filters, sort)
    assert response.status_code == status.HTTP_200_OK, response.data
    result = response.json()["result"]
    ids = [row["row_id"] for row in result["table"]]
    assert result["metadata"]["total_rows"] == len(ids)
    rows = {str(row.id): row for row in seed.rows}
    for position, row_id in enumerate(ids):
        opened = drawer(client, seed, rows[row_id], filters, sort)
        assert opened.status_code == status.HTTP_200_OK, opened.data
        assert opened.json()["result"]["next"]["row_id"] == ids[position + 1 :]
    for row_id in set(rows) - set(ids):
        assert drawer(client, seed, rows[row_id], filters, sort).status_code == 404
    return [seed.index(row_id) for row_id in ids]


def rule(column_id, filter_type, filter_op, filter_value=None):
    return {
        "column_id": str(column_id),
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def by(column, direction="ascending"):
    return [{"column_id": str(getattr(column, "id", column)), "type": direction}]


# ---------------------------------------------------------------- filters


def test_expression_filter_narrows_the_grid_and_the_drawer(auth_client, seed):
    seed.column("score", "integer", ["1", "5", "9", "", "7"])
    expression = rule("system:expression", "text", "equals", "score > 4")

    assert walk(auth_client, seed, [expression]) == [1, 2, 4]


def test_new_rows_filter_shows_only_the_saved_rows_it_names(auth_client, seed):
    seed.column("text", "text", list("abcde"))
    saved = [str(seed.rows[1].id), str(seed.rows[3].id)]

    def new(ids):
        return [rule("system:row_ids", "categorical", "in", ids)]

    assert walk(auth_client, seed, new(saved)) == [1, 3]
    # Right after an import no row is saved: the grid then names the nil id
    # (never a temporary one, which is refused), and no saved row may show.
    assert walk(auth_client, seed, new([str(UUID(int=0))])) == []


def test_new_rows_filter_stays_inside_the_dataset(auth_client, seed, workspace):
    other = Seed(workspace.organization, workspace)
    foreign = [rule("system:row_ids", "categorical", "in", [str(other.rows[0].id)])]
    assert walk(auth_client, seed, foreign) == []


def test_json_path_and_failure_filters_narrow_both_reads(auth_client, seed):
    meta = seed.column(
        "meta", "json", ['{"tier":"pro"}', '{"tier":"free"}', "", "nope", MISSING]
    )
    verdict = seed.column(
        "check",
        "boolean",
        ["Failed", "Passed", "false", "true", ""],
        source=SourceChoices.EVALUATION.value,
    )
    # Only a generated column's cell can fail to run.
    Cell.objects.filter(column=verdict, row=seed.rows[3]).update(
        status=CellStatus.ERROR.value
    )

    assert walk(
        auth_client, seed, [rule(f"{meta.id}::tier", "text", "equals", "pro")]
    ) == [0]
    failed = rule("system:row_failed", "boolean", "equals", True)
    assert walk(auth_client, seed, [failed]) == [0, 2]
    failed_in = rule("system:row_failed_in", "categorical", "in", [str(verdict.id)])
    assert walk(auth_client, seed, [failed_in]) == [0, 2]
    errored = rule("system:cell_error", "boolean", "equals", True)
    assert walk(auth_client, seed, [errored]) == [3]


@pytest.mark.parametrize(
    "bad",
    [
        rule("system:expression", "text", "equals", "score >"),
        rule("system:expression", "text", "equals", "no_such_column = 1"),
        rule("system:row_ids", "categorical", "in", []),
        rule("system:row_ids", "categorical", "in", ["file-lx1-0"]),
        rule("system:not_a_filter", "categorical", "in", ["x"]),
        rule(uuid4(), "text", "equals", "x"),
        rule(f"{uuid4()}::a", "text", "equals", "x"),
        rule("SCORE", "number", "equals", "abc"),
        rule("SCORE", "datetime", "equals", "yesterday"),
    ],
)
def test_a_filter_that_cannot_be_answered_is_refused(auth_client, seed, bad):
    score = seed.column("score", "integer", list("12345"))
    if bad["column_id"] == "SCORE":
        bad = {**bad, "column_id": str(score.id)}

    response = grid(auth_client, seed, [bad])
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert "table" not in json.dumps(response.json())
    response = drawer(auth_client, seed, seed.rows[0], [bad])
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data


# ------------------------------------------------------------------- sort


@pytest.mark.parametrize(
    ("data_type", "values", "ascending", "descending"),
    [
        ("integer", ["10", "", "9", "n/a", MISSING], [2, 0], [0, 2]),
        ("float", ["1e1", None, "-2.5", "1e999", "+3."], [2, 4, 0], [0, 4, 2]),
        ("float", ["١٢", "2", "9" * 400, "1", "0." + "0" * 400 + "1"], [3, 1], [1, 3]),
    ],
)
def test_number_sort_keeps_every_row(
    auth_client, seed, data_type, values, ascending, descending
):
    column = seed.column("n", data_type, values)
    for direction, valid in (("ascending", ascending), ("descending", descending)):
        order = walk(auth_client, seed, sort=by(column, direction))
        assert order[: len(valid)] == valid
        assert sorted(order) == [0, 1, 2, 3, 4]


@pytest.mark.parametrize(
    ("values", "ascending"),
    [
        (["21/03/2024", "05/04/2023", "", "31/02/2024", "01/12/2024"], [1, 0, 4]),
        # The second part is over 12, so it can only be the day.
        (["03/25/2024", "03/24/2024", "99/99/2024", None, MISSING], [1, 0]),
        (
            [
                "2024-03-21T10:00:00Z",
                "2024-03-21 10:00:00+05:30",
                "21-03-2024 09:00",
                "20240320",
                "Mar 22 2024",
            ],
            [3, 1, 2, 0, 4],
        ),
        (
            ["29/02/2024", "29/02/2023", "0000-01-01", "9999-12-31", "0001-01-01"],
            [4, 0, 3],
        ),
        (
            ["1/2/2024 3:30 PM", "1/2/2024 12:05 AM", "24:00", "soon", "infinity"],
            [1, 0],
        ),
    ],
)
def test_date_sort_never_fails(auth_client, seed, values, ascending):
    column = seed.column("day", "datetime", values)
    order = walk(auth_client, seed, sort=by(column))
    assert order[: len(ascending)] == ascending
    assert sorted(order) == [0, 1, 2, 3, 4]
    order = walk(auth_client, seed, sort=by(column, "descending"))
    assert order[: len(ascending)] == ascending[::-1]
    assert sorted(order) == [0, 1, 2, 3, 4]


def test_row_sort_orders_the_grid_and_the_drawer(auth_client, seed):
    seed.column("text", "text", list("abcde"))
    assert walk(auth_client, seed, sort=by(ROW_SORT)) == [0, 1, 2, 3, 4]
    assert walk(auth_client, seed, sort=by(ROW_SORT, "descending")) == [4, 3, 2, 1, 0]
    # Rows can share a number; both reads break the tie the same way.
    Row.objects.filter(dataset=seed.dataset).update(order=1)
    walk(auth_client, seed, sort=by(ROW_SORT, "descending"))


@pytest.mark.parametrize("data_type", [c.value for c in DataTypeChoices])
@pytest.mark.parametrize("direction", ["ascending", "descending"])
def test_every_column_type_sorts_in_both_reads(auth_client, seed, data_type, direction):
    column = seed.column("c", data_type, ['["b"]', '{"a": 1}', "", MISSING, '["b"]'])
    order = walk(auth_client, seed, sort=by(column, direction))
    assert sorted(order) == [0, 1, 2, 3, 4]


def test_json_sort_puts_blank_cells_last(auth_client, seed):
    column = seed.column("c", "json", ['{"b":1}', "", '{"a":1}', MISSING, '{"c":1}'])
    assert walk(auth_client, seed, sort=by(column))[:3] == [2, 0, 4]
    assert walk(auth_client, seed, sort=by(column, "descending"))[:3] == [4, 0, 2]


# ----------------------------------------------------------------- viewer


@pytest.fixture
def viewer_client(user, workspace):
    """A Viewer signed in with a real token, so the real write check runs."""
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.WORKSPACE_VIEWER
    )
    user.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
    user.save(update_fields=["organization_role"])
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
    )
    return client


def test_viewer_reads_rows_and_cells_but_writes_nothing(viewer_client, seed):
    column = seed.column("text", "text", list("abcde"))
    row = seed.rows[0]

    opened = drawer(viewer_client, seed, row)
    assert opened.status_code == status.HTTP_200_OK, opened.data
    current = opened.json()["result"]["current"]
    assert current[str(column.id)]["cell_value"] == "a"
    cells = viewer_client.post(
        "/model-hub/develops/get-cell-data/",
        {"row_ids": [str(row.id)], "column_ids": [str(column.id)]},
        format="json",
    )
    assert cells.status_code == status.HTTP_200_OK, cells.data
    assert cells.json()["result"][str(row.id)][str(column.id)]["cell_value"] == "a"

    base = f"/model-hub/develops/{seed.dataset.id}"
    for method, path, body in (
        (
            "put",
            f"{base}/update_cell_value/",
            {"row_id": str(row.id), "column_id": str(column.id), "new_value": "z"},
        ),
        ("post", f"{base}/add_empty_rows/", {"num_rows": 1}),
        ("delete", f"{base}/delete_row/", {"row_ids": [str(row.id)]}),
    ):
        refused = getattr(viewer_client, method)(path, body, format="json")
        assert refused.status_code == status.HTTP_403_FORBIDDEN, (path, refused.data)
    assert Row.objects.filter(dataset=seed.dataset).count() == 5
    assert Cell.objects.get(row=row, column=column).value == "a"
