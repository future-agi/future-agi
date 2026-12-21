"""Dataset column operations bound ``concurrency``.

The value sizes a worker thread pool that runs one job per row. Requests
outside 1..cap are refused, and every worker task clamps the value it is
given, so stored metadata or queued jobs from before the cap stay bounded.
"""

import uuid
from unittest.mock import DEFAULT, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.constants import (
    DEFAULT_DATASET_COLUMN_CONCURRENCY,
    MAX_DATASET_COLUMN_CONCURRENCY,
)
from model_hub.serializers.contracts import (
    AddApiColumnRequestSerializer,
    ClassifyColumnRequestSerializer,
    ConditionalColumnRequestSerializer,
    ExtractEntitiesRequestSerializer,
    ExtractJsonColumnRequestSerializer,
    PythonCodeColumnRequestSerializer,
    VectorDBColumnRequestSerializer,
)
from model_hub.utils.column_concurrency import bounded_concurrency
from model_hub.views import develop_dataset as develop_dataset_views
from model_hub.views import dynamic_columns as dynamic_columns_views
from model_hub.views.dynamic_columns import ExecutePythonCodeView

CAP = MAX_DATASET_COLUMN_CONCURRENCY
HUGE = 10_000
CAP_MESSAGE = f"Concurrency must be between 1 and {CAP}."

_COLUMN = str(uuid.uuid4())
_API_CONFIG = {"url": "https://example.com", "method": "GET", "output_type": "string"}

# (serializer, minimal valid payload without concurrency)
SERIALIZER_CASES = [
    (
        VectorDBColumnRequestSerializer,
        {"column_id": _COLUMN, "sub_type": "pinecone", "api_key": "k"},
    ),
    (ExtractJsonColumnRequestSerializer, {"column_id": _COLUMN, "json_key": "a.b"}),
    (ClassifyColumnRequestSerializer, {"column_id": _COLUMN, "labels": ["a", "b"]}),
    (
        ExtractEntitiesRequestSerializer,
        {"column_id": _COLUMN, "instruction": "Extract companies"},
    ),
    (AddApiColumnRequestSerializer, {"column_name": "api", "config": _API_CONFIG}),
    (PythonCodeColumnRequestSerializer, {"code": "def main(**kwargs): return 1"}),
    (
        ConditionalColumnRequestSerializer,
        {"config": [{"type": "else", "value": "x"}], "new_column_name": "cond"},
    ),
]
SERIALIZER_IDS = [case[0].__name__ for case in SERIALIZER_CASES]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (HUGE, CAP),
        (CAP + 1, CAP),
        (CAP, CAP),
        (3, 3),
        (1, 1),
        (0, 1),
        (-5, 1),
        ("7", 7),
        (None, DEFAULT_DATASET_COLUMN_CONCURRENCY),
        ("many", DEFAULT_DATASET_COLUMN_CONCURRENCY),
        (float("inf"), DEFAULT_DATASET_COLUMN_CONCURRENCY),
    ],
)
def test_bounded_concurrency_stays_within_one_and_cap(value, expected):
    assert bounded_concurrency(value) == expected


@pytest.mark.parametrize(
    ("serializer_class", "payload"), SERIALIZER_CASES, ids=SERIALIZER_IDS
)
@pytest.mark.parametrize("concurrency", [0, -1, CAP + 1, HUGE])
def test_request_serializer_rejects_concurrency_outside_range(
    serializer_class, payload, concurrency
):
    serializer = serializer_class(data={**payload, "concurrency": concurrency})

    assert not serializer.is_valid()
    assert [str(error) for error in serializer.errors["concurrency"]] == [CAP_MESSAGE]


@pytest.mark.parametrize(
    ("serializer_class", "payload"), SERIALIZER_CASES, ids=SERIALIZER_IDS
)
@pytest.mark.parametrize("concurrency", [1, CAP])
def test_request_serializer_accepts_concurrency_in_range(
    serializer_class, payload, concurrency
):
    serializer = serializer_class(data={**payload, "concurrency": concurrency})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["concurrency"] == concurrency


@pytest.mark.parametrize(
    ("serializer_class", "payload"), SERIALIZER_CASES, ids=SERIALIZER_IDS
)
def test_request_serializer_default_concurrency_is_within_cap(
    serializer_class, payload
):
    serializer = serializer_class(data=payload)

    assert serializer.is_valid(), serializer.errors
    assert (
        serializer.validated_data["concurrency"] == DEFAULT_DATASET_COLUMN_CONCURRENCY
    )


ROUTED_CASES = [
    (
        "/model-hub/datasets/{}/add_vector_db_column/",
        {"column_id": _COLUMN, "sub_type": "pinecone", "api_key": "k"},
    ),
    (
        "/model-hub/develops/{}/extract-json-column/",
        {"column_id": _COLUMN, "json_key": "payload.answer"},
    ),
    (
        "/model-hub/datasets/{}/classify-column/",
        {"column_id": _COLUMN, "labels": ["good", "bad"]},
    ),
    (
        "/model-hub/datasets/{}/extract-entities/",
        {"column_id": _COLUMN, "instruction": "Extract companies"},
    ),
    (
        "/model-hub/datasets/{}/add-api-column/",
        {"column_name": "api_result", "config": _API_CONFIG},
    ),
    (
        "/model-hub/datasets/{}/conditional-column/",
        {
            "config": [{"type": "else", "value": "fallback"}],
            "new_column_name": "condition_result",
        },
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("path", "payload"), ROUTED_CASES)
@pytest.mark.parametrize("concurrency", [0, CAP + 1])
def test_routed_column_operation_returns_400_for_concurrency_outside_range(
    auth_client, path, payload, concurrency
):
    response = auth_client.post(
        path.format(uuid.uuid4()),
        {**payload, "concurrency": concurrency},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["details"]["concurrency"] == [CAP_MESSAGE]


@pytest.mark.django_db
@pytest.mark.parametrize("concurrency", [0, CAP + 1])
def test_execute_code_returns_400_for_concurrency_outside_range(user, concurrency):
    request = APIRequestFactory().post(
        f"/model-hub/datasets/{uuid.uuid4()}/execute-code/",
        {
            "code": "def main(**kwargs): return 'ok'",
            "new_column_name": "python_result",
            "concurrency": concurrency,
        },
        format="json",
    )
    force_authenticate(request, user=user)

    response = ExecutePythonCodeView.as_view()(request, dataset_id=uuid.uuid4())

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert [str(e) for e in response.data["details"]["concurrency"]] == [CAP_MESSAGE]


def _ids():
    return {
        "dataset_id": str(uuid.uuid4()),
        "new_column_id": str(uuid.uuid4()),
    }


# (module, task name, keyword arguments other than concurrency). Keywords,
# because concurrency sits at a different position in each task.
TASK_CASES = [
    (
        dynamic_columns_views,
        "classify_column_async",
        {"column_id": _COLUMN, "labels": ["a", "b"], "model": "gpt-4o"},
    ),
    (
        dynamic_columns_views,
        "extract_async",
        {"source_column_id": _COLUMN, "instruction": "x", "model": "gpt-4"},
    ),
    (
        dynamic_columns_views,
        "extract_json_async",
        {"column_id": _COLUMN, "json_key": "a"},
    ),
    (
        dynamic_columns_views,
        "execute_python_code_async",
        {"code": "def main(**kwargs): return 1"},
    ),
    (
        dynamic_columns_views,
        "conditional_column_async",
        {"config": [{"type": "else", "value": "x"}]},
    ),
    (
        dynamic_columns_views,
        "add_vector_db_column_async",
        {"config": {}, "input_column_id": _COLUMN, "org_id": str(uuid.uuid4())},
    ),
    (
        dynamic_columns_views,
        "add_api_column_async",
        {"config": _API_CONFIG},
    ),
    (
        develop_dataset_views,
        "extract_json_async",
        {"column_id": _COLUMN, "json_key": "a"},
    ),
    (
        develop_dataset_views,
        "classify_column_async",
        {"column_id": _COLUMN, "labels": ["a", "b"], "model": "gpt-4o"},
    ),
    (
        develop_dataset_views,
        "extract_async",
        {"source_column_id": _COLUMN, "instruction": "x", "model": "gpt-4"},
    ),
    (
        develop_dataset_views,
        "add_api_column_async",
        {"config": _API_CONFIG},
    ),
    (
        develop_dataset_views,
        "execute_python_code_async",
        {"code": "def main(**kwargs): return 1"},
    ),
    (
        develop_dataset_views,
        "conditional_column_async",
        {"config": [{"type": "else", "value": "x"}]},
    ),
    (
        develop_dataset_views,
        "add_vector_db_column_async",
        {"config": {}, "input_column_id": _COLUMN, "org_id": str(uuid.uuid4())},
    ),
]


def _rerun_flags(module):
    """Only the dynamic_columns copies take is_rerun; cover both pool branches."""
    if module is dynamic_columns_views:
        return (False, True)
    return (None,)


RERUN_CASES = [
    pytest.param(*case, rerun, id=f"{case[0].__name__}.{case[1]}-rerun={rerun}")
    for case in TASK_CASES
    for rerun in _rerun_flags(case[0])
]


def _run_task(module, name, kwargs, concurrency, rerun):
    """Run the task body in this thread with the pool and the models stubbed.

    The stubbed querysets are empty, so the pool is opened but given no work;
    only the size it was opened with is observed.
    """
    call = {**kwargs, **_ids(), "concurrency": concurrency}
    if rerun is not None:
        call["is_rerun"] = rerun
    with (
        patch.object(module, "ThreadPoolExecutor") as pool,
        patch.multiple(
            module, Cell=DEFAULT, Column=DEFAULT, Row=DEFAULT, Dataset=DEFAULT
        ),
        # Code columns refuse up front while the deployment switch is off; this
        # test is about pool size, and the refusal has its own tests.
        patch("model_hub.services.column_code.preflight_column_code"),
    ):
        getattr(module, name)._original_func(**call)
    return pool


@pytest.mark.django_db
@pytest.mark.parametrize(("module", "name", "kwargs", "rerun"), RERUN_CASES)
def test_task_clamps_stored_huge_concurrency_to_cap(module, name, kwargs, rerun):
    pool = _run_task(module, name, kwargs, HUGE, rerun)

    pool.assert_called_once()
    assert pool.call_args.kwargs["max_workers"] == CAP


@pytest.mark.django_db
@pytest.mark.parametrize(("module", "name", "kwargs", "rerun"), RERUN_CASES)
@pytest.mark.parametrize(
    ("concurrency", "expected"),
    [(3, 3), (0, 1), (None, DEFAULT_DATASET_COLUMN_CONCURRENCY)],
)
def test_task_pool_size_within_range(
    module, name, kwargs, rerun, concurrency, expected
):
    pool = _run_task(module, name, kwargs, concurrency, rerun)

    pool.assert_called_once()
    assert pool.call_args.kwargs["max_workers"] == expected
