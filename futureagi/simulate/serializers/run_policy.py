"""Serializers for the workspace per-run simulation credit policy API."""

from __future__ import annotations

from rest_framework import serializers

from simulate.models.run_policy import MAX_RUN_CREDITS
from tfc.utils.api_serializers import StrictInputSerializer


class SimulationRunPolicySerializer(serializers.Serializer):
    """Per-workspace simulation run credit policy."""

    max_run_credits = serializers.IntegerField(
        allow_null=True,
        min_value=1,
        max_value=MAX_RUN_CREDITS,
        help_text="Workspace maximum credits per simulation run at list rates; null means no ceiling.",
    )
    updated_at = serializers.DateTimeField(allow_null=True)
    can_edit = serializers.BooleanField(
        help_text="Whether the current user can change the workspace run credit limit."
    )
    billing_active = serializers.BooleanField(
        help_text="Whether cloud billing is active in this deployment."
    )


class SimulationRunPolicyWriteSerializer(StrictInputSerializer):
    """Request body for updating the workspace simulation run credit limit."""

    max_run_credits = serializers.IntegerField(
        min_value=1,
        max_value=MAX_RUN_CREDITS,
        allow_null=True,
        help_text="Maximum credits per run at list rates; null removes the ceiling.",
    )
