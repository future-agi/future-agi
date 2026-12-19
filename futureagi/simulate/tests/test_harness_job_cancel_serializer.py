"""Tests for public cancel serializer reason validation vs internal deadline reasons."""

from __future__ import annotations

import pytest

from simulate.serializers.harness_job import HarnessJobActionSerializer
from simulate.services.hosted_harness import validate_cancellation_reason


def test_cancel_serializer_accepts_user_canceled_and_default():
    explicit = HarnessJobActionSerializer(data={"reason": "user_canceled"})
    assert explicit.is_valid(), explicit.errors
    assert explicit.validated_data["reason"] == "user_canceled"

    omitted = HarnessJobActionSerializer(data={})
    assert omitted.is_valid(), omitted.errors
    assert omitted.validated_data["reason"] == "user_canceled"


@pytest.mark.parametrize(
    "reason",
    ["ttl_exceeded", "environment_deleted", "validation_timed_out", "unknown"],
)
def test_cancel_serializer_rejects_internal_or_unknown_reasons(reason):
    serializer = HarnessJobActionSerializer(data={"reason": reason})
    assert not serializer.is_valid()
    assert "reason" in serializer.errors


def test_internal_validate_cancellation_reason_still_accepts_ttl_exceeded():
    validate_cancellation_reason("ttl_exceeded")
    validate_cancellation_reason("user_canceled")
