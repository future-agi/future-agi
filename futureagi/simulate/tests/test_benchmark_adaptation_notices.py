"""Unit tests for benchmark import unadapted tasks and grader substitution notices."""

from __future__ import annotations

from simulate.benchmark_adaptation_notices import (
    extract_benchmark_adaptation_notices,
)


def test_benchmark_import_adaptation_notices_default_to_empty_lists() -> None:
    unadapted, substitutions = extract_benchmark_adaptation_notices(
        expected_grader_kind="numeric_exact",
        parity={},
        env_manifest={},
        suite_manifest={},
        adaptation_result={},
        runtime_config={},
    )
    assert unadapted == []
    assert substitutions == []


def test_benchmark_import_reports_unadapted_tasks_and_strips_vendor_names() -> None:
    unadapted, substitutions = extract_benchmark_adaptation_notices(
        expected_grader_kind="pytest_exact",
        parity={
            "unadapted_tasks": [
                {
                    "task": "task-42",
                    "reason": "E2B runtime lacked GPU support for this task.",
                },
                {
                    "task_id": "task-42",
                    "reason": "Duplicate entry should be ignored.",
                },
                "task-99",
            ],
        },
        env_manifest={
            "dropped_tasks": [
                {
                    "scenario_key": "task-101",
                    "message": "Daytona image exceeded memory budget.",
                }
            ]
        },
    )
    assert unadapted == [
        {
            "task": "task-42",
            "reason": "sandbox runtime lacked GPU support for this task.",
        },
        {
            "task": "task-99",
            "reason": "Task could not be adapted for this runtime.",
        },
        {
            "task": "task-101",
            "reason": "sandbox image exceeded memory budget.",
        },
    ]
    assert substitutions == []


def test_benchmark_import_reports_explicit_and_implicit_grader_substitutions() -> None:
    unadapted, substitutions = extract_benchmark_adaptation_notices(
        expected_grader_kind="swe_bench_docker",
        parity={
            "grader_substitutions": [
                {
                    "original": "swe_bench_docker",
                    "used": "pytest_exact",
                    "reason": "E2B sandbox ran pytest harness instead of upstream container.",
                },
                {
                    "original": "swe_bench_docker",
                    "used": "swe_bench_docker",
                    "reason": "No-op should be omitted.",
                },
            ]
        },
        env_manifest={"grader_kind": "command_exit_zero"},
    )
    assert unadapted == []
    assert substitutions == [
        {
            "original": "swe_bench_docker",
            "used": "pytest_exact",
            "reason": "sandbox ran pytest harness instead of upstream container.",
        },
        {
            "original": "swe_bench_docker",
            "used": "command_exit_zero",
            "reason": "Used a compatible grader for this runtime.",
        },
    ]


def test_vendor_sanitization_handles_underscore_tokens_plurals_and_identifiers() -> (
    None
):
    unadapted, substitutions = extract_benchmark_adaptation_notices(
        expected_grader_kind="numeric_exact",
        parity={
            "unadapted_tasks": [
                {
                    "task_id": "e2b_template_task",
                    "reason": "E2B sandboxes failed to load daytona_workspace image.",
                }
            ],
            "grader_substitutions": [
                {
                    "original": "daytona_grader",
                    "used": "e2b_runner_grader",
                    "reason": "Switched off Daytona sandboxes for compatibility.",
                }
            ],
        },
    )
    assert unadapted == [
        {
            "task": "sandbox_template_task",
            "reason": "sandboxes failed to load sandbox_workspace image.",
        }
    ]
    assert substitutions == [
        {
            "original": "sandbox_grader",
            "used": "sandbox_runner_grader",
            "reason": "Switched off sandboxes for compatibility.",
        }
    ]


def test_recorded_expected_grader_prevents_false_substitution() -> None:
    unadapted, substitutions = extract_benchmark_adaptation_notices(
        expected_grader_kind="new_catalog_grader",
        env_manifest={
            "expected_grader_kind": "legacy_recorded_grader",
            "grader_kind": "legacy_recorded_grader",
        },
    )
    assert unadapted == []
    assert substitutions == []
