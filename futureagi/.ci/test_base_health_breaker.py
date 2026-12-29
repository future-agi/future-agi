"""Pin base-health-breaker.yml: the breaker runs on dev pushes only, with the
breaker's scopes and no secret but GITHUB_TOKEN; pull requests run its self-test."""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/base-health-breaker.yml"
SCRIPT = ".github/scripts/devflow_tick.py"
SELF_TEST = "python3 -I .github/scripts/test_devflow_tick.py -v"
# The train's tests, its chaos regression tests and the chaos smoke run.
TRAIN_SELF_TESTS = (
    "python3 -I .github/scripts/test_devflow_train.py",
    "python3 -I .github/scripts/test_devflow_chaos_repros.py",
    "python3 -I .github/scripts/test_devflow_chaos.py",
)
ON = (
    "  push:",
    "    branches: [dev]",
    "  pull_request:",
    "    paths:",
    '      - ".github/scripts/devflow_tick.py"',
    '      - ".github/scripts/test_devflow_tick.py"',
    '      - ".github/scripts/devflow_train.py"',
    '      - ".github/scripts/test_devflow_train.py"',
    '      - ".github/scripts/devflow_chaos.py"',
    '      - ".github/scripts/test_devflow_chaos.py"',
    '      - ".github/scripts/test_devflow_chaos_repros.py"',
    '      - ".github/scripts/gce_route.py"',
    '      - ".github/scripts/fixtures/devflow_gce/**"',
    '      - ".github/workflows/base-health-breaker.yml"',
)
# A schedule runs main's copy; a merge group runs the candidate's file.
OTHER_EVENTS = (
    "schedule",
    "workflow_dispatch",
    "merge_group",
    "pull_request_target",
    "workflow_run",
    "workflow_call",
)
BREAKER_SCOPES = {
    "contents": "read",
    "actions": "read",
    "pull-requests": "read",
    "issues": "write",
}
GUARD = (
    "    if: github.repository == 'future-agi/future-agi'"
    " && github.event_name == 'push'"
)
RUN = (
    "        run: python3 -I .github/scripts/devflow_tick.py --breaker-only"
    ' | tee -a "$GITHUB_STEP_SUMMARY"'
)
ENV = (
    "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
    "GITHUB_REPOSITORY: ${{ github.repository }}",
    "DEVFLOW_HEARTBEAT: ${{ vars.DEVFLOW_HEARTBEAT }}",
    "DEVFLOW_TRAIN_LOGIN: ${{ vars.DEVFLOW_TRAIN_LOGIN }}",
)
GROUP = (
    "  group: base-health-breaker-"
    "${{ github.event_name == 'push' && 'dev' || github.run_id }}"
)


def uncommented(text):
    """The workflow without comment lines and trailing comments."""
    kept = []
    for line in text.split("\n"):
        if line.lstrip().startswith("#"):
            continue
        kept.append(re.sub(r"\s+#\s.*$", "", line))
    return "\n".join(kept)


def block(text, header, indent):
    """The lines under `header` (a line at `indent` spaces) up to the next line
    at that indent or less."""
    lines = text.split("\n")
    start = lines.index(" " * indent + header)
    out = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        out.append(line)
    return "\n".join(out).strip("\n")


def jobs(text):
    body = block(text, "jobs:", 0)
    names = re.findall(r"^  ([\w-]+):$", body, re.M)
    return {name: block(body, name + ":", 2) for name in names}


def scopes(job):
    lines = block(job, "permissions:", 4)
    return dict(re.findall(r"^\s+([\w-]+):\s*(\w+)\s*$", lines, re.M))


class BaseHealthBreakerWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.raw = WORKFLOW.read_text(encoding="utf-8")
        self.code = uncommented(self.raw)
        self.jobs = jobs(self.code)

    def test_triggers_are_dev_pushes_and_its_own_pull_requests(self):
        self.assertEqual(
            re.findall(r"^([\w-]+):", self.code, re.M),
            ["name", "on", "permissions", "concurrency", "jobs"],
        )
        self.assertEqual(block(self.code, "on:", 0), "\n".join(ON))
        events = "|".join(OTHER_EVENTS)
        self.assertNotRegex(self.code, rf"(?m)^\s*({events}):")

    def test_permissions_are_the_breakers_and_no_more(self):
        self.assertIn("\npermissions: {}\n", self.code)
        self.assertEqual(sorted(self.jobs), ["breaker", "self-test"])
        self.assertEqual(scopes(self.jobs["breaker"]), BREAKER_SCOPES)
        self.assertEqual(scopes(self.jobs["self-test"]), {"contents": "read"})
        writes = re.findall(r"(?m)^\s*([\w-]+):\s*write\s*$", self.code)
        self.assertEqual(writes, ["issues"])
        self.assertNotIn("write-all", self.code)

    def test_no_secret_but_github_token(self):
        secrets = set(re.findall(r"secrets\.(\w+)", self.raw))
        self.assertEqual(secrets, {"GITHUB_TOKEN"})
        # Also secrets['X'], toJSON(secrets) and a `secrets:` key.
        token = "${{ secrets.GITHUB_TOKEN }}"
        self.assertEqual(self.code.count(token), 1)
        self.assertNotRegex(self.code.replace(token, ""), r"(?i)\bsecrets\b")
        self.assertNotRegex(self.code, r"secrets\s*:")
        self.assertNotRegex(self.code, r"(?i)slack")
        self.assertNotIn("environment:", self.code)

    def test_only_a_dev_push_runs_the_breaker(self):
        job = self.jobs["breaker"]
        lines = job.split("\n")
        self.assertIn(GUARD, lines)
        self.assertIn("    timeout-minutes: 10", lines)
        # bash -eo pipefail: a failing breaker is not hidden by its tee.
        self.assertIn("    defaults:\n      run:\n        shell: bash\n", job)
        self.assertIn("          sparse-checkout: .github/scripts", lines)
        self.assertIn(RUN, lines)
        for env in ENV:
            self.assertIn("          " + env, lines)
        # Exactly these env entries, so none can carry another secret.
        entries = [line.strip() for line in block(job, "env:", 8).split("\n")]
        self.assertEqual(entries, list(ENV))
        every_job = "\n".join(self.jobs.values())
        self.assertEqual(every_job.count(SCRIPT), 1)

    def test_pull_requests_run_only_the_self_test(self):
        job = self.jobs["self-test"]
        lines = job.split("\n")
        self.assertIn("    if: github.event_name == 'pull_request'", lines)
        # Only self-tests run on a pull request: the breaker's, then the
        # train's and the chaos simulator's. No step runs the breaker itself.
        runs = re.findall(r"(?m)^\s*- run: (.+)$", job)
        self.assertEqual(runs, [SELF_TEST, *TRAIN_SELF_TESTS])
        self.assertEqual(len(re.findall(r"(?m)^\s*(?:- )?run:", job)), len(runs))
        self.assertNotIn(SCRIPT, job)
        self.assertNotIn("--breaker-only", job)

    def test_one_breaker_at_a_time_never_cancelled(self):
        lines = block(self.code, "concurrency:", 0).split("\n")
        self.assertIn(GROUP, lines)
        self.assertIn("  cancel-in-progress: false", lines)

    def test_actions_are_pinned_and_keep_no_token(self):
        uses = re.findall(r"(?m)^\s*(?:- )?uses:\s*(\S+)", self.code)
        self.assertTrue(uses)
        for ref in uses:
            with self.subTest(uses=ref):
                self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
        for name, job in self.jobs.items():
            checkouts = job.count("uses: actions/checkout@")
            with self.subTest(job=name):
                self.assertEqual(job.count("persist-credentials: false"), checkouts)


if __name__ == "__main__":
    unittest.main()
