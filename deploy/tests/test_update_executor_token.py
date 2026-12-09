"""bin/update apply gives a Standalone or Distributed install the code executor API token it needs.

The executor refuses every request without a token of at least 32 characters, so an
install updated to a release with the token check, from one bin/install wrote before it,
would answer every code eval 503. apply writes one (64 hex characters) when it is absent,
empty or shorter than 32 characters, as bin/install's secrets step does, and keeps a
usable one byte for byte. Production (deploy/setup.sh fills it) and unattended runs never
write it: they name the variable and the command that does.
"""
from __future__ import annotations

import re

from deploy.tests.test_update_apply import TARGET, UpdaterCase
from deploy.tests import test_update_media_secret as media
from deploy.update.apply import Blocked
from deploy.update.envfile import read_env

KEY = "CODE_EXECUTOR_API_TOKEN"
HEX64 = re.compile(r"[0-9a-f]{64}")
# Synthetic test patterns, not real secrets.
OPERATOR = "operator-chosen-executor-token-" + "q" * 12
SHORT = "short-" + "x" * 25  # 31 characters
EXPORTED = "synthetic-shell-executor-token-" + "s" * 12


class UpdateExecutorTokenTests(UpdaterCase):
    """The media secret tests' harness (env fixture, plans, guarded updaters), for this key."""

    with_lines = media.UpdateMediaSecretTests.with_lines
    writes = media.UpdateMediaSecretTests.writes
    up_to_date = media.UpdateMediaSecretTests.up_to_date
    guarded = media.UpdateMediaSecretTests.guarded

    def render_env(self, values):
        return "".join(line for line in super().render_env(values).splitlines(True)
                       if not line.startswith(KEY + "="))

    def key_lines(self):
        return [line for line in self.out.getvalue().splitlines() if KEY in line]

    def refused_unchanged(self, plan=None, *secrets):
        with self.assertRaises(Blocked) as caught:
            self.apply(plan)
        message = str(caught.exception)
        self.assertIn(KEY, message)
        for secret in secrets:
            self.assertNotIn(secret, message, "a value reached the refusal")
            self.assertNotIn(secret, self.out.getvalue(), "a value was printed")
        self.assertTrue(self.env_bytes() == self.original, "a refusal changed the env file")
        self.assertEqual((self.writes(), self.hook.calls), ([], []))

    def test_absent_key_is_generated_as_64_hex_and_never_printed(self):
        for mode in ("standalone", "distributed"):
            with self.subTest(mode=mode):
                self.with_lines("", mode=mode)
                self.apply()
                value = read_env(self.env_path).get(KEY) or ""
                self.assertIsNotNone(HEX64.fullmatch(value), "no generated 64-hex executor token")
                self.assertIn([KEY], self.writes())
                self.assertNotIn(value, self.out.getvalue(), "token printed")
                self.assertNotIn(value, self.state_text(), "token reached state")

    def test_empty_and_short_values_are_replaced(self):
        for line in (f"{KEY}=\n", f"{KEY}=''\n", f"{KEY}={SHORT}\n", f"{KEY}='   {SHORT}  '\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.apply()
                value = read_env(self.env_path).get(KEY) or ""
                self.assertIsNotNone(HEX64.fullmatch(value), "a weak token was kept")
                self.assertNotIn(value, self.out.getvalue())

    def test_a_usable_operator_value_is_kept_byte_for_byte_and_quietly(self):
        for value in (OPERATOR, "z" * 32):
            with self.subTest(length=len(value)):
                self.with_lines(f"{KEY}='{value}' # keep\n")
                self.apply()
                self.assertEqual(self.env_bytes(), self.with_versions({"FUTURE_AGI_VERSION": TARGET}))
                self.assertEqual(read_env(self.env_path)[KEY], value)
                self.assertNotIn([KEY], self.writes())
                self.assertEqual(self.key_lines(), [])

    def test_the_token_is_written_before_the_backup(self):
        self.with_lines("")
        self.apply()
        kinds = [row[0] for row in self.log]
        self.assertLess(kinds.index("env_write"), kinds.index("backup"))

    def test_an_up_to_date_install_without_a_usable_token_gets_one(self):
        for line in ("", f"{KEY}={SHORT}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.assertIsNone(self.apply(self.up_to_date()))
                value = read_env(self.env_path).get(KEY) or ""
                self.assertIsNotNone(HEX64.fullmatch(value), "an up-to-date install kept no usable token")
                self.assertEqual(self.writes(), [[KEY]], "only the token may be written")
                self.assertNotIn("backup", [row[0] for row in self.log])

    def test_a_generated_token_survives_the_next_update(self):
        self.with_lines("")
        self.apply()
        value = read_env(self.env_path)[KEY]
        self.log.clear()
        self.apply(self.up_to_date())
        self.apply(self.plan(target="v1.2.0"))
        self.assertEqual(read_env(self.env_path)[KEY], value)
        self.assertNotIn([KEY], self.writes())

    def test_dry_run_writes_nothing(self):
        for plan in (None, "up to date"):
            with self.subTest(plan=plan):
                self.with_lines("")
                self.apply(self.up_to_date() if plan else None, dry_run=True)
                self.assertEqual(self.env_bytes(), self.original)
                self.assertEqual(self.writes(), [])

    def test_a_weak_shell_export_is_refused_before_anything_changes(self):
        for exported in ("", SHORT):
            with self.subTest(exported=exported):
                self.with_lines(f"{KEY}={OPERATOR}\n")
                self.inst.environ[KEY] = exported
                self.refused_unchanged(None, *([exported, OPERATOR] if exported else [OPERATOR]))

    def test_production_never_writes_and_names_deploy_setup(self):
        self.with_lines("", mode="production")
        self.apply()
        self.assertNotIn([KEY], self.writes())
        lines = self.key_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("deploy/setup.sh", lines[0])

    def test_an_unattended_run_never_writes_and_names_the_variable(self):
        self.with_lines(f"{KEY}={SHORT}\n")
        self.apply(updater=self.guarded())
        self.assertNotIn([KEY], self.writes())
        lines = self.key_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("bin/update", lines[0])
        self.assertNotIn(SHORT, self.out.getvalue(), "a value was printed")
