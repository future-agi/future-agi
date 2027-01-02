"""Serializers for the workspace per-run simulation credit policy API."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from rest_framework import serializers

from simulate.models.run_policy import MAX_RUN_CREDITS
from simulate.services.credit_cap_migration import rescale_legacy_cent_cap
from simulate.services.run_limit_unit import CREDIT_UNIT_HELP, sends_dollar_credits
from tfc.utils.api_serializers import StrictInputSerializer

# The kinds of simulation runs, as a credit limit tells them apart.
RUN_KINDS = ("environment", "voice", "text")


class RunLimitCreditsField(serializers.DecimalField):
    """A run's credit limit in a request, read as $1.00 credits.

    It counts in the unit of the request in the serializer's context
    (services/run_limit_unit.py): $0.01 credits, or $1.00 credits.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("max_digits", 12)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("coerce_to_string", False)
        kwargs.setdefault("min_value", Decimal("0.01"))
        kwargs.setdefault("max_value", Decimal(str(MAX_RUN_CREDITS)))
        kwargs.setdefault("allow_null", True)
        kwargs.setdefault(
            "help_text", f"Credit limit of one run at list rates. {CREDIT_UNIT_HELP}"
        )
        super().__init__(**kwargs)

    def run_validation(self, data: Any = serializers.empty) -> Decimal | None:
        value: Decimal | None = super().run_validation(data)
        if value is None or sends_dollar_credits(self.context.get("request")):
            return value
        return rescale_legacy_cent_cap(value)


class BuildEstimateSerializer(serializers.Serializer):
    """What building an environment usually costs this workspace, in credits."""

    available = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=("no_history", "billing_off", "unavailable"), allow_null=True
    )
    low = serializers.FloatField(allow_null=True, min_value=0)
    high = serializers.FloatField(allow_null=True, min_value=0)
    # How many past builds the range is from.
    basis_builds = serializers.IntegerField(min_value=0)


class SimulationRunPolicySerializer(serializers.Serializer):
    """Per-workspace simulation run credit policy."""

    # Workspace maximum credits per simulation run at list rates; null means no ceiling.
    max_run_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        allow_null=True,
        min_value=Decimal("0.01"),
        max_value=Decimal(str(MAX_RUN_CREDITS)),
    )
    updated_at = serializers.DateTimeField(allow_null=True)
    # Whether the current user can change the workspace run credit limit.
    can_edit = serializers.BooleanField()
    # Whether cloud billing is active in this deployment.
    billing_active = serializers.BooleanField()
    limited_runs = serializers.ListField(
        child=serializers.ChoiceField(choices=RUN_KINDS),
        help_text=(
            "The kinds of runs that the limit holds for: environment runs, and voice "
            "or text simulations outside an environment. A kind that is missing can "
            "start without a limit."
        ),
    )
    # Optional, so a web app built against this still accepts a server without it.
    build_estimate = BuildEstimateSerializer(required=False)


class SimulationRunPolicyWriteSerializer(StrictInputSerializer):
    """Request body for updating the workspace simulation run credit limit."""

    # Maximum credits per run at list rates; null removes the ceiling.
    max_run_credits = RunLimitCreditsField()
