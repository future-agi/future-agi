"""Unit tests for CODE_EXECUTOR_API_TOKEN auto-fill in bin/update (deploy/update/executor_token.py)."""

from __future__ import annotations

import io
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from deploy.update import executor_token
from deploy.update.apply import Blocked
from deploy.update.envfile import read_env
from deploy.update.receipt import secret_values

KEY = "CODE_EXECUTOR_API_TOKEN"
HEX64 = re.compile(r"[0-9a-f]{64}")
OPERATOR = "operator-chosen-executor-token-" + "q" * 12
SHORT = "short-" + "x" * 25
EXPORTED = "synthetic-shell-executor-token-" + "s" * 12


class _FakeInstallation:
    def __init__(self, root: Path, env_file: Path, *, production: bool = False, environ: dict | None = None):
        self.root = root
        self.env_file = env_file
        self.production = production
        self.environ = dict(environ or {})
        self.env = read_env(env_file)

    def relative(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def reload_env(self) -> None:
        self.env = read_env(self.env_file)


class ExecutorTokenPolicyAndApplyTests(unittest.TestCase):
    def _make_inst(self, env_text: str, *, production: bool = False, environ: dict | None = None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env_name = "deploy/.env.production" if production else ".env"
        env_file = root / env_name
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(env_text, encoding="utf-8")
        inst = _FakeInstallation(root, env_file, production=production, environ=environ)
        state = SimpleNamespace(secrets=secret_values(inst.env))
        out = io.StringIO()
        return inst, state, out

    def test_absent_empty_and_short_values_generate_64_hex_and_are_idempotent(self):
        for initial in ("SECRET_KEY=abc\n", f"SECRET_KEY=abc\n{KEY}=\n", f"SECRET_KEY=abc\n{KEY}={SHORT}\n"):
            with self.subTest(initial=initial):
                inst, state, out = self._make_inst(initial)
                changed = executor_token.ensure_for_apply(inst, state, out=out)
                self.assertTrue(changed)
                val = read_env(inst.env_file)[KEY]
                self.assertRegex(val, HEX64)
                self.assertNotIn(val, out.getvalue())
                self.assertIn(KEY, out.getvalue())

                before_bytes = inst.env_file.read_bytes()
                out2 = io.StringIO()
                changed2 = executor_token.ensure_for_apply(inst, state, out=out2)
                self.assertFalse(changed2)
                self.assertEqual(inst.env_file.read_bytes(), before_bytes)
                self.assertEqual(out2.getvalue(), "")

    def test_valid_operator_value_is_kept_byte_for_byte(self):
        inst, state, out = self._make_inst(f"SECRET_KEY=abc\n{KEY}={OPERATOR}\n")
        before = inst.env_file.read_bytes()
        changed = executor_token.ensure_for_apply(inst, state, out=out)
        self.assertFalse(changed)
        self.assertEqual(inst.env_file.read_bytes(), before)
        self.assertEqual(out.getvalue(), "")

    def test_weak_or_differing_shell_export_refuses_without_leaking_value(self):
        for env_text, env_map, secret in (
            ("SECRET_KEY=abc\n", {KEY: SHORT}, SHORT),
            (f"SECRET_KEY=abc\n{KEY}={OPERATOR}\n", {KEY: EXPORTED}, EXPORTED),
        ):
            with self.subTest(secret=secret):
                inst, state, out = self._make_inst(env_text, environ=env_map)
                before = inst.env_file.read_bytes()
                with self.assertRaises(Blocked) as caught:
                    executor_token.ensure_for_apply(inst, state, out=out)
                self.assertIn(KEY, str(caught.exception))
                self.assertNotIn(secret, str(caught.exception))
                self.assertEqual(inst.env_file.read_bytes(), before)

    def test_strong_shell_export_over_absent_env_keeps_file_and_notes(self):
        inst, state, out = self._make_inst("SECRET_KEY=abc\n", environ={KEY: EXPORTED})
        before = inst.env_file.read_bytes()
        changed = executor_token.ensure_for_apply(inst, state, out=out)
        self.assertFalse(changed)
        self.assertEqual(inst.env_file.read_bytes(), before)
        self.assertIn(KEY, out.getvalue())
        self.assertNotIn(EXPORTED, out.getvalue())

    def test_dry_run_and_stage_never_mutate(self):
        for flags in ({"dry_run": True}, {"stage": True}):
            inst, state, out = self._make_inst("SECRET_KEY=abc\n")
            before = inst.env_file.read_bytes()
            changed = executor_token.ensure_for_apply(inst, state, out=out, **flags)
            self.assertFalse(changed)
            self.assertEqual(inst.env_file.read_bytes(), before)

    def test_production_never_writes_and_names_setup(self):
        inst, state, out = self._make_inst("SECRET_KEY=abc\n", production=True)
        before = inst.env_file.read_bytes()
        changed = executor_token.ensure_for_apply(inst, state, out=out)
        self.assertFalse(changed)
        self.assertEqual(inst.env_file.read_bytes(), before)
        self.assertIn(KEY, out.getvalue())
        self.assertIn("deploy/setup.sh", out.getvalue())
