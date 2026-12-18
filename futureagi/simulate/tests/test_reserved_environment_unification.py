"""Tests for unified reserved environment variable validation across entrypoints."""

import unittest

from simulate.credential_validation import (
    RUNNER_RESERVED_ENVIRONMENT,
    check_credential_values,
    check_variable_values,
    is_reserved_environment_name,
    is_runner_reserved_environment,
)
from simulate.services.harness_build_inputs import _validate_env_name


class ReservedEnvironmentUnificationTests(unittest.TestCase):
    """Reserved-name checks must share one canonical helper across entrypoints."""

    def test_customer_provider_keys_are_accepted_everywhere(self) -> None:
        customer_names = (
            "E2B_API_KEY",
            "DAYTONA_API_KEY",
            "FI_API_KEY",
            "FUTUREAGI_WORKSPACE_KEY",
            "OPENAI_API_KEY",
        )
        for name in customer_names:
            with self.subTest(name=name):
                self.assertFalse(is_runner_reserved_environment(name))
                self.assertFalse(is_reserved_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNone(_validate_env_name(name))

    def test_runtime_steering_and_runner_names_rejected_everywhere(self) -> None:
        reserved_names = (
            "NODE_OPTIONS",
            "node_options",
            "TMPDIR",
            "PYTHONHOME",
            "BASH_ENV",
            "LD_PRELOAD",
            "ld_library_path",
            "ALK_CUSTOM_FLAG",
            "HARNESS_PLATFORM_API_KEY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "DOCKER_HOST",
            "HOME",
            "PATH",
            "PYTHONPATH",
        )
        for name in reserved_names:
            with self.subTest(name=name):
                self.assertTrue(is_runner_reserved_environment(name))
                self.assertTrue(is_reserved_environment_name(name))
                self.assertTrue(check_variable_values({name: "value"}))
                self.assertTrue(check_credential_values({name: "value"}))
                self.assertIsNotNone(_validate_env_name(name))

    def test_simulator_prefix_rejected_in_credentials_and_build_inputs(self) -> None:
        for name in ("SIMULATOR_API_KEY", "simulator_openai_api_key"):
            with self.subTest(name=name):
                self.assertTrue(is_reserved_environment_name(name))
                self.assertTrue(check_credential_values({name: "value"}))
                self.assertIsNotNone(_validate_env_name(name))

    def test_runner_reserved_constant_remains_intact(self) -> None:
        self.assertIn("DOCKER_HOST", RUNNER_RESERVED_ENVIRONMENT)
        self.assertIn("HARNESS_PLATFORM_API_KEY", RUNNER_RESERVED_ENVIRONMENT)
        self.assertNotIn("NODE_OPTIONS", RUNNER_RESERVED_ENVIRONMENT)
