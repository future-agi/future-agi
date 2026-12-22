"""Nested DRF serializers for per-agent Epoch constraints and must-pass summaries."""

from typing import Any

import structlog
from rest_framework import serializers

from simulate.pydantic_schemas.agent_fix import (
    ALLOWED_MODELS_MAX,
    BUDGET_CREDITS_MAX,
    LEGACY_BUDGET_CREDITS_MAX,
    LOCKED_PATHS_MAX,
    MARGIN_PCT_MAX,
    MAX_MINUTES_MAX,
    Surface,
    legacy_cent_credits_to_usd_credits,
)
from tfc.utils.api_serializers import StrictInputSerializer

logger = structlog.get_logger(__name__)

MODEL_MODE_CHOICES = ("locked", "approved")
SURFACE_CHOICES = tuple(one.value for one in Surface)


class BudgetCreditsField(serializers.IntegerField):
    """A requested Epoch budget in $1.00 credits.

    A value above BUDGET_CREDITS_MAX and up to LEGACY_BUDGET_CREDITS_MAX can only
    be a budget in $0.01 credits, as API callers sent it before Billing V2, so it
    is read in those units (rounded down, so the budget never grows). Every other
    value, and the schema's bounds, are unchanged.
    """

    def to_internal_value(self, data: Any) -> int:
        value = super().to_internal_value(data)
        if BUDGET_CREDITS_MAX < value <= LEGACY_BUDGET_CREDITS_MAX:
            converted = legacy_cent_credits_to_usd_credits(value)
            logger.warning(
                "epoch_budget_legacy_cent_credits",
                field=self.field_name,
                requested=value,
                resolved=converted,
            )
            return converted
        return value


class AgentEpochModelConstraintSerializer(serializers.Serializer):
    """Read shape for model switching constraints on an agent."""

    mode = serializers.ChoiceField(choices=MODEL_MODE_CHOICES)
    approved = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=ALLOWED_MODELS_MAX,
    )


class AgentEpochModelConstraintPatchSerializer(StrictInputSerializer):
    """Partial write shape for model switching constraints on an agent."""

    mode = serializers.ChoiceField(choices=MODEL_MODE_CHOICES, required=False)
    approved = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=ALLOWED_MODELS_MAX,
        required=False,
    )


class AgentEpochConstraintsSerializer(serializers.Serializer):
    """Effective Epoch constraints read from an agent definition."""

    surfaces = serializers.ListField(
        child=serializers.ChoiceField(choices=SURFACE_CHOICES)
    )
    locked_paths = serializers.ListField(
        child=serializers.CharField(max_length=512),
        max_length=LOCKED_PATHS_MAX,
    )
    model = AgentEpochModelConstraintSerializer()
    budget_credits = serializers.IntegerField(min_value=1, max_value=BUDGET_CREDITS_MAX)
    max_minutes = serializers.IntegerField(
        min_value=1, max_value=MAX_MINUTES_MAX, allow_null=True
    )
    cost_margin_pct = serializers.IntegerField(min_value=0, max_value=MARGIN_PCT_MAX)
    reply_latency_margin_pct = serializers.IntegerField(
        min_value=0, max_value=MARGIN_PCT_MAX
    )


class AgentEpochConstraintsPatchSerializer(StrictInputSerializer):
    """Partial update shape for ``AgentEpochConstraint``."""

    surfaces = serializers.ListField(
        child=serializers.ChoiceField(choices=SURFACE_CHOICES),
        required=False,
    )
    locked_paths = serializers.ListField(
        child=serializers.CharField(max_length=512),
        max_length=LOCKED_PATHS_MAX,
        required=False,
    )
    model = AgentEpochModelConstraintPatchSerializer(required=False)
    budget_credits = BudgetCreditsField(
        min_value=1, max_value=BUDGET_CREDITS_MAX, required=False
    )
    max_minutes = serializers.IntegerField(
        min_value=1, max_value=MAX_MINUTES_MAX, required=False, allow_null=True
    )
    cost_margin_pct = serializers.IntegerField(
        min_value=0, max_value=MARGIN_PCT_MAX, required=False
    )
    reply_latency_margin_pct = serializers.IntegerField(
        min_value=0, max_value=MARGIN_PCT_MAX, required=False
    )


class AgentMustPassEnvironmentSerializer(serializers.Serializer):
    """Must-pass scenario count for one environment testing this agent."""

    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    count = serializers.IntegerField(min_value=0, read_only=True)


class AgentMustPassSummarySerializer(serializers.Serializer):
    """Read-only must-pass scenario summary across an agent's environments."""

    total = serializers.IntegerField(min_value=0, read_only=True)
    environments = AgentMustPassEnvironmentSerializer(many=True, read_only=True)
