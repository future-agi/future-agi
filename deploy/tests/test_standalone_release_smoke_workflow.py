"""Contract and behavior tests for the Standalone release compose smoke gates.

Verifies:
1. `.github/workflows/release-images.yml` runs `standalone-release-smoke` after
   `standalone` publishes, checks out the release ref, runs
   `cp .env.example .env` + `docker compose up -d` with no version override,
   and fails if `/health/` does not return HTTP 200 before a hard deadline.
2. `.github/workflows/standalone-ci.yml` includes the nightly and `release/**`
   default-compose smoke gate (`standalone-compose-default-smoke`).
3. The shell health-polling logic passes on HTTP 200 and exits non-zero when
   `/health/` never returns 200 before the hard deadline.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

try:
    import yaml

    HAVE_YAML = True
except ModuleNotFoundError:
    HAVE_YAML = False

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load_workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _poll_script(url: str, timeout_seconds: int) -> str:
    return f"""
set -euo pipefail
deadline=$(( $(date +%s) + {timeout_seconds} ))
while true; do
  code=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 2 "{url}" || true)
  if [ "$code" = "200" ]; then
    exit 0
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "timed out (last status: ${{code:-none}})" >&2
    exit 1
  fi
  sleep 1
done
"""


class ReleaseSmokeWorkflowTests(unittest.TestCase):
    def test_standalone_compose_uses_manifest_pinned_images(self) -> None:
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
        expected_tag = f"v{manifest['.']}"
        compose_text = (ROOT / "docker-compose.yml").read_text()
        self.assertIn(
            f"image: futureagi/standalone:${{FUTURE_AGI_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertIn(
            f"FUTURE_AGI_VERSION: ${{FUTURE_AGI_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertIn(
            f"image: futureagi/serving:${{SERVING_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertNotIn(
            "futureagi/standalone:${FUTURE_AGI_VERSION:-latest}", compose_text
        )
        release_config = json.loads((ROOT / "release-please-config.json").read_text())
        extra_paths = {
            entry["path"] for entry in release_config["packages"]["."]["extra-files"]
        }
        self.assertIn("docker-compose.yml", extra_paths)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_release_images_runs_default_compose_smoke_gate(self) -> None:
        wf = _load_workflow("release-images.yml")
        jobs = wf["jobs"]
        self.assertIn("standalone-release-smoke", jobs)
        job = jobs["standalone-release-smoke"]
        # The default stack pulls this release's code-executor image too.
        self.assertEqual(
            job["needs"],
            ["guard", "approve", "backend_tests", "standalone", "code-executor"],
        )
        self.assertIn("needs.standalone.result == 'success'", job["if"])
        self.assertIn("needs.approve.result == 'success'", job["if"])
        self.assertNotIn("always()", job["if"])
        self.assertLessEqual(job["timeout-minutes"], 30)

        checkout = job["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ github.ref }}")

        run_step = job["steps"][1]["run"]
        self.assertIn("cp .env.example .env", run_step)
        self.assertIn(
            "env -u FUTURE_AGI_VERSION -u SERVING_VERSION docker compose up -d",
            run_step,
        )
        self.assertIn("http://127.0.0.1:8000/health/", run_step)
        self.assertIn('"$code" = "200"', run_step)
        self.assertIn("[bootstrap] FAILED", run_step)
        self.assertIn("deadline=", run_step)
        self._assert_profile_loaded_before_start(run_step)

        teardown = job["steps"][-1]
        self.assertEqual(teardown["if"], "always()")
        self.assertIn("docker compose down -v", teardown["run"])

        # The signed update manifest waits for the smoke: a failed smoke makes
        # `failure()` true and stops it, and a run that does not publish
        # Standalone skips the smoke (a skipped need is not a failure).
        manifest = jobs["update-manifest"]
        self.assertIn("standalone-release-smoke", manifest["needs"])
        manifest_if = " ".join(str(manifest["if"]).split())
        self.assertIn("!cancelled() && !failure()", manifest_if)

    @unittest.skipUnless(HAVE_YAML, "PyYAML unavailable")
    def test_standalone_ci_has_nightly_and_release_branch_default_compose_smoke(
        self,
    ) -> None:
        wf = _load_workflow("standalone-ci.yml")
        triggers = wf[True]
        self.assertIn("release/**", triggers["push"]["branches"])
        self.assertIn("release/**", triggers["pull_request"]["branches"])
        crons = [entry["cron"] for entry in triggers["schedule"]]
        self.assertIn("23 4 * * *", crons)

        jobs = wf["jobs"]
        self.assertIn("standalone-compose-default-smoke", jobs)
        job = jobs["standalone-compose-default-smoke"]
        self.assertEqual(job["env"]["FUTURE_AGI_TELEMETRY_DISABLED"], "true")
        self.assertEqual(job["env"]["FUTURE_AGI_TELEMETRY_URL"], "http://127.0.0.1:9")
        # Nightly and manual runs boot the newest release tag's compose files,
        # whose pinned image is published; release/** refs boot themselves.
        steps = {step.get("name"): step for step in job["steps"]}
        release = steps["Check out the newest release"]
        release_if = " ".join(str(release["if"]).split())
        self.assertIn("github.event_name == 'schedule'", release_if)
        self.assertIn("github.event_name == 'workflow_dispatch'", release_if)
        self.assertIn("!startsWith(github.ref, 'refs/heads/release/')", release_if)
        self.assertIn("git ls-remote --tags --refs origin", release["run"])
        self.assertIn("^v[0-9]+\\.[0-9]+\\.[0-9]+$", release["run"])
        self.assertIn('git checkout --quiet "refs/tags/$tag"', release["run"])

        run_step = steps["Boot default Standalone Compose stack and verify /health/"][
            "run"
        ]
        self.assertIn("cp .env.example .env", run_step)
        self.assertIn(
            "env -u FUTURE_AGI_VERSION -u SERVING_VERSION docker compose up -d",
            run_step,
        )
        self.assertIn("http://127.0.0.1:8000/health/", run_step)
        self.assertIn('"$code" = "200"', run_step)
        self.assertIn("[bootstrap] FAILED", run_step)
        self._assert_profile_loaded_before_start(run_step)

    def _assert_profile_loaded_before_start(self, run_step: str) -> None:
        """Docker starts the code executor under fa-code-executor, so the host
        must have that AppArmor profile before the stack starts."""
        profile = run_step.index("sudo bash bin/lib/sandbox-profile.sh --no-recreate")
        self.assertLess(profile, run_step.index("docker compose up -d"))

    def test_bootstrap_failed_log_guard_exits_nonzero(self) -> None:
        script = """
set -euo pipefail
app_logs="$1"
if printf '%s\\n' "$app_logs" | grep -Fq '[bootstrap] FAILED'; then
  echo "detected bootstrap failure" >&2
  exit 1
fi
exit 0
"""
        failed = subprocess.run(
            [
                "bash",
                "-c",
                script,
                "_",
                "[bootstrap] step 1 ok\n[bootstrap] FAILED: migrate exited 1",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("detected bootstrap failure", failed.stderr)

        healthy = subprocess.run(
            ["bash", "-c", script, "_", "[bootstrap] step 1 ok\n[bootstrap] ready"],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        self.assertEqual(healthy.returncode, 0, healthy.stderr)

    def test_health_poll_passes_on_200_and_fails_on_hard_deadline(self) -> None:
        statuses = iter([503, 200])

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                try:
                    code = next(statuses)
                except StopIteration:
                    code = 503
                self.send_response(code)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(os.environ)
            tmp_ctx = tempfile.TemporaryDirectory()
            self.addCleanup(tmp_ctx.cleanup)
            if shutil.which("curl") is None:
                shim = Path(tmp_ctx.name) / "curl"
                shim.write_text(
                    f"#!{sys.executable}\n"
                    "import sys, urllib.error, urllib.request\n"
                    "url = sys.argv[-1]\n"
                    "try:\n"
                    "    with urllib.request.urlopen(url, timeout=2) as r:\n"
                    "        sys.stdout.write(str(r.status))\n"
                    "except urllib.error.HTTPError as e:\n"
                    "    sys.stdout.write(str(e.code))\n"
                    "except Exception:\n"
                    "    sys.stdout.write('000')\n",
                    encoding="utf-8",
                )
                shim.chmod(0o755)
                env["PATH"] = f"{tmp_ctx.name}{os.pathsep}{env.get('PATH', '')}"

            url = f"http://127.0.0.1:{port}/health/"
            ok = subprocess.run(
                ["bash", "-c", _poll_script(url, timeout_seconds=5)],
                env=env,
                capture_output=True,
                check=False,
                text=True,
                timeout=15,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            # Subsequent requests always return 503 -> must fail non-zero at hard deadline.
            fail = subprocess.run(
                ["bash", "-c", _poll_script(url, timeout_seconds=1)],
                env=env,
                capture_output=True,
                check=False,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(fail.returncode, 0)
            self.assertIn("last status: 503", fail.stderr)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
