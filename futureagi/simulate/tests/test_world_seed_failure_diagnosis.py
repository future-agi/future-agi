"""Unit tests for world starting-data seed/import failure attribution and diagnosis."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from django.test import override_settings

from simulate.selectors.held_back import person_failure_message
from simulate.services.harness_build_diagnosis import diagnose_build_failure
from simulate.services.harness_failure_attribution import (
    Attribution,
    attribute,
    parse_world_seed_failure,
    public_failure_for_dict,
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


def test_seed_diagnosis_does_not_leak_raw_row_values():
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
