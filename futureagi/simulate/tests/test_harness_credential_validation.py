"""Domain validation runs without Django, storage, or transport imports."""

import unittest

from simulate.credential_validation import (
    MAX_AGENT_ENV_NAMES,
    RUNNER_RESERVED_ENVIRONMENT,
    check_credential_values,
    check_variable_values,
    filter_user_environment_names,
    is_reserved_environment_name,
    user_agent_env_names,
)


class CredentialValidationTests(unittest.TestCase):
    def test_empty_and_valid_values(self):
        for values in (
            {},
            {"TOKEN_FILE": ""},
            {"_TOKEN": "sample"},
            {"FI_API_KEY": ""},
            {"FI_API_KEY": "customer-key", "FI_SECRET_KEY": "customer-secret"},
            {"FI_BASE_URL": "https://fi.acme.example"},
            {
                "FI_API_KEY": "customer-key",
                "FI_SECRET_KEY": "customer-secret",
                "FI_BASE_URL": "https://fi.acme.example",
            },
        ):
            with self.subTest(names=list(values)):
                self.assertEqual(check_credential_values(values), [])
                self.assertEqual(check_variable_values(values), [])

    def test_reserved_environment_parity_and_case_insensitivity(self):
        self.assertEqual(
            RUNNER_RESERVED_ENVIRONMENT,
            frozenset(
                {
                    "DOCKER_HOST",
                    "HARNESS_OBSERVABILITY",
                    "HARNESS_OBSERVABILITY_API_KEY",
                    "HARNESS_OBSERVABILITY_PROJECT",
                    "HARNESS_OBSERVABILITY_SECRET_KEY",
                    "HARNESS_OBSERVABILITY_URL",
                    "HARNESS_PLATFORM_API_KEY",
                    "HARNESS_PLATFORM_SECRET_KEY",
                    "HARNESS_PLATFORM_URL",
                    "HARNESS_PLATFORM_WORKSPACE_ID",
                    "HARNESS_WEBHOOK_HOST",
                    "HARNESS_WEBHOOK_PORT",
                    "HOME",
                    "PATH",
                    "PYTHONPATH",
                }
            ),
        )
        for alias in (
            "HARNESS_OBSERVABILITY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "HARNESS_OBSERVABILITY_SECRET_KEY",
            "HARNESS_OBSERVABILITY_URL",
            "HARNESS_OBSERVABILITY_PROJECT",
            "HARNESS_PLATFORM_WORKSPACE_ID",
            "HARNESS_WEBHOOK_HOST",
            "HARNESS_WEBHOOK_PORT",
            "harness_observability_api_key",
            "harness_platform_url",
            "ALK_SANDBOX_TOKEN",
            "alk_lower_token",
        ):
            with self.subTest(alias=alias):
                self.assertTrue(check_variable_values({alias: "val"}))
                self.assertTrue(check_credential_values({alias: "val"}))

    def test_reserved_and_invalid_aliases(self):
        for alias in [
            *RUNNER_RESERVED_ENVIRONMENT,
            "SIMULATOR_TOKEN",
            "simulator_token",
            "ALK_INTERNAL",
            "alk_internal",
            "",
            "1TOKEN",
            "TOKEN-FILE",
            "TOKEN/FILE",
        ]:
            with self.subTest(alias=alias):
                self.assertTrue(check_credential_values({alias: ""}))

    def test_simulator_names_remain_valid_for_environment_variables(self):
        self.assertEqual(check_variable_values({"SIMULATOR_TOKEN": ""}), [])
        self.assertTrue(check_credential_values({"SIMULATOR_TOKEN": ""}))

    def test_platform_managed_names_are_refused_as_credentials(self):
        self.assertEqual(
            check_credential_values({"ALK_HARNESS_MODEL": "x", "SIMULATOR_TOKEN": ""}),
            [
                "invalid or runner-reserved environment names: ALK_HARNESS_MODEL",
                "SIMULATOR_ names are reserved for platform-managed credentials:"
                " SIMULATOR_TOKEN",
            ],
        )
        self.assertEqual(
            check_credential_values({"alk_harness_model": "x", "simulator_token": ""}),
            [
                "invalid or runner-reserved environment names: alk_harness_model",
                "SIMULATOR_ names are reserved for platform-managed credentials:"
                " simulator_token",
            ],
        )

    def test_the_runner_webhook_address_is_reserved(self):
        for name in ("HARNESS_WEBHOOK_HOST", "HARNESS_WEBHOOK_PORT"):
            with self.subTest(name=name):
                self.assertTrue(is_reserved_environment_name(name))
                self.assertTrue(check_credential_values({name: "x"}))

    def test_count_limit(self):
        values = {f"TOKEN_{number}": "" for number in range(100)}
        self.assertEqual(check_credential_values(values), [])
        values["ONE_MORE"] = ""
        self.assertEqual(
            check_credential_values(values),
            ["at most 100 values may be stored at once"],
        )

    def test_size_limit_counts_utf8_bytes(self):
        self.assertEqual(check_credential_values({"TOKEN": "é" * 524_288}), [])
        self.assertEqual(
            check_credential_values({"TOKEN": "é" * 524_288 + "x"}),
            ["environment values may not exceed 1 MiB"],
        )

    def test_non_text_values_report_names_only(self):
        self.assertEqual(
            check_credential_values({"TOKEN": object(), "OTHER": None}),
            ["values must be strings: OTHER, TOKEN"],
        )

    def test_reserved_environment_helpers(self):
        for name in (
            "HARNESS_OBSERVABILITY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "HARNESS_OBSERVABILITY_SECRET_KEY",
            "HARNESS_OBSERVABILITY_URL",
            "HARNESS_OBSERVABILITY_PROJECT",
            "HARNESS_PLATFORM_API_KEY",
            "HARNESS_PLATFORM_WORKSPACE_ID",
            "SIMULATOR_OPENAI_API_KEY",
            "ALK_SCAN_MAX_SECONDS",
            "PATH",
            "harness_observability_api_key",
            "harness_platform_url",
            "simulator_token",
            "alk_internal",
            " harness_observability_api_key ",
        ):
            with self.subTest(reserved=name):
                self.assertTrue(is_reserved_environment_name(name))
        for name in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DB_URL",
            "FI_PROJECT_NAME",
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "FI_BASE_URL",
            "",
            "   ",
            None,
            123,
        ):
            with self.subTest(allowed=name):
                self.assertFalse(is_reserved_environment_name(name))
        self.assertEqual(
            filter_user_environment_names(
                [
                    "OPENAI_API_KEY",
                    "FI_API_KEY",
                    "FI_SECRET_KEY",
                    "FI_BASE_URL",
                    "HARNESS_OBSERVABILITY_API_KEY",
                    "harness_platform_url",
                    "SIMULATOR_TOKEN",
                    "simulator_token",
                    "ALK_HARNESS",
                    "alk_internal",
                    "DB_URL",
                ]
            ),
            ["OPENAI_API_KEY", "FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL", "DB_URL"],
        )

    def test_agent_env_names_keep_required_names_inside_the_cap(self):
        env_names = [f"ENV_{i}" for i in range(MAX_AGENT_ENV_NAMES)]

        merged, required = user_agent_env_names(
            [*env_names, "HARNESS_OBSERVABILITY_API_KEY", "harness_platform_url"],
            ["MUST_HAVE_KEY", "SIMULATOR_TOKEN", "simulator_token", "alk_internal"],
        )

        self.assertEqual(required, ["MUST_HAVE_KEY"])
        self.assertEqual(len(merged), MAX_AGENT_ENV_NAMES)
        self.assertEqual(merged[0], "MUST_HAVE_KEY")
        for reserved in (
            "HARNESS_OBSERVABILITY_API_KEY",
            "harness_platform_url",
            "SIMULATOR_TOKEN",
            "simulator_token",
            "alk_internal",
        ):
            self.assertNotIn(reserved, merged)

    def test_client_steering_names_refused_and_tool_credentials_allowed(self):
        for name in (
            "GIT_SSH_COMMAND",
            "git_config_global",
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "ssh_auth_sock",
            "DOCKER_CONFIG",
            "COMPOSE_FILE",
            "BUILDKIT_PROGRESS",
            "BUILDX_BUILDER",
            "DYLD_INSERT_LIBRARIES",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CONFIG_DIR",
            "XDG_CONFIG_HOME",
            "PYTHONSTARTUP",
            "PYTHONINSPECT",
            "PYTHONWARNINGS",
            "PYTHONUSERBASE",
            "PYTHONBREAKPOINT",
            "PYTHONPLATLIBDIR",
            "NODE_PATH",
            "NODE_REPL_EXTERNAL_MODULE",
            "NODE_TLS_REJECT_UNAUTHORIZED",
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
            "ENV",
            "BROWSER",
            "PERL5OPT",
            "PERL5LIB",
            "RUBYOPT",
            "RUBYLIB",
        ):
            with self.subTest(reserved=name):
                self.assertTrue(is_reserved_environment_name(name))
                self.assertTrue(check_variable_values({name: "value"}))
                self.assertTrue(check_credential_values({name: "value"}))

        for name in (
            "GIT_TOKEN",
            "GIT_USERNAME",
            "GIT_PASSWORD",
            "GIT_USER",
            "GIT_PRIVATE_KEY",
            "SSH_PRIVATE_KEY",
            "SSH_TOKEN",
            "DOCKER_PASSWORD",
            "DOCKER_USERNAME",
            "DOCKER_TOKEN",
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
        ):
            with self.subTest(allowed=name):
                self.assertFalse(is_reserved_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])


if __name__ == "__main__":
    unittest.main()


def test_stored_credential_alias_allows_legacy_steering_names_and_rejects_runner_owned():
    from simulate.credential_validation import (
        check_credential_values,
        is_valid_stored_credential_alias,
    )

    for legacy in ("SSH_KEY", "DOCKER_CONFIG", "GIT_SSH_COMMAND"):
        assert is_valid_stored_credential_alias(legacy) is True
        assert check_credential_values({legacy: "val"}, allow_legacy_stored=True) == []
        assert check_credential_values({legacy: "val"}) != []

    for forbidden in (
        "PATH",
        "HOME",
        "HARNESS_PLATFORM_API_KEY",
        "SIMULATOR_TOKEN",
        "ALK_MODE",
        "1BAD",
        "BAD-NAME",
        "",
    ):
        assert is_valid_stored_credential_alias(forbidden) is False
        assert (
            check_credential_values({forbidden: "val"}, allow_legacy_stored=True) != []
        )


def test_prefix_precedence_for_proxy_names_and_build_question_alignment():
    from simulate.credential_validation import is_reserved_environment_name

    # GIT_ steering prefix takes precedence over *_PROXY
    assert is_reserved_environment_name("GIT_HTTP_PROXY") is True
    # Standalone proxy settings remain allowed
    for allowed_proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        assert is_reserved_environment_name(allowed_proxy) is False
    # Build-question reserved steering names are covered by is_reserved_environment_name
    for denied in (
        "GIT_SSH_COMMAND",
        "SSH_AUTH_SOCK",
        "DOCKER_CONFIG",
        "COMPOSE_FILE",
        "BUILDKIT_PROGRESS",
        "CLAUDE_CODE_USE_BEDROCK",
        "XDG_CONFIG_HOME",
        "OPENSSL_CONF",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "PYTHONWARNINGS",
    ):
        assert is_reserved_environment_name(denied) is True
