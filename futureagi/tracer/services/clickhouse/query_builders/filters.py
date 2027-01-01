"""
ClickHouse Filter Builder.

Translates the frontend filter JSON format into ClickHouse WHERE clause
fragments with parameterized values.  This module is the ClickHouse
counterpart of ``tracer.utils.filters.FilterEngine`` which operates on
Django ORM querysets.
"""

import functools
import math
import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import islice
from typing import Any, Literal, NamedTuple

from tfc.settings.skill_load_via import (
    ALL_WORKSPACES,
    SKILL_LOAD_VIA_VALUES,
    parse_skill_load_via_denylist,
    skill_load_via_denylist_digest,
)
from tracer.services.clickhouse.query_builders.voice_filter_expressions import (
    VOICE_DURATION_FILTER_EXPRESSION,
    VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS,
    voice_conversation_root_expression,
)
from tracer.services.clickhouse.skill_replay_errors import (
    SKILL_REPLAY_OVERFLOW_MESSAGE,
    SkillReplayBudgetExceeded,
)
from tracer.services.clickhouse.v2.saved_tags_flag import (
    saved_tags_enabled as _saved_tags_enabled,
)
from tracer.utils.constants import (
    LIST_OPS,
    NO_VALUE_OPS,
    RANGE_OPS,
    SPAN_ATTR_ALLOWED_OPS,
    FilterType,
)
from tracer.utils.input_output_search import (
    INPUT_OUTPUT_SEARCH_COLUMN,
    validate_input_output_search,
)
from tracer.utils.score_filter import (
    SCORE_ANSWER_KEYS_BY_TYPE,
    SCORE_FILTER_TYPE,
    parse_score_filter_value,
)
from tracer.utils.semantic_conventions import AttributeAliases

PROMPT_NAME_ATTR_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *AttributeAliases.PROMPT_TEMPLATE_NAME,
            *AttributeAliases.PROMPT_NAME,
            "prompt.name",
            "fi.prompt.name",
            "prompt_template_name",
            "langfuse.observation.prompt.name",
            "prompt_name",
        )
    )
)

PROMPT_VERSION_ATTR_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *AttributeAliases.PROMPT_TEMPLATE_VERSION,
            "llm.prompt_template.version",
            "prompt.version",
            "fi.prompt.version",
            "prompt_template_version",
            "langfuse.observation.prompt.version",
            "prompt_version",
        )
    )
)


def _prompt_attr_expression(
    string_keys: tuple[str, ...],
    *,
    number_keys: tuple[str, ...] = (),
) -> str:
    """Resolve a prompt property across OTLP, OpenInference, and legacy attrs."""
    arms = [
        f"mapContains(span_attr_str, '{key}') "
        f"AND span_attr_str['{key}'] != '', "
        f"span_attr_str['{key}']"
        for key in string_keys
    ]
    arms.extend(
        f"mapContains(span_attr_num, '{key}'), toString(span_attr_num['{key}'])"
        for key in number_keys
    )
    return f"multiIf({', '.join(arms)}, CAST(NULL AS Nullable(String)))"


class FilterTranslationError(ValueError):
    """Raised in strict mode when a filter clause cannot be translated to ClickHouse."""

    def __init__(
        self,
        message: str,
        *,
        column_id: str | None = None,
        col_type: str | None = None,
        filter_type: str | None = None,
        filter_op: str | None = None,
    ) -> None:
        super().__init__(message)
        self.column_id = column_id
        self.col_type = col_type
        self.filter_type = filter_type
        self.filter_op = filter_op


# Skill scope lives in span attributes (an array, so it lands in the
# attributes_extra JSON text); there is no dedicated spans column. The
# position() guard skips JSON parsing for the spans that carry no scope.
SKILL_VERSION_IDS_SQL = (
    "if(position(attributes_extra, '\"fi.skills.version_ids\"') > 0, "
    "JSONExtract(attributes_extra, 'fi.skills.version_ids', 'Array(String)'), "
    "CAST([], 'Array(String)'))"
)

# Keep one sentinel past the cap so an oversized batch cannot match a file.
# Invalid elements become -1; raw emitter strings never leave the query.
SKILL_FILES_READ_ORDINALS_SQL = (
    "if(position(attributes_extra, '\"fi.skill.files_read.ordinal\"') > 0, "
    "arrayMap(x -> if(length(x) <= 6 AND match(x, '^(0|[1-9][0-9]*)$'), "
    "toInt32OrZero(x), -1), "
    "arraySlice(JSONExtractArrayRaw(attributes_extra, 'fi.skill.files_read.ordinal'), 1, 33)), "
    "CAST([], 'Array(Int32)'))"
)
SKILL_VALID_BATCH_SQL = (
    "length(files_read_ordinals) <= 32 AND NOT has(files_read_ordinals, -1)"
)
SKILL_COUNT_ONLY_SQL = (
    "files_read_unmanaged BETWEEN 1 AND 2147483647 "
    "AND files_read_unmanaged = floor(files_read_unmanaged) "
    f"AND (empty(files_read_ordinals) OR NOT ({SKILL_VALID_BATCH_SQL}))"
)
SKILL_FILES_READ_KEYS_SQL = (
    f"if({SKILL_VALID_BATCH_SQL}, "
    "arrayMap(i -> tuple(toString(project_id), skill_id, skill_version_id, "
    "skill_digest, toString(i)), files_read_ordinals), "
    "CAST([], 'Array(Tuple(String, String, String, String, String))'))"
)
# Filter values name one published file of one version: "<version id>:<ordinal>".
_SKILL_FILE_VALUE_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):(0|[1-9][0-9]{0,5})"
)
# Bound the published file rows one skill.file filter reads from Postgres, and
# the keys it binds: each key is ~150 bytes of SQL once the driver renders it.
SKILL_FILE_INDEX_LIMIT = 20_000
SKILL_FILE_KEY_LIMIT = 512

_SAFE_ATTR_KEY_RE = re.compile(r"^[a-zA-Z0-9._\-]+$")

_LEGACY_OP_ALIAS = {"is": "equals", "is_not": "not_equals"}

_LITERAL_TEXT_MATCH_OPS = frozenset(
    {"contains", "not_contains", "starts_with", "ends_with"}
)

# ``has_eval`` / ``has_annotation`` / ``my_annotations`` are derived per row
# from the authoritative eval and Score relations.  The flag is computed for
# every row and is therefore never NULL, so ``is_not_null`` constrains nothing
# and ``is_null`` matches nothing.  ``not_equals`` is compiled by negating the
# requested value, never by inferring intent from the value alone.
_BOOLEAN_META_PRESENCE_CONDITIONS = {"is_null": "0 = 1", "is_not_null": "1 = 1"}

_BOOLEAN_META_VALUE_OPS = frozenset({"equals", "not_equals"})


# The same contract is used by serializers and all Observe compilers. A group
# describes ONE load row, not independent any-span attribute matches.
SKILL_FILTER_COLUMNS = {
    "skill.id": ("skill_id", "text", {"equals", "in", "not_in", "not_equals"}),
    "skill.version_id": (
        "skill_version_id",
        "text",
        {"equals", "in", "not_in", "not_equals"},
    ),
    "skill.name": ("skill_name", "text", {"equals", "in", "contains"}),
    "skill.version": ("skill_version", "number", {"equals", "in", "gte", "lte"}),
    "skill.requested_label": ("requested_label", "text", {"equals", "in"}),
    "skill.digest": ("skill_digest", "text", {"equals"}),
    "skill.evidence": ("evidence", "text", {"in"}),
    "skill.agent": ("agent_name", "text", {"equals", "in"}),
    "skill.service": ("service_name", "text", {"equals", "in"}),
    "skill.context_id": ("context_id", "text", {"equals", "in"}),
    "skill.context_version_id": ("context_version_id", "text", {"equals", "in"}),
    "skill.binding_id": ("binding_id", "text", {"equals", "in"}),
    # "<version id>:<ordinal>" of a file in the authorized published version.
    "skill.file": ("files_read_keys", "text", {"equals", "in"}),
    "skill.in_scope": (None, "text", {"equals", "in"}),
    "skill.load_result": (None, "text", {"equals"}),
    "skill.root_status": (None, "text", {"equals"}),
    "skill.trace_cohort": (None, "text", {"equals"}),
}
# Bound the ID sets used to discover historical partitions, not the result rows.
SKILL_REPLAY_BATCH_SIZE = 1024
# One statement that aggregates a whole cohort cannot page, but its keys never
# leave the server, so the client's SQL size does not bound them. Admit as many
# loads as the paged usage facts do.
SKILL_COHORT_KEY_LIMIT = 20_000
# A corrected span can reappear under another service/type/hour long after its
# first nomination. Bound request-local dedup state independently of a single
# replay page and above the largest runtime fact rejection sentinel (20,001).
_SKILL_PAGED_KEY_BUDGET = 50_000
_SKILL_PAGED_KEY_BYTES = 16 * 1024 * 1024
# The native driver escapes text into SQL (at most 2x). Leave room for caller
# binds and fixed SQL; never truncate a key to manufacture a smaller cursor.
_SKILL_CURSOR_TEXT_BYTES = 8 * 1024
_SKILL_REPLAY_ARRAY_BYTES = 96 * 1024
_SKILL_SPAN_ORDER = "project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id"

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


@dataclass(frozen=True)
class SkillEvidenceWindow:
    """Exact event-time admission window shared by skill evidence readers.

    Parameters are bound once on the outer query. Never apply this condition to
    replayed metrics, or use an excluded timestamp to hide a newer tombstone.
    """

    condition: str
    params: dict[str, Any]
    bounds: str = (
        "start_time >= fromUnixTimestamp64Micro(%(skill_window_start_us)s) "
        "AND start_time < fromUnixTimestamp64Micro(%(skill_window_end_us)s)"
    )
    # A cohort may additionally require a catalogue match on successful loads.
    loaded_identity_condition: str | None = None
    # Load keys one embedded replay admits; None means one replay batch.
    max_load_keys: int | None = None

    @classmethod
    def from_bounds(cls, start: datetime, end: datetime, filters=()):
        # Widgets pass the chart's explicit display range separately from its
        # canonical filters. Intersect them before admitting a load or witness;
        # the caller can still display the full axis and replay entire traces.
        bounded_filters = [
            *filters,
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [start.isoformat(), end.isoformat()],
                },
            },
        ]
        return cls.from_filters(bounded_filters)

    @classmethod
    def from_filters(cls, filters):
        from tracer.services.clickhouse.query_builders.base import (
            BaseQueryBuilder,
            _unix_microseconds,
        )

        window = BaseQueryBuilder.analyze_bounded_datetime_filters(filters)
        excluded, params = BaseQueryBuilder.bounded_datetime_exclusion_sql(
            filters, param_prefix="graph_datetime"
        )
        return cls(
            cls.bounds + (f" AND ({excluded})" if excluded else ""),
            {
                **params,
                "skill_window_start_us": _unix_microseconds(window.start),
                "skill_window_end_us": _unix_microseconds(window.end),
            },
        )

    def with_verified_loads(
        self, identities: Iterable[tuple[str, str, str]]
    ) -> "SkillEvidenceWindow":
        """Limit successful loads to one project's catalogue, not failure evidence."""
        verified = tuple(identities)
        return replace(
            self,
            params={**self.params, "summary_verified_identities": verified},
            loaded_identity_condition=(
                "(skill_id, skill_version_id, skill_digest) IN %(summary_verified_identities)s"
                if verified
                else "0 = 1"
            ),
        )


def is_skill_filter(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    return (
        isinstance(config, dict)
        and (config.get("col_type") or config.get("colType")) == "SKILL"
    )


def validate_skill_filter_item(item: dict) -> None:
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
    choices = {
        "skill.load_result": {"loaded", "failed"},
        "skill.root_status": {"error", "ok"},
        "skill.evidence": {"delivered", "agent_read", "declared"},
    }.get(key)
    if choices and any(member not in choices for member in values):
        raise ValueError(f"Invalid value for {key}")
    if key == "skill.file" and not all(
        _SKILL_FILE_VALUE_RE.fullmatch(member) for member in values
    ):
        # Never echo the value: it is free text until it parses.
        raise ValueError("Invalid value for skill.file")
    if "attribute_value_types" in config:
        raise ValueError("SKILL filters do not accept attribute_value_types")


def validate_skill_filter_groups(filters: list[dict]) -> dict[int, list[dict]]:
    groups: dict[int, list[dict]] = {}
    items = [item for item in filters if is_skill_filter(item)]
    for item in items:
        validate_skill_filter_item(item)
        groups.setdefault(item.get("group", 0), []).append(item)
    if any(item["column_id"] == "skill.root_status" for item in items) and not any(
        item["column_id"] != "skill.root_status" for item in items
    ):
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
            and item["filter_config"]["filter_op"] not in {"not_in", "not_equals"}
            for item in members
        ):
            raise ValueError(
                "skill.version requires skill.id or skill.name in the same group"
            )
    return groups


def resolve_failed_skill_names(
    skill_ids: list[str], project_ids: list[str]
) -> list[tuple[str, str]]:
    """Resolve names ONLY inside each authorized project's workspace.

    Keep project/name pairs: organization reads must not transfer an identity
    from one workspace to another workspace with the same reported name.
    """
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
            id__in=project_ids,
            deleted=False,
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


def _visible_cohort_versions(
    project_ids: list[str],
) -> tuple[list[tuple[uuid.UUID, uuid.UUID]], list[Any]]:
    """Visible (project, workspace) pairs and one cohort queryset per org."""
    from django.db.models import F

    from model_hub.selectors.skills_hub_v12 import cohort_skill_versions
    from tracer.models.project import Project

    rows = list(
        Project.no_workspace_objects.filter(
            id__in=project_ids,
            deleted=False,
            workspace__organization_id=F("organization_id"),
        ).values_list("id", "workspace_id", "organization_id")
    )
    workspaces_by_org: dict[uuid.UUID, set[uuid.UUID]] = {}
    for _, workspace, organization in rows:
        workspaces_by_org.setdefault(organization, set()).add(workspace)
    projects = [(project, workspace) for project, workspace, _ in rows]
    return projects, [
        cohort_skill_versions(organization_id=org, workspace_ids=list(workspaces))
        for org, workspaces in workspaces_by_org.items()
    ]


def _scoped_file_versions(
    project_ids: list[str], version_ids: Iterable[str]
) -> tuple[list[tuple[uuid.UUID, uuid.UUID]], list[Any]]:
    projects, cohorts = _visible_cohort_versions(project_ids)
    versions = sorted(
        (
            version
            for cohort in cohorts
            for version in cohort.filter(pk__in=version_ids).select_related("skill")
        ),
        key=lambda version: version.id,
    )
    return projects, versions


def skill_file_cohort_labels(project_ids, keys):
    from model_hub.services.skills_hub.runtime_files import version_file_index

    wanted = {
        match[1]
        for key in keys
        if (match := _SKILL_FILE_VALUE_RE.fullmatch(key)) is not None
    }
    if not wanted:
        return {}
    _, versions = _scoped_file_versions(project_ids, wanted)
    index = version_file_index(versions)
    return {
        f"{v.pk}:{i}": f"{v.skill.name} v{v.number} / {path}"
        for v in versions
        for i, path in enumerate(index[str(v.pk)])
        if f"{v.pk}:{i}" in keys
    }


def resolve_skill_file_keys(
    values: list[str], project_ids: list[str]
) -> list[tuple[str, str, str, str, str]]:
    """Resolve "<version id>:<ordinal>" to project-qualified file read keys.

    Bind the project's verified skill/version identity and ordinal, and only
    for projects in the skill's own workspace. A project with no
    workspace, an unknown or foreign version, or an out-of-range ordinal
    resolves to nothing. No path leaves Postgres.
    """
    from model_hub.services.skills_hub.errors import SkillsHubError
    from model_hub.services.skills_hub.runtime_files import version_file_index

    wanted: dict[str, set[int]] = {}
    for value in values:
        match = _SKILL_FILE_VALUE_RE.fullmatch(str(value))
        if match is not None:
            wanted.setdefault(match.group(1), set()).add(int(match.group(2)))
    if not wanted:
        return []
    projects, versions = _scoped_file_versions(project_ids, wanted)
    try:
        index = version_file_index(versions, limit=SKILL_FILE_INDEX_LIMIT)
    except SkillsHubError as exc:
        raise _unsupported_filter_shape(
            "Choose fewer skill files to filter on."
        ) from exc
    keys = list(
        islice(
            (
                (str(project), str(v.skill_id), str(v.pk), v.digest, str(ordinal))
                for project, workspace in projects
                for v in versions
                if v.skill.workspace_id == workspace
                for ordinal in sorted(wanted[str(v.pk)])
                if ordinal < len(index[str(v.pk)])
            ),
            SKILL_FILE_KEY_LIMIT + 1,
        )
    )
    if len(keys) > SKILL_FILE_KEY_LIMIT:
        raise _unsupported_filter_shape("Choose fewer skill files to filter on.")
    return keys


class SkillLoadViaExclusions(NamedTuple):
    """B7 ``via`` denials resolved for one compiler's project scope (§7.4)."""

    # Denied in every workspace ("*").
    global_vias: tuple[str, ...]
    # (project ids, vias denied only in those projects' workspace).
    project_groups: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]


def skill_load_via_denylist() -> dict[str, tuple[str, ...]]:
    """The live ``SKILLS_LOAD_VIA_DENYLIST``, re-checked by the settings parser.

    A bad value raises ImproperlyConfigured: it never means "deny nothing".
    """
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    try:
        return parse_skill_load_via_denylist(
            getattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {})
        )
    except ValueError as exc:
        raise ImproperlyConfigured(str(exc)) from exc


def skill_load_via_denylist_fingerprint() -> str:
    """Digest of the live denylist, "" when it denies nothing.

    Every cache of load-derived answers (exact snapshots, Runtime trace sets,
    the skill-version graph) keys on it: the SQL denial only runs on a miss.
    """
    return skill_load_via_denylist_digest(skill_load_via_denylist())


def denied_load_vias(workspace_id, denylist=None) -> tuple[str, ...]:
    """Vias denied for one workspace: its own entry plus the "*" entry.

    A None workspace gets only the "*" entry.
    """
    if denylist is None:
        denylist = skill_load_via_denylist()
    denied = set(denylist.get(ALL_WORKSPACES, ()))
    if workspace_id is not None:
        denied.update(denylist.get(str(workspace_id), ()))
    return tuple(sorted(denied))


def _skill_load_via_project_ids(project_ids) -> list[str]:
    identifiers = []
    for value in project_ids or ():
        try:
            identifiers.append(str(uuid.UUID(str(value))))
        except ValueError:
            continue
    return identifiers


def _every_workspace_vias(denylist, global_vias) -> tuple[str, ...]:
    """Every workspace-keyed via that "*" does not already deny."""
    return tuple(
        sorted(
            {
                via
                for scope, vias in denylist.items()
                if scope != ALL_WORKSPACES
                for via in vias
            }
            - set(global_vias)
        )
    )


def every_workspace_skill_load_via_exclusions(project_ids) -> SkillLoadViaExclusions:
    """Fail-closed B7 denials for when the projects' workspaces cannot be read.

    Every project takes every workspace's denials, as an unplaced project does
    in resolve_skill_load_via_exclusions. It reads no database.
    """
    denylist = skill_load_via_denylist()
    global_vias = denied_load_vias(None, denylist)
    identifiers = _skill_load_via_project_ids(project_ids)
    every_workspace_via = _every_workspace_vias(denylist, global_vias)
    if not identifiers or not every_workspace_via:
        return SkillLoadViaExclusions(global_vias, ())
    return SkillLoadViaExclusions(
        global_vias, ((tuple(sorted(set(identifiers))), every_workspace_via),)
    )


def resolve_skill_load_via_exclusions(project_ids) -> SkillLoadViaExclusions:
    """Resolve each project's workspace denials; no query without workspace keys.

    A project with no workspace belongs to its organization's default
    workspace, the rule ``projects_in_scope`` uses to admit it. The lookup is
    unfiltered (soft-deleted and simulation projects included), because
    Observe, dashboard and sampling compilers take project ids from places
    other than ``projects_in_scope``. An id it still cannot place gets every
    workspace-keyed via, so the switch never denies too little.
    """
    denylist = skill_load_via_denylist()
    global_vias = denied_load_vias(None, denylist)
    identifiers = _skill_load_via_project_ids(project_ids)
    if not identifiers or not set(denylist) - {ALL_WORKSPACES}:
        return SkillLoadViaExclusions(global_vias, ())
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
    every_workspace_via = _every_workspace_vias(denylist, global_vias)
    groups: dict[tuple[str, ...], list[str]] = {}
    unplaced: set[str] = set()
    for project, workspace, organization in projects:
        if workspace is None:
            workspace = defaults.get(organization)
        if workspace is None:
            # Fail closed: no workspace and no default workspace to fall back on.
            unplaced.add(str(project))
            continue
        extra = tuple(
            via
            for via in denied_load_vias(workspace, denylist)
            if via not in global_vias
        )
        if extra:
            groups.setdefault(extra, []).append(str(project))
    # Fail closed: an id with no project row (hard-deleted), or a project that
    # cannot be placed in any workspace, takes every workspace's denials.
    unresolved = (
        set(identifiers) - {str(project) for project, _, _ in projects}
    ) | unplaced
    if every_workspace_via:
        for identifier in sorted(unresolved):
            groups.setdefault(every_workspace_via, []).append(identifier)
    return SkillLoadViaExclusions(
        global_vias,
        tuple(sorted((tuple(sorted(ids)), extra) for extra, ids in groups.items())),
    )


def skill_load_via_exclusion_sql(
    column: str, exclusions: SkillLoadViaExclusions
) -> str:
    """Render B7 denials as `` AND ...`` literals, or "" when nothing is denied.

    Literals, not binds: callers splice this into statements they bind in
    several different ways. Each value is re-checked here against the via enum
    and UUID syntax, so no client or free-form text reaches the SQL. The
    fragment has no ``%``. A row with no via ('') is never excluded.
    """

    def vias(values) -> str:
        if not values or any(
            not isinstance(value, str) or value not in SKILL_LOAD_VIA_VALUES
            for value in values
        ):
            raise ValueError("Skill load via exclusions must be known via values")
        return ", ".join(f"'{value}'" for value in sorted(set(values)))

    sql = ""
    if exclusions.global_vias:
        sql += f" AND {column} NOT IN ({vias(exclusions.global_vias)})"
    for project_ids, extra in exclusions.project_groups:
        if not project_ids:
            raise ValueError("Skill load via exclusions must name their projects")
        projects = ", ".join(
            f"'{uuid.UUID(str(project))}'" for project in sorted(project_ids)
        )
        sql += (
            f" AND NOT (toString(project_id) IN ({projects})"
            f" AND {column} IN ({vias(extra)}))"
        )
    return sql


def resolve_skill_cohort_catalog(project_ids: list[str]) -> dict:
    """Bounded authoritative identities for cohort aggregates and labels.

    This is intentionally not used by ordinary load filters: those must still
    let people find reported identities and mismatched content. Aggregates,
    however, exclude unverified content and cross-workspace claims by default.
    """
    projects, cohorts = _visible_cohort_versions(project_ids)
    versions: list[tuple] = []
    for cohort in cohorts:
        versions.extend(
            cohort.values_list(
                "id",
                "skill_id",
                "digest",
                "number",
                "skill__name",
                "skill__workspace_id",
            )[: 10001 - len(versions)]
        )
        if len(versions) > 10000:
            break
    if len(versions) > 10000:
        raise _unsupported_filter_shape(
            "Skill cohort catalog is too large for this read"
        )
    identities: list[tuple[str, str, str, str]] = []
    skill_labels, version_labels = {}, {}
    for version, skill, digest, number, name, workspace in versions:
        skill_labels[str(skill)] = name
        version_labels[str(version)] = f"{name} v{number}"
        identities.extend(
            (str(project), str(skill), str(version), digest)
            for project, project_workspace in projects
            if project_workspace == workspace
        )
    return {
        "identities": tuple(identities),
        "skill": skill_labels,
        "skill_version": version_labels,
    }


class EvalFilterMetadata(NamedTuple):
    """Authoritative PostgreSQL metadata for one eval-value filter id."""

    config_ids: tuple[str, ...]
    output_type: str


def resolve_eval_filter_metadata(
    eval_id: str,
    project_ids: list[str] | tuple[str, ...] | None,
) -> EvalFilterMetadata:
    """Resolve one eval-value filter exactly as the SQL compiler historically did.

    Database failures deliberately propagate. A malformed legacy identifier is
    a valid, authoritative no-match and is represented by an empty config set.
    """

    from django.core.exceptions import ValidationError

    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    config_ids: tuple[str, ...] = ()
    output_type = "SCORE"
    try:
        cfg_qs = CustomEvalConfig.objects.filter(id=eval_id, deleted=False)
        if not cfg_qs.exists():
            cfg_qs = CustomEvalConfig.objects.filter(
                eval_template_id=eval_id, deleted=False
            )
        if project_ids:
            cfg_qs = cfg_qs.filter(project_id__in=project_ids)
        config_ids = tuple(str(value) for value in cfg_qs.values_list("id", flat=True))

        template_id = (
            cfg_qs.values_list("eval_template_id", flat=True).first()
            if config_ids
            else eval_id
        )
        template = (
            EvalTemplate.no_workspace_objects.filter(id=template_id, deleted=False)
            .values("config")
            .first()
        )
        if template and isinstance(template.get("config"), dict):
            normalized_output = (
                (template["config"].get("output") or "")
                .upper()
                .replace("/", "_")
                .replace(" ", "_")
            )
            if normalized_output in ("PASS_FAIL", "CHOICE", "CHOICES", "SCORE"):
                output_type = normalized_output
    except (TypeError, ValueError, ValidationError):
        config_ids = ()

    return EvalFilterMetadata(config_ids=config_ids, output_type=output_type)


def resolve_annotation_label_output_type(
    label_id: str,
    organization_id: str | None = None,
) -> str | None:
    """Resolve one annotation label's authoritative value type from PostgreSQL.

    The label's ``type`` is the only authoritative statement of what a Score
    row's JSON payload holds, so a compiler must not infer it from the
    operator or from an optional client hint.  Labels are org-scoped and may
    be attached to a workspace rather than to one project, so the tenancy
    fence here is the organization — the same fence the Score predicate
    itself carries.  Returns ``None`` when the identifier names no live label
    in scope; callers reject such a filter rather than compiling a predicate
    against a guessed type.
    """

    from django.core.exceptions import ValidationError

    from model_hub.models.develop_annotations import AnnotationsLabels

    try:
        labels = AnnotationsLabels.no_workspace_objects.filter(
            id=label_id, deleted=False
        )
        if organization_id:
            labels = labels.filter(organization_id=organization_id)
        return labels.values_list("type", flat=True).first()
    except (TypeError, ValueError, ValidationError):
        return None


def _voice_root_metric_expressions(
    expressions: dict[str, str], keys: tuple[str, ...]
) -> dict[str, str]:
    return {key: voice_conversation_root_expression(expressions[key]) for key in keys}


def normalize_filter_op(op: str | None) -> str | None:
    if op is None:
        return None
    return _LEGACY_OP_ALIAS.get(op, op)


# The Observe filter panel's "Tag" field picks values from native trace tags
# but sends a scalar text leaf. Exact selection is array membership.
_NATIVE_TRACE_TAG_ALIAS_OPS = {
    "equals": "contains",
    "in": "contains",
    "contains": "contains",
    "not_equals": "not_contains",
    "not_in": "not_contains",
    "not_contains": "not_contains",
}


def canonicalize_native_trace_tag_filter(item: Any) -> Any:
    """Rewrite a native ``tag`` text leaf as the canonical ``tags`` array leaf.

    An explicit SPAN_ATTRIBUTE ``tag`` keeps naming the raw attribute. Values
    are not validated here; the ``tags`` compiler rejects empty selections.
    """

    if not isinstance(item, dict):
        return item
    column_key = "column_id" if "column_id" in item else "columnId"
    config_key = "filter_config" if "filter_config" in item else "filterConfig"
    config = item.get(config_key)
    if item.get(column_key) != "tag" or not isinstance(config, dict):
        return item
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    if col_type not in {"", "NORMAL", "SYSTEM_METRIC"}:
        return item

    # Read each field the way the compilers do (snake_case first) and write the
    # canonical value under every spelling the leaf carries.
    operation = normalize_filter_op(config.get("filter_op") or config.get("filterOp"))
    if operation is not None:
        operation = _NATIVE_TRACE_TAG_ALIAS_OPS.get(operation, operation)
    canonical = dict(config)
    _set_filter_config_field(canonical, "filter_type", "filterType", "array")
    _set_filter_config_field(canonical, "filter_op", "filterOp", operation)
    if operation in {"contains", "not_contains"}:
        value = config.get("filter_value", config.get("filterValue"))
        if value is None:
            value = []
        elif not isinstance(value, list):
            value = [value]
        _set_filter_config_field(canonical, "filter_value", "filterValue", value)
    return {**item, column_key: "tags", config_key: canonical}


def _set_filter_config_field(
    config: dict[str, Any], snake_key: str, camel_key: str, value: Any
) -> None:
    keys = [key for key in (snake_key, camel_key) if key in config] or [snake_key]
    for key in keys:
        config[key] = value


def _unsupported_filter_shape(message: str) -> ValueError:
    """Build the shared bad-filter error that public readers map to HTTP 400.

    ``latest_filter_predicates`` imports this module, so the exception it owns
    can only be resolved at call time.  Raising a bare ``ValueError`` here
    would reach the views' generic handler and answer HTTP 500 for a filter
    the caller can correct.
    """

    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    return UnsupportedFilterShapeError(message)


def boolean_meta_presence_condition(filter_op: str | None) -> str | None:
    """Compile a presence operator on a derived boolean flag.

    Returns the finished constant predicate for ``is_null`` / ``is_not_null``,
    and ``None`` for every other operator — which the caller then resolves with
    :func:`parse_boolean_meta_filter`.
    """

    return _BOOLEAN_META_PRESENCE_CONDITIONS.get(normalize_filter_op(filter_op) or "")


class BooleanMetaFilterShapeError(ValueError):
    """The shared boolean meta-filter rule rejected a shape.

    Raised by :func:`resolve_boolean_meta_value` so the rule itself owns no
    public error class.  Each compiler re-raises it as the class its own
    reader maps to a response: the list and graph compilers as
    ``UnsupportedFilterShapeError`` (HTTP 400 for the whole read), the
    dashboard builder as ``InvalidMetricCombinationError`` (a per-widget
    message, so one nonsensical filter does not fail the whole query).
    """


def resolve_boolean_meta_value(
    column_id: str,
    filter_value: Any,
    operation: str | None,
) -> bool:
    """The one value rule behind every boolean meta-filter, in one place.

    Which operators carry a value, how a value coerces to a boolean, and that
    ``not_equals`` is compiled by negating the requested value rather than by
    inferring intent from the value alone.

    ``operation`` is already normalised by the caller, because the compilers
    reach this rule through different alias tables — the list and graph
    compilers through :func:`normalize_filter_op`, the dashboard through its
    own payload aliases — and normalising twice here would silently widen
    each compiler's accepted vocabulary to the other's.
    """

    if operation not in _BOOLEAN_META_VALUE_OPS:
        raise BooleanMetaFilterShapeError(
            f"{column_id} supports only equals, not_equals, is_null and is_not_null"
        )
    if isinstance(filter_value, bool):
        wanted = filter_value
    elif isinstance(filter_value, str) and filter_value.strip().lower() in {
        "true",
        "false",
    }:
        wanted = filter_value.strip().lower() == "true"
    else:
        raise BooleanMetaFilterShapeError(f"{column_id} requires a boolean value")
    return wanted if operation == "equals" else not wanted


def parse_boolean_meta_filter(
    column_id: str,
    filter_value: Any,
    filter_op: str | None,
) -> bool:
    """Resolve one boolean meta-filter to the presence its operator requires.

    Presence operators are deliberately not accepted here: they carry no value
    and callers compile them through :func:`boolean_meta_presence_condition`
    first.
    """

    try:
        return resolve_boolean_meta_value(
            column_id, filter_value, normalize_filter_op(filter_op)
        )
    except BooleanMetaFilterShapeError as exc:
        raise _unsupported_filter_shape(str(exc)) from exc


TRACE_ERROR_STATUS_PREDICATE = "upperUTF8(toString(ifNull(status, ''))) = 'ERROR'"
NATIVE_TRACE_STATUS_COL_TYPES = frozenset(
    {"", "NORMAL", "SYSTEM_METRIC", "TRACE_END_USER"}
)
TRACE_ERROR_STATUS_VALUES: tuple[str, ...] = ("ERROR", "Error", "error")
TRACE_ERROR_STATUS_IN_SQL = "status IN ('ERROR', 'Error', 'error')"


def is_native_trace_status_filter(item: Any) -> bool:
    """Return whether ``item`` targets native trace ``status`` (not an attribute)."""
    if not isinstance(item, dict):
        return False
    column_id = str(item.get("column_id") or item.get("columnId") or "").strip()
    if column_id != "status":
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    if not isinstance(config, dict):
        return False
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    return col_type in NATIVE_TRACE_STATUS_COL_TYPES


def selective_error_status_case_variants(
    values: list[str] | tuple[str, ...],
) -> tuple[str, ...]:
    """Return exact case variants for ``idx_status`` set-index lookups."""
    variants: set[str] = set()
    for value in values:
        normalized = str(value).strip().upper()
        if normalized:
            variants.update((normalized, normalized.lower(), normalized.title()))
    return tuple(sorted(variants))


def trace_status_filter_matches_only_error(
    filter_op: str | None,
    filter_value: Any,
) -> bool:
    """Return whether a trace status filter matches exclusively effective ``ERROR``."""
    op = normalize_filter_op(filter_op)
    if op not in ("equals", "in"):
        return False
    values = (
        list(filter_value)
        if isinstance(filter_value, (list, tuple))
        else ([] if filter_value is None else [filter_value])
    )
    if not values or any(v is None for v in values):
        return False
    return all(str(v).strip().upper() == "ERROR" for v in values)


def trace_status_filter_matches_error(
    filter_op: str | None,
    filter_value: Any,
) -> bool:
    """Return whether a trace status filter matches effective status ``ERROR``.

    Effective trace status is ``ERROR`` when any live span in the trace has
    ``ERROR`` status, and otherwise the canonical root span's status.
    """
    op = normalize_filter_op(filter_op)
    if op is None:
        return False
    if op == "is_null":
        return False
    if op == "is_not_null":
        return True
    if op in ("equals", "not_equals"):
        if filter_value is None:
            return False
        matched = str(filter_value).lower() == "error"
        return matched if op == "equals" else not matched
    if op in ("in", "not_in"):
        values = (
            list(filter_value)
            if isinstance(filter_value, (list, tuple))
            else ([] if filter_value is None else [filter_value])
        )
        if not values:
            return op == "not_in"
        matched = any(v is not None and str(v).lower() == "error" for v in values)
        return matched if op == "in" else not matched
    if op in ("contains", "not_contains"):
        if filter_value is None:
            return False
        matched = str(filter_value).lower() in "error"
        return matched if op == "contains" else not matched
    if op == "starts_with":
        return filter_value is not None and "error".startswith(
            str(filter_value).lower()
        )
    if op == "ends_with":
        return filter_value is not None and "error".endswith(str(filter_value).lower())
    if op == "greater_than":
        return filter_value is not None and "ERROR" > str(filter_value)
    if op == "greater_than_or_equal":
        return filter_value is not None and "ERROR" >= str(filter_value)
    if op == "less_than":
        return filter_value is not None and "ERROR" < str(filter_value)
    if op == "less_than_or_equal":
        return filter_value is not None and "ERROR" <= str(filter_value)
    if (
        op in ("between", "not_between")
        and isinstance(filter_value, (list, tuple))
        and len(filter_value) == 2
    ):
        low, high = str(filter_value[0]), str(filter_value[1])
        matched = low <= "ERROR" <= high
        return matched if op == "between" else not matched
    return False


def build_literal_text_predicate(
    expression: str,
    param: str,
    filter_op: str,
    *,
    case_insensitive: bool,
) -> str:
    """Compile user text as a literal needle, never as a LIKE pattern."""

    if filter_op not in _LITERAL_TEXT_MATCH_OPS:
        raise ValueError(f"unsupported literal text operation: {filter_op!r}")

    haystack = f"toString({expression})"
    needle = f"toString(%({param})s)"
    if case_insensitive:
        haystack = f"lowerUTF8({haystack})"
        needle = f"lowerUTF8({needle})"
    if filter_op in {"contains", "not_contains"}:
        comparison = "= 0" if filter_op == "not_contains" else "> 0"
        return f"positionUTF8({haystack}, {needle}) {comparison}"
    function = "startsWith" if filter_op == "starts_with" else "endsWith"
    return f"{function}({haystack}, {needle})"


def build_null_test_predicate(expression: str, filter_op: str | None) -> str | None:
    """``IS NULL`` / ``IS NOT NULL`` for a presence op; None for any other op."""

    normalized_op = normalize_filter_op(filter_op)
    if normalized_op == "is_null":
        return f"{expression} IS NULL"
    if normalized_op == "is_not_null":
        return f"{expression} IS NOT NULL"
    return None


def build_numeric_filter_predicate(
    expression: str,
    filter_op: str | None,
    filter_value: Any,
    *,
    param_prefix: str,
    params: dict[str, Any],
) -> str:
    """Compile the canonical number-filter contract for a trusted expression.

    Aggregate aliases cannot be routed through the row-level filter builder,
    so session list and graph queries share this small compiler. Invalid value
    shapes fail closed instead of emitting malformed ClickHouse SQL.
    """

    null_test = build_null_test_predicate(expression, filter_op)
    if null_test is not None:
        return null_test

    normalized_op = normalize_filter_op(filter_op)
    if normalized_op in RANGE_OPS:
        if not isinstance(filter_value, (list, tuple)) or len(filter_value) != 2:
            return "0 = 1"
        lower_param = f"{param_prefix}_lo"
        upper_param = f"{param_prefix}_hi"
        params[lower_param], params[upper_param] = filter_value
        sql_op = "NOT BETWEEN" if normalized_op == "not_between" else "BETWEEN"
        return f"{expression} {sql_op} %({lower_param})s AND %({upper_param})s"

    if normalized_op in LIST_OPS:
        if not isinstance(filter_value, (list, tuple)):
            return "0 = 1"
        values = tuple(filter_value)
        if not values:
            return "1 = 1" if normalized_op == "not_in" else "0 = 1"
        params[param_prefix] = values
        sql_op = "NOT IN" if normalized_op == "not_in" else "IN"
        return f"{expression} {sql_op} %({param_prefix})s"

    comparison_op = {
        "equals": "=",
        "not_equals": "!=",
        "greater_than": ">",
        "less_than": "<",
        "greater_than_or_equal": ">=",
        "less_than_or_equal": "<=",
    }.get(normalized_op)
    if comparison_op is None or filter_value is None:
        return "0 = 1"
    params[param_prefix] = filter_value
    return f"{expression} {comparison_op} %({param_prefix})s"


def build_message_filter_predicate(
    expression: str,
    filter_op: str | None,
    filter_value: Any,
    *,
    param_prefix: str,
    params: dict[str, Any],
) -> str:
    """Compile a session first/last message filter for a trusted aggregate alias.

    Shared by the session list and session graph HAVING clauses; unsupported
    operators and value shapes fail closed.
    """

    op = normalize_filter_op(filter_op)
    if op == "is_null":
        return f"({expression} IS NULL OR {expression} = '')"
    if op == "is_not_null":
        return f"({expression} IS NOT NULL AND {expression} != '')"

    if op in LIST_OPS:
        if not isinstance(filter_value, (list, tuple)):
            return "0 = 1"
        values = tuple(str(value) for value in filter_value)
        if not values:
            return "1 = 1" if op == "not_in" else "0 = 1"
        params[param_prefix] = values
        sql_op = "NOT IN" if op == "not_in" else "IN"
        return f"{expression} {sql_op} %({param_prefix})s"

    if op in ("equals", "not_equals"):
        params[param_prefix] = filter_value
        sql_op = "=" if op == "equals" else "!="
        return f"{expression} {sql_op} %({param_prefix})s"
    if op in _LITERAL_TEXT_MATCH_OPS:
        params[param_prefix] = filter_value
        return build_literal_text_predicate(
            expression, param_prefix, op, case_insensitive=True
        )
    return "0 = 1"


def thumbs_vote_sql_expr(col: str = "s.value") -> str:
    """Normalize a wrapped {'value': vote} or bare vote: 'up'/'down' or JSON Bool."""
    # Booleans first: JSONExtractString reads a JSON Bool as 'true'/'false'.
    return (
        f"multiIf("
        f"JSONType({col}, 'value') = 'Bool', if(JSONExtractBool({col}, 'value'), 'up', 'down'), "
        f"JSONType({col}) = 'Bool', if(JSONExtractBool({col}), 'up', 'down'), "
        f"JSONExtractString({col}, 'value') != '', JSONExtractString({col}, 'value'), "
        f"JSONExtractString({col}) != '', JSONExtractString({col}), "
        f"'')"
    )


def _score_answer_sql(kind: str) -> tuple[str, str]:
    """The answer in one stored Score value, and whether it holds one, read as
    the Annotation scores page reads it (``score_analytics.held_answer``) in
    every shape a writer leaves: ``{"rating": 4}``, ``{"value": "4"}`` and a
    bare ``4`` are four stars each. A list then holds what the page counted."""
    keys = "".join(
        f"JSONHas(s.value, '{key}'), JSONExtractRaw(s.value, '{key}'), "
        for key in SCORE_ANSWER_KEYS_BY_TYPE[kind]
    )
    held = f"if(JSONType(s.value) = 'Object', multiIf({keys}''), s.value)"
    text = f"if(JSONType({held}) = 'String', JSONExtractString({held}), '')"
    if kind == "number":
        number = (
            f"ifNull(if(JSONType({held}) IN ('Int64', 'UInt64', 'Double'), "
            f"JSONExtractFloat({held}), toFloat64OrNull(trimBoth({text}))), nan)"
        )
        return number, f"isFinite({number})"
    if kind == "thumbs":
        # The JSON of a Bool is its word.
        word = f"if(JSONType({held}) = 'Bool', {held}, lowerUTF8(trimBoth({text})))"
        vote = (
            f"transform({word}, ['up', 'true', '1', 'down', 'false', '0'], "
            "['up', 'up', 'up', 'down', 'down', 'down'], '')"
        )
        return vote, f"{vote} != ''"
    if kind == "text":
        return text, f"match({text}, '\\\\S')"
    chosen = (
        f"arrayFilter(x -> match(x, '\\\\S'), if(JSONType({held}) = 'Array', "
        "arrayMap(x -> if(JSONType(x) = 'String', JSONExtractString(x), x), "
        f"JSONExtractArrayRaw({held})), [{text}]))"
    )
    return chosen, f"notEmpty({chosen})"


def _build_score_parts_predicate(
    filter_value: Any, *, bind: Callable[[str, Any], str]
) -> str:
    """One Score row that meets every part of a ``score`` filter.

    The parts stay in one row predicate: a trace scored 1 by one person and 5
    by another must not match "scored 1 by the second person". The score's time
    is compared on the bare ``created_at``, which the table is partitioned by.
    """
    parts = parse_score_filter_value(filter_value)
    conditions = [
        "("
        + build_annotation_value_predicate(
            condition["filter_type"],
            condition["filter_op"],
            condition["filter_value"],
            bind=bind,
            every_shape=True,
        )
        + ")"
        for condition in parts.get("answer", ())
    ]
    for field, sql_op in (("scored_from", ">="), ("scored_to", "<")):
        if field in parts:
            instant = parts[field].strftime("%Y-%m-%d %H:%M:%S.%f")
            conditions.append(
                f"s.created_at {sql_op} "
                f"toDateTime64(%({bind('ann_at', instant)})s, 6, 'UTC')"
            )
    for field in ("source_type", "score_source"):
        if field in parts:
            conditions.append(f"s.{field} = %({bind('ann', parts[field])})s")
    if "annotator_id" in parts:
        if parts["annotator_id"] is None:
            conditions.append("isNull(s.annotator_id)")
        else:
            conditions.append(
                f"s.annotator_id = toUUID(%({bind('ann', parts['annotator_id'])})s)"
            )
    return " AND ".join(conditions)


def build_annotation_value_predicate(
    filter_type: str,
    filter_op: str | None,
    filter_value: Any,
    *,
    bind: Callable[[str, Any], str],
    every_shape: bool = False,
) -> str:
    """Shared Score value truth; callers retain entity/latest/presence scope.

    ``bind`` allocates a code-owned parameter name in the caller's namespace.
    Invalid operands raise ValueError so no caller can silently drop a leaf.
    ``every_shape`` reads the value as the parts of a ``score`` filter do
    (``_score_answer_sql``); the other annotation filters keep their reading.
    """
    kind = str(filter_type or "").strip().lower()
    op = normalize_filter_op(filter_op)
    values = (
        list(filter_value)
        if isinstance(filter_value, (list, tuple))
        else [filter_value]
    )

    def parameter(value: Any, prefix: str = "ann") -> str:
        return f"%({bind(prefix, value)})s"

    if kind == SCORE_FILTER_TYPE:
        if op != "equals":
            raise ValueError("unsupported annotation score operation")
        return _build_score_parts_predicate(filter_value, bind=bind)

    answer = _score_answer_sql(kind) if every_shape else None
    if answer and op == "is_not_null":
        return answer[1]

    if kind == "number":
        # JSONExtractFloat defaults absent/null/wrong-type payloads to zero.
        expression, domain = answer or (
            "if(JSONHas(s.value, 'rating'), JSONExtractFloat(s.value, 'rating'), "
            "JSONExtractFloat(s.value, 'value'))",
            "JSONType(s.value, if(JSONHas(s.value, 'rating'), 'rating', 'value')) "
            "IN ('Int64', 'UInt64', 'Double')",
        )

        def number(value: Any) -> float:
            if isinstance(value, bool):
                raise ValueError("annotation number requires a finite number")
            try:
                result = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("annotation number requires a finite number") from exc
            if not math.isfinite(result):
                raise ValueError("annotation number requires a finite number")
            return result

        if op in RANGE_OPS:
            if not isinstance(filter_value, (list, tuple)) or len(values) != 2:
                raise ValueError("annotation range requires two values")
            lower, upper = (number(value) for value in values)
            sql_op = "NOT BETWEEN" if op == "not_between" else "BETWEEN"
            predicate = f"{expression} {sql_op} {parameter(lower, 'lo')} AND {parameter(upper, 'hi')}"
        elif op in LIST_OPS:
            if not values:
                return "1 = 1" if op == "not_in" else "0 = 1"
            sql_op = "NOT IN" if op == "not_in" else "IN"
            predicate = f"{expression} {sql_op} {parameter(tuple(number(value) for value in values))}"
        else:
            sql_op = {
                "equals": "=",
                "not_equals": "!=",
                "greater_than": ">",
                "greater_than_or_equal": ">=",
                "less_than": "<",
                "less_than_or_equal": "<=",
            }.get(op)
            if sql_op is None:
                raise ValueError("unsupported annotation number operation")
            predicate = f"{expression} {sql_op} {parameter(number(filter_value))}"
        return f"{domain} AND {predicate}"

    if kind in {"boolean", "thumbs"}:
        token_map = {
            "true": "up",
            "false": "down",
            "up": "up",
            "down": "down",
            "thumbs up": "up",
            "thumbs down": "down",
            "thumbs_up": "up",
            "thumbs_down": "down",
        }
        if op not in {"equals", "not_equals", "in", "not_in"} or not values:
            raise ValueError("invalid annotation thumbs operation or value")
        if kind == "boolean" and isinstance(filter_value, (list, tuple)):
            raise ValueError("annotation boolean requires a scalar vote")
        tokens = []
        for value in values:
            token = (
                token_map.get(str(value).strip().lower())
                if isinstance(value, (str, bool))
                else None
            )
            if token is None:
                raise ValueError("invalid annotation thumbs value")
            if token not in tokens:
                tokens.append(token)
        vote = thumbs_vote_sql_expr("s.value")
        # Blank/null/wrong-type votes are not down votes or negative witnesses.
        expression, domain = answer or (vote, f"{vote} IN ('up', 'down')")
        if kind == "boolean":
            sql_op = "!=" if op in {"not_equals", "not_in"} else "="
            operand = parameter(tokens[0])
        else:
            sql_op = "NOT IN" if op in {"not_equals", "not_in"} else "IN"
            operand = parameter(tuple(tokens))
        return f"{domain} AND {expression} {sql_op} {operand}"

    if kind == "text":
        written = "JSONExtractString(s.value, 'text')"
        expression, domain = answer or (written, f"{written} != ''")
        if op in _LITERAL_TEXT_MATCH_OPS:
            name = bind("ann", str(filter_value))
            predicate = build_literal_text_predicate(
                expression, name, op, case_insensitive=True
            )
        elif op in {"equals", "not_equals"}:
            sql_op = "!=" if op == "not_equals" else "="
            predicate = f"lowerUTF8({expression}) {sql_op} lowerUTF8({parameter(str(filter_value))})"
        elif op in LIST_OPS:
            values = [str(value) for value in values if value not in (None, "")]
            if not values:
                return "1 = 1" if op == "not_in" else "0 = 1"
            negate = "NOT " if op == "not_in" else ""
            predicate = (
                f"{negate}has(arrayMap(x -> lowerUTF8(x), {parameter(values)}), "
                f"lowerUTF8({expression}))"
            )
        else:
            raise ValueError("unsupported annotation text operation")
        return f"{domain} AND {predicate}"

    if kind in {"array", "categorical"}:
        if op not in {
            "equals",
            "in",
            "contains",
            "not_equals",
            "not_in",
            "not_contains",
        }:
            raise ValueError("unsupported annotation categorical operation")
        negative = op in {"not_equals", "not_in", "not_contains"}
        if not values:
            return "1 = 1" if negative else "0 = 1"
        legacy_thumbs = {
            "thumbs up": "up",
            "thumbs down": "down",
            "thumbs_up": "up",
            "thumbs_down": "down",
        }
        chosen, domain = answer or (
            "JSONExtract(s.value, 'selected', 'Array(String)')",
            "",
        )
        conditions = []
        for value in values:
            condition = f"has({chosen}, {parameter(value)})"
            thumb = (
                legacy_thumbs.get(value.strip().lower())
                if isinstance(value, str) and not answer
                else None
            )
            if thumb is not None:
                condition = f"({condition} OR {thumbs_vote_sql_expr('s.value')} = {parameter(thumb)})"
            conditions.append(condition)
        combined = "(" + " OR ".join(conditions) + ")"
        matched = f"NOT {combined}" if negative else combined
        return f"{domain} AND {matched}" if domain else matched

    raise ValueError(f"unsupported annotation filter type: {kind!r}")


def _sanitize_key(key: str) -> str:
    """Validate a key is safe for use in ClickHouse expressions."""
    if not key or not _SAFE_ATTR_KEY_RE.match(key):
        raise ValueError(f"Invalid attribute key: {key!r}")
    return key


def _coerce_strict_bool(v: Any) -> int:
    """Native bool only; reject strings and ints."""
    if isinstance(v, bool):
        return 1 if v else 0
    raise ValueError(
        f"Invalid boolean filter value: {v!r} (expected native true/false)"
    )


def _finite_float(value: Any) -> float:
    """Return ``value`` as a finite float, or raise ``ValueError``.

    Oversized integers and non-finite text (``inf``, ``nan``) are refused
    rather than bound as a query parameter.
    """
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("number is out of range") from exc
    if not math.isfinite(result):
        raise ValueError("number must be finite")
    return result


_SPAN_ATTR_TYPE_META: dict[str, tuple[str, Callable[[Any], Any]]] = {
    FilterType.TEXT.value: (
        "span_attr_str",
        lambda v: v if isinstance(v, str) else str(v),
    ),
    FilterType.NUMBER.value: ("span_attr_num", lambda v: _finite_float(v)),
    FilterType.BOOLEAN.value: ("span_attr_bool", _coerce_strict_bool),
}


class ClickHouseFilterBuilder:
    """Translates frontend filter format to ClickHouse WHERE clauses.

    The frontend sends filters as a list of dicts::

        [
            {
                "column_id": "model",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "gpt-4"
                }
            },
            ...
        ]

    This class translates each filter into a SQL fragment with ``%(param)s``
    style placeholders and collects the parameter values into a dict.

    Usage::

        fb = ClickHouseFilterBuilder(table="spans")
        where_clause, params = fb.translate(filters)
        # where_clause: "model = %(col_1)s AND cost > %(col_2)s"
        # params: {"col_1": "gpt-4", "col_2": 0.01}
    """

    # Column type constants matching ColType enum from filters.py
    NORMAL = "NORMAL"
    TRACE_END_USER = "TRACE_END_USER"
    SYSTEM_METRIC = "SYSTEM_METRIC"
    EVAL_METRIC = "EVAL_METRIC"
    SPAN_ATTRIBUTE = "SPAN_ATTRIBUTE"
    ANNOTATION = "ANNOTATION"

    # Query mode — whether the caller is paginating traces (root spans
    # only — wrap filters in `trace_id IN (...)` so child-span attributes
    # match the parent trace) or individual spans (no wrap; the filter
    # should apply to each span row directly).
    QUERY_MODE_TRACE = "trace"
    QUERY_MODE_SPAN = "span"

    # Explicit source-injection boundary. The eval-table rollout is independent
    # from the spans generation, so all builders honor the configured source.
    @staticmethod
    def _eval_logger_source(
        alias: str = "",
        include_cdc_tombstone_guard: bool = False,
    ) -> tuple[str, str]:
        from tracer.services.clickhouse.eval_logger_table import eval_logger_source

        return eval_logger_source(alias, include_cdc_tombstone_guard)

    # Numeric per-trace metrics where the trace list displays the
    # **root span**'s value. In QUERY_MODE_TRACE we restrict the inner
    # `trace_id IN (...)` subquery to root spans for these columns so
    # the filter result matches what the user sees in the row — without
    # this, a trace whose root has no tokens but a child LLM span does
    # would silently pass a `total_tokens > N` filter (TH-4044).
    # Displayed trace name expression matching trace list & latest-filter reads:
    # falls back to the root span's name when stored trace_name is empty/null.
    DISPLAY_TRACE_NAME_EXPR = "coalesce(nullIf(trace_name, ''), name, '')"

    ROOT_ONLY_SYSTEM_METRICS = {
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "cost",
        "avg_cost",
        "latency_ms",
        "avg_latency",
        "name",  # trace name = root span name; restrict to root spans to avoid child-span false positives
        # Effective trace status: any live ERROR span promotes trace status to
        # ERROR; otherwise the canonical root span status applies.
        "status",
    }

    # System metric column mappings (frontend name -> ClickHouse column)
    #
    # The frontend may send either the simple column name (e.g.
    # ``total_tokens``) or the underlying OTel / openinference attribute
    # key (e.g. ``gen_ai.usage.total_tokens``, ``llm.token_count.total``).
    # Both refer to the same data — the ingest writer denormalises the
    # attribute into a top-level Int32 column. Aliasing here routes both
    # forms through ``_build_column_condition`` (which honours
    # ``ROOT_ONLY_SYSTEM_METRICS``) instead of falling through to
    # ``_build_span_attr_condition`` and matching any-span (TH-4044).
    SYSTEM_METRIC_MAP: dict[str, str] = {
        "avg_latency": "latency_ms",
        "latency": "latency_ms",
        "latency_ms": "latency_ms",
        "avg_cost": "cost",
        "cost": "cost",
        "tokens": "total_tokens",
        "total_tokens": "total_tokens",
        "input_tokens": "prompt_tokens",
        "prompt_tokens": "prompt_tokens",
        "output_tokens": "completion_tokens",
        "completion_tokens": "completion_tokens",
        # OTel gen_ai semconv aliases
        "gen_ai.usage.total_tokens": "total_tokens",
        "gen_ai.usage.prompt_tokens": "prompt_tokens",
        "gen_ai.usage.input_tokens": "prompt_tokens",
        "gen_ai.usage.completion_tokens": "completion_tokens",
        "gen_ai.usage.output_tokens": "completion_tokens",
        # openinference aliases
        "llm.token_count.total": "total_tokens",
        "llm.token_count.prompt": "prompt_tokens",
        "llm.token_count.completion": "completion_tokens",
        "model": "model",
        "provider": "provider",
        "status": "status",
        "observation_type": "observation_type",
        "span_kind": "observation_type",
        "node_type": "observation_type",
        "span_id": "id",
        "trace_id": "trace_id",
        "session": "trace_session_id",
        "user": "end_user_id",
        "end_user_id": "end_user_id",
        "session_id": "trace_session_id",
        "trace_session_id": "trace_session_id",
        "name": "name",
        "span_name": "name",
        "trace_name": "trace_name",
        "start_time": "start_time",
        "end_time": "end_time",
        "created_at": "created_at",
        "project_id": "project_id",
    }

    # Voice system metrics — use typed Map columns (span_attr_num) instead of
    # simpleJSONExtractFloat which fails on JSON with spaces after colons.
    VOICE_SYSTEM_METRIC_EXPRS: dict[str, str] = {
        # Duration: truncate to integer seconds to match the API's int()
        # (trace.py duration_seconds), so equals matches the displayed value.
        "duration": VOICE_DURATION_FILTER_EXPRESSION,
        "turn_count": (
            "if(mapContains(span_attr_num, 'call.total_turns'), "
            "round(span_attr_num['call.total_turns']), null)"
        ),
        # Agent talk percentage: derived from call.talk_ratio.
        # talk_ratio = bot_talk_time / user_talk_time
        # percentage = ratio / (ratio + 1) * 100
        "agent_talk_percentage": (
            "if(mapContains(span_attr_num, 'call.talk_ratio') "
            "AND span_attr_num['call.talk_ratio'] >= 0, "
            "round(span_attr_num['call.talk_ratio'] / "
            "(span_attr_num['call.talk_ratio'] + 1) * 100, 2), null)"
        ),
        "avg_agent_latency_ms": (
            "if(mapContains(span_attr_num, 'avg_agent_latency_ms'), "
            "round(span_attr_num['avg_agent_latency_ms']), null)"
        ),
        "bot_wpm": (
            "if(mapContains(span_attr_num, 'call.bot_wpm'), "
            "round(span_attr_num['call.bot_wpm']), null)"
        ),
        "user_wpm": (
            "if(mapContains(span_attr_num, 'call.user_wpm'), "
            "round(span_attr_num['call.user_wpm']), null)"
        ),
        "user_interruption_count": (
            "if(mapContains(span_attr_num, 'user_interruption_count'), "
            "round(span_attr_num['user_interruption_count']), null)"
        ),
        "user_interruption_rate": (
            "if(mapContains(span_attr_num, 'user_interruption_rate'), "
            "span_attr_num['user_interruption_rate'], null)"
        ),
        "ai_interruption_count": (
            "if(mapContains(span_attr_num, 'ai_interruption_count'), "
            "round(span_attr_num['ai_interruption_count']), null)"
        ),
        "ai_interruption_rate": (
            "if(mapContains(span_attr_num, 'ai_interruption_rate'), "
            "span_attr_num['ai_interruption_rate'], null)"
        ),
        # Talk ratio: the API returns the raw ratio; the FE (TalkRatioCell)
        # derives an integer bot percentage via Math.round. Match that integer
        # percentage so equals filters the value the user sees.
        "talk_ratio": (
            "if(mapContains(span_attr_num, 'call.talk_ratio') "
            "AND span_attr_num['call.talk_ratio'] >= 0, "
            "round(span_attr_num['call.talk_ratio'] / "
            "(span_attr_num['call.talk_ratio'] + 1) * 100), null)"
        ),
        "agent_latency": (
            "if(mapContains(span_attr_num, 'avg_agent_latency_ms'), "
            "round(span_attr_num['avg_agent_latency_ms']), null)"
        ),
        "ai_interruptions": (
            "if(mapContains(span_attr_num, 'ai_interruption_count'), "
            "round(span_attr_num['ai_interruption_count']), null)"
        ),
        "user_interruptions": (
            "if(mapContains(span_attr_num, 'user_interruption_count'), "
            "round(span_attr_num['user_interruption_count']), null)"
        ),
        "stop_time_after_interruption": (
            "if(mapContains(span_attr_num, 'avg_stop_time_after_interruption_ms'), "
            "span_attr_num['avg_stop_time_after_interruption_ms'], null)"
        ),
        "llm_cost": (
            "if(mapContains(span_attr_num, 'cost_breakdown.llm'), "
            "span_attr_num['cost_breakdown.llm'], null)"
        ),
        "stt_cost": (
            "if(mapContains(span_attr_num, 'cost_breakdown.stt'), "
            "span_attr_num['cost_breakdown.stt'], null)"
        ),
        "tts_cost": (
            "if(mapContains(span_attr_num, 'cost_breakdown.tts'), "
            "span_attr_num['cost_breakdown.tts'], null)"
        ),
        "total_cost": (
            "if(mapContains(span_attr_num, 'cost_breakdown.total'), "
            "span_attr_num['cost_breakdown.total'], null)"
        ),
        "customer_cost": (
            "if(mapContains(span_attr_num, 'cost_breakdown.total'), "
            "span_attr_num['cost_breakdown.total'], null)"
        ),
        "llm_latency": (
            "if(mapContains(span_attr_num, 'modelLatencyAverage'), "
            "span_attr_num['modelLatencyAverage'], null)"
        ),
        "stt_latency": (
            "if(mapContains(span_attr_num, 'transcriberLatencyAverage'), "
            "span_attr_num['transcriberLatencyAverage'], null)"
        ),
        "tts_latency": (
            "if(mapContains(span_attr_num, 'voiceLatencyAverage'), "
            "span_attr_num['voiceLatencyAverage'], null)"
        ),
        "response_time": (
            "if(mapContains(span_attr_num, 'turnLatencyAverage'), "
            "span_attr_num['turnLatencyAverage'], null)"
        ),
    }

    # The public voice registry renders each value from the canonical
    # conversation root. These IDs are voice-specific (the global token alias
    # below already has root semantics through SYSTEM_METRIC_MAP), so direct
    # list/graph compilers can safely carry the same row-domain guard.
    VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS: dict[str, str] = (
        _voice_root_metric_expressions(
            VOICE_SYSTEM_METRIC_EXPRS,
            (
                "duration",
                "avg_agent_latency_ms",
                "turn_count",
                "talk_ratio",
                "user_interruption_count",
                "ai_interruption_count",
                "user_wpm",
                "bot_wpm",
                "agent_talk_percentage",
            ),
        )
    )

    # Voice system metrics that map to string span attributes
    VOICE_SYSTEM_METRIC_STR_MAP: dict[str, str] = {
        "ended_reason": "ended_reason",
        "call_status": "call.status",
    }

    # Provider-aware public voice strings live in the normalized map below.
    # Keep this legacy extension point for subclasses without routing any
    # canonical voice field through a less-specific expression.
    VOICE_SYSTEM_METRIC_STR_EXPRS: dict[str, str] = {}

    # Explicit public voice aliases always resolve to the same normalized
    # values returned by the voice-call list. Keeping this separate from the
    # legacy implicit maps prevents call_id/cost_cents SPAN_ATTRIBUTE filters
    # from silently opting into provider normalization; raw status is exposed
    # by its actual provider attribute key, ``call.status``.
    VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS = VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS

    PROMPT_SYSTEM_METRIC_EXPRS: dict[str, str] = {
        "prompt_name": _prompt_attr_expression(PROMPT_NAME_ATTR_KEYS),
        "prompt_version": _prompt_attr_expression(
            PROMPT_VERSION_ATTR_KEYS,
            number_keys=PROMPT_VERSION_ATTR_KEYS,
        ),
    }

    # These are string fields on the curated EndUser dimension (v2 `end_users`),
    # not columns on spans. Route them centrally here so trace/span/session/voice
    # views do not each rewrite user filters differently.
    _ENDUSER_STRING_COLUMNS: dict[
        str, Literal["user_id", "user_id_type", "user_id_hash"]
    ] = {
        "user_id": "user_id",
        "user": "user_id",
        "user_id_type": "user_id_type",
        "user_id_hash": "user_id_hash",
    }
    # Optional dimension columns (stored as '' or NULL when absent): is_null /
    # is_not_null test the user's value, not whether the span has an end user.
    _ENDUSER_OPTIONAL_COLUMNS: frozenset[str] = frozenset({"user_id_hash"})

    @staticmethod
    def _enduser_column_present(enduser_column: str) -> str:
        return f"notEmpty(ifNull({enduser_column}, ''))"

    # Filter operation -> SQL operator
    OP_MAP: dict[str, str] = {
        "equals": "=",
        "not_equals": "!=",
        "greater_than": ">",
        "less_than": "<",
        "greater_than_or_equal": ">=",
        "less_than_or_equal": "<=",
        "contains": "LIKE",
        "not_contains": "NOT LIKE",
        "starts_with": "LIKE",
        "ends_with": "LIKE",
        "is_null": "IS NULL",
        "is_not_null": "IS NOT NULL",
    }

    def __init__(
        self,
        table: str = "spans",
        annotation_label_ids: list[str] | None = None,
        query_mode: str = QUERY_MODE_TRACE,
        project_id: str | None = None,
        project_ids: list[str] | None = None,
        score_date_scope: bool = True,
        span_date_scope: bool = False,
        candidate_ids_param: str | None = None,
        candidate_entities_param: str | None = None,
        candidate_entities_table: str | None = None,
        resolved_candidate_spans_table: str | None = None,
        strict_trace_project_correlation: bool = False,
        trace_project_eval_config_ids: list[str] | tuple[str, ...] | None = None,
        strict_enduser_project_correlation: bool = False,
        annotation_label_set_known: bool = False,
        eval_filter_metadata: dict[str, EvalFilterMetadata] | None = None,
        resolved_candidate_sessions_table: str | None = None,
        eval_count_mode: bool = False,
        skill_window: SkillEvidenceWindow | None = None,
        metric_filter_context: str | None = None,
        metric_read_scopes: dict | None = None,
        metric_candidates=None,
        metric_outer_column: str | None = None,
        eval_relation_root_window: tuple[datetime, datetime] | None = None,
        root_row_metrics: bool = False,
        span_version_scope: bool = False,
        use_display_trace_name: bool = False,
    ) -> None:
        # Observe lists opt into newest-completed tiles. Session/user/dashboard
        # consumers retain matching across all live attempts by default.
        self.eval_count_mode = eval_count_mode
        # Trace mode only. When the outer statement already reads exactly one
        # root row per result row, compare root-only metric leaves on that row
        # instead of through a ``trace_id IN (...)`` subquery. The row then
        # matches in its own project version, and every such leaf holds on the
        # same root. Default off keeps the subquery SQL byte-identical.
        self.root_row_metrics = bool(root_row_metrics)
        # Trace mode only. When True, the ``trace_id IN (...)`` span subquery
        # of a system-metric leaf resolves each span key's latest version and
        # requires ``latest_is_deleted = 0`` and ``latest_project_version_id =
        # %(project_version_id)s`` so superseded or deleted span versions do
        # not match. The caller binds that param. Default off keeps the
        # subquery SQL byte-identical.
        self.span_version_scope = bool(span_version_scope)
        # Trace-list surfaces filter ``trace_name`` against the displayed root
        # name (``coalesce(nullIf(trace_name, ''), name, '')``) rather than the
        # raw stored column. Voice and span surfaces keep this False.
        self.use_display_trace_name = bool(use_display_trace_name)
        self.skill_window = skill_window
        # Native planners opt in only after capturing pins on one committed
        # manifest and canonical pre-page candidates. No fallback to the head
        # or page ids. metric_outer_column names the planner's canonical
        # (remap-resolved) conversation id column; there is no default.
        self.metric_filter_context = metric_filter_context
        self.metric_read_scopes = metric_read_scopes or {}
        self.metric_candidates = metric_candidates
        self.metric_outer_column = metric_outer_column
        self.table = table
        self.annotation_label_ids = annotation_label_ids or []
        self.query_mode = query_mode
        # Track which mode the outer caller bound in their params dict.
        # The outer ``BaseQueryBuilder`` binds either ``project_id`` (scalar)
        # OR ``project_ids`` (tuple), not both — see ``base.py``. The
        # filter builder must mirror that choice when emitting placeholders
        # inside score subqueries, otherwise execution fails with a
        # missing-parameter error. Don't collapse the two into a single list.
        self._org_scoped = project_ids is not None
        self.project_ids = (
            [str(p) for p in project_ids]
            if project_ids
            else ([str(project_id)] if project_id else None)
        )
        # When True, score subqueries (annotator / has_annotation /
        # my_annotations / per-label annotator) inject a lower-bound filter
        # on s.created_at using ``%(start_date)s`` from the outer params.
        # Callers that don't populate ``%(start_date)s`` must pass False.
        self.score_date_scope = score_date_scope
        # When True, trace-membership span subqueries (the ``trace_id IN
        # (SELECT trace_id FROM spans WHERE …)`` wraps emitted in trace-list
        # mode for system-metric / span-attribute / end-user filters) gain the
        # same lower-bound ``created_at >= %(start_date)s - INTERVAL 1 DAY``
        # filter the outer query uses. PERF: without it each filter subquery
        # scans the project's ENTIRE span history on every request — on
        # multi-month projects that dwarfs the paginated outer scan and is
        # the dominant cost of the trace list. The 1-day skew buffer matches
        # the outer query's (see trace_list.py build()); a trace whose root
        # is in-window has its children in-window bar ingest skew, so no
        # legitimately-matching trace is dropped. Opt-in (default False) so
        # builders that don't bind ``%(start_date)s`` keep byte-identical SQL.
        self.span_date_scope = span_date_scope
        # Root-start interval of the statement this ``has_eval`` relation
        # seeds, as ``(start, end)``. Only the trace-list candidate seed sets
        # it, because there the outer statement itself requires a live,
        # project-scoped root span in this interval; see
        # ``_has_eval_root_window_clauses``. ``None`` keeps byte-identical SQL.
        if eval_relation_root_window is not None:
            window_start, window_end = eval_relation_root_window
            if not window_start < window_end:
                raise ValueError("eval relation root window must be non-empty")
        self.eval_relation_root_window = eval_relation_root_window
        if (
            candidate_ids_param is not None
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate_ids_param) is None
        ):
            raise ValueError("candidate_ids_param must be an internal identifier")
        if (
            candidate_entities_param is not None
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate_entities_param)
            is None
        ):
            raise ValueError("candidate_entities_param must be an internal identifier")
        if (
            candidate_entities_table is not None
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate_entities_table)
            is None
        ):
            raise ValueError("candidate_entities_table must be an internal identifier")
        if (
            candidate_entities_param is not None
            and candidate_entities_table is not None
        ):
            raise ValueError(
                "candidate_entities_param and candidate_entities_table are mutually exclusive"
            )
        self.candidate_ids_param = candidate_ids_param
        self.candidate_entities_param = candidate_entities_param
        self.candidate_entities_table = candidate_entities_table
        if resolved_candidate_spans_table is not None and (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", resolved_candidate_spans_table)
            is None
            or query_mode != self.QUERY_MODE_SPAN
        ):
            raise ValueError(
                "resolved_candidate_spans_table requires an internal span relation"
            )
        # This optional relation must contain the already-resolved, live physical
        # candidates, including parent_span_id and start_time. It is code-owned,
        # never an HTTP-supplied table or a raw/insert-only candidate index.
        self.resolved_candidate_spans_table = resolved_candidate_spans_table
        if resolved_candidate_sessions_table is not None and (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", resolved_candidate_sessions_table)
            is None
            or query_mode != self.QUERY_MODE_TRACE
            or candidate_ids_param is None
        ):
            raise ValueError(
                "resolved_candidate_sessions_table requires a bounded internal trace relation"
            )
        # Only session classification supplies this already-live, finite mapping
        # of (project_id, session_id, trace_id), including remapped session IDs.
        # Trace/span callers must not inherit annotations from their session.
        self.resolved_candidate_sessions_table = resolved_candidate_sessions_table
        # Organization trace pages can contain the same textual trace id in
        # more than one project.  Their residual predicates are compiled as
        # finite, per-project branches and opt into this guard so score rows
        # are correlated by their authoritative tracer project as well as by
        # trace/span identity.  Keep the default off: existing single-project
        # callers retain byte-for-byte SQL and behaviour.
        self.strict_trace_project_correlation = bool(strict_trace_project_correlation)
        # Public list builders already resolve the project's active eval
        # configs for page hydration.  Reuse that authoritative finite set
        # when strict trace correlation is enabled so every candidate
        # classifier batch does not repeat the same PostgreSQL metadata read.
        # ``None`` preserves the legacy fallback for strict callers that do
        # not have the metadata available; an explicit empty tuple is a known
        # empty project set and therefore fails positive membership closed.
        self.trace_project_eval_config_ids = (
            tuple(
                dict.fromkeys(
                    str(config_id)
                    for config_id in trace_project_eval_config_ids
                    if config_id
                )
            )
            if trace_project_eval_config_ids is not None
            else None
        )
        # End-user membership can be project-scoped independently of eval
        # metadata.  User seeds need this fence without triggering the strict
        # eval-config discovery used by organization residual branches.
        self.strict_enduser_project_correlation = bool(
            strict_enduser_project_correlation
        )
        # ``annotation_label_ids=[]`` historically meant "metadata was not
        # supplied", so has_annotation fell back to a simple score-existence
        # check.  Callers that resolve a project's label set authoritatively
        # distinguish a known empty set from that legacy unknown state: with no
        # active labels, no row is annotated (``0 = 1`` for true, ``1 = 1`` for
        # false) and the query never widens to unrelated/legacy Score rows.
        self.annotation_label_set_known = bool(annotation_label_set_known)
        # Eval-task population proofs can compile hundreds of finite batches.
        # ``None`` retains the legacy per-compiler ORM resolution for public
        # callers. An explicit mapping (including an empty one) is authoritative
        # and must never fall back to PostgreSQL during a classifier batch.
        self.eval_filter_metadata = (
            {
                str(eval_id): EvalFilterMetadata(
                    tuple(str(config_id) for config_id in metadata.config_ids),
                    (
                        metadata.output_type
                        if metadata.output_type
                        in {"PASS_FAIL", "CHOICE", "CHOICES", "SCORE"}
                        else "SCORE"
                    ),
                )
                for eval_id, metadata in eval_filter_metadata.items()
            }
            if eval_filter_metadata is not None
            else None
        )
        self._param_counter: int = 0
        self._params: dict[str, Any] = {}

    def _candidate_filter(self, column: str) -> str:
        """Bound a relational/filter subquery to the active <=200-ID batch.

        The spans table's ``trace_id`` is compared bare. It is a ``String``
        column (``002_spans_v2.sql``) and is not one of ``_UUID_COLUMNS``, so
        the ``toString`` every other column takes here changed no value on it;
        it only hid the column from ``idx_trace_id`` and from the sorting key.
        Each classifier residual membership subquery therefore read the
        project's whole retained span history per candidate chunk, whatever
        its ``IN`` set held. Measured on production's high-volume tenant, the
        user-detail Traces page at thirty days: the seed completed, and the
        classifier died at the 9.5 s wall as ``ExceptionBeforeStart`` with
        zero bytes read, on eighteen candidates - the set is built while
        planning, before the first progress packet. The same statement already
        binds ``trace_id IN %(candidate_trace_ids)s`` bare in its innermost
        replay with the same literals, so the bare form admits exactly the rows
        the cast did and fails nowhere the statement did not already fail.
        Every other column keeps the cast: the trace-tags table's ``id`` and
        the Score-side expressions are not this column.
        """

        if self.candidate_ids_param is None:
            return ""
        if column == "trace_id":
            return f" AND {column} IN %({self.candidate_ids_param})s"
        return f" AND toString({column}) IN %({self.candidate_ids_param})s"

    def _candidate_span_entity_filter(
        self,
        trace_column: str,
        span_column: str,
    ) -> str:
        """Bound a span-side relational probe by its trace-scoped identity."""

        if self.candidate_entities_table is not None:
            return (
                f" AND (toString({trace_column}), toString({span_column})) "
                "IN (SELECT toString(trace_id), toString(id) FROM "
                f"{self.candidate_entities_table})"
            )
        if self.candidate_entities_param is not None:
            return (
                f" AND (toString({trace_column}), toString({span_column})) "
                f"IN %({self.candidate_entities_param})s"
            )
        return self._candidate_filter(span_column)

    def _candidate_trace_filter(self, column: str = "trace_id") -> str:
        """Scope trace-membership reads for either trace or span candidates.

        Span candidates resolve to their traces through a spans subquery keyed
        on the span id. The spans table's ``id`` and ``trace_id`` are both
        ``String`` (``002_spans_v2.sql`` and the legacy ``schema.py`` table),
        so ``toString`` changed no value on them; it only hid ``id`` from
        ``idx_id`` and ``trace_id`` from ``idx_trace_id`` and the sorting key.
        Each annotation-candidate residual therefore read the project's whole
        retained span history. Both are compared bare here, as the trace-mode
        ``_candidate_filter`` already does. Every other outer column keeps the
        cast: the trace-tags ``id`` and the saved-tags ``entity_id`` are not
        this table's ``trace_id``.
        """

        if self.candidate_ids_param is None:
            return ""
        if self.query_mode == self.QUERY_MODE_TRACE:
            return self._candidate_filter(column)
        if column == "trace_id":
            outer_column, selected = "trace_id", "trace_id"
        else:
            outer_column, selected = f"toString({column})", "toString(trace_id)"
        return (
            f" AND {outer_column} IN ("
            f"SELECT {selected} FROM {self.table} "
            f"WHERE {self._project_scope_predicate()} "
            f"AND is_deleted = 0 "
            f"AND id IN %({self.candidate_ids_param})s "
            "GROUP BY trace_id)"
        )

    def _score_side_candidate_filter(self, alias: str = "s") -> str:
        """Prune an annotation score probe before it feeds a spans join."""

        if (
            self.candidate_ids_param is None
            and self.candidate_entities_param is None
            and self.candidate_entities_table is None
        ):
            return ""
        observation_id = f"{alias}.observation_span_id"
        if self.query_mode == self.QUERY_MODE_SPAN:
            # Span-backed Score rows commonly leave ``trace_id`` NULL and
            # carry only ``observation_span_id``.  Filtering those raw score
            # rows by a (trace_id, span_id) tuple would therefore discard the
            # very annotations this join is meant to resolve.  The span-id
            # check is a safe candidate superset; ``_score_span_select`` joins
            # it back to the project-scoped spans table and applies the exact
            # trace/span tuple after resolution.
            if self.candidate_entities_table is not None:
                return (
                    f" AND toString({observation_id}) IN ("
                    f"SELECT toString(id) FROM {self.candidate_entities_table})"
                )
            if self.candidate_ids_param is not None:
                return self._candidate_filter(observation_id)
            return ""
        return (
            f" AND toString({observation_id}) IN ("
            f"SELECT toString(id) FROM {self.table} "
            f"WHERE {self._project_scope_predicate()} "
            "AND is_deleted = 0 "
            f"{self._span_membership_date_filter()} "
            f"AND toString(trace_id) IN %({self.candidate_ids_param})s)"
        )

    def _span_membership_date_filter(self) -> str:
        """Lower-bound ``created_at`` fragment for trace-membership span
        subqueries; empty unless the caller opted in via ``span_date_scope``."""
        if not self.span_date_scope:
            return ""
        return " AND created_at >= %(start_date)s - INTERVAL 1 DAY"

    def _live_error_date_filter(self) -> str:
        """Hour-floored lower bound for live-error span lookups with no end cap.

        Matches the trace-list and trace-graph contract so child ``ERROR`` spans
        arriving after ``end_date`` are included while flooring to whole hours.
        """
        if not self.span_date_scope:
            return ""
        return " AND created_at >= toStartOfHour(%(start_date)s - INTERVAL 1 DAY)"

    def _score_date_filter(self, alias: str = "s") -> str:
        """Return a lower-bound ``created_at`` filter for ``model_hub_score``.

        ``model_hub_score`` is ``PARTITION BY toYYYYMM(created_at)``; the
        lower bound prunes to the partitions in the visible window. We
        deliberately do **not** filter on ``s.project_id`` because in prod
        100% of score rows have ``project_id = 0000…`` (the column is
        Nullable and was never backfilled). Project scoping is enforced
        downstream via the spans join + the outer ``trace_id IN (…)``
        wrapper.
        """
        if not self.score_date_scope:
            return ""
        return f" AND {alias}.created_at >= %(start_date)s - INTERVAL 1 DAY"

    def _score_project_filter(self, alias: str = "s") -> str:
        """Fence every Score read to the same tracer project as its span.

        Span IDs and trace IDs are tenant-local, so the project-scoped spans
        join is not sufficient by itself: a Score from another project can
        carry the same textual identity. ``tracer_project_id`` is the
        authoritative denormalized tenant key for tracer Scores. Historic NULL
        rows deliberately fail closed until the existing backfill stamps them.
        """

        if not self.project_ids:
            return " AND 0"
        if self._org_scoped:
            return f" AND {alias}.tracer_project_id IN %(project_ids)s"
        return f" AND {alias}.tracer_project_id = toUUID(%(project_id)s)"

    @staticmethod
    def _score_live_predicate(alias: str = "s") -> str:
        """Require both application and CDC live state for a Score row.

        ``model_hub_score`` is a legacy PeerDB-backed ReplacingMergeTree. A
        hard-delete CDC version can retain ``deleted = false`` from the source
        payload, so the application soft-delete flag alone resurrects that row
        after ``FINAL`` selects the higher version. Keep both predicates at
        every Score filter read boundary.
        """

        return f"{alias}.deleted = false AND {alias}._peerdb_is_deleted = 0"

    def _strict_span_project_filter(self) -> str:
        """Scope end-user span membership to the caller's project boundary."""

        if not (
            self.strict_trace_project_correlation
            or self.strict_enduser_project_correlation
        ):
            return ""
        if self._org_scoped:
            return " AND project_id IN %(project_ids)s"
        return " AND project_id = toUUID(%(project_id)s)"

    def _scoped_spans_date_filter(self) -> str:
        """Return the physical time bound for Score-to-span resolution.

        The legacy spans table is partitioned by ``created_at``. CH25 overrides
        this hook because its direct-write spans table is partitioned and sorted
        by ``start_time`` instead.
        """

        if not self.score_date_scope:
            return ""
        return "AND created_at >= %(start_date)s - INTERVAL 1 DAY"

    def _scoped_spans_subquery(
        self,
        *,
        select_cols: str,
        extra_where: str = "",
        score_side_where: str = "",
    ) -> str:
        """Return a ``spans`` subquery pre-filtered to the current project + date window.

        Wrapping spans in a subquery (vs. adding the same predicates to a
        ``LEFT JOIN spans ON …`` clause) is what actually prunes the spans
        partitions. ON-clause predicates filter *after* the read, so the
        full 12M+ row spans table is still scanned. Wrapping in
        ``SELECT … FROM spans WHERE project_id = X AND created_at >= Y``
        unlocks partition pruning by ``project_id`` and ``toYYYYMM(created_at)``.

        When ``score_side_where`` is provided, also gate on
        ``id IN (SELECT observation_span_id FROM model_hub_score WHERE … {score_side_where})``.
        For trace-only score data (where 100% of scores have
        ``observation_span_id = ''``) this collapses the inner set to zero
        and the JOIN becomes free — getting the annotator filter to ~65 ms
        end-to-end vs ~12 s without it. For span-scoped data it bounds the
        spans-side read to only span ids that actually have a matching
        score for this annotator / label / etc.
        """
        # Mirror the placeholder shape the caller put in self.params. When
        # constructed in org-scoped mode the outer query exposes
        # ``%(project_ids)s`` (a tuple) and never ``%(project_id)s``, even
        # for a single-project org. Using ``project_id =`` with a single-
        # element ``project_ids`` was a real bug: the binding lookup
        # missed ``project_id`` at execution time. Track which mode the
        # outer query bound rather than inferring from list length.
        if self._org_scoped:
            project_pred = "project_id IN %(project_ids)s"
        else:
            project_pred = "project_id = %(project_id)s"
        date_pred = self._scoped_spans_date_filter()
        extra = f" AND {extra_where}" if extra_where else ""
        candidate_filter = (
            self._candidate_span_entity_filter("trace_id", "id")
            if self.query_mode == self.QUERY_MODE_SPAN
            else self._candidate_filter("trace_id")
        )
        if score_side_where:
            score_date = self._score_date_filter()
            score_project = self._score_project_filter()
            score_candidate = self._score_side_candidate_filter()
            id_filter = (
                f" AND id IN ("
                f"SELECT observation_span_id FROM model_hub_score AS s FINAL "
                f"WHERE {self._score_live_predicate('s')} "
                f"AND notEmpty(s.observation_span_id)"
                f"{score_date}"
                f"{score_project}"
                f"{score_candidate}"
                f" {score_side_where})"
            )
        else:
            id_filter = ""
        if self.resolved_candidate_spans_table is not None:
            # The caller resolved every version of each physical candidate
            # before filtering. Do not read all historical spans again, and do
            # not resurrect a historical root role when resolving trace Scores.
            return (
                f"(SELECT {select_cols} FROM {self.resolved_candidate_spans_table} "
                f"WHERE {project_pred}{candidate_filter}{extra}{id_filter})"
            )
        return (
            f"(SELECT {select_cols} FROM spans "
            f"WHERE {project_pred} "
            f"{date_pred} "
            f"AND is_deleted = 0"
            f"{candidate_filter}"
            f"{extra}"
            f"{id_filter})"
        )

    def _next_param(self, prefix: str = "p") -> str:
        """Generate a unique parameter name."""
        self._param_counter += 1
        return f"{prefix}_{self._param_counter}"

    def _uuid_in_clause(self, values: Any, prefix: str) -> str | None:
        """Return a ClickHouse UUID IN-list with individually bound params."""
        if getattr(self, "_strict_mode", False):
            clean_values: list[str] = []
            for raw in values:
                if not raw:
                    return None
                try:
                    clean_values.append(str(uuid.UUID(str(raw).strip())))
                except (AttributeError, TypeError, ValueError):
                    return None
        else:
            clean_values = [str(v) for v in values if v]
        if not clean_values:
            return None
        placeholders = []
        for value in clean_values:
            param = self._next_param(prefix)
            self._params[param] = value
            placeholders.append(f"toUUID(%({param})s)")
        return ", ".join(placeholders)

    @classmethod
    def _sql_op(cls, filter_op: str | None) -> str | None:
        """Return a SQL comparison operator for canonical filter ops only."""
        if not filter_op:
            return None
        return cls.OP_MAP.get(filter_op)

    @staticmethod
    def _eval_choice_array_expr() -> str:
        """ClickHouse stores eval choices as a JSON string; parse before membership."""
        return "JSONExtract(output_str_list, 'Array(String)')"

    @staticmethod
    def _eval_latest_state_columns(eval_table: str) -> tuple[str, str]:
        """Return the version column and live-state columns for an eval table.

        The direct-write v2 table uses ``_version``/``is_deleted`` while the
        legacy CDC mirror uses ``_peerdb_version`` plus both CDC and app
        tombstones.  The live columns are projected through the candidate-
        scoped latest-state subquery so deletion is evaluated *after* version
        collapse; filtering them before ``LIMIT 1 BY id`` would resurrect an
        older live version of a tombstoned eval.
        """

        if eval_table.endswith("_v2"):
            return "_version", "is_deleted"
        return "_peerdb_version", "_peerdb_is_deleted, deleted"

    @staticmethod
    def _score_trace_id_expr() -> str:
        """Resolve a Score row to the trace id rendered by the spans table."""
        return (
            "if(isNull(s.trace_id) "
            "OR s.trace_id = toUUID('00000000-0000-0000-0000-000000000000'), "
            "sp.trace_id, toString(s.trace_id))"
        )

    def _score_trace_select(
        self,
        extra_where: str = "",
        *,
        alias: str = "trace_id",
        distinct: bool = True,
    ) -> str:
        """Return a Score subquery that resolves span-backed annotations.

        Unified Score rows created from inline/span annotations often leave
        ``trace_id`` empty and only populate ``observation_span_id``. Resolve
        through ``spans`` so trace filters match the same annotations the UI
        renders in the trace row.
        """
        score_trace_expr = self._score_trace_id_expr()
        session_join = ""
        session_scope = ""
        if self.resolved_candidate_sessions_table is not None:
            has_session = (
                "ifNull(s.trace_session_id, "
                "toUUID('00000000-0000-0000-0000-000000000000')) != "
                "toUUID('00000000-0000-0000-0000-000000000000')"
            )
            session_join = (
                f"LEFT JOIN {self.resolved_candidate_sessions_table} AS session_sp "
                "ON session_sp.session_id = s.trace_session_id "
                "AND session_sp.project_id = s.tracer_project_id "
            )
            score_trace_expr = (
                f"if({has_session}, toString(session_sp.trace_id), {score_trace_expr})"
            )
            # A missing join must not turn into a zero/default trace match.
            session_scope = (
                f" AND (NOT ({has_session}) "
                "OR session_sp.session_id = s.trace_session_id)"
            )
        select_keyword = "SELECT DISTINCT" if distinct else "SELECT"
        extra_clause = f" {extra_where}" if extra_where else ""
        date_clause = self._score_date_filter("s")
        project_clause = self._score_project_filter("s")
        candidate_filter = self._candidate_filter(score_trace_expr)
        # Wrap spans in a project + date-scoped subquery, also gated by
        # ``id IN (score rows matching extra_where)`` — see
        # ``_scoped_spans_subquery``. For trace-only scoring (100% empty
        # observation_span_id) this collapses the spans read to zero rows
        # and the annotator filter returns in ~65 ms.
        spans_subq = self._scoped_spans_subquery(
            select_cols="id, trace_id",
            score_side_where=extra_where,
        )
        return (
            f"{select_keyword} {score_trace_expr} AS {alias} "
            f"FROM model_hub_score AS s FINAL "
            f"LEFT JOIN {spans_subq} AS sp "
            f"ON sp.id = s.observation_span_id "
            f"{session_join}"
            f"WHERE {self._score_live_predicate('s')} "
            f"AND isNotNull({score_trace_expr}) "
            f"AND {score_trace_expr} != ''"
            f"{candidate_filter}"
            f"{date_clause}"
            f"{project_clause}"
            f"{session_scope}"
            f"{extra_clause}"
        )

    @staticmethod
    def _score_span_id_expr() -> str:
        """Resolve a Score row to the span id it should filter in span mode."""
        return "if(ifNull(s.observation_span_id, '') != '', scored_sp.id, root_sp.id)"

    @staticmethod
    def _score_span_trace_expr() -> str:
        """Resolve the trace half of a span-scoped Score identity.

        Inline annotations often have only ``observation_span_id``.  For
        those rows the authoritative trace is the one on the joined span;
        trace-scoped scores instead retain their own trace and map to its
        root span.
        """
        return (
            "if(ifNull(s.observation_span_id, '') != '', "
            "scored_sp.trace_id, toString(s.trace_id))"
        )

    def _project_scope_predicate(self, table_alias: str | None = None) -> str:
        """Return the project predicate shape already bound by the outer query."""
        column = f"{table_alias}.project_id" if table_alias else "project_id"
        if self._org_scoped and self.project_ids is not None:
            return f"{column} IN %(project_ids)s"
        if self.project_ids:
            return f"{column} = %(project_id)s"
        return "1 = 1"

    @staticmethod
    def _values_look_like_uuids(value: Any) -> bool:
        """True when every non-empty supplied value parses as a UUID."""
        import uuid as _uuid

        values = value if isinstance(value, list) else [value]
        clean_values = [v for v in values if v not in (None, "")]
        if not clean_values:
            return False
        try:
            for item in clean_values:
                _uuid.UUID(str(item))
        except (TypeError, ValueError):
            return False
        return True

    def _score_resolved_span_columns_sql(self) -> str:
        """Legacy physical key; CH25 supplies its additional discriminators."""
        return "id, trace_id, start_time"

    def _score_span_join_conditions_sql(self) -> tuple[str, str]:
        """Legacy joins; resolved CH25 candidates add physical scope fences."""
        return (
            "scored_sp.id = s.observation_span_id",
            "root_sp.trace_id = toString(s.trace_id)",
        )

    def _score_resolved_span_entity_sql(
        self, score_trace_expr: str, score_span_expr: str
    ) -> str:
        # Project scope is supplied by the candidate/Score relations. Preserve
        # the legacy exact-time identity rather than silently changing it.
        score_start = (
            "if(ifNull(s.observation_span_id, '') != '', "
            "scored_sp.start_time, root_sp.start_time)"
        )
        return (
            f"tuple(toString({score_trace_expr}), toString({score_span_expr}), "
            f"toUnixTimestamp64Micro({score_start}))"
        )

    def _score_span_select(
        self,
        extra_where: str = "",
        *,
        alias: str = "span_id",
        distinct: bool = True,
    ) -> str:
        """Return a Score subquery scoped to the visible span row.

        Span annotations match their exact ``observation_span_id``. Trace-level
        annotations fall back to the root span only; otherwise filtering the
        spans tab by an annotation on one trace leaks every child span from that
        trace into the result.
        """
        score_span_expr = self._score_span_id_expr()
        score_trace_expr = self._score_span_trace_expr()
        score_span_entity_expr = (
            f"tuple(toString({score_trace_expr}), toString({score_span_expr}))"
        )
        resolved_physical_candidates = self.resolved_candidate_spans_table is not None
        if resolved_physical_candidates:
            # Preserve the complete identity selected by the latest candidate
            # relation. Root-only Scores must not leak to a different physical
            # span that happens to reuse its external trace/id pair.
            score_span_entity_expr = self._score_resolved_span_entity_sql(
                score_trace_expr, score_span_expr
            )
        select_keyword = "SELECT DISTINCT" if distinct else "SELECT"
        extra_clause = f" {extra_where}" if extra_where else ""
        date_clause = self._score_date_filter("s")
        project_clause = self._score_project_filter("s")
        candidate_filter = self._candidate_span_entity_filter(
            score_trace_expr, score_span_expr
        )
        # Resolve span-backed scores through an exact project/date/candidate
        # span lookup.  Keep trace-backed scores on a separate root-only join:
        # applying the score-side observation-id gate to that join would make
        # every trace-only score disappear because its observation id is NULL.
        scored_spans_subq = self._scoped_spans_subquery(
            select_cols=(
                self._score_resolved_span_columns_sql()
                if resolved_physical_candidates
                else "id, trace_id"
            ),
            score_side_where=extra_where,
        )
        root_spans_subq = self._scoped_spans_subquery(
            select_cols=(
                self._score_resolved_span_columns_sql()
                if resolved_physical_candidates
                else "id, trace_id"
            ),
            extra_where="(parent_span_id IS NULL OR parent_span_id = '')",
        )
        scored_join, root_join = self._score_span_join_conditions_sql()
        return (
            f"{select_keyword} {score_span_entity_expr} AS {alias} "
            f"FROM model_hub_score AS s FINAL "
            f"LEFT JOIN {scored_spans_subq} AS scored_sp "
            f"ON {scored_join} "
            f"LEFT JOIN {root_spans_subq} AS root_sp "
            f"ON {root_join} "
            f"WHERE {self._score_live_predicate('s')} "
            f"AND isNotNull({score_trace_expr}) "
            f"AND {score_trace_expr} != '' "
            f"AND isNotNull({score_span_expr}) "
            f"AND {score_span_expr} != ''"
            f"{candidate_filter}"
            f"{date_clause}"
            f"{project_clause}"
            f"{extra_clause}"
        )

    def _score_entity_select(
        self,
        extra_where: str = "",
        *,
        alias: str = "entity_id",
        distinct: bool = True,
    ) -> str:
        if self.query_mode == self.QUERY_MODE_SPAN:
            return self._score_span_select(extra_where, alias=alias, distinct=distinct)
        return self._score_trace_select(extra_where, alias=alias, distinct=distinct)

    def _score_entity_column(self) -> str:
        if self.resolved_candidate_spans_table is not None:
            return "tuple(trace_id, id, toUnixTimestamp64Micro(start_time))"
        return (
            "tuple(trace_id, id)"
            if self.query_mode == self.QUERY_MODE_SPAN
            else "trace_id"
        )

    def _score_membership_condition(
        self, extra_where: str = "", *, predicate: str = "", negate: bool = False
    ) -> str:
        """Match Score existence; v2 can evaluate it on the resolved span row.

        Keep the late value predicate separate from the legacy Score-to-span
        seed restriction so existing legacy query shapes remain unchanged.
        """
        operator = "NOT IN" if negate else "IN"
        return (
            f"{self._score_entity_column()} {operator} "
            f"({self._score_entity_select(extra_where)}{predicate})"
        )

    def _score_label_completeness_condition(
        self, label_ids: list[str], *, negate: bool = False
    ) -> str:
        label_params = []
        for label_id in label_ids:
            param = self._next_param("lbl")
            self._params[param] = str(label_id)
            label_params.append(f"toUUID(%({param})s)")
        fully_annotated = (
            self._score_entity_select(
                f"AND s.label_id IN ({', '.join(label_params)})",
                alias="entity_id",
                distinct=False,
            )
            + f" GROUP BY entity_id HAVING uniqExact(s.label_id) >= {len(label_ids)}"
        )
        operator = "NOT IN" if negate else "IN"
        return f"{self._score_entity_column()} {operator} ({fully_annotated})"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _skill_window_bounds(self, window: SkillEvidenceWindow | None = None) -> str:
        # A fragment without its own window is late-bound to the enclosing
        # query's dates by bind_outer_skill_bounds, not a fresh default range.
        return window.bounds if window else SkillEvidenceWindow.bounds

    def _skill_candidate_filter(self) -> str:
        """Select candidate *traces* even when Observe is classifying spans."""
        if self.query_mode == self.QUERY_MODE_TRACE:
            return self._candidate_filter("trace_id")
        if self.query_mode == self.QUERY_MODE_SPAN:
            span_batch = self._candidate_span_entity_filter("trace_id", "id")
            if span_batch:
                # A sibling load can qualify a root-only span candidate batch.
                span_source = self.resolved_candidate_spans_table or "spans"
                return (
                    " AND (project_id, trace_id) IN (SELECT project_id, trace_id "
                    f"FROM {span_source} WHERE {self._project_scope_predicate()}{span_batch})"
                )
        return ""

    def _skill_replay_sql(self, keys_sql: str, *, span_keys: bool) -> tuple[str, str]:
        """Return the CTEs and physical read for all revisions of precisely these keys.

        Only the narrow identity/date discovery touches historical partitions.
        Use bare indexed IDs for both reads; the complete identity prevents ID
        collisions across tenants (and across traces for OTel span IDs).
        """
        keys = "skill_load_keys" if span_keys else "skill_root_keys"
        days = "skill_load_days" if span_keys else "skill_root_days"
        identity = "project_id, trace_id, id" if span_keys else "project_id, trace_id"
        guard = f"{self._project_scope_predicate()} AND trace_id IN (SELECT trace_id FROM {keys})"
        if span_keys:
            guard += f" AND id IN (SELECT id FROM {keys})"
        if span_keys or self._org_scoped:
            guard += f" AND ({identity}) IN (SELECT DISTINCT {identity} FROM {keys})"
        return (
            f"WITH {keys} AS ({keys_sql}), {days} AS ("
            f"SELECT DISTINCT toDate(start_time) AS revision_day FROM spans PREWHERE {guard})",
            f"FROM spans AS rev PREWHERE {guard} "
            f"AND toDate(rev.start_time) IN (SELECT revision_day FROM {days})",
        )

    def _skill_key_window(self, window: SkillEvidenceWindow | None) -> str:
        # `bounds` can carry additional candidate constraints; `condition`
        # includes exact datetime exclusions. Neither restricts revision replay.
        if window and window.bounds != window.condition:
            return f"{window.bounds} AND ({window.condition})"
        return self._skill_window_bounds(window)

    @staticmethod
    def _skill_identity_cte(verified_identities_param: str | None) -> str:
        if verified_identities_param is None:
            return ""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", verified_identities_param):
            raise ValueError("verified_identities_param must be an internal identifier")
        # One bound array per statement, including when the caller's catalogue
        # is empty. Avoid IN () and duplicating the array in native wire SQL.
        return (
            "WITH skill_identity_set AS (SELECT arrayJoin("
            f"CAST(%({verified_identities_param})s AS Array(Tuple(String, String, String)))) AS identity) "
        )

    def _skill_load_key_predicate(
        self,
        failed: bool,
        window: SkillEvidenceWindow | None,
        *,
        verified: bool = False,
    ) -> str:
        if failed:
            witness = "status = 'ERROR' AND attrs_string['fi.skill.version_id'] = ''"
        else:
            witness = (
                "indexHint(has(mapKeys(attrs_string), 'fi.skill.version_id'))"
                " AND has(attrs_string.keys, 'fi.skill.version_id')"
                " AND attrs_string['fi.skill.version_id'] != '' AND status != 'ERROR'"
            )
            if verified:
                witness += (
                    " AND (attrs_string['fi.skill.id'], attrs_string['fi.skill.version_id'], "
                    "attrs_string['fi.skill.digest']) IN (SELECT identity.1, identity.2, identity.3 FROM skill_identity_set)"
                )
        # Budget only: a denied key must not use up the key cap or paged
        # budget. The elected row is checked again in skill_live_rows_sql.
        denied_via = self._skill_load_via_predicate("attrs_string['fi.skill.load.via']")
        return (
            f"{self._project_scope_predicate()} AND {self._skill_key_window(window)}"
            f"{self._skill_candidate_filter()} AND is_deleted = 0 AND {witness} AND name = 'skill.load'"
            f"{denied_via}"
        )

    @functools.cached_property
    def _skill_load_via_exclusions(self) -> SkillLoadViaExclusions:
        # One snapshot per compiler, so key nomination and the elected-row
        # check always render the same B7 denials.
        return resolve_skill_load_via_exclusions(self.project_ids or ())

    def prime_skill_load_via_exclusions(self) -> SkillLoadViaExclusions:
        """Resolve this compiler's B7 denials now (they may read Postgres).

        Call it on the request thread before handing the compiler to a worker
        thread, so the worker never opens its own database connection.
        """
        return self._skill_load_via_exclusions

    def deny_every_workspace_skill_load_via(self) -> SkillLoadViaExclusions:
        """Fail closed when priming could not read Postgres.

        This compiler's projects take every workspace's denials from now on.
        """
        exclusions = every_workspace_skill_load_via_exclusions(self.project_ids or ())
        # Replaces the cached snapshot, so every later SQL renders the same.
        self._skill_load_via_exclusions = exclusions
        return exclusions

    def _skill_load_via_predicate(self, column: str) -> str:
        return skill_load_via_exclusion_sql(column, self._skill_load_via_exclusions)

    @staticmethod
    def _capped_skill_keys(distinct_keys_sql: str, max_keys: int | None) -> str:
        # Limit distinct keys (not evidence rows) without ordering: admission
        # can stop after the first excess key, and never returns a prefix.
        cap = SKILL_REPLAY_BATCH_SIZE if max_keys is None else max_keys
        return (
            "SELECT project_id, trace_id, id FROM (SELECT *, count() OVER () AS key_count "
            f"FROM ({distinct_keys_sql} LIMIT {cap + 1})) "
            f"WHERE throwIf(key_count > {cap}, '{SKILL_REPLAY_OVERFLOW_MESSAGE}') = 0"
        )

    @staticmethod
    def _skill_key_page_sql(
        identity_cte: str, condition: str, *, continued: bool
    ) -> str:
        cursor = (
            f" AND ({_SKILL_SPAN_ORDER}) > "
            "(toUUID(%(skill_after_project)s), %(skill_after_type)s, %(skill_after_service)s, "
            "toDateTime(%(skill_after_hour)s, 'UTC'), %(skill_after_trace)s, %(skill_after_id)s)"
            if continued
            else ""
        )
        # Rank only the already limited, storage-ordered page. Only its last
        # row needs to carry the two variable-width sort dimensions back to the
        # client. NULL explicitly refuses a required oversized key/cursor.
        key_bytes = "length(p.trace_id) + length(p.id)"
        cursor_ok = (
            f"p.pos = %(skill_page_size)s AND length(p.observation_type) + "
            f"length(p.service_name) + {key_bytes} <= {_SKILL_CURSOR_TEXT_BYTES}"
        )
        return f"""{identity_cte}SELECT p.project_id AS project_id, p.skill_hour AS skill_hour,
                if({key_bytes} <= {_SKILL_CURSOR_TEXT_BYTES}, p.trace_id, NULL) AS trace_id,
                if({key_bytes} <= {_SKILL_CURSOR_TEXT_BYTES}, p.id, NULL) AS id,
                CAST(if({cursor_ok}, p.observation_type, NULL) AS Nullable(String)) AS observation_type,
                CAST(if({cursor_ok}, p.service_name, NULL) AS Nullable(String)) AS service_name
            FROM (
                SELECT *, row_number() OVER (ORDER BY project_id, observation_type, service_name,
                                                    skill_hour, trace_id, id) AS pos
                FROM (
                    SELECT project_id, observation_type, service_name,
                           toUnixTimestamp(toStartOfHour(start_time)) AS skill_hour, trace_id, id
                    FROM spans WHERE {condition}{cursor}
                    ORDER BY {_SKILL_SPAN_ORDER} LIMIT %(skill_page_limit)s
                )
            ) AS p ORDER BY p.pos"""

    def iter_skill_load_replays(
        self,
        read_keys: Callable[[str, dict], Iterable[dict]],
        *,
        skill_window: SkillEvidenceWindow,
        failed: bool = False,
        batch_size: int = SKILL_REPLAY_BATCH_SIZE,
        params: dict | None = None,
        verified_identities_param: str | None = None,
        files_read: bool = False,
    ) -> Iterator[tuple[str, dict]]:
        """Yield each admitted logical key once, in physical discovery order.

        ``read_keys`` must use the caller's deadline and return every row or
        raise. Existence readers may stop on a verified winner. Exact readers
        must exhaust the iterator (an empty *winner* page is not EOF) or fail
        their read budget. ``params`` carries caller binds, including the list
        of (skill, version, digest) triples named by ``verified_identities_param``
        when provided. Catalogue matching only applies to successful loads.
        No value obtained from ClickHouse is interpolated back into SQL.
        Except build_loaded_version_ids' _UUID_TEXT-checked loaded_version_found.
        """
        if not self.project_ids or self.table != "spans":
            raise ValueError("Skill load paging requires project-scoped spans")
        if (
            type(batch_size) is not int
            or not 1 <= batch_size <= SKILL_REPLAY_BATCH_SIZE
        ):
            raise ValueError("Invalid skill load replay batch size")
        scope: dict[str, Any] = (
            {"project_ids": tuple(self.project_ids)}
            if self._org_scoped
            else {"project_id": self.project_ids[0]}
        )
        binds = {**(params or {}), **scope, **skill_window.params}
        identity_cte = self._skill_identity_cte(
            None if failed else verified_identities_param
        )
        condition = self._skill_load_key_predicate(
            failed, skill_window, verified=bool(identity_cte)
        )
        replay = self.skill_live_rows_sql(
            failed=failed,
            skill_window=skill_window,
            bound_load_keys=True,
            verified_identities_param=verified_identities_param,
            files_read=files_read,
        )
        limit = batch_size + 1
        seen: set[tuple[str, str, str]] = set()
        seen_bytes = 0
        after: dict[str, Any] = {}
        while True:
            sql = self._skill_key_page_sql(
                identity_cte, condition, continued=bool(after)
            )
            # One lookahead row proves there is more to read, but is neither
            # charged nor replayed until the next page. A full final page
            # doesn't need another statement (or a bindable cursor) to prove EOF.
            raw_rows = read_keys(
                sql,
                {
                    **binds,
                    **after,
                    "skill_page_size": batch_size,
                    "skill_page_limit": limit,
                },
            )
            page = list(islice(raw_rows, limit + 1))
            if len(page) > limit:
                raise ValueError("Skill load key page exceeds its bound")
            continued = len(page) == limit
            if continued:
                page.pop()
            keys: list[tuple[str, str, str]] = []
            array_bytes = 2
            for row in page:
                if row["trace_id"] is None or row["id"] is None:
                    raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)
                key = (str(row["project_id"]), row["trace_id"], row["id"])
                if key not in seen:
                    raw_bytes = sum(len(field.encode("utf-8")) for field in key)
                    seen_bytes += raw_bytes
                    if (
                        len(seen) >= _SKILL_PAGED_KEY_BUDGET
                        or seen_bytes > _SKILL_PAGED_KEY_BYTES
                    ):
                        raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)
                    seen.add(key)
                    # Native binds inline escaped strings; 3 quoted fields plus
                    # delimiters cost at most 16 + 2x the UTF-8 byte count.
                    cost = 16 + 2 * raw_bytes
                    if keys and array_bytes + cost > _SKILL_REPLAY_ARRAY_BYTES:
                        yield replay, {**binds, "skill_replay_keys": keys}
                        keys, array_bytes = [], 2
                    array_bytes += cost
                    keys.append(key)
            if keys:
                yield replay, {**binds, "skill_replay_keys": keys}
            if not continued:
                return
            # A strict cursor skips any remaining revisions tied at the last
            # physical key: all have the same logical identity, already replayed.
            # Advance even if every row in this raw page was previously seen.
            last = page[-1]
            if last["observation_type"] is None or last["service_name"] is None:
                raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)
            after = {
                "skill_after_project": str(last["project_id"]),
                "skill_after_type": last["observation_type"],
                "skill_after_service": last["service_name"],
                "skill_after_hour": last["skill_hour"],
                "skill_after_trace": last["trace_id"],
                "skill_after_id": last["id"],
            }

    def skill_live_rows_sql(
        self,
        *,
        failed: bool = False,
        skill_window: SkillEvidenceWindow | None = None,
        bound_load_keys: bool = False,
        verified_identities_param: str | None = None,
        files_read: bool = False,
    ) -> str:
        """Live load evidence from the latest eligible revision of each logical span.

        Raw SQL callers bind ``skill_window.params`` on the containing query.
        ``translate`` binds them itself. Only legacy callers with no window
        object defer the integer bounds to the enclosing statement, where
        ``bind_outer_skill_bounds`` can use its frozen dates. For a catalogue-
        restricted successful load, bind ``verified_identities_param`` to a
        list of (skill_id, version_id, digest) triples. An empty list matches
        nothing; None means no catalogue constraint. Replay is unrestricted.
        ``files_read`` adds the winning revision's per-file read evidence
        (ordinals and counts, never paths), including count-only reports.
        """
        if not self.project_ids:
            raise _unsupported_filter_shape("SKILL filters require a project scope")
        if failed and files_read:
            raise ValueError("Failed loads have no file read evidence")
        from tracer.services.clickhouse.query_builders.session_list import (
            ResolvedSpanSource,
        )

        project = self._project_scope_predicate()
        skill_window = skill_window or self.skill_window
        window = skill_window.condition if skill_window else self._skill_window_bounds()
        identity_cte = self._skill_identity_cte(
            None if failed else verified_identities_param
        )
        admitted_version = ""
        if self.table == ResolvedSpanSource.SAMPLING.value:
            # SamplingQuery's dependency_source has already applied its arrival
            # watermark but still contains tombstones. Elect here before the
            # sampling_source live-row filter, or a pre-cutoff deletion under
            # a changed sorting key can resurrect the old physical row. The
            # winner itself (not just its logical key) must have been admitted.
            ctes = ""
            if bound_load_keys:
                raise ValueError("Load key pages are not a sampling source")
            if files_read:
                raise _unsupported_filter_shape(
                    "skill.file is not available for sampled reads"
                )
            # dependency_source supplies all eligible revisions of the traces
            # being sampled; sampling_source defines candidate row admission.
            keys_sql = (
                "SELECT project_id, trace_id, id FROM sampling_source WHERE "
                f"{project} AND {window}{self._skill_candidate_filter()} AND name = 'skill.load'"
            )
            replay = (
                f"FROM dependency_source WHERE {project} "
                f"AND (project_id, trace_id, id) IN ({keys_sql})"
            )
            admitted_version = (
                " AND (project_id, trace_id, span_id, live_version) IN "
                f"(SELECT project_id, trace_id, id, _version FROM {ResolvedSpanSource.SAMPLING.value})"
            )
        else:
            if bound_load_keys:
                keys_sql = (
                    "SELECT toUUID(k.1) AS project_id, k.2 AS trace_id, k.3 AS id "
                    "FROM (SELECT arrayJoin(%(skill_replay_keys)s) AS k)"
                )
            else:
                # Embedded membership/aggregate statements cannot page. Admit
                # one full batch (or the window's own limit), or fail
                # explicitly *before* historical replay. A LIMIT on the
                # evidence itself could silently undercount.
                keys_sql = self._capped_skill_keys(
                    "SELECT DISTINCT project_id, trace_id, id FROM spans WHERE "
                    + self._skill_load_key_predicate(
                        failed, skill_window, verified=bool(identity_cte)
                    ),
                    skill_window.max_load_keys if skill_window else None,
                )
            ctes, replay = self._skill_replay_sql(keys_sql, span_keys=True)
        if failed:
            projection = (
                "project_id, trace_id, span_id, start_time, skill_name, requested_label, "
                "requested_version, load_via, error_type, service_name, agent_name, "
                "context_id, context_version_id"
            )
            specific_fields = (
                "argMax(attrs_string['error.type'], _version) AS error_type,"
            )
            outcome = "status = 'ERROR' AND skill_version_id = ''"
        else:
            projection = (
                "project_id, trace_id, span_id, start_time, skill_id, skill_version_id, "
                "skill_name, skill_version, skill_digest, requested_label, requested_version, "
                "load_via, evidence, cached, root_file, status, service_name, agent_name, "
                "context_id, context_version_id, via_context_version_id, binding_id"
            )
            specific_fields = """
                       argMax(attrs_string['fi.skill.id'], _version) AS skill_id,
                       argMax(toUInt32(attrs_number['fi.skill.version']), _version) AS skill_version,
                       argMax(attrs_string['fi.skill.digest'], _version) AS skill_digest,
                       argMax(attrs_string['fi.skill.load.evidence'], _version) AS evidence,
                       argMax(toUInt8(attrs_bool['fi.skill.load.cached']), _version) AS cached,
                       argMax(toUInt8(attrs_bool['fi.skill.load.root_file']), _version) AS root_file,
                       argMax(attrs_string['fi.skill.via_context.version_id'], _version) AS via_context_version_id,
                       argMax(attrs_string['fi.context.binding_id'], _version) AS binding_id,"""
            outcome = "skill_version_id != '' AND status != 'ERROR'"
            unmanaged = "attrs_number['fi.skill.files_read.unmanaged_count']"
            ordinals = SKILL_FILES_READ_ORDINALS_SQL
            if files_read:
                projection += (
                    ", files_read_ordinals, files_read_unmanaged, files_read_dropped"
                )
                specific_fields += """
                       argMax(attrs_number['fi.skill.files_read.dropped_count'], _version) AS files_read_dropped,"""
            else:
                # Only decode ordinals on a normal load read if needed to
                # distinguish a mixed batch from a count-only host report.
                ordinals = f"if({unmanaged} > 0, {ordinals}, CAST([], 'Array(Int32)'))"
                outcome += f" AND NOT ({SKILL_COUNT_ONLY_SQL})"
            specific_fields += f"""
                       argMax({ordinals}, _version) AS files_read_ordinals,
                       argMax({unmanaged}, _version) AS files_read_unmanaged,"""
            if skill_window and skill_window.loaded_identity_condition:
                outcome += f" AND ({skill_window.loaded_identity_condition})"
            if identity_cte:
                outcome += " AND (skill_id, skill_version_id, skill_digest) IN (SELECT identity.1, identity.2, identity.3 FROM skill_identity_set)"
        # B7 kill switch: judged on the winning revision's via, for every
        # branch above and for both outcomes.
        denied_via = self._skill_load_via_predicate("load_via")
        return f"""
            {identity_cte}SELECT {projection}, latest_deleted AS is_deleted, live_version AS _version
            FROM (
                {ctes}
                SELECT project_id, trace_id, id AS span_id,
                       argMax(start_time, _version) AS start_time,
                       argMax(attrs_string['fi.skill.version_id'], _version) AS skill_version_id,
                       argMax(attrs_string['fi.skill.name'], _version) AS skill_name,
                       argMax(attrs_string['fi.skill.requested_label'], _version) AS requested_label,
                       argMax(toUInt32(attrs_number['fi.skill.requested_version']), _version) AS requested_version,
                       argMax(attrs_string['fi.skill.load.via'], _version) AS load_via,
                       argMax(status, _version) AS status, argMax(service_name, _version) AS service_name,
                       argMax(if(attrs_string['gen_ai.agent.name'] != '', attrs_string['gen_ai.agent.name'],
                                 attrs_string['fi.context.name']), _version) AS agent_name,
                       argMax(attrs_string['fi.context.id'], _version) AS context_id,
                       argMax(attrs_string['fi.context.version_id'], _version) AS context_version_id,
                       {specific_fields}
                       argMax(name, _version) AS latest_name, argMax(is_deleted, _version) AS latest_deleted,
                       max(_version) AS live_version
                {replay} GROUP BY project_id, trace_id, id
            ) WHERE latest_deleted = 0 AND latest_name = 'skill.load' AND ({window}) AND {outcome}{admitted_version}{denied_via}
        """.strip()

    def skill_cohort_rows_sql(
        self,
        filters: list[dict],
        *,
        dimension: str,
        verified_identities: tuple | None = None,
    ) -> tuple[str, dict]:
        """Load-grain cohort coordinates; callers deduplicate trace membership.

        A split of a selected version must not introduce other versions merely
        because they occur in the same trace. Preserve the positive selectors
        of each loaded group here; the full trace predicate remains mandatory
        on the metric source (and enforces negative and cross-group filters).
        """
        dimensions = {
            "skill_version": "skill_version_id",
            "skill": "skill_id",
            "skill_agent": "arrayJoin(load_agents)",
            "skill_file": "concat(skill_version_id, ':', toString(arrayJoin(load_ordinals)))",
        }
        if dimension not in dimensions:
            raise _unsupported_filter_shape("Unknown skill cohort dimension")
        try:
            groups = validate_skill_filter_groups(filters)
        except ValueError as exc:
            raise _unsupported_filter_shape(str(exc)) from exc
        self._params = {}
        self._param_counter = 0
        alternatives, agent_sets = [], []
        agent = "toJSONString(tuple(toString(project_id), service_name, agent_name))"
        for members in groups.values():
            if any(
                item["column_id"] == "skill.load_result"
                and item["filter_config"]["filter_value"] == "failed"
                for item in members
            ):
                continue
            selectors, files = [], []
            for item in members:
                key = item["column_id"]
                if SKILL_FILTER_COLUMNS[key][0] is None or item["filter_config"][
                    "filter_op"
                ] in {"not_in", "not_equals"}:
                    continue
                predicate = self._skill_row_predicate(item, failed=False)
                if key == "skill.file":
                    files.append(f"countIf({predicate}) > 0")
                else:
                    selectors.append(predicate)
            match = " AND ".join(selectors) or "1 = 1"
            if dimension == "skill_agent" and (files or selectors):
                # Keep all matching agents without assigning later batches a
                # second time bucket. File predicates qualify the whole load.
                agents = f"groupUniqArrayIf({agent}, {match})"
                if files:
                    agents = "if(" + " AND ".join(files) + f", {agents}, [])"
                agent_sets.append(agents)
            if selectors:
                files.append(f"countIf({match}) > 0")
            if files:
                alternatives.append("(" + " AND ".join(files) + ")")
        having = " OR ".join(alternatives) or "1 = 1"
        row_predicate = "1 = 1"
        if groups and all(
            any(
                item["column_id"] == "skill.load_result"
                and item["filter_config"]["filter_value"] == "failed"
                for item in members
            )
            for members in groups.values()
        ):
            # A failed load has no resolved version. Do not borrow a successful
            # sibling's version just to populate a split of failed-only groups.
            row_predicate = "0 = 1"
        if verified_identities is None:
            raise _unsupported_filter_shape(
                "Skill cohorts require authoritative version digests"
            )
        if verified_identities:
            self._params["skill_verified_identities"] = verified_identities
            row_predicate = (
                f"({row_predicate}) AND "
                "(toString(project_id), skill_id, skill_version_id, skill_digest) "
                "IN %(skill_verified_identities)s"
            )
        else:
            row_predicate = "0 = 1"
        files_read = dimension == "skill_file" or any(
            item["column_id"] == "skill.file"
            for members in groups.values()
            for item in members
        )
        if files_read:
            row_predicate = f"NOT ({SKILL_COUNT_ONLY_SQL}) AND ({row_predicate})"
        # Decide membership and elect a timestamp before exploding a load into
        # file series. The 32-entry limit applies to each batch, not their union.
        coordinate = dimensions[dimension]
        projection = f"{coordinate} AS cohort_key"
        if dimension == "skill_file":
            projection = (
                "skill_version_id, groupUniqArrayArray("
                f"if({SKILL_VALID_BATCH_SQL}, files_read_ordinals, [])) AS load_ordinals"
            )
        elif dimension == "skill_agent":
            if len(agent_sets) > 1:
                agents = "arrayDistinct(arrayConcat(" + ", ".join(agent_sets) + "))"
            else:
                agents = agent_sets[0] if agent_sets else f"groupUniqArray({agent})"
            projection = f"{agents} AS load_agents"
            # Each qualified set already applies its group's selectors.
            having = "1 = 1"
        source = self.skill_live_rows_sql(files_read=files_read)
        logical = (
            f"SELECT project_id, trace_id, min(start_time) AS load_start, {projection} "
            f"FROM ({source}) WHERE {row_predicate} "
            f"GROUP BY project_id, trace_id, skill_id, skill_version_id, evidence HAVING {having}"
        )
        output = (
            f"{coordinate} AS cohort_key"
            if dimension in {"skill_agent", "skill_file"}
            else "cohort_key"
        )
        sql = (
            f"SELECT project_id, trace_id, load_start AS start_time, {output} "
            f"FROM ({logical})"
        )
        # Namespacing is required when this source and the full filter compiler
        # are used together in one query.
        params = {}
        for name, value in self._params.items():
            sql = sql.replace(f"%({name})s", f"%(cohort_{name})s")
            params[f"cohort_{name}"] = value
        return sql, params

    def _skill_row_predicate(self, item: dict, *, failed: bool) -> str:
        key = item["column_id"]
        config = item["filter_config"]
        op = config["filter_op"]
        value = config["filter_value"]
        column = SKILL_FILTER_COLUMNS[key][0]
        param = self._next_param("skill")
        if failed and key == "skill.id":
            values = value if isinstance(value, list) else [value]
            pairs = resolve_failed_skill_names(values, self.project_ids or [])
            if not pairs:
                return "0 = 1"
            self._params[param] = tuple(pairs)
            return f"(toString(project_id), skill_name) IN %({param})s"
        if key == "skill.file":
            values = value if isinstance(value, list) else [value]
            keys = resolve_skill_file_keys(values, self.project_ids or [])
            if not keys:
                return "0 = 1"
            # hasAny requires an Array literal; a list binds as one.
            self._params[param] = list(keys)
            return f"hasAny({SKILL_FILES_READ_KEYS_SQL}, %({param})s)"
        if op in {"in", "not_in"}:
            self._params[param] = tuple(value)
            return f"{column} IN %({param})s"
        self._params[param] = value
        if op == "contains":
            return f"positionUTF8({column}, %({param})s) > 0"
        sql_op = {"equals": "=", "not_equals": "=", "gte": ">=", "lte": "<="}[op]
        return f"{column} {sql_op} %({param})s"

    def _build_skill_conditions(self, filters: list[dict]) -> list[str]:
        try:
            groups = validate_skill_filter_groups(filters)
        except ValueError as exc:
            raise _unsupported_filter_shape(str(exc)) from exc
        if not groups:
            return []
        if not self.project_ids:
            raise _unsupported_filter_shape("SKILL filters require a project scope")
        from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
        from tracer.services.clickhouse.query_builders.session_list import (
            ResolvedSpanSource,
        )

        sampled = self.table == ResolvedSpanSource.SAMPLING.value
        window = None
        if any(
            item["column_id"] != "skill.in_scope"
            for members in groups.values()
            for item in members
        ):
            window = self.skill_window
            if window is None and any(
                BaseQueryBuilder.is_datetime_filter(f) for f in filters
            ):
                window = SkillEvidenceWindow.from_filters(filters)
            if window:
                self._params.update(window.params)
        conditions = []
        # Span-local scope must stay on the outer span, unlike trace membership.
        span_conditions = []
        first_load_members = None
        root_statuses = set()
        # Identity-only single-project trace classifiers omit project_id from
        # their final relation. The bound project is equally authoritative;
        # organization classifiers carry the per-row project explicitly.
        outer_project = "project_id" if self._org_scoped else "toUUID(%(project_id)s)"
        trace_identity = f"({outer_project}, trace_id)"
        for members in groups.values():
            failed = any(
                item["column_id"] == "skill.load_result"
                and item["filter_config"]["filter_value"] == "failed"
                for item in members
            )
            positives: list[str] = []
            negatives: list[str] = []
            evidence_filters: list[str] = []
            explicit_result = False
            for item in members:
                key = item["column_id"]
                config = item["filter_config"]
                if key == "skill.trace_cohort":
                    from tracer.services.clickhouse.runtime_cohorts import (
                        resolve_cohort,
                    )

                    try:
                        project, ids = resolve_cohort(
                            config["filter_value"], self.project_ids
                        )
                    except ValueError as exc:
                        raise _unsupported_filter_shape(str(exc)) from exc
                    if not ids:
                        conditions.append("0 = 1")
                    else:
                        param = self._next_param("runtime_cohort")
                        self._params[param] = tuple(
                            (project, trace_id) for trace_id in ids
                        )
                        conditions.append(
                            f"(toString({outer_project}), trace_id) IN %({param})s"
                        )
                elif key == "skill.root_status":
                    root_statuses.add(config["filter_value"])
                elif key == "skill.file":
                    predicate = self._skill_row_predicate(item, failed=False)
                    evidence_filters.append(f"countIf({predicate}) > 0")
                elif key == "skill.evidence":
                    evidence_filters.append(
                        self._skill_row_predicate(item, failed=False)
                    )
                elif key == "skill.load_result":
                    explicit_result = True
                elif key == "skill.in_scope":
                    if self.query_mode != self.QUERY_MODE_SPAN:
                        raise _unsupported_filter_shape(
                            "skill.in_scope is span-grain only"
                        )
                    param = self._next_param("skill_scope")
                    # hasAny requires an Array literal. Drivers encode tuples
                    # as SQL tuples, and a singleton tuple becomes a String.
                    self._params[param] = (
                        list(config["filter_value"])
                        if config["filter_op"] == "in"
                        else [config["filter_value"]]
                    )
                    # As with SPAN_ATTRIBUTE, the reader supplies the row (and
                    # owns revision election, tombstones and snapshot bounds).
                    span_conditions.append(
                        self._scope_span_attr_inner(
                            f"hasAny({SKILL_VERSION_IDS_SQL}, %({param})s)"
                        )
                    )
                else:
                    predicate = self._skill_row_predicate(item, failed=failed)
                    target = (
                        negatives
                        if config["filter_op"] in {"not_in", "not_equals"}
                        else positives
                    )
                    target.append(predicate)
            if not (positives or negatives or evidence_filters or explicit_result):
                continue
            files_read = any(item["column_id"] == "skill.file" for item in members)
            source = self.skill_live_rows_sql(
                failed=failed, skill_window=window, files_read=files_read
            )
            # Negative membership is absence of a matching row, never a row
            # with a different value. Other positive selectors still correlate.
            positive = " AND ".join(positives) or "1 = 1"
            group_keys = "project_id, trace_id, skill_version_id, evidence"
            if files_read:
                # A verified file hit cannot qualify a sibling with a different
                # reported identity. Test each file anywhere in the load, but
                # keep ordinary selectors together on one batch.
                group_keys += ", skill_id, skill_digest"
            evidence_group = (
                f" GROUP BY {group_keys} HAVING " + " AND ".join(evidence_filters)
                if evidence_filters
                else ""
            )
            prefix = f"SELECT project_id, trace_id FROM ({source}) WHERE "
            if files_read:
                prefix += f"NOT ({SKILL_COUNT_ONLY_SQL}){evidence_group} AND countIf("
                suffix = ") > 0"
            else:
                suffix = evidence_group
            if positives or explicit_result or evidence_filters:
                members_sql = prefix + positive + suffix
                membership = f"{trace_identity} IN ({members_sql})"
                conditions.append(membership)
                if first_load_members is None:
                    first_load_members = membership, members_sql
            for negative in negatives:
                conditions.append(
                    f"{trace_identity} NOT IN ({prefix}{positive} AND {negative}{suffix})"
                )
        if not root_statuses:
            return conditions + span_conditions
        if len(root_statuses) > 1:
            # The same canonical root cannot be both OK and ERROR.
            return ["0 = 1"]

        candidate = self._skill_candidate_filter()
        seed_source = ResolvedSpanSource.SAMPLING.value if sampled else "spans"
        if candidate:
            # A finite batch is already a cheap upper bound. Do not inline a
            # complete load election once per root date/key discovery subquery.
            keys_sql = (
                f"SELECT project_id, trace_id FROM {seed_source} WHERE {self._project_scope_predicate()} "
                f"AND {self._skill_window_bounds(window)}{candidate}"
            )
            span_conditions.extend(conditions)
        else:
            if first_load_members is not None:
                condition, keys_sql = first_load_members
                conditions.remove(condition)
            else:
                # Handle and negative cohorts need not have a load at all.
                keys_sql = (
                    f"SELECT project_id, trace_id FROM {seed_source} WHERE {self._project_scope_predicate()} "
                    f"AND {self._skill_window_bounds(window)}"
                )
                if span_conditions:
                    keys_sql += " AND " + " AND ".join(span_conditions)
            if conditions:
                # Qualify nested identities: dashboard adapters qualify the
                # outer (project_id, trace_id), which is not this seed row.
                other_groups = [
                    "(skill_seed.project_id, skill_seed.trace_id)"
                    + cond[len(trace_identity) :]
                    if cond.startswith(trace_identity + " ")
                    else cond
                    for cond in conditions
                ]
                keys_sql = (
                    f"SELECT project_id, trace_id FROM ({keys_sql}) AS skill_seed WHERE "
                    + " AND ".join(other_groups)
                )
        if sampled:
            ctes = ""
            replay = (
                f"FROM dependency_source WHERE {self._project_scope_predicate()} "
                f"AND (project_id, trace_id) IN ({keys_sql})"
            )
        else:
            ctes, replay = self._skill_replay_sql(keys_sql, span_keys=False)
        param = self._next_param("skill_root_status")
        self._params[param] = "ERROR"
        operator = "=" if "error" in root_statuses else "!="
        # The load window chooses traces, not roots. Elect the canonical root
        # from every live span in those traces (earliest timestamp, then ID).
        span_conditions.append(
            f"{trace_identity} IN (SELECT project_id, trace_id FROM ("
            "SELECT project_id, trace_id, "
            "countIf(root_state.1 = '') AS roots, "
            "argMinIf(tuple(root_state.2), tuple(root_state.4, id), "
            "root_state.1 = '') AS canonical_root FROM ("
            f"{ctes} SELECT project_id, trace_id, id, "
            "argMax(tuple(parent_span_id, status, is_deleted, start_time), _version) AS root_state "
            f"{replay} GROUP BY project_id, trace_id, id) WHERE root_state.3 = 0 "
            "GROUP BY project_id, trace_id) "
            f"WHERE roots > 0 AND canonical_root.1 {operator} %({param})s)"
        )
        return span_conditions

    def translate(
        self, filters: list[dict], *, strict: bool = False
    ) -> tuple[str, dict[str, Any]]:
        """Translate a filter list to ClickHouse WHERE clause fragments.

        Returns only the filter conditions **without** the ``WHERE`` keyword.
        Multiple conditions are joined with ``AND``.

        Datetime filters on ``created_at`` / ``start_time`` are skipped here
        because the base query builder handles date-range scoping separately.

        Args:
            filters: The list of filter dicts from the frontend.

        Returns:
            A ``(conditions_string, params_dict)`` tuple.  The conditions
            string is empty if no filters apply.
        """
        self._strict_mode = bool(strict)
        try:
            conditions: list[str] = []
            self._params = {}
            self._param_counter = 0
            for f in filters:
                if is_skill_filter(f) and any(
                    str(f.get(key) or "").startswith("metric_field:")
                    for key in ("column_id", "columnId", "property_id")
                ):
                    # Metric identities are validated only on the metric path.
                    raise _unsupported_filter_shape(
                        "SKILL filters cannot carry a metric field identity"
                    )
            conditions.extend(self._build_skill_conditions(filters))

            for f in filters:
                if is_skill_filter(f):
                    continue
                f = canonicalize_native_trace_tag_filter(f)
                col_id = f.get("column_id") or f.get("columnId")
                config = f.get("filter_config") or f.get("filterConfig") or {}
                col_type = (
                    config.get("col_type") or config.get("colType") or self.NORMAL
                )

                if (
                    col_type in {"METRIC_FIELD", "metric"}
                    or str(col_id or "").startswith("metric_field:")
                    or str(f.get("property_id") or "").startswith("metric_field:")
                ):
                    conditions.append(self._build_metric_field_condition(f))
                    continue

                if not col_id or not config:
                    if strict:
                        raise FilterTranslationError(
                            f"Unsupported filter clause: missing column_id or filter_config "
                            f"(column_id={col_id!r})",
                            column_id=str(col_id) if col_id else None,
                        )
                    continue

                filter_type = config.get("filter_type") or config.get("filterType")
                filter_op = config.get("filter_op") or config.get("filterOp")
                filter_value = config.get("filter_value", config.get("filterValue"))
                attribute_value_types = config.get(
                    "attribute_value_types", config.get("attributeValueTypes")
                )

                # Skip date filters (handled by BaseQueryBuilder.parse_time_range)
                if (
                    col_type
                    not in {self.SPAN_ATTRIBUTE, self.EVAL_METRIC, self.ANNOTATION}
                    and col_id in ("created_at", "start_time")
                    and filter_type
                    in (
                        "datetime",
                        "date",
                    )
                ):
                    continue

                # Annotation controls retain legacy/native routing, but never
                # override an explicit raw attribute or eval-value source.
                if col_id == "my_annotations" and col_type not in {
                    self.SPAN_ATTRIBUTE,
                    self.EVAL_METRIC,
                }:
                    cond = self._build_my_annotations_condition(
                        filter_value, config, filter_op
                    )
                    if cond:
                        conditions.append(cond)
                    elif strict:
                        raise FilterTranslationError(
                            f"Unsupported filter clause for column {col_id!r} "
                            f"(filter_op={filter_op!r})",
                            column_id=str(col_id),
                            col_type=str(col_type),
                            filter_type=str(filter_type) if filter_type else None,
                            filter_op=str(filter_op) if filter_op else None,
                        )
                    continue

                if col_id == "annotator" and col_type not in {
                    self.SPAN_ATTRIBUTE,
                    self.EVAL_METRIC,
                }:
                    cond = self._build_annotator_condition(filter_value, filter_op)
                    if cond:
                        conditions.append(cond)
                    elif strict:
                        raise FilterTranslationError(
                            f"Unsupported filter clause for column {col_id!r} "
                            f"(filter_op={filter_op!r})",
                            column_id=str(col_id),
                            col_type=str(col_type),
                            filter_type=str(filter_type) if filter_type else None,
                            filter_op=str(filter_op) if filter_op else None,
                        )
                    continue

                # Handle has_eval filter — subquery against tracer_eval_logger
                if col_id == "has_eval" and col_type not in {
                    self.SPAN_ATTRIBUTE,
                    self.EVAL_METRIC,
                    self.ANNOTATION,
                }:
                    cond = self._build_has_eval_condition(filter_value, filter_op)
                    if cond:
                        conditions.append(cond)
                    elif strict:
                        raise FilterTranslationError(
                            f"Unsupported filter clause for column {col_id!r} "
                            f"(filter_op={filter_op!r})",
                            column_id=str(col_id),
                            col_type=str(col_type),
                            filter_type=str(filter_type) if filter_type else None,
                            filter_op=str(filter_op) if filter_op else None,
                        )
                    continue

                # Handle has_annotation filter — subquery against model_hub_score
                if col_id == "has_annotation" and col_type not in {
                    self.SPAN_ATTRIBUTE,
                    self.EVAL_METRIC,
                }:
                    cond = self._build_has_annotation_condition(filter_value, filter_op)
                    if cond:
                        conditions.append(cond)
                    elif strict:
                        raise FilterTranslationError(
                            f"Unsupported filter clause for column {col_id!r} "
                            f"(filter_op={filter_op!r})",
                            column_id=str(col_id),
                            col_type=str(col_type),
                            filter_type=str(filter_type) if filter_type else None,
                            filter_op=str(filter_op) if filter_op else None,
                        )
                    continue

                condition = self._build_condition(
                    col_id,
                    col_type,
                    filter_type,
                    filter_op,
                    filter_value,
                    attribute_value_types=attribute_value_types,
                )
                if condition:
                    conditions.append(condition)
                elif strict:
                    raise FilterTranslationError(
                        f"Unsupported filter clause for column {col_id!r} "
                        f"(col_type={col_type!r}, filter_type={filter_type!r}, "
                        f"filter_op={filter_op!r})",
                        column_id=str(col_id),
                        col_type=str(col_type),
                        filter_type=str(filter_type) if filter_type else None,
                        filter_op=str(filter_op) if filter_op else None,
                    )

            where = " AND ".join(conditions) if conditions else ""
            return where, self._params
        finally:
            self._strict_mode = False

    # A bare column or alias.column, never an expression.
    _METRIC_OUTER_COLUMN = re.compile(
        r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?\Z"
    )

    def _build_metric_field_condition(self, item: dict) -> str:
        from tracer.services.derived_metrics.predicates import (
            MetricFilterError,
            build_metric_membership,
        )

        identity = item.get("column_id")
        scope = self.metric_read_scopes.get(identity)
        if (
            scope is None
            or self.metric_candidates is None
            or not self.metric_filter_context
        ):
            raise MetricFilterError(
                "Metric filters require a pinned native pre-page list planner.",
                "metric_filter_planner_unavailable",
            )
        column = self.metric_outer_column
        if not isinstance(column, str) or not self._METRIC_OUTER_COLUMN.fullmatch(
            column
        ):
            raise MetricFilterError(
                "Metric filters require the planner's canonical id column.",
                "metric_filter_planner_unavailable",
            )
        # Every metric filter in one request reads one committed manifest.
        # Pins are per definition, so a refresh published between two captures
        # would otherwise mix heads in a single list. This guards one builder;
        # a planner with several builders must share one scopes mapping.
        manifests = {
            str(other.pin.manifest_id) for other in self.metric_read_scopes.values()
        }
        if len(manifests) != 1:
            raise MetricFilterError(
                "Metric filters in one request must read one committed manifest.",
                "metric_filter_pin_mismatch",
            )
        # Session/user textual IDs may collide across projects. Organization
        # planners must compile per-project branches, not reuse a bare ID set.
        if self.project_ids != [scope.metadata.project_id]:
            raise MetricFilterError(
                "Metric filters require a single-project classifier branch.",
                "metric_filter_planner_unavailable",
            )

        def bind(value):
            parameter = self._next_param("metric")
            self._params[parameter] = value
            return f"%({parameter})s"

        subquery = build_metric_membership(
            item,
            scope=scope,
            candidates=self.metric_candidates,
            context=self.metric_filter_context,
            bind=bind,
        )
        return f"toString({column}) IN ({subquery})"

    def translate_sort(
        self,
        sort_params: list[dict],
        field_map: dict[str, str] | None = None,
    ) -> str:
        """Translate sort parameters to an ``ORDER BY`` clause.

        Args:
            sort_params: List of sort specification dicts with
                ``column_id`` and ``direction`` keys.
            field_map: Optional mapping from frontend column names to
                ClickHouse column names.

        Returns:
            An ``ORDER BY ...`` string, or an empty string if no sort
            params are provided.
        """
        if not sort_params:
            return ""

        order_parts: list[str] = []
        for s in sort_params:
            col = s.get("column_id") or s.get("columnId")
            if not col:
                continue
            direction = s.get("direction", "desc").upper()
            if direction not in ("ASC", "DESC"):
                direction = "DESC"
            # Map column names if field_map provided
            if field_map and col in field_map:
                col = field_map[col]
            else:
                # Validate column name to prevent SQL injection via ORDER BY
                try:
                    col = _sanitize_key(col)
                except ValueError:
                    continue  # skip invalid column names
            order_parts.append(f"{col} {direction}")

        return "ORDER BY " + ", ".join(order_parts) if order_parts else ""

    # ------------------------------------------------------------------
    # Internal condition builders
    # ------------------------------------------------------------------

    def _build_condition(
        self,
        col_id: str,
        col_type: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
        *,
        attribute_value_types: list[str | None] | None = None,
    ) -> str | None:
        """Dispatch to the appropriate condition builder based on column type."""
        col_type = self._normalize_col_type_for_dispatch(col_id, col_type)

        # TODO: run migrations to normalize filter_op to canonical form , then remove this handling .
        if col_type != self.SPAN_ATTRIBUTE:
            filter_op = normalize_filter_op(filter_op)

        if col_type == self.SPAN_ATTRIBUTE:
            if attribute_value_types is not None:
                return self._build_mixed_span_attr_condition(
                    col_id,
                    filter_type,
                    filter_op,
                    filter_value,
                    attribute_value_types,
                )
            return self._build_span_attr_condition(
                col_id, filter_type, filter_op, filter_value
            )
        elif col_type == self.SYSTEM_METRIC:
            return self._build_system_metric_condition(
                col_id, filter_type, filter_op, filter_value
            )
        elif col_type == self.EVAL_METRIC:
            return self._build_eval_condition(col_id, filter_op, filter_value)
        elif col_type == self.ANNOTATION:
            return self._build_annotation_condition(
                col_id, filter_type, filter_op, filter_value
            )
        elif col_type == self.NORMAL:
            # Sanitize col_id: only path interpolating a raw identifier into SQL (injection guard).
            return self._build_column_condition(
                _sanitize_key(col_id), filter_type, filter_op, filter_value
            )
        else:
            raise ValueError(f"Unsupported col_type: {col_type!r}")

    def _normalize_col_type_for_dispatch(self, col_id: str, col_type: str) -> str:
        """Promote a default ``NORMAL`` col_id to its real handler so it doesn't fall through or raise."""
        if col_type in {self.SPAN_ATTRIBUTE, self.EVAL_METRIC, self.ANNOTATION}:
            # The public property identity includes its source family. Native
            # names and OTel aliases may also name non-native fields. Only
            # structural/legacy requests may be promoted to native metrics.
            return col_type

        # TRACE_END_USER resolves via the SYSTEM_METRIC end-user path.
        if col_type == self.TRACE_END_USER:
            return self.SYSTEM_METRIC

        if col_id == "tags" and col_type == self.NORMAL:
            return self.SYSTEM_METRIC

        if col_id in self._ENDUSER_STRING_COLUMNS:
            return self.SYSTEM_METRIC

        # Canonical normalized voice aliases are promoted only when callers
        # omitted a column type. An explicit SPAN_ATTRIBUTE request must keep
        # reading the raw provider/customer attribute with the same key.
        if (
            col_id in self.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS
            and col_type == self.NORMAL
        ):
            return self.SYSTEM_METRIC

        if (
            col_id in self.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS
            and col_type == self.NORMAL
        ):
            return self.SYSTEM_METRIC

        if col_id in self.PROMPT_SYSTEM_METRIC_EXPRS and col_type == self.NORMAL:
            return self.SYSTEM_METRIC

        # Preserve native and legacy aliases, after honoring explicit raw keys.
        if col_id in self.SYSTEM_METRIC_MAP and col_type != self.SYSTEM_METRIC:
            return self.SYSTEM_METRIC

        # Voice list metrics derive from span attrs/exprs; treat as system metrics even when col_type is omitted.
        if (
            col_id in self.VOICE_SYSTEM_METRIC_EXPRS
            or col_id in self.VOICE_SYSTEM_METRIC_STR_MAP
            or col_id in self.VOICE_SYSTEM_METRIC_STR_EXPRS
        ) and col_type == self.NORMAL:
            return self.SYSTEM_METRIC

        return col_type

    # End-user dimension source for the user/user_id filter subquery. v1 reads
    # the legacy peerdb CDC `tracer_enduser` (id + _peerdb_is_deleted/deleted);
    # ClickHouseFilterBuilderV2 overrides these for the v2 `end_users` RMT.
    _ENDUSER_DIM_TABLE = "tracer_enduser"
    _ENDUSER_DIM_ID_COL = "id"
    _ENDUSER_DIM_NOT_DELETED = "_peerdb_is_deleted = 0 AND deleted = 0"

    _TRACE_TAGS_TABLE = "tracer_trace"
    _TRACE_TAGS_VERSION = "_peerdb_version"
    _TRACE_TAGS_DELETED = "(_peerdb_is_deleted OR deleted)"

    def _tags_contains_predicate(
        self,
        tags_sql: str,
        values: tuple[tuple[str, object], ...],
        param_prefix: str,
    ) -> str:
        """Build the JSON array membership predicate for tag strings/objects."""
        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            _json_array_membership_predicate,
        )

        predicate, values_params = _json_array_membership_predicate(
            array_expression=f"JSONExtractArrayRaw({tags_sql})",
            values=values,
            operation="contains",
            index=0,
        )
        string_param = "latest_filter_json_0_string"
        if string_param in values_params and _saved_tags_enabled():
            # With FI_SAVED_TAGS_ENABLED on, a saved tag is a string or a
            # ``{"name", "color"}`` object: a string value also matches an
            # object item by its name, never by its colour.
            predicate = (
                f"({predicate}) OR arrayExists(latest_json_item_0 -> "
                "toString(JSONType(latest_json_item_0)) = 'Object' "
                "AND JSONExtractString(latest_json_item_0, 'name') "
                f"IN %({string_param})s, JSONExtractArrayRaw({tags_sql}))"
            )
        for name, value in values_params.items():
            # Share the builder's counter, avoiding collisions with both
            # other tag leaves and graph structured-attribute parameters.
            param = self._next_param(param_prefix)
            self._params[param] = value
            predicate = predicate.replace(f"%({name})s", f"%({param})s")
        return predicate

    def _span_own_tags_condition(self, values: tuple[tuple[str, object], ...]) -> str:
        """Match tags stored directly on the span row."""
        exists = "toString(JSONType(tags)) = 'Array'"
        predicate = self._tags_contains_predicate("tags", values, "span_tags")
        return f"(({exists}) AND ({predicate}))"

    def _build_span_own_tags_condition(
        self, filter_type: str | None, filter_op: str | None, filter_value: Any
    ) -> str:
        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            _normalize_json_array_values,
        )

        if filter_type != "array" or filter_op != "contains":
            raise ValueError("span tags supports only an array contains filter")
        _, values = _normalize_json_array_values(
            {"filter_op": filter_op, "filter_value": filter_value}
        )
        return self._span_own_tags_condition(values)

    def _build_native_trace_tags_subquery(
        self, filter_type: str | None, filter_op: str | None, filter_value: Any
    ) -> tuple[str, str, bool]:
        """Return ``(outer_identity, subquery, negate_membership)`` for native
        trace tags over the latest trace row."""

        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            _normalize_json_array_values,
        )

        if filter_type != "array":
            raise ValueError("native trace tags requires an array filter")
        operation, values = _normalize_json_array_values(
            {"filter_op": filter_op, "filter_value": filter_value}
        )
        tags = "latest_native_trace_tags.1"
        exists = f"toString(JSONType({tags})) = 'Array'"
        negate_membership = operation in {"is_null", "not_contains"}
        if operation in {"is_null", "is_not_null"}:
            # Native array controls treat [] as empty (FilterEngine._filter_array),
            # unlike raw structured-key presence, for which [] is present.
            predicate = f"({exists}) AND notEmpty(JSONExtractArrayRaw({tags}))"
        else:
            predicate = self._tags_contains_predicate(tags, values, "native_trace_tags")
            predicate = (
                f"NOT ({exists}) OR ({predicate})"
                if negate_membership
                else f"({exists}) AND ({predicate})"
            )

        # Identity-only single-project classifiers intentionally project no
        # project_id column. Their bound inner project scope is sufficient;
        # org-scoped callers must correlate the composite identity explicitly.
        outer_identity = (
            "(project_id, toString(trace_id))"
            if self._org_scoped
            else "toString(trace_id)"
        )
        inner_identity = (
            "project_id, toString(id)" if self._org_scoped else "toString(id)"
        )
        subquery = f"""(
                SELECT {inner_identity}
                FROM (
                    {self._native_trace_tags_latest_sql()}
                )
                WHERE latest_native_trace_tags.2 = 0 AND ({predicate})
            )"""
        return outer_identity, subquery, negate_membership

    def _build_native_trace_tags_condition(
        self, filter_type: str | None, filter_op: str | None, filter_value: Any
    ) -> str:
        """Native trace tags belong to the latest trace row, not span attrs.

        Keep the enclosing root window authoritative. Date-filtering trace
        versions here could resurrect an older tag value or a tombstoned row.
        Bounded list callers supply candidate IDs; graphs retain their existing
        statement budgets. This is an exact residual, never a sampled seed.
        """

        outer_identity, subquery, negate_membership = (
            self._build_native_trace_tags_subquery(filter_type, filter_op, filter_value)
        )
        # Missing/deleted trace dimension rows render tags=[] in trace lists.
        # Invert the latest-live positive membership set so those rows retain
        # native empty-array semantics, without reviving any stale tag value.
        membership_op = "NOT IN" if negate_membership else "IN"
        return f"""
            {outer_identity} {membership_op} {subquery}
        """

    def _native_trace_tags_latest_sql(
        self, tags_alias: str = "latest_native_trace_tags"
    ) -> str:
        """Rows of ``project_id, id, <tags_alias>`` where the last column is
        the ``(tags, is_deleted)`` tuple the filter matches on."""

        return f"""SELECT project_id, id,
                        argMax(tuple(tags, {self._TRACE_TAGS_DELETED}),
                               {self._TRACE_TAGS_VERSION}) AS {tags_alias}
                    FROM {self._TRACE_TAGS_TABLE}
                    WHERE {self._project_scope_predicate()}
                      {self._candidate_trace_filter("id")}
                    GROUP BY project_id, id"""

    def _enduser_dimension_id_subquery(self, inner: str) -> str:
        """Return physical end-user IDs matching one dimension predicate.

        The dimension stays keyed by the old ID while spans can straddle the
        old-ID/new-ID cutover, so the matched IDs are expanded through
        ``end_user_id_remap`` to every ID their group's spans may carry, the
        same way the list and analytics readers resolve a user. CH25
        overrides this hook to read its own ``end_users`` dimension.
        """

        return self._expand_end_user_ids_through_remap(
            f"SELECT DISTINCT {self._ENDUSER_DIM_ID_COL} AS end_user_id "
            f"FROM {self._ENDUSER_DIM_TABLE} FINAL "
            f"WHERE {inner} AND {self._ENDUSER_DIM_NOT_DELETED}"
        )

    @staticmethod
    def _expand_end_user_ids_through_remap(matching_ids: str) -> str:
        """Expand matched end-user IDs to every old/new ID of their remap group.

        ``matching_ids`` selects one ``end_user_id`` column. Only the remap
        groups touched by those IDs are read, never a tenant-global window over
        the remap table. The direct arm keeps users that have no remap row.
        """

        return f"""
            WITH
            matching_end_user_ids AS (
                {matching_ids}
            ),
            matching_end_user_group_ids AS (
                SELECT DISTINCT remap_match.new_id
                FROM end_user_id_remap AS remap_match FINAL
                WHERE remap_match.old_id IN (
                    SELECT end_user_id FROM matching_end_user_ids
                )
                   OR remap_match.new_id IN (
                    SELECT end_user_id FROM matching_end_user_ids
                )
            ),
            expanded_matching_end_user_ids AS (
                SELECT arrayJoin(arrayDistinct(arrayConcat(
                    groupArray(remap.old_id),
                    [remap.new_id]
                ))) AS expanded_end_user_id
                FROM end_user_id_remap AS remap FINAL
                WHERE remap.new_id IN (
                    SELECT new_id FROM matching_end_user_group_ids
                )
                GROUP BY remap.new_id
            )
            SELECT end_user_id AS expanded_end_user_id
            FROM matching_end_user_ids
            UNION DISTINCT
            SELECT expanded_end_user_id
            FROM expanded_matching_end_user_ids
        """

    def _build_enduser_string_subquery(
        self,
        enduser_column: str,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """Resolve an end-user string field (user_id / user_id_type) on the
        curated ``end_users`` RMT, then map to end_user_id on spans."""

        if (
            filter_op in NO_VALUE_OPS
            and enduser_column in self._ENDUSER_OPTIONAL_COLUMNS
        ):
            present = self._enduser_column_present(enduser_column)
            dimension_ids = self._enduser_dimension_id_subquery(
                f"{self._project_scope_predicate()} AND {present}"
            )
            outer_op = "NOT IN" if filter_op == "is_null" else "IN"
            return (
                f"trace_id {outer_op} ("
                f"SELECT trace_id FROM {self.table} "
                f"WHERE end_user_id IN ("
                f"{dimension_ids}"
                f") AND _peerdb_is_deleted = 0{self._span_membership_date_filter()}"
                f"{self._strict_span_project_filter()}"
                f"{self._candidate_trace_filter()})"
            )

        if filter_op in NO_VALUE_OPS:
            comparison_op = "=" if filter_op == "is_null" else "!="
            candidate_filter = self._candidate_trace_filter()
            project_filter = self._strict_span_project_filter()
            return (
                f"trace_id IN ("
                f"SELECT trace_id FROM {self.table} "
                f"WHERE end_user_id {comparison_op} toUUID('00000000-0000-0000-0000-000000000000') "
                f"AND _peerdb_is_deleted = 0{self._span_membership_date_filter()}"
                f"{project_filter}"
                f"{candidate_filter})"
            )

        if filter_value is None or filter_value == "":
            return None
        values = filter_value if isinstance(filter_value, list) else [filter_value]
        values = [str(v) for v in values if v not in (None, "")]
        if not values:
            return None

        NEGATE_TO_POSITIVE = {
            "not_equals": "equals",
            "!=": "equals",
            "not_in": "in",
            "not_contains": "contains",
        }
        negate = filter_op in NEGATE_TO_POSITIVE
        inner_op = NEGATE_TO_POSITIVE.get(filter_op, filter_op)
        outer_op = "NOT IN" if negate else "IN"

        inner_value = values if inner_op == "in" else values[0]
        inner = self._build_column_condition(
            enduser_column, "text", inner_op, inner_value
        )
        if not inner:
            return None
        candidate_filter = self._candidate_trace_filter()
        project_filter = self._strict_span_project_filter()
        dimension_ids = self._enduser_dimension_id_subquery(inner)

        # Resolve the curated dimension identity before probing physical spans.
        return (
            f"trace_id {outer_op} ("
            f"SELECT trace_id FROM {self.table} "
            f"WHERE end_user_id IN ("
            f"{dimension_ids}"
            f") AND _peerdb_is_deleted = 0{self._span_membership_date_filter()}"
            f"{project_filter}"
            f"{candidate_filter})"
        )

    @staticmethod
    def _is_json_literal_safe_needle(value: str) -> bool:
        """Whether *value* appears verbatim inside a JSON-encoded string scalar.

        Printable ASCII excluding characters that JSON or HTML-escaping JSON
        encoders rewrite (quotes, backslashes, ``/`` (JSON allows ``\\/``),
        ``<``, ``>``, ``&``) always appears verbatim in raw ``input``/``output``
        whenever the unwrapped string matches, so a raw substring prefilter can
        short-circuit ``JSONType``/``JSONExtractString`` without changing
        results.
        """
        return all(
            0x20 <= ord(ch) <= 0x7E and ch not in {'"', "\\", "/", "<", ">", "&"}
            for ch in value
        )

    @staticmethod
    def _content_value_expr(col_id: str) -> str:
        """``input``/``output`` with a JSON-encoded string scalar unwrapped."""
        return (
            f"if(startsWith({col_id}, '\"') AND endsWith({col_id}, '\"') "
            f"AND JSONType({col_id}) = 'String', "
            f"JSONExtractString({col_id}), {col_id})"
        )

    def _build_input_output_search_condition(
        self,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str:
        """The Observe toolbar search: one leaf that matches a span whose
        input OR output contains the text.

        The text is a literal needle (``%`` and ``_`` are not wildcards) of at
        most 1,024 UTF-8 bytes, compared case-insensitively against the same
        JSON-string-unwrapped value the ``input``/``output`` filters read.
        """
        try:
            needle = validate_input_output_search(
                str(filter_type or "").lower(),
                normalize_filter_op(str(filter_op or "")),
                filter_value,
            )
        except ValueError as exc:
            raise _unsupported_filter_shape(str(exc)) from exc
        param = self._next_param("io_search")
        self._params[param] = needle
        sides: list[str] = []
        for column in ("input", "output"):
            side = build_literal_text_predicate(
                self._content_value_expr(column),
                param,
                "contains",
                case_insensitive=True,
            )
            sides.append(side)
        return "(" + " OR ".join(sides) + ")"

    def _build_system_metric_condition(
        self,
        col_id: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """SYSTEM_METRIC dispatch: voice metrics, denormalised columns, and
        the ``trace_id IN (...)`` wrap for trace-list mode.
        """

        if col_id in self._ENDUSER_STRING_COLUMNS:
            return self._build_enduser_string_subquery(
                self._ENDUSER_STRING_COLUMNS[col_id], filter_op, filter_value
            )

        if col_id == "tags":
            return self._build_native_trace_tags_condition(
                filter_type, filter_op, filter_value
            )

        if col_id in self.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS:
            expr = self.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS[col_id]
            inner = self._build_expr_condition(
                expr,
                filter_op,
                filter_value,
                case_insensitive=filter_type == FilterType.TEXT.value,
            )
        elif col_id in self.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS:
            expr = self.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS[col_id]
            inner = self._build_expr_condition(expr, filter_op, filter_value)
        elif col_id in self.VOICE_SYSTEM_METRIC_EXPRS:
            expr = self.VOICE_SYSTEM_METRIC_EXPRS[col_id]
            inner = self._build_expr_condition(
                expr,
                filter_op,
                filter_value,
                case_insensitive=filter_type == FilterType.TEXT.value,
            )
        elif col_id in self.VOICE_SYSTEM_METRIC_STR_MAP:
            # String voice metrics stored in span_attr_str
            attr_key = self.VOICE_SYSTEM_METRIC_STR_MAP[col_id]
            return self._build_span_attr_condition(
                attr_key, "text", filter_op, filter_value
            )
        elif col_id in self.VOICE_SYSTEM_METRIC_STR_EXPRS:
            expr = self.VOICE_SYSTEM_METRIC_STR_EXPRS[col_id]
            inner = self._build_expr_condition(
                expr,
                filter_op,
                filter_value,
                case_insensitive=True,
            )
        elif col_id == INPUT_OUTPUT_SEARCH_COLUMN:
            inner = self._build_input_output_search_condition(
                filter_type, filter_op, filter_value
            )
        elif col_id in ("input", "output"):
            # Trace/span input and output columns may store either a plain
            # string (lighthouse-birch) or a JSON-encoded string
            # ("lighthouse-birch"). Normalize JSON string scalars to match
            # the list projection, and count an empty JSON string ("") as
            # empty.
            io_expr = self._content_value_expr(col_id)
            if filter_op == "is_null":
                inner = f"({col_id} IS NULL OR {col_id} = '' OR {col_id} = '\"\"')"
            elif filter_op == "is_not_null":
                inner = (
                    f"({col_id} IS NOT NULL AND {col_id} != '' AND {col_id} != '\"\"')"
                )
            else:
                inner = self._build_expr_condition(
                    io_expr,
                    filter_op,
                    filter_value,
                    case_insensitive=False,
                )
                if (
                    inner
                    and filter_op
                    in ("contains", "icontains", "starts_with", "ends_with", "equals")
                    and isinstance(filter_value, str)
                    and filter_value
                    and self._is_json_literal_safe_needle(filter_value)
                ):
                    prefilter_param = self._next_param("io_pre")
                    self._params[prefilter_param] = filter_value
                    inner = (
                        f"(positionCaseInsensitive({col_id}, %({prefilter_param})s) > 0 "
                        f"AND {inner})"
                    )
        elif col_id in self.PROMPT_SYSTEM_METRIC_EXPRS:
            expr = self.PROMPT_SYSTEM_METRIC_EXPRS[col_id]
            if filter_op in NO_VALUE_OPS:
                if self.query_mode == self.QUERY_MODE_SPAN:
                    return (
                        f"({expr}) IS NULL"
                        if filter_op == "is_null"
                        else f"({expr}) IS NOT NULL"
                    )
                return self._scope_span_attr_inner(
                    f"({expr}) IS NOT NULL",
                    negate_trace_membership=(filter_op == "is_null"),
                    latest_physical_state=True,
                )
            scalar_value = (
                str(filter_value)
                if filter_op in ("equals", "not_equals")
                and filter_value is not None
                and not isinstance(filter_value, (list, tuple))
                else filter_value
            )
            value_predicate = self._build_expr_condition(
                expr,
                filter_op,
                scalar_value,
                case_insensitive=True,
            )
            if not value_predicate:
                return None
            # Guard with isNotNull so ClickHouse nullable NOT IN skips absent attrs.
            inner = f"isNotNull({expr}) AND ({value_predicate})"
        elif col_id in self.SYSTEM_METRIC_MAP:
            if col_id == "status":
                normalized_status_op = normalize_filter_op(filter_op)
                if (
                    normalized_status_op in ("in", "not_in")
                    and isinstance(filter_value, (list, tuple))
                    and not filter_value
                ):
                    return "1 = 1" if normalized_status_op == "not_in" else "0 = 1"
            ch_col = (
                self.DISPLAY_TRACE_NAME_EXPR
                if col_id == "trace_name" and self.use_display_trace_name
                else self.SYSTEM_METRIC_MAP[col_id]
            )
            inner = self._build_column_condition(
                ch_col, filter_type, filter_op, filter_value
            )
        elif col_id == "span_tags":
            inner = self._build_span_own_tags_condition(
                filter_type, filter_op, filter_value
            )
        else:
            # Unknown system metric — treat as span attribute
            return self._build_span_attr_condition(
                col_id, filter_type, filter_op, filter_value
            )
        if not inner:
            return None

        if self.query_mode == self.QUERY_MODE_SPAN:
            return inner
        # Trace-list mode: wrap in trace_id subquery so filters on
        # child-span columns (model, etc.) match the parent trace. For
        # numeric metrics that the trace list renders from the root span
        # (tokens / cost / latency), restrict the subquery to root spans
        # so the filter result matches the displayed value — see
        # ROOT_ONLY_SYSTEM_METRICS for context (TH-4044). Check both the
        # original col_id and the mapped ClickHouse column so OTel
        # attribute aliases (e.g. ``gen_ai.usage.total_tokens``) are caught.
        mapped_col = self.SYSTEM_METRIC_MAP.get(col_id)
        is_root_only = (
            col_id in self.ROOT_ONLY_SYSTEM_METRICS
            or (col_id == "trace_name" and self.use_display_trace_name)
            or (
                col_id != "span_name"
                and mapped_col is not None
                and mapped_col in self.ROOT_ONLY_SYSTEM_METRICS
            )
        )
        is_effective_trace_status = col_id == "status"
        if is_effective_trace_status and inner in ("0 = 1", "1 = 1"):
            return inner
        if is_root_only and self.root_row_metrics and not is_effective_trace_status:
            return inner

        # TODO: make sure parent_span_id is not empty string in the data and remove the `OR parent_span_id = ''` check
        root_clause = (
            "AND (parent_span_id IS NULL OR parent_span_id = '') "
            if is_root_only
            else ""
        )
        # Mirror the org-scoped vs single-project param binding used
        # elsewhere (see `_scoped_spans_subquery`): the outer query exposes
        # either `%(project_id)s` or `%(project_ids)s`, never both.
        project_pred = (
            "project_id IN %(project_ids)s"
            if self._org_scoped
            else "project_id = %(project_id)s"
        )
        candidate_filter = self._candidate_trace_filter()
        # Multi-project queries can contain the same trace_id in more than one
        # project; correlate membership on (project_id, trace_id) so each
        # project's spans only match traces in that same project.
        identity = "project_id, trace_id" if self._org_scoped else "trace_id"
        lhs = f"({identity})" if self._org_scoped else identity
        if is_effective_trace_status:
            if self.root_row_metrics:
                root_condition = inner
            elif self.span_version_scope:
                root_condition = self._version_scoped_latest_span_subquery(
                    project_pred,
                    candidate_filter,
                    inner,
                    is_root_only=True,
                )
            else:
                root_condition = (
                    f"{lhs} IN ("
                    f"SELECT {identity} FROM {self.table} "
                    f"WHERE {project_pred} AND _peerdb_is_deleted = 0"
                    f"{self._span_membership_date_filter()}"
                    f" {candidate_filter} "
                    f"{root_clause}"
                    f"AND {inner})"
                )
            matches_error = trace_status_filter_matches_error(filter_op, filter_value)
            live_error_date_filter = self._live_error_date_filter()
            if self.span_version_scope:
                error_condition = self._version_scoped_latest_span_subquery(
                    project_pred,
                    candidate_filter,
                    TRACE_ERROR_STATUS_PREDICATE,
                    is_root_only=False,
                    negate=not matches_error,
                    candidate_id_status_sql=TRACE_ERROR_STATUS_IN_SQL,
                    date_filter=live_error_date_filter,
                )
            else:
                membership_op = "IN" if matches_error else "NOT IN"
                error_condition = (
                    f"{lhs} {membership_op} ("
                    f"SELECT DISTINCT {identity} FROM ("
                    "SELECT project_id, trace_id, id, start_time, "
                    "argMax(_peerdb_is_deleted, _peerdb_version) "
                    "AS latest_is_deleted, "
                    f"argMax(ifNull(toUInt8({TRACE_ERROR_STATUS_PREDICATE}), 0), "
                    "_peerdb_version) AS latest_error_match "
                    f"FROM {self.table} "
                    f"WHERE {project_pred}"
                    f"{live_error_date_filter}"
                    f"{candidate_filter} "
                    "AND id IN ("
                    f"SELECT id FROM {self.table} "
                    f"WHERE {project_pred} AND _peerdb_is_deleted = 0"
                    f"{live_error_date_filter}"
                    f"{candidate_filter} "
                    f"AND {TRACE_ERROR_STATUS_IN_SQL} "
                    "GROUP BY id) "
                    "GROUP BY project_id, trace_id, id, start_time"
                    ") WHERE latest_is_deleted = 0 AND latest_error_match = 1)"
                )
            combinator = "OR" if matches_error else "AND"
            return f"({root_condition} {combinator} {error_condition})"
        if self.span_version_scope:
            return self._version_scoped_latest_span_subquery(
                project_pred,
                candidate_filter,
                inner,
                is_root_only=is_root_only,
            )
        return (
            f"{lhs} IN ("
            f"SELECT {identity} FROM {self.table} "
            f"WHERE {project_pred} AND _peerdb_is_deleted = 0"
            f"{self._span_membership_date_filter()}"
            f" {candidate_filter} "
            f"{root_clause}"
            f"AND {inner})"
        )

    def _version_scoped_latest_span_subquery(
        self,
        project_pred: str,
        candidate_filter: str,
        inner: str,
        *,
        is_root_only: bool = False,
        negate: bool = False,
        candidate_id_status_sql: str = "",
        date_filter: str | None = None,
    ) -> str:
        """Match traces via each span's latest version in the project version."""
        root_pred = (
            " AND (parent_span_id IS NULL OR parent_span_id = '')"
            if is_root_only
            else ""
        )
        identity = "project_id, trace_id" if self._org_scoped else "trace_id"
        lhs = f"({identity})" if self._org_scoped else identity
        membership_op = "NOT IN" if negate else "IN"
        scoped_date_filter = (
            self._span_membership_date_filter() if date_filter is None else date_filter
        )
        candidate_id_pred = ""
        if candidate_id_status_sql:
            candidate_id_pred = (
                " AND id IN ("
                f"SELECT id FROM {self.table} "
                f"WHERE {project_pred} AND _peerdb_is_deleted = 0"
                f"{scoped_date_filter}"
                f"{candidate_filter} "
                f"AND {candidate_id_status_sql} "
                "GROUP BY id)"
            )
        # Replay every complete span identity before filtering tombstones,
        # project_version_id, or the predicate; otherwise a superseded or
        # deleted span version would resurrect a trace match. Wrapping
        # project_version_id in tuple() prevents ClickHouse argMax from
        # skipping NULL on a newer version, and ifNull(..., 0) keeps the
        # match flag non-nullable UInt8.
        return (
            f"{lhs} {membership_op} ("
            f"SELECT {identity} FROM ("
            f"SELECT project_id, trace_id, id, start_time, "
            f"argMax(_peerdb_is_deleted, _peerdb_version) AS latest_is_deleted, "
            f"argMax(tuple(project_version_id), _peerdb_version).1 "
            f"AS latest_project_version_id, "
            f"argMax(ifNull(toUInt8(({inner}){root_pred}), 0), _peerdb_version) "
            f"AS latest_match "
            f"FROM {self.table} "
            f"WHERE {project_pred}"
            f"{scoped_date_filter}"
            f"{candidate_filter}{candidate_id_pred} "
            f"GROUP BY project_id, trace_id, id, start_time"
            f") WHERE latest_is_deleted = 0 "
            f"AND latest_project_version_id = %(project_version_id)s "
            f"AND latest_match = 1)"
        )

    def _span_attr_key_sql(self, attribute_key: str) -> str:
        """Render attribute data without relaxing SQL identifier validation."""
        # Lazy import avoids the latest-predicate compiler's import of this
        # builder. Share its exact UTF-8/length contract.
        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            _validate_attribute_key,
        )

        attribute_key = _validate_attribute_key(attribute_key)
        # Even ASCII keys can equal a column name rewritten at the V2 schema
        # boundary. Keep every key out of SQL text, including that rewrite.
        param = self._next_param("attr_key")
        self._params[param] = attribute_key
        return f"%({param})s"

    def _build_span_attr_condition(
        self,
        attribute_key: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """Build a SPAN_ATTRIBUTE predicate; raises ValueError on contract violations.

        Negation ops use ``exists AND value NOT …`` so MV-gap rows are excluded.
        """
        attribute_key = self._span_attr_key_sql(attribute_key)

        normalized_filter_type, map_column, value_coercer = (
            self._resolve_span_attr_type(filter_type)
        )
        self._require_op_allowed_for_type(normalized_filter_type, filter_op)

        normalized_value = self._normalize_span_attr_value(
            filter_op, value_coercer, filter_value
        )
        exists_predicate = f"mapContains({map_column}, {attribute_key})"
        if filter_op in NO_VALUE_OPS:
            return self._scope_span_attr_inner(
                exists_predicate,
                negate_trace_membership=(filter_op == "is_null"),
                latest_physical_state=True,
            )
        inner_predicate = self._span_attr_inner(
            map_column,
            attribute_key,
            exists_predicate,
            filter_op,
            normalized_value,
            case_insensitive=(normalized_filter_type == FilterType.TEXT.value),
        )
        if not inner_predicate:
            return None

        return self._scope_span_attr_inner(inner_predicate)

    def _scope_span_attr_inner(
        self,
        inner_predicate: str,
        *,
        negate_trace_membership: bool = False,
        latest_physical_state: bool = False,
    ) -> str:
        """Apply a row predicate directly or classify the containing trace."""

        if self.query_mode == self.QUERY_MODE_SPAN:
            return (
                f"NOT {inner_predicate}" if negate_trace_membership else inner_predicate
            )
        candidate_filter = self._candidate_trace_filter()
        membership_op = "NOT IN" if negate_trace_membership else "IN"
        if latest_physical_state:
            # Null/presence is a trace-grain classification, but attributes are
            # stored on mutable physical span rows. Replay every complete span
            # identity before deciding whether any live span contains the key;
            # filtering tombstones or key-absent versions before argMax would
            # resurrect an older match. The v2 compiler rewrites the legacy
            # version/tombstone names below to _version/is_deleted.
            return (
                f"trace_id {membership_op} ("
                f"SELECT trace_id FROM ("
                f"SELECT project_id, trace_id, id, start_time, "
                f"argMax(_peerdb_is_deleted, _peerdb_version) "
                f"AS latest_is_deleted, "
                f"argMax(toUInt8({inner_predicate}), _peerdb_version) "
                f"AS latest_attribute_match "
                f"FROM {self.table} "
                f"WHERE {self._project_scope_predicate()}"
                f"{self._span_membership_date_filter()}"
                f"{candidate_filter} "
                f"GROUP BY project_id, trace_id, id, start_time"
                f") WHERE latest_is_deleted = 0 "
                f"AND latest_attribute_match = 1)"
            )
        return (
            f"trace_id {membership_op} ("
            f"SELECT trace_id FROM {self.table} "
            f"WHERE {self._project_scope_predicate()} "
            f"AND is_deleted = 0"
            f"{self._span_membership_date_filter()} "
            f"{candidate_filter} "
            f"AND {inner_predicate})"
        )

    def _build_mixed_span_attr_condition(
        self,
        attribute_key: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
        attribute_value_types: list[str | None],
    ) -> str:
        """Compile a typed picker selection without guessing its Map family.

        Attribute keys may migrate between string/number/boolean Maps.  The
        picker returns the exact storage family for every selected option;
        grouping those values produces one bounded any-span classifier while
        preserving the ordinary homogeneous filter contract.
        """

        attribute_key = self._span_attr_key_sql(attribute_key)
        if filter_op not in LIST_OPS:
            raise ValueError(
                "attribute_value_types is only supported for in/not_in filters"
            )
        if (
            not isinstance(filter_value, list)
            or not filter_value
            or not isinstance(attribute_value_types, list)
            or len(attribute_value_types) != len(filter_value)
        ):
            raise ValueError(
                "attribute_value_types must align one-for-one with filter_value"
            )

        normalized_fallback = (filter_type or "").strip().lower()
        fallback_storage_type = {
            FilterType.TEXT.value: "string",
            FilterType.NUMBER.value: "number",
            FilterType.BOOLEAN.value: "boolean",
        }.get(normalized_fallback)
        if fallback_storage_type is None:
            raise ValueError(
                "mixed typed span attributes require text, number, or boolean"
            )

        grouped_values: dict[str, list[Any]] = {}
        for value, storage_type in zip(
            filter_value, attribute_value_types, strict=True
        ):
            effective_type = storage_type or fallback_storage_type
            if effective_type not in {"string", "number", "boolean"}:
                raise ValueError(
                    f"unsupported attribute value storage type: {effective_type!r}"
                )
            grouped_values.setdefault(effective_type, []).append(value)

        positive_predicates: list[str] = []
        exists_predicates: list[str] = []
        for storage_type, values in grouped_values.items():
            effective_filter_type = (
                FilterType.TEXT.value if storage_type == "string" else storage_type
            )
            _, map_column, value_coercer = self._resolve_span_attr_type(
                effective_filter_type
            )
            # Mixed picker membership is an additive contract carried by the
            # outer text in/not_in row. Numeric/boolean homogeneous filters
            # retain their existing scalar-only operator vocabulary.
            normalized_values = self._normalize_span_attr_value(
                "in", value_coercer, values
            )
            exists_predicate = f"mapContains({map_column}, {attribute_key})"
            exists_predicates.append(exists_predicate)
            predicate = self._span_attr_inner(
                map_column,
                attribute_key,
                exists_predicate,
                "in",
                normalized_values,
                case_insensitive=(effective_filter_type == FilterType.TEXT.value),
            )
            if predicate:
                positive_predicates.append(f"({predicate})")

        positive = " OR ".join(positive_predicates)
        if not positive:
            raise ValueError("mixed typed span attribute filter has no values")
        if filter_op == "in":
            inner_predicate = f"({positive})"
        else:
            # Negation excludes a span if *any* selected typed representation
            # matches. Requiring at least one selected-family key preserves the
            # existing missing-value semantics without the dual-map OR bug.
            exists = " OR ".join(exists_predicates)
            inner_predicate = f"(({exists}) AND NOT ({positive}))"
        return self._scope_span_attr_inner(inner_predicate)

    @staticmethod
    def _resolve_span_attr_type(
        filter_type: str | None,
    ) -> tuple[str, str, Callable[[Any], Any]]:
        """Resolve filter_type to (normalized_type, map_col, coerce_fn)."""
        normalized_filter_type = (filter_type or "").strip().lower()
        if normalized_filter_type not in _SPAN_ATTR_TYPE_META:
            raise ValueError(
                f"Unsupported span_attr filter_type: {filter_type!r}. "
                f"Expected one of {sorted(_SPAN_ATTR_TYPE_META)}."
            )
        map_column, value_coercer = _SPAN_ATTR_TYPE_META[normalized_filter_type]
        return normalized_filter_type, map_column, value_coercer

    @staticmethod
    def _require_op_allowed_for_type(
        normalized_filter_type: str, filter_op: str | None
    ) -> None:
        """Reject filter_ops not allowed for the resolved filter_type."""
        allowed_ops = SPAN_ATTR_ALLOWED_OPS[normalized_filter_type]
        if filter_op not in allowed_ops:
            raise ValueError(
                f"filter_op {filter_op!r} not allowed for filter_type "
                f"{normalized_filter_type!r}. Allowed: {sorted(allowed_ops)}."
            )

    @staticmethod
    def _normalize_span_attr_value(
        filter_op: str,
        value_coercer: Callable[[Any], Any],
        filter_value: Any,
    ) -> Any:
        """Validate value shape per op and coerce each scalar."""
        if filter_op in NO_VALUE_OPS:
            return None

        if filter_op in RANGE_OPS:
            if not isinstance(filter_value, list) or len(filter_value) != 2:
                raise ValueError(
                    f"{filter_op!r} requires a 2-element list, got {filter_value!r}"
                )
            return [value_coercer(filter_value[0]), value_coercer(filter_value[1])]

        if filter_op in LIST_OPS:
            if not isinstance(filter_value, list) or not filter_value:
                raise ValueError(
                    f"{filter_op!r} requires a non-empty list, got {filter_value!r}"
                )
            return [value_coercer(v) for v in filter_value]

        if filter_value is None:
            raise ValueError(f"{filter_op!r} requires a value, got None")
        return value_coercer(filter_value)

    def _span_attr_inner(
        self,
        map_column: str,
        attribute_key: str,
        exists_predicate: str,
        filter_op: str,
        normalized_value: Any,
        case_insensitive: bool = False,
    ) -> str | None:
        """Emit the row-level predicate; negation ops require key present.

        ``case_insensitive`` is set for text-typed span attributes. Equality
        and membership use Unicode-aware case folding; substring operations
        treat the supplied value as a literal UTF-8 needle.
        ``attribute_key`` is the literal/placeholder from _span_attr_key_sql,
        not raw user text (also passed through the v2 override).
        """
        column_access = f"{map_column}[{attribute_key}]"
        eq_lhs = (
            f"lowerUTF8(toString({column_access}))"
            if case_insensitive
            else column_access
        )

        def fold_case(value: Any) -> Any:
            """Lowercase string values when the column is case-insensitive."""
            if not case_insensitive:
                return value
            return value.lower() if isinstance(value, str) else value

        if filter_op == "is_null":
            return f"NOT {exists_predicate}"
        if filter_op == "is_not_null":
            return exists_predicate

        if filter_op == "equals":
            param = self._next_param("attr")
            self._params[param] = fold_case(normalized_value)
            return f"{exists_predicate} AND {eq_lhs} = %({param})s"
        if filter_op == "not_equals":
            param = self._next_param("attr")
            self._params[param] = fold_case(normalized_value)
            return f"{exists_predicate} AND {eq_lhs} != %({param})s"

        if filter_op == "in":
            param = self._next_param("attr")
            self._params[param] = tuple(fold_case(v) for v in normalized_value)
            return f"{exists_predicate} AND {eq_lhs} IN %({param})s"
        if filter_op == "not_in":
            param = self._next_param("attr")
            self._params[param] = tuple(fold_case(v) for v in normalized_value)
            return f"{exists_predicate} AND {eq_lhs} NOT IN %({param})s"

        if filter_op in _LITERAL_TEXT_MATCH_OPS:
            param = self._next_param("attr")
            self._params[param] = str(normalized_value)
            predicate = build_literal_text_predicate(
                column_access,
                param,
                filter_op,
                case_insensitive=case_insensitive,
            )
            return f"{exists_predicate} AND {predicate}"

        if filter_op == "between":
            param_lo = self._next_param("lo")
            param_hi = self._next_param("hi")
            self._params[param_lo] = normalized_value[0]
            self._params[param_hi] = normalized_value[1]
            return (
                f"{exists_predicate} AND {column_access} "
                f"BETWEEN %({param_lo})s AND %({param_hi})s"
            )
        if filter_op == "not_between":
            param_lo = self._next_param("lo")
            param_hi = self._next_param("hi")
            self._params[param_lo] = normalized_value[0]
            self._params[param_hi] = normalized_value[1]
            return (
                f"{exists_predicate} AND {column_access} "
                f"NOT BETWEEN %({param_lo})s AND %({param_hi})s"
            )

        # Comparison ops (number-only by contract).
        comparison_sql_op = {
            "greater_than": ">",
            "greater_than_or_equal": ">=",
            "less_than": "<",
            "less_than_or_equal": "<=",
        }.get(filter_op)
        if comparison_sql_op is not None:
            param = self._next_param("attr")
            self._params[param] = normalized_value
            return (
                f"{exists_predicate} AND {column_access} "
                f"{comparison_sql_op} %({param})s"
            )

        raise ValueError(f"Unhandled filter_op {filter_op!r}")

    _CASE_INSENSITIVE_COLUMNS = {
        "status",
        "observation_type",
        "name",
        "trace_name",
        DISPLAY_TRACE_NAME_EXPR,
        "model",
        "provider",
    }

    _NULLABLE_UUID_COLUMNS = frozenset(
        {
            "end_user_id",
            "session_id",
            "trace_session_id",
        }
    )
    _UUID_COLUMNS = _NULLABLE_UUID_COLUMNS | frozenset({"project_id"})
    # Ops that compare a nullable UUID column against a string value. For
    # these the column is wrapped in toString(...) so literal substring,
    # equality, and membership work — ClickHouse rejects direct UUID-vs-String
    # comparisons. Ops absent here (is_null/is_not_null, ranges) operate on
    # the bare column.
    #
    # ``end_user_id`` with ``equals``/``in`` is the one carve-out: those two
    # ops are compiled against the bare column and ``toUUID`` literals by
    # ``_end_user_uuid_equality`` so ``idx_end_user_id`` stays eligible. See
    # that method for why the remaining ops keep the cast.
    _UUID_TEXT_FILTER_OPS = frozenset(
        {
            "equals",
            "not_equals",
            "contains",
            "not_contains",
            "starts_with",
            "ends_with",
            "in",
            "not_in",
        }
    )

    @staticmethod
    def _canonical_uuid_literal(value: Any) -> str | None:
        """Return ``value`` as canonical UUID text, or ``None`` if it is not one.

        Only the canonical 8-4-4-4-12 spelling is accepted, in either case. A
        literal spelled any other way that ``uuid.UUID`` would still parse
        (braces, a ``urn:uuid:`` prefix, 32 bare hex digits) does not equal
        ``toString(<uuid>)`` today either, so it keeps folding to no rows
        instead of silently matching more rows than before. Case is the one
        deliberate difference: ClickHouse renders a UUID in lower case, so an
        upper-case literal matches nothing under the cast and matches its own
        row under ``toUUID``.
        """

        if isinstance(value, uuid.UUID):
            return str(value)
        if not isinstance(value, str):
            return None
        text = value.lower()
        try:
            canonical = str(uuid.UUID(text))
        except (AttributeError, TypeError, ValueError):
            return None
        return canonical if canonical == text else None

    @classmethod
    def _canonical_uuid_negation_value(cls, filter_value: Any) -> Any:
        """Lower-case the valid UUID literals a negation compares as text.

        ``not_equals``/``not_in`` keep ``toString(end_user_id)``, which renders
        a UUID in lower case, so an upper-case literal compared against it is
        unequal to the row ``_end_user_uuid_equality`` now matches. Binding the
        canonical spelling keeps the positive and negative forms complementary.
        A value that is not a canonical UUID is returned untouched, so its
        existing behaviour under a negation is unchanged.
        """

        if isinstance(filter_value, list):
            return [cls._canonical_uuid_negation_value(item) for item in filter_value]
        canonical = cls._canonical_uuid_literal(filter_value)
        return filter_value if canonical is None else canonical

    def _end_user_uuid_equality(
        self,
        filter_op: str,
        filter_value: Any,
        first_param: str,
    ) -> str:
        """Compile ``end_user_id`` equality/membership so the bloom index prunes.

        ``toString(end_user_id) IN (...)`` hides the column behind a function,
        so ClickHouse can use neither the ``idx_end_user_id`` bloom filter nor
        the primary key: the statement reads every span of the project on every
        window. Comparing the bare column against ``toUUID`` literals keeps
        both eligible and is otherwise the same predicate.

        A literal that is not a UUID can never equal a UUID, so under these two
        positive ops it contributes no rows: ``equals`` folds to ``0 = 1`` and
        an invalid member of an ``in`` set is dropped (all of them invalid
        folds the whole condition to ``0 = 1``).

        ``not_equals``/``not_in`` keep the cast and their NULL handling exactly
        as they were: a bloom filter cannot serve ``NOT IN`` so unwrapping buys
        them no pruning, and the non-UUID fold would have to invert. They do
        canonicalise a *valid* UUID literal the same way this method does, via
        ``_canonical_uuid_negation_value``. Otherwise the two forms would stop
        being complementary — an upper-case literal is bound lower case here
        and, against a lower-case ``toString``, was unequal to the very row
        this method matches, so one row satisfied both ``equals`` and
        ``not_equals`` on the same value. An *invalid* literal is left as
        written for the negations, where it goes on matching every non-NULL
        row as it does today.
        """

        if not isinstance(filter_value, list):
            values = [filter_value]
        elif filter_op == "in":
            values = list(filter_value)
        else:
            # ``equals`` is scalar; tolerate a one-element list from callers
            # that reuse an ``in`` payload.
            values = list(filter_value)[:1]

        placeholders: list[str] = []
        for value in values:
            canonical = self._canonical_uuid_literal(value)
            if canonical is None:
                continue
            param = first_param if not placeholders else self._next_param("col")
            self._params[param] = canonical
            placeholders.append(f"toUUID(%({param})s)")

        if not placeholders:
            # Empty set, or no literal that could ever equal a UUID.
            return "0 = 1"
        return f"end_user_id IN ({', '.join(placeholders)})"

    def _build_column_condition(
        self,
        column: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """Build a condition for a direct column reference."""
        param = self._next_param("col")
        case_insensitive = column in self._CASE_INSENSITIVE_COLUMNS
        if column == "end_user_id" and filter_op in ("equals", "in"):
            return self._end_user_uuid_equality(filter_op, filter_value, param)
        if column == "end_user_id" and filter_op in ("not_equals", "not_in"):
            # Same literal, same spelling as the positive ops above; the cast
            # and the NULL handling below are deliberately left alone.
            filter_value = self._canonical_uuid_negation_value(filter_value)
        comparison_column = (
            f"toString({column})"
            if column in self._NULLABLE_UUID_COLUMNS
            and filter_op in self._UUID_TEXT_FILTER_OPS
            else column
        )

        if filter_op == "is_null":
            if column in self._UUID_COLUMNS:
                return f"{column} IS NULL"
            if column == self.DISPLAY_TRACE_NAME_EXPR:
                return f"({column} = '')"
            # Empty-string fallback is text-only; comparing a numeric/datetime
            # column to '' raises a ClickHouse cast error.
            if filter_type == FilterType.TEXT.value:
                return f"({column} IS NULL OR {column} = '')"
            return f"{column} IS NULL"
        elif filter_op == "is_not_null":
            if column in self._UUID_COLUMNS:
                return f"{column} IS NOT NULL"
            if column == self.DISPLAY_TRACE_NAME_EXPR:
                return f"({column} != '')"
            if filter_type == FilterType.TEXT.value:
                return f"({column} IS NOT NULL AND {column} != '')"
            return f"{column} IS NOT NULL"
        elif filter_op in _LITERAL_TEXT_MATCH_OPS:
            self._params[param] = str(filter_value)
            return build_literal_text_predicate(
                comparison_column,
                param,
                filter_op,
                case_insensitive=case_insensitive,
            )
        elif filter_op == "between" and isinstance(filter_value, list):
            p_lo = self._next_param("lo")
            p_hi = self._next_param("hi")
            self._params[p_lo] = filter_value[0]
            self._params[p_hi] = filter_value[1]
            return f"{column} BETWEEN %({p_lo})s AND %({p_hi})s"
        elif filter_op == "not_between" and isinstance(filter_value, list):
            p_lo = self._next_param("lo")
            p_hi = self._next_param("hi")
            self._params[p_lo] = filter_value[0]
            self._params[p_hi] = filter_value[1]
            return f"{column} NOT BETWEEN %({p_lo})s AND %({p_hi})s"
        elif filter_op == "in":
            values = (
                list(filter_value) if isinstance(filter_value, list) else [filter_value]
            )
            # ClickHouse rejects IN (). Keep empty-set semantics explicit:
            # value IN [] matches nothing.
            if not values:
                return "0 = 1"
            if case_insensitive:
                values = [str(v).lower() for v in values]
                self._params[param] = tuple(values)
                return f"lowerUTF8(toString({column})) IN %({param})s"
            self._params[param] = tuple(values)
            return f"{comparison_column} IN %({param})s"
        elif filter_op == "not_in":
            values = (
                list(filter_value) if isinstance(filter_value, list) else [filter_value]
            )
            # value NOT IN [] should not restrict results.
            if not values:
                return "1 = 1"
            if case_insensitive:
                values = [str(v).lower() for v in values]
                self._params[param] = tuple(values)
                return f"lowerUTF8(toString({column})) NOT IN %({param})s"
            self._params[param] = tuple(values)
            return f"{comparison_column} NOT IN %({param})s"
        else:
            op = self._sql_op(filter_op)
            if op is None:
                return "0 = 1"
            if case_insensitive and op in ("=", "!=") and isinstance(filter_value, str):
                self._params[param] = filter_value.lower()
                return f"lowerUTF8(toString({column})) {op} %({param})s"
            self._params[param] = filter_value
            return f"{comparison_column} {op} %({param})s"

    def _build_expr_condition(
        self,
        expr: str,
        filter_op: str | None,
        filter_value: Any,
        *,
        case_insensitive: bool = False,
    ) -> str | None:
        """Build a condition using a SQL expression (e.g. JSONExtract).

        Unlike ``_build_column_condition`` which references a column name
        directly, this wraps an arbitrary SQL expression in parentheses and
        applies the requested comparison operator.
        """
        param = self._next_param("expr")

        if filter_op == "is_null":
            return f"({expr}) IS NULL"
        if filter_op == "is_not_null":
            return f"({expr}) IS NOT NULL"
        if filter_op in _LITERAL_TEXT_MATCH_OPS:
            self._params[param] = str(filter_value)
            return build_literal_text_predicate(
                f"({expr})",
                param,
                filter_op,
                case_insensitive=case_insensitive,
            )
        if filter_op == "in":
            values = (
                list(filter_value) if isinstance(filter_value, list) else [filter_value]
            )
            if not values:
                return "0 = 1"
            if case_insensitive:
                values = [str(value).lower() for value in values]
                self._params[param] = tuple(values)
                return f"lowerUTF8(toString(({expr}))) IN %({param})s"
            self._params[param] = tuple(values)
            return f"({expr}) IN %({param})s"
        if filter_op == "not_in":
            values = (
                list(filter_value) if isinstance(filter_value, list) else [filter_value]
            )
            if not values:
                return "1 = 1"
            if case_insensitive:
                values = [str(value).lower() for value in values]
                self._params[param] = tuple(values)
                return f"lowerUTF8(toString(({expr}))) NOT IN %({param})s"
            self._params[param] = tuple(values)
            return f"({expr}) NOT IN %({param})s"

        if filter_op == "between" and isinstance(filter_value, list):
            p_lo = self._next_param("lo")
            p_hi = self._next_param("hi")
            self._params[p_lo] = filter_value[0]
            self._params[p_hi] = filter_value[1]
            return f"({expr}) BETWEEN %({p_lo})s AND %({p_hi})s"
        elif filter_op == "not_between" and isinstance(filter_value, list):
            p_lo = self._next_param("lo")
            p_hi = self._next_param("hi")
            self._params[p_lo] = filter_value[0]
            self._params[p_hi] = filter_value[1]
            return f"({expr}) NOT BETWEEN %({p_lo})s AND %({p_hi})s"
        else:
            op = self._sql_op(filter_op)
            if op is None:
                return "0 = 1"
            if case_insensitive and op in {"=", "!="} and isinstance(filter_value, str):
                self._params[param] = filter_value.lower()
                return f"lowerUTF8(toString(({expr}))) {op} %({param})s"
            self._params[param] = filter_value
            return f"({expr}) {op} %({param})s"

    def _build_eval_condition(
        self,
        eval_id: str,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """Build a condition that filters traces by eval metric value.

        ``eval_id`` is the eval_template_id sent by the frontend. Resolves to
        the matching ``CustomEvalConfig`` id(s) for the current project and
        dispatches on the template's output type (SCORE / PASS_FAIL / CHOICE)
        to compare the correct column in ``tracer_eval_logger``.
        """
        project_ids = getattr(self, "project_ids", None)

        # Resolve either custom_eval_config_id (what Observe metrics usually
        # emit) or eval_template_id (older saved filters) to config ids.
        if self.eval_filter_metadata is None:
            metadata = resolve_eval_filter_metadata(eval_id, project_ids)
        else:
            # Missing from an explicitly supplied authoritative snapshot is a
            # known no-match, never permission to issue an unbounded fallback
            # metadata read from inside a classifier batch.
            metadata = self.eval_filter_metadata.get(
                str(eval_id), EvalFilterMetadata((), "SCORE")
            )
        config_ids = metadata.config_ids
        output_type = metadata.output_type

        if not config_ids:
            # No matching config — build a condition that matches nothing so
            # the filter is applied (rather than silently dropped).
            return "trace_id IN (SELECT toUUID('00000000-0000-0000-0000-000000000000'))"

        param_cfg = self._next_param("eval_cfg")
        self._params[param_cfg] = tuple(config_ids)

        _fv = filter_value
        values = (
            list(_fv)
            if isinstance(_fv, (list, tuple))
            else ([] if _fv in (None, "") else [_fv])
        )
        values = [v for v in values if v not in (None, "")]
        single_value = values[0] if values else _fv

        # Exclude errored eval rows from all value-match filters — an errored
        # eval has no meaningful Passed/Failed/score/choice value, so it
        # should never match a specific value. Traces/spans without an eval
        # row at all are naturally excluded by the outer IN subquery.
        error_clause = "AND error = 0"

        # Span-list mode: match the span whose ``id`` has the eval value.
        # Trace-list mode: match any trace that has at least one span with
        # the eval value (existing behaviour).
        if self.query_mode == self.QUERY_MODE_SPAN:
            outer_col = "tuple(trace_id, id)"
            inner_col = "observation_span_id"
            inner_select = (
                "tuple(toString(latest_eval.trace_id), "
                "toString(latest_eval.observation_span_id))"
            )
            identity_clause = (
                "AND NOT isNull(eval_scan.trace_id) "
                "AND eval_scan.trace_id != "
                "toUUID('00000000-0000-0000-0000-000000000000') "
                "AND notEmpty(toString(eval_scan.observation_span_id)) "
            )
        else:
            outer_col = "trace_id"
            inner_col = "trace_id"
            inner_select = "toString(latest_eval.trace_id)"
            identity_clause = (
                "AND NOT isNull(eval_scan.trace_id) "
                "AND eval_scan.trace_id != "
                "toUUID('00000000-0000-0000-0000-000000000000') "
            )

        # Resolve the eval table + its not-deleted predicate via
        # ``eval_logger_source()`` so the FILTER reads the same table the
        # displayed eval cells (build_eval_query) read — previously this was
        # hardcoded to ``tracer_eval_logger`` with a v2-shaped ``is_deleted``
        # predicate, so on a ``CH25_EVAL_LOGGER_TABLE=tracer_eval_logger_v2``
        # stack filters and display disagreed.
        eval_table, _ = self._eval_logger_source()
        eval_version_col, eval_live_columns = self._eval_latest_state_columns(
            eval_table
        )
        _, eval_not_deleted = self._eval_logger_source(
            "latest_eval", include_cdc_tombstone_guard=True
        )
        _, physical_eval_not_deleted = self._eval_logger_source(
            "physical_eval", include_cdc_tombstone_guard=True
        )
        eval_live_projection = ", ".join(
            f"eval_scan.{column.strip()}" for column in eval_live_columns.split(",")
        )
        status_projection = (
            "'completed' AS status"
            if eval_table.endswith("_v2")
            else "eval_scan.status AS status"
        )
        completed_predicate = (
            "physical_eval.error = 0 "
            "AND ifNull(physical_eval.output_str, '') != 'ERROR' "
            "AND ifNull(physical_eval.status, '') NOT IN "
            "('pending', 'running', 'skipped', 'errored')"
        )

        # PERF + correctness: do not use table-level FINAL (it can merge the
        # whole eval table before candidate pruning). First restrict the scan
        # to the active <=200 candidates/config/date range, then collapse each
        # eval id to its newest physical version. Live/error/value predicates
        # intentionally run outside that collapse: applying them inside would
        # resurrect an older live/successful/matching version after a newer
        # tombstone, error, or changed value.
        eval_date_clause = (
            "AND eval_scan.created_at >= %(start_date)s - INTERVAL 7 DAY "
            if self.score_date_scope
            else ""
        )

        def eval_value_subquery(
            match_condition: str,
            *,
            negate_outer: bool = False,
        ) -> str:
            outer_operator = "NOT IN" if negate_outer else "IN"
            candidate_filter = (
                self._candidate_span_entity_filter(
                    "eval_scan.trace_id", f"eval_scan.{inner_col}"
                )
                if self.query_mode == self.QUERY_MODE_SPAN
                else self._candidate_filter(f"eval_scan.{inner_col}")
            )
            status_columns = f"{status_projection}, " if self.eval_count_mode else ""
            bool_column = "eval_scan.output_bool"
            if self.eval_count_mode and output_type == "PASS_FAIL":
                # Count tiles also read legacy float-only verdicts. Use the
                # same fallback for value and presence filters, but do not
                # reinterpret numeric evals or change default history readers.
                bool_column = (
                    "ifNull(eval_scan.output_bool, "
                    "if(isFinite(eval_scan.output_float), "
                    "toUInt8(eval_scan.output_float >= 0.5), NULL)) AS output_bool"
                )
            collapsed = (
                "SELECT eval_scan.id, eval_scan.trace_id, "
                "eval_scan.observation_span_id, eval_scan.custom_eval_config_id, "
                f"eval_scan.created_at, {bool_column}, "
                "eval_scan.output_float, eval_scan.output_str, "
                "eval_scan.output_str_list, eval_scan.error, "
                f"{status_columns}{eval_live_projection} "
                f"FROM {eval_table} AS eval_scan "
                f"WHERE eval_scan.custom_eval_config_id IN %({param_cfg})s "
                f"{eval_date_clause}"
                f"{identity_clause}"
                f"{candidate_filter} "
                f"ORDER BY eval_scan.{eval_version_col} DESC "
                "LIMIT 1 BY eval_scan.id"
            )
            selected_guard = ""
            if self.eval_count_mode:
                # First resolve physical versions/tombstones, then rank live
                # completed attempts. Apply value/nullability only afterwards:
                # an older matching value must not displace a newer result.
                collapsed = (
                    "SELECT physical_eval.*, row_number() OVER ("
                    "PARTITION BY physical_eval.trace_id, "
                    "physical_eval.custom_eval_config_id, "
                    "physical_eval.observation_span_id "
                    "ORDER BY physical_eval.created_at DESC, "
                    "toString(physical_eval.id) DESC"
                    ") AS completed_rank FROM ("
                    f"{collapsed}) AS physical_eval "
                    f"WHERE {physical_eval_not_deleted} "
                    f"AND ({completed_predicate})"
                )
                selected_guard = "AND latest_eval.completed_rank = 1 "
            return (
                f"{outer_col} {outer_operator} ("
                f"SELECT {inner_select} FROM ({collapsed}) AS latest_eval "
                f"WHERE {eval_not_deleted} "
                f"{selected_guard}{error_clause} "
                f"AND {match_condition})"
            )

        negative_ops = {"not_equals", "not_in", "not_contains"}

        if filter_op in ("is_null", "is_not_null"):
            if output_type == "PASS_FAIL":
                exists_condition = "output_bool IS NOT NULL"
            elif output_type in ("CHOICE", "CHOICES"):
                choice_array = self._eval_choice_array_expr()
                exists_condition = (
                    f"(notEmpty({choice_array}) "
                    "OR (output_str IS NOT NULL AND output_str != ''))"
                )
            else:
                exists_condition = "output_float IS NOT NULL"
            return eval_value_subquery(
                exists_condition,
                negate_outer=(filter_op == "is_null"),
            )

        if output_type == "PASS_FAIL":
            # UI sends "Passed"/"Failed" — map to output_bool.
            bool_values = []
            for value in values:
                token = str(value).strip().lower()
                if token in ("passed", "pass", "true", "1"):
                    bool_values.append(1)
                elif token in ("failed", "fail", "false", "0"):
                    bool_values.append(0)
            bool_values = list(dict.fromkeys(bool_values))
            if not bool_values:
                return "0 = 1"
            param_bool = self._next_param("eval_bool")
            self._params[param_bool] = tuple(bool_values)
            cmp = (
                f"output_bool NOT IN %({param_bool})s"
                if filter_op in negative_ops
                else f"output_bool IN %({param_bool})s"
            )
            return eval_value_subquery(cmp)

        if output_type in ("CHOICE", "CHOICES"):
            # output_str_list is a JSON string column containing a serialized
            # list; output_str holds the canonical single-value fallback.
            # Parse output_str_list before membership checks so choice filters
            # are exact and the CH query stays valid.
            if not values:
                return "1 = 1" if filter_op in negative_ops else "0 = 1"
            choice_array = self._eval_choice_array_expr()
            choice_exists = (
                f"(notEmpty({choice_array}) "
                "OR (output_str IS NOT NULL AND output_str != ''))"
            )
            choice_conditions = []
            for value in values:
                param = self._next_param("eval_choice")
                self._params[param] = str(value)
                if filter_op in _LITERAL_TEXT_MATCH_OPS:
                    # Share annotation/span literal semantics. Negate the
                    # union below, not each individual choice in the array.
                    positive_op = (
                        "contains" if filter_op == "not_contains" else filter_op
                    )
                    item_match = build_literal_text_predicate(
                        "x", param, positive_op, case_insensitive=True
                    )
                    scalar_match = build_literal_text_predicate(
                        "output_str", param, positive_op, case_insensitive=True
                    )
                    choice_conditions.append(
                        f"(arrayExists(x -> {item_match}, {choice_array}) "
                        f"OR ifNull({scalar_match}, 0))"
                    )
                else:
                    choice_conditions.append(
                        f"(has({choice_array}, %({param})s) "
                        f"OR ifNull(output_str = %({param})s, 0))"
                    )
            # Wrap the OR-join so it binds as one unit — otherwise the subquery's
            # `AND config/deleted/error` guards only scope the first value and
            # the rest escape via SQL AND/OR precedence.
            combined = "(" + " OR ".join(choice_conditions) + ")"
            if filter_op in negative_ops:
                combined = f"{choice_exists} AND NOT {combined}"
            return eval_value_subquery(combined)

        # SCORE (default) — numeric on output_float. UI displays scores as
        # 0-100, raw storage is 0-1; divide user-supplied value by 100.
        if (
            filter_op in ("between", "not_between")
            and isinstance(filter_value, (list, tuple))
            and len(filter_value) == 2
        ):
            try:
                lo = _finite_float(filter_value[0]) / 100.0
                hi = _finite_float(filter_value[1]) / 100.0
            except (ValueError, TypeError):
                return "0 = 1"
            p_lo = self._next_param("eval_lo")
            p_hi = self._next_param("eval_hi")
            self._params[p_lo] = lo
            self._params[p_hi] = hi
            range_op = "NOT BETWEEN" if filter_op == "not_between" else "BETWEEN"
            return eval_value_subquery(
                f"output_float {range_op} %({p_lo})s AND %({p_hi})s"
            )

        if filter_op in ("in", "not_in"):
            try:
                raw_values = tuple(_finite_float(value) / 100.0 for value in values)
            except (ValueError, TypeError):
                return "0 = 1"
            if not raw_values:
                return "1 = 1" if filter_op == "not_in" else "0 = 1"
            param = self._next_param("eval")
            self._params[param] = raw_values
            sql_op = "NOT IN" if filter_op == "not_in" else "IN"
            return eval_value_subquery(f"output_float {sql_op} %({param})s")

        op = self._sql_op(filter_op)
        if op is None:
            return "0 = 1"
        param = self._next_param("eval")
        try:
            number = float(single_value)
        except OverflowError:
            return "0 = 1"
        except (ValueError, TypeError):
            self._params[param] = filter_value
        else:
            if not math.isfinite(number):
                # Oversized or non-finite numbers match nothing.
                return "0 = 1"
            self._params[param] = number / 100.0
        return eval_value_subquery(f"output_float {op} %({param})s")

    def _build_annotation_condition(
        self,
        col_id: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        """Build a condition that filters by annotation value.

        Generates a subquery against the ``model_hub_score`` CDC table.
        Trace and voice queries match by ``trace_id``; span queries match by
        span ``id`` so one annotated span does not pull in sibling spans.

        ``col_id`` may contain a ``**`` separator for sub-field access
        (e.g. ``uuid**thumbs_up``); the base UUID is extracted as the
        annotation label id.
        """
        # Parse optional sub_field from col_id
        sub_field = None
        annotation_label_id = col_id
        if "**" in col_id:
            annotation_label_id, sub_field = col_id.split("**", 1)

        param_label = self._next_param("ann_label")
        self._params[param_label] = annotation_label_id
        label_where = f"AND s.label_id = toUUID(%({param_label})s)"

        def membership(predicate: str = "", *, negate: bool = False) -> str:
            return self._score_membership_condition(
                label_where, predicate=predicate, negate=negate
            )

        score_annotator = "s.annotator_id"

        if filter_op == "is_null":
            return membership(negate=True)
        if filter_op == "is_not_null":
            return membership()

        if filter_type in {
            "number",
            "boolean",
            "thumbs",
            "text",
            "array",
            "categorical",
            SCORE_FILTER_TYPE,
        }:

            def bind(prefix: str, value: Any) -> str:
                name = self._next_param(prefix)
                self._params[name] = value
                return name

            try:
                predicate = build_annotation_value_predicate(
                    filter_type, filter_op, filter_value, bind=bind
                )
            except ValueError:
                return "0 = 1"
            if predicate in {"0 = 1", "1 = 1"}:
                return predicate
            return membership(f" AND ({predicate})")

        elif filter_type == "annotator":
            # Per-label annotator filter: check if specific user(s) annotated
            # this label.
            values = filter_value if isinstance(filter_value, list) else [filter_value]
            uuid_list = self._uuid_in_clause(values, "ann")
            if not uuid_list:
                return None
            annotator_predicate = f" AND {score_annotator} IN ({uuid_list})"
            if filter_op in ("not_equals", "not_in"):
                return (
                    f"{membership()} AND {membership(annotator_predicate, negate=True)}"
                )
            return membership(annotator_predicate)

        else:
            # Fallback: existence check — trace has any annotation with
            # this label.
            return membership()

    # ------------------------------------------------------------------
    # Boolean metric filter handlers (has_eval, has_annotation)
    # ------------------------------------------------------------------

    def _build_has_eval_condition(
        self,
        filter_value: Any,
        filter_op: str | None = "equals",
    ) -> str | None:
        """Handle ``has_eval`` filter: check if the trace has eval results.

        Generates a ``trace_id IN (SELECT ...)`` subquery against the
        ``tracer_eval_logger`` CDC table.
        """
        presence = boolean_meta_presence_condition(filter_op)
        if presence is not None:
            return presence
        wants_eval = parse_boolean_meta_filter("has_eval", filter_value, filter_op)
        if (
            not wants_eval
            and self.candidate_ids_param is None
            and self.candidate_entities_param is None
        ):
            # Absence has no positive row witness. Public list readers compile
            # this predicate only after producing a <=200 candidate batch. Do
            # not silently widen a negative filter into a whole-table anti-scan.
            raise _unsupported_filter_shape(
                "has_eval=false requires bounded candidate scope"
            )
        membership_op = "IN" if wants_eval else "NOT IN"
        # The eval table has no ``project_id`` column, so scope the subquery by
        # INNER JOIN to the spans table (which does) — otherwise we would match
        # trace_ids from *every* project. Table + not-deleted predicate resolve
        # via ``eval_logger_source()`` so the filter reads the same table as the
        # displayed eval cells. PERF + correctness: candidate/config/date
        # predicates run before ``LIMIT 1 BY id`` and live-state runs after it.
        # This avoids whole-table FINAL while preventing a superseded live row
        # from surviving a newer CDC/app tombstone. toString() casts UUID →
        # String to match spans.trace_id (String type).
        eval_table, _ = self._eval_logger_source()
        eval_version_col, eval_live_columns = self._eval_latest_state_columns(
            eval_table
        )
        _, eval_not_deleted = self._eval_logger_source(
            "latest_eval", include_cdc_tombstone_guard=True
        )
        eval_live_projection = ", ".join(
            f"eval_scan.{column.strip()}" for column in eval_live_columns.split(",")
        )
        eval_date_clause = (
            "AND eval_scan.created_at >= %(start_date)s - INTERVAL 7 DAY "
            if self.score_date_scope
            else ""
        )
        eval_project_clause = ""
        if self.strict_trace_project_correlation:
            scoped_config_ids = self.trace_project_eval_config_ids
            if scoped_config_ids is None:
                from tracer.models.custom_eval_config import CustomEvalConfig

                scoped_config_ids = tuple(
                    str(config_id)
                    for config_id in CustomEvalConfig.objects.filter(
                        project_id__in=self.project_ids or (),
                        deleted=False,
                    ).values_list("id", flat=True)
                )
            if not scoped_config_ids:
                return (
                    f"trace_id {membership_op} (SELECT "
                    "toUUID('00000000-0000-0000-0000-000000000000'))"
                )
            project_config_param = self._next_param("project_eval_cfg")
            self._params[project_config_param] = scoped_config_ids
            eval_project_clause = (
                f"AND eval_scan.custom_eval_config_id IN %({project_config_param})s "
            )
        span_window_clause = ""
        if (
            self.eval_relation_root_window is not None
            and self.query_mode != self.QUERY_MODE_SPAN
        ):
            eval_date_clause, span_window_clause = self._has_eval_root_window_clauses()
        if self.query_mode == self.QUERY_MODE_SPAN:
            candidate_filter = self._candidate_span_entity_filter(
                "eval_scan.trace_id", "eval_scan.observation_span_id"
            )
            return (
                f"tuple(trace_id, id) {membership_op} ("
                "SELECT DISTINCT tuple("
                "toString(latest_eval.trace_id), "
                "toString(latest_eval.observation_span_id)) "
                "FROM (SELECT eval_scan.id, eval_scan.trace_id, "
                "eval_scan.observation_span_id, "
                f"{eval_live_projection} "
                f"FROM {eval_table} AS eval_scan "
                "WHERE NOT isNull(eval_scan.trace_id) "
                "AND eval_scan.trace_id != "
                "toUUID('00000000-0000-0000-0000-000000000000') "
                "AND notEmpty(toString(eval_scan.observation_span_id)) "
                f"{eval_date_clause}"
                f"{eval_project_clause}"
                f"{candidate_filter} "
                f"ORDER BY eval_scan.{eval_version_col} DESC "
                "LIMIT 1 BY eval_scan.id) AS latest_eval "
                f"INNER JOIN {self.table} AS sp "
                "ON sp.trace_id = toString(latest_eval.trace_id) "
                "AND sp.id = toString(latest_eval.observation_span_id) "
                f"WHERE {eval_not_deleted} "
                "AND sp.is_deleted = 0 "
                f"AND {self._project_scope_predicate('sp')})"
            )

        candidate_filter = self._candidate_filter("eval_scan.trace_id")
        # The join key is ``sp.trace_id = toString(latest_eval.trace_id)`` and
        # the eval side is already limited to the candidate trace ids, so the
        # same bare bound on the span side admits exactly the same rows. It
        # lets the span read use the trace-id index instead of building its
        # join side from every span the project ever retained, once per
        # classifier batch.
        span_candidate_clause = (
            f"AND sp.trace_id IN %({self.candidate_ids_param})s "
            if self.candidate_ids_param is not None
            else ""
        )
        return (
            f"trace_id {membership_op} ("
            "SELECT DISTINCT toString(latest_eval.trace_id) "
            "FROM (SELECT eval_scan.id, eval_scan.trace_id, "
            f"{eval_live_projection} "
            f"FROM {eval_table} AS eval_scan "
            "WHERE NOT isNull(eval_scan.trace_id) "
            "AND eval_scan.trace_id != "
            "toUUID('00000000-0000-0000-0000-000000000000') "
            f"{eval_date_clause}"
            f"{eval_project_clause}"
            f"{candidate_filter} "
            f"ORDER BY eval_scan.{eval_version_col} DESC "
            "LIMIT 1 BY eval_scan.id) AS latest_eval "
            f"INNER JOIN {self.table} AS sp "
            "ON sp.trace_id = toString(latest_eval.trace_id) "
            f"WHERE {eval_not_deleted} "
            "AND sp.is_deleted = 0 "
            f"{span_candidate_clause}"
            f"{span_window_clause}"
            f"AND {self._project_scope_predicate('sp')})"
        )

    def _has_eval_root_window_clauses(self) -> tuple[str, str]:
        """Bound a seeding ``has_eval`` relation by its statement's root window.

        Only valid where the outer statement requires a live, parentless span
        of the project whose ``start_time`` is inside
        ``eval_relation_root_window`` (the trace-list candidate seed). Returns
        ``(eval_clause, span_clause)``.

        * Eval side: only evals of traces that have such a root are read. The
          outer statement can admit no other trace, so this removes nothing
          it could publish, whenever the eval itself was written. The bound is
          a trace-id set, so the legacy table (sorted by ``trace_id``) reads
          only the slice's traces instead of every eval of the configs.
          ``toUUIDOrZero`` keeps a non-UUID span trace id from failing the
          statement; the zero UUID is already excluded above.
        * Span side: the join matches any live project span of the eval's
          trace. Every root the outer statement can admit is such a span and
          starts inside the window, so restricting the join side to spans that
          start inside the window removes no admissible trace either.

        The candidate classifier never sets the window, so publication still
        replays the unbounded latest-state relation for every candidate.
        Bounds are bound as epoch microseconds, like the outer seed's slice,
        so no root in a slice's final fractional second is lost.
        """

        from tracer.services.clickhouse.query_builders.base import _unix_microseconds

        assert self.eval_relation_root_window is not None
        window_start, window_end = self.eval_relation_root_window
        start_param = self._next_param("has_eval_root_start_us")
        end_param = self._next_param("has_eval_root_end_us")
        self._params[start_param] = _unix_microseconds(window_start)
        self._params[end_param] = _unix_microseconds(window_end)
        eval_clause = (
            "AND eval_scan.trace_id IN ("
            "SELECT toUUIDOrZero(eval_root.trace_id) "
            f"FROM {self.table} AS eval_root "
            f"PREWHERE {self._project_scope_predicate('eval_root')} "
            "AND eval_root.is_deleted = 0 "
            "AND (eval_root.parent_span_id IS NULL "
            "OR eval_root.parent_span_id = '') "
            "AND eval_root.start_time >= "
            f"fromUnixTimestamp64Micro(%({start_param})s) "
            "AND eval_root.start_time < "
            f"fromUnixTimestamp64Micro(%({end_param})s)) "
        )
        span_clause = (
            f"AND sp.start_time >= fromUnixTimestamp64Micro(%({start_param})s) "
            f"AND sp.start_time < fromUnixTimestamp64Micro(%({end_param})s) "
        )
        return eval_clause, span_clause

    def _build_has_annotation_condition(
        self,
        filter_value: Any,
        filter_op: str | None = "equals",
    ) -> str | None:
        """Handle ``has_annotation`` filter using annotation completeness.

        "Non annotated" (filter_value=false) means the trace is missing at
        least one of the project's configured annotation labels.

        Score.trace_id is often empty because inline/span annotations are
        stored against observation_span_id. Resolve through ``spans`` so this
        filter sees the same annotations rendered in trace rows.
        """
        presence = boolean_meta_presence_condition(filter_op)
        if presence is not None:
            return presence
        wants_annotation = parse_boolean_meta_filter(
            "has_annotation", filter_value, filter_op
        )

        label_ids = self.annotation_label_ids
        if not label_ids:
            if self.annotation_label_set_known:
                return "0 = 1" if wants_annotation else "1 = 1"
            # Fallback: simple existence check
            return self._score_membership_condition(negate=not wants_annotation)

        # Completeness check: fully annotated = has scores for ALL labels
        return self._score_label_completeness_condition(
            label_ids, negate=not wants_annotation
        )

    # ------------------------------------------------------------------
    # Special annotation column handlers
    # ------------------------------------------------------------------

    def _build_my_annotations_condition(
        self,
        filter_value: Any,
        config: dict,
        filter_op: str | None = "equals",
    ) -> str | None:
        """Handle ``my_annotations`` filter: check if the current user has
        any annotation on the trace.  ``filter_value`` should be truthy and
        the user_id is expected inside ``config``."""
        presence = boolean_meta_presence_condition(filter_op)
        if presence is not None:
            # The flag is derived from the caller's own Score rows, so the
            # presence operators are answered without a principal: neither
            # constant exposes another user's annotations.
            return presence
        wants_my_annotations = parse_boolean_meta_filter(
            "my_annotations", filter_value, filter_op
        )
        user_id = config.get("user_id")
        if not user_id:
            # ``my_annotations`` is user-relative.  A missing server-bound
            # principal must never turn the requested filter into an
            # unfiltered query (which could expose another user's rows).
            return "0 = 1"
        param = self._next_param("uid")
        self._params[param] = str(user_id)
        user_clause = f"AND s.annotator_id = toUUID(%({param})s)"
        return self._score_membership_condition(
            user_clause, negate=not wants_my_annotations
        )

    def _build_annotator_condition(
        self,
        filter_value: Any,
        filter_op: str | None = None,
    ) -> str | None:
        """Handle global ``annotator`` filter (across all annotation labels):
        check if any annotation by the given user(s) exists on the trace."""
        if filter_op == "is_null":
            return self._score_membership_condition(negate=True)
        if filter_op == "is_not_null":
            return self._score_membership_condition("AND isNotNull(s.annotator_id)")

        if not filter_value:
            return None
        # Saved multi-select filters may deserialize as either a list or a
        # tuple. Both represent individual UUID values; wrapping a tuple as one
        # scalar would bind its Python representation as an invalid UUID.
        values = (
            list(filter_value)
            if isinstance(filter_value, (list, tuple))
            else [filter_value]
        )
        uuid_list = self._uuid_in_clause(values, "uid")
        if not uuid_list:
            return None
        user_clause = f"AND s.annotator_id IN ({uuid_list})"
        if filter_op in ("not_equals", "not_in"):
            return (
                f"{self._score_membership_condition()} AND "
                f"{self._score_membership_condition(user_clause, negate=True)}"
            )
        return self._score_membership_condition(user_clause)
