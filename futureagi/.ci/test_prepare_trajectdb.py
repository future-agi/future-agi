"""prepare-trajectdb.sh and trajectdb-binary.sh on a fake docker, curl and Python."""

import importlib.util
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CI = ROOT / "futureagi/.ci"
IMAGE = "ghcr.io/future-agi/trajectdb:v9.9.9"
IMAGE_ID = "sha256:" + "a" * 64

DOCKER = f"""#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$CALLS"
case "$*" in
  *"config --images test-trajectdb") echo "${{FAKE_IMAGE-{IMAGE}}}" ;;
  *"ps -q test-trajectdb") echo service-id ;;
  "inspect --format "*) echo "{IMAGE_ID}" ;;
  "image inspect "*) exit "${{FAKE_ABSENT:-0}}" ;;
  "create "*) echo created-id ;;
  "cp "*) printf '#!/bin/sh\\necho "trajectdb 9.9.9"\\n' > "${{@: -1}}" ;;
esac
"""
CURL = """#!/usr/bin/env bash
printf 'curl %s\\n' "${@: -1}" >> "$CALLS"
exit "${FAKE_CURL:-0}"
"""
PYTHON = """#!/usr/bin/env bash
printf 'python %s\\n' "$*" >> "$CALLS"
exit "${FAKE_SCHEMA:-0}"
"""


class PrepareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.backend = self.root / "futureagi"
        (self.backend / ".ci").mkdir(parents=True)
        for name in ("prepare-trajectdb.sh", "trajectdb-binary.sh"):
            shutil.copy(CI / name, self.backend / ".ci" / name)
        scripts = self.root / ".github/scripts"
        scripts.mkdir(parents=True)
        (scripts / "registry-retry.sh").write_text('shift\nexec "$@"\n')
        fakes = {
            self.root / "bin/docker": DOCKER,
            self.root / "bin/curl": CURL,
            self.backend / ".venv/bin/python": PYTHON,
        }
        for path, text in fakes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        (self.root / "tmp").mkdir()
        self.calls = self.root / "calls"
        self.exported = self.root / "github-env"

    def run_script(self, *args, name="prepare-trajectdb.sh", **extra):
        self.calls.write_text("")
        self.exported.write_text("")
        env = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "RUNNER_TEMP": str(self.root / "tmp"),
            "GITHUB_ENV": str(self.exported),
            "TRAJECTDB_URL": "http://127.0.0.1:14318",
            **extra,
        }
        return subprocess.run(
            ["bash", f".ci/{name}", *args],
            cwd=self.backend,
            env={key: value for key, value in env.items() if value is not None},
            capture_output=True,
            text=True,
            check=False,
        )

    def lines(self, prefix):
        return [
            line
            for line in self.calls.read_text().splitlines()
            if line.startswith(prefix)
        ]

    def test_one_process_uses_the_shared_server(self):
        result = self.run_script("0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.lines("python "),
            [
                "python -m tracer.services.trajectdb.apply_schema --url http://127.0.0.1:14318"
            ],
        )
        self.assertEqual(self.lines("docker run"), [])
        self.assertNotIn("FI_XDIST", self.exported.read_text())

    def test_each_worker_gets_a_server_with_the_schema(self):
        result = self.run_script("3")
        self.assertEqual(result.returncode, 0, result.stderr)
        started = self.lines("docker run")
        self.assertEqual(len(started), 3)
        for index, line in enumerate(started):
            self.assertIn(
                f"--publish 127.0.0.1:1460{index}:4318 {IMAGE_ID} serve", line
            )
        self.assertEqual(
            [line.rsplit(" ", 1)[1] for line in self.lines("python ")],
            ["http://127.0.0.1:14318"]
            + [f"http://127.0.0.1:1460{index}" for index in range(3)],
        )

    def test_the_exported_template_names_the_servers_it_started(self):
        self.assertEqual(self.run_script("12").returncode, 0)
        exported = dict(
            line.split("=", 1) for line in self.exported.read_text().splitlines()
        )
        path = ROOT / "futureagi/tfc/settings/xdist_isolation.py"
        spec = importlib.util.spec_from_file_location("xdist_isolation", path)
        isolation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(isolation)
        template = exported[isolation.TRAJECTDB_URL_TEMPLATE_VARIABLE]
        self.assertEqual(
            [f"curl {template.format(index=index)}/readyz" for index in range(12)],
            self.lines("curl "),
        )

    def test_the_live_tests_get_an_executable_binary(self):
        self.assertEqual(self.run_script("0").returncode, 0)
        binary = self.root / "tmp/trajectdb"
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertEqual(
            self.exported.read_text(),
            f"TRAJECTDB_TEST_BINARY={binary}\nTRAJECTDB_BINARY={binary}\n",
        )
        self.assertEqual(self.lines("docker rm"), ["docker rm --force created-id"])

    def test_a_failed_schema_or_a_server_that_never_answers_stops_the_job(self):
        self.assertNotEqual(self.run_script("0", FAKE_SCHEMA="1").returncode, 0)
        result = self.run_script("2", FAKE_CURL="7")
        self.assertEqual(result.returncode, 1)
        self.assertIn("worker gw0 did not become ready", result.stderr)

    def test_a_missing_address_or_a_bad_count_is_refused(self):
        self.assertNotEqual(self.run_script("0", TRAJECTDB_URL=None).returncode, 0)
        for count in ("four", "-1", "100"):
            with self.subTest(count=count):
                self.assertEqual(self.run_script(count).returncode, 2)
                self.assertEqual(self.lines("docker"), [])

    def test_the_image_is_pulled_only_when_the_job_lacks_it(self):
        out = str(self.root / "out")
        run = self.run_script(out, name="trajectdb-binary.sh")
        self.assertEqual((run.returncode, run.stdout), (0, "trajectdb 9.9.9\n"))
        self.assertEqual(self.lines("docker pull"), [])
        run = self.run_script(out, name="trajectdb-binary.sh", FAKE_ABSENT="1")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.lines("docker pull"), [f"docker pull --quiet {IMAGE}"])

    def test_another_image_is_refused(self):
        run = self.run_script("out", name="trajectdb-binary.sh", FAKE_IMAGE="redis:7")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(self.lines("docker create"), [])


if __name__ == "__main__":
    unittest.main()
