"""Tests for hosted_run_problems(), manage.py check_hosted_runs, and lifetime refusal hints."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from rest_framework import serializers

from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services.hosted_harness import (
    HostedHarnessError,
    _validate_provider_runtime,
)
from simulate.services.hosted_sandbox.factory import hosted_run_problems

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def healthy_e2b_settings(settings, monkeypatch):
    for env_name in (
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_HOSTED_AGENTCC_BASE_URL",
    ):
        monkeypatch.delenv(env_name, raising=False)

    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.E2B_API_KEY = "e2b-test-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-123"
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_AUTHORING_TIMEOUT = 3900
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.HARNESS_RESOURCE_PROFILES = []
    settings.HARNESS_PUBLIC_BASE_URL = "https://api.example.com"
    settings.ALK_HOSTED_SOURCE_OVERLAY = ""
    settings.AGENTCC_BASE_URL = ""
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-gateway-key")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.com")
    return settings


@pytest.fixture
def healthy_daytona_settings(healthy_e2b_settings):
    healthy_e2b_settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    healthy_e2b_settings.E2B_API_KEY = ""
    healthy_e2b_settings.ALK_E2B_TEMPLATE_REFERENCE = ""
    healthy_e2b_settings.ALK_E2B_TEMPLATE_BUILD_ID = ""
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 0
    healthy_e2b_settings.DAYTONA_API_KEY = "daytona-test-key"
    healthy_e2b_settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    healthy_e2b_settings.ALK_DAYTONA_DOCKERFILE = ""
    return healthy_e2b_settings


def test_healthy_e2b_configuration_has_no_problems(healthy_e2b_settings):
    assert hosted_run_problems() == []


def test_healthy_daytona_configuration_has_no_problems(healthy_daytona_settings):
    assert hosted_run_problems() == []


def test_daytona_accepts_dockerfile_without_snapshot(healthy_daytona_settings):
    healthy_daytona_settings.ALK_DAYTONA_SNAPSHOT = ""
    healthy_daytona_settings.ALK_DAYTONA_DOCKERFILE = "/hosted/Dockerfile"

    assert hosted_run_problems() == []


def test_daytona_reports_missing_key_and_runtime(healthy_daytona_settings):
    healthy_daytona_settings.DAYTONA_API_KEY = ""
    healthy_daytona_settings.ALK_DAYTONA_SNAPSHOT = ""
    healthy_daytona_settings.ALK_DAYTONA_DOCKERFILE = ""

    problems = hosted_run_problems()

    assert any("DAYTONA_API_KEY" in problem for problem in problems)
    assert any(
        "ALK_DAYTONA_SNAPSHOT" in problem and "ALK_DAYTONA_DOCKERFILE" in problem
        for problem in problems
    )


@pytest.mark.parametrize("provider", ["", "   ", "unknown", "boxd"])
def test_unsupported_hosted_sandbox_provider_is_reported(
    healthy_e2b_settings, provider
):
    healthy_e2b_settings.HOSTED_SANDBOX_PROVIDER = provider
    healthy_e2b_settings.ALK_HOSTED_SOURCE_OVERLAY = "/tmp/local-alk"

    problems = hosted_run_problems()

    assert any("HOSTED_SANDBOX_PROVIDER" in problem for problem in problems)
    assert any("ALK_HOSTED_SOURCE_OVERLAY" in problem for problem in problems)


def test_missing_e2b_api_key_is_reported(healthy_e2b_settings):
    healthy_e2b_settings.E2B_API_KEY = "   "

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "E2B_API_KEY" in problems[0]


@pytest.mark.parametrize(
    "template_reference",
    [
        "",
        "alk-hosted-e2b",
        ":build-123",
        "alk-hosted-e2b:",
        "org:alk-hosted-e2b:build-123",
        "alk hosted:build-123",
    ],
)
def test_invalid_e2b_template_reference_is_reported(
    healthy_e2b_settings, template_reference
):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_REFERENCE = template_reference

    problems = hosted_run_problems()

    assert any("ALK_E2B_TEMPLATE_REFERENCE" in problem for problem in problems)


def test_e2b_template_reference_with_org_prefix_is_accepted(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_REFERENCE = "futureagi/base:build-999"
    healthy_e2b_settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-999"

    assert hosted_run_problems() == []


def test_missing_e2b_template_build_id_is_reported(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_BUILD_ID = ""

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_TEMPLATE_BUILD_ID" in problems[0]


def test_mismatched_e2b_template_build_id_is_reported(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted-e2b:build-123"
    healthy_e2b_settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-456"

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_TEMPLATE_BUILD_ID" in problems[0]
    assert "ALK_E2B_TEMPLATE_REFERENCE" in problems[0]


@pytest.mark.parametrize("disk_gb", [0, -10, None, "", "not-a-number", True])
def test_invalid_e2b_template_disk_gb_is_reported(healthy_e2b_settings, disk_gb):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_DISK_GB = disk_gb

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_TEMPLATE_DISK_GB" in problems[0]


def test_e2b_template_disk_mismatch_against_resource_profile_is_reported(
    healthy_e2b_settings,
):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    healthy_e2b_settings.HARNESS_RESOURCE_PROFILES = [
        {
            "name": "e2b-template",
            "snapshot_name": "alk-hosted-e2b:build-123",
            "snapshot_digest": "build-123",
            "cpu_units": 4,
            "memory_mb": 8192,
            "disk_gb": 20,
            "max_parallelism": 2,
        }
    ]

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_TEMPLATE_DISK_GB" in problems[0]


def test_e2b_template_disk_matching_resource_profile_is_accepted(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_TEMPLATE_DISK_GB = 20
    healthy_e2b_settings.HARNESS_RESOURCE_PROFILES = [
        {
            "name": "e2b-template",
            "snapshot_name": "alk-hosted-e2b:build-123",
            "snapshot_digest": "build-123",
            "cpu_units": 4,
            "memory_mb": 8192,
            "disk_gb": 20,
            "max_parallelism": 2,
        }
    ]

    assert hosted_run_problems() == []


@pytest.mark.parametrize("max_ttl_seconds", [0, -1, None, "", "bad", False])
def test_non_positive_or_malformed_e2b_max_ttl_is_reported(
    healthy_e2b_settings, max_ttl_seconds
):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = max_ttl_seconds

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_MAX_TTL_SECONDS" in problems[0]


def test_e2b_max_ttl_below_authoring_and_sandbox_lifetimes_is_reported(
    healthy_e2b_settings,
):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 4000
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_TIMEOUT = 4300
    healthy_e2b_settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200

    problems = hosted_run_problems()

    assert any(
        "ALK_E2B_MAX_TTL_SECONDS" in problem
        and "ALK_HOSTED_AUTHORING_TIMEOUT" in problem
        for problem in problems
    )
    assert any(
        "ALK_E2B_MAX_TTL_SECONDS" in problem
        and "ALK_HOSTED_SANDBOX_TTL_SECONDS" in problem
        for problem in problems
    )
    assert any(
        "ALK_E2B_MAX_TTL_SECONDS" in problem
        and "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS" in problem
        for problem in problems
    )


def test_e2b_max_ttl_without_execution_margin_is_reported(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3500
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_TIMEOUT = 3600
    healthy_e2b_settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 3600

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_E2B_MAX_TTL_SECONDS" in problems[0]
    assert "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS" in problems[0]


def test_e2b_max_ttl_at_resolved_one_hour_boundary_is_accepted(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 1650
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_TIMEOUT = 1950
    healthy_e2b_settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 3600

    assert hosted_run_problems() == []


def test_malformed_hosted_lifetimes_are_reported_without_raising(healthy_e2b_settings):
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_TIMEOUT = "bad"
    healthy_e2b_settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = -5
    healthy_e2b_settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = "bad"

    problems = hosted_run_problems()

    assert any("ALK_HOSTED_AUTHORING_TIMEOUT" in problem for problem in problems)
    assert any("ALK_HOSTED_SANDBOX_TTL_SECONDS" in problem for problem in problems)
    assert any(
        "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS" in problem for problem in problems
    )


def test_missing_agentcc_harness_api_key_does_not_fall_back_to_internal_key(
    healthy_e2b_settings, monkeypatch
):
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-only-key")

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "AGENTCC_HARNESS_API_KEY" in problems[0]


def test_missing_and_malformed_agentcc_base_url_are_reported(
    healthy_e2b_settings, monkeypatch
):
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)
    healthy_e2b_settings.AGENTCC_BASE_URL = ""

    missing_problems = hosted_run_problems()
    assert len(missing_problems) == 1
    assert "AGENTCC_BASE_URL" in missing_problems[0]

    monkeypatch.setenv("AGENTCC_BASE_URL", "not-a-url")
    malformed_problems = hosted_run_problems()
    assert len(malformed_problems) == 1
    assert "AGENTCC_BASE_URL" in malformed_problems[0]


def test_alk_hosted_agentcc_base_url_satisfies_agentcc_base_url(
    healthy_e2b_settings, monkeypatch
):
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)
    healthy_e2b_settings.AGENTCC_BASE_URL = ""
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_BASE_URL", "https://sandbox-gw.example.com")

    assert hosted_run_problems() == []


@pytest.mark.parametrize(
    "public_base_url",
    [
        "",
        "http://api.example.com",
        "https://localhost",
        "https://localhost:8000",
        "https://sub.localhost",
        "https://127.0.0.1",
        "https://127.0.0.1:8000",
        "https://[::1]:8000",
        "https://0.0.0.0",
        "https://10.0.0.5",
        "https://192.168.1.10",
        "https://backend",
        "https://host.docker.internal",
        "https://[::1",
        "https://api.example.com:badport",
        "https://api.example.com /bad",
        "https://",
        "not-a-url",
    ],
)
def test_invalid_or_non_public_harness_public_base_url_is_reported(
    healthy_e2b_settings, public_base_url
):
    healthy_e2b_settings.HARNESS_PUBLIC_BASE_URL = public_base_url

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "HARNESS_PUBLIC_BASE_URL" in problems[0]


def test_non_empty_source_overlay_is_reported(healthy_e2b_settings):
    healthy_e2b_settings.ALK_HOSTED_SOURCE_OVERLAY = "/tmp/alk-overlay"

    problems = hosted_run_problems()

    assert len(problems) == 1
    assert "ALK_HOSTED_SOURCE_OVERLAY" in problems[0]


def test_all_problems_are_returned_at_once_without_short_circuiting(
    healthy_e2b_settings, monkeypatch
):
    healthy_e2b_settings.E2B_API_KEY = ""
    healthy_e2b_settings.ALK_E2B_TEMPLATE_REFERENCE = "missing-build-id"
    healthy_e2b_settings.ALK_E2B_TEMPLATE_BUILD_ID = ""
    healthy_e2b_settings.ALK_E2B_TEMPLATE_DISK_GB = 0
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 0
    healthy_e2b_settings.HARNESS_PUBLIC_BASE_URL = "http://localhost:8000"
    healthy_e2b_settings.ALK_HOSTED_SOURCE_OVERLAY = "/opt/dev-alk"
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_BASE_URL", raising=False)
    healthy_e2b_settings.AGENTCC_BASE_URL = ""

    problems = hosted_run_problems()
    combined = "\n".join(problems)

    for variable_name in (
        "E2B_API_KEY",
        "ALK_E2B_TEMPLATE_REFERENCE",
        "ALK_E2B_TEMPLATE_BUILD_ID",
        "ALK_E2B_TEMPLATE_DISK_GB",
        "ALK_E2B_MAX_TTL_SECONDS",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_BASE_URL",
        "HARNESS_PUBLIC_BASE_URL",
        "ALK_HOSTED_SOURCE_OVERLAY",
    ):
        assert variable_name in combined, f"{variable_name} missing from {problems}"


def test_check_hosted_runs_command_prints_problems_reminds_runner_and_exits_one(
    healthy_e2b_settings, monkeypatch
):
    healthy_e2b_settings.E2B_API_KEY = ""
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 0
    healthy_e2b_settings.HARNESS_PUBLIC_BASE_URL = "http://localhost:8000"
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)

    stdout = StringIO()
    with pytest.raises(CommandError) as exc_info:
        call_command("check_hosted_runs", stdout=stdout)

    assert exc_info.value.returncode == 1
    output = stdout.getvalue()
    assert "E2B_API_KEY" in output
    assert "ALK_E2B_MAX_TTL_SECONDS" in output
    assert "HARNESS_PUBLIC_BASE_URL" in output
    assert "AGENTCC_HARNESS_API_KEY" in output
    assert "worker-simulation-runner" in output


def test_check_hosted_runs_command_run_from_argv_exits_with_code_one(
    healthy_e2b_settings,
):
    from simulate.management.commands.check_hosted_runs import Command

    healthy_e2b_settings.E2B_API_KEY = ""
    stdout = StringIO()
    stderr = StringIO()

    with pytest.raises(SystemExit) as exc_info:
        Command(stdout=stdout, stderr=stderr).run_from_argv(
            ["manage.py", "check_hosted_runs"]
        )

    assert exc_info.value.code == 1
    assert "E2B_API_KEY" in stdout.getvalue()
    assert "worker-simulation-runner" in stdout.getvalue()


def test_check_hosted_runs_command_exits_zero_and_reminds_runner_when_healthy(
    healthy_e2b_settings,
):
    stdout = StringIO()
    call_command("check_hosted_runs", stdout=stdout)

    output = stdout.getvalue()
    assert "worker-simulation-runner" in output


def test_check_hosted_runs_command_is_startup_safe():
    from model_hub.apps import guarded_management_command

    assert guarded_management_command(["manage.py", "check_hosted_runs"]) is None


def test_serializer_lifetime_refusal_names_alk_e2b_max_ttl_seconds(
    healthy_e2b_settings,
):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 0

    with pytest.raises(serializers.ValidationError) as exc_info:
        HarnessJobCreateSerializer._apply_sandbox_runtime_limits(
            {"cpu_units": 4, "memory_mb": 8192, "max_duration_seconds": 600}
        )

    message = str(exc_info.value)
    assert "sandbox provider maximum lifetime is not configured" in message
    assert "ALK_E2B_MAX_TTL_SECONDS" in message


def test_service_lifetime_refusal_names_alk_e2b_max_ttl_seconds(healthy_e2b_settings):
    healthy_e2b_settings.ALK_E2B_MAX_TTL_SECONDS = 0

    with pytest.raises(HostedHarnessError) as exc_info:
        _validate_provider_runtime(600, 600)

    assert exc_info.value.code == "sandbox_requirements_unsupported"
    assert exc_info.value.status_code == 422
    assert (
        "sandbox provider maximum lifetime is not configured" in exc_info.value.message
    )
    assert "ALK_E2B_MAX_TTL_SECONDS" in exc_info.value.message


def test_root_env_example_includes_e2b_template_disk_and_lifetime_settings():
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    for setting_name in (
        "ALK_E2B_TEMPLATE_REFERENCE=",
        "ALK_E2B_TEMPLATE_BUILD_ID=",
        "ALK_E2B_TEMPLATE_CPU_UNITS=",
        "ALK_E2B_TEMPLATE_MEMORY_MB=",
        "ALK_E2B_TEMPLATE_DISK_GB=",
        "ALK_E2B_MAX_TTL_SECONDS=",
        "ALK_E2B_LEASE_TTL_SECONDS=",
        "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS=",
        "ALK_HOSTED_AUTHORING_TIMEOUT=",
        "ALK_HOSTED_SANDBOX_TTL_SECONDS=",
    ):
        assert setting_name in env_example, f"{setting_name} missing from .env.example"
