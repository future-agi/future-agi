import json
import uuid
from dataclasses import fields, replace
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import StatusType
from tracer.services.clickhouse.v2.span_reader import CHSpan, SpanScalarMetrics
from tracer.utils.replay_session import (
    _build_trace_query,
    _chspan_to_legacy_dict,
    _extract_transcripts_from_spans,
    _extract_voice_trace_original_config,
    _get_transcripts_from_session_query,
    _get_transcripts_from_trace_query,
    _is_voice_trace_query,
    _update_agent_definition,
    create_scenario,
    get_agent_suggestions,
    get_or_create_agent_definition,
    get_system_prompt,
    get_transcripts,
)

_PROJECT_ID = "11111111-1111-4111-8111-111111111111"


class _SpanStore:
    """A ClickHouse reader over the given spans, scoped by project like the real
    one. ``reads`` lists the trace ids each method was asked for."""

    def __init__(self, *spans: CHSpan):
        self.spans = sorted(spans, key=lambda s: (s.trace_id, s.start_time))
        self.reads: list[tuple[str, list[str]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def _find(self, method, trace_ids, project_ids):
        self.reads.append((method, list(trace_ids)))
        return [
            span
            for span in self.spans
            if span.trace_id in trace_ids and span.project_id in project_ids
        ]

    def session_trace_ids_map(self, project_id, session_ids):
        return {
            session_id: [
                span.trace_id
                for span in self.spans
                if span.project_id == project_id and span.trace_session_id == session_id
            ]
            for session_id in session_ids
        }

    def per_trace_root_span_start_times(self, trace_ids, project_ids):
        starts = dict.fromkeys(trace_ids)
        for span in self._find("starts", trace_ids, project_ids):
            if not span.parent_span_id and starts[span.trace_id] is None:
                starts[span.trace_id] = span.start_time
        return starts

    def scalar_metrics_by_trace_ids(
        self, trace_ids, *, project_id=None, project_ids=()
    ):
        names = [field.name for field in fields(SpanScalarMetrics)]
        return [
            SpanScalarMetrics(**{name: getattr(span, name) for name in names})
            for span in self._find("scalars", trace_ids, project_ids or [project_id])
        ]

    def roots_by_trace_ids(self, trace_ids, *, project_id):
        found = self._find("roots", trace_ids, [project_id])
        return [span for span in found if not span.parent_span_id]

    def list_by_trace_ids(self, trace_ids, *, project_id=None, project_ids=()):
        return self._find("spans", trace_ids, project_ids or [project_id])


@pytest.fixture
def empty_clickhouse():
    """No picked id has a span, and the test needs no live ClickHouse."""
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=_SpanStore()):
        yield


@pytest.mark.unit
class TestBuildTraceQuery:
    """Tests for _build_trace_query function."""

    @patch("tracer.utils.replay_session._session_alias_map")
    @patch("tracer.utils.replay_session.Trace")
    def test_session_type_with_ids(self, mock_trace, mock_alias_map):
        """Should filter by the picked session ids and the raw ids each one's
        remap group holds, resolved here when the caller passes none."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset

        project_id = str(uuid.uuid4())
        session_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        alias = str(uuid.uuid4())
        mock_alias_map.return_value = {alias: session_ids[0]}

        _build_trace_query(project_id, "session", session_ids, select_all=False)

        mock_alias_map.assert_called_once_with("session", session_ids, False)
        mock_trace.objects.filter.assert_called_once_with(project_id=project_id)
        mock_queryset.filter.assert_called_once_with(
            session_id__in=[*session_ids, alias]
        )

    @patch("tracer.utils.replay_session._session_alias_map")
    @patch("tracer.utils.replay_session.Trace")
    def test_session_type_uses_the_callers_aliases(self, mock_trace, mock_alias_map):
        """A caller that already read the remap is not read again."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset
        session_ids = [str(uuid.uuid4())]
        alias = str(uuid.uuid4())

        _build_trace_query(
            str(uuid.uuid4()),
            "session",
            session_ids,
            select_all=False,
            aliases={alias: session_ids[0]},
        )

        mock_alias_map.assert_not_called()
        mock_queryset.filter.assert_called_once_with(
            session_id__in=[*session_ids, alias]
        )

    @patch("tracer.utils.replay_session.Trace")
    def test_session_type_select_all(self, mock_trace):
        """Should filter for non-null session_id when select_all is True."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset

        project_id = str(uuid.uuid4())

        _build_trace_query(project_id, "session", ids=None, select_all=True)

        mock_trace.objects.filter.assert_called_once_with(project_id=project_id)
        mock_queryset.filter.assert_called_once_with(session_id__isnull=False)

    @patch("tracer.utils.replay_session.Trace")
    def test_trace_type_with_ids(self, mock_trace):
        """Should filter by trace IDs when replay_type is trace."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset

        project_id = str(uuid.uuid4())
        trace_ids = [str(uuid.uuid4()), str(uuid.uuid4())]

        _build_trace_query(project_id, "trace", trace_ids, select_all=False)

        mock_trace.objects.filter.assert_called_once_with(project_id=project_id)
        mock_queryset.filter.assert_called_once_with(id__in=trace_ids)

    @patch("tracer.utils.replay_session.Trace")
    def test_trace_type_select_all(self, mock_trace):
        """Should return base query when select_all is True for trace type."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset

        project_id = str(uuid.uuid4())

        result = _build_trace_query(project_id, "trace", ids=None, select_all=True)

        mock_trace.objects.filter.assert_called_once_with(project_id=project_id)
        assert result == mock_queryset

    def test_invalid_replay_type_raises_error(self):
        """Should raise ValueError for invalid replay_type."""
        with pytest.raises(ValueError) as exc_info:
            _build_trace_query(str(uuid.uuid4()), "invalid_type", None, False)

        assert "Invalid replay type" in str(exc_info.value)

    @patch("tracer.utils.replay_session.Trace")
    def test_empty_ids_list(self, mock_trace):
        """Should handle empty ids list."""
        mock_queryset = MagicMock()
        mock_trace.objects.filter.return_value = mock_queryset

        project_id = str(uuid.uuid4())

        _build_trace_query(project_id, "session", ids=[], select_all=False)

        mock_queryset.filter.assert_called_once_with(session_id__in=[])


@pytest.mark.unit
class TestGetSystemPrompt:
    """Tests for get_system_prompt function."""

    @patch("tracer.utils.replay_session.SQL_query_handler")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_system_prompt(self, mock_build_query, mock_sql_handler):
        """Should return system prompt when found."""
        trace_id = uuid.uuid4()
        mock_queryset = MagicMock()
        mock_queryset.values_list.return_value = [trace_id]
        mock_build_query.return_value = mock_queryset

        mock_sql_handler.get_system_prompt_from_traces.return_value = (
            "You are a helpful assistant."
        )

        project_id = str(uuid.uuid4())
        result = get_system_prompt(project_id, "trace", [str(trace_id)], False)

        assert result == "You are a helpful assistant."
        mock_sql_handler.get_system_prompt_from_traces.assert_called_once()

    @patch("tracer.utils.replay_session.SQL_query_handler")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_none_when_no_traces(self, mock_build_query, mock_sql_handler):
        """Should return None when no traces found."""
        mock_queryset = MagicMock()
        mock_queryset.values_list.return_value = []
        mock_build_query.return_value = mock_queryset

        project_id = str(uuid.uuid4())
        result = get_system_prompt(project_id, "trace", [], False)

        assert result is None
        mock_sql_handler.get_system_prompt_from_traces.assert_not_called()

    @patch("tracer.utils.replay_session.SQL_query_handler")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_none_when_no_prompt_found(
        self, mock_build_query, mock_sql_handler
    ):
        """Should return None when SQL query returns no prompt."""
        trace_id = uuid.uuid4()
        mock_queryset = MagicMock()
        mock_queryset.values_list.return_value = [trace_id]
        mock_build_query.return_value = mock_queryset

        mock_sql_handler.get_system_prompt_from_traces.return_value = None

        project_id = str(uuid.uuid4())
        result = get_system_prompt(project_id, "session", [str(trace_id)], False)

        assert result is None


@pytest.mark.unit
@pytest.mark.usefixtures("empty_clickhouse")
class TestGetAgentSuggestions:
    """Tests for get_agent_suggestions function."""

    @pytest.mark.parametrize("may_update", [True, False])
    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    def test_returns_existing_agent_definition(
        self, mock_get_agent_def_from_sessions, may_update
    ):
        """Should return existing agent definition data when found."""
        mock_project = MagicMock()
        mock_project.name = "Test Project"
        mock_project.organization = MagicMock()

        mock_agent_def = MagicMock()
        mock_agent_def.agent_name = "Existing Agent"
        mock_agent_def.description = "Agent description"
        mock_agent_def.agent_type = "voice"
        mock_version = MagicMock()
        mock_version.version_name = "v1.0"
        mock_agent_def.latest_version = mock_version

        mock_get_agent_def_from_sessions.return_value = (mock_agent_def, may_update)

        with patch(
            "tracer.utils.replay_session._get_next_replay_scenario_version",
            return_value=1,
        ):
            exists, suggestions, agent_def = get_agent_suggestions(
                mock_project, "trace", [str(uuid.uuid4())], False
            )

        assert exists is True
        assert suggestions["agent_editable"] is may_update
        assert suggestions["agent_name"] == "Existing Agent"
        assert suggestions["agent_description"] == "Agent description"
        assert suggestions["agent_type"] == "voice"
        assert suggestions["version_name"] == "v1.0"
        assert "scenario_name" in suggestions
        assert agent_def == mock_agent_def

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    def test_generates_defaults_when_no_agent_definition(
        self, mock_get_agent_def_from_sessions
    ):
        """Should generate default suggestions when no agent_def exists.

        The system prompt is intentionally NOT copied into agent_description —
        for text agents it lives on AgentVersion.configuration_snapshot, and
        for voice agents on the external provider config; duplicating it into
        description pollutes the scenario card UI.
        """
        mock_project = MagicMock()
        mock_project.name = "New Project"
        mock_project.id = uuid.uuid4()

        mock_get_agent_def_from_sessions.return_value = (None, False)

        with (
            patch(
                "tracer.utils.replay_session._get_next_replay_scenario_version",
                return_value=1,
            ),
            patch(
                "tracer.utils.replay_session._is_voice_trace_query", return_value=False
            ),
        ):
            exists, suggestions, agent_def = get_agent_suggestions(
                mock_project, "trace", [str(uuid.uuid4())], False
            )

        assert exists is False
        assert suggestions["agent_editable"] is True
        assert "New Project" in suggestions["agent_name"]
        assert suggestions["agent_description"] == ""
        assert suggestions["agent_type"] == "text"
        assert suggestions["version_name"] is None
        assert agent_def is None

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    def test_handles_agent_definition_not_found(self, mock_get_agent_def_from_sessions):
        """Should generate defaults when no agent_def is found from replay sessions."""
        mock_project = MagicMock()
        mock_project.name = "Project"
        mock_project.id = uuid.uuid4()
        mock_project.organization = MagicMock()

        mock_get_agent_def_from_sessions.return_value = (None, False)

        with (
            patch(
                "tracer.utils.replay_session._get_next_replay_scenario_version",
                return_value=1,
            ),
            patch(
                "tracer.utils.replay_session._is_voice_trace_query", return_value=False
            ),
        ):
            exists, suggestions, agent_def = get_agent_suggestions(
                mock_project, "trace", [], False
            )

        assert exists is False
        assert suggestions["agent_description"] == ""
        assert agent_def is None

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    def test_handles_none_latest_version(self, mock_get_agent_def_from_sessions):
        """Should handle agent_def with no latest_version."""
        mock_project = MagicMock()
        mock_project.name = "Test Project"
        mock_project.organization = MagicMock()

        mock_agent_def = MagicMock()
        mock_agent_def.agent_name = "Agent"
        mock_agent_def.description = "Desc"
        mock_agent_def.agent_type = "text"
        mock_agent_def.latest_version = None

        mock_get_agent_def_from_sessions.return_value = (mock_agent_def, True)

        with patch(
            "tracer.utils.replay_session._get_next_replay_scenario_version",
            return_value=1,
        ):
            exists, suggestions, agent_def = get_agent_suggestions(
                mock_project, "session", [], False
            )

        assert exists is True
        assert suggestions["version_name"] is None
        assert agent_def == mock_agent_def


@pytest.mark.unit
class TestUpdateAgentDefinition:
    """Tests for _update_agent_definition function."""

    def test_updates_changed_fields(self):
        """Should update fields that have changed."""
        mock_agent_def = MagicMock()
        mock_agent_def.id = uuid.uuid4()
        mock_agent_def.agent_name = "Old Name"
        mock_agent_def.description = "Old Description"
        mock_agent_def.agent_type = "text"

        _update_agent_definition(
            mock_agent_def,
            agent_name="New Name",
            agent_description="New Description",
            agent_type="voice",
        )

        assert mock_agent_def.agent_name == "New Name"
        assert mock_agent_def.description == "New Description"
        assert mock_agent_def.agent_type == "voice"
        mock_agent_def.save.assert_called_once()
        mock_agent_def.create_version.assert_called_once()

    def test_no_update_when_no_changes(self):
        """Should not update or create version when nothing changed."""
        mock_agent_def = MagicMock()
        mock_agent_def.id = uuid.uuid4()
        mock_agent_def.agent_name = "Same Name"
        mock_agent_def.description = "Same Description"
        mock_agent_def.agent_type = "text"

        _update_agent_definition(
            mock_agent_def,
            agent_name="Same Name",
            agent_description="Same Description",
            agent_type="text",
        )

        mock_agent_def.save.assert_not_called()
        mock_agent_def.create_version.assert_not_called()

    def test_partial_update(self):
        """Should only update fields that actually changed."""
        mock_agent_def = MagicMock()
        mock_agent_def.id = uuid.uuid4()
        mock_agent_def.agent_name = "Old Name"
        mock_agent_def.description = "Same Description"
        mock_agent_def.agent_type = "text"

        _update_agent_definition(
            mock_agent_def,
            agent_name="New Name",
            agent_description="Same Description",
            agent_type="text",
        )

        assert mock_agent_def.agent_name == "New Name"
        mock_agent_def.save.assert_called_once_with(update_fields=["agent_name"])


@pytest.mark.unit
class TestGetOrCreateAgentDefinition:
    """Tests for get_or_create_agent_definition function."""

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    @patch("tracer.utils.replay_session._update_agent_definition")
    def test_returns_existing_and_updates(
        self, mock_update, mock_get_agent_def_from_sessions
    ):
        """Should return existing agent_def and update if needed."""
        mock_project = MagicMock()
        mock_project.organization = MagicMock()

        mock_agent_def = MagicMock()
        mock_get_agent_def_from_sessions.return_value = (mock_agent_def, True)

        result = get_or_create_agent_definition(
            mock_project, "Updated Agent", "New description", "voice"
        )

        assert result == mock_agent_def
        mock_get_agent_def_from_sessions.assert_called_once_with(
            mock_project, refuse_managed=True
        )
        mock_update.assert_called_once_with(
            agent_def=mock_agent_def,
            agent_name="Updated Agent",
            agent_description="New description",
            agent_type="voice",
            voice_config=None,
        )

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    @patch("tracer.utils.replay_session.AgentDefinition")
    def test_creates_new_when_no_existing(
        self, mock_agent_def_model, mock_get_agent_def_from_sessions
    ):
        """Should create new agent_def when none exists."""
        mock_project = MagicMock()
        mock_project.organization = MagicMock()
        mock_project.id = uuid.uuid4()

        mock_get_agent_def_from_sessions.return_value = (None, False)

        mock_new_agent_def = MagicMock()
        mock_new_agent_def.id = uuid.uuid4()
        mock_agent_def_model.objects.create.return_value = mock_new_agent_def

        result = get_or_create_agent_definition(
            mock_project, "New Agent", "Description", "text"
        )

        assert result == mock_new_agent_def
        mock_agent_def_model.objects.create.assert_called_once()
        mock_new_agent_def.create_version.assert_called_once()

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    @patch("tracer.utils.replay_session.AgentDefinition")
    def test_creates_new_with_correct_params(
        self, mock_agent_def_model, mock_get_agent_def_from_sessions
    ):
        """Should create agent_def with correct parameters."""
        mock_project = MagicMock()
        mock_project.organization = MagicMock()
        mock_project.id = uuid.uuid4()

        mock_get_agent_def_from_sessions.return_value = (None, False)

        mock_new_agent_def = MagicMock()
        mock_new_agent_def.id = uuid.uuid4()
        mock_agent_def_model.objects.create.return_value = mock_new_agent_def

        get_or_create_agent_definition(
            mock_project, "Agent Name", "Agent Desc", "voice"
        )

        mock_agent_def_model.objects.create.assert_called_once_with(
            agent_name="Agent Name",
            description="Agent Desc",
            agent_type="voice",
            inbound=True,
            organization=mock_project.organization,
            workspace=mock_project.workspace,
            languages=["en"],
        )

    @patch("tracer.utils.replay_session._resolve_agent_definition_for_project")
    @patch("tracer.utils.replay_session.AgentDefinition")
    def test_creates_version_after_agent_def(
        self, mock_agent_def_model, mock_get_agent_def_from_sessions
    ):
        """Should create an initial version for the new agent_def."""
        from simulate.models import AgentVersion

        mock_project = MagicMock()
        mock_project.organization = MagicMock()
        mock_project.id = uuid.uuid4()

        mock_get_agent_def_from_sessions.return_value = (None, False)

        mock_new_agent_def = MagicMock()
        mock_new_agent_def.id = uuid.uuid4()
        mock_agent_def_model.objects.create.return_value = mock_new_agent_def

        get_or_create_agent_definition(mock_project, "Agent", "Desc", "text")

        mock_new_agent_def.create_version.assert_called_once_with(
            description="Desc",
            commit_message="Initial version from replay session",
            status=AgentVersion.StatusChoices.ACTIVE,
        )


@pytest.mark.unit
@pytest.mark.usefixtures("empty_clickhouse")
class TestGetTranscripts:
    """Tests for get_transcripts function."""

    @patch("tracer.utils.replay_session._get_transcripts_from_trace_query")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_transcripts_for_trace_type(
        self, mock_build_query, mock_get_trace_transcripts
    ):
        """Should return transcripts for trace replay type."""
        trace_id = str(uuid.uuid4())
        mock_get_trace_transcripts.return_value = {
            trace_id: [{"input": "Hello", "output": "Hi there"}]
        }

        project_id = str(uuid.uuid4())
        result = get_transcripts(project_id, "trace", [trace_id], False)

        assert result is not None
        assert trace_id in result
        assert result[trace_id]["replay_type"] == "trace"

    @patch("tracer.utils.replay_session._session_alias_map", return_value={})
    @patch("tracer.utils.replay_session._get_transcripts_from_session_query")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_transcripts_for_session_type(
        self, mock_build_query, mock_get_session_transcripts, _mock_aliases
    ):
        """Should return transcripts for session replay type."""
        session_id = str(uuid.uuid4())
        mock_get_session_transcripts.return_value = {
            session_id: [
                {"input": "Hello", "output": "Hi"},
                {"input": "How are you?", "output": "I'm good"},
            ]
        }

        project_id = str(uuid.uuid4())
        result = get_transcripts(project_id, "session", [session_id], False)

        assert result is not None
        assert session_id in result
        assert result[session_id]["replay_type"] == "session"

    @patch("tracer.utils.replay_session._get_transcripts_from_trace_query")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_returns_none_when_no_transcripts(
        self, mock_build_query, mock_get_transcripts
    ):
        """Should return None when no transcripts found."""
        mock_get_transcripts.return_value = {}

        project_id = str(uuid.uuid4())
        result = get_transcripts(project_id, "trace", [], False)

        assert result is None

    def test_invalid_replay_type_raises_error(self):
        """Should raise ValueError for invalid replay_type."""
        with pytest.raises(ValueError) as exc_info:
            get_transcripts(str(uuid.uuid4()), "invalid", [], False)

        assert "Invalid replay type" in str(exc_info.value)

    @patch("tracer.utils.replay_session._get_transcripts_from_trace_query")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_transcripts_are_json_serialized(
        self, mock_build_query, mock_get_transcripts
    ):
        """Should return transcripts as JSON strings."""
        import json

        trace_id = str(uuid.uuid4())
        mock_get_transcripts.return_value = {
            trace_id: [{"input": "Test", "output": "Response"}]
        }

        project_id = str(uuid.uuid4())
        result = get_transcripts(project_id, "trace", [trace_id], False)

        # Verify the transcript is valid JSON
        transcript_json = result[trace_id]["transcript"]
        parsed = json.loads(transcript_json)
        assert parsed == [{"input": "Test", "output": "Response"}]

    @patch("tracer.utils.replay_session._is_voice_trace_query", return_value=False)
    @patch("tracer.utils.replay_session._get_transcripts_from_session_query")
    @patch("tracer.utils.replay_session._build_trace_query")
    def test_bounds_per_transcript_chars_and_payload_size(
        self, mock_build_query, mock_get_session_transcripts, mock_is_voice
    ):
        """Each serialized transcript is bounded and 50 sessions stay under 4 MB."""
        import json

        from tracer.utils.replay_session import MAX_REPLAY_TRANSCRIPT_CHARS

        big_input = "u" * 5_000
        big_output = "a" * 5_000
        turns = [{"input": big_input, "output": big_output} for _ in range(20)]
        mock_get_session_transcripts.return_value = {
            f"session-{i}": turns for i in range(50)
        }

        result = get_transcripts(str(uuid.uuid4()), "session", [], True)

        assert result is not None
        assert len(result) == 50
        for entry in result.values():
            assert len(entry["transcript"]) <= MAX_REPLAY_TRANSCRIPT_CHARS
        assert len(json.dumps({"transcripts": result})) < 4 * 1024 * 1024


@pytest.mark.unit
class TestGetTranscriptsFromTraceQuery:
    """Tests for _get_transcripts_from_trace_query function."""

    def test_returns_dict_with_trace_ids_as_keys(self):
        """Should return dict with trace IDs as keys."""
        trace_id_1 = uuid.uuid4()
        trace_id_2 = uuid.uuid4()

        mock_queryset = MagicMock()
        mock_queryset.values.return_value = [
            {
                "id": trace_id_1,
                "input": "Input 1",
                "output": "Output 1",
            },
            {
                "id": trace_id_2,
                "input": "Input 2",
                "output": "Output 2",
            },
        ]

        with patch(
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
            return_value=set(),
        ):
            result = _get_transcripts_from_trace_query(mock_queryset)

        assert str(trace_id_1) in result
        assert str(trace_id_2) in result
        assert result[str(trace_id_1)] == [{"input": "Input 1", "output": "Output 1"}]
        assert result[str(trace_id_2)] == [{"input": "Input 2", "output": "Output 2"}]

    def test_returns_empty_dict_for_empty_queryset(self):
        """Should return empty dict when queryset is empty."""
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = []

        result = _get_transcripts_from_trace_query(mock_queryset)

        assert result == {}

    def test_each_trace_has_single_turn(self):
        """Should have single turn per trace."""
        trace_id = uuid.uuid4()
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = [
            {
                "id": trace_id,
                "input": "Hello",
                "output": "Hi",
            }
        ]

        with patch(
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
            return_value=set(),
        ):
            result = _get_transcripts_from_trace_query(mock_queryset)

        assert len(result[str(trace_id)]) == 1

    def test_simulator_lookup_is_pinned_to_the_rows_project(self):
        """The same trace id can exist in another project; the simulator
        lookup reads only the project of the trace row it answers for."""
        trace_id = uuid.uuid4()
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = [
            {
                "id": trace_id,
                "input": "Hello",
                "output": "Hi",
                "project_id": uuid.UUID(_PROJECT_ID),
            }
        ]

        with patch(
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
            return_value=set(),
        ) as lookup:
            _get_transcripts_from_trace_query(mock_queryset)

        assert "project_id" in mock_queryset.values.call_args.args
        lookup.assert_called_once_with(_PROJECT_ID, [str(trace_id)])


@pytest.mark.unit
class TestGetTranscriptsFromSessionQuery:
    """Tests for _get_transcripts_from_session_query function."""

    def test_groups_traces_by_session_id(self):
        """Should group traces by session_id."""
        session_id = uuid.uuid4()
        now = datetime(2025, 1, 1, tzinfo=None)

        trace_rows = [
            {
                "id": uuid.uuid4(),
                "session_id": session_id,
                "input": "Turn 1 input",
                "output": "Turn 1 output",
                "created_at": now,
                "project_id": _PROJECT_ID,
            },
            {
                "id": uuid.uuid4(),
                "session_id": session_id,
                "input": "Turn 2 input",
                "output": "Turn 2 output",
                "created_at": now,
                "project_id": _PROJECT_ID,
            },
        ]

        mock_queryset = MagicMock()
        mock_queryset.values.return_value = trace_rows

        mock_reader = MagicMock()
        mock_reader.per_trace_root_span_start_times.return_value = {}
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=mock_reader,
            ),
            patch(
                "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
                return_value=set(),
            ),
        ):
            result = _get_transcripts_from_session_query(mock_queryset)

        assert str(session_id) in result
        assert len(result[str(session_id)]) == 2

    def test_handles_multiple_sessions(self):
        """Should handle multiple sessions correctly."""
        session_id_1 = uuid.uuid4()
        session_id_2 = uuid.uuid4()
        now = datetime(2025, 1, 1, tzinfo=None)

        trace_rows = [
            {
                "id": uuid.uuid4(),
                "session_id": session_id_1,
                "input": "S1 Input",
                "output": "S1 Output",
                "created_at": now,
                "project_id": _PROJECT_ID,
            },
            {
                "id": uuid.uuid4(),
                "session_id": session_id_2,
                "input": "S2 Input",
                "output": "S2 Output",
                "created_at": now,
                "project_id": _PROJECT_ID,
            },
        ]

        mock_queryset = MagicMock()
        mock_queryset.values.return_value = trace_rows

        mock_reader = MagicMock()
        mock_reader.per_trace_root_span_start_times.return_value = {}
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=mock_reader,
            ),
            patch(
                "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
                return_value=set(),
            ),
        ):
            result = _get_transcripts_from_session_query(mock_queryset)

        assert len(result) == 2
        assert str(session_id_1) in result
        assert str(session_id_2) in result

    def test_returns_empty_dict_for_empty_queryset(self):
        """Should return empty dict when queryset is empty."""
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = []

        result = _get_transcripts_from_session_query(mock_queryset)

        assert result == {}

    def test_orders_by_root_span_start_time(self):
        """Should order traces by root span start_time from CH, falling back to created_at."""
        session_id = uuid.uuid4()
        trace_id_early = uuid.uuid4()
        trace_id_late = uuid.uuid4()

        # Intentionally list the late trace first in PG results
        trace_rows = [
            {
                "id": trace_id_late,
                "session_id": session_id,
                "input": "Late",
                "output": "Late out",
                "created_at": datetime(2025, 1, 2, tzinfo=None),
                "project_id": _PROJECT_ID,
            },
            {
                "id": trace_id_early,
                "session_id": session_id,
                "input": "Early",
                "output": "Early out",
                "created_at": datetime(2025, 1, 1, tzinfo=None),
                "project_id": _PROJECT_ID,
            },
        ]

        mock_queryset = MagicMock()
        mock_queryset.values.return_value = trace_rows

        # CH returns root-span start_times that should drive sort order
        mock_reader = MagicMock()
        mock_reader.per_trace_root_span_start_times.return_value = {
            str(trace_id_early): datetime(2025, 1, 1, 0, 0, 0),
            str(trace_id_late): datetime(2025, 1, 2, 0, 0, 0),
        }
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=mock_reader,
            ),
            patch(
                "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
                return_value=set(),
            ),
        ):
            result = _get_transcripts_from_session_query(mock_queryset)

        turns = result[str(session_id)]
        assert turns[0]["input"] == "Early"
        assert turns[1]["input"] == "Late"

    @staticmethod
    def _run_ordering(trace_rows, root_starts):
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = trace_rows
        mock_reader = MagicMock()
        mock_reader.per_trace_root_span_start_times.return_value = root_starts
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)
        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=mock_reader,
            ),
            patch(
                "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
                return_value=set(),
            ),
        ):
            result = _get_transcripts_from_session_query(mock_queryset)
        return result, mock_reader.per_trace_root_span_start_times

    def test_root_span_read_is_pinned_to_the_traces_project(self):
        """The same trace id can exist in another project, whose earlier root
        span would decide this session's order; the CH read is pinned to the
        project of the (tenant-filtered) trace rows, and its times win over
        ``created_at``. The live-CH half (a foreign earlier root does not
        decide) is in test_span_reader_tenancy_ch25.py."""
        session_id, first, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        trace_rows = [
            {
                "id": tid,
                "session_id": session_id,
                "input": name,
                "output": "out",
                "created_at": created,
                "project_id": uuid.UUID(_PROJECT_ID),
            }
            for tid, name, created in (
                (second, "Second", datetime(2025, 1, 1)),
                (first, "First", datetime(2025, 1, 2)),
            )
        ]

        result, read = self._run_ordering(
            trace_rows,
            {str(first): datetime(2025, 1, 3), str(second): datetime(2025, 1, 4)},
        )

        read.assert_called_once_with(
            [str(second), str(first)], project_ids=[_PROJECT_ID]
        )
        assert [t["input"] for t in result[str(session_id)]] == ["First", "Second"]

    def test_rows_without_a_project_skip_the_unscoped_read(self):
        """No project to pin: no CH read at all (an empty ``project_ids``
        reads every project); order falls back to ``created_at``."""
        session_id, early, late = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        trace_rows = [
            {
                "id": tid,
                "session_id": session_id,
                "input": name,
                "output": "out",
                "created_at": created,
                "project_id": None,
            }
            for tid, name, created in (
                (late, "Late", datetime(2025, 1, 2)),
                (early, "Early", datetime(2025, 1, 1)),
            )
        ]

        result, read = self._run_ordering(trace_rows, {})

        read.assert_not_called()
        assert [t["input"] for t in result[str(session_id)]] == ["Early", "Late"]

    def test_simulator_lookup_is_pinned_per_project(self):
        """The simulator lookup runs once per project, over that project's own
        trace rows; a row without a project is not looked up at all."""
        other_project = "22222222-2222-4222-8222-222222222222"
        session_id = uuid.uuid4()
        own_a, own_b, other, unowned = (uuid.uuid4() for _ in range(4))
        trace_rows = [
            {
                "id": tid,
                "session_id": session_id,
                "input": "in",
                "output": "out",
                "created_at": datetime(2025, 1, 1),
                "project_id": project,
            }
            for tid, project in (
                (own_a, uuid.UUID(_PROJECT_ID)),
                (other, uuid.UUID(other_project)),
                (own_b, uuid.UUID(_PROJECT_ID)),
                (unowned, None),
            )
        ]
        mock_queryset = MagicMock()
        mock_queryset.values.return_value = trace_rows
        mock_reader = MagicMock()
        mock_reader.per_trace_root_span_start_times.return_value = {}
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=mock_reader,
            ),
            patch(
                "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id",
                return_value=set(),
            ) as lookup,
        ):
            _get_transcripts_from_session_query(mock_queryset)

        calls = sorted((c.args[0], sorted(c.args[1])) for c in lookup.call_args_list)
        assert calls == [
            (_PROJECT_ID, sorted([str(own_a), str(own_b)])),
            (other_project, [str(other)]),
        ]


# A vapi call payload as the collector stores it: a JSON string in the CH
# spans row's ``attrs_string`` (dev: every conversation span since July).
_VAPI_RAW_LOG = {
    "id": "call-1",
    "assistantId": "asst-1",
    "type": "inboundPhoneCall",
    "phoneCallProvider": "twilio",
    "phoneNumber": {"number": "+15550100001"},
    "assistant": {
        "id": "asst-1",
        "model": {"model": "gpt-4o", "messages": []},
    },
    "messages": [
        {"role": "system", "message": "You are a clinic receptionist."},
        {"role": "bot", "message": "Hello, how can I help?"},
        {"role": "user", "message": "When do you open?"},
        {"role": "bot", "message": "We open at nine."},
    ],
}


def _ch_conversation_span(raw_log_json: str) -> CHSpan:
    return CHSpan(
        id="0d54f84ac36455d6",
        project_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        parent_span_id="",
        name="call",
        observation_type="conversation",
        operation_name="",
        start_time=datetime(2026, 9, 22, 16, 27, 36),
        end_time=None,
        latency_ms=0,
        model="",
        provider="openai",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=0.0,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="",
        output="",
        tags="[]",
        span_events="",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
        attrs_string={"raw_log": raw_log_json, "gen_ai.system": "vapi"},
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("observation_type", "expected"), [("conversation", True), ("llm", False)]
)
def test_voice_detection_reads_no_span_content(observation_type, expected):
    span = replace(_ch_conversation_span("{}"), observation_type=observation_type)
    store = _SpanStore(span)
    trace_query = MagicMock()
    trace_query.values_list.return_value = [(span.trace_id, span.project_id)]

    with patch("tracer.services.clickhouse.v2.get_reader", return_value=store):
        assert _is_voice_trace_query(trace_query) is expected

    # The scalar read is the only one: no input, output or attributes.
    assert store.reads == [("scalars", [span.trace_id])]


@pytest.mark.unit
class TestVoiceRawLogFromClickHouse:
    """Replay reads conversation spans from ClickHouse, where ``raw_log`` is a
    JSON string, not the dict the PG-era readers expected."""

    def _read_first_span_config(self, span):
        mock_reader = MagicMock()
        mock_reader.list_by_trace.return_value = [span]
        mock_reader.__enter__ = lambda s: s
        mock_reader.__exit__ = MagicMock(return_value=False)
        trace_query = MagicMock()
        trace_query.values_list.return_value.first.return_value = (
            span.trace_id,
            span.project_id,
        )

        with patch(
            "tracer.services.clickhouse.v2.get_reader", return_value=mock_reader
        ):
            config = _extract_voice_trace_original_config(trace_query)
        # The span read is pinned to the trace's own project.
        mock_reader.list_by_trace.assert_called_once_with(
            span.trace_id, project_id=str(span.project_id)
        )
        return config

    def test_original_config_reads_a_json_string_raw_log(self):
        span = _ch_conversation_span(json.dumps(_VAPI_RAW_LOG))

        config = self._read_first_span_config(span)

        assert config is not None
        assert config["assistant_id"] == "asst-1"
        assert config["inbound"] is True
        assert config["description"] == "You are a clinic receptionist."
        assert config["first_message"] == "Hello, how can I help?"
        assert config["contact_number"] == "+15550100001"
        assert config["model"] == "gpt-4o"

    def test_a_redacted_caller_number_is_no_contact_number(self):
        # A redacting project stores the caller's number as a token; with no
        # phoneNumber object there is no number to replay.
        raw_log = {
            key: value for key, value in _VAPI_RAW_LOG.items() if key != "phoneNumber"
        }
        raw_log["customer"] = {"number": "<PHONE_NUMBER>"}
        span = _ch_conversation_span(json.dumps(raw_log))

        config = self._read_first_span_config(span)

        assert config is not None
        assert config["contact_number"] == ""

    def test_unparseable_raw_log_has_no_config(self):
        span = _ch_conversation_span("{not json")

        assert self._read_first_span_config(span) is None

    def test_transcripts_fall_back_to_a_json_string_raw_log(self):
        # No provider_transcript / flattened transcript keys on the span: the
        # turns only exist in raw_log.messages.
        span = _ch_conversation_span(json.dumps(_VAPI_RAW_LOG))

        transcripts = _extract_transcripts_from_spans([_chspan_to_legacy_dict(span)])

        assert transcripts == {
            span.trace_id: [
                {"input": "When do you open?", "output": "We open at nine."}
            ]
        }


@pytest.mark.unit
class TestCreateScenario:
    """Tests for create_scenario function."""

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_creates_scenario_with_correct_fields(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should create scenario with correct field values."""
        mock_project = MagicMock()
        mock_project.id = uuid.uuid4()
        mock_project.organization = MagicMock()
        mock_project.workspace = MagicMock()

        mock_agent_def = MagicMock()
        mock_agent_def.agent_name = "Test Agent"
        mock_generate_prompt.return_value = "Generated simulator prompt"

        mock_scenario = MagicMock()
        mock_sim_agent = MagicMock()
        mock_simulator_agent.objects.create.return_value = mock_sim_agent
        mock_scenarios.objects.create.return_value = mock_scenario

        result = create_scenario(
            mock_project,
            mock_agent_def,
            "Test Scenario",
            "Scenario description",
        )

        assert result == mock_scenario
        mock_scenarios.objects.create.assert_called_once()

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert call_kwargs["name"] == "Test Scenario"
        assert call_kwargs["description"] == "Scenario description"
        assert call_kwargs["source"] == "Session Replay"
        assert call_kwargs["organization"] == mock_project.organization
        assert call_kwargs["workspace"] == mock_project.workspace
        assert call_kwargs["agent_definition"] == mock_agent_def
        assert call_kwargs["simulator_agent"] == mock_sim_agent

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_sets_processing_status(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should set status to PROCESSING."""
        mock_project = MagicMock()
        mock_agent_def = MagicMock()
        mock_generate_prompt.return_value = "Generated simulator prompt"

        create_scenario(mock_project, mock_agent_def, "Name", "Desc")

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert call_kwargs["status"] == StatusType.PROCESSING.value

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_sets_graph_scenario_type(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should set scenario_type to GRAPH."""
        mock_project = MagicMock()
        mock_agent_def = MagicMock()
        mock_generate_prompt.return_value = "Generated simulator prompt"

        mock_scenarios.ScenarioTypes.GRAPH = "graph"

        create_scenario(mock_project, mock_agent_def, "Name", "Desc")

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert call_kwargs["scenario_type"] == mock_scenarios.ScenarioTypes.GRAPH

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_includes_project_id_in_metadata(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should include project_id in metadata."""
        mock_project = MagicMock()
        mock_project.id = uuid.uuid4()
        mock_agent_def = MagicMock()
        mock_generate_prompt.return_value = "Generated simulator prompt"

        create_scenario(mock_project, mock_agent_def, "Name", "Desc")

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert call_kwargs["metadata"]["project_id"] == str(mock_project.id)
        assert call_kwargs["metadata"]["created_from"] == "replay_session"

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_uses_fallback_description_when_empty(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should use fallback description when agent_description is empty."""
        mock_project = MagicMock()
        mock_agent_def = MagicMock()
        mock_agent_def.agent_name = "My Agent"
        mock_generate_prompt.return_value = "Generated simulator prompt"

        create_scenario(mock_project, mock_agent_def, "Name", "")

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert (
            "Generated from replay session for My Agent" in call_kwargs["description"]
        )

    @patch("tracer.utils.replay_session.generate_simulator_agent_prompt")
    @patch("tracer.utils.replay_session.SimulatorAgent")
    @patch("tracer.utils.replay_session.Scenarios")
    def test_uses_provided_description(
        self, mock_scenarios, mock_simulator_agent, mock_generate_prompt
    ):
        """Should use provided description when not empty."""
        mock_project = MagicMock()
        mock_agent_def = MagicMock()
        mock_generate_prompt.return_value = "Generated simulator prompt"

        create_scenario(mock_project, mock_agent_def, "Name", "Custom description")

        call_kwargs = mock_scenarios.objects.create.call_args[1]
        assert call_kwargs["description"] == "Custom description"


def _make_agent(project, observability_provider=None, name="Agent"):
    from simulate.models import AgentDefinition

    return AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="test agent",
        organization=project.organization,
        workspace=project.workspace,
        languages=["en"],
        observability_provider=observability_provider,
    )


@pytest.mark.django_db
class TestResolveAgentDefinitionForProject:
    def test_existing_replay_session_returns_agent(self, project):
        from tracer.models.replay_session import ReplaySession, ReplayType
        from tracer.utils.replay_session import (
            _resolve_agent_definition_for_project,
        )

        agent = _make_agent(project, name="ReplayAgent")
        ReplaySession.objects.create(
            project=project,
            replay_type=ReplayType.SESSION,
            agent_definition=agent,
        )

        assert _resolve_agent_definition_for_project(project) == (agent, True)

    def test_empty_and_no_providers_returns_none(self, project):
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        result = _resolve_agent_definition_for_project(project)
        assert result == (None, False)

    def test_empty_replay_sessions_returns_latest_updated_provider_agent(self, project):
        from datetime import UTC, datetime, timedelta

        from simulate.models import AgentDefinition
        from tracer.models.observability_provider import (
            ObservabilityProvider,
            ProviderChoices,
        )
        from tracer.utils.replay_session import (
            _resolve_agent_definition_for_project,
        )

        # observability_provider is OneToOne, so each agent needs its own provider.
        prov_old = ObservabilityProvider.objects.create(
            project=project,
            provider=ProviderChoices.VAPI,
            organization=project.organization,
            workspace=project.workspace,
        )
        prov_new = ObservabilityProvider.objects.create(
            project=project,
            provider=ProviderChoices.RETELL,
            organization=project.organization,
            workspace=project.workspace,
        )
        old_agent = _make_agent(project, observability_provider=prov_old, name="Old")
        new_agent = _make_agent(project, observability_provider=prov_new, name="New")
        # Ties break by -updated_at: the agent created first but updated last
        # wins, so neither created_at nor insertion order explains a pass.
        now = datetime(2026, 6, 23, tzinfo=UTC)
        AgentDefinition.objects.filter(id=old_agent.id).update(
            created_at=now - timedelta(days=1), updated_at=now
        )
        AgentDefinition.objects.filter(id=new_agent.id).update(
            created_at=now, updated_at=now - timedelta(days=1)
        )

        assert _resolve_agent_definition_for_project(project) == (old_agent, True)

    def test_production_project_link_returns_agent_read_only(self, project):
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        agent = _linked(
            project.organization,
            project.workspace,
            "Linked",
            production_project=project,
        )

        assert _resolve_agent_definition_for_project(project) == (agent, False)

    def test_production_link_beats_prior_replay_session(self, project):
        from tracer.models.replay_session import ReplaySession, ReplayType
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        stray = _make_agent(project, name="Stray")
        ReplaySession.objects.create(
            project=project, replay_type=ReplayType.SESSION, agent_definition=stray
        )
        agent = _linked(
            project.organization,
            project.workspace,
            "Linked",
            production_project=project,
        )

        assert _resolve_agent_definition_for_project(project) == (agent, False)

    def test_disabled_provider_ignored(self, project):
        from tracer.tests.test_project_agent_link import _make_provider
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        provider = _make_provider(
            project.organization, project.workspace, project, enabled=False
        )
        _make_agent(project, observability_provider=provider)

        assert _resolve_agent_definition_for_project(project) == (None, False)

    def test_code_agent_export_project_not_linked(self, project):
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.tests.test_project_agent_link import _make_provider
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        provider = _make_provider(project.organization, project.workspace, project)
        _linked(
            project.organization,
            project.workspace,
            "Code",
            observability_provider=provider,
            agent_kind="source",
        )

        assert _resolve_agent_definition_for_project(project) == (None, False)

    @pytest.mark.parametrize("stray_session", [False, True])
    def test_hosted_agent_with_live_provider_updates_unless_stray(
        self, project, stray_session
    ):
        from tracer.models.replay_session import ReplaySession, ReplayType
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.tests.test_project_agent_link import _make_provider
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        if stray_session:
            ReplaySession.objects.create(
                project=project,
                replay_type=ReplayType.SESSION,
                agent_definition=_make_agent(project, name="Stray"),
            )
        provider = _make_provider(project.organization, project.workspace, project)
        agent = _linked(
            project.organization,
            project.workspace,
            "Hosted",
            production_project=project,
            observability_provider=provider,
        )

        assert _resolve_agent_definition_for_project(project) == (
            agent,
            not stray_session,
        )

    @pytest.mark.parametrize("provider_state", ["other-project", "disabled"])
    def test_production_link_with_provider_not_live_is_read_only(
        self, project, provider_state
    ):
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.tests.test_project_agent_link import (
            _make_project,
            _make_provider,
        )
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        org, ws = project.organization, project.workspace
        if provider_state == "other-project":
            provider = _make_provider(org, ws, _make_project(org, ws, "Other"))
        else:
            provider = _make_provider(org, ws, project, enabled=False)
        agent = _linked(
            org,
            ws,
            "Hosted",
            production_project=project,
            observability_provider=provider,
        )

        assert _resolve_agent_definition_for_project(project) == (agent, False)

    def test_provider_link_beats_prior_replay_session(self, project):
        from tracer.models.replay_session import ReplaySession, ReplayType
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.tests.test_project_agent_link import _make_provider
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        ReplaySession.objects.create(
            project=project,
            replay_type=ReplayType.SESSION,
            agent_definition=_make_agent(project, name="Stray"),
        )
        provider = _make_provider(project.organization, project.workspace, project)
        agent = _linked(
            project.organization,
            project.workspace,
            "Provider only",
            observability_provider=provider,
        )

        # The link wins, but it displaces the earlier replay agent: read only.
        assert _resolve_agent_definition_for_project(project) == (agent, False)

    @pytest.mark.parametrize("production", [False, True])
    @pytest.mark.parametrize("stray_session", [False, True])
    def test_sessions_on_the_linked_agent_do_not_change_editability(
        self, project, production, stray_session
    ):
        from tracer.models.replay_session import ReplaySession, ReplayType
        from tracer.tests.test_project_agent_link import _make_agent as _linked
        from tracer.tests.test_project_agent_link import _make_provider
        from tracer.utils.replay_session import _resolve_agent_definition_for_project

        if stray_session:
            ReplaySession.objects.create(
                project=project,
                replay_type=ReplayType.SESSION,
                agent_definition=_make_agent(project, name="Stray"),
            )
        provider = _make_provider(project.organization, project.workspace, project)
        agent = _linked(
            project.organization,
            project.workspace,
            "Hosted",
            production_project=project if production else None,
            observability_provider=provider,
        )
        before = _resolve_agent_definition_for_project(project)
        # A newer session pointing at the linked agent, as replay create stores.
        ReplaySession.objects.create(
            project=project, replay_type=ReplayType.SESSION, agent_definition=agent
        )

        assert before == (agent, not stray_session)
        assert _resolve_agent_definition_for_project(project) == before


def _project_list_linked_agent_id(project):
    from tracer.models.project import Project
    from tracer.queries.projects import annotate_linked_agent

    payload = (
        annotate_linked_agent(Project.no_workspace_objects.filter(pk=project.pk))
        .get()
        .linked_agent_payload
    )
    return payload["id"] if payload else None


def _link_case(project, case):
    """Set up one way an agent can be linked to ``project``."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import AgentDefinition
    from tracer.models.replay_session import ReplaySession, ReplayType
    from tracer.tests.test_project_agent_link import _make_agent as _linked
    from tracer.tests.test_project_agent_link import _make_provider

    org, ws = project.organization, project.workspace
    now = timezone.now()

    def provider():
        return _make_provider(org, ws, project)

    def touch(agent, minutes):
        AgentDefinition._base_manager.filter(pk=agent.pk).update(
            updated_at=now + timedelta(minutes=minutes)
        )

    if case in ("stray-production", "stray-provider"):
        ReplaySession.objects.create(
            project=project,
            replay_type=ReplayType.SESSION,
            agent_definition=_make_agent(project, name="Stray"),
        )
    if case in ("production-only", "stray-production"):
        _linked(org, ws, "Production", production_project=project)
    elif case in ("provider-only", "stray-provider"):
        _linked(org, ws, "Provider", observability_provider=provider())
    elif case == "code-agent-with-provider":
        hosted = _linked(org, ws, "Hosted", observability_provider=provider())
        code = _linked(
            org, ws, "Code", observability_provider=provider(), agent_kind="source"
        )
        touch(hosted, -5)
        touch(code, 5)
    elif case == "production-beats-provider":
        prod = _linked(org, ws, "Production", production_project=project)
        hosted = _linked(org, ws, "Hosted", observability_provider=provider())
        touch(prod, -5)
        touch(hosted, 5)
    elif case == "tie":
        first = _linked(org, ws, "First", production_project=project)
        second = _linked(org, ws, "Second", production_project=project)
        touch(first, 1)
        touch(second, 1)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "production-only",
        "provider-only",
        "code-agent-with-provider",
        "production-beats-provider",
        "tie",
        "stray-production",
        "stray-provider",
    ],
)
def test_replay_agent_matches_project_list_linked_agent(project, case):
    from tracer.utils.replay_session import _resolve_agent_definition_for_project

    _link_case(project, case)

    listed = _project_list_linked_agent_id(project)
    resolved, _ = _resolve_agent_definition_for_project(project)

    assert listed is not None
    assert str(resolved.id) == listed


@pytest.mark.django_db
class TestGetTranscriptsLimit:
    """DB-backed tests for newest-first session/trace narrowing in get_transcripts."""

    @staticmethod
    def _seed_sessions(project, *, count: int = 5):
        from datetime import UTC, datetime, timedelta

        from tracer.models.trace import Trace

        base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        sessions: list[uuid.UUID] = []
        traces_by_order: list[Trace] = []
        for s_idx in range(count):
            session_id = uuid.uuid4()
            sessions.append(session_id)
            for t_idx in range(2):
                trace = Trace.no_workspace_objects.create(
                    project=project,
                    session_id=session_id,
                    input=f"in-{s_idx}-{t_idx}",
                    output=f"out-{s_idx}-{t_idx}",
                )
                ts = base + timedelta(hours=s_idx * 10 + t_idx)
                Trace.no_workspace_objects.filter(id=trace.id).update(created_at=ts)
                traces_by_order.append(trace)
        return sessions, traces_by_order

    @staticmethod
    def _mock_reader():
        reader = MagicMock()
        reader.per_trace_root_span_start_times.return_value = {}
        reader.__enter__ = lambda s: s
        reader.__exit__ = MagicMock(return_value=False)
        return reader

    def test_session_and_trace_limit_returns_newest_and_none_returns_all(self, project):
        import json

        sim_lookup = (
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id"
        )
        sessions, traces = self._seed_sessions(project, count=5)
        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=self._mock_reader(),
            ),
            patch(sim_lookup, return_value=set()),
            patch(
                "tracer.utils.replay_session._is_voice_trace_query",
                return_value=False,
            ),
        ):
            session_limited = get_transcripts(
                str(project.id), "session", [], True, limit=2
            )
            trace_limited = get_transcripts(str(project.id), "trace", [], True, limit=2)
            unbounded = get_transcripts(
                str(project.id), "session", [], True, limit=None
            )

        assert session_limited is not None
        assert set(session_limited.keys()) == {str(sessions[-1]), str(sessions[-2])}
        for entry in session_limited.values():
            assert len(json.loads(entry["transcript"])) == 2

        assert trace_limited is not None
        assert set(trace_limited.keys()) == {str(traces[-1].id), str(traces[-2].id)}

        assert unbounded is not None
        assert len(unbounded) == 5

    def test_consolidated_session_reads_traces_under_every_id(self, project):
        """A PG trace keeps the session id it was ingested with: a picked
        session's traces under another id of its remap group are read too,
        under the picked id, and ranked as one session."""
        import json
        from datetime import UTC, datetime, timedelta

        from tracer.models.trace import Trace

        picked, alias, other = (str(uuid.uuid4()) for _ in range(3))
        base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        for sid, name, hours in (
            (picked, "p1", 0),
            (picked, "p2", 1),
            (other, "o1", 2),
            (alias, "a1", 3),
        ):
            trace = Trace.no_workspace_objects.create(
                project=project, session_id=sid, input=name, output=f"out-{name}"
            )
            Trace.no_workspace_objects.filter(id=trace.id).update(
                created_at=base + timedelta(hours=hours)
            )
        reader = self._mock_reader()
        reader.resolve_ids.return_value = (
            {picked: [picked], other: [other]},
            {picked: picked, alias: picked, other: other},
        )
        sim_lookup = (
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id"
        )
        with (
            patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
            patch(sim_lookup, return_value=set()),
            patch(
                "tracer.utils.replay_session._is_voice_trace_query",
                return_value=False,
            ),
        ):
            everything = get_transcripts(
                str(project.id), "session", [picked, other], False
            )
            newest = get_transcripts(
                str(project.id), "session", [picked, other], False, limit=1
            )

        reader.resolve_ids.assert_called_with("trace_session_id_remap", [picked, other])
        assert set(everything) == {picked, other}
        turns = json.loads(everything[picked]["transcript"])
        assert [t["input"] for t in turns] == ["p1", "p2", "a1"]
        assert set(newest) == {picked}
        assert len(json.loads(newest[picked]["transcript"])) == 3

    def test_voice_session_replay_narrows_by_trace_count(self, project):
        self._seed_sessions(project, count=5)
        seen_counts: list[int] = []

        def fake_load_voice_spans(trace_query):
            ids = list(trace_query.values_list("id", flat=True))
            seen_counts.append(len(ids))
            return [
                {"trace_id": str(tid), "audio_url": f"https://example.com/{tid}.wav"}
                for tid in ids
            ]

        with (
            patch(
                "tracer.utils.replay_session._is_voice_trace_query",
                return_value=True,
            ),
            patch(
                "tracer.utils.replay_session._load_voice_conversation_spans",
                side_effect=fake_load_voice_spans,
            ),
            patch(
                "tracer.utils.replay_session._extract_recording_urls_from_spans",
                side_effect=lambda spans: {
                    s["trace_id"]: s["audio_url"] for s in spans
                },
            ),
        ):
            result = get_transcripts(str(project.id), "session", [], True, limit=2)

        assert seen_counts == [2]
        assert result is not None
        assert len(result) == 2

    def test_hard_cap_max_replay_transcripts_enforced(self, project):
        sim_lookup = (
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id"
        )
        sessions, traces = self._seed_sessions(project, count=5)
        with (
            patch("tracer.utils.replay_session.MAX_REPLAY_TRANSCRIPTS", 3),
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=self._mock_reader(),
            ),
            patch(sim_lookup, return_value=set()),
            patch(
                "tracer.utils.replay_session._is_voice_trace_query",
                return_value=False,
            ),
        ):
            session_capped = get_transcripts(
                str(project.id), "session", [], True, limit=1000
            )
            trace_capped = get_transcripts(
                str(project.id), "trace", [], True, limit=1000
            )

        assert session_capped is not None
        assert set(session_capped.keys()) == {
            str(sessions[-1]),
            str(sessions[-2]),
            str(sessions[-3]),
        }
        assert trace_capped is not None
        assert set(trace_capped.keys()) == {
            str(traces[-1].id),
            str(traces[-2].id),
            str(traces[-3].id),
        }


def _hour(hours: int) -> datetime:
    """A naive UTC time, as the ClickHouse driver returns it."""
    return datetime(2026, 1, 1 + hours // 24, hours % 24)


def _new_id() -> str:
    return str(uuid.uuid4())


@pytest.mark.django_db
class TestGetTranscriptsAcrossStores:
    """Picked ids whose traces are in ClickHouse, in Postgres, or in both."""

    @staticmethod
    def _span(project, trace_id, hours, text="", **changes) -> CHSpan:
        fields = {
            "id": uuid.uuid4().hex[:16],
            "project_id": str(project.id),
            "trace_id": trace_id,
            "start_time": _hour(hours),
            "observation_type": "llm",
            "input": text,
            "output": json.dumps({"reply": text}),
            **changes,
        }
        return replace(_ch_conversation_span("{}"), **fields)

    @staticmethod
    def _pg_trace(project, session_id, hours, text) -> str:
        from datetime import UTC

        from tracer.models.trace import Trace

        trace = Trace.no_workspace_objects.create(
            project=project, session_id=session_id, input=text, output=f"out-{text}"
        )
        Trace.no_workspace_objects.filter(id=trace.id).update(
            created_at=_hour(hours).replace(tzinfo=UTC)
        )
        return str(trace.id)

    @staticmethod
    def _replay(store, project, replay_type, ids, select_all=False, limit=None):
        sim_lookup = (
            "tracer.utils.replay_session.trace_ids_with_simulator_call_execution_id"
        )
        with (
            patch("tracer.services.clickhouse.v2.get_reader", return_value=store),
            patch(sim_lookup, return_value=set()),
        ):
            return get_transcripts(
                str(project.id), replay_type, ids, select_all, limit=limit, aliases={}
            )

    def test_clickhouse_only_session_uses_all_turns(self, project):
        session, first, second = _new_id(), _new_id(), _new_id()
        store = _SpanStore(
            self._span(project, second, 2, "two", trace_session_id=session),
            self._span(project, first, 1, "one", trace_session_id=session),
        )

        result = self._replay(store, project, "session", [session])

        assert set(result) == {session}
        assert result[session]["replay_type"] == "session"
        assert json.loads(result[session]["transcript"]) == [
            {"input": "one", "output": {"reply": "one"}},
            {"input": "two", "output": {"reply": "two"}},
        ]

    def test_clickhouse_only_trace_uses_its_root_span(self, project):
        trace_id = _new_id()
        store = _SpanStore(
            self._span(project, trace_id, 1, "root"),
            self._span(project, trace_id, 0, "child", parent_span_id="root-id"),
        )

        result = self._replay(store, project, "trace", [trace_id])

        assert set(result) == {trace_id}
        turns = json.loads(result[trace_id]["transcript"])
        assert [turn["input"] for turn in turns] == ["root"]

    def test_session_in_both_stores_has_each_turn_once_in_time_order(self, project):
        session, before, after = _new_id(), _new_id(), _new_id()
        stored = self._pg_trace(project, session, 5, "stored")
        store = _SpanStore(
            self._span(project, after, 6, "after", trace_session_id=session),
            self._span(project, stored, 5, "mirrored", trace_session_id=session),
            self._span(project, before, 4, "before", trace_session_id=session),
        )

        result = self._replay(store, project, "session", [session], limit=20)

        turns = json.loads(result[session]["transcript"])
        assert [turn["input"] for turn in turns] == ["before", "stored", "after"]

    @pytest.mark.parametrize(("limit", "kept"), [(20, 20), (1000, 50)])
    def test_limit_counts_the_newest_sessions_of_both_stores(
        self, project, limit, kept
    ):
        sessions, spans, ch_traces = [], [], {}
        for hours in range(60):
            session = _new_id()
            sessions.append(session)
            if hours % 2:
                self._pg_trace(project, session, hours, "stored")
                continue
            ch_traces[session] = _new_id()
            spans.append(
                self._span(
                    project, ch_traces[session], hours, "ch", trace_session_id=session
                )
            )
        store = _SpanStore(*spans)

        result = self._replay(store, project, "session", sessions, limit=limit)

        newest = sessions[-kept:]
        assert set(result) == set(newest)
        # Content is read for the kept sessions alone.
        content = [set(ids) for method, ids in store.reads if method == "roots"]
        assert content == [{ch_traces[s] for s in newest if s in ch_traces}]

    def test_limit_counts_the_newest_traces_of_both_stores(self, project):
        old, new = _new_id(), _new_id()
        old_stored = self._pg_trace(project, None, 0, "old stored")
        new_stored = self._pg_trace(project, None, 3, "new stored")
        store = _SpanStore(
            self._span(project, old, 1, "old"), self._span(project, new, 2, "new")
        )
        picks = [old, new, old_stored, new_stored]

        result = self._replay(store, project, "trace", picks, limit=2)

        assert set(result) == {new_stored, new}

    @pytest.mark.parametrize("replay_type", ["session", "trace"])
    def test_every_voice_call_is_kept_under_its_own_trace(self, project, replay_type):
        from tracer.utils.otel import ConversationAttributes

        recording = (
            f"{ConversationAttributes.CONVERSATION_RECORDING}"
            f".{ConversationAttributes.MONO_COMBINED}"
        )
        url = "https://example.com/call.wav"
        session, oldest, spoken, recorded = (_new_id() for _ in range(4))
        call = {"trace_session_id": session, "observation_type": "conversation"}
        raw_log = {"raw_log": json.dumps(_VAPI_RAW_LOG)}
        store = _SpanStore(
            self._span(project, oldest, 0, attrs_string=raw_log, **call),
            self._span(project, spoken, 1, attrs_string=raw_log, **call),
            self._span(project, recorded, 2, attrs_string={recording: url}, **call),
        )
        picks = [session] if replay_type == "session" else [oldest, spoken, recorded]

        result = self._replay(store, project, replay_type, picks, limit=2)

        assert set(result) == {spoken, recorded}
        assert result[recorded] == {"replay_type": replay_type, "audio_url": url}
        assert json.loads(result[spoken]["transcript"]) == [
            {"input": "When do you open?", "output": "We open at nine."}
        ]
        # Full spans are read for the kept calls alone.
        full = [set(ids) for method, ids in store.reads if method == "spans"]
        assert full == [{spoken, recorded}]

    def test_reads_stay_in_the_replayed_project(self, project):
        session, trace_id, foreign = _new_id(), _new_id(), _new_id()
        other = {"project_id": _new_id(), "trace_session_id": session}
        store = _SpanStore(
            self._span(project, trace_id, 1, "mine", trace_session_id=session),
            self._span(project, trace_id, 0, "same trace id", **other),
            self._span(project, foreign, 2, "same session id", **other),
        )

        by_session = self._replay(store, project, "session", [session])
        by_trace = self._replay(store, project, "trace", [trace_id, foreign])

        assert set(by_session) == {session}
        assert set(by_trace) == {trace_id}
        for entry in (by_session[session], by_trace[trace_id]):
            turns = json.loads(entry["transcript"])
            assert [turn["input"] for turn in turns] == ["mine"]

    @pytest.mark.parametrize("replay_type", ["session", "trace"])
    def test_picks_without_a_transcript_are_refused(self, project, replay_type):
        with pytest.raises(ValidationError, match="No transcripts were found"):
            self._replay(_SpanStore(), project, replay_type, [_new_id()], limit=20)

    def test_select_all_does_not_read_the_rows_left_out(self, project):
        left_out = _new_id()
        store = _SpanStore(self._span(project, left_out, 1, "left out"))

        result = self._replay(store, project, "trace", [left_out], select_all=True)

        assert result is None
        assert store.reads == []

    @pytest.mark.parametrize(
        "method",
        [
            "session_trace_ids_map",
            "per_trace_root_span_start_times",
            "scalar_metrics_by_trace_ids",
            "roots_by_trace_ids",
        ],
    )
    def test_a_failed_clickhouse_read_raises(self, project, method):
        session = _new_id()
        self._pg_trace(project, session, 0, "stored")
        store = _SpanStore(
            self._span(project, _new_id(), 1, "ch", trace_session_id=session)
        )

        with (
            patch.object(store, method, side_effect=ConnectionError("unreachable")),
            pytest.raises(ConnectionError),
        ):
            self._replay(store, project, "session", [session], limit=20)

    def test_suggestions_recognise_a_clickhouse_only_voice_call(self, project):
        trace_id = _new_id()
        store = _SpanStore(
            self._span(project, trace_id, 1, observation_type="conversation")
        )

        with patch("tracer.services.clickhouse.v2.get_reader", return_value=store):
            _, suggestions, _ = get_agent_suggestions(
                project, "trace", [trace_id], False
            )

        assert suggestions["agent_type"] == "voice"


@pytest.mark.unit
class TestResolveReplaySessionIds:
    """A select-all resolves through the shared session resolver."""

    def test_returns_resolver_ids_as_strings_with_cap_and_no_workspace(self):
        from model_hub.services.bulk_selection import ResolveResult
        from tracer.utils.replay_session import (
            MAX_REPLAY_SELECT_ALL_SESSIONS,
            resolve_replay_session_ids,
        )

        project = MagicMock(id=uuid.uuid4())
        user = MagicMock()
        found = [uuid.uuid4(), uuid.uuid4()]
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": ["2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"],
                },
            }
        ]
        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_session_ids",
            return_value=ResolveResult(ids=found, total_matching=2, truncated=False),
        ) as resolver:
            ids = resolve_replay_session_ids(
                project=project, filters=filters, exclude_ids=["x"], user=user
            )

        assert ids == [str(one) for one in found]
        kwargs = resolver.call_args.kwargs
        assert kwargs["project_id"] == project.id
        assert kwargs["filters"] == filters
        assert kwargs["exclude_ids"] == ["x"]
        assert kwargs["organization"] is project.organization
        assert kwargs["workspace"] is None
        assert kwargs["cap"] == MAX_REPLAY_SELECT_ALL_SESSIONS
        assert kwargs["user"] is user
        assert kwargs["deadline"] is not None


@pytest.mark.unit
class TestSelectedCount:
    def test_counts_stored_ids(self):
        from tracer.serializers.replay_session import ReplaySessionResponseSerializer

        row = MagicMock(select_all=False, ids=["a", "b", "c"])
        assert ReplaySessionResponseSerializer().get_selected_count(row) == 3

    def test_is_unknown_for_a_legacy_select_all_row(self):
        from tracer.serializers.replay_session import ReplaySessionResponseSerializer

        row = MagicMock(select_all=True, ids=["excluded"])
        assert ReplaySessionResponseSerializer().get_selected_count(row) is None
