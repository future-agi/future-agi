"""Unit tests for world starting-data seed/import failure attribution and diagnosis."""

from __future__ import annotations

from django.test import override_settings

from simulate.selectors.held_back import person_failure_message
from simulate.services.harness_build_diagnosis import diagnose_build_failure
from simulate.services.harness_failure_attribution import (
    Attribution,
    parse_world_seed_failure,
    public_failure_for_dict,
)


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
    assert "postgresql" in diag["message"].lower()
