"""Read-side project scopes and project list filters.

Houses the ``filters`` JSON → queryset translation for
``ProjectView.list_projects`` so the view stays thin and the logic is
unit-testable without HTTP (mirrors the other helpers in this package, e.g.
``end_users._apply_text_queryset_filter``).
"""

import json

import structlog
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, JSONObject

from simulate.models.agent_definition import AgentDefinition
from simulate.models.agent_setup import AgentVersionSetup
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.base_viewset import _reads_every_workspace
from tracer.models.project import Project
from tracer.utils.filters import normalize_filter_item

logger = structlog.get_logger(__name__)


def projects_for_config_request(request) -> QuerySet[Project]:
    """Projects visible to this task or eval configuration request.

    A default workspace also sees the organization's projects that have no
    workspace (created before workspaces), as the project list does.
    """
    organization = getattr(request, "organization", None)
    if organization is None:
        return Project.no_workspace_objects.none()

    projects = Project.no_workspace_objects.filter(organization=organization)
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        return projects.filter(workspace_scope_q(Project, workspace))
    if _reads_every_workspace(request):
        return projects
    return projects.none()


def _tag_substring_filter(
    queryset: QuerySet[Project],
    value: str,
    *,
    negate: bool,
    alias: str,
) -> QuerySet[Project]:
    """Match projects whose JSONB ``tags`` array has any element containing
    ``value`` as a substring (case-insensitive).

    Matched per element via ``jsonb_array_elements_text`` so a substring can
    never span two tags or match the serialized array's artifacts: casting the
    whole array to text (``["prod", "critical"]``) would let the separator
    ``", "`` or the ``[`` / ``"`` characters match. The ``jsonb_typeof`` guard
    coerces non-array / null ``tags`` to ``[]`` so the unnest never errors.
    """
    # LIKE-escape so % / _ in the user value are matched literally.
    esc = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{esc}%"
    table = Project._meta.db_table
    cond = RawSQL(
        f"EXISTS (SELECT 1 FROM jsonb_array_elements_text("
        f"CASE WHEN jsonb_typeof(\"{table}\".tags) = 'array' "
        f"THEN \"{table}\".tags ELSE '[]'::jsonb END) AS _tag WHERE _tag ILIKE %s)",
        (pattern,),
        output_field=BooleanField(),
    )
    queryset = queryset.annotate(**{alias: cond})
    return (
        queryset.exclude(**{alias: True})
        if negate
        else queryset.filter(**{alias: True})
    )


def apply_project_list_filters(
    queryset: QuerySet[Project], filters_param: str | None
) -> QuerySet[Project]:
    """Apply name / tag operator filters from a ``filters`` JSON array.

    Shape (one entry per active filter, the trace/span list convention)::

        [{"column_id": "name" | "tags",
          "filter_config": {"filter_op": "equals" | "contains"
                                          | "not_equals" | "not_contains",
                            "filter_value": "<str>"}}]

    name — equals: exact (case-insensitive); contains: substring.
    tags — equals: the project has that exact tag; contains: the project has a
           tag whose value contains the substring (matched per element).

    Best-effort: malformed JSON / unknown columns / non-string or blank values
    are skipped so the list still renders (never 500s on a bad filter param).
    """
    if not filters_param:
        return queryset
    try:
        filters = json.loads(filters_param)
    except (ValueError, TypeError):
        logger.warning("project_list_filters_malformed", value=str(filters_param)[:200])
        return queryset
    if not isinstance(filters, list):
        return queryset

    for idx, raw in enumerate(filters):
        item = normalize_filter_item(raw)
        column = item["column_id"]
        cfg = item["filter_config"]
        op = cfg.get("filter_op") or "contains"
        value = cfg.get("filter_value")
        if not column or not isinstance(value, str) or value == "":
            continue

        if column == "name":
            if op == "equals":
                queryset = queryset.filter(name__iexact=value)
            elif op == "not_equals":
                queryset = queryset.exclude(name__iexact=value)
            elif op == "not_contains":
                queryset = queryset.exclude(name__icontains=value)
            else:  # contains (default)
                queryset = queryset.filter(name__icontains=value)

        elif column == "tags":
            if op == "equals":
                queryset = queryset.filter(tags__contains=[value])
            elif op == "not_equals":
                queryset = queryset.exclude(tags__contains=[value])
            elif op in ("contains", "not_contains"):
                queryset = _tag_substring_filter(
                    queryset,
                    value,
                    negate=(op == "not_contains"),
                    alias=f"_tag_match_{idx}",
                )

    return queryset


def annotate_linked_agent(queryset: QuerySet[Project]) -> QuerySet[Project]:
    """Attach the deterministically chosen linked agent `{id, name}` via Subquery.

    Explicit ``production_project`` links rank ahead of active hosted
    ``observability_provider`` links; code agents (``agent_kind == "source"``)
    are excluded from the ``observability_provider`` branch so their simulation
    export project is never reported as a production link (matching
    ``simulate.services.agent_overview.observe_project``). Ties break
    deterministically by ``-updated_at`` then ``-id``. Zero N+1 queries.
    """
    stored_setups = AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition=OuterRef("pk"),
        agent_version__deleted=False,
        status=AgentVersionSetup.Status.STORED,
    ).order_by("-agent_version__version_number")

    linked_agents = (
        AgentDefinition.no_workspace_objects.annotate(
            _agent_kind=Subquery(stored_setups.values("agent_kind")[:1]),
        )
        .filter(
            Q(production_project_id=OuterRef("id"))
            | (
                Q(
                    observability_provider__project_id=OuterRef("id"),
                    observability_provider__enabled=True,
                    observability_provider__deleted=False,
                )
                & (Q(_agent_kind__isnull=True) | ~Q(_agent_kind="source"))
            ),
            organization_id=OuterRef("organization_id"),
        )
        .annotate(
            _link_priority=Case(
                When(production_project_id=OuterRef("id"), then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            _linked_agent_payload=JSONObject(
                id=Cast("id", output_field=CharField()),
                name="agent_name",
            ),
        )
        .order_by("_link_priority", "-updated_at", "-id")
    )
    return queryset.annotate(
        linked_agent_payload=Subquery(
            linked_agents.values("_linked_agent_payload")[:1],
            output_field=JSONField(),
        )
    )
