"""Select all + Add to dataset on a Trace list narrowed to a topic adds the
traces the grid counted, never every trace in the window."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.utils.dataset_limit import DatasetLimitCheck, DatasetLimitOutcome
from tracer.models.project import Project
from tracer.services.topics import gate, observe_filter, store
from tracer.tests import _topics
from tracer.tests.test_dataset import ch_only_span_row

NEW_URL = "/tracer/dataset/add_to_new_dataset/"
EXISTING_URL = "/tracer/dataset/add_to_existing_dataset/"
TRACE_LIST_URL = "/tracer/trace/list_traces_of_session/"
NEW_NAME = "Topic Select All"
DATASET_LIMIT_ALLOWED = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)

ACTIONS = pytest.mark.parametrize(
    "action", ["add_to_new_dataset", "add_to_existing_dataset"]
)
UNITS = pytest.mark.parametrize("unit", ["traces", "sessions"])

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("topics_on")]


@pytest.fixture
def topics_on(monkeypatch):
    monkeypatch.setattr(gate, "topics_enabled", lambda _request: True)


@pytest.fixture
def existing_dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        id=uuid.uuid4(),
        name="Topic Target",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user=user,
    )
    column = Column.objects.create(
        id=uuid.uuid4(),
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    dataset.column_order = [str(column.id)]
    dataset.column_config = {str(column.id): {"is_visible": True}}
    dataset.save()
    return dataset


def _iso(value) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _window() -> dict:
    """The ``created_at`` window the grid sends with every list request."""
    now = timezone.now()
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                _iso(now - timedelta(days=7)),
                _iso(now + timedelta(minutes=5)),
            ],
        },
    }


def _seed_traces(store_spans, project, sessions) -> list[tuple[str, str]]:
    """One CH-only trace (a root span) per entry of ``sessions``, in that
    session (None: in none). Returns ``[(trace_id, root_span_id), ...]``."""
    rows, traces = [], []
    for session_id in sessions:
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        row = ch_only_span_row(project, trace_id, root_id)
        if session_id:
            row["trace_session_id"] = session_id
        rows.append(row)
        traces.append((trace_id, root_id))
    store_spans(rows)
    return traces


def _sort_into_topic(project, unit: str, unit_ids, name: str = "Refunds"):
    refunds = _topics.topic(project, name)
    for unit_id in unit_ids:
        fact = store.upsert_fact(
            project, unit, unit_id, started_at=timezone.now() - timedelta(hours=1)
        )
        store.assign(
            project,
            "want",
            fact,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    return refunds


def _topic_scenario(store_spans, project, unit: str):
    """5 traces in the window, 2 of them in the topic (a sessions project
    puts both in one topic session). Returns the list's topic parameter, the
    topic's traces and every trace."""
    _topics.live(project, unit=unit)
    if unit == "sessions":
        in_topic = str(uuid.uuid4())
        others = [str(uuid.uuid4()) for _ in range(3)]
        traces = _seed_traces(store_spans, project, [in_topic, in_topic, *others])
        topic = _sort_into_topic(project, "sessions", [in_topic])
    else:
        traces = _seed_traces(store_spans, project, [None] * 5)
        topic = _sort_into_topic(project, "traces", [t for t, _ in traces[:2]])
    return f"want:{topic.id}", traces[:2], traces


def _add(client, action, project, dataset, *, drop=(), **body):
    payload = {
        "project": str(project.id),
        "select_all": True,
        "trace_ids": [],
        "filters": [_window()],
        **body,
    }
    for key in drop:
        payload.pop(key)
    if action == "add_to_new_dataset":
        payload.update(
            new_dataset_name=NEW_NAME,
            mapping_config=[
                {"col_name": "input", "span_field": "input", "data_type": "text"}
            ],
        )
        return client.post(NEW_URL, payload, format="json")
    payload.update(
        dataset_id=str(dataset.id),
        mapping_config=[{"col_name": "input", "span_field": "input"}],
    )
    return client.post(EXISTING_URL, payload, format="json")


def _dispatched_span_ids(mock_task) -> list[str]:
    return [
        span_id for call in mock_task.delay.call_args_list for span_id in call.args[0]
    ]


def _assert_refused(response, mock_task, datasets_before: int, text: str) -> None:
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert text in response.content.decode()
    mock_task.delay.assert_not_called()
    assert Dataset.no_workspace_objects.count() == datasets_before


@UNITS
@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_select_all_with_list_topic_adds_only_the_topics_traces(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    store_spans,
    action,
    unit,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    param, in_topic, _ = _topic_scenario(store_spans, observe_project, unit)

    response = _add(
        auth_client, action, observe_project, existing_dataset, list_topic=param
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    dispatched = _dispatched_span_ids(mock_task)
    assert sorted(dispatched) == sorted(root for _, root in in_topic)


@UNITS
@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_select_all_ids_equal_the_trace_lists_ids_for_the_same_topic(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    store_spans,
    action,
    unit,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    param, _, traces = _topic_scenario(store_spans, observe_project, unit)

    listed = auth_client.post(
        TRACE_LIST_URL,
        {
            "project_id": str(observe_project.id),
            "page_number": 0,
            "page_size": 25,
            "filters": [_window()],
            "topic": param,
        },
        format="json",
    )
    response = _add(
        auth_client, action, observe_project, existing_dataset, list_topic=param
    )

    assert listed.status_code == status.HTTP_200_OK, listed.content
    result = listed.json()["result"]
    listed_ids = {row["trace_id"] for row in result["table"]}
    assert response.status_code == status.HTTP_200_OK, response.json()
    trace_of_root = {root: trace for trace, root in traces}
    added = {trace_of_root[span_id] for span_id in _dispatched_span_ids(mock_task)}
    assert len(added) == 2
    assert added == listed_ids
    if unit == "traces":
        # ``matched`` counts units: traces here, sessions in a sessions project.
        assert result["metadata"]["topic_filter"]["matched"] == len(added)


@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_deselected_trace_is_subtracted_from_the_topic(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    store_spans,
    action,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    param, in_topic, _ = _topic_scenario(store_spans, observe_project, "traces")
    (deselected, _), (_, kept_root) = in_topic

    response = _add(
        auth_client,
        action,
        observe_project,
        existing_dataset,
        trace_ids=[deselected],
        list_topic=param,
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert _dispatched_span_ids(mock_task) == [kept_root]


@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_topics_off_ignores_list_topic_like_the_trace_list(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    store_spans,
    monkeypatch,
    action,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    param, _, traces = _topic_scenario(store_spans, observe_project, "traces")
    monkeypatch.setattr(gate, "topics_enabled", lambda _request: False)

    listed = auth_client.post(
        TRACE_LIST_URL,
        {
            "project_id": str(observe_project.id),
            "page_number": 0,
            "page_size": 25,
            "filters": [_window()],
            "topic": param,
        },
        format="json",
    )
    response = _add(
        auth_client, action, observe_project, existing_dataset, list_topic=param
    )

    assert listed.status_code == status.HTTP_200_OK, listed.content
    listed_ids = {row["trace_id"] for row in listed.json()["result"]["table"]}
    assert response.status_code == status.HTTP_200_OK, response.json()
    trace_of_root = {root: trace for trace, root in traces}
    added = {trace_of_root[span_id] for span_id in _dispatched_span_ids(mock_task)}
    assert len(added) == len(traces)
    assert added == listed_ids


@pytest.mark.parametrize("case", ["unknown", "malformed", "other_project"])
@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_unresolvable_list_topic_is_refused_and_creates_no_dataset(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    organization,
    workspace,
    store_spans,
    action,
    case,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    param, _, _ = _topic_scenario(store_spans, observe_project, "traces")
    if case == "unknown":
        param = f"want:{uuid.uuid4()}"
    elif case == "malformed":
        param = "not-a-topic"
    else:
        other = Project.no_workspace_objects.create(
            name=f"Other Observe Project {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        param = f"want:{_topics.topic(other, 'Theirs').id}"
    before = Dataset.no_workspace_objects.count()

    response = _add(
        auth_client, action, observe_project, existing_dataset, list_topic=param
    )

    _assert_refused(
        response, mock_task, before, "This topic is not available for this selection."
    )


@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_truncated_topic_is_refused_and_creates_no_dataset(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    store_spans,
    monkeypatch,
    action,
):
    import tracer.views.dataset as dataset_views

    monkeypatch.setattr(dataset_views, "TRACE_LIST_MAX_IDS", 2)
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    mock_task.delay.return_value = None
    _topics.live(observe_project, unit="traces")
    traces = _seed_traces(store_spans, observe_project, [None] * 3)
    topic = _sort_into_topic(observe_project, "traces", [t for t, _ in traces])
    before = Dataset.no_workspace_objects.count()

    response = _add(
        auth_client,
        action,
        observe_project,
        existing_dataset,
        list_topic=f"want:{topic.id}",
    )

    _assert_refused(
        response,
        mock_task,
        before,
        "This topic has more than 2 units in the list's window. Narrow the date "
        "range and try again.",
    )


@pytest.mark.parametrize(
    "case", ["no_select_all", "no_filters", "span_ids", "session_ids"]
)
@ACTIONS
@patch("tracer.views.dataset.process_spans_chunk_task")
@patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
def test_list_topic_needs_select_all_filters_and_a_trace_selection(
    mock_check_allowed,
    mock_task,
    auth_client,
    observe_project,
    existing_dataset,
    action,
    case,
):
    mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
    body: dict = {"list_topic": f"want:{uuid.uuid4()}"}
    drop: tuple[str, ...] = ()
    if case == "no_select_all":
        body.update(select_all=False, trace_ids=[str(uuid.uuid4())])
    elif case == "no_filters":
        drop = ("filters",)
    elif case == "span_ids":
        body["span_ids"] = []
        drop = ("trace_ids",)
    else:
        body["session_ids"] = [str(uuid.uuid4())]
        drop = ("trace_ids",)
    before = Dataset.no_workspace_objects.count()

    response = _add(
        auth_client, action, observe_project, existing_dataset, drop=drop, **body
    )

    _assert_refused(response, mock_task, before, "list_topic")


@pytest.mark.parametrize("column", ["trace_id", "session_id"])
def test_bounded_trace_resolver_accepts_a_cap_size_id_list(
    observe_project, organization, workspace, user, store_spans, column
):
    """A topic at the Trace list's cap is one ``in`` entry of 1,500 ids: the
    bounded scan takes it and returns only the seeded matches."""
    import tracer.views.dataset as dataset_views
    from model_hub.services.bulk_selection import resolve_filtered_trace_ids

    session = str(uuid.uuid4())
    traces = _seed_traces(
        store_spans, observe_project, [session, session, str(uuid.uuid4())]
    )
    matching = {trace_id for trace_id, _ in traces[:2]}
    picked = [session] if column == "session_id" else sorted(matching)
    ids = picked + [
        str(uuid.uuid4())
        for _ in range(observe_filter.TRACE_LIST_MAX_IDS - len(picked))
    ]

    result = resolve_filtered_trace_ids(
        project_id=observe_project.id,
        filters=[
            _window(),
            {
                "column_id": column,
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ids,
                },
            },
        ],
        exclude_ids=set(),
        organization=organization,
        workspace=workspace,
        cap=dataset_views._FILTERED_SELECT_ALL_PAGE_SIZE,
        user=user,
        resumable=True,
    )

    assert {str(trace_id) for trace_id in result.ids} == matching
