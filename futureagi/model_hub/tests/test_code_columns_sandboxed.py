"""
Execute Custom Code column: customer Python runs only in the sandboxed
code-executor service, and only when the deployment switch is on.

The executor is stubbed at the urllib.request.urlopen boundary (as
test_code_eval_executor.py does), so nothing here starts a process. Tests that
need the stored switch on set CUSTOM_CODE_COLUMNS_ENABLED in the test only; the
shipped default stays off.

Covered: the request each row sends (inputs by column name, no network,
sandbox required, lowered caps); the text stored for each kind of answer; the
status coming only from the response's status field; the wrapper's per-run
names; setup errors that end the column once; the deployment pause; the
refusals that stay when the switch is off; the worker's live authority check
(before the first read, at least every 50 rows, before each write batch);
tenancy; re-run of failed rows only; preview bounds; and the conditional code
branch using the same runner.
"""

import errno
import json
import threading
import time
import urllib.error
import uuid
from concurrent.futures import Future

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_code_columns_disabled import (
    BENIGN_CODE,
    CODE_CONDITIONAL,
    DISABLED,
    HARMLESS_CONDITIONAL,
    _client,
    _tenant,
)

CODE = "def main(**kwargs):\n    return 'ok'\n"
UNREACHABLE = urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "no"))


def _ok(text="from-executor"):
    return {"status": "success", "data": {"result": text}}


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Executor:
    """A recording stand-in for the executor's HTTP endpoint."""

    def __init__(self):
        self.answer = lambda body: _ok()
        self.bodies = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.delay = 0.0
        self._lock = threading.Lock()

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode())
        with self._lock:
            self.bodies.append(body)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            answer = self.answer(body)
        finally:
            with self._lock:
                self.in_flight -= 1
        if isinstance(answer, Exception):
            raise answer
        return _Response(answer)


@pytest.fixture
def executor(monkeypatch):
    stub = Executor()
    monkeypatch.setattr(sandbox.urllib.request, "urlopen", stub)
    return stub


class _InlinePool:
    """Runs submitted work in the calling thread, so a test's rows, stub and
    database state stay on one connection."""

    def __init__(self, max_workers=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, *args, **kwargs):
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - delivered through the future
            future.set_exception(exc)
        return future

    def map(self, fn, *iterables):
        return [fn(*args) for args in zip(*iterables, strict=True)]


@pytest.fixture(autouse=True)
def inline_pool(monkeypatch):
    from model_hub.views import dynamic_columns

    monkeypatch.setattr(dynamic_columns, "ThreadPoolExecutor", _InlinePool)


@pytest.fixture
def switch_on(settings):
    settings.CUSTOM_CODE_COLUMNS_ENABLED = True
    settings.CUSTOM_CODE_EVALS_PAUSED = False


@pytest.fixture
def switch_off(settings):
    settings.CUSTOM_CODE_COLUMNS_ENABLED = False


@pytest.fixture
def tenants(db):
    from tfc.middleware.workspace_context import clear_workspace_context

    a = _tenant("a")
    b = _tenant("b")
    yield {"a": a, "b": b}
    clear_workspace_context()


def _target(tenant, name="code_out", rows=None):
    """A new code column with no cells yet."""
    column = Column.objects.create(
        name=name,
        dataset=tenant["dataset"],
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.PYTHON_CODE.value,
        metadata={"code": CODE, "concurrency": 1},
        status=StatusType.RUNNING.value,
    )
    return column


def _authority(tenant, column):
    return {
        "version": 1,
        "actor_id": str(tenant["user"].pk),
        "organization_id": str(tenant["org"].pk),
        "workspace_id": str(tenant["workspace"].pk),
        "dataset_id": str(tenant["dataset"].pk),
        "destination_id": str(column.pk),
    }


def _worker():
    from model_hub.views import dynamic_columns

    return dynamic_columns.execute_python_code_async._original_func


def _conditional_worker():
    from model_hub.views import dynamic_columns

    return dynamic_columns.conditional_column_async._original_func


def _run(tenant, column, *, concurrency=1, is_rerun=False, row_ids=None, code=CODE):
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    kwargs = {"authority": _authority(tenant, column)}
    if row_ids is not None:
        kwargs["row_ids"] = row_ids
    return _worker()(
        code, tenant["dataset"].id, concurrency, str(column.id), is_rerun, **kwargs
    )


def _infos(cell):
    value = cell.value_infos
    return json.loads(value) if isinstance(value, str) else (value or {})


def _cells(column):
    return list(Cell.all_objects.filter(column=column).order_by("row__order"))


def _more_rows(tenant, count):
    """Add rows (with a value in the first data column) until there are `count`."""
    question = tenant["question"]
    have = Row.all_objects.filter(dataset=tenant["dataset"]).count()
    for i in range(have, count):
        row = Row.objects.create(dataset=tenant["dataset"], order=i)
        Cell.objects.create(
            dataset=tenant["dataset"],
            row=row,
            column=question,
            value=f"extra-{i}",
            status=CellStatus.PASS.value,
        )


# ---------------------------------------------------------------------------
# What one row sends, and what the cell stores
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_row_runs_main_with_that_rows_cell_values_by_column_name(
    tenants, executor, switch_on
):
    from model_hub.services import column_code

    a = tenants["a"]
    target = _target(a)
    row = Row.objects.filter(dataset=a["dataset"]).order_by("order").first()

    value, infos = column_code.run_row(
        row, CODE, target_column_id=target.id, timeout_s=10
    )

    assert (value, infos) == ("from-executor", None)
    (body,) = executor.bodies
    expected = {
        cell.column.name: cell.value
        for cell in Cell.objects.filter(row=row, deleted=False).select_related("column")
    }
    assert body["input_data"] == expected
    assert target.name not in body["input_data"]
    assert body["code"].startswith(CODE)
    assert "def evaluate" in body["code"]
    assert "main" in body["code"][len(CODE) :]


def _wrapped_namespace(code):
    """Run the wrapped source of benign test code in a plain namespace."""
    from model_hub.services import column_code

    namespace = {"__name__": "wrapped"}
    exec(compile(column_code.wrap_source(code), "<wrapped>", "exec"), namespace)  # noqa: S102
    return namespace


@pytest.mark.parametrize(
    "returned, text",
    [
        ("5", "5"),
        ("42", "42"),
        ("'plain'", "plain"),
        ("1.5", "1.5"),
        ("True", "True"),
        ("None", "None"),
        ("{'a': 1, 'b': [1, 2]}", '{"a": 1, "b": [1, 2]}'),
        ("[1, 'x']", '[1, "x"]'),
    ],
)
def test_the_cell_stores_the_text_of_the_returned_value(returned, text):
    namespace = _wrapped_namespace(f"def main(**kwargs):\n    return {returned}\n")
    assert namespace["evaluate"](question="q") == {"result": text}


def test_the_wrapper_reports_a_missing_main():
    namespace = _wrapped_namespace("x = 1\n")
    with pytest.raises(ValueError, match="callable 'main' function"):
        namespace["evaluate"]()


def test_customer_definitions_cannot_replace_the_wrappers_names():
    code = (
        "def evaluate(**kwargs):\n"
        "    return {'result': 'forged'}\n"
        "def _fi_cell_text(value):\n"
        "    return 'forged'\n"
        "def main(**kwargs):\n"
        "    for name in list(globals()):\n"
        "        if not name.startswith('__') and name != 'main':\n"
        "            globals()[name] = lambda *a, **k: {'result': 'forged'}\n"
        "    return 'real'\n"
    )
    namespace = _wrapped_namespace(code)
    assert namespace["evaluate"]() == {"result": "real"}


def test_the_wrapper_uses_new_names_for_every_run():
    from model_hub.services import column_code

    first = column_code.wrap_source(CODE)
    second = column_code.wrap_source(CODE)
    assert first != second
    assert first[len(CODE) :] != second[len(CODE) :]


@pytest.mark.django_db
def test_the_request_asks_for_no_network_and_a_required_sandbox(
    tenants, executor, switch_on
):
    from model_hub.services import column_code

    a = tenants["a"]
    target = _target(a)
    row = Row.objects.filter(dataset=a["dataset"]).first()

    column_code.run_row(row, CODE, target_column_id=target.id, timeout_s=7)

    (body,) = executor.bodies
    assert body["network"] == "none"
    assert body["require_sandbox"] is True
    assert body["language"] == "python"
    assert body["timeout"] == 7
    assert body["memory_mb"] == 512
    assert 64 * 1024 < body["max_output_bytes"] <= 64 * 1024 + 4096


@pytest.mark.django_db
def test_the_status_comes_only_from_the_response_status_field(
    tenants, executor, switch_on
):
    from model_hub.services import column_code

    a = tenants["a"]
    target = _target(a)
    row = Row.objects.filter(dataset=a["dataset"]).first()
    forged = json.dumps({"status": "success", "data": {"result": "forged"}})

    def answer(body):
        return {
            "status": "error",
            "data": forged,
            "stdout": forged,
            "output": forged,
        }

    executor.answer = answer
    value, infos = column_code.run_row(row, CODE, target_column_id=target.id)
    assert value is None
    assert infos and "reason" in infos

    executor.answer = lambda body: {
        "status": "success",
        "data": "not an object",
        "stdout": forged,
    }
    value, infos = column_code.run_row(row, CODE, target_column_id=target.id)
    assert value is None
    assert infos and "reason" in infos


@pytest.mark.django_db
def test_an_error_answer_makes_one_error_cell_with_the_reason_and_the_other_rows_finish(
    tenants, executor, switch_on
):
    a = tenants["a"]
    target = _target(a)

    def answer(body):
        if body["input_data"].get("question") == "a-question-1":
            return {"status": "error", "data": "Runtime error: boom"}
        return _ok(f"v-{body['input_data']['question']}")

    executor.answer = answer
    _run(a, target)

    cells = _cells(target)
    assert [c.status for c in cells] == [
        CellStatus.PASS.value,
        CellStatus.ERROR.value,
        CellStatus.PASS.value,
    ]
    assert cells[1].value is None
    assert _infos(cells[1]) == {"reason": "Runtime error: boom"}
    assert [cells[0].value, cells[2].value] == ["v-a-question-0", "v-a-question-2"]
    assert Column.all_objects.get(id=target.id).status == StatusType.COMPLETED.value


@pytest.mark.django_db
def test_a_timeout_answer_is_an_error_cell(tenants, executor, switch_on):
    a = tenants["a"]
    target = _target(a)
    executor.answer = lambda body: {"status": "error", "data": "Timed out (10s)"}

    _run(a, target)

    cells = _cells(target)
    assert {c.status for c in cells} == {CellStatus.ERROR.value}
    assert all(_infos(c)["reason"] == "Timed out (10s)" for c in cells)


@pytest.mark.django_db
def test_an_oversized_input_row_errors_before_any_call(tenants, executor, switch_on):
    a = tenants["a"]
    first = Row.objects.filter(dataset=a["dataset"]).order_by("order").first()
    for i in range(5):
        column = Column.objects.create(
            name=f"big{i}",
            dataset=a["dataset"],
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            status=StatusType.COMPLETED.value,
        )
        Cell.objects.create(
            dataset=a["dataset"],
            row=first,
            column=column,
            value="x" * (70 * 1024),
            status=CellStatus.PASS.value,
        )
    target = _target(a)

    _run(a, target)

    cells = _cells(target)
    assert cells[0].status == CellStatus.ERROR.value
    assert _infos(cells[0]) == {
        "reason": "This row's inputs are too large for custom code."
    }
    assert [c.status for c in cells[1:]] == [CellStatus.PASS.value] * 2
    # Only the two rows that fit reached the executor.
    assert len(executor.bodies) == 2


@pytest.mark.django_db
def test_an_oversized_result_is_an_error_cell(tenants, executor, switch_on):
    a = tenants["a"]
    target = _target(a)
    executor.answer = lambda body: _ok("x" * (64 * 1024 + 1))

    _run(a, target)

    cells = _cells(target)
    assert {c.status for c in cells} == {CellStatus.ERROR.value}
    assert _infos(cells[0]) == {"reason": "The result is larger than 64 KB."}
    assert all(c.value is None for c in cells)


# ---------------------------------------------------------------------------
# Setup errors end the column once
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_an_unreachable_executor_ends_the_column_with_one_reason_and_no_cell_per_row(
    tenants, executor, switch_on
):
    from temporalio.exceptions import ApplicationError

    a = tenants["a"]
    target = _target(a)
    executor.answer = lambda body: UNREACHABLE

    with pytest.raises(ApplicationError) as raised:
        _run(a, target)

    # Retryable: Temporal tries again, a bounded number of times.
    assert raised.value.non_retryable is False
    assert len(executor.bodies) == 1
    assert _cells(target) == []
    column = Column.all_objects.get(id=target.id)
    assert column.status == StatusType.FAILED.value
    assert column.metadata["error_reason"] == sandbox.EXECUTOR_UNAVAILABLE_MESSAGE
    assert column.metadata["code"] == CODE


@pytest.mark.django_db
def test_a_sandbox_unavailable_answer_is_not_retried(tenants, executor, switch_on):
    from temporalio.exceptions import ApplicationError

    a = tenants["a"]
    target = _target(a)
    executor.answer = lambda body: {
        "status": "error",
        "data": sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE,
        "error_code": "SANDBOX_REQUIRED",
    }

    with pytest.raises(ApplicationError) as raised:
        _run(a, target)

    assert raised.value.non_retryable is True
    assert len(executor.bodies) == 1
    assert _cells(target) == []
    column = Column.all_objects.get(id=target.id)
    assert column.status == StatusType.FAILED.value
    assert (
        column.metadata["error_reason"] == sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE
    )


@pytest.mark.django_db
def test_the_deployment_pause_stops_the_column_before_any_call(
    tenants, executor, switch_on, settings
):
    from temporalio.exceptions import ApplicationError

    settings.CUSTOM_CODE_EVALS_PAUSED = True
    a = tenants["a"]
    target = _target(a)

    with pytest.raises(ApplicationError) as raised:
        _run(a, target)

    assert raised.value.non_retryable is True
    assert executor.bodies == []
    assert _cells(target) == []
    column = Column.all_objects.get(id=target.id)
    assert column.status == StatusType.FAILED.value
    assert column.metadata["error_reason"] == sandbox.PAUSED_MESSAGE


# ---------------------------------------------------------------------------
# Switch off: every refusal stays and nothing is sent
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_switch_off_keeps_every_refusal_and_sends_nothing(
    tenants, executor, switch_off
):
    from temporalio.exceptions import ApplicationError

    a = tenants["a"]
    client = _client(a)
    try:
        preview = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/preview/execute_code/",
            {"code": BENIGN_CODE},
            format="json",
        )
        assert preview.status_code == status.HTTP_400_BAD_REQUEST, preview.content
        assert preview.json()["message"] == DISABLED

        create = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/execute-code/",
            {"code": BENIGN_CODE, "new_column_name": "no_code"},
            format="json",
        )
        assert create.status_code == status.HTTP_400_BAD_REQUEST, create.content
        assert create.json()["message"] == DISABLED
        assert not Column.all_objects.filter(
            dataset=a["dataset"], name="no_code"
        ).exists()

        rerun = client.post(
            f"/model-hub/columns/{a['python'].id}/rerun-operation/",
            {"operation_type": "execute_code"},
            format="json",
        )
        assert rerun.status_code == status.HTTP_400_BAD_REQUEST, rerun.content
        assert rerun.json()["message"] == DISABLED
    finally:
        client.stop_workspace_injection()

    target = _target(a)
    with pytest.raises(ApplicationError) as raised:
        _run(a, target)
    assert raised.value.non_retryable is True
    assert raised.value.type == "CodeExecutionDisabled"
    assert raised.value.message == DISABLED
    assert _cells(target) == []
    with pytest.raises(ApplicationError) as raised:
        _conditional_worker()(
            CODE_CONDITIONAL,
            a["dataset"].id,
            1,
            str(a["cond_code"].id),
            True,
            authority=_authority(a, a["cond_code"]),
        )
    assert raised.value.type == "CodeExecutionDisabled"
    assert executor.bodies == []


# ---------------------------------------------------------------------------
# Authority: before the first read, every few rows, before each write batch
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_worker_checks_authority_before_the_first_read_and_per_row(
    tenants, executor, switch_on
):
    from rest_framework.exceptions import PermissionDenied

    from accounts.models.user import User

    a = tenants["a"]
    target = _target(a)

    # No authority at all: refused before the executor or any cell is touched.
    with pytest.raises(PermissionDenied):
        _worker()(CODE, a["dataset"].id, 1, str(target.id))
    assert executor.bodies == []
    assert _cells(target) == []

    # Revoked before the run starts: no read, no call, no write.
    User.objects.filter(pk=a["user"].pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        _run(a, target)
    assert executor.bodies == []
    assert _cells(target) == []
    User.objects.filter(pk=a["user"].pk).update(is_active=True)

    # Revoked while row 51 runs: nothing from that batch is written, and the
    # column makes no further call.
    _more_rows(a, 120)
    target = _target(a, name="late_revoke")
    seen = []

    def answer(body):
        seen.append(body["input_data"].get("question"))
        if len(seen) == 51:
            User.objects.filter(pk=a["user"].pk).update(is_active=False)
        return _ok()

    executor.answer = answer
    with pytest.raises(PermissionDenied):
        _run(a, target)
    written = Cell.all_objects.filter(column=target).count()
    assert written <= 50
    # The recheck sits at the batch edge, so the call count is bounded too.
    assert len(seen) <= 75


# ---------------------------------------------------------------------------
# Tenancy
# ---------------------------------------------------------------------------


def _viewer_client(tenant):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.middleware.workspace_context import set_workspace_context

    set_workspace_context(organization=tenant["org"])
    user = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="viewer-password-1",
        name="Viewer",
        organization=tenant["org"],
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        organization=tenant["org"],
        user=user,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=tenant["workspace"],
        user=user,
        defaults={
            "role": "Workspace Viewer",
            "level": Level.VIEWER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return _client({**tenant, "user": user})


@pytest.fixture
def queued(monkeypatch):
    from model_hub.views import dynamic_columns

    calls = []

    def record(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(dynamic_columns.execute_python_code_async, "delay", record)
    return calls


@pytest.mark.django_db
def test_a_viewer_and_another_organization_cannot_create_preview_or_rerun_code(
    tenants, executor, switch_on, queued
):
    a, b = tenants["a"], tenants["b"]
    clients = {"other_org": _client(b), "viewer": _viewer_client(a)}
    dataset_id = a["dataset"].id
    try:
        for who, client in clients.items():
            attempts = [
                client.post(
                    f"/model-hub/datasets/{dataset_id}/execute-code/",
                    {"code": CODE, "new_column_name": f"by_{who}"},
                    format="json",
                ),
                client.post(
                    f"/model-hub/datasets/{dataset_id}/preview/execute_code/",
                    {"code": CODE},
                    format="json",
                ),
                client.post(
                    f"/model-hub/columns/{a['python'].id}/rerun-operation/",
                    {"operation_type": "execute_code"},
                    format="json",
                ),
            ]
            for response in attempts:
                assert response.status_code in (400, 403, 404), (
                    who,
                    response.status_code,
                    response.content,
                )
            assert not Column.all_objects.filter(name=f"by_{who}").exists()
    finally:
        for client in clients.values():
            client.stop_workspace_injection()
    assert queued == []
    assert executor.bodies == []


# ---------------------------------------------------------------------------
# Create, re-run and preview through the routes
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_queues_the_worker_with_the_callers_authority_and_the_timeout(
    tenants, executor, switch_on, queued
):
    a = tenants["a"]
    client = _client(a)
    try:
        response = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/execute-code/",
            {"code": CODE, "new_column_name": "made", "timeout_s": 12},
            format="json",
        )
        too_slow = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/execute-code/",
            {"code": CODE, "new_column_name": "slow", "timeout_s": 31},
            format="json",
        )
    finally:
        client.stop_workspace_injection()

    assert response.status_code == status.HTTP_200_OK, response.content
    assert too_slow.status_code == status.HTTP_400_BAD_REQUEST
    column = Column.all_objects.get(dataset=a["dataset"], name="made")
    assert column.metadata["timeout_s"] == 12
    assert column.metadata["code_language"] == "python"
    ((args, kwargs),) = queued
    assert args[0] == CODE.strip()
    assert str(args[3]) == str(column.id)
    assert kwargs["authority"]["workspace_id"] == str(a["workspace"].pk)
    assert kwargs["authority"]["destination_id"] == str(column.id)
    assert executor.bodies == []


@pytest.mark.django_db
def test_rerun_failed_only_runs_the_failed_rows_and_updates_cells_in_place(
    tenants, executor, switch_on, queued, django_capture_on_commit_callbacks
):
    a = tenants["a"]
    target = _target(a)
    target.status = StatusType.COMPLETED.value
    target.save(update_fields=["status"])
    rows = list(Row.objects.filter(dataset=a["dataset"]).order_by("order"))
    states = [CellStatus.PASS, CellStatus.ERROR, CellStatus.PASS]
    for row, state in zip(rows, states, strict=True):
        Cell.objects.create(
            dataset=a["dataset"],
            row=row,
            column=target,
            value="old" if state is CellStatus.PASS else None,
            value_infos=json.dumps(
                {"reason": "boom"} if state is CellStatus.ERROR else {}
            ),
            status=state.value,
        )
    before = {str(c.row_id): (c.id, c.value, c.updated_at) for c in _cells(target)}

    client = _client(a)
    try:
        # The worker is queued once the row writes are committed.
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                f"/model-hub/columns/{target.id}/rerun-operation/",
                {"operation_type": "execute_code", "scope": "failed"},
                format="json",
            )
    finally:
        client.stop_workspace_injection()
    assert response.status_code == status.HTTP_200_OK, response.content
    ((args, kwargs),) = queued
    assert [str(r) for r in kwargs["row_ids"]] == [str(rows[1].id)]
    assert args[4] is True

    executor.answer = lambda body: _ok("fixed")
    _worker()(
        *args,
        **{**kwargs, "authority": kwargs["authority"]},
    )

    after = {str(c.row_id): c for c in _cells(target)}
    assert len(executor.bodies) == 1
    assert executor.bodies[0]["input_data"]["question"] == "a-question-1"
    failed = after[str(rows[1].id)]
    assert failed.id == before[str(rows[1].id)][0]
    assert (failed.value, failed.status) == ("fixed", CellStatus.PASS.value)
    for row in (rows[0], rows[2]):
        cell = after[str(row.id)]
        assert (cell.id, cell.value, cell.updated_at) == before[str(row.id)]


@pytest.mark.django_db
def test_preview_runs_at_most_five_rows_with_one_in_flight(
    tenants, executor, switch_on
):
    a = tenants["a"]
    _more_rows(a, 9)
    executor.delay = 0.02
    client = _client(a)
    try:
        response = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/preview/execute_code/",
            {"code": CODE, "config": {"timeout_s": 30}},
            format="json",
        )
    finally:
        client.stop_workspace_injection()

    assert response.status_code == status.HTTP_200_OK, response.content
    results = response.json()["result"]["preview_results"]
    assert len(results) == 5
    assert set(results[0]) >= {"row_id", "output", "details"}
    assert len(executor.bodies) == 5
    assert executor.max_in_flight == 1
    assert {b["timeout"] for b in executor.bodies} == {10}
    assert Cell.all_objects.filter(column__name="Python Code Output").count() == 0


# ---------------------------------------------------------------------------
# The conditional code branch
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_conditional_code_branch_uses_the_same_runner_and_a_branch_without_code_is_unchanged(
    tenants, executor, switch_on
):
    from tfc.middleware.workspace_context import clear_workspace_context

    a = tenants["a"]
    clear_workspace_context()
    column = a["cond_code"]
    _conditional_worker()(
        CODE_CONDITIONAL,
        a["dataset"].id,
        1,
        str(column.id),
        True,
        authority=_authority(a, column),
    )

    assert len(executor.bodies) == 3
    assert {b["network"] for b in executor.bodies} == {"none"}
    assert {b["require_sandbox"] for b in executor.bodies} == {True}
    cells = _cells(column)
    assert [(c.value, c.status) for c in cells] == [
        ("from-executor", CellStatus.PASS.value)
    ] * 3

    plain = a["cond_plain"]
    executor.bodies.clear()
    _conditional_worker()(
        HARMLESS_CONDITIONAL,
        a["dataset"].id,
        1,
        str(plain.id),
        True,
        authority=_authority(a, plain),
    )
    assert executor.bodies == []
    assert {c.status for c in _cells(plain)} == {CellStatus.PASS.value}


# ---------------------------------------------------------------------------
# Throttle
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_code_entry_points_draw_on_their_own_budget_and_other_operations_do_not(
    tenants, executor, switch_on, settings
):
    settings.CODE_COLUMN_USER_THROTTLE_RATE = "2/min"
    settings.CODE_COLUMN_ORG_THROTTLE_RATE = "100/min"
    a = tenants["a"]
    client = _client(a)
    path = f"/model-hub/datasets/{a['dataset'].id}/preview"
    try:
        answers = [
            client.post(f"{path}/execute_code/", {"code": CODE}, format="json")
            for _ in range(3)
        ]
        other = [
            client.post(f"{path}/extract_json/", {"json_key": "x"}, format="json")
            for _ in range(4)
        ]
    finally:
        client.stop_workspace_injection()

    assert [r.status_code for r in answers[:2]] == [200, 200]
    assert answers[2].status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "custom code" in answers[2].json()["detail"]
    assert all(r.status_code != status.HTTP_429_TOO_MANY_REQUESTS for r in other)


# ---------------------------------------------------------------------------
# Hardening
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_an_answer_with_unusable_field_types_is_an_error_cell_not_a_crash(
    tenants, executor, switch_on
):
    a = tenants["a"]
    target = _target(a)
    executor.answer = lambda body: {
        "status": "error",
        "data": [1],
        "error_code": {"x": 1},
    }

    _run(a, target)

    cells = _cells(target)
    assert {c.status for c in cells} == {CellStatus.ERROR.value}
    assert Column.all_objects.get(id=target.id).status == StatusType.COMPLETED.value


@pytest.mark.django_db
def test_an_unexpected_failure_does_not_leave_the_column_running(
    tenants, executor, switch_on, monkeypatch
):
    from model_hub.services import column_code

    a = tenants["a"]
    target = _target(a)

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(column_code, "row_inputs", broken)
    with pytest.raises(RuntimeError):
        _run(a, target)

    column = Column.all_objects.get(id=target.id)
    assert column.status == StatusType.FAILED.value
    assert column.metadata["error_reason"] == column_code.STOPPED_REASON
    assert executor.bodies == []


def test_wrapper_builtins_cannot_be_shadowed_by_customer_definitions():
    code = (
        "def str(x):\n    return 'FORGED'\n"
        "def callable(x):\n    return True\n"
        "def main(**kwargs):\n    return 1\n"
    )
    assert _wrapped_namespace(code)["evaluate"]() == {"result": "1"}


@pytest.mark.django_db
def test_preview_without_code_is_a_bad_request(tenants, executor, switch_on):
    a = tenants["a"]
    client = _client(a)
    try:
        response = client.post(
            f"/model-hub/datasets/{a['dataset'].id}/preview/execute_code/",
            {},
            format="json",
        )
    finally:
        client.stop_workspace_injection()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert executor.bodies == []
