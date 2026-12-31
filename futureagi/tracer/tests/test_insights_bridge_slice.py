"""Narrowing a report run's sessions by Observe filters: only the run's own
sessions are bound into the read, inside the window the run read, and the
answer is always a subset of them. Behind the Topics explore switch and the
Insights licence.

The sessions are stored on the test's TrajectDB and read by the Sessions
list's own statements."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.selectors.eval_tasks.eligible_rows import EligibleRow
from tracer.services import instant_eval_rows as rows_service
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.tests._tdb_seed import seed_spans
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.tests.test_instant_eval_insights_roles import viewer as viewer
from tracer.views import insights as insight_views
from tracer.views import insights_bridge

RUNS = "/tracer/insights/runs/"
WINDOW = ["2026-10-01T00:00:00+00:00", "2026-10-08T00:00:00+00:00"]
REJECTED = {
    "column_id": "final_status",
    "filter_config": {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "Rechazado",
    },
}
LAST_YEAR = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2025-01-01T00:00:00+00:00", "2025-02-01T00:00:00+00:00"],
    },
}
LAST_YEAR_STAMPED = {
    "column_id": "start_time",
    "filter_config": {**LAST_YEAR["filter_config"], "filter_type": "Timestamp"},
}


@pytest.fixture(autouse=True)
def explore_on(settings):
    """Topics explore on, as a self-hosted install turns it on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_EXPLORE = True
    return settings


@pytest.fixture
def reads(monkeypatch):
    """Each read of the sessions that match, as ``(ids asked about, filters)``,
    answered by TrajectDB. ``reads.extra`` are rows every read also answers,
    and ``reads.error`` is raised instead."""
    asked = SimpleNamespace(statements=[], extra=[], error=None)
    view_rows = rows_service.view_rows

    def recorded(project_id, row_type, filters):
        view = view_rows(project_id, row_type, filters)
        among = view.among

        def read(ids, *, deadline):
            asked.statements.append(([str(one) for one in ids], filters))
            if asked.error is not None:
                raise asked.error
            return [*among(ids, deadline=deadline), *asked.extra]

        view.among = read
        return view

    monkeypatch.setattr(rows_service, "view_rows", recorded)
    return asked


def store_session(project, session_id, *, status_text="Rechazado", day=3, month=10):
    """One span of the session, with the attribute the filter reads."""
    at = datetime(2026, month, day, 12, tzinfo=UTC)
    seed_spans(
        [
            {
                "id": uuid.uuid4().hex[:16],
                "project_id": str(project.id),
                "trace_id": str(uuid.uuid4()),
                "trace_session_id": session_id,
                "name": "turn",
                "observation_type": "chain",
                "start_time": at,
                "end_time": at,
                "span_attributes": {"final_status": status_text},
            }
        ]
    )


def make_run(project, n=8, *, unit="sessions", scope=None, organization=None):
    """A completed run of ``n`` kept sessions, plus one the lens left out and
    one that failed; returns the run and its kept ids in the run's order."""
    organization = organization or project.organization
    config = InsightConfig.objects.create(
        project=project,
        organization=organization,
        workspace=project.workspace,
        name="Where is the agent failing?",
        unit=unit,
        lens="failures",
        question="Where is the agent failing?",
    )
    run = getattr(InsightRun, "no_workspace_objects", InsightRun.objects).create(
        config=config,
        project=project,
        organization=organization,
        workspace=project.workspace,
        unit=unit,
        status="completed",
        scope={"window": WINDOW, "preset": "7D"} if scope is None else scope,
    )
    ids = [str(uuid.uuid4()) for _ in range(n + 2)]
    InsightUnit.objects.bulk_create(
        [
            InsightUnit(
                run=run,
                unit_id=unit_id,
                status="failed" if i == n + 1 else "done",
                included=i != n,
                time=datetime(2026, 10, 7 - i % 6, 12, tzinfo=UTC),
            )
            for i, unit_id in enumerate(ids)
        ]
    )
    kept = list(
        InsightUnit.objects.filter(run=run, status="done", included=True)
        .order_by("time", "id")
        .values_list("unit_id", flat=True)
    )
    return run, kept


def slice_url(run):
    return f"{RUNS}{run.id}/slice/"


def _bound(reads) -> list[str]:
    return [sid for ids, _ in reads.statements for sid in ids]


# ─── No filters ──────────────────────────────────────────────────────────────
@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"filters": []},
        {"filters": [LAST_YEAR]},
        {"filters": [LAST_YEAR_STAMPED]},
    ],
    ids=["no_body", "empty", "date_only", "timestamp_only"],
)
def test_no_filters_give_every_session_the_run_kept(
    auth_client, observe_project, reads, body
):
    run, kept = make_run(observe_project)
    response = auth_client.post(slice_url(run), body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"] == {
        "unit_ids": kept,
        "matched": len(kept),
        "total": len(kept),
    }
    # Nothing to narrow by reads nothing.
    assert reads.statements == []


@pytest.mark.django_db
def test_a_run_without_a_window_is_narrowed_only_by_no_filters(
    auth_client, observe_project, reads
):
    """Rows handed over by id carry no window to read their sessions in."""
    run, kept = make_run(observe_project, scope={"preset": "fixed"})
    everything = auth_client.post(slice_url(run), {}, format="json")
    assert everything.json()["result"]["unit_ids"] == kept

    refused = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["message"] == insights_bridge.NO_WINDOW
    assert reads.statements == []


# ─── Matching ────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_matches_are_a_subset_of_the_runs_sessions_in_its_order(
    auth_client, observe_project, reads
):
    run, kept = make_run(observe_project)
    for session_id in kept:
        matching = session_id in (kept[5], kept[1])
        store_session(
            observe_project,
            session_id,
            status_text="Rechazado" if matching else "Aceptado",
        )
    # A session outside the run, answered anyway, is never one of its units.
    stranger = str(uuid.uuid4())
    store_session(observe_project, stranger)
    reads.extra = [EligibleRow(stranger, datetime(2026, 10, 3, tzinfo=UTC))]

    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"] == {
        "unit_ids": [kept[1], kept[5]],
        "matched": 2,
        "total": len(kept),
    }
    assert stranger not in response.json()["result"]["unit_ids"]
    # Only the run's kept sessions are asked about: never the left-out or
    # failed units, never any other session.
    assert sorted(_bound(reads)) == sorted(kept)
    # The filter itself reaches every read.
    for _, filters in reads.statements:
        assert "rechazado" in repr(filters).lower()


@pytest.mark.django_db
def test_the_window_comes_from_the_run_scope(auth_client, observe_project, reads):
    run, kept = make_run(observe_project)
    store_session(observe_project, kept[0])
    # Matches outside the run's week: after it, and in the range asked for.
    store_session(observe_project, kept[1], day=20)
    store_session(observe_project, kept[2], day=15, month=1)

    response = auth_client.post(
        slice_url(run), {"filters": [LAST_YEAR, REJECTED]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["unit_ids"] == [kept[0]]
    _, filters = reads.statements[0]
    # The run's week, not the date range the request carried.
    assert "2026-10-01" in repr(filters) and "2026-10-08" in repr(filters)
    assert "2025-01-01" not in repr(filters)


@pytest.mark.django_db
def test_a_session_read_under_a_merged_id_still_matches(
    auth_client, observe_project, reads
):
    """A match is answered under the session's surviving id."""
    run, kept = make_run(observe_project)
    newer = str(uuid.uuid4())
    get_trajectdb_client().insert_rows(
        "trace_session_id_remap",
        [
            {
                "old_id": kept[2],
                "new_id": newer,
                "project_id": str(observe_project.id),
                "version": 1,
            }
        ],
    )
    # Only the id the run did not read has a span that matches.
    store_session(observe_project, newer)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["unit_ids"] == [kept[2]]


# ─── Refusals ────────────────────────────────────────────────────────────────
@pytest.mark.django_db
@pytest.mark.parametrize(
    "item",
    [
        {**REJECTED, "colour": "red"},
        {
            **REJECTED,
            "filter_config": {**REJECTED["filter_config"], "shade": "dark"},
        },
        "final_status",
        {"column_id": "created_at", "filter_config": "between"},
    ],
    ids=["unknown_item_key", "unknown_config_key", "not_an_object", "bad_config"],
)
def test_an_unknown_field_is_refused(auth_client, observe_project, reads, item):
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [item]}, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert reads.statements == []


@pytest.mark.django_db
@pytest.mark.parametrize("unit", ["users", "traces"])
def test_only_a_report_on_sessions_is_narrowed(
    auth_client, observe_project, reads, unit
):
    run, kept = make_run(observe_project, unit=unit)
    everything = auth_client.post(slice_url(run), {}, format="json")
    assert everything.json()["result"]["unit_ids"] == kept

    refused = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["message"] == insights_bridge.ONLY_SESSIONS
    assert reads.statements == []


@pytest.mark.django_db
def test_a_users_field_the_users_view_cant_filter_is_refused_as_it_says(
    auth_client, observe_project, reads
):
    run, _ = make_run(observe_project, unit="users")
    trace_id = {
        "column_id": "trace_id",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "x",
        },
    }
    refused = auth_client.post(slice_url(run), {"filters": [trace_id]}, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["message"] == 'The Users view can\'t filter on "trace_id".'
    assert reads.statements == []


@pytest.mark.django_db
def test_users_slice_refuses_session_id_by_name_while_sessions_rejects_non_uuid(
    auth_client, observe_project, reads
):
    non_uuid_session = {
        "column_id": "session_id",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "Session 1",
        },
    }
    users_run, _ = make_run(observe_project, unit="users")
    users_refused = auth_client.post(
        slice_url(users_run), {"filters": [non_uuid_session]}, format="json"
    )
    assert users_refused.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        users_refused.json()["message"]
        == 'The Users view can\'t filter on "session_id".'
    )

    sessions_run, _ = make_run(observe_project, unit="sessions")
    sessions_refused = auth_client.post(
        slice_url(sessions_run), {"filters": [non_uuid_session]}, format="json"
    )
    assert sessions_refused.status_code == status.HTTP_400_BAD_REQUEST
    assert (
        sessions_refused.json()["message"]
        == "Session ID filter values must be valid UUIDs."
    )
    assert reads.statements == []


@pytest.mark.django_db
def test_a_run_with_no_kept_sessions_still_refuses_bad_filters(
    auth_client, observe_project, reads
):
    run, kept = make_run(observe_project, n=0)
    assert kept == []
    bad = {**REJECTED, "colour": "red"}
    response = auth_client.post(slice_url(run), {"filters": [bad]}, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert reads.statements == []


@pytest.mark.django_db
def test_another_organizations_run_is_not_found(auth_client, observe_project, reads):
    other = Organization.objects.create(name="Other org")
    project = getattr(Project, "no_workspace_objects", Project.objects).create(
        name="Elsewhere",
        organization=other,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    theirs, _ = make_run(project, organization=other)
    body = {"filters": [REJECTED]}
    assert (
        auth_client.post(slice_url(theirs), body, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    missing = f"{RUNS}{uuid.uuid4()}/slice/"
    assert (
        auth_client.post(missing, body, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert reads.statements == []


@pytest.mark.django_db
def test_with_topics_explore_off_the_route_is_not_found(
    auth_client, observe_project, reads, explore_on
):
    explore_on.TOPICS_EXPLORE = False
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert reads.statements == []


@pytest.mark.django_db
def test_without_the_insights_licence_it_answers_402(
    auth_client, observe_project, reads, monkeypatch
):
    from tfc.capabilities import service as capability_service
    from tfc.capabilities.service import CapabilityDecision

    monkeypatch.setattr(
        capability_service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id != "insights", feature_id=feature_id
        ),
    )
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"
    assert reads.statements == []


@pytest.mark.django_db
def test_a_viewer_narrows_a_run(viewer, observe_project, reads):
    """Narrowing writes nothing, so a Workspace Viewer may."""
    run, kept = make_run(observe_project)
    response = viewer.post(slice_url(run), {}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["unit_ids"] == kept


# ─── Limits ──────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_past_the_hourly_bound_nothing_is_read(
    auth_client, observe_project, reads, monkeypatch
):
    monkeypatch.setattr(insight_views, "_spend", lambda *a: False)
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert response.json()["code"] == "rate_limited"
    assert reads.statements == []


@pytest.mark.django_db
def test_a_statement_stopped_at_its_cap_answers_too_slow(
    auth_client, observe_project, reads
):
    from tracer.services.read_deadlines import ReadDeadlineExceeded

    reads.error = ReadDeadlineExceeded("server cap")
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "slice_too_slow"
    assert response.json()["message"] == insights_bridge.TOO_SLOW


@pytest.mark.django_db
def test_my_annotations_filters_are_bound_to_the_caller(
    auth_client, observe_project, reads, monkeypatch
):
    from tracer.services import filter_principal_context

    bound = []

    def bind(request, filters):
        bound.append((request, list(filters)))
        return filters

    monkeypatch.setattr(
        filter_principal_context, "bind_request_my_annotations_principal", bind
    )
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert len(bound) == 1
    request, filters = bound[0]
    assert request.user.is_authenticated
    assert any(item["column_id"] == "final_status" for item in filters)
