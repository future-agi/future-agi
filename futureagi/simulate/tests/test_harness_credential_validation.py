"""Domain validation runs without Django, storage, or transport imports."""

import unittest

from simulate.credential_validation import (
    RUNNER_RESERVED_ENVIRONMENT,
    check_credential_values,
    check_variable_values,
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


if __name__ == "__main__":
    unittest.main()
