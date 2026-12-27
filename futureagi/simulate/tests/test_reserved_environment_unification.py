"""Tests for unified reserved environment variable validation across entrypoints."""

import unittest

from simulate.credential_validation import (
    RUNNER_RESERVED_ENVIRONMENT,
    RUNTIME_STEERING_ENVIRONMENT,
    RUNTIME_STEERING_ENVIRONMENT_PREFIXES,
    check_credential_values,
    check_variable_values,
    filter_user_environment_names,
    is_never_requested_environment_name,
    is_reserved_environment_name,
    is_runner_reserved_environment,
    is_tool_credential_name,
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
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "NODE_EXTRA_CA_CERTS",
            "LANG",
            "LC_ALL",
            "ENV",
            "BROWSER",
        )
        for name in customer_names:
            with self.subTest(name=name):
                self.assertFalse(is_runner_reserved_environment(name))
                self.assertFalse(is_reserved_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNone(_validate_env_name(name))

    def test_tool_credential_names_remain_allowed_everywhere(self) -> None:
        allowed_tool_creds = (
            "GIT_TOKEN",
            "GIT_USERNAME",
            "GIT_PASSWORD",
            "GIT_USER",
            "GIT_PRIVATE_KEY",
            "SSH_PRIVATE_KEY",
            "SSH_TOKEN",
            "SSH_PASSWORD",
            "DOCKER_PASSWORD",
            "DOCKER_USERNAME",
            "DOCKER_TOKEN",
        )
        for name in allowed_tool_creds:
            with self.subTest(name=name):
                self.assertTrue(is_tool_credential_name(name))
                self.assertFalse(is_runner_reserved_environment(name))
                self.assertFalse(is_reserved_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNone(_validate_env_name(name))

    def test_runner_names_rejected_everywhere(self) -> None:
        for name in (
            "ALK_CUSTOM_FLAG",
            "HARNESS_PLATFORM_API_KEY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "DOCKER_HOST",
            "HOME",
            "PATH",
            "PYTHONPATH",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_runner_reserved_environment(name))
                self.assertTrue(is_reserved_environment_name(name))
                self.assertTrue(is_never_requested_environment_name(name))
                self.assertTrue(check_variable_values({name: "value"}))
                self.assertTrue(check_credential_values({name: "value"}))
                self.assertIsNotNone(_validate_env_name(name))

    def test_a_person_may_enter_a_name_the_product_never_asks_for(self) -> None:
        for name in (
            "ENV",
            "NODE_PATH",
            "NODE_REPL_EXTERNAL_MODULE",
            "NODE_TLS_REJECT_UNAUTHORIZED",
            "TMPDIR",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "PYTHONINSPECT",
            "PYTHONWARNINGS",
            "PYTHONUSERBASE",
            "PYTHONBREAKPOINT",
            "PYTHONPLATLIBDIR",
            "BASH_ENV",
            "LD_PRELOAD",
            "ld_library_path",
            "DYLD_INSERT_LIBRARIES",
            "GIT_SHA",
            "GIT_SSH_COMMAND",
            "git_config_global",
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "ssh_auth_sock",
            "DOCKER_CONFIG",
            "COMPOSE_FILE",
            "BUILDKIT_PROGRESS",
            "BUILDX_BUILDER",
            "CLAUDE_CONFIG_DIR",
            "XDG_CONFIG_HOME",
            "OPENSSL_CONF",
            "OPENSSL_ENGINES",
            "OPENSSL_MODULES",
            "SSLKEYLOGFILE",
            "GODEBUG",
            "GLIBC_TUNABLES",
            "GCONV_PATH",
            "HOSTALIASES",
            "LOCALDOMAIN",
            "LOCPATH",
            "NLSPATH",
            "RES_OPTIONS",
            "PERL5OPT",
            "PERL5LIB",
            "RUBYOPT",
            "RUBYLIB",
        ):
            with self.subTest(name=name):
                self.assertFalse(is_runner_reserved_environment(name))
                self.assertFalse(is_reserved_environment_name(name))
                self.assertTrue(is_never_requested_environment_name(name))
                self.assertEqual(filter_user_environment_names([name]), [])
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNone(_validate_env_name(name))

    def test_an_answer_to_a_paused_build_cannot_set_the_shells_own_names(self) -> None:
        for name in (
            "NODE_OPTIONS",
            "node_options",
            "PWD",
            "SHELL",
            "USER",
            "VIRTUAL_ENV",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_never_requested_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNotNone(_validate_env_name(name))

    def test_agent_sdk_names_are_asked_for_and_accepted(self) -> None:
        # An agent built on the Claude Agent SDK cannot use other names.
        for name in (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
        ):
            with self.subTest(name=name):
                self.assertFalse(is_never_requested_environment_name(name))
                self.assertEqual(filter_user_environment_names([name]), [name])
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])
                self.assertIsNone(_validate_env_name(name))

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
        self.assertIn("GIT_", RUNTIME_STEERING_ENVIRONMENT_PREFIXES)
        self.assertIn("SSH_", RUNTIME_STEERING_ENVIRONMENT_PREFIXES)
        self.assertIn("XDG_", RUNTIME_STEERING_ENVIRONMENT_PREFIXES)
        self.assertIn("PYTHONSTARTUP", RUNTIME_STEERING_ENVIRONMENT)
