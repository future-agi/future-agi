"""Unit tests for plain-language hosted run-failure message formatting."""

from __future__ import annotations

from simulate.selectors.held_back import person_failure_message
from simulate.services.hosted_harness_gateway import (
    BUNDLE_SOURCE_STALE,
    RUNTIME_VALIDATION_FAILED,
    UNKNOWN_FAILURE_CAUSE,
)


class TestPersonFailureMessageCauses:
    def test_strips_bare_error_class_and_names_stage_for_agent_failure(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "environment",
            "stage": "generating_scenarios",
            "code": "authoring_runtime_validation_failed",
            "cause": UNKNOWN_FAILURE_CAUSE,
            "retryable": False,
            "message": f"{RUNTIME_VALIDATION_FAILED}: BundleAuthorError:",
        }

        rendered = person_failure_message(failure)

        assert "BundleAuthorError" not in rendered
        assert "generating scenarios" in rendered.lower()
        assert "start the agent on your own machine" in rendered.lower()

    def test_distinguishes_retryable_platform_failure_from_agent_failure(
        self, settings
    ):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        platform_failure = {
            "domain": "infrastructure",
            "stage": "generating_scenarios",
            "code": "authoring_runtime_validation_failed",
            "cause": UNKNOWN_FAILURE_CAUSE,
            "retryable": True,
            "message": f"{RUNTIME_VALIDATION_FAILED}: BundleAuthorError:",
        }
        agent_failure = {
            **platform_failure,
            "domain": "environment",
        }

        platform_msg = person_failure_message(platform_failure)
        agent_msg = person_failure_message(agent_failure)

        assert "BundleAuthorError" not in platform_msg
        assert "temporary platform issue" in platform_msg.lower()
        assert "doesn't count against the agent" in platform_msg.lower()
        assert "start the agent on your own machine" not in platform_msg.lower()
        assert "start the agent on your own machine" in agent_msg.lower()

    def test_strips_trailing_bare_error_class_but_keeps_real_detail(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "environment",
            "stage": "generating_scenarios",
            "code": "authoring_runtime_validation_failed",
            "cause": UNKNOWN_FAILURE_CAUSE,
            "message": (
                f"{RUNTIME_VALIDATION_FAILED}: "
                "Scenario synthesis timed out: BundleAuthorError:"
            ),
        }

        rendered = person_failure_message(failure)

        assert "BundleAuthorError" not in rendered
        assert "Scenario synthesis timed out" in rendered

    def test_preserves_informative_detail_message(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "agent",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": UNKNOWN_FAILURE_CAUSE,
            "message": f"{RUNTIME_VALIDATION_FAILED}: missing OPENAI_API_KEY",
        }

        rendered = person_failure_message(failure)

        assert "missing OPENAI_API_KEY" in rendered

    def test_infrastructure_failure_names_stage_in_plain_words(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "infrastructure",
            "stage": "building_environment",
            "code": "guest_crashed",
            "message": "guest entrypoint exited 137",
        }

        rendered = person_failure_message(failure)

        assert "building the environment" in rendered.lower()
        assert "temporary platform issue" in rendered.lower()
        assert "doesn't count against the agent" in rendered.lower()

    def test_bare_error_class_without_cause_falls_back_to_stage_message(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "environment",
            "stage": "validating_scenarios",
            "code": "authoring_failed",
            "retryable": False,
            "message": "BundleAuthorError:",
        }

        rendered = person_failure_message(failure)

        assert "BundleAuthorError" not in rendered
        assert "validating scenarios" in rendered.lower()
        assert "check your agent configuration and logs" in rendered.lower()

    def test_preserves_specific_code_label_without_cause(self, settings):
        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "bundle_source_mismatch",
            "retryable": True,
            "message": BUNDLE_SOURCE_STALE,
        }

        rendered = person_failure_message(failure)

        assert rendered == BUNDLE_SOURCE_STALE
