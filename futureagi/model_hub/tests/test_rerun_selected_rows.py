"""Run a computed column again on some of its rows, from the request to the cells.

The request is sent to the real view and the job it queues is then run with the
arguments it was queued with. Only the call per row (model, API, code) is faked.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import column_code
from model_hub.services.rerun_cells import MISSING_SOURCE_ERROR
from model_hub.tests.annotation_queue_auth import (
    _create_workspace_user,
    create_workspace_member,
    create_workspace_viewer,
    jwt_workspace_client,
)
from model_hub.views import dynamic_columns
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

CODE = "def main(**kwargs):\n    return 1"


def _branches(source_id, node_type="column_value", config=None):
    return [
        {
            "branch_type": "if",
            "condition": "True",
            "branch_node_config": {
                "type": node_type,
                "config": config or {"column_id": source_id},
            },
        }
    ]


# operation: column source, settings, job, what one row costs a call to, answer
KINDS = {
    "classify": (
        SourceChoices.CLASSIFICATION,
        lambda source: {"column_id": source, "labels": ["a", "b"]},
        "classify_column_async",
        "ClassifyColumnView._classify_cell",
        ("new", {}),
    ),
    "extract_entities": (
        SourceChoices.EXTRACTED_ENTITIES,
        lambda source: {"column_id": source, "instruction": "names"},
        "extract_async",
        "ExtractEntitiesView._extract_entities",
        ("new", {}),
    ),
    "extract_json": (
        SourceChoices.EXTRACTED_JSON,
        lambda source: {"column_id": source, "json_key": "city"},
        "extract_json_async",
        "ExtractJsonColumnView._process_cell",
        "new",
    ),
    "execute_code": (
        SourceChoices.PYTHON_CODE,
        lambda source: {"code": CODE},
        "execute_python_code_async",
        "ExecutePythonCodeView._execute_python_code",
        ("new", None),
    ),
    "conditional": (
        SourceChoices.CONDITIONAL,
        lambda source: {"config": _branches(source)},
        "conditional_column_async",
        "ConditionalColumnView._process_row",
        ("new", None),
    ),
    "vector_db": (
        SourceChoices.VECTOR_DB,
        lambda source: {
            "column_id": source,
            "sub_type": "pinecone",
            "index_name": "idx",
            "embedding_config": {"type": "huggingface", "model": "owner/model"},
        },
        "add_vector_db_column_async",
        "AddVectorDBColumnView._process_row",
        ("new", {}),
    ),
    "api_call": (
        SourceChoices.API_CALL,
        lambda source: {
            "url": "https://example.com/api",
            "method": "GET",
            "output_type": "string",
        },
        "add_api_column_async",
        "AddApiColumnView._make_api_call",
        ("new", {}),
    ),
}
# The kinds whose column says that some of its cells failed.
COUNTS_FAILURES = {"vector_db", "api_call"}


@pytest.fixture(autouse=True)
def _code_columns_on():
    with (
        override_settings(
            CUSTOM_CODE_COLUMNS_ENABLED=True, CUSTOM_CODE_EVALS_PAUSED=False
        ),
        patch.object(dynamic_columns.column_code, "preflight_column_code"),
    ):
        yield


class Computed:
    """A dataset of three rows with one computed column: done, done, failed."""

    def __init__(self, user, workspace, operation="extract_json"):
        self.operation = operation
        kind, settings, job, self.call, self.answer = KINDS[operation]
        self.job_name = job
        self.job = getattr(dynamic_columns, job)
        self.dataset = Dataset.no_workspace_objects.create(
            name=f"selected-{uuid.uuid4().hex[:6]}",
            organization=user.organization,
            workspace=workspace,
            user=user,
            model_type=ModelTypes.GENERATIVE_LLM.value,
        )
        self.source = self._column("payload", SourceChoices.OTHERS, {})
        self.column = self._column("result", kind, settings(str(self.source.id)))
        self.rows = []
        for value, cell_status in [
            ("old 0", CellStatus.PASS),
            ("old 1", CellStatus.PASS),
            (None, CellStatus.ERROR),
        ]:
            row = self.add_row()
            Cell.objects.create(
                dataset=self.dataset,
                column=self.column,
                row=row,
                value=value,
                value_infos=json.dumps({"mark": row.order}),
                status=cell_status.value,
            )

    def _column(self, name, source, metadata):
        return Column.objects.create(
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            source=source.value,
            dataset=self.dataset,
            status=StatusType.COMPLETED.value,
            metadata=metadata,
        )

    def add_row(self, with_source=True):
        row = Row.objects.create(dataset=self.dataset, order=len(self.rows))
        self.rows.append(row)
        if with_source:
            Cell.objects.create(
                dataset=self.dataset,
                column=self.source,
                row=row,
                value='{"city": "Paris"}',
            )
        return row

    def ids(self, *indexes):
        return [str(self.rows[index].id) for index in indexes]

    def cells(self):
        """``(value, status, value_infos)`` per row, in row order."""
        return {
            cell.row.order: (cell.value, cell.status, cell.value_infos)
            for cell in Cell.objects.filter(
                column=self.column, deleted=False
            ).select_related("row")
        }

    def column_status(self):
        self.column.refresh_from_db()
        return self.column.status

    def queue(self, client, queue_error=None, **body):
        """Send the request; answers the response and the queued job calls."""
        with patch.object(self.job, "delay", side_effect=queue_error) as delay:
            response = client.post(
                reverse("rerun-operation", kwargs={"column_id": str(self.column.id)}),
                data={"operation_type": self.operation, **body},
                format="json",
            )
        return response, delay.call_args_list

    def run(self, call, attempt=None):
        """Run a queued job; answers the row orders it made a call for."""
        orders = {row.id: row.order for row in self.rows}
        called = []

        def answer(_view, cell_or_row, *args, **kwargs):
            row_id = getattr(cell_or_row, "row_id", None) or cell_or_row.id
            called.append(orders[row_id])
            return self.answer

        activity = attempt and SimpleNamespace(attempt=attempt)
        with (
            patch.object(
                getattr(dynamic_columns, self.call.split(".")[0]),
                self.call.split(".")[1],
                new=answer,
            ),
            patch(
                "tfc.logging.temporal.context.try_activity_info",
                return_value=activity,
            ),
        ):
            # Without the outer wrapper, which closes the test's connection.
            self.job._original_func(*call.args, **call.kwargs)
        return sorted(called)


@pytest.fixture
def computed(user, workspace):
    return Computed(user, workspace)


@pytest.mark.parametrize("operation", list(KINDS))
def test_only_the_selected_rows_are_cleared_and_computed(
    auth_client, user, workspace, operation
):
    column = Computed(user, workspace, operation)
    before = column.cells()

    response, queued = column.queue(auth_client, row_ids=column.ids(0))

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["result"]["rows"] == 1
    assert [call.kwargs["row_ids"] for call in queued] == [column.ids(0)]
    cleared = column.cells()
    assert cleared[0][:2] == (None, CellStatus.RUNNING.value)
    assert (cleared[1], cleared[2]) == (before[1], before[2])
    assert column.column_status() == StatusType.RUNNING.value

    assert column.run(queued[0]) == [0]

    after = column.cells()
    assert after[0][:2] == ("new", CellStatus.PASS.value)
    assert (after[1], after[2]) == (before[1], before[2])
    # The failed row outside the run still counts, where the kind counts it.
    assert column.column_status() == (
        StatusType.PARTIAL_COMPLETED.value
        if operation in COUNTS_FAILURES
        else StatusType.COMPLETED.value
    )


@pytest.mark.parametrize("operation", list(KINDS))
def test_a_request_without_row_ids_runs_the_whole_column(
    auth_client, user, workspace, operation
):
    """The body that v1.68.0 clients send."""
    column = Computed(user, workspace, operation)

    response, queued = column.queue(auth_client)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert "rows" not in response.data["result"]
    assert [call.kwargs for call in queued] == [{}]
    assert {cell[1] for cell in column.cells().values()} == {CellStatus.RUNNING.value}
    assert column.run(queued[0]) == [0, 1, 2]
    assert {cell[0] for cell in column.cells().values()} == {"new"}
    assert column.column_status() == StatusType.COMPLETED.value


@pytest.mark.parametrize(
    ("row_ids", "expected"),
    [
        (lambda own, other: [], 400),
        (lambda own, other: None, 400),
        (lambda own, other: ["not-a-row"], 400),
        (lambda own, other: [*own, str(uuid.uuid4())], 404),
        (lambda own, other: [*own, *other], 404),
    ],
    ids=["empty", "null", "no id", "unknown row", "row of another dataset"],
)
def test_a_selection_that_is_no_selection_changes_nothing(
    auth_client, user, workspace, computed, row_ids, expected
):
    """Above all, it never becomes a run of the whole column."""
    other = Computed(user, workspace)
    before = (computed.cells(), other.cells())

    response, queued = computed.queue(
        auth_client, row_ids=row_ids(computed.ids(0), other.ids(0))
    )

    assert response.status_code == expected
    assert queued == []
    assert (computed.cells(), other.cells()) == before
    assert computed.column_status() == StatusType.COMPLETED.value


def test_a_deleted_row_is_refused_and_keeps_its_cell(auth_client, computed):
    """Save version deletes a row and leaves its cells live."""
    computed.rows[1].delete()
    before = computed.cells()

    response, queued = computed.queue(auth_client, row_ids=computed.ids(0, 1))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert queued == []
    assert computed.cells() == before


def test_a_row_deleted_after_the_request_is_not_computed(auth_client, computed):
    _, queued = computed.queue(auth_client, row_ids=computed.ids(0, 1))
    computed.rows[1].delete()

    assert computed.run(queued[0]) == [0]


def test_failed_only_stays_within_the_selection(auth_client, computed):
    Cell.objects.filter(column=computed.column, row=computed.rows[1]).update(
        status=CellStatus.ERROR.value
    )
    before = computed.cells()

    response, queued = computed.queue(
        auth_client, scope="failed", row_ids=computed.ids(0, 1)
    )

    assert response.data["result"]["rows"] == 1
    assert computed.run(queued[0]) == [1]
    after = computed.cells()
    assert (after[0], after[2]) == (before[0], before[2])


def test_failed_only_without_a_failed_row_in_the_selection(auth_client, computed):
    before = computed.cells()
    Column.objects.filter(id=computed.column.id).update(
        status=StatusType.PARTIAL_COMPLETED.value
    )

    response, queued = computed.queue(
        auth_client, scope="failed", row_ids=computed.ids(0, 1)
    )

    assert response.data["result"]["rows"] == 0
    assert queued == []
    assert computed.cells() == before
    assert computed.column_status() == StatusType.PARTIAL_COMPLETED.value


@pytest.mark.parametrize("whole_column", [True, False])
def test_a_queue_that_fails_changes_nothing(auth_client, computed, whole_column):
    before = computed.cells()
    settings = dict(computed.column.metadata)
    body = {} if whole_column else {"row_ids": computed.ids(0)}

    response, queued = computed.queue(
        auth_client,
        queue_error=RuntimeError("queue is down"),
        config={"json_key": "country"},
        **body,
    )

    assert len(queued) == 1
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert computed.cells() == before
    assert computed.column_status() == StatusType.COMPLETED.value
    assert computed.column.metadata == settings


def test_a_selected_row_without_a_cell_shows_as_running(auth_client, computed):
    computed.add_row()

    _, queued = computed.queue(auth_client, row_ids=computed.ids(3))

    assert computed.cells()[3][:2] == (None, CellStatus.RUNNING.value)
    assert computed.run(queued[0]) == [3]
    assert computed.cells()[3][:2] == ("new", CellStatus.PASS.value)
    assert Cell.objects.filter(column=computed.column).count() == 4


@pytest.mark.parametrize("whole_column", [True, False])
def test_a_row_without_a_source_cell_does_not_stay_running(
    auth_client, computed, whole_column
):
    computed.add_row(with_source=False)
    Cell.objects.create(
        dataset=computed.dataset,
        column=computed.column,
        row=computed.rows[3],
        value="old 3",
    )

    body = {} if whole_column else {"row_ids": computed.ids(0, 1, 2, 3)}
    _, queued = computed.queue(auth_client, **body)

    assert computed.run(queued[0]) == [0, 1, 2]
    value, cell_status, value_infos = computed.cells()[3]
    assert (value, cell_status) == (None, CellStatus.ERROR.value)
    assert json.loads(value_infos) == {"reason": MISSING_SOURCE_ERROR}
    assert computed.column_status() == StatusType.COMPLETED.value


def test_a_large_selection_is_shared_out_over_jobs(auth_client, computed):
    with patch.object(dynamic_columns, "ROWS_PER_JOB", 2):
        response, queued = computed.queue(auth_client, row_ids=computed.ids(0, 1, 2))

    assert response.data["result"]["rows"] == 3
    assert [call.kwargs["row_ids"] for call in queued] == [
        computed.ids(0, 1),
        computed.ids(2),
    ]
    assert computed.run(queued[0]) == [0, 1]
    # The page keeps refreshing while the second job still has rows to do.
    assert computed.column_status() == StatusType.RUNNING.value
    assert computed.run(queued[1]) == [2]
    assert computed.column_status() == StatusType.COMPLETED.value


def test_a_cell_an_older_release_left_running_does_not_hold_the_column(
    auth_client, computed
):
    left_running = Cell.objects.filter(column=computed.column, row=computed.rows[2])
    left_running.update(
        status=CellStatus.RUNNING.value,
        updated_at=timezone.now() - timedelta(days=2),
    )

    _, queued = computed.queue(auth_client, row_ids=computed.ids(0))
    computed.run(queued[0])

    assert computed.column_status() == StatusType.COMPLETED.value
    assert left_running.get().status == CellStatus.RUNNING.value


def test_a_job_that_fails_marks_only_its_own_rows(auth_client, computed):
    before = computed.cells()
    _, queued = computed.queue(auth_client, row_ids=computed.ids(0))

    with patch.object(
        dynamic_columns, "ThreadPoolExecutor", side_effect=RuntimeError("no threads")
    ):
        # Two more attempts follow: the row is still running.
        with pytest.raises(RuntimeError, match="no threads"):
            computed.run(queued[0], attempt=1)
        assert computed.cells()[0][1] == CellStatus.RUNNING.value

        with pytest.raises(RuntimeError, match="no threads"):
            computed.run(queued[0], attempt=3)

    after = computed.cells()
    assert after[0][:2] == (None, CellStatus.ERROR.value)
    assert json.loads(after[0][2]) == {"reason": column_code.STOPPED_REASON}
    assert (after[1], after[2]) == (before[1], before[2])
    assert computed.column_status() == StatusType.PARTIAL_COMPLETED.value


def test_a_retry_makes_no_second_call_for_a_finished_row(auth_client, computed):
    _, queued = computed.queue(auth_client, row_ids=computed.ids(0, 1))
    Cell.objects.filter(column=computed.column, row=computed.rows[0]).update(
        value="done at the first attempt", status=CellStatus.PASS.value
    )

    assert computed.run(queued[0], attempt=2) == [1]
    assert computed.cells()[0][0] == "done at the first attempt"


def test_only_those_who_can_write_run_selected_rows(organization, workspace, computed):
    before = computed.cells()
    viewer = create_workspace_viewer(organization, workspace, email_prefix="rerun-v")
    operator = _create_workspace_user(
        organization,
        workspace,
        email_prefix="rerun-o",
        name="Workspace Operator",
        org_role=OrganizationRoles.OPERATOR,
        org_level=Level.OPERATOR,
        workspace_role=OrganizationRoles.WORKSPACE_OPERATOR,
        workspace_level=Level.WORKSPACE_OPERATOR,
    )
    member = create_workspace_member(organization, workspace, email_prefix="rerun-m")

    for reader in (viewer, operator):
        response, queued = computed.queue(
            jwt_workspace_client(reader, organization, workspace),
            row_ids=computed.ids(0),
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert queued == []
        assert computed.cells() == before

    response, queued = computed.queue(
        jwt_workspace_client(member, organization, workspace), row_ids=computed.ids(0)
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    assert len(queued) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_the_column_says_whether_its_code_can_run_here(
    auth_client, user, workspace, enabled
):
    code = Computed(user, workspace, "execute_code")
    branch = Computed(user, workspace, "conditional")
    Column.objects.filter(id=branch.column.id).update(
        metadata={"config": _branches("", "extract_code", {"code": CODE})}
    )
    plain = Computed(user, workspace, "conditional")

    with override_settings(CUSTOM_CODE_COLUMNS_ENABLED=enabled):
        told = [
            auth_client.get(
                reverse(
                    "get-operation-config",
                    kwargs={"column_id": str(computed.column.id)},
                )
            ).data["result"]
            for computed in (code, branch, plain)
        ]
        refused, queued = code.queue(auth_client, row_ids=code.ids(0))

    assert "rerun_refusal" not in told[2]
    if enabled:
        assert "rerun_refusal" not in told[0] | told[1]
        assert refused.status_code == status.HTTP_200_OK
        return
    # The reason on the screen is the one the rerun itself answers with.
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert queued == []
    assert told[0]["rerun_refusal"] in str(refused.data)
    assert told[1]["rerun_refusal"] == told[0]["rerun_refusal"]
    assert {cell[1] for cell in code.cells().values()} == {
        CellStatus.PASS.value,
        CellStatus.ERROR.value,
    }
