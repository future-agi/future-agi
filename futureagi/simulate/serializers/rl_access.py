"""Serializers for the RL access screen API (`GET /simulate/api/rl-access/{environment_id}/`)."""

from __future__ import annotations

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField


class RlAccessTrainerKeySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    api_key = serializers.CharField()
    scope = serializers.ChoiceField(choices=("environment", "workspace"))
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField(allow_null=True)


class RlAccessLockSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    label = serializers.CharField(  # type: ignore[assignment]
        required=False, allow_blank=True, allow_null=True
    )
    locked_at = serializers.DateTimeField()
    stale = serializers.BooleanField()
    changed_at = serializers.DateTimeField(allow_null=True)
    train_tasks = serializers.IntegerField()
    test_tasks = serializers.IntegerField()
    servable_train_tasks = serializers.IntegerField()
    unserved_count = serializers.IntegerField()
    served_to_trainers = serializers.BooleanField()
    env_name = serializers.CharField(allow_null=True, required=False)
    model_env_name = serializers.CharField(allow_null=True, required=False)
    base_url = serializers.CharField()
    reward_version = serializers.CharField(required=False, allow_null=True)


class RlAccessSessionSerializer(serializers.Serializer):
    kind = serializers.CharField(required=False)
    run_id = serializers.CharField(required=False, allow_null=True)
    episode_id = serializers.CharField(required=False, allow_null=True)
    # "Train my model" episodes have no trainer session, so theirs is null.
    session_id = serializers.CharField(allow_null=True)
    task = serializers.CharField(required=False, allow_null=True)
    split = serializers.CharField(required=False)
    release = serializers.JSONField(required=False, allow_null=True)
    reward_version = serializers.CharField(required=False, allow_null=True)
    weighted_reward_definition = serializers.CharField(required=False, allow_null=True)
    grading = serializers.JSONField(required=False, allow_null=True)
    status = serializers.CharField(required=False, allow_null=True)
    ended = serializers.CharField(required=False, allow_null=True)
    reward = serializers.FloatField(required=False, allow_null=True)
    scored = serializers.BooleanField(required=False)
    cancel_reason = serializers.CharField(required=False, allow_null=True)
    training_run = serializers.CharField(required=False, allow_null=True)
    round = serializers.IntegerField(required=False, allow_null=True)
    checkpoint = serializers.CharField(required=False, allow_null=True)
    opened_at = serializers.CharField(required=False, allow_null=True)
    finished_at = serializers.CharField(required=False, allow_null=True)
    ended_at = serializers.CharField(required=False, allow_null=True)


class RlAccessResponseSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField()
    locked = serializers.BooleanField()
    lock = RlAccessLockSerializer(allow_null=True)
    surface = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False, allow_null=True
    )
    trainer_key = RlAccessTrainerKeySerializer(allow_null=True)
    rl_available = serializers.BooleanField(
        help_text="Whether trainer sessions can run (voice, CUA, unlocked, and built-lock bundle refusals). Hosted runs are not gated by this."
    )
    reason = serializers.CharField(allow_null=True)
    unavailable_reason = serializers.ChoiceField(
        choices=(
            "voice",
            "live_site",
            "cua_uncertified",
            "not_locked",
            "not_built",
            "compose_unsupported",
            "other",
        ),
        allow_null=True,
        help_text="The code of ``reason``; null when rl_available is true. ``other`` is a refusal with no code of its own: show ``reason``.",
    )
    sessions = RlAccessSessionSerializer(many=True)


class RlAccessErrorSerializer(serializers.Serializer):
    error = serializers.CharField()
    message = serializers.CharField()
    retryable = serializers.BooleanField(required=False)
