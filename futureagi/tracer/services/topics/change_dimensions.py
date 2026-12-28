"""Allowlisted deployment evidence shared by live Topics and Why.

Only a version identifier can enter a comparison. A release label, agent
version and git revision are distinct. When the same session ran more than
one value on a dimension it cannot be assigned to either side.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime

from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.v2.query_builders.columns import json_path_string
from tracer.services.clickhouse.v2.query_builders.why_events import (
    MAX_RESULT_ROWS,
    STATEMENT_BOUNDS,
    bounded_params,
)
from tracer.services.clickhouse.v2.query_builders.why_series import scope_predicate
from tracer.services.topics.observe_filter import NIL_ID

# The canonical spelling is also accepted for configured report attributes.
_ALIASES = {
    "code_sha": (
        "git.commit.sha",
        "git.commit.id",
        "git.commit.hash",
        "git.sha",
        "vcs.ref.head.revision",
        "vcs.revision",
        "vcs.repository.ref.revision",
        "commit_sha",
        "git_commit_sha",
        "git_sha",
        "code.commit.sha",
        "deployment.git_sha",
        "deployment.commit_sha",
        "deployment.sha",
    ),
    "service_version": ("service.version", "deployment.version", "release.version"),
    "project_version": ("project_version_id", "fi.project_version_id"),
    "agent_version": ("gen_ai.agent.version", "agent.version", "fi.agent.version"),
    "prompt_version": (
        "prompt.version",
        "llm.prompt_template.version",
        "fi.prompt.version",
        "gen_ai.prompt.template.version",
        "prompt_template_version",
    ),
    "model": ("gen_ai.response.model", "llm.model_name", "model_name"),
    "provider": ("gen_ai.provider.name", "llm.provider"),
    "tool_name": ("gen_ai.tool.name", "tool.name"),
    "tool_version": ("gen_ai.tool.version", "tool.version"),
    "kb_version": (
        "knowledge_base.version",
        "knowledge_base_version",
        "kb.version",
        "retrieval.index.version",
        "index.version",
    ),
    "gateway_route": (
        "gateway.route",
        "gateway.route.id",
        "fi.gateway.route",
        "route_id",
    ),
    "evaluator_version": (
        "eval.version",
        "eval_version",
        "evaluator.version",
        "eval.config_hash",
    ),
    "config_version": (
        "config.version",
        "configuration.version",
        "config.hash",
        "config_hash",
    ),
    "environment": ("deployment.environment", "deployment.environment.name"),
}
CHANGE_KEYS = tuple(_ALIASES)
_BY_KEY = {key: dim for dim, names in _ALIASES.items() for key in (dim, *names)}
_FALLBACK = {"gen_ai.request.model": "model", "prompt_version_id": "prompt_version"}
# The span's linked prompt version, as a fact keeps it: labels (v1, v2) repeat
# across templates, the id does not. Fact attributes share one namespace with
# the customer's own, so the internal ones take names of their own, and a span
# attribute of those names is dropped (``unit_data.attrs_for_units``).
PROMPT_VERSION_ID = "fi.topics.prompt_version_id"
# The template an unlinked span names, as the prompt lane reads it: with the
# version's name it tells one template's version from another's.
TEMPLATE_NAME_KEY = "gen_ai.prompt.template.name"
PROMPT_TEMPLATE = "fi.topics.prompt_template"
_MAX_TEMPLATE_NAME = 128
# Fact attributes kept only to tell prompt versions apart: matched on, never
# listed or grouped, and never taken from a span's own attributes.
LINKED_ID_KEYS = frozenset({PROMPT_VERSION_ID, PROMPT_TEMPLATE})
ATTRIBUTE_KEYS = frozenset((*_BY_KEY, *_FALLBACK))
_IDENTIFIER = re.compile(r"[\w][\w./:+@-]{0,127}", re.ASCII)
_SHA = re.compile(r"[0-9a-fA-F]{7,40}|[0-9a-fA-F]{64}")
# The resource carries deployment identity even for lean roots. Use typed
# scalar paths, never fetch full metadata or resource JSON from child spans.
_RESOURCE = (
    *_ALIASES["code_sha"],
    "code_sha",
    *_ALIASES["service_version"],
    "service_version",
    "agent.version",
    "gen_ai.agent.version",
    "config.version",
    "deployment.environment",
    "deployment.environment.name",
)


def _value(key, raw):
    if key == "code_sha":
        if isinstance(raw, str) and _SHA.fullmatch(raw.strip()):
            return raw.strip().lower()
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        if raw.is_integer():
            raw = int(raw)
    if not isinstance(raw, str | int | float):
        return None
    text = str(raw).strip()
    if not _IDENTIFIER.fullmatch(text) or "://" in text or "@" in text:
        return None
    return text


def canonical_dimensions(mapping):
    """Normalize flat attributes of a single span or saved session."""
    if not isinstance(mapping, Mapping):
        return {}
    values: dict[str, set[str]] = {}
    for key, raw in mapping.items():
        dim = _BY_KEY.get(key)
        if dim and (value := _value(dim, raw)):
            values.setdefault(dim, set()).add(value)
    for source, dim in _FALLBACK.items():
        if dim not in values and (value := _value(dim, mapping.get(source))):
            values[dim] = {value}
    return {key: next(iter(v)) for key, v in values.items() if len(v) == 1}


def _merge(out, dims):
    for key, value in dims.items():
        if out.setdefault(key, value) != value:
            out[key] = None


def span_dimensions(row):
    """Normalize one projected record. A served model beats a request alias."""
    fields = {**(row.get("strings") or {}), **(row.get("numbers") or {})}
    if row.get("model_name") and not fields.get("gen_ai.response.model"):
        fields["model"] = row["model_name"]
    if row.get("vendor"):
        fields["provider"] = row["vendor"]
    if row.get("tool") and not any(fields.get(k) for k in _ALIASES["tool_name"]):
        fields["tool_name"] = row["tool"]
    prompt_id = str(row.get("prompt_id") or "")
    linked = prompt_id not in ("", NIL_ID)
    if linked:
        fields["prompt_version_id"] = prompt_id
    if row.get("project_version_id"):
        fields["project_version"] = row["project_version_id"]
    attrs = canonical_dimensions(fields)
    if linked:
        attrs[PROMPT_VERSION_ID] = prompt_id
    elif attrs.get("prompt_version"):
        template = fields.get(TEMPLATE_NAME_KEY)
        if (
            isinstance(template, str)
            and template.strip()
            and len(template) <= _MAX_TEMPLATE_NAME
        ):
            attrs[PROMPT_TEMPLATE] = template
    _merge(attrs, canonical_dimensions(row.get("resources")))
    return attrs


def deployment_query(project_id, start, end, limit, *, filters=(), trace_ids=None):
    """Use the same winner, time window and filter semantics as Why series."""
    if not 1 <= limit <= MAX_RESULT_ROWS:
        raise ValueError("Invalid deployment sample size")
    clause, scoped = scope_predicate(filters or ())
    params = {**bounded_params(project_id, start, end), **scoped}
    params.update(
        start_us=_unix_microseconds(start),
        end_us=_unix_microseconds(end),
        keys=sorted(ATTRIBUTE_KEYS | {TEMPLATE_NAME_KEY}),
        cap=int(limit),
    )
    traces = ""
    if trace_ids is not None:
        if not 1 <= len(trace_ids) <= 500:
            raise ValueError("Invalid trace batch")
        traces = "AND trace_id IN %(trace_ids)s"
        params["trace_ids"] = tuple(trace_ids)
    # Each path below comes only from the fixed list above.
    resource = ", ".join(
        f"'{key}', ifNull({json_path_string('resource_attrs', key)}, '')"
        for key in _RESOURCE
    )
    sql = f"""
        WITH fromUnixTimestamp64Micro(%(start_us)s, 'UTC') AS win_start,
             fromUnixTimestamp64Micro(%(end_us)s, 'UTC') AS win_end
        SELECT w.1 AS observed_at, w.4 AS failed, w.5 AS trace_key,
            w.7 AS strings, w.8 AS numbers, w.9 AS resources,
            w.10 AS model_name, w.11 AS vendor, w.12 AS tool,
            w.13 AS prompt_id, w.14 AS project_version_id
        FROM (
            SELECT tuple(start_time, is_deleted, toUInt8({clause or "1"}),
                status = 'ERROR', trace_id, id,
                mapFilter((k,v) -> has(%(keys)s, k) AND length(v) <= 128, attrs_string),
                mapFilter((k,v) -> has(%(keys)s, k), attrs_number),
                mapFilter((k,v) -> length(v) BETWEEN 1 AND 128, map({resource})),
                if(length(model) <= 128, toString(model), ''),
                if(length(provider) <= 128, toString(provider), ''),
                if(observation_type = 'tool' AND length(name) <= 128, name, ''),
                toString(prompt_version_id), toString(project_version_id)
            ) AS state
            FROM spans FINAL
            PREWHERE project_id = %(project_id)s
              AND toStartOfHour(start_time) >= toStartOfHour(win_start)
              AND toStartOfHour(start_time) < win_end
              {traces}
        )
        ARRAY JOIN [state] AS w
        WHERE w.1 >= win_start AND w.1 < win_end AND w.2 = 0 AND w.3 = 1
        ORDER BY w.1 DESC, w.5, w.6
        LIMIT %(cap)s
        {STATEMENT_BOUNDS}, max_result_bytes = 33554432
    """  # noqa: S608 - trusted projection and compiled predicates, values bound
    return sql, params


def trace_batch(project_id, ids, window: tuple[datetime, datetime], deadline):
    """One projection per trace batch. Never return a prefix of a trace."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    sql, params = deployment_query(project_id, *window, MAX_RESULT_ROWS, trace_ids=ids)
    service = V2AnalyticsQueryService()
    if not service.supports_per_query_read_settings:
        return None
    rows = service.execute_ch_query(
        sql, params, server_execution_cap_ms=deadline.remaining_ms()
    ).data
    if len(rows) >= MAX_RESULT_ROWS:
        return None
    found: dict[str, dict[str, str | None]] = {}
    allowed = set(ids)
    for row in rows:
        tid = row.get("trace_key")
        if tid in allowed:
            _merge(found.setdefault(tid, {}), span_dimensions(row))
    return found


def combine(roots, by_trace):
    """Resolve span and resource versions across all roots in one unit."""
    found: dict[str, str | None] = {}
    for root in roots:
        _merge(found, root)
    for attrs in by_trace:
        _merge(found, attrs)
    return {k: v for k, v in found.items() if v is not None}
