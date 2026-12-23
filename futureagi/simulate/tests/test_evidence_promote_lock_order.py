"""Promoting duplicate cases and checking import readability read Observe and
dataset sources before taking the environment row lock."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from mcp_server.api_executor import APIExecutionError
from model_hub.models.develop_dataset import Cell
from simulate.models import EvidenceImport, EvidenceImportCase, HostedHarnessJob
from simulate.selectors.evidence_import import SessionTraces
from simulate.selectors.held_back import held_back
from simulate.services import agent_fix_issue as jobs
from simulate.services import evidence_import as evidence_import_service
from simulate.services.evidence_drafts import scenario_key_for
from simulate.services.evidence_import import (
    create_evidence_import,
    discard_evidence_import,
    discard_open_cases,
    reject_cases,
)
from simulate.tests.test_agent_fix_issue import LAUNCH, _drafted
from simulate.tests.test_agent_fix_issue import boundaries as boundaries
from simulate.tests.test_agent_fix_issue import issues_entitled as issues_entitled
from simulate.tests.test_agent_fix_outside import (
    HELD,
    _added_as_held,
    _exchanges,
    _grant,
    _key_holds_back,
    _tool,
)
from simulate.tests.test_agent_fix_outside import entitled as entitled
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_evidence_datasets import CHAT, EXPECTED, _row
from simulate.tests.test_evidence_datasets import _create as _create_rows
from simulate.tests.test_evidence_datasets import columns as columns
from simulate.tests.test_evidence_datasets import dataset as dataset
from simulate.tests.test_evidence_import_api import _evidence, _observe
from simulate.tests.test_evidence_import_api import client as client
from simulate.tests.test_evidence_import_api import project as project
from simulate.tests.test_harness_versioning_backfill import storage as storage

pytestmark = pytest.mark.django_db


def _env_locked(queries: CaptureQueriesContext) -> bool:
    return any(
        "FOR UPDATE" in query["sql"] and HostedHarnessJob._meta.db_table in query["sql"]
        for query in queries.captured_queries
    )


def _stored(made: dict) -> list[EvidenceImportCase]:
    return list(
        EvidenceImportCase.objects.filter(evidence_import_id=made["id"]).order_by(
            "position"
        )
    )


@contextmanager
def _watch_current_evidence(queries: CaptureQueriesContext):
    read = evidence_import_service.current_evidence
    locked_at_read: list[bool] = []

    def traced(*args, **kwargs):
        locked_at_read.append(_env_locked(queries))
        return read(*args, **kwargs)

    with patch.object(evidence_import_service, "current_evidence", side_effect=traced):
        yield locked_at_read


@pytest.mark.parametrize("source_changed", [False, True])
def test_discard_reads_existing_original_before_environment_lock(
    client, environment, dataset, columns, source_changed
):
    same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
    a, b = [_row(dataset, index, same) for index in range(2)]
    first = _create_rows(client, environment, dataset, [a], columns).json()
    repeat = _create_rows(client, environment, dataset, [b], columns).json()
    a.delete()
    fresh = _create_rows(client, environment, dataset, [b], columns).json()
    if source_changed:
        Cell.objects.filter(row=b, column=columns["expected"]).update(value="Refuse.")

    first_import = EvidenceImport.no_workspace_objects.get(pk=first["id"])
    with (
        CaptureQueriesContext(connection) as seen,
        _watch_current_evidence(seen) as locked_at_read,
    ):
        discard_evidence_import(first_import)

    assert locked_at_read == [False]
    [promoted] = _stored(repeat)
    [current] = _stored(fresh)
    if source_changed:
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
    else:
        assert (promoted.status, promoted.duplicate_of_id) == ("duplicate", current.id)


def test_discard_tells_apart_competing_copy_whose_source_changed_before_lock(
    client, environment, dataset, columns
):
    same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
    other = {**same, columns["expected"]: "Refuse."}
    a, d, b = [_row(dataset, i, values) for i, values in enumerate((same, other, same))]
    first = _create_rows(client, environment, dataset, [a, d], columns).json()
    old = _create_rows(client, environment, dataset, [b], columns).json()
    Cell.objects.filter(row=b, column=columns["expected"]).update(value="Refuse.")
    fresh = _create_rows(client, environment, dataset, [b], columns).json()

    first_import = EvidenceImport.no_workspace_objects.get(pk=first["id"])
    with (
        CaptureQueriesContext(connection) as seen,
        _watch_current_evidence(seen) as locked_at_read,
    ):
        discard_evidence_import(first_import)

    assert locked_at_read
    assert not any(locked_at_read)
    [earlier] = _stored(old)
    [current] = _stored(fresh)
    assert (current.status, current.duplicate_of_id) == ("pending", None)
    assert (earlier.status, earlier.duplicate_of_id) == ("duplicate", current.id)


@pytest.mark.parametrize("source_changed", [False, True])
def test_reject_reads_repeat_sources_before_environment_lock(
    client, environment, dataset, columns, source_changed
):
    same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
    a, b = [_row(dataset, index, same) for index in range(2)]
    first = _create_rows(client, environment, dataset, [a], columns).json()
    repeat = _create_rows(client, environment, dataset, [b], columns).json()
    a.delete()
    fresh = _create_rows(client, environment, dataset, [b], columns).json()
    [original_a] = _stored(first)
    EvidenceImportCase.objects.filter(id=original_a.id).update(
        status=EvidenceImportCase.Status.DRAFTED
    )
    if source_changed:
        Cell.objects.filter(row=b, column=columns["expected"]).update(value="Refuse.")

    first_import = EvidenceImport.no_workspace_objects.get(pk=first["id"])
    with (
        CaptureQueriesContext(connection) as seen,
        _watch_current_evidence(seen) as locked_at_read,
    ):
        reject_cases(first_import, [str(original_a.id)], reason="out of scope")

    assert locked_at_read == [False]
    original_a.refresh_from_db()
    assert original_a.status == EvidenceImportCase.Status.REJECTED
    [promoted] = _stored(repeat)
    [current] = _stored(fresh)
    if source_changed:
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
    else:
        assert (promoted.status, promoted.duplicate_of_id) == ("duplicate", current.id)


@pytest.mark.parametrize("source_changed", [False, True])
def test_run_import_epoch_reads_repeat_sources_before_environment_lock(
    client,
    environment,
    dataset,
    columns,
    user,
    boundaries,
    django_capture_on_commit_callbacks,
    source_changed,
):
    same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
    kept_row = _row(
        dataset,
        0,
        {
            columns["chat"]: "User: Check my balance.\nAgent: Your balance is $10.",
            columns["expected"]: "Report the account balance.",
        },
    )
    a = _row(dataset, 1, same)
    b = _row(dataset, 2, same)
    first = _create_rows(client, environment, dataset, [kept_row, a], columns).json()
    repeat = _create_rows(client, environment, dataset, [b], columns).json()
    a.delete()
    fresh = _create_rows(client, environment, dataset, [b], columns).json()
    kept_case, dropped_case = _stored(first)
    kept_case = _drafted(environment, kept_case)
    if source_changed:
        Cell.objects.filter(row=b, column=columns["expected"]).update(value="Refuse.")

    first_import = EvidenceImport.no_workspace_objects.get(pk=first["id"])
    with (
        CaptureQueriesContext(connection) as seen,
        _watch_current_evidence(seen) as locked_at_read,
        django_capture_on_commit_callbacks(execute=True),
    ):
        job = jobs.run_import_epoch(
            first_import, case_ids=[str(kept_case.id)], launch=LAUNCH, user=user
        )

    assert locked_at_read == [False]
    assert job.evidence_import_id == first_import.id
    assert (
        EvidenceImportCase.objects.get(id=kept_case.id).status
        == EvidenceImportCase.Status.ADDED
    )
    assert (
        EvidenceImportCase.objects.get(id=dropped_case.id).status
        == EvidenceImportCase.Status.DISCARDED
    )
    [promoted] = _stored(repeat)
    [current] = _stored(fresh)
    if source_changed:
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
    else:
        assert (promoted.status, promoted.duplicate_of_id) == ("duplicate", current.id)


@pytest.mark.parametrize("source_changed", [False, True])
def test_discard_open_cases_reads_observe_repeat_before_environment_lock(
    environment, project, user, source_changed
):
    first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
    ev_a = _evidence(source_id=first_id)
    ev_b = _evidence(source_id=second_id)
    changed_b = _exchanges(second_id, "Updated Observe conversation")

    with _observe({first_id: ev_a}):
        first, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[first_id],
            user=user,
        )
    with _observe({first_id: ev_a, second_id: ev_b}):
        repeat, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[second_id],
            user=user,
        )
    # First session disappears from Observe, so the next import of second_id is fresh.
    with _observe({second_id: ev_b}):
        fresh, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[second_id],
            user=user,
        )

    live_b = changed_b if source_changed else ev_b
    with (
        _observe({second_id: live_b}),
        CaptureQueriesContext(connection) as seen,
        _watch_current_evidence(seen) as locked_at_read,
    ):
        discard_open_cases(first)

    assert locked_at_read == [False]
    promoted = repeat.cases.get()
    current = fresh.cases.get()
    if source_changed:
        assert (promoted.status, promoted.duplicate_of_id) == ("pending", None)
    else:
        assert (promoted.status, promoted.duplicate_of_id) == ("duplicate", current.id)


def test_fallback_lookup_logs_warning_without_prereads(
    client, environment, dataset, columns
):
    same = {columns["chat"]: CHAT, columns["expected"]: EXPECTED}
    row = _row(dataset, 0, same)
    first = _create_rows(client, environment, dataset, [row], columns).json()
    [original] = _stored(first)
    first_import = EvidenceImport.no_workspace_objects.get(pk=first["id"])

    with patch.object(evidence_import_service, "logger") as mock_logger:
        evidence_import_service._held(
            first_import,
            [original],
            evidence_import_service._REPEATED_STATUSES,
            reads=None,
        )

    mock_logger.warning.assert_any_call(
        "evidence_held_read_without_preread",
        environment_id=str(environment.id),
        import_id=str(first_import.id),
        originals=1,
    )


def test_import_view_reads_session_ties_before_environment_lock(
    user, workspace, environment, project
):
    _key_holds_back(environment, [HELD])
    session_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    session_ev = {
        session_id: _exchanges(
            session_id, "Where is my blue parcel", "Is my blue parcel insured"
        )
    }
    with _observe(session_ev):
        held_import, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[session_id],
            user=user,
            evidence=session_ev,
        )
    _added_as_held(held_import.cases.get())

    trace_ev = {trace_id: _exchanges(trace_id, "Where is my blue parcel")}
    locked_at_read: list[bool] = []

    with CaptureQueriesContext(connection) as seen:

        def traced_sessions(project_id, trace_ids, session_ids):
            locked_at_read.append(_env_locked(seen))
            return {(trace_id, session_id)}

        with (
            _observe(trace_ev),
            patch(
                "simulate.selectors.evidence_import.traces_in_sessions",
                side_effect=traced_sessions,
            ),
        ):
            body = _tool(
                user,
                workspace,
                "create_evidence_import",
                _grant(),
                id=str(environment.id),
                project_id=str(project.id),
                source_kind="trace",
                ids=[trace_id],
            )

    assert locked_at_read == [False]
    assert body["cases"] == []
    created_case = EvidenceImportCase.no_workspace_objects.get(
        evidence_import_id=body["id"]
    )
    assert created_case.status == EvidenceImportCase.Status.PENDING
    assert created_case.duplicate_of_id is None
    environment.refresh_from_db()
    assert scenario_key_for(created_case) not in held_back(environment).seen_keys


def test_import_view_returns_503_without_storing_or_locking_when_observe_unavailable(
    user, workspace, environment, project
):
    _key_holds_back(environment, [HELD])
    session_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    session_ev = {
        session_id: _exchanges(
            session_id, "Where is my blue parcel", "Is my blue parcel insured"
        )
    }
    with _observe(session_ev):
        held_import, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[session_id],
            user=user,
            evidence=session_ev,
        )
    _added_as_held(held_import.cases.get())
    imports = EvidenceImport.no_workspace_objects.filter(environment=environment)
    count_before = imports.count()
    environment.refresh_from_db()
    before_held = held_back(environment)

    trace_ev = {trace_id: _exchanges(trace_id, "Where is my blue parcel")}
    with (
        CaptureQueriesContext(connection) as seen,
        _observe(trace_ev),
        patch(
            "simulate.selectors.evidence_import.traces_in_sessions",
            side_effect=RuntimeError("unreachable"),
        ),
        pytest.raises(APIExecutionError) as refused,
    ):
        _tool(
            user,
            workspace,
            "create_evidence_import",
            _grant(),
            id=str(environment.id),
            project_id=str(project.id),
            source_kind="trace",
            ids=[trace_id],
        )

    assert refused.value.status_code == 503
    assert "evidence_sources_unreadable" in json.dumps(refused.value.data)
    assert imports.count() == count_before
    assert not _env_locked(seen)
    environment.refresh_from_db()
    assert held_back(environment) == before_held


def test_session_traces_rechecks_when_session_added_after_preload(
    user, environment, project
):
    session_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    traces = SessionTraces(environment.id)
    with patch(
        "simulate.selectors.evidence_import.traces_in_sessions",
        return_value={(trace_id, session_id)},
    ) as lookup:
        # Before any session exists, preload asks nothing of Observe.
        traces.preload(project_id=project.id, traces=[trace_id])
        lookup.assert_not_called()

        session_ev = {
            session_id: _exchanges(
                session_id, "Where is my blue parcel", "Is my blue parcel insured"
            )
        }
        trace_ev = {trace_id: _exchanges(trace_id, "Where is my blue parcel")}
        with _observe(session_ev):
            create_evidence_import(
                environment=environment,
                project=project,
                source_kind=EvidenceImport.SourceKind.SESSION,
                source_ids=[session_id],
                user=user,
                evidence=session_ev,
            )
        with _observe(trace_ev):
            create_evidence_import(
                environment=environment,
                project=project,
                source_kind=EvidenceImport.SourceKind.TRACE,
                source_ids=[trace_id],
                user=user,
                evidence=trace_ev,
            )

        assert traces._of(project.id) == {(trace_id, session_id)}
        lookup.assert_called_once_with(
            str(project.id), [trace_id], {session_id: session_id}
        )


def test_concurrent_new_source_refuses_create_before_writes(user, environment, project):
    from simulate.services.hosted_harness import HostedHarnessError

    current, other = str(uuid.uuid4()), str(uuid.uuid4())
    traces = SessionTraces(environment.id)
    traces.preload(project_id=project.id, sessions=[current])
    create_evidence_import(
        environment=environment,
        project=project,
        source_kind="session",
        source_ids=[other],
        user=user,
        evidence={other: _exchanges(other, "Concurrent")},
    )
    with (
        patch("tracer.services.clickhouse.v2.get_reader") as reader,
        CaptureQueriesContext(connection) as queries,
        pytest.raises(HostedHarnessError) as refused,
    ):
        create_evidence_import(
            environment=environment,
            project=project,
            source_kind="session",
            source_ids=[current],
            user=user,
            evidence={current: _exchanges(current, "New")},
            traces=traces,
        )
    assert refused.value.status_code == 503
    assert _env_locked(queries)
    reader.assert_not_called()
    assert not [
        q for q in queries if q["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
    ]
