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

from tracer.services.topics.observe_filter import NIL_ID
from tracer.services.trajectdb.errors import TrajectDbQueryError
from tracer.services.trajectdb.query_builders.why_events import (
    IS_TOOL,
    MAX_RESULT_ROWS,
    SPAN_SCOPE,
    bounded_params,
    timed_rows,
)
from tracer.services.trajectdb.query_builders.why_series import scope_predicate
from tracer.services.trajectdb.query_service import TrajectDbQueryService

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
_SPAN_KEYS = tuple(sorted(ATTRIBUTE_KEYS | {TEMPLATE_NAME_KEY}))
# A longer text names no version, and is dropped.
_MAX_VALUE_BYTES = 128
_MAX_BATCH_BYTES = 32 * 1024 * 1024
# ``attributes`` also holds the stored columns. The writer sets ``environment``
# from any spelling the span or its resource sent, and to this when neither did.
_NO_ENVIRONMENT = "default"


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
    """The newest spans of the window that match ``filters``, as the Why series
    counts them, with the values that name a version. Read them through
    ``deployment_rows``.

    Each attribute is a column of its own. Filtering the whole map in SQL reads
    every span whole: 22 s instead of 0.25 s for 40,000 spans.
    """
    if not 1 <= limit <= MAX_RESULT_ROWS:
        raise ValueError("Invalid deployment sample size")
    clause, scoped = scope_predicate(filters or ())
    params = {**bounded_params(project_id, start, end), **scoped, "cap": int(limit)}
    where = SPAN_SCOPE
    if clause:
        where += f" AND {clause}"
    if trace_ids is not None:
        if not 1 <= len(trace_ids) <= 500:
            raise ValueError("Invalid trace batch")
        where += " AND trace_id IN {trace_ids:Array(String)}"
        params["trace_ids"] = list(trace_ids)
    columns = []
    for index, key in enumerate(_SPAN_KEYS):
        params[f"attr_key_{index}"] = key
        columns.append(f"attributes[{{attr_key_{index}:String}}] AS attr_{index}")
    for index, key in enumerate(_RESOURCE):
        params[f"resource_key_{index}"] = key
        columns.append(
            f"JSONExtractString(resource_attrs, {{resource_key_{index}:String}}) "
            f"AS resource_{index}"
        )
    sql = f"""
        SELECT start_ns AS observed_at, status = 'ERROR' AS failed,
            trace_id AS trace_key, ifNull(model, '') AS model_name,
            ifNull(provider, '') AS vendor,
            if({IS_TOOL}, ifNull(name, ''), '') AS tool,
            ifNull(prompt_version, '') AS prompt_id,
            ifNull(project_version_id, '') AS project_version_id,
            {", ".join(columns)}
        FROM spans
        WHERE {where}
        ORDER BY start_ns DESC, trace_id, span_id
        LIMIT {{cap:UInt64}}
    """  # noqa: S608 - trusted projection and compiled predicates, values bound
    return sql, params


def _short(value) -> bool:
    """Whether a text value is short enough to name a version."""
    return isinstance(value, str) and 0 < len(value.encode()) <= _MAX_VALUE_BYTES


def deployment_rows(rows) -> list[dict]:
    """``deployment_query``'s rows as ``span_dimensions`` reads them, with
    ``observed_at`` as a UTC datetime."""
    found = []
    for row in timed_rows(rows, ("observed_at",)):
        attributes = {
            key: row[f"attr_{index}"] for index, key in enumerate(_SPAN_KEYS)
        }
        if attributes["environment"] == _NO_ENVIRONMENT:
            del attributes["environment"]
        found.append(
            {
                "observed_at": row["observed_at"],
                "failed": bool(row["failed"]),
                "trace_key": row["trace_key"],
                "strings": {k: v for k, v in attributes.items() if _short(v)},
                "numbers": {
                    k: v
                    for k, v in attributes.items()
                    if isinstance(v, int | float) and not isinstance(v, bool)
                },
                "resources": {
                    key: row[f"resource_{index}"]
                    for index, key in enumerate(_RESOURCE)
                    if _short(row[f"resource_{index}"])
                },
                **{
                    key: row[key] if _short(row[key]) else ""
                    for key in ("model_name", "vendor", "tool")
                },
                "prompt_id": row["prompt_id"],
                "project_version_id": row["project_version_id"],
            }
        )
    return found


def trace_batch(project_id, ids, window: tuple[datetime, datetime], deadline):
    """One projection per trace batch, or ``None`` when it is not whole. Never
    return a prefix of a trace."""
    sql, params = deployment_query(project_id, *window, MAX_RESULT_ROWS, trace_ids=ids)
    try:
        result = TrajectDbQueryService().execute(
            sql, params, deadline=deadline, max_response_bytes=_MAX_BATCH_BYTES
        )
    except TrajectDbQueryError as error:
        if error.error_class != "payload_too_large":
            raise
        return None
    if result.row_count >= MAX_RESULT_ROWS:
        return None
    found: dict[str, dict[str, str | None]] = {}
    allowed = set(ids)
    for row in deployment_rows(result.as_dicts()):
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
