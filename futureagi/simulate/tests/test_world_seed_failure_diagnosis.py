"""Unit tests for world starting-data seed/import failure attribution and diagnosis."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from django.test import override_settings

from simulate.selectors.held_back import person_failure_message
from simulate.services.harness_build_diagnosis import (
    _CAUSE_DIAGNOSES,
    diagnose_build_failure,
)
from simulate.services.harness_failure_attribution import (
    _GUEST_V1_CAUSE_MAP,
    _PLATFORM_CAUSE_MAP,
    Attribution,
    GuestFailureRecord,
    attribute,
    parse_world_seed_failure,
    public_failure_for_dict,
    seed_decision,
    seed_preempted_by_cause,
)
from simulate.services.hosted_harness_gateway import _apply_failure_attribution


def test_seed_failed_with_table_column_and_reason_in_process_logs_names_them():
    failure = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "We couldn't run this agent version in its environment",
        "details": {
            "process_logs": (
                "ProcessRuntimeError: seed/seed_failed (world-db): "
                "value_shape_mismatch at orders.placed_at "
                "(reason=timestamp_value_invalid)"
            ),
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["attribution"] == Attribution.USER_ACTIONABLE
    assert pub["code"] == "world_seed_failed"
    assert pub["fields"] == {
        "table": "orders",
        "column": "placed_at",
        "seed_reason": "timestamp_value_invalid",
    }
    assert "orders.placed_at" in pub["message"]
    assert "isn't a timestamp" in pub["message"]
    assert "starting data" in pub["message"].lower()
    assert "start the agent on your own machine" not in pub["message"].lower()

    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        person_msg = person_failure_message(failure)
    assert "orders.placed_at" in person_msg
    assert "isn't a timestamp" in person_msg
    assert "start the agent on your own machine" not in person_msg.lower()

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["owner"] == "environment"
    assert diag["code"] == "world_seed_failed"
    assert diag["cause"] == "world_seed_failed"
    assert "orders.placed_at" in diag["message"]
    assert "isn't a timestamp" in diag["message"]
    assert "starting data" in diag["action_hint"].lower()
    assert "own machine" not in diag["action_hint"].lower()


def test_generic_world_import_failed_in_dict_process_logs_names_table_and_column():
    failure = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "environment validation failed",
        "details": {
            "process_logs": {
                "world-db": (
                    "generic_world_import_failed: "
                    "value_shape_mismatch at invoices.due_date "
                    "(reason=date_value_invalid)"
                ),
            },
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "world_seed_failed"
    assert "invoices.due_date" in pub["message"]
    assert "valid date" in pub["message"]

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["code"] == "world_seed_failed"
    assert "invoices.due_date" in diag["message"]
    assert "starting data" in diag["action_hint"].lower()


def test_seed_failed_without_known_reason_still_names_table_and_column():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "details": {
            "process_logs": "seed/seed_failed (world-db): failed at users.signup_at",
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "world_seed_failed"
    assert pub["fields"] == {"table": "users", "column": "signup_at"}
    assert "users.signup_at" in pub["message"]
    assert "starting data" in pub["message"].lower()


def test_seed_failed_without_table_or_column_uses_closed_starting_data_copy():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "details": {
            "harness_failure": {"process": "world-db", "code": "seed_failed"},
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "world_seed_failed"
    assert pub["fields"] == {}
    assert "starting data" in pub["message"].lower()
    assert "start the agent on your own machine" not in pub["message"].lower()


def test_unknown_failure_without_seed_details_keeps_generic_fallback():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "We couldn't run this agent version in its environment",
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
    assert pub["code"] == "internal_error"


def test_parse_world_seed_failure_ignores_untrusted_non_identifier_tokens():
    parsed = parse_world_seed_failure(
        "seed/seed_failed (world-db): at bad-table.col$name (reason=sk_live_secret)"
    )
    assert parsed == {}


def test_psql_syntax_error_still_diagnoses_as_agent_code_postgresql():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "message": (
            "ProcessRuntimeError: seed/seed_failed (world-db): "
            'psql:source-schema.sql:57: ERROR: syntax error at or near "AUTOINCREMENT"'
        ),
    }

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["owner"] == "agent_code"
    assert diag["code"] != "world_seed_failed"
    assert "postgresql" in diag["message"].lower()

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] != "world_seed_failed"
    assert "starting data" not in pub["message"].lower()


def test_platform_owned_canonical_seed_fingerprint_stays_platform_internal():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "message": (
            "Hosted authoring runtime validation failed: "
            "seed/seed_failed (world-db): "
            "canonical World IR could not be compiled or applied: "
            "source_model_fingerprint_mismatch"
        ),
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
    assert pub["code"] == "internal_error"
    assert "retrying usually works" in pub["message"].lower()
    assert "starting data" not in pub["message"].lower()

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["code"] != "world_seed_failed"
    assert "starting data" not in diag["message"].lower()


def test_raw_seed_failed_code_matches_in_both_attribution_and_diagnosis():
    verdict = attribute(
        exit_code=78,
        platform_cause=None,
        guest=None,
        preflight_reason=None,
        code="seed_failed",
    )
    assert verdict.attribution == Attribution.USER_ACTIONABLE
    assert verdict.code == "world_seed_failed"
    assert verdict.fields == {}

    failure = {"code": "seed_failed"}
    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["attribution"] == Attribution.USER_ACTIONABLE
    assert pub["code"] == "world_seed_failed"

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["owner"] == "environment"
    assert diag["code"] == "world_seed_failed"


def test_known_cause_not_preempted_and_stray_agent_output_ignored():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "agent_exited_before_ready",
        "message": "Agent exited before ready",
        "details": {
            "process_logs": (
                "ProcessRuntimeError: seed/seed_failed (world-db): "
                "value_shape_mismatch at orders.placed_at "
                "(reason=timestamp_value_invalid)"
            ),
        },
    }

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["cause"] == "agent_exited_before_ready"
    assert diag["code"] != "world_seed_failed"

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "agent_crashed_on_start"

    non_ending_and_agent_output = (
        "runtime validation: repair: ProcessRuntimeError: "
        "seed/seed_failed (world-db): value_shape_mismatch at old.col\n"
        "runtime validation: runtime: ProcessRuntimeError: "
        "agent/agent_exited_before_ready (agent): exited 1; last output:\n"
        "ProcessRuntimeError: seed/seed_failed (world-db): "
        "value_shape_mismatch at fake.col (reason=timestamp_value_invalid)"
    )
    assert parse_world_seed_failure(non_ending_and_agent_output) is None

    stray_prefix_logs = (
        "INFO failed at wrong.col (reason=date_value_invalid)\n"
        "ProcessRuntimeError: seed/seed_failed (world-db): import failed"
    )
    assert parse_world_seed_failure(stray_prefix_logs) == {}


def test_apply_failure_attribution_reads_process_logs_seed_failure():
    attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": "We couldn't run this agent version in its environment",
            "details": {
                "process_logs": (
                    "ProcessRuntimeError: seed/seed_failed (world-db): "
                    "value_shape_mismatch at orders.placed_at "
                    "(reason=timestamp_value_invalid)"
                ),
            },
        },
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )

    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        verdict, updated = _apply_failure_attribution(attempt, exit_code=78)

    assert verdict is not None
    assert "failure_attribution" in updated
    assert verdict.attribution == Attribution.USER_ACTIONABLE
    assert verdict.code == "world_seed_failed"
    assert attempt.failure_attribution == Attribution.USER_ACTIONABLE
    assert attempt.terminal_failure["public_code"] == "world_seed_failed"
    assert attempt.terminal_failure["public_fields"] == {
        "table": "orders",
        "column": "placed_at",
        "seed_reason": "timestamp_value_invalid",
    }

    pub = public_failure_for_dict(attempt.terminal_failure, attempt=attempt)
    assert pub is not None
    assert pub["attribution"] == Attribution.USER_ACTIONABLE
    assert pub["code"] == "world_seed_failed"
    assert "orders.placed_at" in pub["message"]


def test_seed_diagnosis_omits_raw_row_values():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "details": {
            "process_logs": (
                "ProcessRuntimeError: seed/seed_failed (world-db): "
                "value_shape_mismatch at customers.email "
                "(reason=duplicate_key) DETAIL: Key (email)=(alice@example.com)"
            ),
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "world_seed_failed"
    assert "customers.email" in pub["message"]
    assert "alice@example.com" not in pub["message"]

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["code"] == "world_seed_failed"
    assert "customers.email" in diag["message"]
    assert "alice@example.com" not in diag["message"]
    assert diag["evidence_excerpt"] is None


def test_seed_preempted_by_cause_parity_across_all_known_causes():
    known_causes = sorted(
        set(_CAUSE_DIAGNOSES) | set(_PLATFORM_CAUSE_MAP) | set(_GUEST_V1_CAUSE_MAP)
    )
    assert known_causes
    assert seed_preempted_by_cause("unknown") is False
    assert seed_preempted_by_cause(None) is False
    repair_guest = GuestFailureRecord(cause="unknown", reason_code="repair_exhausted")
    assert seed_preempted_by_cause(None, repair_guest) is False
    tool_guest = GuestFailureRecord(cause="unknown", reason_code="tool_not_bound")
    assert seed_preempted_by_cause(None, tool_guest) is True

    for cause in known_causes:
        assert seed_preempted_by_cause(cause) is True
        failure = {
            "code": "authoring_runtime_validation_failed",
            "cause": cause,
            "message": "validation failed",
            "details": {
                "process_logs": (
                    "ProcessRuntimeError: seed/seed_failed (world-db): "
                    "value_shape_mismatch at orders.placed_at "
                    "(reason=timestamp_value_invalid)"
                ),
            },
        }
        pub = public_failure_for_dict(failure)
        assert pub is not None
        assert pub["code"] != "world_seed_failed", cause

        diag = diagnose_build_failure(failure)
        assert diag is not None
        assert diag["code"] != "world_seed_failed", cause
        assert diag["cause"] != "world_seed_failed", cause


def test_attribute_and_diagnose_share_ordered_text_parsing_across_split_logs():
    seed_line = (
        "ProcessRuntimeError: seed/seed_failed (world-db): "
        "value_shape_mismatch at orders.placed_at "
        "(reason=timestamp_value_invalid)"
    )
    other_line = "ProcessRuntimeError: build/build_failed (agent): exit 1"
    ending_agent_line = (
        "runtime validation: runtime: ProcessRuntimeError: "
        "agent/agent_exited_before_ready (agent): exited 1"
    )

    other_then_seed = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "validation failed",
        "details": {
            "process_logs": other_line,
            "guest_log_tail": seed_line,
        },
    }
    pub_other_then_seed = public_failure_for_dict(other_then_seed)
    diag_other_then_seed = diagnose_build_failure(other_then_seed)
    assert pub_other_then_seed is not None
    assert diag_other_then_seed is not None
    assert pub_other_then_seed["code"] != "world_seed_failed"
    assert diag_other_then_seed["code"] != "world_seed_failed"

    seed_then_other = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "validation failed",
        "details": {
            "process_logs": seed_line,
            "guest_log_tail": ending_agent_line,
        },
    }
    pub_seed_then_other = public_failure_for_dict(seed_then_other)
    diag_seed_then_other = diagnose_build_failure(seed_then_other)
    assert pub_seed_then_other is not None
    assert diag_seed_then_other is not None
    assert pub_seed_then_other["code"] != "world_seed_failed"
    assert diag_seed_then_other["code"] != "world_seed_failed"

    from_harness_failure_message = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "message": "validation failed",
        "details": {
            "harness_failure": {
                "message": seed_line,
            },
        },
    }
    pub_hf = public_failure_for_dict(from_harness_failure_message)
    diag_hf = diagnose_build_failure(from_harness_failure_message)
    assert pub_hf is not None
    assert diag_hf is not None
    assert pub_hf["code"] == "world_seed_failed"
    assert diag_hf["code"] == "world_seed_failed"
    assert "orders.placed_at" in pub_hf["message"]
    assert "orders.placed_at" in diag_hf["message"]


def test_apply_failure_attribution_forwards_harness_failure_seed_code():
    attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": "We couldn't run this agent version in its environment",
            "details": {
                "harness_failure": {
                    "process": "world-db",
                    "code": "seed_failed",
                    "message": (
                        "value_shape_mismatch at orders.placed_at "
                        "(reason=timestamp_value_invalid)"
                    ),
                },
            },
        },
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )

    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        verdict, updated = _apply_failure_attribution(attempt, exit_code=78)

    assert verdict is not None
    assert "failure_attribution" in updated
    assert verdict.attribution == Attribution.USER_ACTIONABLE
    assert verdict.code == "world_seed_failed"
    assert verdict.fields == {
        "table": "orders",
        "column": "placed_at",
        "seed_reason": "timestamp_value_invalid",
    }
    assert attempt.terminal_failure["public_code"] == "world_seed_failed"
    assert attempt.terminal_failure["public_fields"] == verdict.fields


def test_apply_failure_attribution_forwards_raw_seed_code():
    bare_attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={"code": "seed_failed"},
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )
    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        bare_verdict, _ = _apply_failure_attribution(bare_attempt, exit_code=78)

    assert bare_verdict is not None
    assert bare_verdict.attribution == Attribution.USER_ACTIONABLE
    assert bare_verdict.code == "world_seed_failed"
    assert bare_verdict.fields == {}
    assert bare_attempt.terminal_failure["public_code"] == "world_seed_failed"

    logged_attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={
            "domain": "environment",
            "code": "generic_world_import_failed",
            "details": {
                "process_logs": (
                    "generic_world_import_failed: "
                    "value_shape_mismatch at invoices.due_date "
                    "(reason=date_value_invalid)"
                ),
            },
        },
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )
    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        logged_verdict, _ = _apply_failure_attribution(logged_attempt, exit_code=78)

    assert logged_verdict is not None
    assert logged_verdict.attribution == Attribution.USER_ACTIONABLE
    assert logged_verdict.code == "world_seed_failed"
    assert logged_verdict.fields == {
        "table": "invoices",
        "column": "due_date",
        "seed_reason": "date_value_invalid",
    }
    assert logged_attempt.terminal_failure["public_code"] == "world_seed_failed"
    assert logged_attempt.terminal_failure["public_fields"] == logged_verdict.fields


def test_stray_slash_colon_output_does_not_mask_seed_failure():
    failure = {
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "details": {
            "process_logs": (
                "ProcessRuntimeError: seed/seed_failed (world-db): "
                "value_shape_mismatch at orders.placed_at "
                "(reason=timestamp_value_invalid)\n"
                "content/type: application/json\n"
                "INFO: app/main: cleanup complete"
            ),
        },
    }

    pub = public_failure_for_dict(failure)
    assert pub is not None
    assert pub["code"] == "world_seed_failed"
    assert "orders.placed_at" in pub["message"]

    diag = diagnose_build_failure(failure)
    assert diag is not None
    assert diag["code"] == "world_seed_failed"
    assert "orders.placed_at" in diag["message"]


_SEED_LINE = (
    "ProcessRuntimeError: seed/seed_failed (world-db): "
    "value_shape_mismatch at orders.placed_at "
    "(reason=timestamp_value_invalid)"
)
_SEED_FIELDS = {
    "table": "orders",
    "column": "placed_at",
    "seed_reason": "timestamp_value_invalid",
}


@pytest.mark.parametrize(
    (
        "case_id",
        "failure",
        "exit_code",
        "guest",
        "expected_seed",
        "expected_fields",
        "expected_public_code",
    ),
    [
        (
            "valid_process_logs_seed",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "We couldn't run this agent version in its environment",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            None,
            True,
            _SEED_FIELDS,
            "world_seed_failed",
        ),
        (
            "valid_dict_process_logs_generic_import",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "environment validation failed",
                "details": {
                    "process_logs": {
                        "world-db": (
                            "generic_world_import_failed: "
                            "value_shape_mismatch at invoices.due_date "
                            "(reason=date_value_invalid)"
                        ),
                    },
                },
            },
            78,
            None,
            True,
            {
                "table": "invoices",
                "column": "due_date",
                "seed_reason": "date_value_invalid",
            },
            "world_seed_failed",
        ),
        (
            "valid_raw_seed_failed_code",
            {"code": "seed_failed"},
            78,
            None,
            True,
            {},
            "world_seed_failed",
        ),
        (
            "valid_harness_failure_seed_code",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {
                    "harness_failure": {
                        "process": "world-db",
                        "code": "seed_failed",
                        "message": (
                            "value_shape_mismatch at orders.placed_at "
                            "(reason=timestamp_value_invalid)"
                        ),
                    },
                },
            },
            78,
            None,
            True,
            _SEED_FIELDS,
            "world_seed_failed",
        ),
        (
            "valid_repair_exhausted_does_not_preempt",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="unknown", reason_code="repair_exhausted"),
            True,
            _SEED_FIELDS,
            "world_seed_failed",
        ),
        (
            "code_gate_authoring_failed_excluded",
            {
                "domain": "environment",
                "stage": "generating_environment",
                "code": "authoring_failed",
                "message": "Authoring failed",
                "details": {"process_logs": _SEED_LINE},
            },
            1,
            None,
            False,
            {},
            "internal_error",
        ),
        (
            "code_gate_guest_crashed_excluded",
            {
                "domain": "infrastructure",
                "stage": "running",
                "code": "guest_crashed",
                "message": "guest entrypoint exited 1",
                "details": {"process_logs": _SEED_LINE},
            },
            1,
            None,
            False,
            {},
            "internal_error",
        ),
        (
            "split_logs_other_terminal_then_seed",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "validation failed",
                "details": {
                    "process_logs": (
                        "ProcessRuntimeError: build/build_failed (agent): exit 1"
                    ),
                    "guest_log_tail": _SEED_LINE,
                },
            },
            78,
            None,
            False,
            {},
            None,
        ),
        (
            "split_logs_seed_then_ending_agent",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "validation failed",
                "details": {
                    "process_logs": _SEED_LINE,
                    "guest_log_tail": (
                        "runtime validation: runtime: ProcessRuntimeError: "
                        "agent/agent_exited_before_ready (agent): exited 1"
                    ),
                },
            },
            78,
            None,
            False,
            {},
            None,
        ),
        (
            "provider_config_message_key_rejected_precedence",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "Incorrect API key provided",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            None,
            False,
            {},
            "credentials_rejected",
        ),
        (
            "provider_config_capability_ambiguous_precedence",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": (
                    "provider_import_public_capability_ambiguous: found [a.py, b.py]"
                ),
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            None,
            False,
            {},
            "entrypoint_ambiguous",
        ),
        (
            "provider_config_log_tail_endpoint_404_precedence",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "validation failed",
                "details": {
                    "process_logs": _SEED_LINE,
                    "guest_log_tail": (
                        "RuntimeValidationError: RuntimeError: "
                        "submitted command exited 1: "
                        "stderr: OpenAIModelNotFoundError: "
                        "Error code: 404 - Unknown endpoint: /chat/completions"
                    ),
                },
            },
            78,
            None,
            False,
            {},
            "provider_endpoint_invalid",
        ),
        (
            "guest_reason_code_preempts_and_persists",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="unknown", reason_code="tool_not_bound"),
            False,
            {},
            "tool_not_bound",
        ),
        (
            "guest_pi_reason_code_preempts_and_persists",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="unknown", reason_code="build_cache_unavailable"),
            False,
            {},
            "internal_error",
        ),
        (
            "guest_v1_cause_outside_failure_causes_preempts_and_persists",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="cua_endpoint_unreachable"),
            False,
            {},
            "cua_endpoint_unreachable",
        ),
        (
            "guest_v1_surface_mismatch_preempts_and_persists",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="desktop_environment_required"),
            False,
            {},
            "surface_mismatch",
        ),
        (
            "harness_owned_process_preempts",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {
                    "harness_failure": {
                        "process": "tool-proxy",
                        "code": "spawn_failed",
                    },
                    "process_logs": _SEED_LINE,
                },
            },
            78,
            None,
            False,
            {},
            "internal_error",
        ),
        (
            "psql_schema_error_excluded",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": (
                    "ProcessRuntimeError: seed/seed_failed (world-db): "
                    "psql:source-schema.sql:57: ERROR: "
                    'syntax error at or near "AUTOINCREMENT"'
                ),
            },
            78,
            None,
            False,
            {},
            None,
        ),
        (
            "canonical_seed_fingerprint_excluded",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": (
                    "Hosted authoring runtime validation failed: "
                    "seed/seed_failed (world-db): "
                    "canonical World IR could not be compiled or applied: "
                    "source_model_fingerprint_mismatch"
                ),
            },
            78,
            None,
            False,
            {},
            "internal_error",
        ),
        (
            "known_failure_cause_preempts",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "agent_exited_before_ready",
                "details": {"process_logs": _SEED_LINE},
            },
            78,
            GuestFailureRecord(cause="agent_exited_before_ready"),
            False,
            {},
            "agent_crashed_on_start",
        ),
        (
            "exit_code_2_refusal_excluded",
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "seed_failed",
                "cause": "unknown",
                "details": {"process_logs": _SEED_LINE},
            },
            2,
            None,
            False,
            {},
            "internal_error",
        ),
    ],
)
def test_seed_decision_parity_across_gateway_attribution_and_diagnosis(
    case_id: str,
    failure: dict[str, Any],
    exit_code: int,
    guest: GuestFailureRecord | None,
    expected_seed: bool,
    expected_fields: dict[str, str],
    expected_public_code: str | None,
):
    attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure=copy.deepcopy(failure),
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )

    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        verdict, _ = _apply_failure_attribution(
            attempt, exit_code=exit_code, guest=guest
        )

    assert verdict is not None, case_id
    assert (verdict.code == "world_seed_failed") is expected_seed, case_id
    assert (
        attempt.terminal_failure["public_code"] == "world_seed_failed"
    ) is expected_seed, case_id
    if expected_public_code is not None:
        assert verdict.code == expected_public_code, case_id
        assert attempt.terminal_failure["public_code"] == expected_public_code, case_id

    pub_with_attempt = public_failure_for_dict(
        attempt.terminal_failure, attempt=attempt
    )
    assert pub_with_attempt is not None, case_id
    assert (pub_with_attempt["code"] == "world_seed_failed") is expected_seed, case_id

    pub_standalone = public_failure_for_dict(attempt.terminal_failure)
    assert pub_standalone is not None, case_id
    assert (pub_standalone["code"] == "world_seed_failed") is expected_seed, case_id
    if expected_public_code is not None:
        assert pub_with_attempt["code"] == expected_public_code, case_id
        assert pub_standalone["code"] == expected_public_code, case_id

    diag = diagnose_build_failure(attempt.terminal_failure)
    assert diag is not None, case_id
    assert (diag["code"] == "world_seed_failed") is expected_seed, case_id
    assert (diag["cause"] == "world_seed_failed") is expected_seed, case_id

    decided = seed_decision(attempt.terminal_failure)
    assert (decided is not None) is expected_seed, case_id
    if expected_seed:
        assert verdict.fields == expected_fields, case_id
        assert decided == expected_fields, case_id


def test_gateway_persists_preempting_guest_metadata_without_widening_cause():
    v1_attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {"process_logs": _SEED_LINE},
        },
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )
    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        verdict, _ = _apply_failure_attribution(
            v1_attempt,
            exit_code=78,
            guest=GuestFailureRecord(cause="cua_endpoint_unreachable"),
        )
    assert verdict is not None
    assert verdict.code == "cua_endpoint_unreachable"
    assert v1_attempt.terminal_failure["cause"] == "unknown"
    assert v1_attempt.terminal_failure["guest_cause"] == "cua_endpoint_unreachable"
    diag = diagnose_build_failure(v1_attempt.terminal_failure)
    assert diag is not None
    assert diag["code"] != "world_seed_failed"

    v2_attempt: Any = SimpleNamespace(
        state="failed",
        terminal_failure={
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {"process_logs": _SEED_LINE},
        },
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
    )
    with override_settings(HARNESS_FAILURE_ATTRIBUTION_ENABLED=True):
        v2_verdict, _ = _apply_failure_attribution(
            v2_attempt,
            exit_code=78,
            guest=GuestFailureRecord(cause="unknown", reason_code="tool_not_bound"),
        )
    assert v2_verdict is not None
    assert v2_verdict.code == "tool_not_bound"
    assert v2_attempt.terminal_failure["reason_code"] == "tool_not_bound"
    v2_diag = diagnose_build_failure(v2_attempt.terminal_failure)
    assert v2_diag is not None
    assert v2_diag["code"] != "world_seed_failed"


def test_attribute_has_no_legacy_joined_log_seed_fallback():
    verdict = attribute(
        exit_code=78,
        platform_cause=None,
        guest=None,
        preflight_reason=None,
        message="validation failed",
        log_tail=_SEED_LINE,
    )
    assert verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert verdict.code == "internal_error"


def test_diagnose_honours_stored_non_seed_public_code_without_exit_code():
    preexisting_exit_2_row = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "seed_failed",
        "cause": "unknown",
        "public_code": "internal_error",
        "details": {"process_logs": _SEED_LINE},
    }
    diag = diagnose_build_failure(preexisting_exit_2_row)
    assert diag is not None
    assert diag["code"] != "world_seed_failed"
    assert diag["cause"] != "world_seed_failed"
    assert "starting data" not in diag["message"].lower()
    assert "starting data" not in diag["action_hint"].lower()

    gated_row = {
        "domain": "environment",
        "stage": "generating_environment",
        "code": "authoring_failed",
        "public_code": "world_seed_failed",
        "details": {"process_logs": _SEED_LINE},
    }
    gated_diag = diagnose_build_failure(gated_row)
    assert gated_diag is not None
    assert gated_diag["code"] != "world_seed_failed"
    assert gated_diag["cause"] != "world_seed_failed"
