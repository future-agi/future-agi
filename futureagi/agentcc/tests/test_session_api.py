from datetime import datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from agentcc.models.request_log import AgentccRequestLog
from agentcc.models.session import AgentccSession


@pytest.mark.integration
@pytest.mark.api
class TestAgentccSessionStats:
    def test_sessions_list_includes_total_tokens_and_avg_latency(
        self, auth_client, user
    ):
        AgentccSession.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-stats",
            name="Stats Session",
            status=AgentccSession.ACTIVE,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-stats",
            request_id="req-1",
            total_tokens=30,
            cost="0.001000",
            latency_ms=1697,
            started_at=timezone.now(),
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-stats",
            request_id="req-2",
            total_tokens=63,
            cost="0.002500",
            latency_ms=1593,
            started_at=timezone.now(),
        )

        response = auth_client.get("/agentcc/sessions/")

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        session = next(
            item for item in payload["results"] if item["session_id"] == "sess-stats"
        )
        assert session["stats"]["request_count"] == 2
        assert session["stats"]["total_tokens"] == 93
        assert session["stats"]["total_cost"] == pytest.approx(0.0035)
        assert session["stats"]["avg_latency_ms"] == pytest.approx(1645.0)

    def test_session_detail_includes_total_tokens_and_avg_latency(
        self, auth_client, user
    ):
        session = AgentccSession.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-detail-stats",
            name="Detail Stats Session",
            status=AgentccSession.ACTIVE,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-detail-stats",
            request_id="req-3",
            total_tokens=48,
            cost="0.004000",
            latency_ms=696,
            started_at=timezone.now(),
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            session_id="sess-detail-stats",
            request_id="req-4",
            total_tokens=61,
            cost="0.005500",
            latency_ms=675,
            started_at=timezone.now(),
        )

        response = auth_client.get(f"/agentcc/sessions/{session.id}/")

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()["result"]
        assert payload["stats"]["request_count"] == 2
        assert payload["stats"]["total_tokens"] == 109
        assert payload["stats"]["total_cost"] == pytest.approx(0.0095)
        assert payload["stats"]["avg_latency_ms"] == pytest.approx(685.5)

    def test_session_create_sets_workspace_and_search_filters(
        self, auth_client, workspace
    ):
        response = auth_client.post(
            "/agentcc/sessions/",
            {
                "session_id": "sess-search-workspace",
                "name": "Searchable Gateway Session",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        session = AgentccSession.no_workspace_objects.get(
            session_id="sess-search-workspace"
        )
        assert session.workspace_id == workspace.id

        by_name = auth_client.get("/agentcc/sessions/?search=Searchable")
        assert by_name.status_code == status.HTTP_200_OK
        assert any(item["id"] == str(session.id) for item in by_name.json()["results"])

        by_id = auth_client.get("/agentcc/sessions/?search=search-workspace")
        assert by_id.status_code == status.HTTP_200_OK
        assert any(item["id"] == str(session.id) for item in by_id.json()["results"])

    def test_session_stats_and_requests_use_session_workspace(
        self, auth_client, user, workspace
    ):
        other_workspace = Workspace.objects.create(
            name="Other AgentCC Workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        session = AgentccSession.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            session_id="sess-workspace-scope",
            name="Workspace Scoped Session",
            status=AgentccSession.ACTIVE,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            session_id="sess-workspace-scope",
            request_id="in-workspace",
            total_tokens=10,
            cost="0.001000",
            latency_ms=100,
            started_at=timezone.now(),
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=user.organization,
            workspace=other_workspace,
            session_id="sess-workspace-scope",
            request_id="other-workspace",
            total_tokens=999,
            cost="9.990000",
            latency_ms=999,
            started_at=timezone.now(),
        )

        detail = auth_client.get(f"/agentcc/sessions/{session.id}/")
        assert detail.status_code == status.HTTP_200_OK
        stats = detail.json()["result"]["stats"]
        assert stats["request_count"] == 1
        assert stats["total_tokens"] == 10
        assert stats["total_cost"] == pytest.approx(0.001)
        assert stats["avg_latency_ms"] == pytest.approx(100.0)

        requests = auth_client.get(f"/agentcc/sessions/{session.id}/requests/")
        assert requests.status_code == status.HTTP_200_OK
        rows = requests.json()["result"]
        assert [row["request_id"] for row in rows] == ["in-workspace"]


def _session(user, workspace, session_id, **fields):
    return AgentccSession.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id=session_id,
        name=fields.pop("name", session_id),
        **fields,
    )


def _request(user, workspace, session_id, request_id, started_at):
    return AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        session_id=session_id,
        request_id=request_id,
        started_at=started_at,
    )


def _listed(auth_client, **params):
    response = auth_client.get("/agentcc/sessions/", params)
    assert response.status_code == status.HTTP_200_OK, response.content
    return {row["session_id"]: row for row in response.json()["results"]}


def _same_instant(value, expected):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) == expected


@pytest.mark.integration
@pytest.mark.api
class TestAgentccSessionActivity:
    def test_list_reports_first_and_last_request_times(
        self, auth_client, user, workspace
    ):
        now = timezone.now()
        _session(user, workspace, "sess-times")
        first = now - timedelta(minutes=9)
        last = now - timedelta(minutes=2)
        _request(user, workspace, "sess-times", "req-first", first)
        _request(user, workspace, "sess-times", "req-last", last)
        _request(
            user, workspace, "sess-times", "req-middle", now - timedelta(minutes=5)
        )

        row = _listed(auth_client)["sess-times"]

        assert _same_instant(row["first_request_at"], first)
        assert _same_instant(row["last_request_at"], last)
        assert row["status"] == AgentccSession.ACTIVE
        assert row["closed_reason"] == ""

    def test_a_session_past_its_idle_timeout_reads_closed_as_idle(
        self, auth_client, user, workspace
    ):
        old = timezone.now() - timedelta(hours=3)
        _session(user, workspace, "sess-old")
        _request(user, workspace, "sess-old", "req-old", old)

        row = _listed(auth_client)["sess-old"]

        assert row["status"] == AgentccSession.CLOSED
        assert row["closed_reason"] == "idle"
        assert _same_instant(row["last_request_at"], old)
        stored = AgentccSession.no_workspace_objects.get(session_id="sess-old")
        assert stored.status == AgentccSession.ACTIVE

    def test_setting_an_idle_session_active_is_refused(
        self, auth_client, user, workspace
    ):
        session = _session(user, workspace, "sess-reopen")
        _request(
            user,
            workspace,
            "sess-reopen",
            "req-reopen",
            timezone.now() - timedelta(hours=3),
        )

        response = auth_client.patch(
            f"/agentcc/sessions/{session.id}/",
            {"status": AgentccSession.ACTIVE},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "A new request with this session id opens it again" in str(
            response.content
        )

    def test_a_session_with_no_request_idles_from_its_creation(
        self, auth_client, user, workspace
    ):
        fresh = _session(user, workspace, "sess-fresh")
        stale = _session(user, workspace, "sess-stale")
        AgentccSession.no_workspace_objects.filter(pk=stale.pk).update(
            created_at=timezone.now() - timedelta(hours=2)
        )

        rows = _listed(auth_client)

        assert rows[fresh.session_id]["status"] == AgentccSession.ACTIVE
        assert rows[fresh.session_id]["last_request_at"] is None
        assert rows[stale.session_id]["status"] == AgentccSession.CLOSED
        assert rows[stale.session_id]["closed_reason"] == "idle"

    def test_a_session_someone_closed_reads_closed_for_good(
        self, auth_client, user, workspace
    ):
        _session(user, workspace, "sess-closed", status=AgentccSession.CLOSED)
        _request(user, workspace, "sess-closed", "req-recent", timezone.now())

        row = _listed(auth_client)["sess-closed"]

        assert row["status"] == AgentccSession.CLOSED
        assert row["closed_reason"] == "closed"

    def test_status_filter_counts_idle_sessions_as_closed(
        self, auth_client, user, workspace
    ):
        now = timezone.now()
        _session(user, workspace, "sess-live")
        _request(user, workspace, "sess-live", "req-live", now)
        _session(user, workspace, "sess-idle")
        _request(user, workspace, "sess-idle", "req-idle", now - timedelta(days=1))
        _session(user, workspace, "sess-shut", status=AgentccSession.CLOSED)

        assert set(_listed(auth_client, status="active")) == {"sess-live"}
        assert set(_listed(auth_client, status="closed")) == {"sess-idle", "sess-shut"}

    def test_idle_timeout_follows_the_setting(
        self, auth_client, user, workspace, settings
    ):
        settings.AGENTCC_SESSION_IDLE_TIMEOUT_SECONDS = 60
        _session(user, workspace, "sess-minute")
        _request(
            user,
            workspace,
            "sess-minute",
            "req-minute",
            timezone.now() - timedelta(minutes=5),
        )

        row = _listed(auth_client)["sess-minute"]

        assert row["idle_timeout_seconds"] == 60
        assert row["closed_reason"] == "idle"

    def test_detail_reports_last_request_and_status_as_read(
        self, auth_client, user, workspace
    ):
        old = timezone.now() - timedelta(hours=5)
        session = _session(user, workspace, "sess-detail-idle")
        _request(user, workspace, "sess-detail-idle", "req-detail", old)

        response = auth_client.get(f"/agentcc/sessions/{session.id}/")

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()["result"]
        assert _same_instant(payload["last_request_at"], old)
        assert payload["status"] == AgentccSession.CLOSED
        assert payload["closed_reason"] == "idle"
        assert payload["stats"]["request_count"] == 1

    def test_requests_in_another_workspace_do_not_move_last_request(
        self, auth_client, user, workspace
    ):
        other_workspace = Workspace.objects.create(
            name="Other Activity Workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        now = timezone.now()
        own = now - timedelta(hours=4)
        _session(user, workspace, "sess-scoped")
        _request(user, workspace, "sess-scoped", "req-own", own)
        _request(user, other_workspace, "sess-scoped", "req-other", now)

        row = _listed(auth_client)["sess-scoped"]

        assert _same_instant(row["last_request_at"], own)
        assert row["closed_reason"] == "idle"

    def test_sessions_stored_in_one_batch_page_without_repeats(
        self, auth_client, user, workspace
    ):
        sessions = [
            _session(user, workspace, f"sess-batch-{index}") for index in range(5)
        ]
        batch_time = timezone.now()
        AgentccSession.no_workspace_objects.filter(
            pk__in=[session.pk for session in sessions]
        ).update(created_at=batch_time)

        seen: list[str] = []
        for page in (1, 2, 3):
            response = auth_client.get("/agentcc/sessions/", {"limit": 2, "page": page})
            assert response.status_code == status.HTTP_200_OK, response.content
            seen.extend(row["id"] for row in response.json()["results"])

        expected = sorted((session.pk for session in sessions), reverse=True)
        assert seen == [str(pk) for pk in expected]
