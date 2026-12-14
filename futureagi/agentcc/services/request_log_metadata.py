"""Filter options from recent gateway request logs."""

from dataclasses import dataclass

from django.db.models import F
from django.db.models.fields.json import KeyTextTransform

from agentcc.models import AgentccRequestLog
from agentcc.models.request_log import RequestLogTag

TAG_SEPARATOR = ":"

# Options are read from the org's most recent requests, so the picker costs the
# same however much history the org has.
METADATA_VALUES_SAMPLE_SIZE = 10_000
METADATA_VALUES_LIMIT = 100


@dataclass(frozen=True)
class MetadataValues:
    provider: list[str]
    model: list[str]
    application: list[str]
    service: list[str]
    tags: list[str]


def _distinct_values(queryset, expression):
    """Values the comma-separated filter params cannot round-trip are skipped.

    That is a comma, or leading or trailing whitespace, which the list filter
    strips before matching.
    """
    return list(
        queryset.annotate(value=expression)
        .exclude(value__isnull=True)
        .exclude(value="")
        .exclude(value__contains=",")
        .exclude(value__regex=r"^\s|\s$")
        .order_by("value")
        .values_list("value", flat=True)
        .distinct()[:METADATA_VALUES_LIMIT]
    )


def get_metadata_values(queryset, tag_keys):
    """Read filter options from logs already scoped to the org and workspace."""
    recent_ids = queryset.order_by("-started_at").values("id")[
        :METADATA_VALUES_SAMPLE_SIZE
    ]
    recent = AgentccRequestLog.no_workspace_objects.filter(id__in=recent_ids)

    def tag_values(key):
        return _distinct_values(recent, KeyTextTransform(key, "metadata"))

    return MetadataValues(
        provider=_distinct_values(recent, F("provider")),
        model=_distinct_values(recent, F("model")),
        application=tag_values(RequestLogTag.APPLICATION.value),
        service=tag_values(RequestLogTag.SERVICE.value),
        tags=[
            f"{key}{TAG_SEPARATOR}{value}"
            for key in tag_keys
            for value in tag_values(key)
        ],
    )
