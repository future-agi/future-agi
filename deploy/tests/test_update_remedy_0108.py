"""Host-only exercises of the updater's pinned 0108 remedy protocol."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import test_update_apply as fixtures  # noqa: E402
from deploy.update.apply import PostApplyRemedyStopped, Updater  # noqa: E402
from deploy.update.contracts import AutomationPolicy  # noqa: E402
from deploy.update.install import CommandResult, Installation, InstallError  # noqa: E402
from deploy.update.processes import ProcessSupervisor  # noqa: E402

OPERATOR = ("exec", "-T", "-e", "SERVICE_TYPE=bootstrap", "-e", "STARTUP_DB_MUTATION_MODE=operator")
REMEDY = ("python", "manage.py", "update_safety_0108", "--sql", "-")
BACKFILL = ("python", "manage.py", "harness_versions_backfill", "--auto")
PREFIX = "UPDATE-SAFETY-0108 outcome="
CONSTRAINT = "foreign key agentcc_mcp_upstream_client.app_organization_id"
DOC = "docs/release/UPDATE-SAFETY-0108.md"
JUNK = "STUB-DETAIL"
DSN = "postgresql://u:synthetic-PW-MARKER-0108@h/db"
STOPPED = (
    "stopped-sql-changed", "stopped-sql-shape", "stopped-tables-not-found",
    "stopped-schema-mismatch", "stopped-applied-state-mismatch", "stopped-key-count",
    "stopped-key-shape", "stopped-key-action", "stopped-lock-timeout",
    "stopped-statement-timeout", "stopped-no-outcome", "stopped-connection-failed",
    "stopped-database-error", "stopped-commit-unknown",
)
UNKNOWN = ("stopped-runner-failed", "stopped-commit-unknown")


def output(word):
    return f"{JUNK}\n{PREFIX}{word}\n"


class UpdaterRemedyTests(fixtures.UpdaterCase):
    def answer_remedy(self, stdout, code=0, *, raises=None):
        original = self.inst.compose_run
        self.execs = []
        self.remedy_state = []

        def compose_run(*args, check=True, stream=False, timeout=None, input=None):
            if args[:1] == ("exec",):
                self.execs.append((args, input, self.out.getvalue()))
                if args[-len(REMEDY):] == REMEDY:
                    self.remedy_state.append(self.state_snapshot())
                    self.assertFalse(check)
                    self.assertFalse(stream)
                    if raises is not None:
                        raise raises
                    return CommandResult(list(args), code, stdout, DSN + "\n")
            return original(*args, check=check, stream=stream, timeout=timeout, input=input)

        self.inst.compose_run = compose_run

    def assert_private(self, *extra):
        operator = self.out.getvalue() + "\n".join(extra)
        persisted = "\n".join([*(p.read_text() for p in self.state.receipts()), *self.state.journal_texts])
        for sentinel in (JUNK, DSN, "synthetic-PW-MARKER-0108"):
            self.assertNotIn(sentinel, operator)
            self.assertNotIn(sentinel, persisted)

    def test_continue_words_send_pinned_bytes_after_update_and_before_backfill(self):
        for mode, service, word in (("standalone", "app", "applied"),
                                    ("distributed", "backend", "already-cascades"),
                                    ("production", "backend", "not-applicable")):
            with self.subTest(mode=mode, word=word):
                self.build(mode)
                self.answer_remedy(output(word))
                path = self.apply()
                self.assertEqual(path, self.state.receipts()[-1])
                self.assertIsNone(self.journal())
                (cmd, stdin, at_remedy), (backfill, backfill_stdin, at_backfill) = self.execs
                self.assertEqual(cmd, OPERATOR + (service,) + REMEDY)
                self.assertEqual(stdin, self.remedy_sql.read_bytes())
                self.assertEqual(backfill, OPERATOR + (service,) + BACKFILL)
                self.assertIsNone(backfill_stdin)
                updated = f"Updated to v1.1.0. Receipt: {path}\n"
                remedy_line = f"UPDATE-SAFETY-0108 remedy: {word} ({CONSTRAINT})\n"
                self.assertTrue(at_remedy.endswith(updated))
                self.assertTrue(at_backfill.endswith(updated + remedy_line))
                self.assert_private()

    def assert_stopped(self, word, *, remedy_exec=True):
        with self.assertRaises(PostApplyRemedyStopped) as caught:
            self.apply()
        error = caught.exception
        self.assertNotEqual(error.exit_code, 0)
        line = f"UPDATE-SAFETY-0108 remedy stopped: {word}; {CONSTRAINT} was not changed. See {DOC}"
        if word in UNKNOWN:
            line = f"UPDATE-SAFETY-0108 remedy stopped: {word}; the result for {CONSTRAINT} is unknown. See {DOC}"
        self.assertEqual(str(error), line)
        self.assertNotIn("UPDATE-SAFETY-0108", self.out.getvalue())  # CLI emits the exception once.
        self.assertEqual([args for args, _, _ in self.execs], [OPERATOR + ("app",) + REMEDY] if remedy_exec else [])
        receipt = self.last_receipt()
        self.assertEqual(receipt["status"], "succeeded")
        self.assertIsNone(self.journal())
        self.assertIn("Updated to v1.1.0. Receipt: ", self.out.getvalue())
        self.assertEqual(self.inst.running["app"]["image"], "futureagi/standalone:v1.1.0")
        self.assertEqual(self.env_value("FUTURE_AGI_VERSION"), "v1.1.0")
        self.assert_private(str(error))

    def test_each_runner_stop_fails_without_undoing_the_rollout(self):
        for word in STOPPED:
            with self.subTest(word=word):
                self.build()
                self.answer_remedy(output(word), 3)
                self.assert_stopped(word)

    def test_noisy_output_with_a_forged_second_outcome_line_stops_and_records_only_the_fixed_line(self):
        forged = (OutcomeParserTests.STARTUP + f"INFO request {PREFIX}applied {DSN}\n" + output("already-cascades"))
        self.answer_remedy(forged, 0)
        self.assert_stopped("stopped-runner-failed")

    def test_lost_commit_acknowledgement_says_the_result_is_unknown(self):
        self.answer_remedy(output("stopped-commit-unknown"), 3)
        with self.assertRaises(PostApplyRemedyStopped) as caught:
            self.apply()
        self.assertEqual(str(caught.exception),
                         f"UPDATE-SAFETY-0108 remedy stopped: stopped-commit-unknown; the result for {CONSTRAINT} "
                         f"is unknown. See {DOC}")
        self.assertNotIn("not changed", str(caught.exception))

    def test_invalid_runner_output_fails_closed_and_hides_details(self):
        for code, stdout in ((127, JUNK), (0, ""), (0, output("stopped-key-shape")),
                             (3, output("applied")), (9, output("applied")),
                             (3, output("stopped-" + DSN)), (0, output("applied") * 2),
                             (3, output("stopped-runner-failed")), (3, output("stopped-sql-missing")),
                             (0, PREFIX + "applied " + JUNK + "\n")):
            with self.subTest(code=code, stdout=stdout):
                self.build()
                self.answer_remedy(stdout, code)
                self.assert_stopped("stopped-runner-failed")

    def test_raised_exec_is_reported_without_its_exception_text(self):
        self.answer_remedy("", raises=InstallError(f"{JUNK}: {DSN}"))
        self.assert_stopped("stopped-runner-failed")

    def test_changed_or_missing_sql_stops_before_exec(self):
        for word in ("stopped-sql-changed", "stopped-sql-missing"):
            with self.subTest(word=word):
                self.build()
                if word == "stopped-sql-changed":
                    self.remedy_sql.write_bytes(b"changed\n")
                else:
                    self.remedy_sql.unlink()
                self.answer_remedy(output("applied"))
                self.assert_stopped(word, remedy_exec=False)

    def test_stage_dry_run_and_rollback_do_not_start_remedy(self):
        self.answer_remedy(output("applied"))
        self.apply(dry_run=True)
        staged = fixtures.staged_by(self)
        self.rollback(staged)
        self.assertEqual(self.execs, [])
        self.assertNotIn("UPDATE-SAFETY-0108", self.out.getvalue())
        updated = self.apply()
        self.execs.clear()
        self.rollback(updated)
        self.assertEqual(self.execs, [])

    def test_apply_at_the_accepted_release_does_not_retry_the_remedy(self):
        self.answer_remedy(output("stopped-key-action"), 3)
        self.assert_stopped("stopped-key-action")
        self.execs.clear()
        self.assertIsNone(self.apply(self.plan(decision=fixtures.UP_TO_DATE)))
        self.assertEqual(self.execs, [])
        self.assertIn("Nothing to do: this install already runs the release.", self.out.getvalue())

    def state_snapshot(self):
        return {p.relative_to(self.state.path) for p in self.state.path.rglob("*")}

    def test_successful_applies_recheck_without_an_on_disk_marker(self):
        self.answer_remedy(output("already-cascades"))
        for target in ("v1.1.0", "v1.2.0"):
            self.apply(self.plan(target=target))
            self.assertEqual(self.state_snapshot(), self.remedy_state[-1])
        self.assertEqual([args for args, _, _ in self.execs if args[-len(REMEDY):] == REMEDY],
                         [OPERATOR + ("app",) + REMEDY] * 2)

    def guarded_updater(self):
        guard = SimpleNamespace(automatic=None, validate=lambda *args, **kwargs: None)
        return Updater(self.inst, self.updater().settings, self.state, out=self.out, readiness=self.ready,
                       hook_runner=self.hook, automation_guard=guard,
                       guard_context=lambda engine: SimpleNamespace(receipt_metadata={}))

    def test_guarded_apply_rechecks_but_does_not_start_backfill(self):
        self.answer_remedy(output("already-cascades"))
        self.apply(updater=self.guarded_updater())
        self.assertEqual([args for args, _, _ in self.execs], [OPERATOR + ("app",) + REMEDY])
        self.assertIn(f"UPDATE-SAFETY-0108 remedy: already-cascades ({CONSTRAINT})", self.out.getvalue())

    def test_enrolled_automatic_stop_leaves_success_decision_and_does_not_restore(self):
        from deploy.tests.test_update_automation_boundaries import RuntimeComponentWorld
        from deploy.update.recovery import RecoveryLedger

        world = RuntimeComponentWorld(self)
        self.addCleanup(world.close)
        compose = world.case.inst.compose_run
        execs = []

        def answer(*args, **kwargs):
            if args[-len(REMEDY):] != REMEDY:
                return compose(*args, **kwargs)
            execs.append((args, kwargs.get("input"), world.case.out.getvalue()))
            return CommandResult(list(args), 3, output("stopped-key-action"), DSN)

        world.case.inst.compose_run = answer
        with self.assertRaisesRegex(PostApplyRemedyStopped, "stopped-key-action"):
            world.run()
        (args, stdin, at_remedy), = execs
        self.assertEqual(args, OPERATOR + ("app",) + REMEDY)
        self.assertEqual(stdin, world.case.remedy_sql.read_bytes())
        receipt = world.case.state.receipts()[-1]
        self.assertTrue(at_remedy.endswith(f"Updated to v1.1.0. Receipt: {receipt}\n"))
        self.assertEqual(world.case.last_receipt()["status"], "succeeded")
        self.assertIsNone(world.case.journal())
        self.assertEqual(RecoveryLedger.open(world.ledger.directory).direction, "success_decided")
        self.assertEqual(world.engine.automatic_outcome, "succeeded")
        self.assertEqual(world.extractions, 0)
        self.assertEqual(world.creates, ["v1.1.0"])


class RecoveryRecheckTests(UpdaterRemedyTests.__mro__[1]):
    """Updater.recheck_update_safety_0108_locked, the recovery side of the one entry."""

    def recheck(self, factory, phase="success_metadata_committed"):
        from unittest import mock
        ledger = SimpleNamespace(direction="success_decided", phase=phase, checkpoint=mock.Mock())
        engine = self.updater()
        with self.state.lock(automation=True):
            word = engine.recheck_update_safety_0108_locked(factory, ledger=ledger)
        return word, engine.post_apply_remedy, ledger.checkpoint

    def exec_answering(self, stdout, code):
        calls = []

        def compose_run(*args, check=True, stream=False, timeout=None, input=None):
            calls.append((args, input))
            return CommandResult(list(args), code, stdout, DSN + "\n")

        self.inst.compose_run = compose_run
        return calls

    def test_one_run_through_the_shared_entry_marks_succeeded_only_on_a_continue_word(self):
        from unittest import mock
        from deploy.update import remedy_0108
        for stdout, code, word in ((output("applied"), 0, "applied"),
                                   (output("stopped-key-action"), 3, "stopped-key-action"),
                                   (output("stopped-commit-unknown"), 3, "stopped-commit-unknown"),
                                   # A forged second outcome line is unknown: one run, no retry.
                                   (output("applied") + f"INFO {PREFIX}applied\n", 0, "stopped-runner-failed")):
            with self.subTest(word=word):
                calls = self.exec_answering(stdout, code)
                with mock.patch.object(remedy_0108, "run", wraps=remedy_0108.run) as entry:
                    result, line, checkpoint = self.recheck(lambda: self.inst)
                entry.assert_called_once_with(self.inst)
                self.assertEqual(result, word)
                self.assertEqual(line, remedy_0108.operator_line(word))
                self.assertEqual([args for args, _ in calls], [OPERATOR + ("app",) + REMEDY])
                self.assertEqual(calls[0][1], self.remedy_sql.read_bytes())
                if word == "applied":
                    checkpoint.assert_called_once_with("succeeded")
                else:
                    checkpoint.assert_not_called()
                for sentinel in (JUNK, DSN, "synthetic-PW-MARKER-0108"):
                    self.assertNotIn(sentinel, line)

    def test_the_pin_is_checked_before_anything_reaches_compose(self):
        calls = self.exec_answering(output("applied"), 0)
        self.remedy_sql.write_bytes(b"changed\n")
        word, _, checkpoint = self.recheck(lambda: self.inst)
        self.assertEqual((word, calls), ("stopped-sql-changed", []))
        checkpoint.assert_not_called()

    def test_no_live_installation_is_an_unknown_result_without_a_retry(self):
        attempts = []

        def factory():
            attempts.append(1)
            raise InstallError(f"{JUNK}: {DSN}")

        word, line, checkpoint = self.recheck(factory)
        self.assertEqual((word, attempts), ("stopped-runner-failed", [1]))
        self.assertIn("is unknown", line)
        self.assertNotIn(DSN, line)
        checkpoint.assert_not_called()

    def test_only_a_pending_decided_success_may_be_rechecked(self):
        calls = self.exec_answering(output("applied"), 0)
        with self.assertRaises(Exception):
            self.recheck(lambda: self.inst, phase="succeeded")
        self.assertEqual(calls, [])


class OutcomeParserTests(unittest.TestCase):
    STARTUP = ("Watching for file changes with StatReloader\n"
               "INFO 2026-11-28 10:00:00,000 apps OPERATOR startup mode: operator\n")

    def parse(self, stdout, code=0, stderr=""):
        from deploy.update import remedy_0108
        return remedy_0108.parse(CommandResult(["exec"], code, stdout, stderr))

    def test_django_startup_lines_around_one_outcome_line_are_tolerated(self):
        for word, code in (("applied", 0), ("already-cascades", 0), ("stopped-key-action", 3)):
            with self.subTest(word=word):
                stdout = self.STARTUP + f"{PREFIX}{word}\r\n" + "Shutting down\n"
                self.assertEqual(self.parse(stdout, code, stderr=self.STARTUP + DSN + "\n"), word)

    def test_two_outcome_lines_or_none_stop(self):
        for stdout, code, stderr in (
                (self.STARTUP, 0, ""),
                (self.STARTUP + output("applied") + output("applied"), 0, ""),
                (output("applied") + output("already-cascades"), 0, ""),
                (output("stopped-key-action") + output("applied"), 3, ""),
                # A second, forged-looking outcome line inside otherwise noisy stdout.
                (self.STARTUP + f"WARNING echo: {PREFIX}applied\n" + output("applied"), 0, ""),
                (self.STARTUP + f"{PREFIX}applied {JUNK}\n" + output("applied"), 0, ""),
                (self.STARTUP + output("applied") + f"{PREFIX}stopped-{DSN}\n", 0, ""),
                (self.STARTUP + output("applied") + "UPDATE-SAFETY-0108 outcome = applied\n", 0, ""),
                # The runner writes its line only to stdout.
                (output("applied"), 0, f"{PREFIX}applied\n"),
                (self.STARTUP, 0, f"{PREFIX}applied\n"),
                # A Unicode line separator does not make an embedded marker a line of its own.
                (f"INFO record \u2028{PREFIX}applied\u2028 end\n", 0, ""),
                (self.STARTUP + f"INFO record \u2028{PREFIX}applied\u2028 end\n", 0, "")):
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assertEqual(self.parse(stdout, code, stderr), "stopped-runner-failed")


class ProcessInputTests(fixtures.UpdaterCase):
    def test_installation_runs_binary_stdin_over_a_real_subprocess(self):
        self.inst.compose = [sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        payload = b"\x00\xe2\x98\x83\n"
        # Use the production Installation methods without FakeInstallation.run's rejection of raw subprocesses.
        self.inst.run = Installation.run.__get__(self.inst)
        for runner in (subprocess.run, ProcessSupervisor(AutomationPolicy(), docker_context="default", environment={})):
            with self.subTest(runner=type(runner).__name__):
                self.inst.runner = runner
                result = Installation.compose_run(self.inst, "exec", check=False, input=payload)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, payload.decode(), ""))


@unittest.skipUnless(shutil.which("bash"), "bin/update needs bash")
class BinUpdateRemedyTests(unittest.TestCase):
    def run_script(self, word):
        # Run the real wrapper, private-name loader, CLI and apply. The test
        # package init only supplies the existing fake Docker/health/signature
        # fixtures, as in test_update_install_cli's full-stack tests.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            script = root / "bin" / "update"
            shutil.copy2(fixtures.ROOT / "bin" / "update", script)
            package = root / "deploy" / "update"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text(f'''\
from contextlib import ExitStack
from unittest import mock
import sys

__path__.append({str(fixtures.ROOT / 'deploy' / 'update')!r})
from . import __main__ as cli, apply, install, readiness
sys.path.extend([{str(fixtures.ROOT)!r}, {str(HERE)!r}])
import test_update_install_cli as fixtures

class World(fixtures.FullStackProductionTests):
    def manifest(self, version):
        manifest = super().manifest(version)
        manifest['migration']['requires_bootstrap'] = False
        return manifest

original_main = cli.main
remedy_command = {REMEDY!r}

def main(argv):
    assert apply.Updater.__module__ == 'futureagi_update.apply'
    world = World()
    world.setUp()
    def docker(args, **kwargs):
        result = world.engine(args, **kwargs)
        if {word!r} != 'already-cascades' and tuple(args[-len(remedy_command):]) == remedy_command:
            assert result.returncode == 0
            return fixtures.completed(3, {output(word).encode()!r}, {DSN.encode()!r})
        return result
    try:
        argv = ['--root', str(world.root), '--cwd', str(world.root), *argv[4:]]
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(cli, 'Installation', side_effect=lambda root, **kw:
                install.Installation(root, runner=docker, compose=['docker', 'compose'], **kw)))
            stack.enter_context(mock.patch.object(cli, 'Verifier', fixtures.cli.Verifier))
            stack.enter_context(mock.patch.object(apply, 'Readiness', side_effect=lambda inst, out:
                readiness.Readiness(inst, out, probe=lambda url: True, sleep=lambda seconds: None)))
            code = original_main(argv)
        assert [tuple(call[-len(remedy_command):]) for call in world.engine.calls
                if 'update_safety_0108' in call] == [remedy_command]
        assert world.receipts()[-1]['status'] == 'succeeded'
        assert not fixtures.StateDir(world.root).journal_path.exists()
        return code
    finally:
        world.doCleanups()

cli.main = main
''')
            environ = {"PATH": os.defpath, "PYTHON": sys.executable}
            return subprocess.run([str(script), "--production", "apply"], cwd=tmp, env=environ,
                                  capture_output=True, text=True, timeout=45)

    def test_shell_loader_reaches_real_private_apply_and_remedy_with_fake_docker(self):
        result = self.run_script("already-cascades")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"UPDATE-SAFETY-0108 remedy: already-cascades ({CONSTRAINT})", result.stderr)

    def test_shell_returns_nonzero_and_one_sanitized_line_when_remedy_stops(self):
        word = "stopped-key-action"
        result = self.run_script(word)
        self.assertEqual(result.returncode, 2, result.stderr)
        lines = [line for line in (result.stdout + result.stderr).splitlines() if "UPDATE-SAFETY-0108" in line]
        self.assertEqual(lines, [f"UPDATE-SAFETY-0108 remedy stopped: {word}; "
                                 f"{CONSTRAINT} was not changed. See {DOC}"])
        for sentinel in (JUNK, DSN, "synthetic-PW-MARKER-0108", "Traceback"):
            self.assertNotIn(sentinel, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
