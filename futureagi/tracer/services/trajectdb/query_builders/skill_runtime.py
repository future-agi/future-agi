"""Bounded runtime reads for the shared usage/load API of the Skills hub.

Load evidence is a live ``skill.load`` span. TrajectDB holds one state of a
span, so a load that was corrected or deleted reads as it now stands: there are
no revisions to nominate, replay or page through, and every read is one exact
statement. Where a read returns facts it asks for one row more than it may
return, and the caller refuses the result that has it.

Project permissions and catalogue identities are resolved by the caller.

A builder method returns a ``RuntimeStatement``: ``(sql, params)``, with what
turns its rows into the shape callers read. ``RuntimeReadSession.execute`` runs
one under the request's deadline and applies that.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from tracer.services.trajectdb.query_builders.why_events import (
    eval_rows_sql,
    from_ns,
)
from tracer.services.trajectdb.skill_bounds import SkillEvidenceWindow
from tracer.services.trajectdb.skill_replay_errors import is_skill_replay_overflow

if TYPE_CHECKING:
    from tracer.services.read_deadlines.read_deadline import ReadDeadline
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

Row = dict[str, Any]
Identity = tuple[str, str, str]

# A runtime fact statement returns this extra row solely to signal overflow.
FACT_SENTINEL = 20_001
TRACE_LOAD_SENTINEL = 10_001
# Member loads (other skills in cohort traces): a caller accepts at most
# MEMBER_LOAD_LIMIT rows; the statement returns one more only to signal overflow.
MEMBER_LOAD_LIMIT = 20_000
# Cohort trace ids come from stored rows; the builder refuses longer ones and
# callers must check first so one odd id cannot fail a whole comparison.
MEMBER_TRACE_ID_MAX_LENGTH = 256
# Up to this many trace ids are looked up by the index. A longer ``IN`` list is
# compared with every row (2,000 ids over 90,000 spans pass 6 s), so above it
# the ids are joined.
INDEXED_IDS = 100
# The text a stored UUID has.
_UUID_TEXT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

ROOT_SQL = "ifNull(parent_span_id, '') = ''"
_NO_TEXTS = "CAST([] AS Array(String))"
# The skill versions a span ran under. An array, so it is in the overflow JSON;
# the position test keeps spans without one from being parsed.
SKILL_VERSION_IDS_SQL = (
    "if(position(ifNull(attributes_extra, ''), '\"fi.skills.version_ids\"') > 0, "
    "ifNull(JSONExtract(attributes_extra, 'fi.skills.version_ids', 'Array(String)'), "
    f"{_NO_TEXTS}), {_NO_TEXTS})"
)
# The files one load read, by position. One entry past the cap is kept, so an
# oversized batch cannot match a file; an invalid one becomes -1, and raw
# emitter text never leaves the query.
_ORDINALS_SQL = (
    "if(position(ifNull(attributes_extra, ''), '\"fi.skill.files_read.ordinal\"') > 0, "
    "arrayMap(x -> if(length(x) <= 6 AND match(x, '^(0|[1-9][0-9]*)$'), "
    "toInt64OrNull(x), -1), arraySlice(JSONExtractArrayRaw(attributes_extra, "
    "'fi.skill.files_read.ordinal'), 1, 33)), CAST([], 'Array(Int64)'))"
)
SKILL_VALID_BATCH_SQL = (
    "(length(files_read_ordinals) <= 32 AND indexOf(files_read_ordinals, -1) = 0)"
)
# A host that only reports how many files were read, not which: no load.
SKILL_COUNT_ONLY_SQL = (
    "(files_read_unmanaged >= 1 AND files_read_unmanaged <= 2147483647 "
    "AND files_read_unmanaged = floor(files_read_unmanaged) "
    f"AND (empty(files_read_ordinals) OR NOT {SKILL_VALID_BATCH_SQL}))"
)


# -- statements ----------------------------------------------------------------


class RuntimeStatement(tuple):
    """``(sql, params)`` and ``finish``, which shapes its rows."""

    finish: Callable[[list[Row]], list[Row]]

    def __new__(
        cls,
        sql: str,
        params: Mapping[str, Any],
        finish: Callable[[list[Row]], list[Row]] | None = None,
    ) -> RuntimeStatement:
        statement = super().__new__(cls, (sql, dict(params)))
        statement.finish = finish or timed
        return statement


@dataclass(frozen=True)
class RuntimeResult:
    """The shaped rows of one statement."""

    data: list[Row]
    row_count: int
    query_time_ms: float


_TIMES = ("start_time", "first_seen", "last_seen")


def timed(rows: list[Row]) -> list[Row]:
    """``rows`` with their times as UTC datetimes."""
    for row in rows:
        for column in _TIMES:
            if column in row:
                row[column] = from_ns(row[column])
    return rows


class RuntimeReadSession:
    """One request-owned wall budget for all statements, never a timer per row."""

    def __init__(
        self, service: TrajectDbQueryService, *, deadline: ReadDeadline
    ) -> None:
        self.service = service
        self.deadline = deadline

    def _read(self, sql: str, params: Mapping[str, Any]) -> list[Row]:
        return self.service.execute(sql, params, deadline=self.deadline).as_dicts()

    def execute(self, statement: tuple[str, Mapping[str, Any]]) -> RuntimeResult:
        """Run one statement. The typed size refusal of a skill read becomes the
        Skills hub's 503; every other error keeps its type."""
        started_ms = self.deadline.elapsed_ms()
        try:
            rows = self._read(*statement)
            rows = getattr(statement, "finish", timed)(rows)
        except Exception as exc:
            if not is_skill_replay_overflow(exc):
                raise
            from model_hub.services.skills_hub.errors import SkillsHubError

            raise SkillsHubError(
                "runtime_read_too_large",
                "Runtime data exceeds this read's limit.",
                status=503,
            ) from exc
        return RuntimeResult(rows, len(rows), self.deadline.elapsed_ms() - started_ms)


# -- the B7 kill switch ----------------------------------------------------------


class SkillLoadViaExclusions(NamedTuple):
    """The ``via`` values whose loads every reader drops, for one scope."""

    # Denied in every workspace ("*").
    global_vias: tuple[str, ...] = ()
    # (project ids, vias denied only in those projects' workspace).
    project_groups: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()


def resolve_skill_load_via_exclusions(
    project_ids: Iterable[Any],
) -> SkillLoadViaExclusions:
    """Each project's denials from ``SKILLS_LOAD_VIA_DENYLIST``. Postgres is
    asked only when the list names a workspace.

    A project with no workspace belongs to its organization's default
    workspace. A project that cannot be placed in any takes every workspace's
    denials, so the switch never denies too little. A bad value raises
    ``ImproperlyConfigured``: it never means "deny nothing".
    """
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    from tfc.settings.skill_load_via import (
        ALL_WORKSPACES,
        parse_skill_load_via_denylist,
    )

    try:
        denylist = parse_skill_load_via_denylist(
            getattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {})
        )
    except ValueError as exc:
        raise ImproperlyConfigured(str(exc)) from exc
    everywhere = tuple(sorted(denylist.get(ALL_WORKSPACES, ())))
    identifiers = [str(uuid.UUID(str(project))) for project in project_ids]
    if not identifiers or not set(denylist) - {ALL_WORKSPACES}:
        return SkillLoadViaExclusions(everywhere)

    from accounts.models.workspace import Workspace
    from tracer.services.skill_load_via_projects import project_workspace_rows

    projects = project_workspace_rows(identifiers)
    organizations = {org for _, workspace, org in projects if workspace is None}
    defaults = (
        dict(
            Workspace.all_objects.filter(
                organization_id__in=organizations, is_default=True
            ).values_list("organization_id", "id")
        )
        if organizations
        else {}
    )
    any_workspace = {
        via
        for scope, vias in denylist.items()
        if scope != ALL_WORKSPACES
        for via in vias
    }
    placed = {
        str(project): workspace or defaults.get(organization)
        for project, workspace, organization in projects
    }
    groups: dict[tuple[str, ...], list[str]] = {}
    for project in dict.fromkeys(identifiers):
        workspace = placed.get(project)
        denied = (
            any_workspace
            if workspace is None
            else set(denylist.get(str(workspace), ()))
        )
        if extra := tuple(sorted(denied - set(everywhere))):
            groups.setdefault(extra, []).append(project)
    return SkillLoadViaExclusions(
        everywhere,
        tuple(sorted((tuple(sorted(ids)), extra) for extra, ids in groups.items())),
    )


def skill_load_via_exclusion_sql(
    column: str, exclusions: SkillLoadViaExclusions
) -> tuple[str, dict[str, Any]]:
    """`` AND ...`` that drops the denied rows, and its params; ``("", {})``
    when nothing is denied. A row with no via ('') is never dropped."""
    from tfc.settings.skill_load_via import SKILL_LOAD_VIA_VALUES

    groups = exclusions.project_groups
    for vias in (exclusions.global_vias, *(extra for _, extra in groups)):
        if set(vias) - SKILL_LOAD_VIA_VALUES:
            raise ValueError("Skill load via exclusions must be known via values")
    if any(not projects or not extra for projects, extra in groups):
        raise ValueError("Skill load via exclusions must name projects and vias")
    sql, params = "", {}
    if exclusions.global_vias:
        params["denied_vias"] = list(exclusions.global_vias)
        sql += f" AND {column} NOT IN {{denied_vias:Array(String)}}"
    for index, (projects, extra) in enumerate(groups):
        names, vias = f"denied_projects_{index}", f"denied_vias_{index}"
        params[names], params[vias] = list(projects), list(extra)
        sql += (
            f" AND NOT (project_id IN {{{names}:Array(String)}}"
            f" AND {column} IN {{{vias}:Array(String)}})"
        )
    return sql, params


# -- loads -------------------------------------------------------------------------


def _text(key: str) -> str:
    """The span attribute ``key``, one of ours, as text; ``''`` when missing."""
    return f"ifNull(toString(attributes['{key}']), '')"


def _number(key: str) -> str:
    return f"ifNull(toFloat64OrNull({_text(key)}), 0)"


def _whole(key: str) -> str:
    return f"ifNull(toInt64OrNull({_text(key)}), 0)"


def _flag(key: str) -> str:
    return f"if({_text(key)} = 'true', 1, 0)"


AGENT_NAME_SQL = (
    f"if({_text('gen_ai.agent.name')} != '', {_text('gen_ai.agent.name')}, "
    f"{_text('fi.context.name')})"
)
_LOAD_COLUMNS = f"""project_id, trace_id, span_id, start_ns AS start_time,
                status, ifNull(service_name, '') AS load_service,
                {AGENT_NAME_SQL} AS agent_name,
                {_text("fi.skill.id")} AS skill_id,
                {_text("fi.skill.version_id")} AS skill_version_id,
                {_text("fi.skill.digest")} AS skill_digest,
                {_text("fi.skill.name")} AS skill_name,
                {_whole("fi.skill.version")} AS skill_version,
                {_text("fi.skill.requested_label")} AS requested_label,
                {_whole("fi.skill.requested_version")} AS requested_version,
                {_text("fi.skill.load.via")} AS load_via,
                {_text("fi.skill.load.evidence")} AS evidence,
                {_flag("fi.skill.load.cached")} AS cached,
                {_flag("fi.skill.load.root_file")} AS root_file,
                {_text("error.type")} AS error_type,
                {_text("fi.context.id")} AS context_id,
                {_text("fi.context.version_id")} AS context_version_id,
                {_text("fi.skill.via_context.version_id")} AS via_context_version_id,
                {_text("fi.context.binding_id")} AS binding_id,
                {_number("fi.skill.files_read.unmanaged_count")}
                    AS files_read_unmanaged,
                {_number("fi.skill.files_read.dropped_count")} AS files_read_dropped,
                {_ORDINALS_SQL} AS files_read_ordinals"""
_IDENTITY_KEY = "concat(skill_id, '\\n', skill_version_id, '\\n', skill_digest)"
_LOADED = "skill_version_id != '' AND status != 'ERROR'"
_FAILED = "skill_version_id = '' AND status = 'ERROR'"


def identity_keys(identities: Iterable[Sequence[Any]]) -> list[str]:
    """``(skill, version, digest)`` triples as one text each, which the server
    can look up; a tuple ``IN`` compares every load with every triple. No field
    of a catalogue identity holds a line break, so two triples never meet."""
    keys = []
    for identity in identities:
        fields = [str(value) for value in identity]
        if len(fields) != 3 or any("\n" in value for value in fields):
            raise ValueError("Not a (skill, version, digest) identity")
        keys.append("\n".join(fields))
    return list(dict.fromkeys(keys))


class SkillLoadSource:
    """The live ``skill.load`` rows of a set of projects.

    ``rows_sql`` is a relation; ``params`` bind it. Shared by the runtime reads,
    the trace cohort summary and any list that filters traces by a load.
    """

    def __init__(
        self,
        project_ids: Iterable[Any],
        window: SkillEvidenceWindow,
        exclusions: SkillLoadViaExclusions | None = None,
    ) -> None:
        self.project_ids = tuple(str(project) for project in project_ids)
        if not self.project_ids:
            raise ValueError("Skill loads are read within projects")
        self.window = window
        if exclusions is None:
            exclusions = resolve_skill_load_via_exclusions(self.project_ids)
        self._denied, denied_params = skill_load_via_exclusion_sql(
            "load_via", exclusions
        )
        self._denied_span, _ = skill_load_via_exclusion_sql(
            _text("fi.skill.load.via"), exclusions
        )
        self.params: dict[str, Any] = {
            "skill_project_ids": list(self.project_ids),
            **window.params,
            **denied_params,
        }

    def denied_span_sql(self) -> str:
        """`` AND ...`` over span rows: a ``skill.load`` by a denied via is no
        evidence of a stamped context either."""
        if not self._denied_span:
            return ""
        return f" AND (name != 'skill.load' OR (1 = 1{self._denied_span}))"

    def rows_sql(
        self, *, failed: bool = False, files_read: bool = False, spans: str = ""
    ) -> str:
        """Successful loads, or with ``failed`` the failed ones, which carry no
        verified identity. ``files_read`` keeps the loads that only say how
        many files were read. ``spans`` narrows the span rows read
        (`` AND ...`` over stored columns)."""
        if failed and files_read:
            raise ValueError("Failed loads have no file read evidence")
        outcome = _FAILED if failed else _LOADED
        if not failed and not files_read:
            outcome += f" AND NOT {SKILL_COUNT_ONLY_SQL}"
        return f"""(
            SELECT *, load_service AS service_name, {_IDENTITY_KEY} AS identity_key
            FROM (
                SELECT {_LOAD_COLUMNS}
                FROM spans
                WHERE project_id IN {{skill_project_ids:Array(String)}}
                  AND name = 'skill.load' AND is_deleted = 0
                  AND ({self.window.condition}){spans}
            ) AS reported
            WHERE {outcome}{self._denied}
        )"""  # noqa: S608 - fragments built in code; values are bound


# -- the runtime reads -----------------------------------------------------------------


def _members(
    members: Iterable[tuple[Any, str]], projects: Sequence[str]
) -> list[tuple[str, str]]:
    """Distinct ``(project, trace)`` pairs, inside ``projects`` only."""
    pairs = dict.fromkeys((str(project), str(trace)) for project, trace in members)
    if any(project not in projects for project, _ in pairs):
        raise ValueError("Member is outside the authorized project scope")
    return list(pairs)


class SkillRuntimeQueryBuilder:
    """The runtime statements of up to fifty authorized projects over the
    load window ``[start, end)``."""

    def __init__(
        self,
        *,
        project_ids: Iterable[Any],
        start: datetime,
        end: datetime,
        exclusions: SkillLoadViaExclusions | None = None,
    ) -> None:
        projects = tuple(sorted({str(uuid.UUID(str(value))) for value in project_ids}))
        if not projects or len(projects) > 50:
            raise ValueError("Runtime reads require one to fifty authorized projects")
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Runtime reads require a nonempty timezone-aware window")
        self.project_ids = projects
        self.start, self.end = start, end
        self.exclusions = exclusions
        self.skill_window = SkillEvidenceWindow.from_bounds(start, end)
        self.loads = SkillLoadSource(projects, self.skill_window, exclusions)

    @property
    def params(self) -> dict[str, Any]:
        return dict(self.loads.params)

    def _verified(self, identities: Iterable[Sequence[Any]]) -> dict[str, Any]:
        return {**self.params, "verified": identity_keys(identities)}

    # -- pickers

    def build_filter_values(
        self,
        *,
        field: str,
        verified_identities: Iterable[Sequence[Any]],
        context_ids: Iterable[Any] = (),
        failed: bool = False,
        skill_name: str | None = None,
        search: str = "",
        after: str | None = None,
        limit: int = 100,
    ) -> RuntimeStatement:
        """Keyset-paged picker values (``value``) from live evidence, never raw
        name identity; ``limit + 1`` rows mean there is a next page.

        The caller resolves all catalogue IDs in Postgres before this query.
        Failed names remain unverified strings, not navigable skill identities.
        """
        columns = {
            "skill.name": "skill_name" if failed else "skill_id",
            "skill.version_id": "skill_version_id",
            "skill.agent": "agent_name",
            "skill.service": "load_service",
            "skill.requested_label": "requested_label",
            "skill.context_id": "context_id",
        }
        if field not in columns or (failed and field == "skill.version_id"):
            raise ValueError("Unsupported filter-value field")
        if not 1 <= limit <= 100:
            raise ValueError("Invalid filter-value page size")
        params = {**self.params, "page_limit": limit + 1}
        scope = []
        if not failed:
            params["verified"] = identity_keys(verified_identities)
            scope.append("identity_key IN {verified:Array(String)}")
        elif skill_name is not None:
            params["skill_name"] = skill_name
            scope.append("skill_name = {skill_name:String}")
        if field == "skill.context_id":
            params["context_ids"] = [str(value) for value in context_ids]
            scope.append("context_id IN {context_ids:Array(String)}")
        wanted = ["1 = 1"]
        if search:
            params["search"] = search
            wanted.append("positionCaseInsensitiveUTF8(value, {search:String}) > 0")
        if after is not None:
            params["after"] = after
            wanted.append("value > {after:String}")
        sql = f"""
            SELECT value FROM (
                SELECT DISTINCT {columns[field]} AS value
                FROM {self.loads.rows_sql(failed=failed)} AS loads
                WHERE {" AND ".join(scope) or "1 = 1"}
            ) AS picked
            WHERE {" AND ".join(wanted)}
            ORDER BY value LIMIT {{page_limit:UInt64}}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params)

    def build_observed_files(
        self, *, verified_identities: Iterable[Sequence[Any]], limit: int
    ) -> RuntimeStatement:
        """Distinct observed (version ``value``, ``ordinal``) pairs;
        ``limit + 1`` rows mean excess."""
        sql = f"""
            SELECT DISTINCT value, ordinal FROM (
                SELECT skill_version_id AS value,
                    arrayJoin(files_read_ordinals) AS ordinal
                FROM {self.loads.rows_sql(files_read=True)} AS loads
                WHERE identity_key IN {{verified:Array(String)}}
                  AND {SKILL_VALID_BATCH_SQL}
            ) AS observed
            ORDER BY value, ordinal LIMIT {{pair_limit:UInt64}}
        """  # noqa: S608 - fragments built in code; values are bound
        params = {**self._verified(verified_identities), "pair_limit": limit + 1}
        return RuntimeStatement(sql, params)

    def build_loaded_version_ids(self, *, limit: int) -> RuntimeStatement:
        """Distinct canonical version ids of live loads; ``limit + 1`` rows mean
        excess. Unfenced: the caller intersects the ids with its own catalogue."""
        sql = f"""
            SELECT DISTINCT skill_version_id
            FROM {self.loads.rows_sql()} AS loads
            WHERE match(skill_version_id, {{version_id_text:String}})
            ORDER BY skill_version_id LIMIT {{version_limit:UInt64}}
        """  # noqa: S608 - fragments built in code; values are bound
        params = {
            **self.params,
            "version_id_text": f"^{_UUID_TEXT.pattern}$",
            "version_limit": limit + 1,
        }
        return RuntimeStatement(sql, params)

    def build_any_load(self) -> RuntimeStatement:
        """One row (``found``) when the window holds any successful load."""
        sql = f"SELECT 1 AS found FROM {self.loads.rows_sql()} AS loads LIMIT 1"  # noqa: S608
        return RuntimeStatement(sql, self.params)

    # -- usage

    def build_usage_loads(
        self,
        *,
        identities: Iterable[Sequence[Any]],
        skill_names: Iterable[str],
        label: str | None = None,
        context_id: Any = None,
        agent: tuple[Any, str, str] | None = None,
        failed: bool = False,
        mismatch: bool = False,
        files_read: bool = False,
        identity_windows: Iterable[tuple[Sequence[Any], int, int]] | None = None,
    ) -> RuntimeStatement:
        """Facts for exact overlapping cohorts; ``FACT_SENTINEL`` rows mean
        excess, and are never a usable prefix.

        ``mismatch`` reads the loads of the same skills whose version or digest
        is none of ``identities``. ``files_read`` adds each successful load's
        per-file read evidence: ordinals and counts, never a path.
        ``identity_windows`` gives identities their own ``[start, end)``, in
        epoch microseconds, within the read's window.
        """
        if failed and (files_read or mismatch):
            raise ValueError("Failed loads have no verified identity")
        identities = [tuple(identity) for identity in identities]
        params = self.params
        joined, where = "", []
        if identity_windows is not None:
            if failed or mismatch:
                raise ValueError("Windows require verified successful loads")
            allowed = set(identity_keys(identities))
            windows = [
                (key, int(start_us) * 1000, int(end_us) * 1000)
                for identity, start_us, end_us in identity_windows
                for key in identity_keys([identity])
                if key in allowed
            ]
            params["window_keys"] = [key for key, _, _ in windows]
            params["window_starts"] = [start for _, start, _ in windows]
            params["window_ends"] = [end for _, _, end in windows]
            joined = """
            INNER JOIN (
                SELECT arrayJoin({window_keys:Array(String)}) AS window_key,
                    arrayJoin({window_starts:Array(Int64)}) AS window_start,
                    arrayJoin({window_ends:Array(Int64)}) AS window_end
            ) AS usage_windows ON usage_windows.window_key = loads.identity_key"""
            where.append("start_time >= window_start AND start_time < window_end")
        elif failed:
            params["skill_names"] = [str(name) for name in skill_names]
            where.append("skill_name IN {skill_names:Array(String)}")
        else:
            params["verified"] = identity_keys(identities)
            negated = "NOT " if mismatch else ""
            where.append(f"identity_key {negated}IN {{verified:Array(String)}}")
            if mismatch:
                skills = dict.fromkeys(str(identity[0]) for identity in identities)
                params["requested_skills"] = list(skills)
                where.append("skill_id IN {requested_skills:Array(String)}")
        if label is not None:
            params["label"] = label
            where.append("requested_label = {label:String}")
        if context_id is not None:
            params["context_id"] = str(context_id)
            where.append("context_id = {context_id:String}")
        if agent is not None:
            where.append(self._agent_sql(agent, params))
        columns = (
            "project_id, trace_id, span_id, start_time, skill_name, requested_label, "
            "requested_version, load_via, service_name, agent_name, context_id, "
            "context_version_id"
        )
        if failed:
            columns += ", error_type"
        else:
            columns += (
                ", skill_id, skill_version_id, skill_version, skill_digest, evidence, "
                "cached, root_file, status, via_context_version_id, binding_id"
            )
        if files_read:
            columns += ", files_read_ordinals, files_read_unmanaged, files_read_dropped"
        source = self.loads.rows_sql(failed=failed, files_read=files_read)
        # An identity can have two overlapping windows: a load counts once.
        once = " LIMIT 1 BY project_id, trace_id, span_id" if joined else ""
        sql = f"""
            SELECT {columns} FROM {source} AS loads{joined}
            WHERE {" AND ".join(where)}{once}
            LIMIT {FACT_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params)

    def _agent_sql(self, agent: tuple[Any, str, str], params: dict[str, Any]) -> str:
        project, service, name = agent
        if str(project) not in self.project_ids:
            raise ValueError("Agent is outside the authorized project scope")
        params.update(agent_project=str(project), agent_service=service, agent=name)
        return (
            "project_id = {agent_project:String} "
            "AND load_service = {agent_service:String} AND agent_name = {agent:String}"
        )

    def build_context_members(
        self, *, resource_id: Any, identities: Iterable[Sequence[Any]]
    ) -> RuntimeStatement:
        """The spans stamped with one of a context's versions, also those
        without a skill load of their own. ``is_load`` marks the context's own
        load. A failed ``context.load`` is no member, and neither is a
        ``skill.load`` by a denied via; a trace that has another stamped span
        stays in the cohort."""
        stamped = (
            f"concat({_text('fi.context.id')}, '\\n', "
            f"{_text('fi.context.version_id')}, '\\n', {_text('fi.context.digest')})"
        )
        sql = f"""
            SELECT project_id, trace_id, span_id, start_ns AS start_time,
                ifNull(service_name, '') AS service_name,
                {AGENT_NAME_SQL} AS agent_name,
                {_text("fi.context.id")} AS context_id,
                {_text("fi.context.version_id")} AS context_version_id,
                {_text("fi.context.version_id")} AS skill_version_id,
                {_text("fi.context.requested_label")} AS requested_label,
                0 AS requested_version, '' AS via_context_version_id,
                NULL AS cached, if(name = 'context.load', 1, 0) AS is_load
            FROM spans
            WHERE project_id IN {{skill_project_ids:Array(String)}}
              AND is_deleted = 0 AND ({self.skill_window.condition})
              AND attributes['fi.context.id'] = {{resource_id:String}}
              AND {stamped} IN {{context_identities:Array(String)}}
              AND (name != 'context.load' OR status != 'ERROR')
              {self.loads.denied_span_sql()}
            LIMIT {FACT_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        params = {
            **self.params,
            "resource_id": str(resource_id),
            "context_identities": identity_keys(identities),
        }
        return RuntimeStatement(sql, params)

    def _member_spans_sql(
        self, columns: str, pairs: Sequence[tuple[str, str]], params: dict[str, Any]
    ) -> str:
        """The live spans of whole traces, not only those in the load window."""
        params["skill_project_ids"] = sorted({project for project, _ in pairs})
        traces = list(dict.fromkeys(trace for _, trace in pairs))
        indexed = ""
        if len(traces) <= INDEXED_IDS:
            params["member_traces"] = traces
            indexed = " AND trace_id IN {member_traces:Array(String)}"
        # Trace ids can repeat across projects, so the pair is what is matched.
        params["member_keys"] = [f"{project}\n{trace}" for project, trace in pairs]
        return f"""(
            SELECT member_spans.* FROM (
                SELECT project_id, trace_id, span_id, start_ns,
                    concat(project_id, '\\n', trace_id) AS member_key, {columns}
                FROM spans
                WHERE project_id IN {{skill_project_ids:Array(String)}}
                  AND is_deleted = 0{indexed}
            ) AS member_spans
            LEFT SEMI JOIN (
                SELECT arrayJoin({{member_keys:Array(String)}}) AS wanted_key
            ) AS wanted ON wanted.wanted_key = member_spans.member_key
        )"""  # noqa: S608 - fragments built in code; values are bound

    def build_usage_spans(
        self, *, members: Iterable[tuple[Any, str]]
    ) -> RuntimeStatement:
        """Every live span of the member traces, not just those started in the
        load window; ``FACT_SENTINEL`` rows mean excess."""
        params = self.params
        source = self._member_spans_sql(
            f"""ifNull(parent_span_id, '') AS parent, status, duration_ms,
                    cost_usd, total_tokens, {SKILL_VERSION_IDS_SQL} AS version_ids,
                    {_text("fi.context.version_id")} AS context_version_id""",
            _members(members, self.project_ids),
            params,
        )
        sql = f"""
            SELECT project_id, trace_id, span_id AS id, parent AS parent_span_id,
                status, duration_ms AS latency_ms, cost_usd AS cost, total_tokens,
                version_ids AS skill_version_ids, start_ns AS start_time,
                context_version_id
            FROM {source} AS spans_of_members
            LIMIT {FACT_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params)

    def build_usage_evals(
        self, *, config_ids: Iterable[Any], members: Iterable[tuple[Any, str]]
    ) -> RuntimeStatement:
        """The live, not errored results of ``config_ids`` on the member traces;
        a result on any span of one counts. The configs are authorized by the
        caller. Evals name a trace by its UUID, so another id has none."""
        traces = {str(trace) for _, trace in members}
        params = {
            "config_ids": [str(config) for config in config_ids],
            "trace_ids": sorted(filter(_UUID_TEXT.fullmatch, traces)),
        }
        source = eval_rows_sql(
            "custom_eval_config_id IN {config_ids:Array(String)} "
            "AND NOT ifNull(error, false) AND ifNull(output_str, '') != 'ERROR'"
        )
        sql = f"""
            SELECT eval_trace AS trace_id,
                nullIf(eval_span, '') AS observation_span_id, config_id,
                output_float, output_bool, output_str
            FROM {source} AS scored
            LEFT SEMI JOIN (
                SELECT arrayJoin({{trace_ids:Array(String)}}) AS wanted_trace
            ) AS wanted ON wanted.wanted_trace = scored.eval_trace
            LIMIT {FACT_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params)

    # -- the library

    def build_library_counts(
        self, *, verified_identities: Iterable[Sequence[Any]]
    ) -> RuntimeStatement:
        """Per skill, the traces with a verified load in the window."""
        sql = f"""
            SELECT skill_id, uniqExact(tuple(project_id, trace_id)) AS traces
            FROM {self.loads.rows_sql()} AS loads
            WHERE identity_key IN {{verified:Array(String)}}
            GROUP BY skill_id ORDER BY skill_id
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, self._verified(verified_identities))

    def build_library_loaded(
        self, *, verified_identities: Iterable[Sequence[Any]]
    ) -> RuntimeStatement:
        """Skills with a verified live load in the window, each once."""
        sql = f"""
            SELECT DISTINCT skill_id FROM {self.loads.rows_sql()} AS loads
            WHERE identity_key IN {{verified:Array(String)}}
            ORDER BY skill_id LIMIT {FACT_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, self._verified(verified_identities))

    def build_mismatch_counts(
        self, *, skill_id: Any, verified_identities: Iterable[Sequence[Any]]
    ) -> RuntimeStatement:
        """The logical loads of a skill, and their traces, whose version or
        digest is none of the catalogue's."""
        sql = f"""
            SELECT uniqExact(tuple(project_id, trace_id, skill_version_id, evidence))
                    AS loads,
                uniqExact(tuple(project_id, trace_id)) AS traces
            FROM {self.loads.rows_sql()} AS loads
            WHERE skill_id = {{skill_id:String}}
              AND identity_key NOT IN {{verified:Array(String)}}
        """  # noqa: S608 - fragments built in code; values are bound
        params = {**self._verified(verified_identities), "skill_id": str(skill_id)}
        return RuntimeStatement(sql, params)

    # -- the loads of given traces

    def build_trace_loads(
        self, *, trace_ids: Iterable[str], failed: bool = False
    ) -> RuntimeStatement:
        """The loads of up to 100 traces of one project, in time order. The row
        cap is a rejection sentinel: the caller must reject
        ``TRACE_LOAD_SENTINEL`` rows, never publish a prefix as all loads."""
        traces = list(dict.fromkeys(trace_ids))
        if len(self.project_ids) != 1 or not 1 <= len(traces) <= INDEXED_IDS:
            raise ValueError(
                "Load hydration requires one project and one to 100 traces"
            )
        _require_trace_ids(traces)
        fields = (
            "skill_name, error_type, requested_label, requested_version, context_id, "
            "context_version_id"
            if failed
            else "skill_id, skill_version_id, skill_digest, requested_label, "
            "requested_version, evidence, cached, root_file, context_id, "
            "context_version_id, via_context_version_id, binding_id"
        )
        source = self.loads.rows_sql(
            failed=failed, spans=" AND trace_id IN {trace_ids:Array(String)}"
        )
        sql = f"""
            SELECT project_id, trace_id, span_id, start_time, service_name,
                agent_name, {fields}
            FROM {source} AS loads
            ORDER BY start_time, span_id LIMIT {TRACE_LOAD_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, {**self.params, "trace_ids": traces})

    def build_member_loads(
        self, *, members: Iterable[tuple[Any, str]]
    ) -> RuntimeStatement:
        """The distinct identities loaded in each of the cohort's traces. Only
        identity columns return: no names, inputs, outputs or attributes. The
        caller must reject ``MEMBER_LOAD_LIMIT + 1`` rows."""
        pairs = _members(
            ((uuid.UUID(str(project)), trace) for project, trace in members),
            self.project_ids,
        )
        if not pairs:
            raise ValueError("Member loads require at least one trace")
        _require_trace_ids([trace for _, trace in pairs])
        sql = f"""
            SELECT DISTINCT project_id, trace_id, skill_id, skill_version_id,
                skill_digest
            FROM (
                SELECT project_id, trace_id, skill_id, skill_version_id,
                    skill_digest, concat(project_id, '\\n', trace_id) AS member_key
                FROM {self.loads.rows_sql()} AS loads
            ) AS loaded
            WHERE member_key IN {{member_keys:Array(String)}}
            ORDER BY project_id, trace_id, skill_id, skill_version_id, skill_digest
            LIMIT {MEMBER_LOAD_LIMIT + 1}
        """  # noqa: S608 - fragments built in code; values are bound
        keys = [f"{project}\n{trace}" for project, trace in pairs]
        return RuntimeStatement(sql, {**self.params, "member_keys": keys})

    def build_latest_load(
        self, *, resource_id: Any, kind: str, version_ids: Iterable[Any]
    ) -> RuntimeStatement:
        """Newest live load, not a fetch, a context link or a stamped child."""
        if kind not in {"skill", "agent_context"}:
            raise ValueError("Unknown runtime resource kind")
        params = {
            **self.params,
            "resource_id": str(uuid.UUID(str(resource_id))),
            "version_ids": [str(uuid.UUID(str(value))) for value in version_ids],
        }
        if kind == "skill":
            source, version, resource = (
                self.loads.rows_sql(),
                "skill_version_id",
                "skill_id",
            )
        else:
            # A context with no skill loads must still be detectable.
            version, resource = "context_version_id", "context_id"
            source = f"""(
                SELECT project_id, span_id, start_ns AS start_time,
                    ifNull(service_name, '') AS load_service,
                    {AGENT_NAME_SQL} AS agent_name,
                    {_text("fi.context.id")} AS context_id,
                    {_text("fi.context.version_id")} AS context_version_id
                FROM spans
                WHERE project_id IN {{skill_project_ids:Array(String)}}
                  AND name = 'context.load' AND status != 'ERROR'
                  AND is_deleted = 0 AND ({self.skill_window.condition})
            )"""  # noqa: S608 - fragments built in code; values are bound
        sql = f"""
            SELECT project_id, {version} AS version_id, start_time,
                load_service AS service_name, agent_name, span_id
            FROM {source} AS loads
            WHERE {resource} = {{resource_id:String}}
              AND {version} IN {{version_ids:Array(String)}}
            ORDER BY start_time DESC, span_id DESC LIMIT 1
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params)

    # -- one version's cohort

    def build_cohort_metrics(
        self,
        *,
        skill_id: Any,
        version_id: Any,
        digest: str,
        agent: tuple[Any, str, str] | None = None,
    ) -> RuntimeStatement:
        """Exact core metrics for ONE verified version, optionally one agent.

        Loads select the cohort in the half-open load window; all live spans of
        those traces contribute cost, including roots started before the load.
        A trace's root is its earliest root span. Eval aggregation is separate.
        """
        params = {
            **self.params,
            "verified": identity_keys([(skill_id, version_id, digest)]),
            "version_id": str(version_id),
        }
        where = "identity_key IN {verified:Array(String)}"
        if agent is not None:
            where += f" AND {self._agent_sql(agent, params)}"
        stamped = "indexOf(version_ids, {version_id:String}) > 0"
        sql = f"""
            WITH loads AS (
                SELECT project_id, trace_id, span_id, start_time, cached, evidence,
                    concat(project_id, '\\n', trace_id) AS member_key
                FROM {self.loads.rows_sql()} AS every_load
                WHERE {where}
            ), live_spans AS (
                SELECT member_key, span_id, start_ns, parent, status, duration_ms,
                    cost_usd, total_tokens, version_ids
                FROM (
                    SELECT concat(project_id, '\\n', trace_id) AS member_key,
                        span_id, start_ns, ifNull(parent_span_id, '') AS parent,
                        status, duration_ms, cost_usd, total_tokens,
                        {SKILL_VERSION_IDS_SQL} AS version_ids
                    FROM spans
                    WHERE project_id IN {{skill_project_ids:Array(String)}}
                      AND is_deleted = 0
                ) AS project_spans
                LEFT SEMI JOIN (SELECT DISTINCT member_key AS wanted_key FROM loads)
                    AS members ON members.wanted_key = project_spans.member_key
            ), per_trace AS (
                SELECT member_key, countIf(parent = '') AS roots,
                    argMinIf(status, tuple(start_ns, span_id), parent = '')
                        AS root_status,
                    argMinIf(duration_ms, tuple(start_ns, span_id), parent = '')
                        AS root_latency,
                    countIf(status = 'ERROR') AS errors,
                    sum(cost_usd) AS trace_cost, sum(total_tokens) AS trace_tokens,
                    sumIf(cost_usd, {stamped}) AS scope_cost,
                    countIf({stamped}) AS stamped_spans
                FROM live_spans GROUP BY member_key
            ), metrics AS (
                SELECT count() AS traces, countIf(roots = 0) AS incomplete,
                    countIf(roots > 0) AS rooted,
                    countIf(roots > 0 AND root_status = 'ERROR') AS failed_count,
                    countIf(errors > 0) AS errors_any_span,
                    quantileExactIf(0.5)(root_latency, roots > 0) AS latency_p50,
                    quantileExactIf(0.95)(root_latency, roots > 0) AS latency_p95,
                    sum(trace_cost) AS cost_total,
                    quantileExact(0.5)(trace_cost) AS cost_p50,
                    sum(trace_tokens) AS tokens_total,
                    sum(scope_cost) AS scope_cost_total,
                    countIf(stamped_spans > 0) AS stamped_traces
                FROM per_trace
            ), load_metrics AS (
                SELECT count() AS loads, avg(first_cached) AS cached_share,
                    min(first_at) AS first_seen, max(last_at) AS last_seen
                FROM (
                    SELECT member_key, evidence,
                        argMin(cached, tuple(start_time, span_id)) AS first_cached,
                        min(start_time) AS first_at, max(start_time) AS last_at
                    FROM loads GROUP BY member_key, evidence
                ) AS logical_loads
            ), overhead AS (
                SELECT quantileExact(0.5)(live_spans.duration_ms)
                    AS load_overhead_ms_p50
                FROM live_spans
                INNER JOIN loads ON loads.member_key = live_spans.member_key
                    AND loads.span_id = live_spans.span_id
            )
            SELECT * FROM metrics CROSS JOIN load_metrics CROSS JOIN overhead
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params, _cohort_metrics)


def _share(part: Any, whole: Any) -> float | None:
    return float(part or 0) / float(whole) if whole else None


def _cohort_metrics(rows: list[Row]) -> list[Row]:
    """The rates and means of a cohort, ``None`` where nothing divides them."""
    for row in timed(rows):
        traces, rooted = row["traces"], row.pop("rooted")
        row["failed_rate"] = _share(row["failed_count"], rooted)
        row["cost_total"] = row["cost_total"] or 0
        row["tokens_total"] = row["tokens_total"] or 0
        row["scope_cost_total"] = row["scope_cost_total"] or 0
        row["cost_mean"] = _share(row["cost_total"], traces)
        row["tokens_mean"] = _share(row["tokens_total"], traces)
        row["scope_coverage"] = _share(row.pop("stamped_traces"), traces)
    return rows


def _require_trace_ids(trace_ids: Iterable[Any]) -> None:
    if any(
        not isinstance(value, str)
        or not value
        or len(value) > MEMBER_TRACE_ID_MAX_LENGTH
        for value in trace_ids
    ):
        raise ValueError("Invalid trace id")


__all__ = [
    "FACT_SENTINEL",
    "MEMBER_LOAD_LIMIT",
    "MEMBER_TRACE_ID_MAX_LENGTH",
    "SKILL_COUNT_ONLY_SQL",
    "SKILL_VALID_BATCH_SQL",
    "SKILL_VERSION_IDS_SQL",
    "TRACE_LOAD_SENTINEL",
    "RuntimeReadSession",
    "RuntimeResult",
    "RuntimeStatement",
    "SkillLoadSource",
    "SkillLoadViaExclusions",
    "SkillRuntimeQueryBuilder",
    "identity_keys",
    "resolve_skill_load_via_exclusions",
    "skill_load_via_exclusion_sql",
]
