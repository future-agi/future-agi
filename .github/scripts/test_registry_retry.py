"""Exercise registry-retry.sh against a fake pull and a fake sleep, offline."""

import json
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SCRIPT = SCRIPTS / "registry-retry.sh"
SIGNATURES = SCRIPTS.parent / "ci-infra-signatures.json"
WORKFLOWS = SCRIPTS.parent / "workflows"

RATE_LIMIT = "toomanyrequests: You have reached your pull rate limit."
HTTP_429 = "Error response from daemon: unexpected status code 429 Too Many Requests"
# ghcr.io as Compose reports it: no 429 and no "too many requests".
GHCR_RATE_LIMIT = "error from registry: retry-after: 32.961µs, allowed: 44000/minute"
# mirror.gcr.io (Artifact Registry) over its per-minute request quota.
MIRROR_QUOTA = (
    "error from registry: Quota exceeded for quota metric 'Requests per project in the US "
    "multi-region' and limit 'Requests per project in the US multi-region per minute' of "
    "service 'artifactregistry.googleapis.com'"
)
TIMEOUT = "Get https://registry-1.docker.io/v2/: dial tcp: i/o timeout"
GATEWAY = "received unexpected HTTP status: 502 Bad Gateway"
# Docker Hub's 502 as containerd reports a digest pull: the URL's digest holds
# digit runs ("…ded446:") that a status rule must not read as an HTTP status.
DIGEST_GATEWAY = (
    "unknown: failed to copy: httpReadSeeker: failed open: unexpected status from GET request to "
    "https://registry-1.docker.io/v2/library/redis/manifests/"
    "sha256:e4ee3e03ce8f75471f40937a7c6b2b0e500390b6812fcdf5cb32c01295ded446: 502 Bad Gateway"
)
DIGEST_MISSING = (
    "unexpected status from GET request to https://registry-1.docker.io/v2/library/redis/manifests/"
    "sha256:e4ee3e03ce8f75471f40937a7c6b2b0e500390b6812fcdf5cb32c01295ded446: 404 Not Found"
)
MISSING = "manifest unknown: manifest unknown"
# The runner DNS failure of 7 Dec 2026 (run 47802408473), as Compose prints it.
DNS = 'Get "https://ghcr.io/v2/": dial tcp: lookup ghcr.io on 127.0.0.53:53: read udp 127.0.0.1:55872->127.0.0.53:53: i/o timeout'
UNKNOWN = "something nobody has seen before"


class RegistryRetry(unittest.TestCase):
    def run_pull(self, outputs, attempts=None, timeout=None, hang_first=0):
        """Run the script on a pull that prints outputs[i] and fails, then succeeds."""
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            (temp / "outputs.json").write_text(json.dumps(outputs))
            pull = temp / "pull"
            pull.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env python3
                    import json, pathlib, sys
                    count = pathlib.Path({str(temp / "count")!r})
                    n = int(count.read_text()) if count.exists() else 0
                    count.write_text(str(n + 1))
                    outputs = json.loads(pathlib.Path({str(temp / "outputs.json")!r}).read_text())
                    if n < {hang_first}:
                        import time
                        time.sleep(30)
                    if n < len(outputs):
                        print(outputs[n])
                        sys.exit(18)
                    print("pulled")
                    """
                )
            )
            pull.chmod(0o755)
            sleep = temp / "sleep"
            sleep.write_text(f'#!/bin/sh\necho "$1" >> {temp / "slept"}\n')
            sleep.chmod(0o755)
            env = {"PATH": f"{temp}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"}
            if attempts is not None:
                env["REGISTRY_RETRY_ATTEMPTS"] = attempts
            if timeout is not None:
                env["REGISTRY_RETRY_TIMEOUT"] = timeout
            run = subprocess.run(
                ["bash", str(SCRIPT), "Test pull", str(pull)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            slept = (
                (temp / "slept").read_text().split()
                if (temp / "slept").exists()
                else []
            )
            count = temp / "count"
            calls = int(count.read_text()) if count.exists() else 0
            return run, [int(s) for s in slept], calls

    def test_a_rate_limit_backs_off_and_then_succeeds(self):
        for message in (RATE_LIMIT, HTTP_429, GHCR_RATE_LIMIT, MIRROR_QUOTA):
            with self.subTest(message=message):
                run, slept, calls = self.run_pull([message, message, message])
                self.assertEqual(run.returncode, 0, run.stdout)
                self.assertEqual(slept, [30, 60, 120])
                self.assertEqual(calls, 4)
                self.assertIn("registry rate limit on attempt 1/4", run.stdout)

    def test_a_rate_limit_that_outlasts_the_attempts_fails_with_its_status(self):
        run, slept, calls = self.run_pull([RATE_LIMIT] * 4)
        self.assertEqual(run.returncode, 18)
        self.assertEqual((slept, calls), ([30, 60, 120], 4))
        self.assertIn(
            "failed (attempt 4/4, exit 18) after a registry rate limit", run.stdout
        )

    def test_a_transient_error_retries_with_a_short_backoff(self):
        run, slept, calls = self.run_pull([TIMEOUT, GATEWAY])
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual((slept, calls), ([20, 40], 3))

    def test_a_status_is_read_after_the_url_not_inside_its_digest(self):
        run, slept, calls = self.run_pull([DIGEST_GATEWAY])
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual((slept, calls), ([20], 2))
        run, slept, calls = self.run_pull([DIGEST_MISSING])
        self.assertEqual((run.returncode, slept, calls), (18, [], 1))

    def test_a_runner_dns_failure_is_transient_and_gets_the_longer_budget(self):
        run, slept, calls = self.run_pull([DNS, DNS, DNS])
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual((slept, calls), ([20, 40, 60], 4))
        run, slept, calls = self.run_pull(["dial tcp: lookup ghcr.io on 10.0.0.2:53: no such host"])
        self.assertEqual((run.returncode, slept, calls), (0, [20], 2))

    @unittest.skipUnless(shutil.which("timeout"), "needs GNU timeout")
    def test_a_stalled_pull_is_stopped_and_retried(self):
        run, slept, calls = self.run_pull([], attempts="2", timeout="1", hang_first=1)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual((slept, calls), ([20], 2))
        self.assertIn("pull timeout on attempt 1/2", run.stdout)
        # A pull that stalls on every attempt fails with the timeout's status.
        run, slept, calls = self.run_pull([], attempts="2", timeout="1", hang_first=9)
        self.assertEqual((run.returncode, slept, calls), (124, [20], 2))

    def test_a_bad_timeout_fails_closed(self):
        run, _, calls = self.run_pull([], timeout="x")
        self.assertEqual((run.returncode, calls), (2, 0))

    def test_permanent_and_unknown_errors_fail_at_once(self):
        # An apt signature is the batch train's, never a pull retry.
        apt = "Get:1 http://archive.ubuntu.com/ubuntu noble InRelease exit code 124"
        for message in (
            MISSING,
            "unauthorized: authentication required",
            # The same registry prefix on a permanent reply is not a rate limit.
            "error from registry: manifest unknown",
            "error from registry: denied",
            UNKNOWN,
            "",
            apt,
        ):
            with self.subTest(message=message):
                run, slept, calls = self.run_pull([message])
                self.assertEqual(run.returncode, 18)
                self.assertEqual((slept, calls), ([], 1))

    def test_a_success_runs_once_and_keeps_the_output(self):
        run, slept, calls = self.run_pull([])
        self.assertEqual((run.returncode, slept, calls), (0, [], 1))
        self.assertIn("pulled", run.stdout)

    def test_bad_arguments_and_attempts_fail_closed(self):
        run = subprocess.run(
            ["bash", str(SCRIPT), "only-a-label"], capture_output=True, check=False
        )
        self.assertEqual(run.returncode, 2)
        for attempts in ("0", "x", "-1"):
            with self.subTest(attempts=attempts):
                run, _, calls = self.run_pull([TIMEOUT], attempts=attempts)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(calls, 0)

    def test_signatures_are_a_list_of_named_classified_regexes(self):
        signatures = json.loads(SIGNATURES.read_text())
        self.assertIsInstance(signatures, list)
        # The batch train reads this file too, with Python's re. It translates
        # only these POSIX classes, and matches the apt class across lines.
        posix = {"[:space:]": r"\s", "[:digit:]": r"\d"}
        for entry in signatures:
            self.assertEqual(set(entry), {"name", "class", "regex"}, entry)
            self.assertIn(
                entry["class"], {"rate_limit", "transient", "permanent", "apt"}
            )
            regex = entry["regex"]
            for posix_class, python_class in posix.items():
                regex = regex.replace(posix_class, python_class)
            self.assertNotRegex(regex, r"\[:[a-z]+:\]", entry["name"])
            re.compile(regex)
        self.assertEqual(len({entry["name"] for entry in signatures}), len(signatures))

    def test_every_registry_pull_in_the_suites_goes_through_the_script(self):
        backend = (WORKFLOWS / "backend-ci.yml").read_text()
        e2e = (WORKFLOWS / "e2e-ci.yml").read_text()
        profile = (WORKFLOWS / "e2e-stack-profile.yml").read_text()
        # No bare pull, and no `up` without the retried pull before it.
        for text in (backend, e2e, profile):
            self.assertNotIn("toomanyrequests", text)
            for line in text.splitlines():
                if re.search(r"compose\b.*\bpull\b(?! never)", line):
                    self.assertIn("registry-retry.sh", line, line)
        self.assertEqual(
            backend.count('bash "$GITHUB_WORKSPACE/.github/scripts/registry-retry.sh"'),
            3,
        )
        # The jobs that take the TrajectDB binary out of its image pull in here.
        binary = (SCRIPTS.parent.parent / "futureagi/.ci/trajectdb-binary.sh").read_text()
        pulls = [line for line in binary.splitlines() if "docker pull" in line]
        self.assertEqual(len(pulls), 1)
        self.assertIn(".github/scripts/registry-retry.sh", pulls[0])
        for up in (
            "Start test services",
            "Start test dependencies",
        ):
            step = backend.split(f"      - name: {up}\n", 1)[1].split("\n      - ", 1)[
                0
            ]
            self.assertLess(
                step.index("registry-retry.sh"), step.index(" up -d --pull never --wait")
            )
        # No service start on the backend path can pull: the only pull is retried.
        ups = [line for line in backend.splitlines() if re.search(r"compose\b.*\bup\b", line)]
        self.assertEqual(len(ups), 2)
        for line in ups:
            self.assertIn(" up -d --pull never --wait ", line)
        # The shard's health gate waits for the background prefetch and fails
        # clearly if it failed, then runs `up --pull never` (environment/setup.sh).
        prefetch_step = backend.split("      - name: Prefetch service images in the background\n", 1)[1].split("\n      - ", 1)[0]
        self.assertIn('echo "$?" > "$RUNNER_TEMP/service-pull.status"', prefetch_step)
        setup = (SCRIPTS.parent / "actions/backend-test-packages/environment/setup.sh").read_text()
        self.assertIn("service-pull.status", setup)
        self.assertIn("The service image prefetch failed", setup)
        self.assertIn("up -d --pull never --wait", setup)
        for text in (e2e, profile):
            prefetch = text.split("      - name: Prefetch vendor images\n", 1)[1]
            self.assertIn("registry-retry.sh", prefetch.split("\n      - ", 1)[0])
        # Every stack boot, in every job, comes after a retried pull in that job.
        for text in (e2e, profile):
            ups = [m.start() for m in re.finditer(r"^\s+(?:run: )?bin/e2e up\s*$", text, re.M)]
            self.assertTrue(ups)
            for at in ups:
                job = max(m.start() for m in re.finditer(r"^  [A-Za-z0-9_-]+:\n", text[:at], re.M))
                self.assertIn("registry-retry.sh", text[job:at], text[job:at][-300:])
        self.assertEqual(
            len(re.findall(r"^\s+(?:run: )?bin/e2e up\s*$", e2e, re.M)),
            e2e.count("      - name: Prefetch vendor images\n"),
        )

    def test_the_candidate_script_starts_after_the_ee_checkout(self):
        # The EE checkout writes a token that its own last step drops. A step
        # that runs the candidate's script before that would run beside it.
        backend = (WORKFLOWS / "backend-ci.yml").read_text()
        job = backend.split("\n  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[0]
        steps = job.split("\n      - ")
        names = [step.split("\n", 1)[0] for step in steps]
        ee = next(i for i, n in enumerate(names) if n.startswith("name: Checkout EE"))
        for step in steps[:ee]:
            self.assertNotIn("registry-retry.sh", step)
        prefetch = next(i for i, n in enumerate(names) if "Prefetch service images" in n)
        self.assertGreater(prefetch, ee)


if __name__ == "__main__":
    unittest.main(verbosity=2)
