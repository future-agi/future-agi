"""Exercise e2e-db-control.sh with fake `bin/e2e`, dump tools and `timeout`.

No Docker, Postgres or GitHub: the script runs in a scratch checkout whose
compose wrapper and helper tools are stubs, to pin what it prints when a stage
stalls or the caller's own timeout stops it.
"""

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("e2e-db-control.sh")

# bin/e2e compose ...: the migrate (`run`) prints a secret-looking line, then
# either finishes or hangs (FAKE_MIGRATE=hang) after saying it started.
FAKE_E2E = r"""#!/usr/bin/env bash
[[ $1 == compose ]] || exit 2
shift
case $1 in
  ps)
    if [[ " $* " == *" --services "* ]]; then printf 'postgres\nclickhouse\nredis\n'; else echo "postgres Up"; fi ;;
  stop) ;;
  logs) echo "service log of ${*: -1}"; echo "POSTGRES_PASSWORD=hunter2" ;;
  run)
    echo "Applying contenttypes.0001"
    echo "OPENAI_API_KEY=sk-supersecret"
    if [[ ${FAKE_MIGRATE:-ok} == hang ]]; then
      : > "$MARK"
      exec sleep 60
    fi ;;
  exec)
    if [[ $* == *psql* ]]; then echo 160004; fi ;;
esac
"""

FAKE_DB_DUMP = """import sys
if sys.argv[1] == "dump":
    open(sys.argv[2], "w").close()
elif sys.argv[1] == "seed-digest":
    print("rows-abc")
"""

FAKE_E2E_DB = """import sys
if sys.argv[1] in ("recipe", "verify"):
    print("recipe-1")
elif sys.argv[1] == "record":
    print("recorded")
"""

# GNU timeout is not on macOS. This one gives 124 on expiry and, when it is
# itself terminated, stops its command.
FAKE_TIMEOUT = """import signal, subprocess, sys
proc = subprocess.Popen(sys.argv[2:])
def stop(*_):
    proc.kill()
    raise SystemExit(143)
signal.signal(signal.SIGTERM, stop)
try:
    raise SystemExit(proc.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    proc.kill()
    proc.wait()
    raise SystemExit(124)
"""


def install_timeout_shim(directory):
    """Put a `timeout` in DIRECTORY, for hosts without GNU's."""
    shim = Path(directory) / "timeout"
    shim.write_text(f"#!{sys.executable}\n{FAKE_TIMEOUT}")
    shim.chmod(0o755)


class DbControlTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        ci = self.repo / "futureagi" / ".ci"
        ci.mkdir(parents=True)
        (self.repo / "bin").mkdir()
        shutil.copyfile(SCRIPT, ci / SCRIPT.name)
        (ci / "db_dump.py").write_text(FAKE_DB_DUMP)
        (ci / "e2e_db.py").write_text(FAKE_E2E_DB)
        (ci / "e2e_db_migrate.py").write_text("print('migrate')\n")
        fake = self.repo / "bin" / "e2e"
        fake.write_text(FAKE_E2E)
        fake.chmod(0o755)
        shims = root / "shims"
        shims.mkdir()
        install_timeout_shim(shims)
        self.mark = root / "migrate-started"
        self.env = {
            "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
            "KEY": "k",
            "FOUND": "false",
            "PRODUCE": "true",
            "RECORD": str(root / "record"),
            "OUT": str(root / "out"),
            "RUNNER_TEMP": str(root / "tmp"),
            "MARK": str(self.mark),
        }
        self.cmd = ["bash", str(ci / SCRIPT.name)]

    def start(self, **extra):
        return subprocess.Popen(
            self.cmd,
            cwd=self.repo,
            env={**self.env, **extra},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def assert_no_secrets(self, output):
        self.assertNotIn("sk-supersecret", output)
        self.assertNotIn("hunter2", output)

    def test_green_run_timestamps_every_stage(self):
        proc = self.start()
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Saved the E2E database dump as recipe-1.", out)
        starts = re.findall(
            r"^\[\d{4}-\d\d-\d\dT[\d:]+Z\] stage (\S+): start", out, re.M
        )
        ends = re.findall(
            r"^\[\d{4}-\d\d-\d\dT[\d:]+Z\] stage (\S+): end, exit 0", out, re.M
        )
        self.assertEqual(starts, ends)
        self.assertIn("migrate-e2e_scratch_fresh", starts)
        self.assertIn("migrate-e2e_scratch_second", starts)
        self.assertIn("dump-fresh.sql.gz", starts)
        self.assertIn("restore-fresh.sql.gz", starts)
        self.assertIn("compare-second-control.sql.gz", starts)
        self.assert_no_secrets(out)

    def test_stalled_stage_fails_fast_and_is_named_with_its_log(self):
        began = time.monotonic()
        proc = self.start(FAKE_MIGRATE="hang", STAGE_TIMEOUT="1")
        out, _ = proc.communicate(timeout=60)
        self.assertLess(time.monotonic() - began, 30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Stage migrate-e2e_scratch_fresh stalled", out)
        self.assertRegex(out, r"stage migrate-e2e_scratch_fresh: end, exit 124")
        # The log of the stalled stage is printed, and the stack's state.
        self.assertIn("--- migrate-e2e_scratch_fresh.log", out)
        self.assertIn("Applying contenttypes.0001", out)
        self.assertIn("--- compose ps", out)
        self.assert_no_secrets(out)

    def test_sigterm_from_the_outer_timeout_prints_every_log_and_service(self):
        proc = self.start(FAKE_MIGRATE="hang")
        deadline = time.monotonic() + 30
        while not self.mark.exists():
            self.assertLess(time.monotonic(), deadline, "migrate never started")
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143, out)
        self.assertIn("stage migrate-e2e_scratch_fresh: start", out)
        self.assertNotIn("migrate-e2e_scratch_fresh: end", out)
        self.assertIn("--- migrate-e2e_scratch_fresh.log", out)
        self.assertIn("Applying contenttypes.0001", out)
        self.assertIn("--- compose ps", out)
        self.assertIn("service log of postgres", out)
        self.assertIn("service log of clickhouse", out)
        # Only the services the report names, never the others.
        self.assertNotIn("service log of redis", out)
        self.assert_no_secrets(out)

    def test_secret_lines_are_redacted_in_logs_and_service_output(self):
        proc = self.start(FAKE_MIGRATE="hang", STAGE_TIMEOUT="1")
        out, _ = proc.communicate(timeout=60)
        self.assertIn("[redacted: line matches KEY|TOKEN|SECRET|PASSWORD]", out)
        self.assert_no_secrets(out)


if __name__ == "__main__":
    unittest.main()
