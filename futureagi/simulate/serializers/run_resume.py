"""Serializers for a simulation run's resume state and history."""

from __future__ import annotations

from rest_framework import serializers


class RunResumeEntrySerializer(serializers.Serializer):
    """One recorded resume action on an interrupted simulation run."""

    at = serializers.DateTimeField(
        help_text="Timestamp when the run was resumed.",
    )
    by = serializers.UUIDField(
        allow_null=True,
        help_text="User ID who triggered the resume, or null when system-initiated.",
    )
    calls = serializers.IntegerField(
        min_value=0,
        help_text="Number of unfinished calls queued by this resume.",
    )


class RunResumeSerializer(serializers.Serializer):
    """Whether an interrupted run can resume in place and its prior resume history."""

    resumable = serializers.BooleanField(
        help_text="True when the run ended early with at least one unbilled unfinished trial.",
    )
    finished = serializers.IntegerField(
        allow_null=True,
        min_value=0,
        help_text="Count of finished trials that will not be re-run or re-charged; null unless resumable.",
    )
    unfinished = serializers.IntegerField(
        allow_null=True,
        min_value=0,
        help_text="Count of unfinished trials eligible to resume; null unless resumable.",
    )
    history = RunResumeEntrySerializer(
        many=True,
        help_text="Chronological history of prior resume actions on this run.",
    )
    retried_count = serializers.IntegerField(
        min_value=0,
        required=False,
        default=0,
        help_text="Count of trials retried in place across resumes on this run.",
    )
