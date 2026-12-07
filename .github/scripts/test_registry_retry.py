"""Exercise registry-retry.sh against a fake pull and a fake sleep, offline."""

import json
import re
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
TIMEOUT = "Get https://registry-1.docker.io/v2/: dial tcp: i/o timeout"
GATEWAY = "received unexpected HTTP status: 502 Bad Gateway"
MISSING = "manifest unknown: manifest unknown"
UNKNOWN = "something nobody has seen before"


class RegistryRetry(unittest.TestCase):
    def run_pull(self, outputs, attempts=None):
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
        for message in (RATE_LIMIT, HTTP_429, GHCR_RATE_LIMIT):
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
        self.assertEqual((slept, calls), ([10, 20], 3))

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
                if re.search(r"compose\b.*\bpull\b", line):
                    self.assertIn("registry-retry.sh", line, line)
        # The backend pulls go through the mirror-first script, which ends in
        # a registry-retry.sh pull.
        pull_script = (SCRIPTS / "pull-service-images.sh").read_text()
        self.assertIn('registry-retry.sh" "$label" "${compose[@]}" pull', pull_script)
        self.assertEqual(
            backend.count('bash "$GITHUB_WORKSPACE/.github/scripts/pull-service-images.sh"'),
            3,
        )
        for up in ("Start test services", "Start test dependencies"):
            step = backend.split(f"      - name: {up}\n", 1)[1].split("\n      - ", 1)[
                0
            ]
            self.assertLess(
                step.index("pull-service-images.sh"), step.index(" up -d --wait")
            )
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
            self.assertNotIn("pull-service-images.sh", step)
        prefetch = next(i for i, n in enumerate(names) if "Prefetch service images" in n)
        self.assertGreater(prefetch, ee)


IMAGES = [
    "postgres:16-alpine",
    "redis:7-alpine",
    "clickhouse/clickhouse-server:25.3-alpine",
    "ghcr.io/coollabsio/minio:RELEASE.2025-10-15T17-29-55Z@sha256:" + "6" * 64,
    "registry.example:5000/team/tool:1",
]
MIRRORED = {
    "postgres:16-alpine": "mirror.gcr.io/library/postgres:16-alpine",
    "redis:7-alpine": "mirror.gcr.io/library/redis:7-alpine",
    "clickhouse/clickhouse-server:25.3-alpine": "mirror.gcr.io/clickhouse/clickhouse-server:25.3-alpine",
}
COMPOSE_PULL = "compose -f docker-compose.test.yml -p futureagi-test pull --policy missing --quiet"


class PullServiceImages(unittest.TestCase):
    """pull-service-images.sh against a fake docker, offline."""

    def run_script(self, mirror_fail=(), compose_outputs=(), config_fails=False):
        """compose_outputs[i] is what the i-th `compose pull` prints before failing."""
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            docker = temp / "docker"
            docker.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env python3
                    import json, pathlib, sys
                    temp = pathlib.Path({str(temp)!r})
                    args = sys.argv[1:]
                    with open(temp / "calls", "a") as log:
                        log.write(" ".join(args) + "\\n")
                    cfg = json.loads((temp / "cfg.json").read_text())
                    if args[0] == "compose" and "config" in args:
                        if cfg["config_fails"]:
                            sys.exit(1)
                        print("\\n".join(cfg["images"]))
                    elif args[0] == "compose" and "pull" in args:
                        count = temp / "compose_pulls"
                        n = int(count.read_text()) if count.exists() else 0
                        count.write_text(str(n + 1))
                        if n < len(cfg["compose_outputs"]):
                            print(cfg["compose_outputs"][n])
                            sys.exit(18)
                    elif args[0] == "pull":
                        if args[-1] in cfg["mirror_fail"]:
                            print("Error response from daemon: " + args[-1] + ": not found", file=sys.stderr)
                            sys.exit(1)
                    elif args[0] != "tag":
                        sys.exit(99)
                    """
                )
            )
            docker.chmod(0o755)
            (temp / "cfg.json").write_text(
                json.dumps(
                    {
                        "images": IMAGES,
                        "mirror_fail": list(mirror_fail),
                        "compose_outputs": list(compose_outputs),
                        "config_fails": config_fails,
                    }
                )
            )
            sleep = temp / "sleep"
            sleep.write_text(f'#!/bin/sh\necho "$1" >> {temp / "slept"}\n')
            sleep.chmod(0o755)
            env = {"PATH": f"{temp}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"}
            run = subprocess.run(
                ["bash", str(SCRIPTS / "pull-service-images.sh"), "Service image pull"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            calls = (temp / "calls").read_text().splitlines()
            slept = (
                [int(s) for s in (temp / "slept").read_text().split()]
                if (temp / "slept").exists()
                else []
            )
            return run, calls, slept

    def test_docker_hub_images_come_through_the_mirror_and_keep_their_names(self):
        run, calls, slept = self.run_script()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        pulls = {c.split()[-1] for c in calls if c.startswith("pull ")}
        self.assertEqual(pulls, set(MIRRORED.values()))
        tags = {tuple(c.split()[1:]) for c in calls if c.startswith("tag ")}
        self.assertEqual(tags, {(mirror, name) for name, mirror in MIRRORED.items()})
        # The digest-pinned ghcr image and the other registry never reach the mirror.
        self.assertFalse(
            any("minio" in c or "registry.example" in c for c in calls if c.startswith(("pull ", "tag ")))
        )
        # The last step pulls only what is still missing, so it asks Docker Hub for nothing.
        self.assertEqual([c for c in calls if c.endswith("--quiet") and " pull " in c], [COMPOSE_PULL])
        self.assertEqual(slept, [])

    def test_an_image_the_mirror_cannot_serve_falls_back_to_docker_hub(self):
        run, calls, _ = self.run_script(mirror_fail=[MIRRORED["redis:7-alpine"]])
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        tagged = {c.split()[-1] for c in calls if c.startswith("tag ")}
        self.assertEqual(tagged, {"postgres:16-alpine", "clickhouse/clickhouse-server:25.3-alpine"})
        self.assertIn("::warning::Service image pull: mirror.gcr.io could not serve redis:7-alpine", run.stdout)
        # The compose pull that follows is what fetches redis, from its own registry.
        self.assertIn(COMPOSE_PULL, calls)

    def test_the_fallback_keeps_the_rate_limit_retry(self):
        rate_limit = "toomanyrequests: You have reached your pull rate limit."
        run, calls, slept = self.run_script(
            mirror_fail=list(MIRRORED.values()), compose_outputs=[rate_limit, rate_limit]
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(slept, [30, 60])
        self.assertEqual(calls.count(COMPOSE_PULL), 3)
        self.assertEqual([c for c in calls if c.startswith("tag ")], [])

    def test_a_failed_fallback_fails_the_step(self):
        run, _, _ = self.run_script(
            mirror_fail=list(MIRRORED.values()), compose_outputs=["manifest unknown: manifest unknown"]
        )
        self.assertEqual(run.returncode, 18)
        self.assertIn("Service image pull failed (attempt 1/4, exit 18)", run.stdout)

    def test_an_unreadable_compose_file_fails_before_any_pull(self):
        run, calls, _ = self.run_script(config_fails=True)
        self.assertEqual(run.returncode, 2)
        self.assertFalse(any(c.startswith(("pull ", "tag ")) for c in calls))

    def test_the_mirror_serves_the_images_the_compose_file_names(self):
        # The tags the script retags are the ones the test stack actually uses.
        compose = (SCRIPTS.parent.parent / "futureagi" / "docker-compose.test.yml").read_text()
        for name in MIRRORED:
            self.assertIn(f"image: {name}\n", compose)


if __name__ == "__main__":
    unittest.main(verbosity=2)
