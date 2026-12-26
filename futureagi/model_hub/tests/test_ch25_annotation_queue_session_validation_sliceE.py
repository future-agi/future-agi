"""Compare session behavior on isolated, synthetic ClickHouse and Postgres rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

# Import tasks before the reader's model dependencies to avoid an import cycle.
import model_hub.tasks  # noqa: F401, E402
from tracer.tests.owned_session_db import owned_session_db  # noqa: F401
from tracer.tests.owned_session_history import (
    BASELINE_REMAP,
    BASELINE_SPANS,
    BASELINE_TRACE_SESSIONS,
    HIST_OLD_ID,
    HIST_PROJECT_ID,
    owned_history,  # noqa: F401
)
from tracer.tests.owned_session_rows import (
    _count,
    _delete_sync,
    _insert_remap,
    _insert_session,
    _insert_span,
)


def _pg_project_scope(sid, project_id) -> bool:
    from tracer.models.trace_session import TraceSession

    return TraceSession.objects.filter(
        id=sid, project_id=project_id, deleted=False
    ).exists()


def _ch_project_scope(sid, project_id) -> bool:
    from tracer.services.clickhouse.v2.trace_session_dict_reader import session_exists

    return session_exists(project_id, sid)


def _pg_agentdef_scope(sid, agent_definition_id) -> bool:
    from tracer.models.trace_session import TraceSession

    return TraceSession.objects.filter(
        id=sid,
        project__observability_providers__agent_definition=agent_definition_id,
        deleted=False,
    ).exists()


def _ch_agentdef_scope(sid, agent_definition_id) -> bool:
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.trace_session_dict_reader import session_exists

    project_ids = Project.objects.filter(
        observability_providers__agent_definition=agent_definition_id,
    ).values_list("id", flat=True)
    return any(session_exists(pid, sid) for pid in project_ids)


@pytest.mark.integration
class TestAnnotationQueueSessionValidation:
    """Compare historical, aliased and new sessions."""

    @pytest.fixture()
    def manufactured(self, owned_history):  # noqa: F811
        """Add alias and new-session cases to the owned historical dataset."""
        from simulate.models.agent_definition import AgentDefinition
        from tracer.models.observability_provider import (
            ObservabilityProvider,
            ProviderChoices,
        )
        from tracer.models.project import Project

        client = owned_history

        assert (
            _count(client, "SELECT count() FROM trace_sessions FINAL")
            == BASELINE_TRACE_SESSIONS
        )
        assert (
            _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
            == BASELINE_REMAP
        )
        assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS

        proj = HIST_PROJECT_ID
        version = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        first_seen_straddler = datetime(2025, 2, 2, 3, 4, 5, tzinfo=UTC)
        first_seen_netnew = datetime(2025, 3, 3, 6, 7, 8, tzinfo=UTC)

        # An aliased session has rows for both IDs and a span under the new ID.
        strad_old = str(uuid.uuid4())
        strad_new = str(uuid.uuid4())
        _insert_session(
            client,
            proj,
            strad_old,
            "straddler-external-session",
            first_seen_straddler,
        )
        _insert_remap(client, strad_old, strad_new, version)
        _insert_session(
            client,
            proj,
            strad_new,
            "straddler-external-session",
            first_seen_straddler,
        )
        _insert_span(client, proj, strad_new)

        # A ClickHouse-only session has no matching PostgreSQL row.
        netnew_id = str(uuid.uuid4())
        _insert_session(
            client, proj, netnew_id, "netnew-external-session", first_seen_netnew
        )
        _insert_span(client, proj, netnew_id)

        org_id = Project.objects.get(pk=proj).organization_id
        project = Project(
            name="session-scope-project",
            organization_id=org_id,
            model_type="llm",
            trace_type="observe",
        )
        provider = ObservabilityProvider(
            project=project,
            organization_id=org_id,
            provider=ProviderChoices.OTHERS,
        )
        agent = AgentDefinition(
            agent_name="session-scope-agent",
            organization_id=org_id,
            observability_provider=provider,
            inbound=False,
            description="",
        )
        proj_e, agent_def_id = str(project.pk), str(agent.pk)
        project_rows = Project._base_manager.filter(pk=project.pk)
        provider_rows = ObservabilityProvider._base_manager.filter(pk=provider.pk)
        agent_rows = AgentDefinition._base_manager.filter(pk=agent.pk)
        assert project_rows.count() == 0
        assert provider_rows.count() == 0
        assert agent_rows.count() == 0
        # Create only the queue's relationships without running model save hooks.
        Project._base_manager.bulk_create([project])
        ObservabilityProvider.objects.bulk_create([provider])
        AgentDefinition.objects.bulk_create([agent])

        netnew_e_id = str(uuid.uuid4())
        _insert_session(
            client,
            proj_e,
            netnew_e_id,
            "netnew-agentdef-session",
            first_seen_netnew,
        )
        _insert_span(client, proj_e, netnew_e_id)

        ids = {
            "proj": proj,
            "hist_old": HIST_OLD_ID,
            "strad_old": strad_old,
            "strad_new": strad_new,
            "netnew_id": netnew_id,
            "proj_e": proj_e,
            "agent_def_id": agent_def_id,
            "netnew_e_id": netnew_e_id,
        }
        try:
            yield client, ids
        finally:
            _delete_sync(
                client,
                "trace_sessions",
                "trace_session_id IN (%(a)s, %(b)s, %(c)s, %(d)s)",
                {"a": strad_old, "b": strad_new, "c": netnew_id, "d": netnew_e_id},
            )
            _delete_sync(
                client, "trace_session_id_remap", "old_id = %(o)s", {"o": strad_old}
            )
            _delete_sync(
                client,
                "spans",
                "trace_session_id IN (%(b)s, %(c)s, %(d)s)",
                {"b": strad_new, "c": netnew_id, "d": netnew_e_id},
            )
            assert (
                _count(client, "SELECT count() FROM trace_sessions FINAL")
                == BASELINE_TRACE_SESSIONS
            )
            assert (
                _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
                == BASELINE_REMAP
            )
            assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS
            agent_rows.delete()
            provider_rows.delete()
            project_rows.delete()
            assert agent_rows.count() == 0
            assert provider_rows.count() == 0
            assert project_rows.count() == 0

    def test_project_scope_accepts_clickhouse_only_session(self, manufactured):
        _client, ids = manufactured
        proj, netnew = ids["proj"], ids["netnew_id"]

        assert _pg_project_scope(netnew, proj) is False
        assert _ch_project_scope(netnew, proj) is True

    def test_agentdef_scope_accepts_clickhouse_only_session(self, manufactured):
        _client, ids = manufactured
        agent_def_id, netnew_e = ids["agent_def_id"], ids["netnew_e_id"]

        assert _pg_agentdef_scope(netnew_e, agent_def_id) is False
        assert _ch_agentdef_scope(netnew_e, agent_def_id) is True

    def test_project_scope_historical_and_straddler_still_validate(self, manufactured):
        _client, ids = manufactured
        proj = ids["proj"]

        assert _ch_project_scope(ids["hist_old"], proj) is True
        assert _ch_project_scope(ids["strad_old"], proj) is True
        assert _ch_project_scope(ids["strad_new"], proj) is True

    def test_agentdef_scope_historical_and_straddler_validate_by_old_and_new(
        self, manufactured
    ):
        """Resolve both IDs of an aliased session and a plain ID through its project."""
        client, ids = manufactured
        agent_def_id, proj_e = ids["agent_def_id"], ids["proj_e"]
        s_old, s_new = str(uuid.uuid4()), str(uuid.uuid4())
        plain = str(uuid.uuid4())
        version = datetime(2025, 1, 1, tzinfo=UTC)
        fs = datetime(2025, 4, 4, 1, 2, 3, tzinfo=UTC)
        try:
            _insert_session(client, proj_e, s_old, "ad-straddler", fs)
            _insert_remap(client, s_old, s_new, version)
            _insert_session(client, proj_e, s_new, "ad-straddler", fs)
            _insert_session(client, proj_e, plain, "ad-plain", fs)

            assert _ch_agentdef_scope(s_old, agent_def_id) is True
            assert _ch_agentdef_scope(s_new, agent_def_id) is True
            assert _ch_agentdef_scope(plain, agent_def_id) is True
        finally:
            _delete_sync(
                client,
                "trace_sessions",
                "trace_session_id IN (%(a)s, %(b)s, %(c)s)",
                {"a": s_old, "b": s_new, "c": plain},
            )
            _delete_sync(
                client, "trace_session_id_remap", "old_id = %(o)s", {"o": s_old}
            )

    def test_random_and_wrong_project_rejected(self, manufactured):
        _client, ids = manufactured
        proj, agent_def_id = ids["proj"], ids["agent_def_id"]

        random_id = str(uuid.uuid4())
        assert _ch_project_scope(random_id, proj) is False
        assert _ch_agentdef_scope(random_id, agent_def_id) is False

        # Neither scope may validate a session belonging only to the other project.
        assert _ch_project_scope(ids["netnew_e_id"], proj) is False
        assert _ch_agentdef_scope(ids["netnew_id"], agent_def_id) is False
