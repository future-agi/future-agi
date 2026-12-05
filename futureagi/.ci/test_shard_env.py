"""The shard Python environment is built once per run (the shard-env job of
backend-ci.yml) and a shard takes it only when it was built under the shard's
own key; anything else installs it in the shard exactly as before
(.github/actions/backend-test-packages/environment/venv.sh)."""

import hashlib
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
ACTION = ROOT / ".github/actions/backend-test-packages/environment"
VERSION = ".".join(map(str, sys.version_info[:3]))
KEY = "backend-shard-venv-" + "a" * 64
# A uv that answers `--version` and, only for the runner's own interpreter
# (`python find --system $UV_PYTHON`), FAKE_INTERPRETER; empty means none.
FAKE_UV = """case "$1" in
  --version) [ -n "$FAKE_UV" ] || exit 1; echo "uv $FAKE_UV" ;;
  python)
    [ "$2 $3 $4" = "find --system $UV_PYTHON" ] || exit 3
    [ -n "$FAKE_INTERPRETER" ] || exit 2
    echo "$FAKE_INTERPRETER" ;;
  *) exit 2 ;;
esac"""


def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def clean_env(**extra):
    """The test's environment without the runner's own UV_* settings."""
    env = {
        name: value for name, value in os.environ.items() if not name.startswith("UV_")
    }
    env.update(extra)
    return {name: value for name, value in env.items() if value is not None}


def jobs(workflow):
    body = workflow.split("\njobs:\n", 1)[1]
    names = re.findall(r"^  ([a-z0-9-]+):$", body, re.MULTILINE)
    parts = re.split(r"^  [a-z0-9-]+:$", body, flags=re.MULTILINE)[1:]
    return dict(zip(names, parts, strict=True))


def step(text, marker, indent):
    """The one step of a job (indent 6) or composite action (indent 4) naming marker."""
    (found,) = [s for s in text.split("\n" + " " * indent + "- ") if marker in s]
    return found


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()

    def tool(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)


class KeyTest(Workspace):
    """Every input that decides what `uv sync` installs is in the key."""

    def setUp(self):
        super().setUp()
        self.actions = self.dir / "environment"
        self.actions.mkdir()
        for name in ("action.yml", "setup.sh", "venv.sh"):
            shutil.copy(ACTION / name, self.actions / name)
        self.work = self.dir / "futureagi"
        self.work.mkdir()
        for name in ("uv.lock", "pyproject.toml", "uv.toml"):
            (self.work / name).write_text(f"{name}\n")
        self.tool("uv", FAKE_UV)
        self.summary = self.dir / "summary"
        self.env = clean_env(
            PATH=f"{self.bin}:{os.environ['PATH']}",
            FAKE_UV="0.13.9",
            FAKE_INTERPRETER="/usr/bin/python3.12",
            UV_PYTHON="3.12.3",
            PROFILE="baseline",
            ImageVersion="20261130.1",
            RUNNER_OS="Linux",
            RUNNER_ARCH="X64",
            GITHUB_STEP_SUMMARY=str(self.summary),
        )

    def run_key(self, cwd=None, **env):
        return subprocess.run(
            ["bash", str(self.actions / "venv.sh"), "key"],
            cwd=cwd or self.work,
            env=clean_env(**{**self.env, **env}),
            capture_output=True,
            text=True,
        )

    def key(self, cwd=None, **env):
        result = self.run_key(cwd, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"\Akey=backend-shard-venv-[0-9a-f]{64}\n\Z")
        return result.stdout

    def test_the_same_inputs_give_the_same_key(self):
        self.assertEqual(self.key(), self.key())

    def test_every_runner_and_tool_input_changes_the_key(self):
        base = self.key()
        for name, value in {
            "FAKE_UV": "0.13.10",  # uv --version
            "FAKE_INTERPRETER": "/opt/python/3.12.3/bin/python3.12",
            "UV_PYTHON": "3.12.4",
            "PROFILE": "tuned",
            "ImageVersion": "20261207.1",
            "RUNNER_OS": "macOS",
            "RUNNER_ARCH": "ARM64",
            # Any UV_* setting a job adds changes what an install produces.
            "UV_COMPILE_BYTECODE": "0",
            "UV_LINK_MODE": "hardlink",
        }.items():
            with self.subTest(changed=name):
                self.assertNotEqual(self.key(**{name: value}), base)

    def test_every_file_input_changes_the_key(self):
        base = self.key()
        files = [self.work / n for n in ("uv.lock", "pyproject.toml", "uv.toml")]
        files += [self.actions / n for n in ("action.yml", "setup.sh", "venv.sh")]
        for path in files:
            with self.subTest(changed=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"\n# changed\n")
                try:
                    self.assertNotEqual(self.key(), base)
                finally:
                    path.write_bytes(original)
        self.assertEqual(self.key(), base)

    def test_the_workspace_path_changes_the_key(self):
        # The environment's scripts name their interpreter by absolute path.
        elsewhere = self.dir / "elsewhere" / "futureagi"
        shutil.copytree(self.work, elsewhere)
        self.assertNotEqual(self.key(cwd=elsewhere), self.key())

    def test_a_missing_input_fails_the_key_instead_of_dropping_out(self):
        for name in (
            "UV_PYTHON",
            "PROFILE",
            "ImageVersion",
            "RUNNER_OS",
            "RUNNER_ARCH",
        ):
            with self.subTest(missing=name):
                result = self.run_key(**{name: None})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("key=", result.stdout)
        with self.subTest(failed="uv --version"):
            result = self.run_key(FAKE_UV="")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("key=", result.stdout)
        (self.work / "uv.lock").unlink()
        with self.subTest(missing="uv.lock"):
            result = self.run_key()
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("key=", result.stdout)

    def test_no_system_interpreter_gives_no_key_without_failing_the_job(self):
        # No key: the build job packs nothing and no shard fetches anything.
        # Not a failure: the key step is not soft, and the install still works
        # on a uv-managed Python.
        result = self.run_key(FAKE_INTERPRETER="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(
            "::notice title=Shard environment::No system Python 3.12.3", result.stderr
        )
        self.assertIn("no system Python 3.12.3 here; no key.", self.summary.read_text())

    def test_the_key_names_the_system_interpreter_it_was_built_on(self):
        self.key()
        self.assertIn(
            "keyed on the system interpreter /usr/bin/python3.12.",
            self.summary.read_text(),
        )


class PackRestoreTest(Workspace):
    """A shard restores the build job's archive only under its own key and a
    working interpreter; every rejection leaves no .venv (the full install)."""

    def setUp(self):
        super().setUp()
        self.build = self.dir / "build"
        (self.build / ".venv/bin").mkdir(parents=True)
        (self.build / ".venv/bin/python").symlink_to(sys.executable)
        (self.build / ".venv/installed").write_text("from uv.lock\n")
        self.shard = self.dir / "shard"
        self.shard.mkdir()
        self.handoff = self.dir / "handoff"
        self.output = self.dir / "output"
        # The build job's .venv links this test's interpreter, which the fake
        # uv reports as the runner's system Python.
        self.tool("uv", FAKE_UV)
        self.env = clean_env(
            PATH=f"{self.bin}:{os.environ['PATH']}",
            FAKE_UV="0.13.9",
            FAKE_INTERPRETER=sys.executable,
            KEY=KEY,
            OFFERED="backend-shard-venv",
            OFFERED_KEY=KEY,
            FETCHED="success",
            UV_PYTHON=VERSION,
            GITHUB_OUTPUT=str(self.output),
            GITHUB_STEP_SUMMARY=str(self.dir / "summary"),
        )

    def venv_sh(self, cwd, *args, **env):
        return subprocess.run(
            ["bash", str(ACTION / "venv.sh"), *args],
            cwd=cwd,
            env=clean_env(**{**self.env, **env}),
            capture_output=True,
            text=True,
        )

    def pack(self):
        """Pack as the build job does; the shards are then offered the digest
        pack reported, as shard-env's job output carries it."""
        self.output.write_text("")
        result = self.venv_sh(self.build, "pack", str(self.handoff))
        self.assertEqual(result.returncode, 0, result.stderr)
        (line,) = self.output.read_text().splitlines()
        self.assertRegex(line, r"\Asha256=[0-9a-f]{64}\Z")
        self.env["OFFERED_SHA256"] = line.removeprefix("sha256=")
        return self.env["OFFERED_SHA256"]

    def restore(self, **env):
        self.output.write_text("")
        result = self.venv_sh(self.shard, "restore", str(self.handoff), **env)
        # Restoring never fails the shard: a rejection only means installing.
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def hand_over(self, *paths):
        """An archive of paths in the build directory handed over as pack
        would, for contents pack itself refuses to produce."""
        self.handoff.mkdir()
        archive = self.handoff / "venv.tar.zst"
        subprocess.run(
            "tar -cf - "
            + " ".join(map(shlex.quote, paths))
            + " | zstd -q -o "
            + shlex.quote(str(archive)),
            shell=True,
            cwd=self.build,
            check=True,
        )
        (self.handoff / "key").write_text(KEY + "\n")
        self.env["OFFERED_SHA256"] = sha256(archive)

    def assert_installs_as_before(self, result, reason):
        self.assertEqual(self.output.read_text(), "restored=false\n")
        self.assertFalse((self.shard / ".venv").exists())
        self.assertIn(
            "::warning title=Shard environment::Not restored (" + reason, result.stdout
        )

    def test_the_environment_built_under_this_key_is_restored(self):
        digest = self.pack()
        # The digest is pack's output (a job output), not part of the handoff.
        self.assertEqual(
            sorted(p.name for p in self.handoff.iterdir()), ["key", "venv.tar.zst"]
        )
        self.assertEqual((self.handoff / "key").read_text(), KEY + "\n")
        self.assertEqual(digest, sha256(self.handoff / "venv.tar.zst"))
        self.restore()
        self.assertEqual(self.output.read_text(), "restored=true\n")
        self.assertEqual((self.shard / ".venv/installed").read_text(), "from uv.lock\n")
        self.assertTrue(os.access(self.shard / ".venv/bin/python", os.X_OK))
        # The archive's disk is given back before the install and the tests.
        self.assertFalse(self.handoff.exists())

    def test_a_job_offered_nothing_installs_without_a_warning(self):
        # The control and cloud suite jobs, or a run whose build failed.
        result = self.restore(OFFERED="", OFFERED_KEY="", FETCHED="skipped")
        self.assertEqual(self.output.read_text(), "restored=false\n")
        self.assertFalse((self.shard / ".venv").exists())
        self.assertNotIn("::warning", result.stdout)
        self.assertIn(
            "Shard environment: none offered; installed here.\n",
            (self.dir / "summary").read_text(),
        )

    def test_an_offer_under_another_key_is_named(self):
        # Usually the build job ran on another runner image release; the
        # action does not even download it.
        result = self.restore(
            OFFERED_KEY="backend-shard-venv-" + "c" * 64, FETCHED="skipped"
        )
        self.assert_installs_as_before(result, "it was built under another key")

    def test_a_failed_download_is_named(self):
        result = self.restore(FETCHED="failure")
        self.assert_installs_as_before(result, "the download failed")

    def test_an_archive_built_under_another_key_is_not_used(self):
        # The offer named this key, but the archive itself records another.
        self.pack()
        result = self.restore(
            KEY="backend-shard-venv-" + "b" * 64,
            OFFERED_KEY="backend-shard-venv-" + "b" * 64,
        )
        self.assert_installs_as_before(result, "it was built from other inputs")

    def test_an_incomplete_or_missing_handoff_is_not_used(self):
        self.pack()
        (self.handoff / "venv.tar.zst").unlink()
        result = self.restore()
        self.assert_installs_as_before(result, "the prepared environment is incomplete")
        result = self.restore()  # the directory itself is gone now
        self.assert_installs_as_before(result, "the prepared environment is incomplete")

    def test_an_archive_whose_bytes_differ_from_the_offered_digest_is_not_used(self):
        # Key file intact, archive swapped for another valid environment: the
        # key identifies the inputs, only the digest authenticates the bytes.
        self.pack()
        other = self.dir / "other"
        (other / ".venv/bin").mkdir(parents=True)
        (other / ".venv/bin/python").symlink_to(sys.executable)
        (other / ".venv/installed").write_text("not from uv.lock\n")
        subprocess.run(
            "tar -cf - .venv | zstd -q -f -o "
            + shlex.quote(str(self.handoff / "venv.tar.zst")),
            shell=True,
            cwd=other,
            check=True,
        )
        result = self.restore()
        self.assert_installs_as_before(result, "its archive digest does not match")

    def test_an_archive_without_a_well_formed_digest_is_not_used(self):
        for offered in ("", "0" * 63, "A" * 64, "g" * 64):
            with self.subTest(offered=offered):
                self.pack()
                result = self.restore(OFFERED_SHA256=offered)
                self.assert_installs_as_before(result, "no archive digest was offered")

    def test_a_corrupt_archive_is_removed_and_installed_instead(self):
        self.pack()
        archive = self.handoff / "venv.tar.zst"
        archive.write_bytes(b"not an archive")
        with self.subTest(digest="as packed"):
            result = self.restore()
            self.assert_installs_as_before(result, "its archive digest does not match")
        # Even bytes with the offered digest are checked as they unpack.
        self.pack()
        archive.write_bytes(b"not an archive")
        with self.subTest(digest="of the corrupt bytes"):
            result = self.restore(OFFERED_SHA256=sha256(archive))
            self.assert_installs_as_before(result, "the archive did not unpack")

    def test_an_interpreter_that_does_not_run_is_removed(self):
        python = self.build / ".venv/bin/python"
        python.unlink()
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        self.hand_over(".venv")
        result = self.restore()
        self.assert_installs_as_before(
            result, "its interpreter is missing or is not Python " + VERSION
        )

    def test_an_interpreter_of_another_version_is_removed(self):
        self.pack()
        result = self.restore(UV_PYTHON="2.7.18")
        self.assert_installs_as_before(
            result, "its interpreter is missing or is not Python 2.7.18"
        )

    def test_an_existing_environment_is_left_alone(self):
        self.pack()
        (self.shard / ".venv").mkdir()
        (self.shard / ".venv/mine").write_text("keep\n")
        result = self.restore()
        self.assertEqual(self.output.read_text(), "restored=false\n")
        self.assertIn("Not restored (.venv already exists)", result.stdout)
        self.assertEqual((self.shard / ".venv/mine").read_text(), "keep\n")
        self.assertFalse((self.shard / ".venv/installed").exists())

    def test_only_the_environment_is_unpacked(self):
        # Nothing but .venv leaves the archive, whatever else it holds: the
        # shard's checkout (and its private package on internal runs) stays.
        (self.build / "ee/cloud").mkdir(parents=True)
        (self.build / "ee/cloud/x").write_text("from the archive\n")
        self.hand_over(".venv", "ee")
        (self.shard / "ee/cloud").mkdir(parents=True)
        (self.shard / "ee/cloud/x").write_text("checked out\n")
        self.restore()
        self.assertEqual(self.output.read_text(), "restored=true\n")
        self.assertEqual((self.shard / "ee/cloud/x").read_text(), "checked out\n")

    def test_the_private_package_is_never_packed(self):
        (self.build / "ee/cloud").mkdir(parents=True)
        result = self.venv_sh(self.build, "pack", str(self.handoff))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to pack", result.stderr)
        self.assertFalse((self.handoff / "venv.tar.zst").exists())

    def test_only_an_environment_on_the_system_interpreter_is_packed(self):
        # One built on a Python uv downloaded would match every shard's key,
        # be fetched by all of them and then be rejected by each.
        elsewhere = self.dir / "python-elsewhere"
        elsewhere.write_text("#!/bin/sh\nexit 0\n")
        elsewhere.chmod(0o755)
        for name, interpreter in {
            "another interpreter": str(elsewhere),
            "no system interpreter": "",
        }.items():
            with self.subTest(name):
                self.output.write_text("")
                result = self.venv_sh(
                    self.build, "pack", str(self.handoff), FAKE_INTERPRETER=interpreter
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    ".venv/bin/python is not the system Python "
                    + VERSION
                    + "; refusing to pack",
                    result.stderr,
                )
                self.assertFalse((self.handoff / "venv.tar.zst").exists())
                self.assertEqual(self.output.read_text(), "")

    def test_usage_errors_fail(self):
        for args in ((), ("restore",), ("pack",), ("unknown",)):
            with self.subTest(args=args):
                self.assertNotEqual(self.venv_sh(self.shard, *args).returncode, 0)


class BuildOnlySetupTest(Workspace):
    """The build job runs the shards' own setup.sh, without services."""

    def setUp(self):
        super().setUp()
        self.calls = self.dir / "calls"
        self.tool("uv", 'echo "uv $*" >> "$RUNNER_TEMP/calls"; exit "$SYNC_STATUS"')
        self.tool("docker", 'echo "docker $*" >> "$RUNNER_TEMP/calls"; exit 0')
        (self.dir / ".venv/bin").mkdir(parents=True)
        python = self.dir / ".venv/bin/python"
        python.write_text("#!/bin/sh\nexit 0\n")
        python.chmod(0o755)
        (self.dir / "backend-setup-start").write_text("0\n")
        self.github_env = self.dir / "github-env"

    def run_setup(self, **env):
        self.calls.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(ACTION / "setup.sh")],
            cwd=self.dir,
            env=clean_env(
                **{
                    "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(self.dir),
                    "GITHUB_ENV": str(self.github_env),
                    "GITHUB_STEP_SUMMARY": str(self.dir / "summary"),
                    "UV_PYTHON": "3.12.3",
                    "SYNC_STATUS": "0",
                    "SERVICES": None,
                    **env,
                }
            ),
            capture_output=True,
            text=True,
        )

    def calls_made(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_the_build_job_syncs_and_starts_no_service(self):
        for profile in ("baseline", "overlap", "tuned"):
            with self.subTest(profile=profile):
                result = self.run_setup(PROFILE=profile, SERVICES="false")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.calls_made()
                self.assertEqual(len(calls), 1)
                self.assertIn(
                    "uv sync --frozen --all-extras --no-install-package en-core-web-sm",
                    calls[0],
                )
                self.assertIn("not started (environment build only)", result.stdout)
                # The build job's pack step finds the system interpreter for
                # this version through the job environment (venv.sh pack).
                self.assertIn(
                    "UV_PYTHON=3.12.3\n", self.github_env.read_text().splitlines(True)
                )

    def test_a_failed_sync_still_fails_the_build(self):
        result = self.run_setup(PROFILE="baseline", SERVICES="false", SYNC_STATUS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dependency sync=1 service health=0", result.stderr)
        self.assertFalse(any(c.startswith("docker") for c in self.calls_made()))

    def test_shards_still_start_their_services_by_default(self):
        result = self.run_setup(PROFILE="baseline")
        self.assertEqual(result.returncode, 0, result.stderr)
        ups = [c for c in self.calls_made() if c.startswith("docker")]
        self.assertEqual(len(ups), 1)
        self.assertIn("up -d --wait --wait-timeout 180", ups[0])

    def test_an_unknown_services_value_fails_before_the_sync(self):
        result = self.run_setup(PROFILE="baseline", SERVICES="no")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls_made(), [])


class WiringTest(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        self.jobs = jobs(self.workflow)
        self.build = self.jobs["shard-env"]
        self.shard = self.jobs["test"]
        self.action = (ACTION / "action.yml").read_text()
        self.setup = (ACTION / "setup.sh").read_text()

    def test_the_build_job_runs_exactly_when_the_shards_do(self):
        # The shards' condition names changes and plan itself (shard-runner),
        # so a failed or skipped build job never skips them: they install
        # their own. The build job runs on the shards' backend term.
        def condition(job):
            return re.search(r"\n    if: (.+)\n", job).group(1)

        backend = "needs.changes.outputs.backend == 'true'"
        self.assertEqual(condition(self.build), backend)
        self.assertIn(backend, condition(self.shard))
        self.assertNotIn("shard-env", condition(self.shard))
        self.assertIn("\n    needs: changes\n", self.build)
        self.assertIn(
            "\n    needs: [changes, plan, shard-env, shard-runner]\n", self.shard
        )
        # The other profiles are gated inside the action, never on the job.
        self.assertIn("profile: ${{ inputs.backend_setup || 'baseline' }}", self.build)

    def test_the_build_job_never_decides_the_required_check(self):
        gate = (
            self.jobs["backend-tests"].split("    needs:", 1)[1].split("    if:", 1)[0]
        )
        self.assertNotIn("shard-env", gate)
        self.assertNotIn("shard-env", self.jobs["backend-tests"])
        # Every step that can fail is soft and bounded: a failed build costs
        # the shards only their own install.
        for marker in ("id: env\n", "id: pack\n", "id: upload\n", "id: report\n"):
            with self.subTest(step=marker):
                found = step(self.build, marker, 6)
                self.assertIn("continue-on-error: true\n", found)
                self.assertRegex(found, r"timeout-minutes: \d+\n")

    def test_the_build_job_outlasts_all_its_step_caps(self):
        # A failed job (not step) turns the run red and hands the shards
        # nothing, so the job's own timeout must never be what ends it: it sits
        # 10 minutes or more above every step cap together, leaving room for
        # the checkout and the post steps (uv and apt caches) after the handoff.
        job_cap = int(re.search(r"\n    timeout-minutes: (\d+)\n", self.build).group(1))
        steps = self.build.split("\n    steps:\n", 1)[1].split("\n      - ")
        capped = {}
        for text in steps:
            found = re.search(r"\n        timeout-minutes: (\d+)\n", text)
            if found:
                capped[text.split("\n", 1)[0]] = int(found.group(1))
            else:
                # Only the checkout and the one-line handoff run uncapped.
                self.assertTrue(
                    text.lstrip("- ").startswith("uses: actions/checkout@")
                    or "id: handoff\n" in text,
                    text,
                )
        self.assertEqual(len(capped), 4, capped)
        self.assertGreaterEqual(job_cap, sum(capped.values()) + 10, capped)

    def test_paired_timing_runs_build_nothing(self):
        # workflow_dispatch sets inputs.backend_setup: its baseline shards are
        # then offered nothing and time the full install beside overlap and
        # tuned. Every other event (push, pull request, queue and retarget
        # calls) leaves it unset and builds.
        for marker in ("id: env\n", "id: report\n"):
            with self.subTest(step=marker):
                self.assertIn(
                    "        if: ${{ !inputs.backend_setup }}\n",
                    step(self.build, marker, 6),
                )
        self.assertIn(
            "if: steps.env.outcome == 'success' && steps.env.outputs.key != ''",
            step(self.build, "id: pack\n", 6),
        )
        events = self.workflow.split("\njobs:\n", 1)[0]
        called, dispatched = events.split("\n  workflow_call:\n", 1)[1].split(
            "\n  workflow_dispatch:\n", 1
        )
        self.assertIn("      backend_setup:\n", dispatched)
        self.assertNotIn("backend_setup", called)

    def test_a_lost_handoff_is_reported_by_the_build_job(self):
        report = step(self.build, "id: report\n", 6)
        self.assertIn("HANDED: ${{ steps.handoff.outcome }}", report)
        self.assertIn("if [[ $HANDED != success ]]; then", report)
        self.assertIn(
            "::warning title=Shard environment::Not handed to the shards", report
        )
        self.assertIn('df -h "$RUNNER_TEMP" "$GITHUB_WORKSPACE"', report)
        # The last step, so it sees the outcome of every other one.
        self.assertEqual(self.build.split("\n      - ")[-1], report)

    def test_the_build_job_has_no_secret_and_no_private_package(self):
        for text in (
            "secrets.",
            "github.token",
            "checkout-ee",
            "ee_checkout",
            "IS_INTERNAL_RUN",
            "backend_database_env",
            "GH_TOKEN",
        ):
            with self.subTest(absent=text):
                self.assertNotIn(text, self.build)
        self.assertIn("persist-credentials: false", self.build)
        self.assertIn("\n    permissions:\n      contents: read\n", self.build)
        self.assertIn(
            "uses: ./.github/actions/backend-test-packages/environment\n", self.build
        )
        self.assertIn('build: "true"', self.build)

    def test_the_artifact_is_handed_out_only_once_uploaded(self):
        pack = step(self.build, "id: pack\n", 6)
        self.assertIn(
            "if: steps.env.outcome == 'success' && steps.env.outputs.key != ''", pack
        )
        self.assertIn("KEY: ${{ steps.env.outputs.key }}", pack)
        self.assertIn('venv.sh" pack', pack)
        upload = step(self.build, "id: upload\n", 6)
        self.assertIn("if: steps.pack.outcome == 'success'", upload)
        self.assertRegex(upload, r"uses: actions/upload-artifact@[0-9a-f]{40} ")
        self.assertIn("name: backend-shard-venv\n", upload)
        # Only this run's shards read it.
        self.assertIn("retention-days: 1\n", upload)
        handoff = step(self.build, "id: handoff\n", 6)
        self.assertIn("if: steps.upload.outcome == 'success'", handoff)
        # The archive's digest leaves through the job's outputs, beside the
        # key, never inside the artifact it authenticates.
        self.assertIn("SHA256: ${{ steps.pack.outputs.sha256 }}", handoff)
        self.assertIn(
            'printf \'artifact=backend-shard-venv\\nkey=%s\\nsha256=%s\\n\' "$KEY" "$SHA256"',
            handoff,
        )
        self.assertIn("artifact: ${{ steps.handoff.outputs.artifact }}", self.build)
        self.assertIn("key: ${{ steps.handoff.outputs.key }}", self.build)
        self.assertIn("sha256: ${{ steps.handoff.outputs.sha256 }}", self.build)
        self.assertEqual(self.workflow.count("name: backend-shard-venv"), 1)

    def test_the_build_job_pins_its_checkout_by_commit(self):
        self.assertRegex(
            self.build, r"\n      - uses: actions/checkout@[0-9a-f]{40} # v\d"
        )

    def test_only_the_shards_take_the_prepared_environment(self):
        for line in (
            "prepared: ${{ needs.shard-env.outputs.artifact }}\n",
            "prepared-key: ${{ needs.shard-env.outputs.key }}\n",
            "prepared-sha256: ${{ needs.shard-env.outputs.sha256 }}\n",
        ):
            self.assertIn(line, self.shard)
            self.assertEqual(self.workflow.count(line), 1)
        self.assertEqual(self.workflow.count("needs.shard-env."), 3)

    def test_the_action_fetches_only_under_its_own_key_before_the_unchanged_install(
        self,
    ):
        order = [
            "    - id: key\n",
            "    - id: fetch\n",
            "    - id: restore\n",
            'run: bash "$GITHUB_ACTION_PATH/setup.sh"',
            "uses: ./.github/actions/backend-test-packages/lock-wheels\n",
        ]
        positions = [self.action.index(text) for text in order]
        self.assertEqual(positions, sorted(positions))
        key = step(self.action, "id: key\n", 4)
        self.assertIn("if: inputs.profile == 'baseline'", key)
        # Off-pool shards (apt-cache-prefix set) never compute a key.
        self.assertIn("&& inputs.apt-cache-prefix == ''", key)
        self.assertIn('venv.sh" key >> "$GITHUB_OUTPUT"', key)
        fetch = step(self.action, "id: fetch\n", 4)
        self.assertIn("inputs.prepared != ''", fetch)
        self.assertIn("steps.key.outputs.key != ''", fetch)
        self.assertIn("steps.key.outputs.key == inputs.prepared-key", fetch)
        self.assertIn("continue-on-error: true\n", fetch)
        self.assertRegex(fetch, r"uses: actions/download-artifact@[0-9a-f]{40} ")
        self.assertIn("name: ${{ inputs.prepared }}", fetch)
        restore = step(self.action, "id: restore\n", 4)
        # Every keyed job says whether it used the offer, and why not.
        self.assertIn(
            "if: inputs.build != 'true' && steps.key.outputs.key != ''", restore
        )
        for line in (
            "KEY: ${{ steps.key.outputs.key }}",
            "OFFERED: ${{ inputs.prepared }}",
            "OFFERED_KEY: ${{ inputs.prepared-key }}",
            "OFFERED_SHA256: ${{ inputs.prepared-sha256 }}",
            "FETCHED: ${{ steps.fetch.outcome }}",
        ):
            self.assertIn(line, restore)
        self.assertNotIn("continue-on-error", restore)
        self.assertIn("\n  prepared-sha256:\n", self.action)
        install = step(self.action, '"$GITHUB_ACTION_PATH/setup.sh"', 4)
        # Every shard installs (and joins the service health gate); only the
        # build job without a key skips it.
        self.assertTrue(
            install.startswith(
                "if: inputs.build != 'true' || steps.key.outputs.key != ''\n"
            ),
            install,
        )
        self.assertIn("SERVICES: ${{ inputs.build != 'true' }}", install)
        self.assertIn(
            "- if: inputs.build != 'true'\n"
            "      uses: ./.github/actions/backend-test-packages/lock-wheels\n",
            self.action,
        )
        # No shared cache and no upload in the action: the environment moves
        # only inside one run, from the build job's own upload step.
        self.assertNotIn("actions/cache", self.action)
        self.assertNotIn("upload-artifact", self.action)
        self.assertIn("value: ${{ steps.key.outputs.key }}", self.action)

    def test_key_restore_and_install_ask_for_the_same_python(self):
        versions = re.findall(r"UV_PYTHON: '([^']+)'", self.action)
        self.assertEqual(len(versions), 3)
        self.assertEqual(set(versions), {"3.12.3"})
        self.assertIn("sys.version_info[:3] == (3, 12, 3)", self.setup)

    def test_the_environment_holds_no_project_code(self):
        # The build job has no private package, yet internal shards use what
        # it built. That is the same environment only while the backend is a
        # virtual project: `uv sync` installs uv.lock's packages, never the
        # checkout (nor ee/cloud inside it). Revisit shard-env before that changes.
        pyproject = (ROOT / "futureagi/pyproject.toml").read_text()
        for table in ("[build-system]", "[tool.uv.sources]", "[tool.uv.workspace]"):
            self.assertNotIn(table, pyproject)
        uv = tomllib.loads(pyproject)["tool"]["uv"]
        for option in ("package", "sources", "workspace"):
            self.assertNotIn(option, uv)
        # The lock is the invariant itself: the root is virtual and nothing
        # is installed from the checkout (editable, path or directory).
        lock = tomllib.loads((ROOT / "futureagi/uv.lock").read_text())
        (root,) = [p for p in lock["package"] if p["name"] == "core-backend"]
        self.assertEqual(root["source"], {"virtual": "."})
        local = [
            p["name"]
            for p in lock["package"]
            if {"editable", "path", "directory"} & set(p.get("source", {}))
        ]
        self.assertEqual(local, [])

    def test_the_workflow_sets_no_uv_option_of_its_own(self):
        # The key hashes every UV_* variable; none comes from these blocks, so
        # the build job and the shards see the same ones.
        top = self.workflow.split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
        shared = self.workflow.split("env: &backend_database_env\n", 1)[1].split(
            "\n    steps:", 1
        )[0]
        for block in (top, shared, self.build):
            self.assertNotIn("UV_", block)


if __name__ == "__main__":
    unittest.main()
