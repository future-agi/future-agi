import re
from decimal import Decimal

from rest_framework import serializers

from simulate.credential_validation import (
    STORED_PREFIX_ERROR,
    has_encrypted_prefix,
    is_runner_reserved_environment,
)
from simulate.models.run_policy import MAX_RUN_CREDITS


class TestExecutionCancelSerializer(serializers.Serializer):
    """Used by the alternative /run-tests/{run_test_id}/cancel/ route only.
    The public POST /test-executions/{test_execution_id}/cancel/ takes no body."""

    run_test_id = serializers.UUIDField(required=False)


class CallExecutionRerunSerializer(serializers.Serializer):
    """Serializer for call execution rerun requests"""

    rerun_type = serializers.ChoiceField(
        choices=[
            ("eval_only", "Evaluation Only"),
            ("call_and_eval", "Call and Evaluation"),
        ],
        help_text="Type of rerun: evaluation only or call plus evaluation",
    )

    call_execution_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="List of specific call execution IDs to rerun",
    )

    select_all = serializers.BooleanField(
        default=False,
        help_text="Whether to rerun all call executions in the test execution",
    )
    unfinished_only = serializers.BooleanField(
        default=False,
        help_text=(
            "Resume an interrupted run: re-run only the calls that did not finish, as a "
            "new attempt of the same run. Takes no call ids and no select_all."
        ),
    )
    # Raise this run's credit limit before resuming; allowed only with unfinished_only.
    max_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        min_value=Decimal("0.01"),
        max_value=Decimal(str(MAX_RUN_CREDITS)),
        required=False,
        allow_null=True,
    )

    environment_values = serializers.DictField(
        child=serializers.CharField(
            max_length=65536, allow_blank=True, trim_whitespace=False
        ),
        required=False,
        default=dict,
        write_only=True,
        help_text=(
            "Fresh job-scoped environment for a repository-backed harness rerun. "
            "Values are forwarded to the sandbox and are not persisted."
        ),
    )

    def validate_environment_values(self, value):
        invalid = [
            str(name)
            for name, item in value.items()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(name))
            or "\x00" in item
            or is_runner_reserved_environment(str(name))
        ]
        if invalid:
            raise serializers.ValidationError(
                f"invalid environment variable names or values: {', '.join(invalid)}"
            )
        if (
            len(value) > 256
            or sum(
                len(str(name).encode()) + len(item.encode())
                for name, item in value.items()
            )
            > 262_144
        ):
            raise serializers.ValidationError(
                "uploaded rerun environment exceeds the 256 variable / 256 KiB limit"
            )
        if any(has_encrypted_prefix(item) for item in value.values()):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def validate(self, data):
        """Validate that either call_execution_ids or select_all is provided"""
        if data.get("unfinished_only"):
            if data.get("select_all") or data.get("call_execution_ids"):
                raise serializers.ValidationError(
                    "'unfinished_only' chooses the calls itself; send no call ids and no select_all"
                )
            if data.get("rerun_type") != "call_and_eval":
                raise serializers.ValidationError(
                    "'unfinished_only' runs the calls again, so it needs rerun_type 'call_and_eval'"
                )
            if data.get("environment_values"):
                raise serializers.ValidationError(
                    "'unfinished_only' resumes inside the same run, which takes no environment_values"
                )
            return data
        if not data.get("unfinished_only") and data.get("max_credits") is not None:
            raise serializers.ValidationError(
                {
                    "max_credits": "'max_credits' can only be provided with 'unfinished_only'"
                }
            )
        if not data.get("select_all") and not data.get("call_execution_ids"):
            raise serializers.ValidationError(
                "Either 'select_all' must be True or 'call_execution_ids' must be provided"
            )
        return data
