"""Trace-scoped skill evidence, the SKILL filter contract, and exact metrics of
a whole filtered cohort.

A SKILL filter item describes ONE load: the items of a ``group`` hold of the
same ``skill.load`` span, not of any spans of the trace. A trace is in the
cohort when every group holds. A negative item (``not_equals``, ``not_in``) is
the absence of a matching load, never a load with another value.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from itertools import islice
from typing import Any

from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError,
    TrajectDbFilterCompiler,
)
from tracer.services.trajectdb.query_builders.skill_runtime import (
    INDEXED_IDS,
    ROOT_SQL,
    SKILL_VALID_BATCH_SQL,
    SKILL_VERSION_IDS_SQL,
    TRACE_LOAD_SENTINEL,
    Row,
    RuntimeStatement,
    SkillLoadSource,
    SkillRuntimeQueryBuilder,
    identity_keys,
    timed,
)
from tracer.services.trajectdb.skill_bounds import SkillEvidenceWindow, is_time_filter

# A cohort read that cannot represent the filters it was given.
UnsupportedFilterShapeError = FilterTranslationError

# The same contract is used by serializers and all Observe compilers:
# column id -> (column of a load, value type, operators).
SKILL_FILTER_COLUMNS: dict[str, tuple[str | None, str, frozenset[str]]] = {
    column: (source, kind, frozenset(ops.split()))
    for column, source, kind, ops in (
        ("skill.id", "skill_id", "text", "equals in not_in not_equals"),
        ("skill.version_id", "skill_version_id", "text", "equals in not_in not_equals"),
        ("skill.name", "skill_name", "text", "equals in contains"),
        ("skill.version", "skill_version", "number", "equals in gte lte"),
        ("skill.requested_label", "requested_label", "text", "equals in"),
        ("skill.digest", "skill_digest", "text", "equals"),
        ("skill.evidence", "evidence", "text", "in"),
        ("skill.agent", "agent_name", "text", "equals in"),
        ("skill.service", "load_service", "text", "equals in"),
        ("skill.context_id", "context_id", "text", "equals in"),
        ("skill.context_version_id", "context_version_id", "text", "equals in"),
        ("skill.binding_id", "binding_id", "text", "equals in"),
        # "<version id>:<ordinal>" of a file in the authorized published version.
        ("skill.file", None, "text", "equals in"),
        ("skill.in_scope", None, "text", "equals in"),
        ("skill.load_result", None, "text", "equals"),
        ("skill.root_status", None, "text", "equals"),
        ("skill.trace_cohort", None, "text", "equals"),
    )
}
_SKILL_FAILED_COLUMNS = frozenset(
    {
        "skill.id",
        "skill.name",
        "skill.requested_label",
        "skill.agent",
        "skill.service",
        "skill.context_id",
        "skill.context_version_id",
        "skill.load_result",
        "skill.root_status",
        "skill.trace_cohort",
    }
)
_CHOICES = {
    "skill.load_result": {"loaded", "failed"},
    "skill.root_status": {"error", "ok"},
    "skill.evidence": {"delivered", "agent_read", "declared"},
}
_NEGATIVE = frozenset({"not_equals", "not_in"})
# What selects a trace by itself, not by one of its loads.
_TRACE_SELECTORS = frozenset({"skill.trace_cohort", "skill.root_status"})
# Filter values name one published file of one version: "<version id>:<ordinal>".
_SKILL_FILE_VALUE_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):(0|[1-9][0-9]{0,5})"
)
# Bound the published file rows one skill.file filter reads from Postgres, and
# the keys it binds.
SKILL_FILE_INDEX_LIMIT = 20_000
SKILL_FILE_KEY_LIMIT = 512


# -- the filter contract ------------------------------------------------------------


def is_skill_filter(item: object) -> bool:
    if not isinstance(item, Mapping):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    return (
        isinstance(config, Mapping)
        and (config.get("col_type") or config.get("colType")) == "SKILL"
    )


def _values(item: Mapping[str, Any]) -> list[Any]:
    value = item["filter_config"]["filter_value"]
    return value if isinstance(value, list) else [value]


def validate_skill_filter_item(item: Mapping[str, Any]) -> None:
    """Validate canonical SKILL items; never coerce bools or string versions."""
    key = item.get("column_id")
    config = item.get("filter_config") or {}
    if key not in SKILL_FILTER_COLUMNS:
        raise ValueError("Unknown SKILL column_id")
    group = item.get("group", 0)
    if type(group) is not int or not 0 <= group <= 2147483647:
        raise ValueError("SKILL group must be a non-negative 32-bit integer")
    _, kind, ops = SKILL_FILTER_COLUMNS[key]
    op = config.get("filter_op")
    if config.get("filter_type") != kind or op not in ops:
        raise ValueError(f"Unsupported type or operator for {key}")
    value = config.get("filter_value")
    values = value if op in {"in", "not_in"} else [value]
    if not isinstance(values, list) or not values or len(values) > 1000:
        raise ValueError("SKILL membership requires a non-empty bounded list")
    for member in values:
        if kind == "number":
            if type(member) is not int or not 1 <= member <= 4294967295:
                raise ValueError("skill.version must be a positive UInt32 integer")
        elif not isinstance(member, str) or len(member.encode("utf-8")) > 16384:
            raise ValueError("SKILL text values must be bounded strings")
        elif not member and key not in {"skill.agent", "skill.service"}:
            raise ValueError(f"{key} requires a non-empty value")
    if key in _CHOICES and any(member not in _CHOICES[key] for member in values):
        raise ValueError(f"Invalid value for {key}")
    if key == "skill.file" and not all(map(_SKILL_FILE_VALUE_RE.fullmatch, values)):
        # Never echo the value: it is free text until it parses.
        raise ValueError("Invalid value for skill.file")
    if "attribute_value_types" in config:
        raise ValueError("SKILL filters do not accept attribute_value_types")


def validate_skill_filter_groups(
    filters: Iterable[Mapping[str, Any]],
) -> dict[int, list[Mapping[str, Any]]]:
    """The SKILL items of ``filters`` by group, or ``ValueError``."""
    groups: dict[int, list[Mapping[str, Any]]] = {}
    items = [item for item in filters if is_skill_filter(item)]
    for item in items:
        validate_skill_filter_item(item)
        groups.setdefault(item.get("group", 0), []).append(item)
    if items and all(item["column_id"] == "skill.root_status" for item in items):
        raise ValueError("skill.root_status requires another SKILL item")
    for members in groups.values():
        results = {
            item["filter_config"]["filter_value"]
            for item in members
            if item["column_id"] == "skill.load_result"
        }
        if len(results) > 1:
            raise ValueError("A SKILL group cannot be both loaded and failed")
        keys = {item["column_id"] for item in members}
        if "failed" in results and keys - _SKILL_FAILED_COLUMNS:
            raise ValueError(
                "Failed loads have no version, digest, evidence, binding or scope"
            )
        if "skill.version" in keys and not any(
            item["column_id"] in {"skill.id", "skill.name"}
            and item["filter_config"]["filter_op"] not in _NEGATIVE
            for item in members
        ):
            raise ValueError(
                "skill.version requires skill.id or skill.name in the same group"
            )
    return groups


def resolve_failed_skill_names(
    skill_ids: Iterable[str], project_ids: Sequence[str]
) -> list[tuple[str, str]]:
    """The names of ``skill_ids``, ONLY inside each project's workspace, as
    ``(project, name)``: a failed load reports a name and no identity, and two
    workspaces can have a skill of the same name."""
    from model_hub.models.skills_hub import HubSkill
    from tracer.models.project import Project

    identifiers = []
    for value in skill_ids:
        try:
            identifiers.append(str(uuid.UUID(value)))
        except (ValueError, TypeError, AttributeError):
            continue
    if not identifiers:
        return []
    projects = list(
        Project.no_workspace_objects.filter(
            id__in=project_ids, deleted=False
        ).values_list("id", "workspace_id")
    )
    skills = list(
        HubSkill.no_workspace_objects.filter(
            id__in=identifiers,
            workspace_id__in=[workspace for _, workspace in projects],
            deleted=False,
        ).values_list("workspace_id", "name")
    )
    return [
        (str(project), name)
        for project, workspace in projects
        for skill_workspace, name in skills
        if workspace == skill_workspace
    ]


def resolve_skill_file_keys(
    values: Iterable[str], project_ids: Sequence[str]
) -> list[tuple[str, str, str, str, str]]:
    """Resolve "<version id>:<ordinal>" to ``(project, skill, version, digest,
    ordinal)``.

    Only for projects in the skill's own workspace. A project with no
    workspace, an unknown or foreign version, or an out-of-range ordinal
    resolves to nothing. No path leaves Postgres.
    """
    from django.db.models import F

    from model_hub.selectors.skills_hub_v12 import cohort_skill_versions
    from model_hub.services.skills_hub.errors import SkillsHubError
    from model_hub.services.skills_hub.runtime_files import version_file_index
    from tracer.models.project import Project

    wanted: dict[str, set[int]] = {}
    for value in values:
        if (match := _SKILL_FILE_VALUE_RE.fullmatch(str(value))) is not None:
            wanted.setdefault(match[1], set()).add(int(match[2]))
    if not wanted:
        return []
    projects = list(
        Project.no_workspace_objects.filter(
            id__in=project_ids,
            deleted=False,
            workspace__organization_id=F("organization_id"),
        ).values_list("id", "workspace_id", "organization_id")
    )
    workspaces: dict[Any, set[Any]] = {}
    for _, workspace, organization in projects:
        workspaces.setdefault(organization, set()).add(workspace)
    versions = sorted(
        (
            version
            for organization, scope in workspaces.items()
            for version in cohort_skill_versions(
                organization_id=organization, workspace_ids=list(scope)
            )
            .filter(pk__in=wanted)
            .select_related("skill")
        ),
        key=lambda version: version.id,
    )
    try:
        index = version_file_index(versions, limit=SKILL_FILE_INDEX_LIMIT)
    except SkillsHubError as exc:
        raise UnsupportedFilterShapeError(
            "Choose fewer skill files to filter on."
        ) from exc
    keys = list(
        islice(
            (
                (str(project), str(v.skill_id), str(v.pk), v.digest, str(ordinal))
                for project, workspace, _ in projects
                for v in versions
                if v.skill.workspace_id == workspace
                for ordinal in sorted(wanted[str(v.pk)])
                if ordinal < len(index[str(v.pk)])
            ),
            SKILL_FILE_KEY_LIMIT + 1,
        )
    )
    if len(keys) > SKILL_FILE_KEY_LIMIT:
        raise UnsupportedFilterShapeError("Choose fewer skill files to filter on.")
    return keys


def _stored_cohort(token: str, project_id: str) -> list[str]:
    from tracer.services.read_deadlines.runtime_cohorts import resolve_cohort

    _, trace_ids = resolve_cohort(token, [project_id])
    return [str(trace) for trace in trace_ids]


# -- the traces a filter selects ------------------------------------------------------


class SkillTraceFilter:
    """The traces of one project that the SKILL groups of ``filters`` select.

    ``ctes`` and ``traces_sql()`` (a relation with one column, ``trace_id``) go
    into one statement, bound by ``params``. Successful loads count only with
    an identity of ``verified_identities``; failed ones have none.
    ``root_statuses`` are left to the caller, which reads the roots.
    """

    def __init__(
        self,
        project_id: str,
        filters: Iterable[Mapping[str, Any]],
        window: SkillEvidenceWindow,
        verified_identities: Iterable[Sequence[Any]],
        exclusions: Any = None,
    ) -> None:
        self.project_id = str(project_id)
        self.window = window
        try:
            self.groups = validate_skill_filter_groups(filters)
        except ValueError as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        self._loads = SkillLoadSource([project_id], window, exclusions)
        self.params: dict[str, Any] = dict(self._loads.params)
        self.root_statuses: set[str] = set()
        # Trace sets: named by a stored cohort, with a load, without one.
        self._cohorts: list[str] = []
        self._required: list[str] = []
        self._absent: list[str] = []
        self._outcomes: set[str] = set()
        for members in self.groups.values():
            self._add_group(members)
        self.ctes: list[str] = []
        if "loaded" in self._outcomes:
            self.params["verified"] = identity_keys(verified_identities)
            self.ctes.append(
                f"loaded AS (SELECT * FROM {self._loads.rows_sql()} AS every_load "  # noqa: S608
                "WHERE identity_key IN {verified:Array(String)})"
            )
        if "failed" in self._outcomes:
            self.ctes.append(
                f"failed AS (SELECT * FROM {self._loads.rows_sql(failed=True)} "  # noqa: S608
                "AS every_failure)"
            )

    def _bind(self, value: Any, kind: str = "String") -> str:
        name = f"skill_value_{len(self.params)}"
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def _add_group(self, members: Sequence[Mapping[str, Any]]) -> None:
        failed = any(
            item["column_id"] == "skill.load_result" and _values(item) == ["failed"]
            for item in members
        )
        source = "failed" if failed else "loaded"
        positives: list[str] = []
        negatives: list[str] = []
        files: list[str] = []
        about_loads = False
        for item in members:
            key = item["column_id"]
            if key == "skill.root_status":
                self.root_statuses.update(_values(item))
                continue
            if key == "skill.trace_cohort":
                self._add_cohort(_values(item)[0])
                continue
            if key == "skill.in_scope":
                raise UnsupportedFilterShapeError("skill.in_scope is span-grain only")
            about_loads = True
            if key == "skill.load_result":
                continue
            if key == "skill.file":
                files.append(self._file_sql(item))
            elif item["filter_config"]["filter_op"] in _NEGATIVE:
                negatives.append(self._load_sql(item, failed=failed))
            else:
                positives.append(self._load_sql(item, failed=failed))
        if not about_loads:
            return
        self._outcomes.add(source)
        positive = " AND ".join(positives) or "1 = 1"
        if files:
            # The batches of one load may each report other files. Each file may
            # be in any of them, but the other selectors hold of one batch.
            def matching(condition: str) -> str:
                hits = " AND ".join(f"countIf({file}) > 0" for file in files)
                return (
                    f"SELECT trace_id FROM {source} "  # noqa: S608
                    "GROUP BY trace_id, identity_key, evidence "
                    f"HAVING {hits} AND countIf({condition}) > 0"
                )
        else:

            def matching(condition: str) -> str:
                return f"SELECT trace_id FROM {source} WHERE {condition}"  # noqa: S608

        only_excludes = (
            negatives
            and not positives
            and not files
            and all(
                item["column_id"] in _TRACE_SELECTORS
                or item["filter_config"]["filter_op"] in _NEGATIVE
                for item in members
            )
        )
        if not only_excludes:
            self._required.append(matching(positive))
        self._absent.extend(matching(f"{positive} AND {one}") for one in negatives)

    def _add_cohort(self, token: str) -> None:
        try:
            traces = _stored_cohort(token, self.project_id)
        except ValueError as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        bound = self._bind(traces, "Array(String)")
        self._cohorts.append(f"SELECT arrayJoin({bound}) AS trace_id")

    def _load_sql(self, item: Mapping[str, Any], *, failed: bool) -> str:
        key, config = item["column_id"], item["filter_config"]
        column, kind, _ = SKILL_FILTER_COLUMNS[key]
        op, values = config["filter_op"], _values(item)
        if failed and key == "skill.id":
            names = resolve_failed_skill_names(values, [self.project_id])
            bound = self._bind([name for _, name in names], "Array(String)")
            return f"skill_name IN {bound}"
        scalar = "Int64" if kind == "number" else "String"
        if op in {"in", "not_in"}:
            return f"{column} IN {self._bind(values, f'Array({scalar})')}"
        bound = self._bind(values[0], scalar)
        if op == "contains":
            return f"positionUTF8({column}, {bound}) > 0"
        # A negative operator selects the loads whose absence it asks for.
        compare = {"gte": ">=", "lte": "<="}.get(op, "=")
        return f"{column} {compare} {bound}"

    def _file_sql(self, item: Mapping[str, Any]) -> str:
        keys = resolve_skill_file_keys(_values(item), [self.project_id])
        read = ["\n".join(key[1:]) for key in keys if key[0] == self.project_id]
        bound = self._bind(read, "Array(String)")
        return (
            f"{SKILL_VALID_BATCH_SQL} AND arrayExists(file -> indexOf({bound}, "
            "concat(identity_key, '\\n', toString(file))) > 0, files_read_ordinals)"
        )

    def traces_sql(self) -> str:
        """Every required set, less every absent one. With no load to require,
        the traces are those with a live span in the window: a cohort of
        exclusions includes traces that never loaded a skill."""
        required = [*self._cohorts, *self._required]
        if not self._required:
            required.append(
                "SELECT trace_id FROM spans "  # noqa: S608
                "WHERE project_id IN {skill_project_ids:Array(String)} "
                f"AND is_deleted = 0 AND ({self.window.condition}) AND trace_id != ''"
            )
        first, *others = required
        sql = f"SELECT DISTINCT trace_id FROM ({first}) AS r"  # noqa: S608
        for kind, sets in (("SEMI", others), ("ANTI", self._absent)):
            for one in sets:
                sql = (
                    f"SELECT kept.trace_id AS trace_id FROM ({sql}) AS kept "  # noqa: S608
                    f"LEFT {kind} JOIN (SELECT DISTINCT trace_id AS other_trace "
                    f"FROM ({one}) AS o) AS other "
                    "ON other.other_trace = kept.trace_id"
                )
        return sql


# -- the builder ----------------------------------------------------------------------


class TraceSkillsQueryBuilder(SkillRuntimeQueryBuilder):
    def build_spans(self, *, trace_ids: Iterable[str]) -> RuntimeStatement:
        """Every live span of up to 100 traces, in start order: ``id``,
        ``start_time``, ``name``, ``status``, the skill versions it ran under
        (``version_ids``), and, of a context's own load, its identity
        (``attrs``) and the skill versions the context links (``attributes``,
        JSON). ``TRACE_LOAD_SENTINEL`` rows mean excess."""
        traces = list(dict.fromkeys(trace_ids))
        if not 1 <= len(traces) <= INDEXED_IDS:
            raise ValueError("Span hydration requires one to 100 traces")
        context = ", ".join(
            f"ifNull(toString(attributes['fi.context.{name}']), '') AS context_{name}"
            for name in ("id", "version_id", "digest")
        )
        sql = f"""
            SELECT span_id AS id, start_ns AS start_time, name, status,
                {SKILL_VERSION_IDS_SQL} AS version_ids, {context},
                if(name = 'context.load', JSONExtractArrayRaw(
                    ifNull(attributes_extra, ''),
                    'fi.context.linked_skill_version_ids'),
                    CAST([] AS Array(String))) AS linked
            FROM spans
            WHERE project_id IN {{skill_project_ids:Array(String)}}
              AND trace_id IN {{trace_ids:Array(String)}} AND is_deleted = 0
            ORDER BY start_ns, span_id LIMIT {TRACE_LOAD_SENTINEL}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, {**self.params, "trace_ids": traces}, _span_rows)

    def build_summary(
        self,
        *,
        filters: Sequence[Mapping[str, Any]],
        verified_identities: Iterable[Sequence[Any]],
    ) -> RuntimeStatement:
        """One row over the traces that match every filter: ``traces``,
        ``incomplete`` (no root), ``failed_count`` and ``failed_rate`` (by the
        root, of the traces with one), ``latency_p95`` of the roots and
        ``cost_mean``.

        Time filters narrow the load window; roots and costs are never clipped
        to it. Another filter matches a trace when any live span of it does.
        The window's traces are read in one exact statement; a cohort too large
        for the server fails with its own limit, never as a partial population.
        """
        project_id = self.project_ids[0]
        try:
            window = SkillEvidenceWindow.from_bounds(self.start, self.end, filters)
        except ValueError as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        selected = SkillTraceFilter(
            project_id, filters, window, verified_identities, self.exclusions
        )
        matches, other_params = _span_matches(filters, project_id)
        params = {**other_params, **selected.params, "project_id": project_id}
        kept = [f"any_{index} = 1" for index in range(len(matches))]
        if len(selected.root_statuses) > 1:
            kept.append("0 = 1")  # one root cannot be both
        elif selected.root_statuses:
            equal = "=" if "error" in selected.root_statuses else "!="
            kept.append(f"roots > 0 AND root_status {equal} 'ERROR'")
        flags = "".join(
            f", if({match}, 1, 0) AS match_{index}"
            for index, match in enumerate(matches)
        )
        maxima = "".join(
            f", max(match_{index}) AS any_{index}" for index in range(len(matches))
        )
        ctes = "".join(f"{cte}, " for cte in selected.ctes)
        sql = f"""
            WITH {ctes}members AS ({selected.traces_sql()}
            ), member_spans AS (
                SELECT every_span.* FROM (
                    SELECT s.trace_id AS member_trace, s.span_id AS span_id,
                        s.start_ns AS start_ns,
                        if({ROOT_SQL.replace("parent_span_id", "s.parent_span_id")},
                            1, 0) AS is_root,
                        s.status AS span_status, s.duration_ms AS latency_ms,
                        s.cost_usd AS cost{flags}
                    FROM spans AS s
                    WHERE s.project_id = {{project_id:String}} AND s.is_deleted = 0
                ) AS every_span
                LEFT SEMI JOIN members ON members.trace_id = every_span.member_trace
            ), per_trace AS (
                SELECT member_trace, countIf(is_root = 1) AS roots,
                    argMinIf(span_status, tuple(start_ns, span_id), is_root = 1)
                        AS root_status,
                    argMinIf(latency_ms, tuple(start_ns, span_id), is_root = 1)
                        AS root_latency,
                    sum(cost) AS trace_cost{maxima}
                FROM member_spans GROUP BY member_trace
            )
            SELECT count() AS traces, countIf(roots = 0) AS incomplete,
                countIf(roots > 0) AS rooted,
                countIf(roots > 0 AND root_status = 'ERROR') AS failed_count,
                quantileExactIf(0.95)(root_latency, roots > 0) AS latency_p95,
                sum(trace_cost) AS cost_total
            FROM per_trace
            WHERE {" AND ".join(kept) or "1 = 1"}
        """  # noqa: S608 - fragments built in code; values are bound
        return RuntimeStatement(sql, params, _summary_row)


def _span_matches(
    filters: Iterable[Mapping[str, Any]], project_id: str
) -> tuple[list[str], dict[str, Any]]:
    """A predicate over ``spans AS s`` per filter that is neither a SKILL item
    nor a time filter, by the shared Observe compiler."""
    compiler = TrajectDbFilterCompiler(alias="s", project_id=project_id)
    matches: list[str] = []
    params: dict[str, Any] = {}
    for item in filters:
        if is_skill_filter(item) or is_time_filter(item):
            continue
        try:
            predicate, params = compiler.compile([dict(item)], strict=True)
        except NameError as exc:
            # The compiler's own refusal of an unknown column raises this today
            # (``strict`` is not defined where it is read).
            raise UnsupportedFilterShapeError("Unsupported filter column") from exc
        matches.append(predicate)
    return matches, dict(params)


def _summary_row(rows: list[Row]) -> list[Row]:
    for row in rows:
        rooted, cost = row.pop("rooted"), row.pop("cost_total")
        row["failed_rate"] = row["failed_count"] / rooted if rooted else None
        row["cost_mean"] = (cost or 0) / row["traces"] if row["traces"] else None
    return rows


def _span_rows(rows: list[Row]) -> list[Row]:
    for row in timed(rows):
        row["attrs"] = {
            f"fi.context.{name}": value
            for name in ("id", "version_id", "digest")
            if (value := row.pop(f"context_{name}"))
        }
        linked = [json.loads(value) for value in row.pop("linked")]
        row["attributes"] = json.dumps(
            {"fi.context.linked_skill_version_ids": linked} if linked else {}
        )
    return rows


__all__ = [
    "SKILL_FILE_INDEX_LIMIT",
    "SKILL_FILE_KEY_LIMIT",
    "SKILL_FILTER_COLUMNS",
    "SkillTraceFilter",
    "TraceSkillsQueryBuilder",
    "UnsupportedFilterShapeError",
    "is_skill_filter",
    "resolve_failed_skill_names",
    "resolve_skill_file_keys",
    "validate_skill_filter_groups",
    "validate_skill_filter_item",
]
