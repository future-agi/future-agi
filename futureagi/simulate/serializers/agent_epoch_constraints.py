"""Nested DRF serializers for per-agent Epoch constraints and must-pass summaries."""

from decimal import Decimal
from typing import Any

from rest_framework import serializers

from simulate.pydantic_schemas.agent_fix import (
    ALLOWED_MODELS_MAX,
    BUDGET_CREDITS_MAX,
    LEGACY_BUDGET_CREDITS_MAX,
    LEGACY_CENTS_PER_CREDIT,
    LOCKED_PATHS_MAX,
    MARGIN_PCT_MAX,
    MAX_MINUTES_MAX,
    Surface,
    legacy_cent_credits_to_usd_credits,
)
from simulate.services.run_limit_unit import CREDIT_UNIT_HELP, sends_dollar_credits
from tfc.utils.api_serializers import StrictInputSerializer

MODEL_MODE_CHOICES = ("locked", "approved")
SURFACE_CHOICES = tuple(one.value for one in Surface)


class BudgetCreditsField(serializers.IntegerField):
    """A requested Epoch budget, read as $1.00 credits.

    It counts in the unit of the request in the serializer's context
    (services/run_limit_unit.py): $0.01 credits, up to LEGACY_BUDGET_CREDITS_MAX, or
    $1.00 credits, up to BUDGET_CREDITS_MAX. The schema names the wider bound. With
    ``whole_credits``, for a budget stored in whole credits, a part of a credit is
    dropped, and less than one credit is one.
    """

    def __init__(self, *, whole_credits: bool = False, **kwargs: Any) -> None:
        self.whole_credits = whole_credits
        kwargs.setdefault("min_value", 1)
        kwargs.setdefault("max_value", LEGACY_BUDGET_CREDITS_MAX)
        kwargs.setdefault("help_text", f"The budget in credits. {CREDIT_UNIT_HELP}")
        super().__init__(**kwargs)

    def run_validation(self, data: Any = serializers.empty) -> int | Decimal | None:
        value = super().run_validation(data)
        if value is None:
            return None
        if sends_dollar_credits(self.context.get("request")):
            if value > BUDGET_CREDITS_MAX:
                raise serializers.ValidationError(
                    self.error_messages["max_value"].format(
                        max_value=BUDGET_CREDITS_MAX
                    ),
                    code="max_value",
                )
            return int(value)
        if self.whole_credits or value % LEGACY_CENTS_PER_CREDIT == 0:
            return legacy_cent_credits_to_usd_credits(value)
        return Decimal(value) / LEGACY_CENTS_PER_CREDIT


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
    budget_credits = serializers.IntegerField(
        min_value=1,
        max_value=LEGACY_BUDGET_CREDITS_MAX,
        help_text=f"The default budget in credits. {CREDIT_UNIT_HELP}",
    )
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
    budget_credits = BudgetCreditsField(whole_credits=True, required=False)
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
