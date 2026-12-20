"""Unit and Updater tests for CODE_EXECUTOR_API_TOKEN auto-fill in bin/update."""

from __future__ import annotations

import re
import unittest

from deploy.tests.test_update_apply import BACKUP, OPERATOR_PEPPER, SECRET, UpdaterCase
from deploy.update import executor_token
from deploy.update.apply import Blocked, FailedBeforeRollout
from deploy.update.envfile import read_env

KEY = "CODE_EXECUTOR_API_TOKEN"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
OPERATOR = "operator-chosen-executor-token-" + "q" * 12
SHORT = "short-working-token"
EXPORTED = "synthetic-shell-executor-token-" + "s" * 12


class ExecutorTokenPolicyTests(unittest.TestCase):
    def test_absent_and_empty_request_generate(self):
        self.assertEqual(executor_token.decide({}, {}), executor_token.GENERATE)
        self.assertEqual(executor_token.decide({KEY: ""}, {}), executor_token.GENERATE)
        self.assertEqual(
            executor_token.decide({KEY: "   "}, {}), executor_token.GENERATE
        )

    def test_any_non_empty_existing_token_is_kept(self):
        for val in (SHORT, "x", OPERATOR):
            with self.subTest(val=val):
                self.assertEqual(
                    executor_token.decide({KEY: val}, {}), executor_token.KEEP
                )

    def test_shell_export_rules(self):
        # Usable (even short) export over absent env -> SHELL
        self.assertEqual(executor_token.decide({}, {KEY: SHORT}), executor_token.SHELL)
        self.assertEqual(
            executor_token.decide({}, {KEY: EXPORTED}), executor_token.SHELL
        )
        # Matching export -> KEEP
        self.assertEqual(
            executor_token.decide({KEY: SHORT}, {KEY: SHORT}), executor_token.KEEP
        )
        # Empty/blank export -> refused without leaking
        for blank in ("", "   "):
            with self.assertRaises(executor_token.ExecutorTokenRefused) as caught:
                executor_token.decide({}, {KEY: blank})
            self.assertIn(KEY, str(caught.exception))
        # Differing export over non-empty env -> refused without leaking
        with self.assertRaises(executor_token.ExecutorTokenRefused) as caught:
            executor_token.decide({KEY: OPERATOR}, {KEY: EXPORTED})
        self.assertIn(KEY, str(caught.exception))
        self.assertNotIn(EXPORTED, str(caught.exception))
        self.assertNotIn(OPERATOR, str(caught.exception))


class ExecutorTokenUpdaterTests(UpdaterCase):
    def _env_without_token(self, extra: str = "") -> str:
        return (
            f"SECRET_KEY={SECRET}\n"
            f"FI_API_SECRET_PEPPER={OPERATOR_PEPPER}\n"
            f"AGENTCC_MCP_STATE_KEYS=synthetic-configured-mcp-state-key\n"
            f"FI_COLLECTOR_MEDIA_SECRET=synthetic-configured-media-secret-0123456789\n"
            f"FUTURE_AGI_VERSION=v1.0.0\n"
            f"{extra}"
        )

    def _run_apply(
        self,
        plan=None,
        *,
        stage: bool = False,
        dry_run: bool = False,
        backup_command=BACKUP,
    ):
        plan = self.plan() if plan is None else plan
        return self.updater().apply(
            lambda _history: plan,
            {"version": plan["target_version"]},
            allow_no_backup=False,
            backup_command=backup_command,
            dry_run=dry_run,
            stage=stage,
        )

    def test_absent_and_empty_generate_64_hex_after_backup_and_are_idempotent(self):
        for extra in ("", f"{KEY}=\n"):
            with self.subTest(extra=extra):
                self.build(env_text=self._env_without_token(extra))
                self.apply()
                env_after = read_env(self.env_path)
                token = env_after[KEY]
                self.assertRegex(token, HEX64)
                self.assertNotIn(token, self.out.getvalue())
                self.assertIn(KEY, self.out.getvalue())
                # Backup hook ran BEFORE the token was written.
                self.assertNotIn(token.encode(), self.hook.observed[0]["env"])

                # Second update preserves the generated token unchanged.
                self.out.seek(0)
                self.out.truncate(0)
                self.apply(self.plan(target="v1.2.0"))
                self.assertEqual(read_env(self.env_path)[KEY], token)
                self.assertNotIn(f"Generated {KEY}", self.out.getvalue())

    def test_existing_short_and_long_tokens_are_kept_byte_for_byte(self):
        for val in (SHORT, OPERATOR):
            with self.subTest(val=val):
                text = self._env_without_token(f"{KEY}={val}\n")
                self.build(env_text=text)
                self.apply()
                self.assertEqual(
                    self.env_bytes(),
                    text.replace(
                        "FUTURE_AGI_VERSION=v1.0.0", "FUTURE_AGI_VERSION=v1.1.0"
                    ).encode(),
                )
                self.assertNotIn(KEY, self.out.getvalue())

    def test_refused_run_never_mutates_env(self):
        text = self._env_without_token()
        self.build(env_text=text)
        before = self.env_bytes()
        with self.assertRaises(Blocked):
            self.apply(backup_command=None, allow_no_backup=False)
        self.assertEqual(self.env_bytes(), before)

    def test_failing_backup_hook_never_mutates_env(self):
        text = self._env_without_token()
        self.build(env_text=text)
        before = self.env_bytes()
        self.hook.returncode = 1
        with self.assertRaises(FailedBeforeRollout):
            self.apply()
        self.assertEqual(self.env_bytes(), before)

    def test_dry_run_and_stage_never_write_token(self):
        text = self._env_without_token()
        self.build(env_text=text)
        before = self.env_bytes()
        self._run_apply(dry_run=True)
        self.assertEqual(self.env_bytes(), before)

        self.build(env_text=text)
        self._run_apply(stage=True)
        self.assertNotIn(KEY, read_env(self.env_path))
        self.assertNotIn(KEY, self.out.getvalue())

    def test_blank_or_differing_shell_export_refuses_without_mutating_env(self):
        for extra, env_map, secret in (
            ("", {KEY: ""}, ""),
            (f"{KEY}={OPERATOR}\n", {KEY: EXPORTED}, EXPORTED),
        ):
            with self.subTest(secret=secret):
                text = self._env_without_token(extra)
                self.build(env_text=text)
                self.inst.environ.update(env_map)
                before = self.env_bytes()
                with self.assertRaises(Blocked) as caught:
                    self.apply()
                self.assertIn(KEY, str(caught.exception))
                if secret:
                    self.assertNotIn(secret, str(caught.exception))
                self.assertEqual(self.env_bytes(), before)

    def test_usable_shell_export_over_absent_env_keeps_file_and_notes(self):
        text = self._env_without_token()
        self.build(env_text=text)
        self.inst.environ[KEY] = SHORT
        self.apply()
        self.assertNotIn(KEY, read_env(self.env_path))
        self.assertIn(KEY, self.out.getvalue())
        self.assertNotIn(SHORT, self.out.getvalue())

    def test_production_refusal_does_not_emit_note_before_refusal(self):
        text = self._env_without_token()
        self.build("production", env_text=text)
        before = self.env_bytes()
        with self.assertRaises(Blocked):
            self.apply(backup_command=None, allow_no_backup=False)
        self.assertNotIn(KEY, self.out.getvalue())
        self.assertEqual(self.env_bytes(), before)

    def test_production_stage_never_writes_and_apply_generates_token(self):
        text = self._env_without_token()
        self.build("production", env_text=text)
        self._run_apply(stage=True)
        self.assertNotIn(KEY, read_env(self.env_path))
        self.assertNotIn(KEY, self.out.getvalue())

        self.out.seek(0)
        self.out.truncate(0)
        plan = self.plan()
        plan["resume"] = True
        self._run_apply(plan=plan)
        token = read_env(self.env_path)[KEY]
        self.assertRegex(token, HEX64)
        self.assertNotIn(token, self.out.getvalue())
        self.assertIn(KEY, self.out.getvalue())

        # Subsequent production apply preserves the generated token unchanged.
        self.out.seek(0)
        self.out.truncate(0)
        plan2 = self.plan(target="v1.2.0")
        plan2["resume"] = True
        self._run_apply(plan=plan2)
        self.assertEqual(read_env(self.env_path)[KEY], token)
        self.assertNotIn(f"Generated {KEY}", self.out.getvalue())

    def test_unattended_automatic_apply_generates_token_atomically(self):
        import hashlib
        from deploy.update.apply import Updater
        from deploy.update.contracts import ReasonCode
        from deploy.update.orchestrator import GuardRefused
        from deploy.update.settings import load_settings

        class _AllowGuard:
            def __init__(self, approved_sha: str):
                self.approved_env_sha256 = approved_sha
                self.automatic = None
                self.events = []

            def validate(self, boundary, context):
                self.events.append(boundary)

            def metadata(self):
                return {"policy_sha256": "0" * 64, "run_mode": "unattended"}

        def _make_unattended_updater(guard):
            settings = load_settings(
                self.root,
                {"FUTURE_AGI_UPDATE_BACKUP_COMMAND": BACKUP},
                environ={},
            )
            return Updater(
                self.inst,
                settings,
                self.state,
                out=self.out,
                readiness=self.ready,
                hook_runner=self.hook,
                automation_guard=guard,
                guard_context=lambda _engine: "locked",
            )

        text = self._env_without_token()
        self.build(env_text=text)
        approved_sha = hashlib.sha256(self.env_bytes()).hexdigest()
        guard = _AllowGuard(approved_sha)
        updater = _make_unattended_updater(guard)
        plan = self.plan()
        updater.apply(
            lambda _history: plan,
            {"version": plan["target_version"]},
            allow_no_backup=False,
            backup_command=BACKUP,
        )
        token = read_env(self.env_path)[KEY]
        self.assertRegex(token, HEX64)
        self.assertNotIn(token, self.out.getvalue())
        self.assertIn(KEY, self.out.getvalue())

        # Conflicting shell export under unattended guard raises GuardRefused without mutating env.
        self.build(env_text=self._env_without_token(f"{KEY}={OPERATOR}\n"))
        self.inst.environ[KEY] = EXPORTED
        before = self.env_bytes()
        guard2 = _AllowGuard(hashlib.sha256(before).hexdigest())
        updater2 = _make_unattended_updater(guard2)
        with self.assertRaises(GuardRefused) as caught:
            updater2.apply(
                lambda _history: self.plan(),
                {"version": self.plan()["target_version"]},
                allow_no_backup=False,
                backup_command=BACKUP,
            )
        self.assertEqual(caught.exception.reason_code, ReasonCode.REQUIRED_ENV_MISSING)
        self.assertEqual(self.env_bytes(), before)
