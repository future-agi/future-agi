"""PostgreSQL integration tests for project scoping in ``_bulk_update_traces``.

``_bulk_update_traces`` enforces project ownership both in memory and at the
SQL query level so traces belonging to another project are never mutated even
if an upstream filter passes them through or a caller passes foreign trace rows
directly. All data here is synthetic.
"""

import inspect
import json
import uuid
from unittest.mock import Mock

import pytest
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.utils import trace_ingestion

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

FOREIGN_INPUT = {"prompt": "synthetic original foreign input"}
FOREIGN_OUTPUT = {"response": "synthetic original foreign output"}
OWN_INITIAL_INPUT = {"prompt": "synthetic initial own input"}
OWN_INITIAL_OUTPUT = {"response": "synthetic initial own output"}
UPDATED_INPUT = {"prompt": "synthetic updated batch input"}
UPDATED_OUTPUT = {"response": "synthetic updated batch output"}
SECOND_UPDATED_INPUT = {"prompt": "synthetic project b batch input"}
SECOND_UPDATED_OUTPUT = {"response": "synthetic project b batch output"}


def _attr(key: str, value: str) -> dict:
    return {"key": key, "value": {"string_value": value}}


def _span_id() -> str:
    return uuid.uuid4().hex[:16]


def _root_span(
    trace_id: uuid.UUID,
    span_id: str,
    *,
    input_payload: dict,
    output_payload: dict,
    session: str | None = None,
) -> dict:
    attrs = [
        _attr("fi.span.kind", "CHAIN"),
        _attr("input.value", json.dumps(input_payload)),
        _attr("output.value", json.dumps(output_payload)),
    ]
    if session:
        attrs.append(_attr("session.id", session))
    return {
        "trace_id": trace_id.hex,
        "span_id": span_id,
        "name": "synthetic-root-span",
        "start_time_unix_nano": 1_750_000_000_000_000_000,
        "end_time_unix_nano": 1_750_000_000_001_000_000,
        "attributes": attrs,
    }


def _resource_spans_block(project: Project, spans: list[dict]) -> dict:
    return {
        "resource": {
            "attributes": [
                _attr("project_name", project.name),
                _attr("project_type", "observe"),
            ]
        },
        "scope_spans": [{"spans": spans}],
    }


def _run_otlp_payload(
    monkeypatch,
    organization_id: uuid.UUID,
    user_id: int | uuid.UUID,
    workspace_id: uuid.UUID,
    resource_spans: list[dict],
) -> Mock:
    payload = json.dumps({"resource_spans": resource_spans}).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    emit = Mock()
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", emit)
    inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)(
        "bulk-update-project-guard-test",
        str(organization_id),
        str(user_id),
        str(workspace_id),
    )
    return emit


def _make_trace(
    project: Project,
    *,
    input_payload: dict,
    output_payload: dict,
    session_name: str,
) -> Trace:
    return Trace.objects.create(
        project=project,
        input=input_payload,
        output=output_payload,
        session_id=deterministic_trace_session_id(project.id, session_name),
    )


def _assert_trace_state(
    trace_id: uuid.UUID,
    *,
    project_id: uuid.UUID,
    expected_input: dict,
    expected_output: dict,
    expected_session_id: uuid.UUID,
    include_deleted: bool = False,
) -> None:
    manager = Trace.all_objects if include_deleted else Trace.objects
    stored = manager.using("default").get(id=trace_id)
    assert stored.project_id == project_id
    assert stored.input == expected_input
    assert stored.output == expected_output
    assert stored.session_id == expected_session_id


@pytest.fixture
def same_org_project(observe_project):
    return Project.objects.create(
        name="Guard Same Org Project B",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def other_org_project(user):
    organization = Organization.objects.create(name="Guard Other Org")
    workspace = Workspace.no_workspace_objects.create(
        name="Guard Other Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    return Project.no_workspace_objects.create(
        name="Guard Other Org Project B",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.mark.parametrize("project_b_fixture", ["same_org_project", "other_org_project"])
def test_bulk_update_traces_leaves_foreign_project_trace_unchanged(
    request, observe_project, project_b_fixture
):
    """Passing a foreign-project trace straight to ``_bulk_update_traces``
    leaves that trace unchanged in PostgreSQL and in memory while updating
    valid traces of the batch's project cleanly."""
    project_b = request.getfixturevalue(project_b_fixture)
    foreign_trace = _make_trace(
        observe_project,
        input_payload=FOREIGN_INPUT,
        output_payload=FOREIGN_OUTPUT,
        session_name="foreign-session",
    )
    own_trace = _make_trace(
        project_b,
        input_payload=OWN_INITIAL_INPUT,
        output_payload=OWN_INITIAL_OUTPUT,
        session_name="own-initial-session",
    )
    new_session_id = deterministic_trace_session_id(project_b.id, "own-updated-session")

    traces_to_update = {
        str(foreign_trace.id): {
            "input": UPDATED_INPUT,
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
        str(own_trace.id): {
            "input": UPDATED_INPUT,
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
    }
    all_traces = {foreign_trace.id: foreign_trace, own_trace.id: own_trace}

    with capture_logs() as logs:
        trace_ingestion._bulk_update_traces(traces_to_update, all_traces, project_b.id)

    _assert_trace_state(
        foreign_trace.id,
        project_id=observe_project.id,
        expected_input=FOREIGN_INPUT,
        expected_output=FOREIGN_OUTPUT,
        expected_session_id=foreign_trace.session_id,
    )
    # The foreign Trace instance in memory was not mutated either.
    assert foreign_trace.input == FOREIGN_INPUT
    assert foreign_trace.output == FOREIGN_OUTPUT

    _assert_trace_state(
        own_trace.id,
        project_id=project_b.id,
        expected_input=UPDATED_INPUT,
        expected_output=UPDATED_OUTPUT,
        expected_session_id=new_session_id,
    )

    skip_events = [
        entry
        for entry in logs
        if entry.get("event") == "trace_bulk_update_foreign_project_skipped"
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["skipped_traces"] == 1
    serialized_event = json.dumps(skip_events[0], default=str)
    assert str(foreign_trace.id) not in serialized_event
    assert str(observe_project.id) not in serialized_event


@pytest.mark.parametrize("project_b_fixture", ["same_org_project", "other_org_project"])
def test_bulk_update_traces_enforces_sql_project_scope_for_stale_and_json_null(
    request, observe_project, project_b_fixture
):
    """Even with a stale in-memory ``project_id`` and a non-finite float
    hitting the JSON-null ``update()`` path, PostgreSQL WHERE scoping keeps the
    foreign project's trace completely unchanged."""
    project_b = request.getfixturevalue(project_b_fixture)
    foreign_trace = _make_trace(
        observe_project,
        input_payload=FOREIGN_INPUT,
        output_payload=FOREIGN_OUTPUT,
        session_name="foreign-session",
    )
    own_trace = _make_trace(
        project_b,
        input_payload=OWN_INITIAL_INPUT,
        output_payload=OWN_INITIAL_OUTPUT,
        session_name="own-initial-session",
    )
    new_session_id = deterministic_trace_session_id(project_b.id, "json-null-session")

    # Simulate a stale in-memory Trace whose project_id does not match the DB row.
    stale_foreign = Trace(id=foreign_trace.id, project_id=project_b.id, deleted=False)
    traces_to_update = {
        str(foreign_trace.id): {
            "input": float("nan"),
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
        str(own_trace.id): {
            "input": float("nan"),
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
    }
    all_traces = {foreign_trace.id: stale_foreign, own_trace.id: own_trace}

    trace_ingestion._bulk_update_traces(traces_to_update, all_traces, str(project_b.id))

    _assert_trace_state(
        foreign_trace.id,
        project_id=observe_project.id,
        expected_input=FOREIGN_INPUT,
        expected_output=FOREIGN_OUTPUT,
        expected_session_id=foreign_trace.session_id,
    )

    own_rows = Trace.objects.using("default").filter(id=own_trace.id)
    assert own_rows.filter(input__isnull=False).exists()
    own_stored = own_rows.get()
    assert own_stored.input is None
    assert own_stored.output == UPDATED_OUTPUT
    assert own_stored.session_id == new_session_id


def test_bulk_update_traces_fails_closed_on_invalid_project_and_skips_deleted(
    observe_project,
):
    """Invalid project identifiers update nothing, and soft-deleted traces are
    skipped in memory and in PostgreSQL while live own-project traces update."""
    live_trace = _make_trace(
        observe_project,
        input_payload=OWN_INITIAL_INPUT,
        output_payload=OWN_INITIAL_OUTPUT,
        session_name="live-initial-session",
    )
    deleted_trace = _make_trace(
        observe_project,
        input_payload=FOREIGN_INPUT,
        output_payload=FOREIGN_OUTPUT,
        session_name="deleted-session",
    )
    deleted_trace.delete()
    deleted_row = Trace.all_objects.using("default").get(id=deleted_trace.id)

    new_session_id = deterministic_trace_session_id(
        observe_project.id, "live-updated-session"
    )
    updates = {
        str(live_trace.id): {
            "input": UPDATED_INPUT,
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
        str(deleted_row.id): {
            "input": UPDATED_INPUT,
            "output": UPDATED_OUTPUT,
            "session_id": new_session_id,
        },
    }
    all_traces = {live_trace.id: live_trace, deleted_row.id: deleted_row}

    for invalid_project_id in ("", "not-a-valid-uuid"):
        trace_ingestion._bulk_update_traces(updates, all_traces, invalid_project_id)

    _assert_trace_state(
        live_trace.id,
        project_id=observe_project.id,
        expected_input=OWN_INITIAL_INPUT,
        expected_output=OWN_INITIAL_OUTPUT,
        expected_session_id=live_trace.session_id,
    )

    trace_ingestion._bulk_update_traces(updates, all_traces, observe_project.id)

    _assert_trace_state(
        deleted_row.id,
        project_id=observe_project.id,
        expected_input=FOREIGN_INPUT,
        expected_output=FOREIGN_OUTPUT,
        expected_session_id=deleted_row.session_id,
        include_deleted=True,
    )
    assert deleted_row.input == FOREIGN_INPUT
    _assert_trace_state(
        live_trace.id,
        project_id=observe_project.id,
        expected_input=UPDATED_INPUT,
        expected_output=UPDATED_OUTPUT,
        expected_session_id=new_session_id,
    )


@pytest.mark.parametrize("project_b_fixture", ["same_org_project", "other_org_project"])
def test_otlp_batch_ingest_protects_foreign_trace_with_eligibility_passthrough(
    request, monkeypatch, observe_project, user, project_b_fixture
):
    """Real ``bulk_create_observation_span_task`` OTLP batch ingest leaves a
    foreign project's trace untouched even if ``_eligible_trace_spans`` passes
    all spans through, while still updating the batch's own traces cleanly."""
    project_b = request.getfixturevalue(project_b_fixture)
    foreign_trace = _make_trace(
        observe_project,
        input_payload=FOREIGN_INPUT,
        output_payload=FOREIGN_OUTPUT,
        session_name="foreign-session",
    )
    own_trace_id = uuid.uuid4()
    foreign_span_id, own_span_id = _span_id(), _span_id()

    monkeypatch.setattr(
        trace_ingestion,
        "_eligible_trace_spans",
        lambda parsed_data_list, all_traces: parsed_data_list,
    )

    with capture_logs() as logs:
        _run_otlp_payload(
            monkeypatch,
            project_b.organization_id,
            user.pk,
            project_b.workspace_id,
            [
                _resource_spans_block(
                    project_b,
                    [
                        _root_span(
                            foreign_trace.id,
                            foreign_span_id,
                            input_payload=UPDATED_INPUT,
                            output_payload=UPDATED_OUTPUT,
                            session="b-session",
                        ),
                        _root_span(
                            own_trace_id,
                            own_span_id,
                            input_payload=UPDATED_INPUT,
                            output_payload=UPDATED_OUTPUT,
                            session="b-session",
                        ),
                    ],
                )
            ],
        )

    _assert_trace_state(
        foreign_trace.id,
        project_id=observe_project.id,
        expected_input=FOREIGN_INPUT,
        expected_output=FOREIGN_OUTPUT,
        expected_session_id=foreign_trace.session_id,
    )
    _assert_trace_state(
        own_trace_id,
        project_id=project_b.id,
        expected_input=UPDATED_INPUT,
        expected_output=UPDATED_OUTPUT,
        expected_session_id=deterministic_trace_session_id(project_b.id, "b-session"),
    )
    assert (
        ObservationSpan.no_workspace_objects.using("default")
        .filter(id=own_span_id, project_id=project_b.id, trace_id=own_trace_id)
        .exists()
    )
    assert any(
        entry.get("event") == "trace_bulk_update_foreign_project_skipped"
        and entry.get("skipped_traces") == 1
        for entry in logs
    )


def test_multi_project_otlp_batch_updates_each_project_and_isolates_projects(
    monkeypatch, observe_project, same_org_project, user
):
    """A multi-project OTLP batch updates each project's own traces cleanly,
    and even when ``_eligible_trace_spans`` passes all spans through a span
    under Project A cannot mutate a trace owned by Project B in the same batch."""
    a_trace = _make_trace(
        observe_project,
        input_payload=OWN_INITIAL_INPUT,
        output_payload=OWN_INITIAL_OUTPUT,
        session_name="a-initial-session",
    )
    b_trace = _make_trace(
        same_org_project,
        input_payload=FOREIGN_INPUT,
        output_payload=FOREIGN_OUTPUT,
        session_name="b-initial-session",
    )

    with capture_logs() as normal_logs:
        _run_otlp_payload(
            monkeypatch,
            observe_project.organization_id,
            user.pk,
            observe_project.workspace_id,
            [
                _resource_spans_block(
                    observe_project,
                    [
                        _root_span(
                            a_trace.id,
                            _span_id(),
                            input_payload=UPDATED_INPUT,
                            output_payload=UPDATED_OUTPUT,
                            session="a-updated-session",
                        )
                    ],
                ),
                _resource_spans_block(
                    same_org_project,
                    [
                        _root_span(
                            b_trace.id,
                            _span_id(),
                            input_payload=SECOND_UPDATED_INPUT,
                            output_payload=SECOND_UPDATED_OUTPUT,
                            session="b-updated-session",
                        )
                    ],
                ),
            ],
        )

    _assert_trace_state(
        a_trace.id,
        project_id=observe_project.id,
        expected_input=UPDATED_INPUT,
        expected_output=UPDATED_OUTPUT,
        expected_session_id=deterministic_trace_session_id(
            observe_project.id, "a-updated-session"
        ),
    )
    b_updated_session = deterministic_trace_session_id(
        same_org_project.id, "b-updated-session"
    )
    _assert_trace_state(
        b_trace.id,
        project_id=same_org_project.id,
        expected_input=SECOND_UPDATED_INPUT,
        expected_output=SECOND_UPDATED_OUTPUT,
        expected_session_id=b_updated_session,
    )
    assert not any(
        entry.get("event") == "trace_bulk_update_foreign_project_skipped"
        for entry in normal_logs
    )

    # Pass all spans through _eligible_trace_spans while both projects appear in
    # one batch: Project A targets Project B's trace; Project B adds its own.
    b_fresh_trace_id = uuid.uuid4()
    monkeypatch.setattr(
        trace_ingestion,
        "_eligible_trace_spans",
        lambda parsed_data_list, all_traces: parsed_data_list,
    )

    with capture_logs() as passthrough_logs:
        _run_otlp_payload(
            monkeypatch,
            observe_project.organization_id,
            user.pk,
            observe_project.workspace_id,
            [
                _resource_spans_block(
                    observe_project,
                    [
                        _root_span(
                            b_trace.id,
                            _span_id(),
                            input_payload=OWN_INITIAL_INPUT,
                            output_payload=OWN_INITIAL_OUTPUT,
                            session="a-cross-session",
                        )
                    ],
                ),
                _resource_spans_block(
                    same_org_project,
                    [
                        _root_span(
                            b_fresh_trace_id,
                            _span_id(),
                            input_payload=UPDATED_INPUT,
                            output_payload=UPDATED_OUTPUT,
                            session="b-fresh-session",
                        )
                    ],
                ),
            ],
        )

    _assert_trace_state(
        b_trace.id,
        project_id=same_org_project.id,
        expected_input=SECOND_UPDATED_INPUT,
        expected_output=SECOND_UPDATED_OUTPUT,
        expected_session_id=b_updated_session,
    )
    _assert_trace_state(
        b_fresh_trace_id,
        project_id=same_org_project.id,
        expected_input=UPDATED_INPUT,
        expected_output=UPDATED_OUTPUT,
        expected_session_id=deterministic_trace_session_id(
            same_org_project.id, "b-fresh-session"
        ),
    )
    assert any(
        entry.get("event") == "trace_bulk_update_foreign_project_skipped"
        and entry.get("skipped_traces") == 1
        for entry in passthrough_logs
    )
