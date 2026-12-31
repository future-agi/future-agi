"""Domain validation runs without Django, storage, or transport imports."""

import unittest

from simulate.credential_validation import (
    MAX_AGENT_ENV_NAMES,
    RUNNER_RESERVED_ENVIRONMENT,
    check_credential_values,
    check_variable_values,
    filter_user_environment_names,
    is_never_requested_environment_name,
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

    def test_tool_settings_are_accepted_and_only_credentials_are_asked_for(self):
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
            "PERL5OPT",
            "PERL5LIB",
            "RUBYOPT",
            "RUBYLIB",
        ):
            with self.subTest(not_asked_for=name):
                self.assertFalse(is_reserved_environment_name(name))
                self.assertTrue(is_never_requested_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])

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
            "ENV",
            "BROWSER",
        ):
            with self.subTest(asked_for=name):
                self.assertFalse(is_reserved_environment_name(name))
                self.assertFalse(is_never_requested_environment_name(name))
                self.assertEqual(check_variable_values({name: "value"}), [])
                self.assertEqual(check_credential_values({name: "value"}), [])


def test_a_stored_credential_name_is_kept_unless_the_runner_owns_it():
    from simulate.credential_validation import (
        check_credential_values,
        is_valid_stored_credential_alias,
    )

    for stored in (
        "SSH_KEY",
        "DOCKER_CONFIG",
        "GIT_SHA",
        "GIT_SSH_COMMAND",
        "CLAUDE_CODE_USE_BEDROCK",
        "ENV",
        "LD_LIBRARY_PATH",
        "NODE_OPTIONS",
        "BASH_ENV",
        "PYTHONHOME",
        "TMPDIR",
        "SHELL",
        "USER",
        "PWD",
        "VIRTUAL_ENV",
    ):
        assert is_valid_stored_credential_alias(stored) is True
        assert check_credential_values({stored: "val"}) == []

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
        assert check_credential_values({forbidden: "val"}) != []


def test_prefix_precedence_for_proxy_names_and_build_question_alignment():
    assert is_never_requested_environment_name("GIT_HTTP_PROXY") is True
    for asked_for in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "CLAUDE_CODE_USE_BEDROCK",
    ):
        assert is_never_requested_environment_name(asked_for) is False
    for not_asked_for in (
        "GIT_SSH_COMMAND",
        "SSH_AUTH_SOCK",
        "DOCKER_CONFIG",
        "COMPOSE_FILE",
        "BUILDKIT_PROGRESS",
        "XDG_CONFIG_HOME",
        "OPENSSL_CONF",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "PYTHONWARNINGS",
    ):
        assert is_never_requested_environment_name(not_asked_for) is True


def test_decode_credential_file_reads_any_name_the_runner_does_not_own():
    import pytest

    from simulate.services.harness_credentials import (
        decode_credential_file,
        encode_credential_file,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    for stored in ("SSH_KEY", "NODE_OPTIONS", "LD_LIBRARY_PATH"):
        encoded = encode_credential_file(stored, b"secret-bytes")
        assert decode_credential_file(encoded) == (stored, b"secret-bytes")

    for forbidden in ("PATH", "ALK_MODE", "SIMULATOR_TOKEN"):
        encoded_bad = encode_credential_file(forbidden, b"secret-bytes")
        with pytest.raises(HostedHarnessError) as exc_info:
            decode_credential_file(encoded_bad)
        assert exc_info.value.status_code == 422


def test_serializer_takes_a_ref_under_any_name_the_runner_does_not_own():
    import pytest
    from rest_framework import serializers

    from simulate.serializers.harness_job import HarnessAgentSerializer

    ref = {
        "manager": "platform-vault",
        "key": "hosted-harness/key",
        "purpose": "target_provider",
    }

    for ctx in ({}, {"adaptation": True}, {"composition": True}):
        for accepted in ("SSH_KEY", "GIT_SHA", "NODE_OPTIONS", "LD_LIBRARY_PATH"):
            result = HarnessAgentSerializer(context=ctx).validate_secret_refs(
                {accepted: ref}
            )
            assert result == {accepted: ref}
        for forbidden in ("PATH", "ALK_MODE", "SIMULATOR_TOKEN"):
            with pytest.raises(serializers.ValidationError):
                HarnessAgentSerializer(context=ctx).validate_secret_refs(
                    {forbidden: ref}
                )


def test_staged_credential_files_refuse_a_name_the_runner_owns():
    from types import SimpleNamespace
    from unittest.mock import patch

    import pytest

    from simulate.services.harness_agent_versions import staged_credential_files
    from simulate.services.harness_credentials import (
        HOSTED_FILE_KEY_PREFIX,
        encode_credential_file,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    ref = {"key": f"{HOSTED_FILE_KEY_PREFIX}123"}

    with patch(
        "simulate.services.hosted_harness_gateway.resolve_secret_reference",
        return_value=encode_credential_file("SSH_KEY", b"secret-bytes"),
    ):
        (staged,) = staged_credential_files(
            SimpleNamespace(id="org-1"), [ref], workspace=SimpleNamespace(id="ws-1")
        )
    assert staged.alias == "SSH_KEY"
    assert staged.content == b"secret-bytes"

    with patch(
        "simulate.services.hosted_harness_gateway.resolve_secret_reference",
        return_value=encode_credential_file("PATH", b"secret-bytes"),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            staged_credential_files(
                SimpleNamespace(id="org-1"), [ref], workspace=SimpleNamespace(id="ws-1")
            )
    assert exc_info.value.code == "credential_file_invalid"
    assert exc_info.value.status_code == 422


if __name__ == "__main__":
    unittest.main()
