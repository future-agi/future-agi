"""Eval results for a report run's sessions: one bounded read per eval, over
the run's own sessions inside the window it read, answered per session, per
day and over all. Behind the Topics explore switch and the Insights licence.

ClickHouse is stubbed at the one function that runs a statement; the
statements themselves are the builder's own.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.views import APIView

# Break the import cycle (see test_eval_logger_schema.py for the canonical
# comment).
import model_hub.tasks  # noqa: F401
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import run_session_evals
from tracer.tests.eval_task_factories import make_config, make_template
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.tests.test_insights_bridge_slice import WINDOW, make_run
from tracer.views import insights as insight_views
from tracer.views import insights_bridge

RUNS = "/tracer/insights/runs/"
START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 10, 8, tzinfo=UTC)
SESSIONS = [str(uuid.UUID(int=1)), str(uuid.UUID(int=2))]


@pytest.fixture(autouse=True)
def explore_on(settings):
    """Topics explore on, as a self-hosted install turns it on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_EXPLORE = True
    return settings


@pytest.fixture
def reads(monkeypatch):
    """Each statement run, answered with ``reads.rows[config_id]``."""
    asked = SimpleNamespace(statements=[], rows={})

    def read(sql, params, *, cap_ms):
        asked.statements.append((sql, params))
        return asked.rows.get(params["config_id"], [])

    monkeypatch.setattr(insights_bridge, "_read", read)
    return asked


def _eval(project, kind="pass_fail", name=None):
    template = make_template(
        organization=project.organization,
        workspace=project.workspace,
        output_type_normalized=kind,
        name=name,
    )
    return make_config(project=project, template=template, name=name or kind)


def evals_url(run):
    return f"{RUNS}{run.id}/evals/"


def _point(session_id, day, value, units):
    return {"session_id": session_id, "day": day, "value": value, "units": units}


def _day(n):
    return datetime(2026, 10, n)


def _client_without_workspace(monkeypatch, user, organization):
    """A client whose requests resolve the organization but no workspace."""
    initial = APIView.initial

    def initial_without_workspace(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", initial_without_workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    return client


# ─── The statement ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "table, live, version",
    [
        ("tracer_eval_logger", "_peerdb_is_deleted = 0", "_peerdb_version"),
        ("tracer_eval_logger_v2", "is_deleted = 0", "_version"),
    ],
)
def test_the_eval_table_comes_from_the_configured_source(table, live, version):
    with override_settings(CH25_EVAL_LOGGER_TABLE=table):
        sql, _ = run_session_evals.run_session_evals_query(
            uuid.uuid4(), uuid.uuid4(), PASS_FAIL, SESSIONS, START, END
        )
    assert f"FROM {table}\n" in sql
    assert live in sql
    assert f"ORDER BY {version} DESC" in sql
    assert "LIMIT 1 BY id" in sql


def test_each_read_is_bounded_by_the_config_the_window_and_the_sessions():
    project_id, config_id = uuid.uuid4(), uuid.uuid4()
    sql, params = run_session_evals.run_session_evals_query(
        project_id, config_id, PASS_FAIL, SESSIONS, START, END
    )
    # The eval rows: one config, from the window's start to the late-eval
    # bound on created_at.
    assert "PREWHERE custom_eval_config_id = toUUID(%(config_id)s)" in sql
    assert "AND created_at >= %(start)s AND created_at < %(evals_end)s" in sql
    # Session rows match the run's sessions directly.
    session_ids = "(SELECT arrayJoin(CAST(%(session_ids)s, 'Array(UUID)')))"
    assert "(target_type = 'session'\n" in sql
    assert f"AND trace_session_id IN {session_ids})" in sql
    # Trace and span rows reach their session through the project's spans,
    # bounded by project, the same window and the same sessions.
    assert "FROM spans" in sql
    assert "PREWHERE project_id = %(project_id)s" in sql
    assert "AND start_time >= %(start)s AND start_time < %(end)s" in sql
    assert f"WHERE trace_session_id IN {session_ids}" in sql
    # A deleted span links no trace: its newest version decides.
    assert "HAVING argMax(is_deleted, _version) = 0" in sql
    assert "toString(trace_id) IN (SELECT trace_id FROM run_traces)" in sql
    assert (
        "LEFT JOIN run_traces ON toString(latest.trace_id) = run_traces.trace_id" in sql
    )
    # Per session, per day and over all, with caps on what one read may do.
    assert "GROUP BY GROUPING SETS ((session_id), (day), ())" in sql
    assert "group_by_use_nulls = 1" in sql
    assert "max_bytes_to_read = %(read_bytes)s" in sql
    assert "max_result_rows = %(result_rows)s" in sql
    assert params == {
        "project_id": str(project_id),
        "config_id": str(config_id),
        "session_ids": SESSIONS,
        "start": datetime(2026, 10, 1),
        "end": datetime(2026, 10, 8),
        "evals_end": datetime(2026, 11, 7),
        "read_bytes": run_session_evals.MAX_READ_BYTES,
        "result_rows": run_session_evals.MAX_RESULT_ROWS,
    }


def test_an_eval_written_after_the_window_of_a_session_in_it_is_read():
    """A session of the window answered after the window ends still counts;
    the sessions and spans stay those of the window."""
    sql, params = run_session_evals.run_session_evals_query(
        uuid.uuid4(), uuid.uuid4(), PASS_FAIL, SESSIONS, START, END
    )
    eval_rows = sql.split("PREWHERE custom_eval_config_id", 1)[1]
    created_at = eval_rows.split("WHERE (target_type", 1)[0]
    # The eval rows' upper bound is the late-eval bound, not the window's end.
    assert "created_at < %(evals_end)s" in created_at
    assert "%(end)s" not in created_at
    # The window's end bounds the spans only.
    assert sql.count("%(end)s") == 1
    assert "AND start_time >= %(start)s AND start_time < %(end)s" in sql
    # An eval written a day after the window ends is inside the read...
    late = datetime(2026, 10, 9)
    assert late >= params["end"]
    assert params["start"] <= late < params["evals_end"]
    # ...up to EVAL_LATE_DAYS past the end.
    assert run_session_evals.EVAL_LATE_DAYS == 30
    assert params["evals_end"] == datetime(2026, 11, 7)


def test_the_value_expressions_are_the_dashboard_eval_graphs():
    """Copied from the change explanations' series builder, word for word."""
    assert run_session_evals.EVAL_VALUES == {
        PASS_FAIL: "avgIf(if(output_bool = 1, 100.0, 0.0),"
        " output_bool IS NOT NULL AND row_completed)",
        SCORE: "avg(output_float) * 100",
    }
    for output, expression in run_session_evals.EVAL_VALUES.items():
        sql, _ = run_session_evals.run_session_evals_query(
            uuid.uuid4(), uuid.uuid4(), output, SESSIONS, START, END
        )
        assert f"ifNotFinite({expression}, NULL) AS value, count() AS units" in sql
    with pytest.raises(ValueError):
        run_session_evals.run_session_evals_query(
            uuid.uuid4(), uuid.uuid4(), "CHOICES", SESSIONS, START, END
        )


# ─── Results ─────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_pass_fail_and_score_results_per_session_and_per_day(
    auth_client, observe_project, reads
):
    run, kept = make_run(observe_project, n=3)
    passed = _eval(observe_project, "pass_fail", name="Resolved")
    scored = _eval(observe_project, "percentage", name="Helpfulness")
    stranger = str(uuid.uuid4())
    reads.rows = {
        str(passed.id): [
            _point(kept[0], None, 100.0, 2),
            _point(kept[2], None, 0.0, 1),
            # A session outside the run is never answered.
            _point(stranger, None, 50.0, 4),
            _point(None, _day(3), 0.0, 1),
            _point(None, _day(2), 100.0, 2),
            _point(None, None, 66.66, 3),
        ],
        str(scored.id): [
            _point(kept[1], None, 72.5, 1),
            _point(None, _day(4), 72.5, 1),
            _point(None, None, None, 0),
        ],
    }
    response = auth_client.post(
        evals_url(run),
        {"config_ids": [str(passed.id), str(scored.id)]},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["total"] == len(kept)
    first, second = result["evals"]
    assert first == {
        "config_id": str(passed.id),
        "name": "Resolved",
        "output": PASS_FAIL,
        "value": 66.66,
        "units": 3,
        "sessions": [
            {"unit_id": kept[0], "value": 100.0, "units": 2},
            {"unit_id": kept[2], "value": 0.0, "units": 1},
        ],
        "days": [
            {"day": "2026-10-02", "value": 100.0, "units": 2},
            {"day": "2026-10-03", "value": 0.0, "units": 1},
        ],
    }
    assert second["output"] == SCORE
    assert second["sessions"] == [{"unit_id": kept[1], "value": 72.5, "units": 1}]
    assert second["value"] is None
    # One statement per eval, each with that eval's value expression.
    assert [params["config_id"] for _, params in reads.statements] == [
        str(passed.id),
        str(scored.id),
    ]
    assert run_session_evals.EVAL_VALUES[PASS_FAIL] in reads.statements[0][0]
    assert run_session_evals.EVAL_VALUES[SCORE] in reads.statements[1][0]


@pytest.mark.django_db
def test_only_the_runs_kept_sessions_inside_its_window_are_read(
    auth_client, observe_project, reads
):
    run, kept = make_run(observe_project)
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    [(_, params)] = reads.statements
    # Never the units the lens left out or that failed.
    assert sorted(params["session_ids"]) == sorted(kept)
    assert params["project_id"] == str(observe_project.id)
    # The run's week.
    assert params["start"] == datetime.fromisoformat(WINDOW[0]).replace(tzinfo=None)
    assert params["end"] == datetime.fromisoformat(WINDOW[1]).replace(tzinfo=None)


@pytest.mark.django_db
def test_a_run_of_rows_handed_over_reads_the_days_its_units_fall_on(
    auth_client, observe_project, reads
):
    run, _ = make_run(observe_project, scope={"preset": "fixed"})
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    [(_, params)] = reads.statements
    # make_run's units fall on Oct 2 to Oct 7, at noon.
    assert params["start"] == datetime(2026, 10, 2)
    assert params["end"] == datetime(2026, 10, 8)


# ─── Refusals ────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_another_projects_eval_is_refused(auth_client, observe_project, reads):
    run, _ = make_run(observe_project)
    other = Project.objects.create(
        name="Elsewhere",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    theirs = _eval(other)
    ours = _eval(observe_project, name="Ours")
    for config_ids in ([str(theirs.id)], [str(ours.id), str(theirs.id)]):
        response = auth_client.post(
            evals_url(run), {"config_ids": config_ids}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == insights_bridge.UNKNOWN_EVAL
    missing = auth_client.post(
        evals_url(run), {"config_ids": [str(uuid.uuid4())]}, format="json"
    )
    assert missing.status_code == status.HTTP_400_BAD_REQUEST
    assert reads.statements == []


@pytest.mark.django_db
def test_an_eval_that_returns_choices_is_refused(auth_client, observe_project, reads):
    run, _ = make_run(observe_project)
    choices = _eval(observe_project, "deterministic")
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(choices.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["message"] == insights_bridge.CHOICE_EVAL
    assert reads.statements == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [{}, {"config_ids": []}, {"config_ids": ["not-a-uuid"]}],
    ids=["missing", "empty", "not_a_uuid"],
)
def test_a_bad_request_is_refused(auth_client, observe_project, reads, body):
    run, _ = make_run(observe_project)
    response = auth_client.post(evals_url(run), body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert reads.statements == []


@pytest.mark.django_db
def test_at_most_five_evals_are_compared(auth_client, observe_project, reads):
    run, _ = make_run(observe_project)
    configs = [_eval(observe_project, name=f"Eval {i}") for i in range(6)]
    response = auth_client.post(
        evals_url(run),
        {"config_ids": [str(c.id) for c in configs]},
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert reads.statements == []


@pytest.mark.django_db
@pytest.mark.parametrize("unit", ["users", "traces"])
def test_only_a_report_on_sessions_is_read(auth_client, observe_project, reads, unit):
    run, _ = make_run(observe_project, unit=unit)
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["message"] == insights_bridge.EVALS_ONLY_SESSIONS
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
    config = _eval(observe_project)
    body = {"config_ids": [str(config.id)]}
    assert (
        auth_client.post(evals_url(theirs), body, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    missing = f"{RUNS}{uuid.uuid4()}/evals/"
    assert (
        auth_client.post(missing, body, format="json").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert reads.statements == []


@pytest.mark.django_db
def test_without_a_workspace_only_an_admin_or_owner_reads(
    monkeypatch, organization, user, observe_project, reads
):
    """A request that resolved no workspace would read organization-wide."""
    run, _ = make_run(observe_project)
    config = _eval(observe_project)
    body = {"config_ids": [str(config.id)]}
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    refused = _client_without_workspace(monkeypatch, member, organization).post(
        evals_url(run), body, format="json"
    )
    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert reads.statements == []
    # The fixture user owns the organization.
    owner = WorkspaceAwareAPIClient()
    owner.force_authenticate(user=user)
    allowed = owner.post(evals_url(run), body, format="json")
    assert allowed.status_code == status.HTTP_200_OK, allowed.json()


@pytest.mark.django_db
def test_with_topics_explore_off_the_route_is_not_found(
    auth_client, observe_project, reads, explore_on
):
    explore_on.TOPICS_EXPLORE = False
    run, _ = make_run(observe_project)
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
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
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"
    assert reads.statements == []


# ─── Limits and failures ─────────────────────────────────────────────────────
@pytest.mark.django_db
def test_past_the_hourly_bound_nothing_is_read(
    auth_client, observe_project, reads, monkeypatch
):
    monkeypatch.setattr(insight_views, "_spend", lambda *a: False)
    run, _ = make_run(observe_project)
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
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
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "evals_too_slow"


@pytest.mark.django_db
def test_a_failed_read_says_so_without_its_detail(
    auth_client, observe_project, monkeypatch
):
    def read(sql, params, *, cap_ms):
        raise RuntimeError("Code: 60. Table internal_db.secret_table does not exist")

    monkeypatch.setattr(insights_bridge, "_read", read)
    run, _ = make_run(observe_project)
    config = _eval(observe_project)
    response = auth_client.post(
        evals_url(run), {"config_ids": [str(config.id)]}, format="json"
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["message"] == insights_bridge.EVALS_UNAVAILABLE
    assert "secret_table" not in response.content.decode()
