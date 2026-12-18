"""bin/update apply gives an install the collector media secret it needs to keep media offload on."""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

from deploy.tests.test_update_apply import BACKUP, TARGET, UpdaterCase
from deploy.update.apply import Blocked, Updater
from deploy.update.envfile import read_env
from deploy.update.plan import UP_TO_DATE
from deploy.update.settings import load_settings

KEY = "FI_COLLECTOR_MEDIA_SECRET"
PUBLISHED = "local-dev-only-collector-media-secret-replace-me"
HEX64 = re.compile(r"[0-9a-f]{64}")
# Synthetic test patterns, not real secrets.
OPERATOR = "operator-chosen-media-secret-" + "q" * 12
EXPORTED = "synthetic-shell-media-secret-" + "s" * 12
SHORT = "short-" + "x" * 10


class UpdateMediaSecretTests(UpdaterCase):
    def render_env(self, values):
        return "".join(line for line in super().render_env(values).splitlines(True)
                       if not line.startswith(KEY + "="))

    def with_lines(self, extra, mode="standalone"):
        self.build(mode)
        self.env_path.write_bytes(self.env_bytes() + extra.encode("utf-8"))
        self.original = self.env_bytes()
        self.inst.reload_env()

    def writes(self):
        return [sorted(row[1]) for row in self.log if row[0] == "env_write"]

    def key_lines(self):
        return [line for line in self.out.getvalue().splitlines() if KEY in line]

    def up_to_date(self):
        return self.plan(decision=UP_TO_DATE, env_changes={})

    def guarded(self, automatic=False):
        class Guard:
            def validate(self, boundary, context):
                pass

        guard = Guard()
        if automatic:
            guard.automatic = SimpleNamespace()
            self.inst.runner = SimpleNamespace(deadline=time.monotonic() + 86400)
        settings = load_settings(self.root, {"FUTURE_AGI_UPDATE_BACKUP_COMMAND": BACKUP}, environ={})
        return Updater(self.inst, settings, self.state, out=self.out, readiness=self.ready,
                       hook_runner=self.hook, automation_guard=guard, guard_context=lambda engine: "locked")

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
        self.assertIsNone(self.journal())

    def test_absent_key_is_generated_as_64_hex_and_never_printed(self):
        self.with_lines("")
        self.apply()
        value = read_env(self.env_path).get(KEY) or ""
        self.assertIsNotNone(HEX64.fullmatch(value), "no generated 64-hex media secret")
        self.assertIn([KEY], self.writes())
        self.assertNotIn(value, self.out.getvalue(), "secret printed")
        self.assertIn("generated", self.out.getvalue().lower())

    def test_empty_short_and_published_values_are_replaced(self):
        for line in (f"{KEY}=\n", f"{KEY}=''\n", f"{KEY}={SHORT}\n", f"{KEY}={PUBLISHED}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.apply()
                value = read_env(self.env_path).get(KEY) or ""
                self.assertIsNotNone(HEX64.fullmatch(value), "weak value was kept")
                self.assertNotIn(value, self.out.getvalue())

    def test_a_valid_operator_value_is_kept_byte_for_byte_and_quietly(self):
        self.with_lines(f"{KEY}='{OPERATOR}' # keep\n")
        self.apply()
        self.assertEqual(self.env_bytes(), self.with_versions({"FUTURE_AGI_VERSION": TARGET}))
        self.assertEqual(read_env(self.env_path)[KEY], OPERATOR)
        self.assertNotIn([KEY], self.writes())
        self.assertNotIn(OPERATOR, self.out.getvalue())
        self.assertNotIn(f"Kept {KEY}", self.out.getvalue())
        self.assertEqual(self.key_lines(), [], "an unchanged media secret was mentioned")

    def test_a_generated_value_survives_the_next_update(self):
        self.with_lines("")
        self.apply()
        value = read_env(self.env_path)[KEY]
        self.log.clear()
        self.apply(self.up_to_date())
        self.apply(self.plan(target="v1.2.0"))
        self.assertEqual(read_env(self.env_path)[KEY], value)
        self.assertNotIn([KEY], self.writes())

    def test_the_secret_is_written_after_the_backup_and_before_up(self):
        self.with_lines("")
        self.apply()
        kinds = [row[0] for row in self.log]
        self.assertLess(kinds.index("backup"), kinds.index("env_write"))
        ups = [i for i, row in enumerate(self.log) if row[0] == "compose" and row[1][0] == "up"]
        self.assertTrue(ups and kinds.index("env_write") < ups[0])

    def test_dry_run_writes_nothing(self):
        self.with_lines("")
        self.apply(dry_run=True)
        self.assertEqual(self.env_bytes(), self.original)
        self.assertEqual(self.writes(), [])

    # ------------------------------------------------ an up-to-date install --
    def test_an_up_to_date_install_without_a_usable_secret_gets_one(self):
        for line in ("", f"{KEY}=\n", f"{KEY}={PUBLISHED}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.assertIsNone(self.apply(self.up_to_date()))
                value = read_env(self.env_path).get(KEY) or ""
                self.assertIsNotNone(HEX64.fullmatch(value), "an up-to-date install kept no usable secret")
                self.assertEqual(self.writes(), [[KEY]], "only the media secret may be written")
                self.assertIn("Nothing to do", self.out.getvalue())
                self.assertNotIn(value, self.out.getvalue(), "secret printed")
                self.assertNotIn(value, self.state_text(), "secret reached state")
                self.assertEqual(self.hook.calls, [], "an up-to-date run ran the backup")
                self.assertNotIn("backup", [row[0] for row in self.log], "an up-to-date run ran the backup")

    def test_an_up_to_date_fill_leaves_no_journal_and_the_next_runs_keep_it(self):
        self.with_lines("")
        self.apply(self.up_to_date())
        value = read_env(self.env_path)[KEY]
        self.assertIsNone(self.journal(), "an up-to-date fill left a journal")
        after = self.env_bytes()
        self.log.clear()
        self.apply(self.up_to_date())
        self.assertTrue(self.env_bytes() == after, "a second up-to-date run changed the env file")
        self.assertEqual(self.writes(), [])
        self.apply(self.plan())
        self.assertEqual(self.writes(), [["FUTURE_AGI_VERSION"]], "the next update wrote more than the version")
        self.assertEqual(read_env(self.env_path)[KEY], value)

    def test_an_up_to_date_install_with_a_valid_secret_is_unchanged(self):
        self.with_lines(f"{KEY}={OPERATOR}\n")
        self.apply(self.up_to_date())
        self.assertEqual(self.env_bytes(), self.original)
        self.assertEqual((self.writes(), self.key_lines()), ([], []))

    def test_an_up_to_date_dry_run_writes_nothing(self):
        self.with_lines("")
        self.apply(self.up_to_date(), dry_run=True)
        self.assertEqual(self.env_bytes(), self.original)
        self.assertEqual(self.writes(), [])

    # ------------------------------------------------- a shell export --
    def test_a_strong_shell_value_with_no_file_key_is_used_and_the_file_is_kept(self):
        for plan in (None, "up to date"):
            with self.subTest(plan=plan):
                self.with_lines("")
                self.inst.environ[KEY] = EXPORTED
                self.apply(self.up_to_date() if plan else None)
                expected = self.original if plan else self.with_versions({"FUTURE_AGI_VERSION": TARGET})
                self.assertEqual(self.env_bytes(), expected)
                self.assertNotIn(KEY, read_env(self.env_path))
                self.assertNotIn([KEY], self.writes())
                lines = self.key_lines()
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("shell", lines[0])
                self.assertNotIn(EXPORTED, self.out.getvalue(), "the exported value was printed")

    def test_a_strong_shell_value_equal_to_the_file_value_goes_ahead_quietly(self):
        self.with_lines(f"{KEY}={OPERATOR}\n")
        self.inst.environ[KEY] = OPERATOR
        self.apply()
        self.assertEqual(self.env_bytes(), self.with_versions({"FUTURE_AGI_VERSION": TARGET}))
        self.assertEqual(self.key_lines(), [])

    def test_a_weak_shell_value_is_refused_before_anything_changes(self):
        for exported in ("", SHORT, PUBLISHED):
            for plan in (None, "up to date"):
                with self.subTest(exported=exported, plan=plan):
                    self.with_lines(f"{KEY}={OPERATOR}\n")
                    self.inst.environ[KEY] = exported
                    self.refused_unchanged(self.up_to_date() if plan else None,
                                           *([exported, OPERATOR] if exported else [OPERATOR]))

    def test_a_shell_value_that_differs_from_the_file_value_is_refused(self):
        for line in (f"{KEY}={OPERATOR}\n", f"{KEY}={PUBLISHED}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.inst.environ[KEY] = EXPORTED
                self.refused_unchanged(None, EXPORTED, OPERATOR)

    # ------------------------------------------ production and unattended --
    def test_production_never_writes_and_names_the_variable_and_setup(self):
        for line, hint in (("", "deploy/setup.sh"), (f"{KEY}={SHORT}\n", "openssl rand -hex 32")):
            for plan in (None, "up to date"):
                with self.subTest(line=line, plan=plan):
                    self.with_lines(line, mode="production")
                    self.apply(self.up_to_date() if plan else None)
                    self.assertEqual(read_env(self.env_path).get(KEY), read_env(self.original_path()).get(KEY))
                    self.assertNotIn([KEY], self.writes())
                    lines = self.key_lines()
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn(hint, lines[0])
                    self.assertNotIn(SHORT, self.out.getvalue(), "a value was printed")

    def test_production_with_a_valid_value_says_nothing_about_it(self):
        self.with_lines(f"{KEY}={OPERATOR}\n", mode="production")
        self.apply()
        self.assertEqual(self.key_lines(), [])

    def test_an_unattended_run_never_writes_and_names_the_variable(self):
        for line in ("", f"{KEY}={PUBLISHED}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.apply(updater=self.guarded())
                self.assertEqual(self.env_bytes(), self.with_versions({"FUTURE_AGI_VERSION": TARGET}))
                self.assertNotIn([KEY], self.writes())
                lines = self.key_lines()
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("bin/update", lines[0])
                self.assertNotIn(PUBLISHED, self.out.getvalue(), "a value was printed")

    def test_an_automatic_run_never_writes_and_names_the_variable(self):
        for line in ("", f"{KEY}={PUBLISHED}\n"):
            with self.subTest(line=line):
                self.with_lines(line)
                self.assertIsNone(self.apply(self.up_to_date(), updater=self.guarded(automatic=True),
                                             backup_command=None))
                self.assertEqual(self.env_bytes(), self.original)
                self.assertEqual(self.writes(), [])
                lines = self.key_lines()
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("bin/update", lines[0])
                self.assertNotIn(PUBLISHED, self.out.getvalue(), "a value was printed")

    def test_an_unattended_run_with_a_valid_value_says_nothing_about_it(self):
        self.with_lines(f"{KEY}={OPERATOR}\n")
        self.apply(updater=self.guarded())
        self.assertEqual(self.key_lines(), [])

    def original_path(self):
        path = self.root / "original.env"
        path.write_bytes(self.original)
        return path
