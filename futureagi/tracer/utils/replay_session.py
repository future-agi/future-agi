import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

import structlog
from django.conf import settings
from django.db.models import Max, QuerySet
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition
from simulate.models.agent_definition import AgentTypeChoices
from simulate.models.agent_version import AgentVersion
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from simulate.services.harness_agent_versions import environment_owned
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.production_project import linked_agents
from simulate.utils.session_comparison import (
    merge_span_attrs,
    parse_voice_span_transcripts,
)
from simulate.utils.test_execution_utils import generate_simulator_agent_prompt
from tracer.models.project import Project
from tracer.models.replay_session import ReplaySession
from tracer.models.trace import Trace
from tracer.services.clickhouse.span_attribute_lookups import (
    trace_ids_with_simulator_call_execution_id,
)
from tracer.utils.attribute_accessor import span_raw_log, vapi_customer
from tracer.utils.otel import ConversationAttributes
from tracer.utils.skill_files_read import stored_file_attributes
from tracer.utils.sql_queries import SQL_query_handler

if TYPE_CHECKING:
    from tracer.services.clickhouse.v2.span_reader import CHSpan

logger = structlog.get_logger(__name__)

# Fewer transcripts only means fewer intents: the fan-out spreads no_of_rows
# across however many intents there are.
MAX_REPLAY_TRANSCRIPTS = 50
MAX_REPLAY_TRANSCRIPT_CHARS = 20_000
# A session select-all resolves to at most the bulk-selection maximum.
MAX_REPLAY_SELECT_ALL_SESSIONS: int = getattr(
    settings, "BULK_SELECTION_MAX_CAP", 10_000
)
_REPLAY_SELECT_ALL_WALL_MS: int = getattr(
    settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000
)
# Traces (or picks) sampled to tell a voice selection from a text one.
_VOICE_SAMPLE = 10
# Trace ids bound into one ClickHouse statement.
_CLICKHOUSE_TRACE_BATCH = 1000


class _ClickHouseTrace(NamedTuple):
    """A picked trace found in ClickHouse, without its content."""

    trace_id: str
    # The picked session it belongs to; "" in a replay of traces.
    session_id: str
    started: datetime


def _as_aware_utc(value: datetime) -> datetime:
    """ClickHouse returns naive UTC times and Postgres aware ones."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _session_alias_map(
    replay_type: str,
    ids: list[str] | None = None,
    select_all: bool = False,
) -> dict[str, str]:
    """``{raw session id -> the stored id it belongs to}`` through the session
    remap, for a replay of picked sessions; empty otherwise.

    A PG trace keeps the session id it was ingested with, so a consolidated
    session's traces can sit under several ids while the selection stores one.
    """
    stored = [str(i) for i in ids or [] if i]
    if replay_type != "session" or select_all or not stored:
        return {}
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        askers, aliases = reader.resolve_ids("trace_session_id_remap", stored)
    return {raw: askers[survivor][0] for raw, survivor in aliases.items()}


def _build_trace_query(
    project_id: str,
    replay_type: str,
    ids: Optional[list[str]] = None,
    select_all: bool = False,
    aliases: dict[str, str] | None = None,
) -> QuerySet:
    """
    Build base Trace queryset based on replay parameters.

    Args:
        project_id: The project UUID
        replay_type: "session" or "trace"
        ids: List of session/trace IDs (depending on replay_type)
        select_all: If True, fetch all for the replay_type
        aliases: ``_session_alias_map`` of a session replay, when the caller
            already has it; resolved here otherwise. Its raw ids are read too.

    Returns:
        Trace queryset
    """
    base_query = Trace.objects.filter(project_id=project_id)

    if replay_type == "session":
        if select_all:
            query = base_query.filter(session_id__isnull=False)
            return query
        if aliases is None:
            aliases = _session_alias_map(replay_type, ids, select_all)
        return base_query.filter(session_id__in=[*(ids or []), *aliases])
    elif replay_type == "trace":
        if select_all:
            return base_query
        return base_query.filter(id__in=ids or [])
    else:
        raise ValueError(f"Invalid replay type: {replay_type}")


def get_system_prompt(
    project_id: str,
    replay_type: str,
    ids: Optional[list[str]] = None,
    select_all: bool = False,
) -> Optional[str]:
    """
    Extract the system prompt from spans based on replay parameters.

    Args:
        project_id: The project UUID
        replay_type: "session" or "trace"
        ids: List of session/trace IDs (depending on replay_type)
        select_all: If True, fetch all for the replay_type

    Returns the first system prompt found, or None if not found.
    """
    trace_query = _build_trace_query(project_id, replay_type, ids, select_all)

    trace_ids = list(trace_query.values_list("id", flat=True))

    if not trace_ids:
        logger.warning("No traces found for project", project_id=project_id)
        return None

    prompt = SQL_query_handler.get_system_prompt_from_traces(
        project_id=project_id,
        trace_ids=trace_ids,
    )

    logger.info(
        "System prompt search completed",
        found=prompt is not None,
        project_id=project_id,
    )

    return prompt


def _resolve_agent_definition_for_project(
    project: Project,
    refuse_managed: bool = False,
) -> tuple[AgentDefinition | None, bool]:
    """The agent replay uses for ``project``, and whether replay may update it.

    The agent ``linked_agents`` ranks first wins (the same one the project list
    shows); a prior replay session's agent is used only when nothing is linked.
    Replay only updates an agent it reached the way it did before production
    links were honoured: a live provider link with no other agent ever attached
    to a replay session of the project. Production-only links, and links that
    displace another replay agent, are reused unchanged. Sessions already
    pointing at the linked agent are ignored, so attaching it does not flip the
    answer between create and generate-scenario.

    An agent an environment manages is never updated from here: where replay
    would otherwise update it, the answer is False, and with ``refuse_managed``
    it is refused with 409 managed_by_environment instead.
    """
    replay_sessions = ReplaySession.objects.filter(
        project=project,
        agent_definition__isnull=False,
        agent_definition__deleted=False,
    )
    linked = linked_agents(project.id, project.organization_id).first()
    agent: AgentDefinition | None
    if linked is not None:
        if not getattr(linked, "live_provider_link", False):
            return linked, False
        agent = linked
        may_update = not replay_sessions.exclude(agent_definition_id=linked.pk).exists()
    else:
        replay_session = replay_sessions.select_related("agent_definition").first()
        agent = replay_session.agent_definition if replay_session else None
        may_update = agent is not None
    if may_update and agent is not None and environment_owned(agent.pk):
        # An environment made this agent and decides its versions; a change from
        # here would rewrite it outside that environment.
        if refuse_managed:
            raise HostedHarnessError(
                "managed_by_environment",
                "An environment manages this agent; change it from there",
                status_code=409,
            )
        may_update = False
    return agent, may_update


def _get_next_replay_scenario_version(
    project: Project,
    agent_def: Optional[AgentDefinition],
) -> int:
    """
    Determine the next version number for a replay scenario.

    Counts existing replay scenarios for the agent definition (or project)
    and returns count + 1. This works regardless of the scenario name format.
    """
    query = Scenarios.objects.filter(
        organization=project.organization,
        metadata__created_from="replay_session",
    )
    if agent_def:
        query = query.filter(agent_definition=agent_def)
    else:
        query = query.filter(metadata__project_id=str(project.id))

    return query.count() + 1


def get_agent_suggestions(
    project: Project,
    replay_type: str,
    ids: list[str],
    select_all: bool,
) -> tuple[bool, dict, Optional[AgentDefinition]]:
    """
    Get agent definition suggestions for creating a replay session.

    If an agent_definition already exists for the project (via existing replay sessions),
    returns its data. Otherwise, generates suggestions based on the system prompt from traces.

    Args:
        project: The Project instance
        replay_type: "session" or "trace"
        ids: List of session/trace IDs
        select_all: If True, fetch all for the replay_type

    Returns:
        Tuple of (exists: bool, suggestions: dict, agent_def: Optional[AgentDefinition])
    """
    now = datetime.now()
    date_suffix = now.strftime("%d_%m_%y")
    agent_name = f"{project.name}_replay_agent_{date_suffix}"

    agent_def, may_update = _resolve_agent_definition_for_project(project)
    version_num = _get_next_replay_scenario_version(project, agent_def)
    scenario_name = f"{project.name}_replay_{date_suffix}_v{version_num}"

    if agent_def:
        version_name = (
            agent_def.latest_version.version_name if agent_def.latest_version else None
        )

        return (
            True,
            {
                "agent_name": agent_def.agent_name,
                "agent_description": agent_def.description,
                "agent_type": agent_def.agent_type,
                "scenario_name": scenario_name,
                "version_name": version_name,
                # False when replay will not update the agent: the name and
                # description sent back are ignored, and an agent an
                # environment manages is refused at generate-scenario.
                "agent_editable": may_update,
            },
            agent_def,
        )

    # Generate defaults if no existing agent_def
    # Check if these are voice traces first
    project_id = str(project.id)
    trace_query = _build_trace_query(project_id, replay_type, ids, select_all)
    is_voice = _is_voice_trace_query(trace_query)
    if not is_voice:
        picks = ids[:_VOICE_SAMPLE]
        sampled = _clickhouse_traces(project_id, replay_type, picks, select_all)
        is_voice = _has_conversation_span(project_id, sampled)

    if is_voice:
        # Extract the original Vapi/Retell config from the trace
        original_config = _extract_voice_trace_original_config(trace_query)

        # The voice system prompt lives on the external provider (Vapi/Retell)
        # and is reachable via assistant_id on the AgentDefinition — don't
        # duplicate it into agent_description.
        return (
            False,
            {
                "agent_name": agent_name,
                "agent_description": "",
                "agent_type": "voice",
                "scenario_name": scenario_name,
                "version_name": None,
                "original_voice_config": original_config,
                "agent_editable": True,
            },
            None,
        )

    # Text agent system prompt is captured on AgentVersion.configuration_snapshot
    # at version-create time, so don't copy it into agent_description here.
    return (
        False,
        {
            "agent_name": agent_name,
            "agent_description": "",
            "agent_type": "text",
            "scenario_name": scenario_name,
            "version_name": None,
            "agent_editable": True,
        },
        None,
    )


def resolve_replay_session_ids(
    project: Project,
    filters: list[dict],
    exclude_ids: list[str],
    user,
) -> list[str]:
    """The sessions a select-all replays: what the grid's filter matches in
    ``project`` now, minus the rows left out. A selection that is empty, over
    the cap or not fully readable is refused."""
    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
        resolve_filtered_session_ids,
    )
    from tracer.services.clickhouse.read_budget import (
        ReadDeadline,
        ReadDeadlineExceeded,
    )

    try:
        found = resolve_filtered_session_ids(
            project_id=project.id,
            filters=filters,
            exclude_ids=exclude_ids,
            organization=project.organization,
            # The project is already scope-checked by the request serializer.
            workspace=None,
            cap=MAX_REPLAY_SELECT_ALL_SESSIONS,
            user=user,
            deadline=ReadDeadline.start(_REPLAY_SELECT_ALL_WALL_MS),
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    except (
        BulkSelectionReadIncomplete,
        BulkSelectionAmbiguousIdentity,
        ReadDeadlineExceeded,
    ) as exc:
        logger.warning(
            "replay_select_all_resolve_incomplete",
            project_id=str(project.id),
            error=type(exc).__name__,
        )
        raise ValidationError(
            "The selection could not be read completely. Narrow the filters or "
            "the time range and try again."
        ) from exc

    if found.truncated:
        raise ValidationError(
            f"A replay takes up to {MAX_REPLAY_SELECT_ALL_SESSIONS:,} sessions. "
            "Narrow the filters."
        )
    if not found.ids:
        raise ValidationError("No sessions match this selection.")
    return [str(one) for one in found.ids]


def _update_agent_definition(
    agent_def: AgentDefinition,
    agent_name: str,
    agent_description: str,
    agent_type: str,
    voice_config: dict | None = None,
) -> None:
    """Update agent definition fields if any have changed.
    Creates a new version only when something actually changed. Callers only
    pass an agent ``_resolve_agent_definition_for_project`` allowed to update.
    """
    desired = {
        "agent_name": agent_name,
        "description": agent_description,
        "agent_type": agent_type,
    }
    if voice_config:
        voice_fields = {
            "assistant_id": voice_config.get("assistant_id", ""),
            "provider": voice_config.get("provider", "vapi"),
            "contact_number": voice_config.get("contact_number", ""),
            "model": voice_config.get("model", ""),
        }
        # Only include voice fields that have a non-empty new value
        desired.update({k: v for k, v in voice_fields.items() if v})

    updates = {k: v for k, v in desired.items() if getattr(agent_def, k) != v}
    if not updates:
        return

    for field, value in updates.items():
        setattr(agent_def, field, value)
    agent_def.save(update_fields=list(updates.keys()))

    agent_def.create_version(
        description=agent_description,
        commit_message="Updated from replay session",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


def get_or_create_agent_definition(
    project: Project,
    agent_name: str,
    agent_description: str = "",
    agent_type: str = "text",
    original_voice_config: dict | None = None,
) -> AgentDefinition:
    """Get existing agent definition for the project or create a new one.

    For voice replay, original_voice_config preserves the Vapi/Retell config
    from the original trace so the replay uses the same settings.
    """
    is_voice = original_voice_config and agent_type == AgentTypeChoices.VOICE

    existing, may_update = _resolve_agent_definition_for_project(
        project, refuse_managed=True
    )
    if existing and not may_update:
        return existing
    if existing:
        _update_agent_definition(
            agent_def=existing,
            agent_name=agent_name,
            agent_description=agent_description,
            agent_type=agent_type,
            voice_config=original_voice_config if is_voice else None,
        )
        return existing

    # New agent definition
    create_kwargs = dict(
        agent_name=agent_name,
        description=agent_description,
        agent_type=agent_type,
        inbound=True,
        organization=project.organization,
        workspace=project.workspace,
        languages=["en"],
    )
    if is_voice:
        create_kwargs.update(
            assistant_id=original_voice_config.get("assistant_id", ""),
            provider=original_voice_config.get("provider", "vapi"),
            contact_number=original_voice_config.get("contact_number", ""),
            inbound=original_voice_config.get("inbound", True),
            model=original_voice_config.get("model", ""),
        )

    agent_def = AgentDefinition.objects.create(**create_kwargs)
    # create_version() calls create_snapshot() internally, which reads
    # the agent definition's current fields (api_key, assistant_id, etc.)
    # to build configuration_snapshot — no need to pass it explicitly.
    agent_def.create_version(
        description=agent_description,
        commit_message="Initial version from replay session",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    logger.info(
        "Created new agent definition",
        agent_definition_id=str(agent_def.id),
        project_id=str(project.id),
    )
    return agent_def


def link_agent_to_replay_session(
    replay_session_id: str,
    agent: AgentDefinition,
    organization,
) -> None:
    """
    Link an agent definition to a replay session.

    Args:
        replay_session_id: UUID of the replay session
        agent: The AgentDefinition instance to link
        organization: The organization for validation
    """

    replay_session = ReplaySession.objects.get(
        id=replay_session_id,
        project__organization=organization,
    )
    replay_session.agent_definition = agent
    replay_session.save(update_fields=["agent_definition"])

    logger.info(
        "Linked agent definition to replay session",
        agent_definition_id=str(agent.id),
        replay_session_id=str(replay_session_id),
    )


def _newest(
    trace_query: QuerySet,
    unit: str,
    limit: int,
    aliases: dict[str, str] | None = None,
) -> QuerySet:
    if unit == "session" and aliases:
        # Rank each session once, across every id its traces carry.
        per_id = (
            trace_query.values("session_id")
            .annotate(last=Max("created_at"))
            .order_by()
            .values_list("session_id", "last")
        )
        rows = [(str(sid), last) for sid, last in per_id]
        newest: dict[str, datetime] = {}
        for raw, last in rows:
            key = aliases.get(raw, raw)
            newest[key] = max(last, newest.get(key, last))
        kept = set(sorted(newest, key=newest.__getitem__, reverse=True)[:limit])
        return trace_query.filter(
            session_id__in=[raw for raw, _ in rows if aliases.get(raw, raw) in kept]
        )
    if unit == "session":
        keep = list(
            trace_query.values("session_id")
            .annotate(last=Max("created_at"))
            .order_by("-last")
            .values_list("session_id", flat=True)[:limit]
        )
        return trace_query.filter(session_id__in=keep)
    keep = list(
        trace_query.order_by("-created_at").values_list("id", flat=True)[:limit]
    )
    return trace_query.filter(id__in=keep)


def _newest_across_stores(
    trace_query: QuerySet,
    ch_traces: list[_ClickHouseTrace],
    unit: str,
    limit: int,
    aliases: dict[str, str],
) -> tuple[QuerySet, list[_ClickHouseTrace]]:
    """``_newest`` over the Postgres traces and the ones only ClickHouse holds,
    ranked together: ``limit`` counts the sessions or traces of both."""
    if not ch_traces:
        return _newest(trace_query, unit, limit, aliases), []

    if unit == "session":
        per_session = (
            trace_query.values("session_id")
            .annotate(last=Max("created_at"))
            .order_by()
            .values_list("session_id", "last")
        )
        rows = [(str(raw), last) for raw, last in per_session]
        ch_units = [trace.session_id for trace in ch_traces]
    else:
        per_trace = trace_query.order_by("-created_at").values_list("id", "created_at")
        rows = [(str(raw), last) for raw, last in per_trace[:limit]]
        ch_units = [trace.trace_id for trace in ch_traces]

    newest: dict[str, datetime] = {}
    for raw, last in rows:
        key = aliases.get(raw, raw)
        newest[key] = max(last, newest.get(key, last))
    for key, trace in zip(ch_units, ch_traces, strict=True):
        newest[key] = max(trace.started, newest.get(key, trace.started))
    kept = set(sorted(newest, key=newest.__getitem__, reverse=True)[:limit])

    kept_raw = [raw for raw, _ in rows if aliases.get(raw, raw) in kept]
    kept_ch = [
        trace for key, trace in zip(ch_units, ch_traces, strict=True) if key in kept
    ]
    if unit == "session":
        return trace_query.filter(session_id__in=kept_raw), kept_ch
    return trace_query.filter(id__in=kept_raw), kept_ch


def get_transcripts(
    project_id: str,
    replay_type: str,
    ids: Optional[list[str]] = None,
    select_all: bool = False,
    limit: int | None = None,
    aliases: dict[str, str] | None = None,
) -> Optional[dict[str, dict]]:
    """
    Get transcripts from sessions or traces as a dictionary keyed by session/trace ID.

    Picked ids are read from Postgres and from ClickHouse, which also holds the
    traces that collector ingestion never writes to Postgres. A failed read
    raises.

    Args:
        project_id: The project UUID
        replay_type: "session" or "trace"
        ids: List of session/trace IDs (depending on replay_type)
        select_all: If True, fetch all for the replay_type
        limit: Optional cap on the number of newest sessions/traces to include
        aliases: ``_session_alias_map`` of the replay, when the caller has it

    Returns:
        Dictionary with session/trace IDs as keys:
        {
            "<id>": {
                "replay_type": "session" or "trace",
                "transcript": "<JSON string of transcript>"
            }
        }
        A voice call is always keyed by its own trace ID, since one session can
        hold several calls, and has "audio_url" in place of "transcript" when
        it was recorded.
        Returns None if a select-all or an empty selection has no transcript.

    Raises:
        ValidationError: The picked ids have no transcript in either store.
    """
    if aliases is None:
        aliases = _session_alias_map(replay_type, ids, select_all)
    trace_query = _build_trace_query(
        project_id, replay_type, ids, select_all, aliases=aliases
    )

    # Ids and start times only: content is read for the kept traces alone.
    ch_traces = _clickhouse_traces(
        project_id, replay_type, ids, select_all, aliases=aliases, stored=trace_query
    )

    # Check if these are voice traces (have conversation-type spans)
    is_voice = _is_voice_trace_query(trace_query)
    if not is_voice:
        is_voice = _has_conversation_span(project_id, ch_traces)
    if limit is not None:
        unit = "trace" if is_voice else replay_type
        cap = min(limit, MAX_REPLAY_TRANSCRIPTS)
        trace_query, ch_traces = _newest_across_stores(
            trace_query, ch_traces, unit, cap, aliases
        )

    entries: dict[str, dict] = {}
    if is_voice:
        # Load conversation spans once and extract both recordings and transcripts
        voice_spans = _load_voice_conversation_spans(trace_query)
        voice_spans += _load_clickhouse_conversation_spans(project_id, ch_traces)
        for trace_id, url in _extract_recording_urls_from_spans(voice_spans).items():
            entries[trace_id] = {"replay_type": replay_type, "audio_url": url}
        # Fallback to the text transcript of each call without a recording
        unrecorded = [s for s in voice_spans if str(s["trace_id"]) not in entries]
        transcripts_map = _extract_transcripts_from_spans(unrecorded)
    elif replay_type == "session":
        ch_rows = _clickhouse_trace_rows(project_id, ch_traces)
        if ch_rows:
            rows = [*_session_trace_rows(trace_query), *ch_rows]
            transcripts_map = _transcripts_by_session(rows, aliases)
        else:
            transcripts_map = _get_transcripts_from_session_query(trace_query, aliases)
    elif replay_type == "trace":
        ch_rows = _clickhouse_trace_rows(project_id, ch_traces)
        transcripts_map = {
            **_get_transcripts_from_trace_query(trace_query),
            **_transcripts_by_trace(ch_rows),
        }
    else:
        raise ValueError(f"Invalid replay type: {replay_type}")

    if not transcripts_map and not entries:
        logger.warning("No transcripts found for project", project_id=project_id)
        # The ids of a select-all are the rows left out, not a selection.
        if ids and not select_all:
            raise ValidationError(
                "No transcripts were found for the selected conversations."
            )
        return None

    from simulate.temporal.activities.xl import _bound_eval_transcript

    for id_key, transcript in transcripts_map.items():
        entries[id_key] = {
            "replay_type": replay_type,
            "transcript": _bound_eval_transcript(
                json.dumps(transcript),
                max_chars=MAX_REPLAY_TRANSCRIPT_CHARS,
            ),
        }
    return entries


def _clickhouse_traces(
    project_id: str,
    replay_type: str,
    ids: list[str] | None,
    select_all: bool,
    aliases: dict[str, str] | None = None,
    stored: QuerySet | None = None,
) -> list[_ClickHouseTrace]:
    """The picked traces of ``project_id`` with a root span in ClickHouse,
    newest first; without the ones ``stored`` already holds, when given.

    Reads ids and start times only. A select-all reads nothing here: its
    ``ids`` are the rows left out.
    """
    picked = [str(i) for i in ids or [] if i]
    if select_all or not picked:
        return []
    from tracer.services.clickhouse.v2 import get_reader

    aliases = aliases or {}
    with get_reader() as reader:
        session_of: dict[str, str] = {}
        if replay_type == "session":
            by_session = reader.session_trace_ids_map(project_id, picked)
            for session_id, trace_ids in by_session.items():
                key = aliases.get(str(session_id), str(session_id))
                session_of.update((str(trace_id), key) for trace_id in trace_ids)
        else:
            session_of = dict.fromkeys(picked, "")
        if session_of and stored is not None:
            for trace_id in stored.values_list("id", flat=True):
                session_of.pop(str(trace_id), None)
        if not session_of:
            return []
        starts = reader.per_trace_root_span_start_times(
            list(session_of), project_ids=[project_id]
        )

    found = [
        _ClickHouseTrace(trace_id, session_id, _as_aware_utc(starts[trace_id]))
        for trace_id, session_id in session_of.items()
        if starts.get(trace_id) is not None
    ]
    return sorted(found, key=lambda trace: trace.started, reverse=True)


def _trace_id_batches(ch_traces: list[_ClickHouseTrace]) -> Iterator[list[str]]:
    trace_ids = [trace.trace_id for trace in ch_traces]
    for start in range(0, len(trace_ids), _CLICKHOUSE_TRACE_BATCH):
        yield trace_ids[start : start + _CLICKHOUSE_TRACE_BATCH]


def _has_conversation_span(project_id: str, ch_traces: list[_ClickHouseTrace]) -> bool:
    """Whether one of the newest ``ch_traces`` holds a voice conversation span.

    Samples like ``_is_voice_trace_query``, and reads no span content.
    """
    sampled = [trace.trace_id for trace in ch_traces[:_VOICE_SAMPLE]]
    if not sampled:
        return False
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        spans = reader.scalar_metrics_by_trace_ids(sampled, project_id=project_id)
    return any(span.observation_type == "conversation" for span in spans)


def _load_clickhouse_conversation_spans(
    project_id: str, ch_traces: list[_ClickHouseTrace]
) -> list[dict]:
    """``_load_voice_conversation_spans`` for traces only ClickHouse holds."""
    if not ch_traces:
        return []
    from tracer.services.clickhouse.v2 import get_reader

    found: list[dict] = []
    with get_reader() as reader:
        for batch in _trace_id_batches(ch_traces):
            spans = reader.list_by_trace_ids(batch, project_id=project_id)
            found.extend(
                _chspan_to_legacy_dict(span)
                for span in spans
                if span.observation_type == "conversation"
            )
    return found


def _json_or_text(value: str) -> Any:
    """A span's stored input or output: JSON text, or plain text as it is."""
    try:
        return json.loads(value) if value else None
    except ValueError:
        return value


def _clickhouse_trace_rows(
    project_id: str, ch_traces: list[_ClickHouseTrace]
) -> list[dict]:
    """Rows like the Postgres trace rows, for traces only ClickHouse holds.

    A trace's input and output are those of its earliest root span; the lean
    read keeps both.
    """
    if not ch_traces:
        return []
    from tracer.services.clickhouse.v2 import get_reader

    roots: dict[str, CHSpan] = {}
    with get_reader() as reader:
        for batch in _trace_id_batches(ch_traces):
            for span in reader.roots_by_trace_ids(batch, project_id=project_id):
                roots.setdefault(str(span.trace_id), span)

    return [
        {
            "id": trace.trace_id,
            "session_id": trace.session_id,
            "input": _json_or_text(roots[trace.trace_id].input),
            "output": _json_or_text(roots[trace.trace_id].output),
            "created_at": trace.started,
            "project_id": project_id,
        }
        for trace in ch_traces
        if trace.trace_id in roots
    ]


def _simulator_trace_ids(traces: list[dict]) -> set[str]:
    """Ids of the trace rows whose spans carry a simulator call execution id.

    Looked up per project, from each row's own ``project_id``: the same trace
    id can exist in another project, whose spans must not decide this row. A
    row without a project is not looked up.
    """
    by_project: dict[str, list[str]] = {}
    for t in traces:
        if t.get("project_id") is not None:
            by_project.setdefault(str(t["project_id"]), []).append(str(t["id"]))
    found: set[str] = set()
    for project_id, trace_ids in sorted(by_project.items()):
        found |= trace_ids_with_simulator_call_execution_id(project_id, trace_ids)
    return found


def _get_transcripts_from_trace_query(trace_query: QuerySet) -> dict[str, list[dict]]:
    """
    Get transcripts from a trace queryset.
    Each trace is treated as a separate conversation with one turn.

    Returns:
        Dictionary with trace IDs as keys and transcript lists as values.
    """
    # The has-key check used to run as a Django Exists() subquery against
    # ``span_attributes`` (PG JSONB). The 77 GB GIN that backed it was
    # dropped (see migration 0074); the lookup now goes to ClickHouse which
    # has the same data in its typed attribute maps.
    traces = list(trace_query.values("id", "input", "output", "project_id"))
    return _transcripts_by_trace(traces)


def _transcripts_by_trace(traces: list[dict]) -> dict[str, list[dict]]:
    """One turn per trace row, keyed by trace id."""
    if not traces:
        return {}

    # Pinned to the traces' own projects: the same trace id can exist in
    # another project. Rows without a project read nothing.
    simulator_trace_ids = _simulator_trace_ids(traces)

    return {
        str(t["id"]): [
            {
                "input": (
                    parse_trace_input_for_graph_chat_scenario(t["input"])
                    if str(t["id"]) in simulator_trace_ids
                    else t["input"]
                ),
                "output": t["output"],
            }
        ]
        for t in traces
    }


def _chspan_to_legacy_dict(span) -> dict:
    """Reconstruct the legacy ``{trace_id, span_attributes, eval_attributes}``
    dict shape from a ``CHSpan`` so existing ``merge_span_attrs`` callers
    keep working.

    ``span_attributes`` is the merge of the typed maps (attrs_string /
    attrs_number / attrs_bool) plus the overflow JSON ``attributes_extra``
    minus the four PG JSONField columns the adapter round-trips into the
    overflow (model_parameters / input_images / eval_input / eval_attributes
    — see ``tracer/services/clickhouse/v2/adapter.py:330``). Those four are
    pulled back out into their original positions.
    """
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    extra = CHSpanReader.attributes_extra_as_dict(span)
    # Defensive: attributes_extra_as_dict can yield a non-dict if the
    # underlying CH column is a raw String (schema 013) rather than typed
    # JSON. Treat anything that's not a dict as no overflow data.
    if not isinstance(extra, dict):
        extra = {}

    attrs: dict = {}
    attrs.update(span.attrs_string or {})
    attrs.update(span.attrs_number or {})
    attrs.update(span.attrs_bool or {})

    _ROUND_TRIP_COLS = (
        "model_parameters",
        "input_images",
        "eval_input",
        "eval_attributes",
    )
    for k, v in extra.items():
        if k not in _ROUND_TRIP_COLS:
            attrs[k] = v

    return {
        "trace_id": span.trace_id,
        "span_attributes": stored_file_attributes(attrs, ch_numbers=True),
        "eval_attributes": stored_file_attributes(extra.get("eval_attributes")),
    }


def _get_transcripts_from_session_query(
    trace_query: QuerySet, aliases: dict[str, str] | None = None
) -> dict[str, list[dict]]:
    """
    Get transcripts from a session-filtered trace queryset, ordered by root span start time.

    Returns:
        Dictionary with session IDs as keys (a raw id in ``aliases`` under the
        stored id it maps to) and transcript lists as values.
    """
    return _transcripts_by_session(_session_trace_rows(trace_query), aliases or {})


def _session_trace_rows(trace_query: QuerySet) -> list[dict]:
    # Trace itself stays in PG, so this is a single PG read on the existing
    # queryset. ``created_at`` orders a trace whose root span hasn't landed in
    # CH yet (or never existed).
    return list(
        trace_query.values(
            "id", "session_id", "input", "output", "created_at", "project_id"
        )
    )


def _transcripts_by_session(
    traces: list[dict], aliases: dict[str, str]
) -> dict[str, list[dict]]:
    """The turns of each session in ``traces``, ordered by root span start time."""
    # Replaces the prior cross-store Subquery+OuterRef pattern with a
    # 2-step PG-then-CH join, unlocked by wave-3 reader extension
    # ``CHSpanReader.per_trace_root_span_start_times`` (commit 93c5c415f).
    #
    # Original PG path was:
    #     trace_query.annotate(
    #         span_start_time=Coalesce(
    #             Subquery(ObservationSpan.objects.filter(
    #                 trace_id=OuterRef("id"), parent_span_id__isnull=True
    #             ).values("start_time")[:1]),
    #             F("created_at"),
    #         )
    #     ).order_by("span_start_time").values(...)
    #
    # Step 1 — the caller pulls the trace rows (``_session_trace_rows``), plus
    # a row for each trace only CH holds (``_clickhouse_trace_rows``).

    # Step 2 — bulk root-span start_time lookup in one CH query. Returns
    # {trace_id: start_time or None} — empty dict iff trace_ids is empty
    # (per-trace None when the trace has no CH root span yet). Pinned to the
    # traces' own projects: the same trace id can exist in another project,
    # whose earlier root span would otherwise decide this session's order.
    # With no project to pin (an empty list reads every project), skip the
    # CH read and keep the ``created_at`` fallback ordering.
    from tracer.services.clickhouse.v2 import get_reader

    trace_ids = [str(t["id"]) for t in traces]
    project_ids = sorted(
        {str(t["project_id"]) for t in traces if t.get("project_id") is not None}
    )
    if trace_ids and project_ids:
        with get_reader() as reader:
            root_starts = reader.per_trace_root_span_start_times(
                trace_ids, project_ids=project_ids
            )
    else:
        root_starts = {}

    # Step 3 — Python-side sort by Coalesce(root_start, created_at).
    # Matches the prior PG ORDER BY exactly: the Subquery's first row
    # (LIMIT 1 with no explicit ORDER BY) is implementation-defined in
    # PG; the CH reader picks min(start_time) for ties, which is the
    # only deterministic choice. For traces where CH has no root span,
    # we fall back to ``created_at`` — same Coalesce semantic as before.
    #
    # Tz normalization: PG datetimes are tz-aware (USE_TZ=True) but the
    # CH driver returns DateTime64 as naive UTC. Mixing the two
    # raises ``TypeError: can't compare offset-naive and offset-aware``
    # when the trace list is a mix of CH-present and CH-missing rows.
    # Normalize both sides to tz-aware UTC before sorting.
    def _sort_key(t):
        rs = root_starts.get(str(t["id"]))
        ts = rs if rs is not None else t["created_at"]
        return _as_aware_utc(ts)

    traces = sorted(traces, key=_sort_key)

    # The has-key check used to run as a Django Exists() subquery against
    # ``span_attributes`` (PG JSONB). Now sourced from ClickHouse — see
    # migration 0074 / span_attribute_lookups. Pinned to the same projects
    # as the root-span read; rows without a project read nothing.
    simulator_trace_ids = _simulator_trace_ids(traces)

    sessions_map: dict[str, list[dict]] = {}

    for trace in traces:
        session_id = str(trace["session_id"])
        session_id = aliases.get(session_id, session_id)
        trace_input = trace["input"]
        if str(trace["id"]) in simulator_trace_ids:
            trace_input = parse_trace_input_for_graph_chat_scenario(trace_input)

        if session_id not in sessions_map:
            sessions_map[session_id] = []
        sessions_map[session_id].append(
            {"input": trace_input, "output": trace["output"]}
        )

    return sessions_map


def _is_voice_trace_query(trace_query: QuerySet) -> bool:
    """
    Check if the traces in the query are voice traces by looking for
    conversation-type observation spans.

    NOTE: Only samples the first 10 traces for performance. In mixed
    voice/text projects this may not be fully representative.
    """
    from tracer.services.clickhouse.v2 import get_reader

    sampled = list(trace_query.values_list("id", "project_id")[:10])
    if not sampled:
        return False

    # Single bulk read across all sampled trace_ids, then short-circuit on
    # the first conversation-typed span. CH-side observation_type filtering
    # is not exposed on the reader yet (D-027 review queue), so we filter
    # in Python — sampled set is bounded at 10 traces. Reads no span content:
    # the caller loads that later, for the traces it keeps. Pinned to the
    # traces' own projects: the same trace id can exist in another project or
    # organization.
    with get_reader() as reader:
        spans = reader.scalar_metrics_by_trace_ids(
            [str(t) for t, _ in sampled],
            project_ids=sorted({str(p) for _, p in sampled}),
        )
    return any(s.observation_type == "conversation" for s in spans)


def _get_first_voice_span_raw_log(trace_query: QuerySet) -> dict | None:
    """Fetch the raw_log from the first conversation span in the trace query."""
    from tracer.services.clickhouse.v2 import get_reader

    first = trace_query.values_list("id", "project_id").first()
    if not first:
        return None
    trace_id, project_id = first

    # Pinned to the trace's own project: the same trace id can exist in
    # another project or organization.
    with get_reader() as reader:
        spans = reader.list_by_trace(str(trace_id), project_id=str(project_id))

    conversation_span = next(
        (s for s in spans if s.observation_type == "conversation"), None
    )
    if conversation_span is None:
        return None

    attrs = merge_span_attrs(_chspan_to_legacy_dict(conversation_span))
    return span_raw_log(attrs, span_id=str(conversation_span.id)) or None


def _find_message_by_role(messages: list, role: str) -> str:
    """Find the first message content matching a role in a Vapi messages array."""
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != role:
            continue
        content = msg.get("message") or msg.get("content") or ""
        if content:
            return content
    return ""


def _extract_system_prompt_from_raw_log(raw_log: dict) -> str:
    """Extract system prompt from a Vapi/Retell raw_log dict.
    Checks top-level messages first, then assistant.model.messages.
    """
    # Vapi stores system prompt in top-level messages array
    system_prompt = _find_message_by_role(raw_log.get("messages") or [], "system")
    if system_prompt:
        return system_prompt

    # Fallback: assistant.model.messages
    assistant = raw_log.get("assistant") or {}
    model_messages = (assistant.get("model") or {}).get("messages") or []
    return _find_message_by_role(model_messages, "system")


def _is_redaction_token(value: str) -> bool:
    """Whether *value* is a redaction token such as ``<PHONE_NUMBER>``, which a
    redacting project stores in place of the caller's number."""
    return value.startswith("<") and value.endswith(">")


def _extract_phone_number_from_raw_log(raw_log: dict) -> str:
    """Extract phone number from Vapi raw_log.
    Tries phoneNumber.twilioPhoneNumber -> phoneNumber.number -> customer.number.
    A redaction token is no number: it is skipped, and "" leaves the agent
    definition's stored number as it is.
    """
    phone = raw_log.get("phoneNumber") or {}
    candidates = (
        phone.get("twilioPhoneNumber"),
        phone.get("number"),
        vapi_customer(raw_log).get("number"),
    )
    for number in candidates:
        if isinstance(number, str) and number and not _is_redaction_token(number):
            return number
    return ""


def _extract_model_name_from_raw_log(raw_log: dict) -> str:
    """Extract model name from assistant config or costs breakdown."""
    model_name = ((raw_log.get("assistant") or {}).get("model") or {}).get("model", "")
    if model_name:
        return model_name
    for cost in raw_log.get("costs") or []:
        if isinstance(cost, dict) and cost.get("type") == "model":
            model_name = (cost.get("model") or {}).get("model", "")
            if model_name:
                return model_name
    return ""


def _extract_voice_trace_original_config(trace_query: QuerySet) -> dict | None:
    """Extract the original Vapi/Retell config from the first voice trace's raw_log.
    Returns a dict suitable for AgentVersion.configuration_snapshot.
    """
    raw_log = _get_first_voice_span_raw_log(trace_query)
    if not raw_log:
        return None

    assistant = raw_log.get("assistant") or {}
    system_prompt = _extract_system_prompt_from_raw_log(raw_log)
    first_message = (
        _find_message_by_role(raw_log.get("messages") or [], "bot")
        or _find_message_by_role(raw_log.get("messages") or [], "assistant")
        or (assistant.get("firstMessage") or "")
    )

    provider = raw_log.get("phoneCallProvider", "")
    if provider not in ("vapi", "retell", "livekit"):
        if provider:
            logger.warning(
                "Unknown voice provider, defaulting to vapi", provider=provider
            )
        provider = "vapi"

    return {
        "provider": provider,
        "assistant_id": raw_log.get("assistantId") or assistant.get("id", ""),
        "inbound": raw_log.get("type") == "inboundPhoneCall",
        "description": system_prompt,
        "agent_type": "voice",
        "original_assistant_config": assistant,
        "first_message": first_message,
        "contact_number": _extract_phone_number_from_raw_log(raw_log),
        "model": _extract_model_name_from_raw_log(raw_log),
    }


def _extract_voice_trace_system_prompt(
    trace_query: QuerySet, _config: dict | None = None
) -> str | None:
    """Extract system prompt from the first voice trace.
    Uses pre-extracted config if available to avoid a redundant DB query.
    """
    if _config is not None:
        return _config.get("description") or None

    raw_log = _get_first_voice_span_raw_log(trace_query)
    if not raw_log:
        return None

    return _extract_system_prompt_from_raw_log(raw_log) or None


def _load_voice_conversation_spans(trace_query: QuerySet) -> list[dict]:
    """
    Load conversation-type spans for all traces in the query.
    Returns a list of dicts shaped like ``{trace_id, span_attributes, eval_attributes}``
    so downstream ``merge_span_attrs`` / attribute lookups keep working.

    Backing store is now ClickHouse (CHSpanReader). One bulk query across
    all trace_ids; observation_type filter applied in Python.
    """
    from tracer.services.clickhouse.v2 import get_reader

    traces = list(trace_query.values_list("id", "project_id"))
    if not traces:
        return []

    # Pinned to the traces' own projects: the same trace id can exist in
    # another project or organization.
    with get_reader() as reader:
        spans = reader.list_by_trace_ids(
            [str(t) for t, _ in traces],
            project_ids=sorted({str(p) for _, p in traces}),
        )

    return [
        _chspan_to_legacy_dict(s) for s in spans if s.observation_type == "conversation"
    ]


def _extract_recording_urls_from_spans(spans: list[dict]) -> dict[str, str]:
    """
    Extract the best recording URL for each voice trace from pre-loaded spans.
    Prefers mono_combined (single-channel mixed audio), falls back to stereo.
    """

    recording_key_stereo = f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.STEREO}"
    recording_key_mono = f"{ConversationAttributes.CONVERSATION_RECORDING}.{ConversationAttributes.MONO_COMBINED}"

    recordings_map: dict[str, str] = {}
    for span in spans:
        attrs = merge_span_attrs(span)
        url = attrs.get(recording_key_mono) or attrs.get(recording_key_stereo)
        if url:
            recordings_map[str(span["trace_id"])] = url

    return recordings_map


def _extract_transcripts_from_spans(spans: list[dict]) -> dict[str, list[dict]]:
    """
    Extract transcripts from pre-loaded voice conversation spans.
    Returns a dictionary with trace IDs as keys and transcript lists as values.
    """
    transcripts_map: dict[str, list[dict]] = {}

    for span in spans:
        trace_id = str(span["trace_id"])
        attrs = merge_span_attrs(span)

        parsed = parse_voice_span_transcripts(attrs)
        if not parsed:
            continue

        # Convert [{role, messages}, ...] into [{input, output}, ...] pairs
        turns = []
        i = 0
        while i < len(parsed):
            entry = parsed[i]
            if entry["role"] == "user":
                user_content = entry["messages"][0] if entry["messages"] else ""
                assistant_content = ""
                if i + 1 < len(parsed) and parsed[i + 1]["role"] == "assistant":
                    assistant_content = (
                        parsed[i + 1]["messages"][0]
                        if parsed[i + 1]["messages"]
                        else ""
                    )
                    i += 1
                turns.append({"input": user_content, "output": assistant_content})
            i += 1

        if turns:
            transcripts_map[trace_id] = turns

    return transcripts_map


def create_scenario(
    project: Project,
    agent_def: AgentDefinition,
    scenario_name: str,
    agent_description: str,
) -> Scenarios:
    """
    Create a scenario for replay session.

    Args:
        project: The project instance
        agent_def: The agent definition instance
        scenario_name: Name for the scenario
        agent_description: Description for the scenario

    Returns:
        Scenarios instance
    """

    metadata = {
        "project_id": str(project.id),
        "created_from": "replay_session",
    }

    # Create simulator agent with prompt — without this, the simulation
    # prompt will be empty because prepare_call reads from scenario.simulator_agent.prompt
    version = agent_def.latest_version
    try:
        agent_prompt = generate_simulator_agent_prompt(
            agent_definition=agent_def,
            agent_version=version,
        )
    except Exception:
        logger.warning(
            "Failed to generate simulator agent prompt, using fallback",
            agent_definition_id=str(agent_def.id),
            has_version=version is not None,
            exc_info=True,
        )
        agent_prompt = f"You are testing the agent: {agent_def.agent_name}"

    simulator_agent = SimulatorAgent.objects.create(
        name=scenario_name,
        prompt=agent_prompt,
        organization=project.organization,
        workspace=project.workspace,
    )

    scenario = Scenarios.objects.create(
        name=scenario_name,
        description=agent_description
        or f"Generated from replay session for {agent_def.agent_name}",
        source="Session Replay",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=project.organization,
        workspace=project.workspace,
        status=StatusType.PROCESSING.value,
        agent_definition=agent_def,
        simulator_agent=simulator_agent,
        metadata=metadata,
    )

    return scenario


def fail_replay_scenario(scenario: Scenarios, error: BaseException) -> None:
    """Mark a still-processing replay scenario as failed with a reason."""
    from simulate.services.scenario_failure import apply_failure_reason

    apply_failure_reason(scenario, error)
    Scenarios.objects.filter(id=scenario.id, status=StatusType.PROCESSING.value).update(
        status=StatusType.FAILED.value, metadata=scenario.metadata
    )


def parse_trace_input_for_graph_chat_scenario(trace_input: list[dict]) -> dict | None:
    """
    Parse the trace input for a graph chat scenario.

    Args:
        trace_input: The trace input

    Returns:
        The most recent item (scanning from the end) whose role is "user".
        Returns None if no such item exists.

    """
    if not trace_input:
        return None

    if isinstance(trace_input, list):
        for item in reversed(trace_input):
            if isinstance(item, dict) and item.get("role") == "user":
                return item

    return trace_input
