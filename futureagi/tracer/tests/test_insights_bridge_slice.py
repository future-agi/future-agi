"""Narrowing a report run's sessions by Observe filters: only the run's own
sessions are bound into the read, inside the window the run read, and the
answer is always a subset of them. Behind the Topics explore switch and the
Insights licence.

ClickHouse is stubbed at the one function that runs a statement; the
statements themselves are the Sessions list builder's own."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.services import instant_eval_rows as rows_service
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
    """Each statement run, answered as though the sessions in
    ``reads.matching`` match; ``reads.answers`` names the id a bound session
    is answered under, when it differs, and ``reads.extra`` are ids every
    statement also answers. No id has been merged into another."""
    asked = SimpleNamespace(statements=[], matching=set(), answers={}, extra=[])

    def read(sql, params, *, cap_ms):
        asked.statements.append((sql, params))
        bound = params.get("candidate_filter_session_ids") or ()
        rows = [
            {"session_id": asked.answers.get(sid, sid), "start_time": None}
            for sid in bound
            if sid in asked.matching
        ]
        return rows + [{"session_id": sid, "start_time": None} for sid in asked.extra]

    monkeypatch.setattr(insights_bridge, "_read", read)
    monkeypatch.setattr(
        rows_service,
        "_resolve",
        lambda row_type, ids: ({i: [i] for i in ids}, {i: i for i in ids}),
    )
    return asked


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
    ids = [str(uuid.UUID(int=i + 1)) for i in range(n + 2)]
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


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value


def _bound(reads) -> list[str]:
    return [
        sid
        for _, params in reads.statements
        for sid in params["candidate_filter_session_ids"]
    ]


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
    reads.matching = {kept[5], kept[1]}
    # A session outside the run, answered anyway, is never one of its units.
    stranger = str(uuid.uuid4())
    reads.extra = [stranger]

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
    # The filter itself reaches every statement.
    for sql, params in reads.statements:
        assert "rechazado" in (sql + repr(params)).lower()


@pytest.mark.django_db
def test_the_statement_binds_the_run_session_ids_in_batches(
    auth_client, observe_project, reads, monkeypatch
):
    run, kept = make_run(observe_project, n=250)
    reads.matching = set(kept[::7])
    built = []
    real_builder = rows_service._builder

    def builder(*args):
        made = real_builder(*args)
        built.append(made[0])
        return made

    monkeypatch.setattr(rows_service, "_builder", builder)

    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["unit_ids"] == kept[::7]

    # Several statements, each binding a bounded batch of the run's ids, no
    # more than the builder recommends.
    limit = min(
        insights_bridge.MAX_BATCH,
        built[0].recommended_filter_classify_batch_size(),
    )
    assert len(reads.statements) > 1
    assert sorted(_bound(reads)) == sorted(kept)
    for sql, params in reads.statements:
        batch = params["candidate_filter_session_ids"]
        assert 0 < len(batch) <= limit
        assert params["bounded_match_limit"] == len(batch)
        # The ids are an IN bound on the sessions read, not a filter applied
        # after reading the project.
        assert "candidate_filter_sessions AS" in sql
        assert "trace_session_id IN (" in sql
        assert "SELECT session_id FROM candidate_filter_sessions" in sql
        assert "LIMIT %(bounded_match_limit)s" in sql


@pytest.mark.django_db
def test_the_window_comes_from_the_run_scope(auth_client, observe_project, reads):
    run, kept = make_run(observe_project)
    reads.matching = {kept[0]}

    response = auth_client.post(
        slice_url(run), {"filters": [LAST_YEAR, REJECTED]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["unit_ids"] == [kept[0]]
    _, params = reads.statements[0]
    # The run's week, not the date range the request carried.
    assert _utc(params["start_date"]) == _utc(WINDOW[0])
    assert _utc(params["end_date"]) == _utc(WINDOW[1])


@pytest.mark.django_db
def test_a_session_read_under_a_merged_id_still_matches(
    auth_client, observe_project, reads, monkeypatch
):
    """A match is answered under the session's surviving id."""
    run, kept = make_run(observe_project)
    survivor = str(uuid.uuid4())
    reads.matching = {kept[2]}
    reads.answers = {kept[2]: survivor}
    resolved = []

    def resolve(row_type, ids):
        resolved.append((row_type, list(ids)))
        return {survivor: [kept[2]]}, {kept[2]: survivor}

    monkeypatch.setattr(rows_service, "_resolve", resolve)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["unit_ids"] == [kept[2]]
    assert resolved and resolved[0][0] == "sessions"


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
    auth_client, observe_project, monkeypatch
):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    def read(sql, params, *, cap_ms):
        raise ReadDeadlineExceeded("server cap")

    monkeypatch.setattr(insights_bridge, "_read", read)
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "slice_too_slow"
    assert response.json()["message"] == insights_bridge.TOO_SLOW


@pytest.mark.django_db
def test_filters_the_bounded_read_cant_take_answer_422(
    auth_client, observe_project, reads, monkeypatch
):
    degraded = SimpleNamespace(
        supports_bounded_filter_scan=lambda: False,
        bounded_filter_degraded_error_code=lambda: "unsupported_filter_shape",
    )
    monkeypatch.setattr(
        rows_service, "_builder", lambda *a: (degraded, "trace_session_id")
    )
    run, _ = make_run(observe_project)
    response = auth_client.post(slice_url(run), {"filters": [REJECTED]}, format="json")
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "population_unavailable"
    assert reads.statements == []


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
