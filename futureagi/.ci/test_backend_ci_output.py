"""Guard backend suite selection and what the workflow reports about each run."""

import configparser
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))


class BackendOutputTest(unittest.TestCase):
    def test_shard_keeps_compact_progress_and_full_failure_reporting(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        shard = workflow.split("      - name: Run shard\n", 1)[1].split(
            "      - name:", 1
        )[0]
        command = re.search(r"\buv run pytest ([^\n]+)", shard)
        self.assertIsNotNone(command)
        args = shlex.split(command.group(1).removesuffix("\\").strip())
        # pytest.ini already adds -v. The existing 1 MiB body parametrization
        # turns extra verbosity into an enormous progress line, not more tests.
        self.assertIn("-q", args)
        self.assertFalse(
            any(
                re.fullmatch(r"-v+|--verbose|--verbosity(?:=.*)?", arg) for arg in args
            ),
            args,
        )
        self.assertIn("-ra", args)
        self.assertIn("--junitxml=junit-${{ matrix.group }}.xml", shard)


# A fake `uv run pytest`. The first pass (it has --ci-failed-ids) writes
# `failed` ids, or no file when `failed` is null, and exits `first`. The retry
# writes `rows` terminal rows, all of them by default, and exits `retry`. Its
# rows' labels are cut short, as the receipt cuts long ids.
FAKE_UV = """\
import json, os, sys

args = sys.argv[1:]
assert args[:2] == ["run", "pytest"], args
case = json.loads(os.environ["FAKE_UV_CASE"])
with open(os.environ["FAKE_UV_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
opts = dict(a.split("=", 1) for a in args if a.startswith("--") and "=" in a)
if "--ci-failed-ids" in opts:
    if case["failed"] is not None:
        with open(opts["--ci-failed-ids"], "w") as out:
            out.writelines(f"t.py::test_{i}\\n" for i in range(case["failed"]))
    sys.exit(case["first"])
ids = open(next(a[1:] for a in args if a.startswith("@"))).read().splitlines()
rows = case.get("rows", len(ids))
if rows is not None:
    with open(opts["--ci-terminal-ids"], "w") as out:
        out.writelines(
            json.dumps([f"k{i}", nodeid[:4], [["call", "passed"]]]) + "\\n"
            for i, nodeid in enumerate(ids[:rows])
        )
sys.exit(case["retry"])
"""


class ShardRetryTest(unittest.TestCase):
    """Runs the Run shard step's own bash against a fake uv, git and sha256sum."""

    # The step's only expressions, with the values of a hosted main shard.
    EXPRESSIONS = {
        "matrix.group": "1",
        "matrix.suite == 'metrics' && 1500 || 600": "600",
        "github.event_name == 'push' && github.ref == 'refs/heads/dev' && "
        "'--store-durations' || ''": "",
        "github.workflow == 'Backend CI' && github.event_name == 'push' && "
        "github.ref == 'refs/heads/dev' && "
        "'--ci-contract-record=\"$RUNNER_TEMP/contract-record/contract-responses-$SUITE-$GROUP.jsonl\"' || ''": "",
    }

    @classmethod
    def setUpClass(cls):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        step = workflow.split("      - name: Run shard\n", 1)[1]
        block = re.search(r"^        run: \|\n((?:(?:          .*)?\n)+)", step, re.M)
        cls.script = re.sub(
            r"\$\{\{ (.*?) \}\}",
            lambda found: cls.EXPRESSIONS[found.group(1)],
            textwrap.dedent(block.group(1)),
        )

    def run_step(self, env=None, **case):
        temp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir, work, runner = temp / "bin", temp / "work", temp / "runner"
        for path in (bin_dir, work, runner):
            path.mkdir()
        (bin_dir / "uv").write_text(f"#!{sys.executable} -I\n{FAKE_UV}")
        (bin_dir / "git").write_text('#!/bin/sh\necho "$GITHUB_SHA"\n')
        (bin_dir / "sha256sum").write_text("#!/bin/sh\necho '0  -'\n")
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)
        (runner / "backend-setup-start").write_text("0\n")
        (work / "step.sh").write_text(self.script)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_UV_CASE": json.dumps(case),
            "FAKE_UV_LOG": str(temp / "uv.log"),
            "RUNNER_TEMP": str(runner),
            "GITHUB_STEP_SUMMARY": str(temp / "summary"),
            "GITHUB_SHA": "c" * 40,
            "GITHUB_RUN_ID": "1",
            "GITHUB_RUN_ATTEMPT": "1",
            "IS_INTERNAL_RUN": "false",
            "TEMPORAL_TEST_SERVER": "temporal",
            "PYTEST_MARKERS": "not e2e",
            "SUITE": "main",
            "GROUP": "1",
            "SHARDS": "{}",
            "SUITE_MARKERS": "not metrics",
            "SUITE_SPLITS": "2",
            "DB_KEY": "db",
            "PYTHONPATH": ".ci",
            **(env or {}),
        }
        # The runner's own shell: bash --noprofile --norc -eo pipefail {0}.
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = [
            json.loads(line) for line in (temp / "uv.log").read_text().splitlines()
        ]
        flaky = work / "flaky-tests-main-1.json"
        summary = temp / "summary"
        return (
            result,
            calls,
            json.loads(flaky.read_text()) if flaky.exists() else None,
            summary.read_text() if summary.exists() else "",
        )

    def test_a_first_pass_that_passes_is_not_retried(self):
        result, calls, flaky, _ = self.run_step(first=0, failed=0, retry=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(flaky)

    def test_pytest_workers_run_only_the_first_pass(self):
        for workers, expected in (("", []), ("0", []), ("4", ["-n", "4"])):
            with self.subTest(workers=workers):
                result, calls, _flaky, summary = self.run_step(
                    env={"WORKERS": workers}, first=1, failed=1, retry=0
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                first, retry = calls
                at = first.index("-n") if "-n" in first else len(first)
                self.assertEqual(first[at : at + 2], expected)
                if expected:
                    self.assertEqual(
                        first[at + 2 : at + 5],
                        ["--max-worker-restart=0", "--dist", "worksteal"],
                    )
                    self.assertIn("Pytest workers: 4\n", summary)
                self.assertEqual(retry[retry.index("-n") + 1], "0")
                self.assertEqual(retry.count("-n"), 1)

    def test_failed_tests_that_pass_on_retry_pass_the_shard_and_are_recorded(self):
        for failed in (1, 10):
            with self.subTest(failed=failed):
                result, calls, flaky, summary = self.run_step(
                    first=1, failed=failed, retry=0
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                ids = [f"t.py::test_{i}" for i in range(failed)]
                retry = calls[1]
                self.assertEqual(len(calls), 2)
                self.assertEqual(retry[retry.index("-n") + 1], "0")
                self.assertNotIn("--splits", retry)
                self.assertEqual(
                    flaky,
                    {
                        "suite": "main",
                        "group": 1,
                        "sha": "c" * 40,
                        "passed_on_retry": ids,
                    },
                )
                self.assertIn(f"### Passed on retry (flaky): {failed}\n", summary)
                self.assertIn("\n".join(ids), summary)

    def test_the_shard_fails_unless_every_retried_test_passes(self):
        cases = {
            "the retry fails": {"first": 1, "failed": 2, "retry": 1},
            "the retry selects fewer tests": {
                "first": 1,
                "failed": 2,
                "retry": 0,
                "rows": 1,
            },
            "the retry records nothing": {
                "first": 1,
                "failed": 2,
                "retry": 0,
                "rows": None,
            },
        }
        for name, case in cases.items():
            with self.subTest(name):
                result, calls, flaky, summary = self.run_step(**case)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(len(calls), 2)
                self.assertIsNone(flaky)
                self.assertNotIn("Passed on retry", summary)

    def test_impact_data_is_recorded_only_when_asked_and_only_on_the_first_pass(self):
        def impact_args(call):
            return [arg for arg in call if arg.startswith("--ci-impact-map")]

        _result, calls, _flaky, _summary = self.run_step(first=1, failed=1, retry=1)
        self.assertEqual([impact_args(call) for call in calls], [[], []])
        result, calls, _flaky, _summary = self.run_step(
            env={"CI_IMPACT_MAP": "record"}, first=1, failed=1, retry=1
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        first, retry = (impact_args(call) for call in calls)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0].endswith("/impact-data/impact.json"), first)
        self.assertEqual(retry, [])
        # The step asks for it on dev pushes only.
        step = self.script_step()
        self.assertIn(
            "CI_IMPACT_MAP: ${{ github.event_name == 'push' && github.ref == "
            "'refs/heads/dev' && 'record' || '' }}\n",
            step,
        )

    @staticmethod
    def script_step():
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        return workflow.split("      - name: Run shard\n", 1)[1].split(
            "        run: |", 1
        )[0]

    def test_only_a_finished_session_with_one_to_ten_failures_is_retried(self):
        cases = {
            # More failures are a break, not a flake.
            "11 failures": ({"first": 1, "failed": 11, "retry": 0}, 1),
            # The hang watchdog ended the process, or an xdist worker with tests
            # still queued: no file is written.
            "no failed-ids file": ({"first": 1, "failed": None, "retry": 0}, 1),
            # Exit 1 with nothing failed (a collection error) has nothing to retry.
            "no failed tests": ({"first": 1, "failed": 0, "retry": 0}, 1),
            # Interrupted, internal or usage errors keep their own exit code.
            "exit 2": ({"first": 2, "failed": 1, "retry": 0}, 2),
        }
        for name, (case, code) in cases.items():
            with self.subTest(name):
                result, calls, flaky, _ = self.run_step(**case)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(len(calls), 1)
                self.assertIsNone(flaky)


class QueueRunnerTest(unittest.TestCase):
    # The GCE pool's runner group admits only the trusted reusable workflow
    # (future-agi/ci-runner-workflows) at one full commit SHA. No job defined
    # in this repository requests a self-hosted runner. Backend shards reach
    # the pool only through backend-queue-gce.yml, which the merge queue's
    # route job dispatches: the ONLY file here that names the trusted
    # repository. GitHub resolves a job-level `uses:` whenever it loads a
    # file, skipped job or not, so backend-ci.yml and backend-queue-ci.yml
    # must never name it (a bad pin would fail every Backend CI run).
    TRUSTED = "future-agi/ci-runner-workflows/.github/workflows/backend-shards.yml@"
    # The merge queue's Blacksmith opt-in (queue-pool, skipped unless
    # BACKEND_QUEUE_RUNNER is blacksmith) sits above changes, so every job
    # below it starts with !cancelled() and names its needs' success itself.
    ROUTED = (
        "!cancelled() && needs.changes.result == 'success' && needs.plan.result == 'success' && "
        "needs.changes.outputs.backend == 'true' && "
        "inputs.shard_runner == 'gce' && github.event_name == 'merge_group' && "
        "github.repository == 'future-agi/future-agi' && "
        "(github.event.merge_group.base_ref == 'refs/heads/dev' || "
        "github.event.merge_group.base_ref == 'refs/heads/main')"
    )
    HOSTED = (
        "!cancelled() && needs.changes.result == 'success' && needs.plan.result == 'success' && "
        "needs.changes.outputs.backend == 'true' && "
        "(github.event_name != 'pull_request' || !github.event.pull_request.draft) && "
        "(needs.gce.result == 'skipped' || needs.gce.result == 'success' && needs.gce.outputs.leg == 'hosted')"
    )

    @staticmethod
    def text(name):
        return (ROOT / ".github/workflows" / name).read_text()

    def jobs(self, name="backend-ci.yml"):
        jobs = self.text(name).split("\njobs:\n", 1)[1]
        blocks = re.split(r"^  ([\w-]+):\n", jobs, flags=re.MULTILINE)
        return dict(zip(blocks[1::2], blocks[2::2], strict=True))

    @staticmethod
    def condition(body):
        found = re.search(r"^    if: >-\n((?:      [^\n]*\n)+)", body, re.M)
        if found:
            return " ".join(found[1].split())
        # One line, wrapped in ${{ }} (the form the queue-pool pins require
        # below a skipped ancestor).
        found = re.search(r"^    if: \$\{\{ ([^\n]*) \}\}$", body, re.M)
        return found[1] if found else None

    # The paid Blacksmith label, the merge-queue fast GCE control-plane labels,
    # and the hosted labels every job falls back to.
    POOL_LABEL = "blacksmith-4vcpu-ubuntu-2404"
    HOSTED_LABELS = {"ubuntu-latest", "ubuntu-24.04"}
    MQ_FAST_GUARD = (
        "github.event_name == 'merge_group' && "
        "github.repository == 'future-agi/future-agi' && "
        "vars.MQ_FAST_RUNNER == 'gce' && "
        '\'["self-hosted", "fagi-mq-fast"]\''
    )
    GCE_DISPATCH_FAST_GUARD = (
        "github.repository == 'future-agi/future-agi' && "
        "startsWith(github.ref, 'refs/heads/gh-readonly-queue/dev/') && "
        "vars.MQ_FAST_RUNNER == 'gce' && "
        '\'["self-hosted", "fagi-mq-fast"]\''
    )
    MQ_FAST_WORKFLOWS = {
        "api-contracts.yml",
        "backend-ci.yml",
        "backend-queue-ci.yml",
        "backend-queue-gce.yml",
        "e2e-ci.yml",
        "frontend-develop.yml",
        "python-lint.yml",
        "python-types.yml",
    }
    BACKEND_CI_FAST_JOBS = {
        "policy-self-test",
        "changes",
        "update-safety",
        "plan",
        "gce",
        "gce-result",
        "gce-records",
        "collection",
        "terminal-parity",
        "backend-tests",
    }

    @staticmethod
    def permissions(body):
        found = re.search(r"^    permissions:\n((?:      [^\n]*\n)+)", body, re.M)
        if not found:
            return {}
        return dict(
            re.fullmatch(r"      ([a-z-]+): (read|write|none)(?: #.*)?", line).groups()
            for line in found[1].splitlines()
        )

    def test_temporal_is_prepared_once_and_ready_before_backend_tests(self):
        jobs = self.jobs()
        self.assertEqual(self.text("backend-ci.yml").count(" fetch-cli "), 1)
        self.assertLess(
            jobs["plan"].index(" fetch-cli "),
            jobs["plan"].index("name: temporal-test-server"),
        )
        self.assertIn("temporal-archive/*.tar.gz", jobs["plan"])
        self.assertIn("steps: *backend_shard_steps", jobs["gce-rerun"])
        self.assertIn("temporal-test-server.sh install", jobs["test"])
        self.assertIn("TEMPORAL_TEST_SERVER=", jobs["test"])
        for job in (
            "test",
            "saml-multiworker",
            "agentic-eval",
            "extended-overlay",
            "attachment-schema-isolated",
            "owned-session",
        ):
            with self.subTest(job=job):
                body = jobs[job]
                self.assertIn("needs.plan.result == 'success'", body)
                self.assertLess(
                    body.index("temporal_download"), body.index("temporal_start")
                )
                first_test = re.search(
                    r"uv run .*?pytest |bin/test --no-services", body
                )
                self.assertLess(body.index("temporal_start"), first_test.start())
                self.assertGreater(body.index("temporal_stop"), first_test.start())

    def test_the_hosted_files_never_name_the_trusted_repository(self):
        for name in ("backend-ci.yml", "backend-queue-ci.yml", "retarget-proof.yml"):
            with self.subTest(workflow=name):
                self.assertNotIn("ci-runner-workflows", self.text(name))
                self.assertNotIn("backend-shards.yml", self.text(name))
        users = [
            path.name
            for path in (ROOT / ".github/workflows").iterdir()
            if path.suffix in {".yml", ".yaml"}
            and "ci-runner-workflows" in path.read_text()
        ]
        self.assertEqual(users, ["backend-queue-gce.yml"])

    def test_every_backend_ci_job_stays_on_hosted_runners(self):
        # No backend-ci.yml job runs on the GCE backend-shard pool. Heavy test
        # jobs stay on hosted (or Blacksmith when queue-pool opted in); control,
        # planning, qualification, and aggregator jobs may opt into the
        # dedicated merge-queue fast pool strictly when event_name ==
        # 'merge_group', repository == 'future-agi/future-agi', and
        # vars.MQ_FAST_RUNNER == 'gce', falling back to hosted otherwise. The
        # hosted rerun job is always hosted ubuntu-24.04.
        for job, body in self.jobs().items():
            # Include continuation lines of a folded runs-on scalar.
            selectors = re.findall(
                r"^    runs-on:([^\n]*(?:\n      [^\n]*)*)", body, re.M
            )
            self.assertEqual(re.findall(r"^    uses: ", body, re.M), [], job)
            self.assertEqual(len(selectors), 1, job)
            selector = " ".join(selectors[0].split())
            if job == "gce-rerun":
                self.assertIn(selector, self.HOSTED_LABELS, job)
                continue
            if job in self.BACKEND_CI_FAST_JOBS:
                self.assertTrue(
                    selector.startswith(f"${{{{ fromJSON({self.MQ_FAST_GUARD} || "),
                    f"{job}: {selector}",
                )
                self.assertTrue(
                    any(
                        selector.endswith(f"'{json.dumps(label)}') }}}}")
                        or selector.endswith(f"'{json.dumps(label)}')) }}}}")
                        for label in self.HOSTED_LABELS
                    ),
                    f"{job}: missing hosted fallback in {selector}",
                )
                continue
            if selector in self.HOSTED_LABELS:
                continue
            pooled = re.fullmatch(
                r"\$\{\{ (.+) && '([^']+)' \|\| '([^']+)' \}\}", selector
            )
            self.assertIsNotNone(pooled, f"{job}: {selector}")
            self.assertIn(
                "needs.queue-pool.outputs.pool == 'blacksmith'", pooled[1], job
            )
            self.assertEqual(pooled[2], self.POOL_LABEL, job)
            self.assertIn(pooled[3], self.HOSTED_LABELS, job)

    def test_no_backend_ci_job_asks_for_a_write_permission(self):
        # Retarget proof calls backend-ci.yml granting actions: read only; a
        # nested job asking for more fails that whole call at startup.
        for job, body in self.jobs().items():
            with self.subTest(job=job):
                self.assertNotIn("write", self.permissions(body).values())
        self.assertNotRegex(self.text("backend-ci.yml"), r"(?m)^\s+[a-z-]+: write\b")

    def test_the_gce_shard_workflow_pins_the_trusted_workflow_by_full_sha(self):
        jobs = self.jobs("backend-queue-gce.yml")
        self.assertEqual(list(jobs), ["relay", "backend", "pickup", "merge-records"])
        uses = {
            job: re.findall(r"^    uses: ([^\n]+)$", body, re.M)
            for job, body in jobs.items()
        }
        self.assertEqual(
            uses,
            {
                "relay": [],
                "backend": [uses["backend"][0]],
                "pickup": [],
                "merge-records": [],
            },
        )
        ref = uses["backend"][0]
        self.assertTrue(ref.startswith(self.TRUSTED), ref)
        pin = ref.removeprefix(self.TRUSTED)
        # The pin must stay a full commit SHA: never merge a branch, tag or
        # placeholder reference.
        self.assertRegex(
            pin, r"\A[0-9a-f]{40}\Z", "fill in the trusted workflow commit SHA"
        )
        self.assertNotRegex(pin, r"\A0+\Z")

    def test_the_gce_shard_workflow_is_dispatch_only_and_least_privilege(self):
        text = self.text("backend-queue-gce.yml")
        self.assertIn("\non:\n  workflow_dispatch:\n", text)
        triggers = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(
            re.findall(r"(?m)^  ([a-z_]+):$", triggers), ["workflow_dispatch"]
        )
        self.assertIn(
            "\nrun-name: Backend GCE shards for run ${{ inputs.parent_run_id }}"
            " attempt ${{ inputs.parent_run_attempt }}\n",
            text,
        )
        self.assertIn("\npermissions:\n  contents: read\n", text)
        jobs = self.jobs("backend-queue-gce.yml")
        self.assertEqual(
            self.permissions(jobs["relay"]), {"contents": "read", "actions": "read"}
        )
        self.assertEqual(self.permissions(jobs["backend"]), {"contents": "read"})
        self.assertEqual(
            self.permissions(jobs["pickup"]), {"contents": "read", "actions": "write"}
        )
        # The merge job needs no GITHUB_TOKEN scope (the artifact service
        # uses the runner's own token), defaults to hosted unless the
        # merge-queue fast pool kill switch is enabled for a dev queue ref,
        # and runs only after the shards of a group the relay took, never
        # after a cancel.
        expected_gce_fast = (
            f"    runs-on: ${{{{ fromJSON({self.GCE_DISPATCH_FAST_GUARD} || "
            "'\"ubuntu-latest\"') }}\n"
        )
        for job_name in ("relay", "pickup", "merge-records"):
            self.assertIn(expected_gce_fast, jobs[job_name], job_name)
        merge = jobs["merge-records"]
        self.assertIn("    permissions: {}\n", merge)
        self.assertIn("    needs: [relay, backend]\n", merge)
        self.assertIn(
            "    if: ${{ !cancelled() && needs.relay.outputs.go == 'true' }}\n", merge
        )
        self.assertIn("    name: merge shard records\n", merge)
        self.assertRegex(
            merge,
            r"(?m)^        uses: actions/upload-artifact/merge@[0-9a-f]{40} # v[0-9.]+$",
        )
        self.assertIn("          name: gce-shard-records\n", merge)
        self.assertIn("          delete-merged: false\n", merge)
        self.assertIn("          separate-directories: true\n", merge)
        self.assertNotIn("secrets", merge)
        self.assertNotIn("secrets", jobs["backend"])
        self.assertIn("    name: backend\n", jobs["backend"])
        self.assertIn("    if: needs.relay.outputs.go == 'true'\n", jobs["backend"])
        self.assertIn("    if: needs.relay.outputs.go == 'true'\n", jobs["pickup"])
        # Pickup follows the parent attempt's watchdog; it judges nothing itself.
        for line in (
            "          PARENT_RUN_ID: ${{ inputs.parent_run_id }}\n",
            "          PARENT_RUN_ATTEMPT: ${{ inputs.parent_run_attempt }}\n",
            "        run: python3 -I .github/scripts/gce_route.py pickup\n",
        ):
            self.assertIn(line, jobs["pickup"])
        # Every artifact copy in the relay is bounded.
        download, upload = "actions/download-artifact@", "actions/upload-artifact@"
        copies = [
            step
            for step in re.split(r"(?m)^      - ", jobs["relay"])
            if download in step or upload in step
        ]
        # One fetch (the plan job's bundle: two REST calls), then four
        # hand-overs (no REST call).
        self.assertEqual(len(copies), 5)
        self.assertEqual(sum(download in step for step in copies), 1)
        for step in copies:
            with self.subTest(step=step.split("\n", 1)[0]):
                self.assertIn("        timeout-minutes: 5\n", step)
        self.assertIn(
            "    if: github.repository == 'future-agi/future-agi' && "
            "startsWith(github.ref, 'refs/heads/gh-readonly-queue/dev/')\n",
            jobs["relay"],
        )
        for line in (
            "      shards: ${{ needs.relay.outputs.shards }}\n",
            "      db_artifact: ${{ needs.relay.outputs.db_artifact }}\n",
            "      db_recipe: ${{ needs.relay.outputs.db_recipe }}\n",
            "      pytest_workers: ${{ needs.relay.outputs.pytest_workers }}\n",
        ):
            self.assertIn(line, jobs["backend"])
        # The GCE shards select exactly the hosted shards' tests.
        markers = re.search(
            r'(?m)^  PYTEST_MARKERS: "([^"]+)"$', self.text("backend-ci.yml")
        )[1]
        self.assertIn(f'      pytest_markers: "{markers}"\n', jobs["backend"])
        # The trusted workflow refuses markers outside this character set
        # (its leg validation); a new marker must stay inside it.
        self.assertRegex(markers, r"\A[a-z0-9_ ()]{1,300}\Z")
        # Every artifact the trusted workflow downloads is copied into this
        # run, from the bundle the plan job built (backend-ci.yml).
        for artifact in (
            "backend-lock-wheels",
            "temporal-test-server",
            "test-durations-plan",
        ):
            self.assertEqual(
                jobs["relay"].count(f"          name: {artifact}\n"), 1, artifact
            )
            self.assertIn(
                f"          path: ${{{{ runner.temp }}}}/shard-plan/{artifact}/\n",
                jobs["relay"],
            )
            self.assertIn(f'"$plan/{artifact}', self.jobs()["plan"])
        db = "          name: ${{ steps.capacity.outputs.db_artifact }}\n"
        self.assertEqual(jobs["relay"].count(db), 1)
        self.assertIn(
            "          path: ${{ runner.temp }}/shard-plan/db/\n", jobs["relay"]
        )
        self.assertEqual(jobs["relay"].count("          name: backend-shard-plan\n"), 1)

    def test_hosted_shards_run_unless_the_watchdog_chose_the_pool(self):
        jobs = self.jobs()
        # Pin the whole conditions: changing an AND to an OR would otherwise
        # skip shards or route them unnoticed.
        self.assertEqual(self.condition(jobs["test"]), self.HOSTED)
        self.assertIn(
            "    needs: [changes, plan, shard-runner, queue-pool, gce]\n", jobs["test"]
        )
        gce = jobs["gce"]
        self.assertEqual(self.condition(gce), self.ROUTED)
        self.assertIn("    name: GCE shards\n", gce)
        self.assertIn("    needs: [changes, plan]\n", gce)
        self.assertEqual(self.permissions(gce), {"contents": "read", "actions": "read"})
        self.assertIn("run: python3 -I .github/scripts/gce_route.py watch\n", gce)
        self.assertIn("PICKUP_TIMEOUT_MIN: ${{ vars.GCE_PICKUP_TIMEOUT_MIN }}", gce)
        # The one verdict, published for the GCE run's pickup job and the ops
        # tooling (gce_route.MARKER_STEP): this step runs only for the pool.
        self.assertIn(
            "      - name: Shards run on the GCE pool\n"
            "        if: steps.watch.outputs.leg == 'gce'\n",
            gce,
        )
        self.assertEqual(gce.count("Shards run on the GCE pool"), 1)
        result = jobs["gce-result"]
        self.assertIn("    name: GCE shard results\n", result)
        self.assertIn(
            "    if: ${{ !cancelled() && needs.gce.result == 'success' && needs.gce.outputs.run_id != '' }}\n",
            result,
        )
        self.assertEqual(
            self.permissions(result), {"contents": "read", "actions": "read"}
        )
        self.assertIn("      rerun: ${{ steps.result.outputs.rerun }}\n", result)
        # The preemption ledger never touches the verdict. It also records a
        # group whose result reader failed (its outcomes unknown), and is
        # kept then too (!cancelled(): the job has failed by that point).
        ledger = result.split("      - id: ledger\n", 1)[1]
        self.assertIn(
            "        if: ${{ !cancelled() && needs.gce.outputs.leg == 'gce' && (steps.result.outcome == 'success'"
            " || steps.result.outcome == 'failure') }}\n",
            ledger,
        )
        self.assertIn("          RESULT_OUTCOME: ${{ steps.result.outcome }}\n", ledger)
        self.assertIn(
            "        if: ${{ !cancelled() && steps.ledger.outcome == 'success' }}\n",
            ledger,
        )
        self.assertEqual(ledger.count("        continue-on-error: true\n"), 2)
        # The routed group's REST call total reads route's count from the queue.
        self.assertIn("          ROUTE_CALLS: ${{ inputs.route_calls }}\n", result)
        self.assertIn("run: python3 -I .github/scripts/gce_route.py ledger\n", ledger)
        self.assertIn("          name: gce-preemption-ledger\n", ledger)
        # A GCE shard proven preempted re-runs hosted, that shard only, with
        # the hosted shard job's own steps; nothing else re-runs.
        rerun = jobs["gce-rerun"]
        self.assertEqual(
            self.condition(rerun),
            "!cancelled() && needs.changes.result == 'success' && needs.plan.result == 'success' && "
            "needs.gce.result == 'success' && needs.gce.outputs.leg == 'gce' && "
            "needs.gce-result.result == 'success' && needs.gce-result.outputs.rerun != ''",
        )
        # shard-runner and queue-pool only for the shared steps' off-pool
        # guard (skipped on this hosted label).
        self.assertIn(
            "    needs: [changes, plan, shard-runner, queue-pool, gce, gce-result]\n",
            rerun,
        )
        self.assertIn("    runs-on: ubuntu-24.04\n", rerun)
        self.assertIn(
            "      matrix: ${{ fromJSON(needs.gce-result.outputs.rerun) }}\n", rerun
        )
        self.assertIn("    timeout-minutes: ${{ matrix.timeout }}\n", rerun)
        self.assertIn(
            "    name: ${{ matrix.name }} shard ${{ matrix.group }} (hosted rerun)\n",
            rerun,
        )
        self.assertIn("    steps: *backend_shard_steps\n", rerun)
        self.assertIn("    steps: &backend_shard_steps\n", jobs["test"])
        self.assertEqual(self.text("backend-ci.yml").count("*backend_shard_steps"), 1)
        for job in ("collection", "terminal-parity"):
            self.assertIn("gce-result, gce-rerun]\n", jobs[job])
        self.assertIn(
            "BACKEND_SHARD_RERUN: ${{ needs.gce.outputs.leg == 'gce' && needs.gce-result.outputs.rerun || '' }}",
            jobs["terminal-parity"],
        )
        # The plan hands the exact shard matrix to the GCE run, routed groups only.
        plan = jobs["plan"]
        routed = (
            "        if: inputs.shard_runner == 'gce'"
            " && github.event_name == 'merge_group'\n"
        )
        self.assertEqual(plan.count(routed), 2)
        self.assertIn('--arg shards "$SHARDS"', plan)
        self.assertIn("          name: backend-shard-plan\n", plan)

    def test_queue_routes_with_one_variable_and_defaults_to_hosted(self):
        queue = self.text("backend-queue-ci.yml")
        self.assertIn(
            "      shard_runner: ${{ needs.route.outputs.runner == 'gce' && 'gce' || 'hosted' }}\n",
            queue,
        )
        # Only printed, in GCE shard results' group total.
        self.assertIn("      route_calls: ${{ needs.route.outputs.calls }}\n", queue)
        route = queue.split("\n  route:\n", 1)[1].split("\n  backend:\n", 1)[0]
        self.assertEqual(
            self.condition(route),
            "(vars.BACKEND_QUEUE_RUNNER == 'gce' || vars.BACKEND_QUEUE_RUNNER == 'overflow') && "
            "github.repository == 'future-agi/future-agi' && "
            "github.event.merge_group.base_ref == 'refs/heads/dev'",
        )
        self.assertIn(
            f"    runs-on: ${{{{ fromJSON({self.MQ_FAST_GUARD} || '\"ubuntu-latest\"') }}}}\n",
            route,
        )
        self.assertIn("    timeout-minutes: 24\n", route)
        self.assertEqual(
            self.permissions(route),
            {"contents": "read", "actions": "write", "pull-requests": "read"},
        )
        self.assertIn("THRESHOLD: ${{ vars.OVERFLOW_QUEUED_THRESHOLD }}", route)
        self.assertIn("MODE: ${{ vars.BACKEND_QUEUE_RUNNER }}", route)
        # No dispatch (and no wait) when the pool cannot hold a whole group.
        self.assertIn("MAX: ${{ vars.GCE_MAX_CONCURRENT }}", route)
        # No dispatch while spot preemption runs above its kill threshold.
        self.assertIn("KILL_PCT: ${{ vars.GCE_PREEMPT_KILL_PCT }}", route)
        self.assertIn("run: python3 -I .github/scripts/gce_route.py route\n", route)
        backend = queue.split("\n  backend:\n", 1)[1]
        backend = backend.split("\n  backend-tests:\n", 1)[0]
        # A skipped or failed route never skips the suite.
        self.assertIn("    needs: route\n    # ", backend)
        self.assertIn("    if: ${{ !cancelled() }}\n", backend)
        # Exactly what the called backend-ci.yml's jobs ask for (its
        # queue-pool job reads each queued pull request), never a write.
        self.assertEqual(
            self.permissions(backend),
            {"contents": "read", "actions": "read", "pull-requests": "read"},
        )
        # Only the route job may write, and only to dispatch.
        self.assertEqual(queue.count(": write"), 1)

    def test_route_behaviour_is_tested_in_the_policy_self_test(self):
        # The routing, watchdog and pickup decisions are unit-tested on
        # constructed API payloads (.github/scripts/test_gce_route.py), which
        # the policy self-test job runs on every Backend CI run.
        policy = self.jobs()["policy-self-test"]
        self.assertIn("run: python3 -I .github/scripts/test_gce_route.py\n", policy)
        self.assertTrue((ROOT / ".github/scripts/test_gce_route.py").is_file())

    def test_no_workflow_requests_a_self_hosted_runner(self):
        workflows = ROOT / ".github/workflows"
        allowed_mg_line = f"fromJSON({self.MQ_FAST_GUARD} || "
        allowed_gce_line = (
            f"fromJSON({self.GCE_DISPATCH_FAST_GUARD} || '\"ubuntu-latest\"') }}}}"
        )
        for path in workflows.iterdir():
            if path.suffix in {".yml", ".yaml"}:
                text = path.read_text()
                self.assertFalse("fagi-gce" in text.lower(), path.name)
                # The backend shards' off-pool guard also runs on any
                # self-hosted runner: a check of where it runs, not a request.
                cleaned = text.replace("runner.environment == 'self-hosted'", "")
                for lineno, line in enumerate(cleaned.splitlines(), 1):
                    if line.lstrip().startswith("#"):
                        continue
                    if not re.search(
                        r"runs-on:[^\n]*self-hosted|['\"]self-hosted['\"]|\[\s*self-hosted",
                        line,
                        re.IGNORECASE,
                    ):
                        continue
                    # Only the explicit merge-queue fast-runner allowlist may
                    # request self-hosted, and only behind the full fail-closed
                    # repository + merge_group/dev-queue-ref + MQ_FAST_RUNNER
                    # guard with a hosted fallback.
                    self.assertIn(
                        path.name, self.MQ_FAST_WORKFLOWS, f"{path.name}:{lineno}"
                    )
                    if path.name == "backend-queue-gce.yml":
                        self.assertIn(allowed_gce_line, line, f"{path.name}:{lineno}")
                    else:
                        self.assertIn(allowed_mg_line, line, f"{path.name}:{lineno}")
                        self.assertTrue(
                            any(
                                line.rstrip().endswith(f"'{json.dumps(label)}') }}}}")
                                or line.rstrip().endswith(
                                    f"'{json.dumps(label)}')) }}}}"
                                )
                                for label in self.HOSTED_LABELS
                            ),
                            f"{path.name}:{lineno}: missing hosted fallback",
                        )

    def test_mq_fast_runner_expressions_fail_closed_to_hosted(self):
        # Truth-table verification over every fagi-mq-fast runs-on line across
        # all allowlisted workflows: pull requests, forks, non-queue refs, and
        # an unset/non-'gce' MQ_FAST_RUNNER variable must always resolve to a
        # GitHub-hosted (or Blacksmith) label, never self-hosted.
        def eval_expr(expr, *, event_name, repo, ref, mq_fast, pool=""):
            inner = re.fullmatch(r"\$\{\{\s*fromJSON\((.+)\)\s*\}\}", expr)
            self.assertIsNotNone(inner, expr)
            body = inner[1]
            if body.startswith(self.MQ_FAST_GUARD + " || "):
                cond = (
                    event_name == "merge_group"
                    and repo == "future-agi/future-agi"
                    and mq_fast == "gce"
                )
                fallback = body.removeprefix(self.MQ_FAST_GUARD + " || ")
            elif body.startswith(self.GCE_DISPATCH_FAST_GUARD + " || "):
                cond = (
                    repo == "future-agi/future-agi"
                    and ref.startswith("refs/heads/gh-readonly-queue/dev/")
                    and mq_fast == "gce"
                )
                fallback = body.removeprefix(self.GCE_DISPATCH_FAST_GUARD + " || ")
            else:
                self.fail(f"Unexpected fromJSON guard: {expr}")
            if cond:
                return json.loads('["self-hosted", "fagi-mq-fast"]')
            simple = re.fullmatch(r"'([^']+)'", fallback)
            if simple:
                return json.loads(simple[1])
            pooled = re.fullmatch(
                r"\(needs\.(?:queue-pool|backend)\.outputs\.pool == 'blacksmith' && "
                r"'([^']+)' \|\| '([^']+)'\)",
                fallback,
            )
            self.assertIsNotNone(pooled, fallback)
            return json.loads(pooled[1] if pool == "blacksmith" else pooled[2])

        checked = 0
        for wf in sorted(self.MQ_FAST_WORKFLOWS):
            for job, body in self.jobs(wf).items():
                m = re.search(r"^    runs-on: ([^\n]+)$", body, re.M)
                if not m or "fagi-mq-fast" not in m[1]:
                    continue
                checked += 1
                expr = m[1].strip()
                with self.subTest(workflow=wf, job=job):
                    if wf == "backend-queue-gce.yml":
                        self.assertEqual(
                            eval_expr(
                                expr,
                                event_name="workflow_dispatch",
                                repo="future-agi/future-agi",
                                ref="refs/heads/gh-readonly-queue/dev/pr-1-abc",
                                mq_fast="gce",
                            ),
                            ["self-hosted", "fagi-mq-fast"],
                        )
                        for bad_repo, bad_ref, bad_var in (
                            (
                                "future-agi/future-agi",
                                "refs/heads/gh-readonly-queue/dev/pr-1-abc",
                                "",
                            ),
                            (
                                "future-agi/future-agi",
                                "refs/heads/gh-readonly-queue/dev/pr-1-abc",
                                "hosted",
                            ),
                            ("future-agi/future-agi", "refs/heads/dev", "gce"),
                            ("future-agi/future-agi", "refs/heads/feature", "gce"),
                            (
                                "fork/future-agi",
                                "refs/heads/gh-readonly-queue/dev/pr-1-abc",
                                "gce",
                            ),
                        ):
                            self.assertIn(
                                eval_expr(
                                    expr,
                                    event_name="workflow_dispatch",
                                    repo=bad_repo,
                                    ref=bad_ref,
                                    mq_fast=bad_var,
                                ),
                                self.HOSTED_LABELS,
                            )
                    else:
                        self.assertEqual(
                            eval_expr(
                                expr,
                                event_name="merge_group",
                                repo="future-agi/future-agi",
                                ref="refs/heads/gh-readonly-queue/dev/pr-1-abc",
                                mq_fast="gce",
                            ),
                            ["self-hosted", "fagi-mq-fast"],
                        )
                        for bad_ev, bad_repo, bad_var in (
                            ("pull_request", "future-agi/future-agi", "gce"),
                            ("pull_request_target", "future-agi/future-agi", "gce"),
                            ("push", "future-agi/future-agi", "gce"),
                            ("workflow_dispatch", "future-agi/future-agi", "gce"),
                            ("merge_group", "fork/future-agi", "gce"),
                            ("merge_group", "future-agi/future-agi", ""),
                            ("merge_group", "future-agi/future-agi", "hosted"),
                        ):
                            self.assertIn(
                                eval_expr(
                                    expr,
                                    event_name=bad_ev,
                                    repo=bad_repo,
                                    ref="refs/heads/dev",
                                    mq_fast=bad_var,
                                ),
                                self.HOSTED_LABELS,
                            )
        self.assertGreaterEqual(checked, 30)


class ImpactMapTest(unittest.TestCase):
    """Coverage-based selection in log mode: nothing it adds decides a check."""

    jobs = QueueRunnerTest.jobs
    text = staticmethod(QueueRunnerTest.text)
    condition = staticmethod(QueueRunnerTest.condition)
    permissions = staticmethod(QueueRunnerTest.permissions)

    def steps(self, job):
        return {
            re.search(r"name: ([^\n]+)", step)[1]: step
            for step in re.split(r"(?m)^      - ", self.jobs()[job])[1:]
            if re.search(r"name: ([^\n]+)", step)
        }

    def test_no_required_job_needs_the_impact_jobs(self):
        jobs = self.jobs()
        gate = jobs["backend-tests"]
        self.assertNotIn("impact", gate)
        self.assertNotIn("timings", gate)
        for job, body in jobs.items():
            needs = re.search(r"^    needs:([^\n]*(?:\n      [^\n]*)*)", body, re.M)
            if needs:
                self.assertNotIn("impact-log", needs[1], job)
        # The job sits before the gate, whose script runs to the end of the file.
        names = list(jobs)
        self.assertLess(names.index("impact-log"), names.index("backend-tests"))

    def test_the_log_job_runs_only_in_log_mode_and_never_fails_the_run(self):
        body = self.jobs()["impact-log"]
        self.assertIn("\n    continue-on-error: true\n", body)
        condition = self.condition(body)
        for term in (
            "!cancelled()",
            "vars.BACKEND_IMPACT_MODE == 'log'",
            "github.event_name == 'pull_request'",
            "github.base_ref == 'dev'",
            "github.event.pull_request.head.repo.full_name == github.repository",
            "github.workflow == 'Backend CI'",
        ):
            self.assertIn(term, condition)
        self.assertEqual(
            self.permissions(body), {"contents": "read", "actions": "read"}
        )
        # The base's blob of the rule, never the pull request's.
        log = self.steps("impact-log")["Log what each selection arm would skip"]
        self.assertIn('git show "$policy:.github/scripts/ci_impact.py"', log)
        # It imports the same base's ci_scope.py, written beside it.
        self.assertIn(
            'git show "$policy:.github/scripts/ci_scope.py"'
            ' > "$RUNNER_TEMP/impact-policy/ci_scope.py"\n',
            log,
        )
        self.assertIn(
            'python3 -I "$RUNNER_TEMP/impact-policy/ci_impact.py" log \\\n', log
        )
        self.assertNotIn("python3 -I .github/scripts/ci_impact.py", log)

    def test_the_shards_record_and_upload_on_dev_pushes_only(self):
        upload = self.steps("test")["Upload impact data (dev pushes only)"]
        self.assertIn(
            "if: github.event_name == 'push' && github.ref == 'refs/heads/dev'\n",
            upload,
        )
        # A recorder that wrote nothing never fails the shard.
        self.assertIn("if-no-files-found: ignore\n", upload)
        self.assertIn(
            "name: impact-data-${{ matrix.suite }}-${{ matrix.group }}\n", upload
        )

    def test_the_map_is_published_after_the_timings_and_never_fails_the_job(self):
        steps = self.steps("timings")
        names = list(steps)
        impact = names[
            names.index("Save merged timings for refs outside the dev cache scope")
            + 1 :
        ]
        self.assertEqual(
            impact,
            [
                "Fetch the shards' impact data",
                "Merge the impact map (every planned leg or none)",
                "Save the impact map",
            ],
        )
        for name in impact:
            self.assertIn("continue-on-error: true\n", steps[name], name)
        self.assertIn("if: needs.test.result == 'success'\n", steps[impact[0]])
        self.assertIn("futureagi/.ci/merge_impact_map.py", steps[impact[1]])
        self.assertIn("name: test-impact-map\n", steps[impact[2]])
        self.assertIn("retention-days: 14\n", steps[impact[2]])


class MetricsShardTest(unittest.TestCase):
    """The Metrics suite runs in its own legs of the shard job, never twice."""

    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()

    def test_every_shard_keeps_pytest_ini_markers_and_adds_its_suite_term(self):
        ini = configparser.ConfigParser(interpolation=None)
        ini.read(ROOT / "futureagi/pytest.ini")
        addopts = ini["pytest"]["addopts"]
        markers = re.search(r'-m "([^"]+)"', addopts).group(1)
        self.assertIn(f'  PYTEST_MARKERS: "{markers}"\n', self.workflow)
        registered = [
            line.split(":", 1)[0].strip()
            for line in ini["pytest"]["markers"].splitlines()
        ]
        self.assertIn("metrics", registered)  # --strict-markers
        self.assertIn("agentic_eval", registered)
        shard = self.workflow.split("      - name: Run shard\n", 1)[1].split(
            "      - name:", 1
        )[0]
        self.assertIn('-m "($PYTEST_MARKERS) and $SUITE_MARKERS"', shard)
        self.assertIn('--splits "$SUITE_SPLITS"', shard)
        # An unplanned empty leg is a failure, not an accepted exit code.
        self.assertNotIn("set +e", shard)
        self.assertNotIn("exit 0", shard)

    def test_the_matrix_has_complementary_suites_with_distinct_artifacts(self):
        changes = self.workflow.split("  changes:\n", 1)[1].split(
            "\n  update-safety:", 1
        )[0]
        self.assertIn(
            'legs main pytest "not metrics and not agentic_eval" 45 "$SPLITS"',
            changes,
        )
        self.assertIn('legs metrics metrics metrics 50 "$METRICS_SPLITS"', changes)
        self.assertIn(
            'legs agentic_eval "agentic eval" agentic_eval 30 "$AGENTIC_EVAL_SPLITS"',
            changes,
        )
        self.assertIn("metrics: ${{ steps.filter.outputs.metrics }}", changes)
        self.assertIn("agentic_eval: ${{ steps.filter.outputs.backend }}", changes)
        job = self.workflow.split("  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[
            0
        ]
        self.assertIn("matrix: ${{ fromJSON(needs.changes.outputs.test_matrix) }}", job)
        self.assertIn("timeout-minutes: ${{ matrix.timeout }}", job)
        for prefix in ("junit-results-", "timing-data-"):
            self.assertIn(
                f"name: {prefix}${{{{ matrix.suite }}}}-${{{{ matrix.group }}}}", job
            )
        gate = self.workflow.split("  backend-tests:\n", 1)[1]
        self.assertIn("        test,\n", gate.split("    if:", 1)[0])

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_isolated_legs_run_but_do_not_claim_the_shared_inventory(self):
        planner = self.workflow.split("      - id: shards\n", 1)[1]
        script = textwrap.dedent(
            planner.split("        run: |\n", 1)[1].split("\n      # Draft", 1)[0]
        )
        for backend, expected in [("false", 0), ("true", 42)]:
            with (
                self.subTest(backend=backend),
                tempfile.TemporaryDirectory() as root,
            ):
                output = pathlib.Path(root) / "output"
                subprocess.run(
                    ["bash", "-ec", script],
                    check=True,
                    env={
                        **os.environ,
                        "GITHUB_OUTPUT": str(output),
                        "BACKEND": backend,
                        "METRICS": backend,
                        "AGENTIC_EVAL": backend,
                        "SPLITS": "24",
                        "METRICS_SPLITS": "16",
                        "AGENTIC_EVAL_SPLITS": "2",
                    },
                )
                matrices = dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )
                shards = json.loads(matrices["matrix"])["include"]
                legs = json.loads(matrices["test_matrix"])["include"]
                self.assertEqual(len(shards), expected)
                self.assertEqual([leg for leg in legs if "module" not in leg], shards)
                self.assertEqual(
                    {leg["group"] for leg in legs if "module" in leg},
                    {"imports-review", "combined-review"} if expected else set(),
                )


class EvaluatorJobTest(unittest.TestCase):
    def test_standalone_evaluator_suite_is_a_required_backend_dependency(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        gate = workflow.split("  backend-tests:\n", 1)[1]
        needs = gate.split("    needs:\n", 1)[1].split("    if:", 1)[0]
        self.assertIn("agentic-eval,", needs)

    def test_evaluator_job_keeps_its_own_root_and_backend_working_directory(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        job = workflow.split("  agentic-eval:\n", 1)[1].split("  slim-smoke:\n", 1)[0]
        self.assertIn("working-directory: futureagi", job)
        self.assertIn("uv sync --frozen --extra dev", job)
        self.assertIn(
            "-c agentic_eval/pytest.ini --confcutdir=agentic_eval agentic_eval", job
        )
        self.assertIn("--junitxml=agentic-eval-junit.xml", job)
        self.assertNotIn("continue-on-error:", job)
        self.assertNotIn("--ignore=", job)


class CloudTestUrlconfIsolationTest(unittest.TestCase):
    def test_ci_urlconf_is_not_selectable_by_application_settings(self):
        ci = ROOT / "futureagi/.ci"
        self.assertTrue((ci / "cloud_test_urls.py").is_file())
        self.assertTrue((ci / "cloud_test_settings.py").is_file())
        from test_cloud_urlconf_isolation import public_files

        for path in public_files():
            if path.suffix != ".py" or ROOT / "futureagi" not in path.parents:
                continue
            if ci in path.parents:
                continue
            text = path.read_text()
            # Report only a public filename, never the contents of a module.
            self.assertFalse("cloud_test_urls" in text, path)
            self.assertFalse("cloud_test_settings" in text, path)


class ExtendedOverlayTest(unittest.TestCase):
    def setUp(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        _, marker, rest = workflow.partition("\n  extended-overlay:\n")
        self.assertTrue(marker, "missing cloud suite job")
        self.job = re.split(r"\n  [\w-]+:\n", rest, maxsplit=1)[0]
        self.gate = workflow.split("\n  backend-tests:\n")[1]

    def test_internal_backend_runs_select_the_whole_directory(self):
        self.assertIn(
            "    if: ${{ !cancelled() && needs.changes.result == 'success' && needs.plan.result == 'success'"
            " && needs.changes.outputs.backend == 'true' && needs.changes.outputs.internal == 'true'"
            " && (github.event_name != 'pull_request' || !github.event.pull_request.draft) }}\n",
            self.job,
        )
        self.assertNotIn("        extended-overlay,\n", self.gate.split("    if:")[0])
        self.assertIn('-m ""', self.job)
        command = self.job.replace("\\\n", " ")
        self.assertRegex(
            command,
            r'python3 -I futureagi/\.ci/cloud_suite_report\.py "\$RUNNER_TEMP"\s+'
            r"\.github/ee-overlay-known-failures\.txt\s+"
            r"\.github/ee-overlay-collected-floor\.txt\s+"
            r'\.github/ee-overlay-expected-modules\.txt >> "\$GITHUB_STEP_SUMMARY"',
        )
        self.assertIn(
            'if [[ "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == refs/heads/main ]]; then\n'
            "            exec 2>/dev/null\n",
            self.job,
        )
        self.assertIn("CLOUD_DEPLOYMENT: DEV", self.job)
        self.assertIn("--ds=cloud_test_settings --create-db", self.job)
        self.assertIn("cloud_test_settings", self.job)
        self.assertIn("Cloud routes reachable", self.job)
        self.assertIn("-p collected_ids --ci-full-nodeids", self.job)
        self.assertIn(f" ee/cloud/tests > {os.devnull} 2>&1\n", self.job)
        self.assertNotIn("continue-on-error", self.job)
        self.assertNotIn("upload-artifact", self.job)

    def test_bootstrap_is_removed_when_calibration_lands(self):
        present = [
            (ROOT / ".github" / f"ee-overlay-{name}.txt").is_file()
            for name in ("known-failures", "collected-floor", "expected-modules")
        ]
        self.assertEqual(
            any(present), all(present), "land all calibration files together"
        )
        if all(present):
            self.assertNotIn("OVERLAY_BOOTSTRAP:", self.job)
        else:
            self.assertIn('OVERLAY_BOOTSTRAP: "1"', self.job)


class CloudSuiteReportTest(unittest.TestCase):
    COUNTS = (
        "Extended overlay: 3 collected, 1 passed, 1 failed, 1 skipped (1 retention).\n"
    )
    INVALID_RECEIPT = "Extended overlay: missing, invalid or incomplete run receipts.\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.inventory = self.root / "cloud-ids.txt"
        self.terminal = self.root / "cloud-terminal.jsonl"
        self.exit_status = self.root / "cloud-exit.txt"
        self.known = self.root / "known-failures"
        self.floor = self.root / "collected-floor"
        self.modules = self.root / "expected-modules"
        self.rows = [
            self.row("retention", "passed"),
            self.row("PRIVATE_bad", "failed"),
            self.row("PRIVATE_other", "runtime-skip"),
        ]
        self.write_receipts(self.rows)
        self.write_hashes(self.known, [self.rows[1][1]])
        self.write_hashes(self.modules, self.module_names(self.rows))
        self.floor.write_text("3\n")

    @staticmethod
    def row(module, status, case="test_PRIVATE"):
        node = f"ee/cloud/tests/test_{module}.py::{case}"
        call = ["call", status]
        if status == "runtime-skip":
            call.append("PRIVATE fixture detail")
        return [
            hashlib.sha256(node.encode()).hexdigest(),
            node,
            [["setup", "passed"], call, ["teardown", "passed"]],
        ]

    @staticmethod
    def module_names(rows):
        return {node.split("::", 1)[0] for _, node, _ in rows}

    @staticmethod
    def digest(value):
        from cloud_suite_report import SALT

        return hashlib.sha256((SALT + value).encode()).hexdigest()

    def write_hashes(self, path, values):
        path.write_text("".join(f"{key}\n" for key in sorted(map(self.digest, values))))

    def write_terminal(self, rows):
        self.terminal.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def write_receipts(self, rows, exit_code=1):
        self.inventory.write_text(
            "".join(f"{key[:24]} {node}\n" for key, node, _ in rows)
        )
        self.write_terminal(rows)
        self.exit_status.write_text(f"{exit_code}\n")

    def run_report(self, **context):
        env = os.environ.copy()
        for name in (
            "OVERLAY_BOOTSTRAP",
            "GITHUB_EVENT_NAME",
            "GITHUB_REF",
            "RELEASE_GATE",
        ):
            env.pop(name, None)
        result = subprocess.run(
            [
                "python3",
                "-I",
                ROOT / "futureagi/.ci/cloud_suite_report.py",
                self.root,
                self.known,
                self.floor,
                self.modules,
            ],
            env=env | context,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stderr, result.stdout)
        self.assertNotRegex(
            result.stdout, r"PRIVATE|::|Traceback|ee/cloud/tests/|test_retention\.py"
        )
        return result

    def assert_report(self, result, code, output):
        self.assertEqual(result.returncode, code)
        self.assertEqual(result.stdout, output)

    def test_known_failure_passes_with_counts_only(self):
        self.assert_report(self.run_report(), 0, self.COUNTS)

    def test_unknown_failure_fails_with_empty_known_failures(self):
        self.known.write_text("")
        key = self.digest(self.rows[1][1])
        self.assert_report(
            self.run_report(), 1, self.COUNTS + f"Unknown failure: {key}\n"
        )

    def test_swapped_failure_fails_even_at_equal_count(self):
        fixed = self.digest(self.rows[1][1])
        self.rows[1] = self.row("PRIVATE_bad", "failed", "test_PRIVATE_new")
        self.write_receipts(self.rows)
        unknown = self.digest(self.rows[1][1])
        self.assert_report(
            self.run_report(),
            1,
            self.COUNTS
            + f"Unknown failure: {unknown}\nfixed: remove its line: {fixed}\n",
        )

    def test_listed_failure_now_passing_requires_removing_its_hash(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        key = self.digest(self.rows[1][1])
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("2 passed, 0 failed", result.stdout)
        self.assertIn(f"fixed: remove its line: {key}\n", result.stdout)
        # On a release tag it is reported and does not stop the images; a new
        # failure does.
        released = self.run_report(RELEASE_GATE="true")
        self.assert_report(released, 0, result.stdout)
        self.known.write_text("")
        self.rows[1][2][1][1] = "failed"
        self.write_receipts(self.rows)
        self.assertEqual(self.run_report(RELEASE_GATE="true").returncode, 1)

    def test_empty_known_failures_passes_only_when_no_tests_failed(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        self.known.write_text("")
        self.assert_report(
            self.run_report(),
            0,
            "Extended overlay: 3 collected, 2 passed, 0 failed, 1 skipped (1 retention).\n",
        )

    def test_collected_floor_still_applies_when_failures_fell(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        self.known.write_text("")
        self.floor.write_text("4\n")
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("0 failed", result.stdout)
        self.assertIn("collected count below floor (3 < 4)", result.stdout)

    def test_missing_collected_module_fails_even_when_floor_met(self):
        self.rows[-1] = self.row("PRIVATE_new", "passed")
        self.write_receipts(self.rows)
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("3 collected", result.stdout)
        self.assertIn("expected modules missing: 1", result.stdout)

    def test_additional_module_does_not_break_module_guard(self):
        self.write_receipts(self.rows + [self.row("PRIVATE_new", "passed")])
        self.assert_report(
            self.run_report(),
            0,
            "Extended overlay: 4 collected, 2 passed, 1 failed, 1 skipped (1 retention).\n",
        )

    def test_bootstrap_ignores_calibration_and_emits_sorted_full_id_hashes(self):
        self.known.write_text("PRIVATE malformed calibration\n")
        self.floor.unlink()
        self.modules.unlink()
        prefix = "test_PRIVATE[" + "x" * 300
        failed = [self.row("PRIVATE_bad", "failed", prefix + suffix) for suffix in "ab"]
        failed.sort(key=lambda row: self.digest(row[1]), reverse=True)
        rows = [self.rows[0], *failed, self.rows[2]]
        self.write_receipts(rows)
        failures = "".join(f"{self.digest(row[1])}\n" for row in reversed(failed))
        module_hashes = sorted(map(self.digest, self.module_names(rows)))
        modules = "".join(f"{key}\n" for key in module_hashes)
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"),
            0,
            "Extended overlay: 4 collected, 1 passed, 2 failed, 1 skipped (1 retention).\n"
            f"BEGIN KNOWN FAILURES\n{failures}END KNOWN FAILURES\n"
            f"BEGIN EXPECTED MODULES\n{modules}END EXPECTED MODULES\n",
        )

    def test_bootstrap_rejects_truncated_failing_nodeid(self):
        row = self.row("PRIVATE_bad", "failed", "test_PRIVATE" + "x" * 300)
        row[1] = row[1][:300]  # Keep the digest of the original, full nodeid.
        self.rows[1] = row
        self.write_receipts(self.rows)
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"),
            1,
            self.COUNTS
            + "Extended overlay: failing test identity could not be verified.\n",
        )

    def test_bootstrap_still_requires_valid_receipts(self):
        self.terminal.write_text("PRIVATE invalid json")
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"), 1, self.INVALID_RECEIPT
        )

    def test_zero_collection_and_zero_retention_fail_even_in_bootstrap(self):
        self.rows[0][2][1][1] = "failed"
        self.write_hashes(self.known, [row[1] for row in self.rows[:2]])
        for rows, status, diagnostic in (
            (self.rows, 1, "no retention tests passed"),
            ([], 0, "no tests collected"),
        ):
            self.write_receipts(rows, exit_code=status)
            for context in ({}, {"OVERLAY_BOOTSTRAP": "1"}):
                with self.subTest(collected=len(rows), context=context):
                    result = self.run_report(**context)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(diagnostic, result.stdout)
                    self.assertNotIn("BEGIN", result.stdout)

    def test_main_push_reports_unknown_failure_without_calibration_or_hashes(self):
        self.known.unlink()
        self.floor.unlink()
        self.modules.unlink()
        for bootstrap in ("", "1"):
            with self.subTest(bootstrap=bootstrap):
                self.assert_report(
                    self.run_report(
                        GITHUB_EVENT_NAME="push",
                        GITHUB_REF="refs/heads/main",
                        OVERLAY_BOOTSTRAP=bootstrap,
                    ),
                    0,
                    self.COUNTS,
                )

    def test_main_push_reports_guards_and_invalid_receipts_without_failing(self):
        context = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}
        self.write_receipts([], exit_code=0)
        self.assert_report(
            self.run_report(**context),
            0,
            "Extended overlay: 0 collected, 0 passed, 0 failed, 0 skipped (0 retention).\n"
            "Extended overlay: no tests collected.\n"
            "Extended overlay: no retention tests passed.\n",
        )
        self.exit_status.unlink()
        self.assert_report(self.run_report(**context), 0, self.INVALID_RECEIPT)

    def test_report_only_requires_main_push_or_explicit_bootstrap(self):
        self.known.unlink()
        for context in (
            {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/dev"},
            {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/heads/main"},
            {"OVERLAY_BOOTSTRAP": "true"},
        ):
            with self.subTest(context=context):
                self.assertEqual(self.run_report(**context).returncode, 1)

    def test_enforcement_requires_all_calibration_files(self):
        for path in (self.known, self.floor, self.modules):
            with self.subTest(path=path.name):
                data = path.read_bytes()
                path.unlink()
                self.assert_report(
                    self.run_report(),
                    1,
                    self.COUNTS
                    + "Extended overlay: missing or invalid calibration files.\n",
                )
                path.write_bytes(data)

    def test_calibration_hash_lists_require_canonical_sorted_unique_lines(self):
        low, high = b"a" * 64, b"b" * 64
        for path in (self.known, self.modules):
            data = path.read_bytes()
            for invalid in (
                low + b"\n" + low + b"\n",  # Duplicate.
                high + b"\n" + low + b"\n",  # Unsorted.
                low,  # Missing line terminator.
                low + b"\n\n",
                high + b"\r\n",
                low + b" \n",
                low.upper() + b"\n",
                low[:-1] + b"\n",
                b"# PRIVATE\n",
            ):
                with self.subTest(path=path.name, invalid=invalid):
                    path.write_bytes(invalid)
                    result = self.run_report()
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("missing or invalid calibration files", result.stdout)
            path.write_bytes(data)

    def test_calibration_requires_positive_floor_and_nonempty_modules(self):
        for invalid in ("", "-1", "0\n", "3\n4", "PRIVATE"):
            with self.subTest(floor=invalid):
                self.floor.write_text(invalid)
                result = self.run_report()
                self.assertEqual(result.returncode, 1)
                self.assertIn("missing or invalid calibration files", result.stdout)
        self.floor.write_text("3\n")
        self.modules.write_text("")
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing or invalid calibration files", result.stdout)

    def test_setup_skip_and_teardown_error_are_distinct_item_outcomes(self):
        self.rows[1][2] = [["setup", "declared-skip"], ["teardown", "passed"]]
        for status, exit_code, expected in (
            ("passed", 0, "0 failed, 2 skipped"),
            ("failed", 1, "1 failed, 1 skipped"),
        ):
            with self.subTest(status=status):
                self.rows[-1][2][-1] = ["teardown", status]
                self.write_receipts(self.rows, exit_code=exit_code)
                self.write_hashes(self.known, [self.rows[-1][1]] if exit_code else [])
                result = self.run_report()
                self.assertEqual(result.returncode, 0)
                self.assertIn(expected, result.stdout)

    def test_invalid_or_incomplete_receipts_fail_without_disclosure(self):
        for defect in (
            "deselected",
            "duplicate",
            "duplicate inventory",
            "unknown key",
            "wrong node",
            "incomplete",
            "unknown status",
            "unsafe module",
            "exit mismatch",
            "crash",
            "missing exit",
            "bad json",
        ):
            with self.subTest(defect=defect):
                rows = json.loads(json.dumps(self.rows))
                self.write_receipts(rows)
                if defect == "deselected":
                    rows.pop()
                elif defect == "duplicate":
                    rows[-1] = rows[1]
                elif defect == "duplicate inventory":
                    self.inventory.write_text(self.inventory.read_text() * 2)
                elif defect == "unknown key":
                    rows[-1][0] = "0" * 64
                elif defect == "wrong node":
                    rows[-1][1] = rows[1][1]
                elif defect == "incomplete":
                    rows[-1][2].pop()
                elif defect == "unknown status":
                    rows[-1][2][1] = ["call", "PRIVATE"]
                elif defect == "unsafe module":
                    original = rows[1][1]
                    rows[1][1] = original.replace("test_PRIVATE_bad", "../PRIVATE")
                    self.inventory.write_text(
                        self.inventory.read_text().replace(original, rows[1][1])
                    )
                elif defect in ("exit mismatch", "crash"):
                    self.exit_status.write_text(
                        "0" if defect == "exit mismatch" else "2"
                    )
                elif defect == "missing exit":
                    self.exit_status.unlink()
                self.write_terminal(rows)
                if defect == "bad json":
                    self.terminal.write_text("PRIVATE")
                self.assert_report(self.run_report(), 1, self.INVALID_RECEIPT)


if __name__ == "__main__":
    unittest.main()
