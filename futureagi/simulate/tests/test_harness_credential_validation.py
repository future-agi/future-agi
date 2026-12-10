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
        for values in ({}, {"TOKEN_FILE": ""}, {"_TOKEN": "sample"}):
            with self.subTest(names=list(values)):
                self.assertEqual(check_credential_values(values), [])

    def test_reserved_and_invalid_aliases(self):
        for alias in [
            *RUNNER_RESERVED_ENVIRONMENT,
            "SIMULATOR_TOKEN",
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
                "SIMULATOR_ and ALK_ names are reserved for platform-managed"
                " credentials: ALK_HARNESS_MODEL, SIMULATOR_TOKEN"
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
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "FI_BASE_URL",
            "HARNESS_PLATFORM_API_KEY",
            "SIMULATOR_OPENAI_API_KEY",
            "ALK_SCAN_MAX_SECONDS",
            "PATH",
        ):
            self.assertTrue(is_reserved_environment_name(name))
        for name in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DB_URL",
            "FI_PROJECT_NAME",
        ):
            self.assertFalse(is_reserved_environment_name(name))
        self.assertEqual(
            filter_user_environment_names(
                [
                    "OPENAI_API_KEY",
                    "FI_API_KEY",
                    "FI_SECRET_KEY",
                    "SIMULATOR_TOKEN",
                    "ALK_HARNESS",
                    "DB_URL",
                ]
            ),
            ["OPENAI_API_KEY", "DB_URL"],
        )

    def test_agent_env_names_keep_required_names_inside_the_cap(self):
        env_names = [f"ENV_{i}" for i in range(MAX_AGENT_ENV_NAMES)]

        merged, required = user_agent_env_names(
            [*env_names, "FI_API_KEY"], ["MUST_HAVE_KEY", "SIMULATOR_TOKEN"]
        )

        self.assertEqual(required, ["MUST_HAVE_KEY"])
        self.assertEqual(len(merged), MAX_AGENT_ENV_NAMES)
        self.assertEqual(merged[0], "MUST_HAVE_KEY")
        self.assertNotIn("FI_API_KEY", merged)


if __name__ == "__main__":
    unittest.main()
