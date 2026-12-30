"""Read a project's automation rules for the public API.

Rules are ``model_hub.models.annotation_queues.AutomationRule`` rows: a filter
over the project's traces or spans, sampled, routed to an annotation queue or a
dataset (or, from the app, to a webhook or trace tags). A rule is returned
through a whitelist: a webhook's URL, its signing secret and ``action_config``
are never read into a record. The continuation token is the shared signed list
cursor, bound to the caller, the project and the page size, carrying the last
row's ``(created_at, id)``; rules are listed newest first, as the app lists
them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from django.db.models import Q

from model_hub.models.annotation_queues import AutomationRule
from tracer.services.read_deadlines.list_cursor import (
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.public_query.scores import _keyset
from tracer.services.public_query.service import PublicPage, _iso, cursor_scope

CURSOR_RESOURCE = "public_automation_rules"
DEFAULT_RULES_LIMIT = 50
MAX_RULES_LIMIT = 100
# A rule list has no time window; the cursor format needs one, so it carries a
# fixed span that no row's position depends on.
_CURSOR_FROM = datetime(2000, 1, 1, tzinfo=UTC)
_CURSOR_TO = datetime(2100, 1, 1, tzinfo=UTC)

# The only columns a record is built from. Webhook settings are not loaded.
_FIELDS = (
    "id",
    "name",
    "destination",
    "queue_id",
    "dataset_id",
    "conditions",
    "sampling_rate",
    "source_type",
    "enabled",
    "trigger_frequency",
    "column_span_mapping",
    "created_at",
)


_MODEL_FIELD_NAMES = {field.name for field in AutomationRule._meta.get_fields()} | {
    field.attname for field in AutomationRule._meta.concrete_fields
}
_SAFE_FIELDS = tuple(f for f in _FIELDS if f in _MODEL_FIELD_NAMES)
_MODEL_RELATION_NAMES = {
    field.name for field in AutomationRule._meta.concrete_fields if field.is_relation
}


def safe_rule_select_related(*fields: str) -> tuple[str, ...]:
    """Keep only FK fields that exist on this schema's ``AutomationRule``."""
    return tuple(f for f in fields if f in _MODEL_RELATION_NAMES)


def project_rules(project):
    """The live rules whose source project is ``project``."""
    from model_hub.services.automation_destinations import source_project_q

    return AutomationRule.no_workspace_objects.filter(
        source_project_q(project),
        organization_id=project.organization_id,
        deleted=False,
    )


def get_rule(project, rule_id):
    return project_rules(project).filter(id=rule_id).only(*_SAFE_FIELDS).first()


def _optional_id(value):
    return str(value) if value else None


def rule_record(rule) -> dict[str, Any]:
    """A rule's public fields. Never a webhook URL, secret or action option."""
    destination = getattr(rule, "destination", None) or "queue"
    sampling_rate = getattr(rule, "sampling_rate", None)
    if sampling_rate is None:
        sampling_rate = 100.0
    return {
        "id": str(rule.id),
        "name": rule.name,
        "destination": destination,
        "queue_id": (
            _optional_id(getattr(rule, "queue_id", None))
            if destination == "queue"
            else None
        ),
        "dataset_id": (
            _optional_id(getattr(rule, "dataset_id", None))
            if destination == "dataset"
            else None
        ),
        "conditions": getattr(rule, "conditions", None) or {},
        "sampling_rate": sampling_rate,
        "source_type": rule.source_type,
        "enabled": bool(rule.enabled),
        "trigger_frequency": rule.trigger_frequency,
        "column_span_mapping": (
            (getattr(rule, "column_span_mapping", None) or [])
            if destination == "dataset"
            else []
        ),
        "created_at": _iso(rule.created_at),
    }


def list_rules(
    request,
    project,
    *,
    limit: int = DEFAULT_RULES_LIMIT,
    cursor: str | None = None,
) -> PublicPage:
    limit = max(1, min(int(limit), MAX_RULES_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {"project_id": str(project.id)}
    rows = project_rules(project).only(*_SAFE_FIELDS)
    seen_rows = 0
    if cursor:
        state = decode_list_cursor(
            cursor,
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
        )
        before_at, before_id = _keyset(tuple(state.order))
        seen_rows = state.seen_rows
        rows = rows.filter(
            Q(created_at__lt=before_at) | Q(created_at=before_at, id__lt=before_id)
        )
    page = list(rows.order_by("-created_at", "-id")[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=_CURSOR_FROM,
            window_end=_CURSOR_TO,
            order=(last.created_at, str(last.id)),
            seen_rows=seen_rows + len(page),
        )
    return PublicPage(
        data=[rule_record(rule) for rule in page],
        next_cursor=next_cursor,
        has_more=has_more,
    )
