"""scripts/install-smoke.sh, sourced in bash against a stand-in `docker` on PATH."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SMOKE = Path(__file__).with_name("install-smoke.sh")

# Answers `docker compose ps -q SERVICE` and `docker inspect --format ... ID`
# from the containers file: one "service id image" line per container.
FAKE_DOCKER = textwrap.dedent(
    """\
    #!/bin/sh
    case "$1 $2" in
      "compose ps") awk -v s="$4" '$1 == s {print $2}' "$FAKE_CONTAINERS" ;;
      "inspect --format") awk -v i="$4" '$2 == i {print $3}' "$FAKE_CONTAINERS" ;;
      *) echo "unexpected docker call: $*" >&2; exit 64 ;;
    esac
    """
)


class ServicesRunTag(unittest.TestCase):
    def run_check(self, containers, *services):
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text(FAKE_DOCKER)
            docker.chmod(0o755)
            listing = Path(tmp) / "containers"
            listing.write_text("".join(f"{line}\n" for line in containers))
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FAKE_CONTAINERS": str(listing),
            }
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    '. "$0"; smoke_services_run_tag local "$@"',
                    SMOKE,
                    *services,
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_every_service_on_the_tag_passes(self):
        result = self.run_check(
            [
                "backend b1 futureagi/future-agi:local",
                "worker w1 futureagi/future-agi:local",
            ],
            "backend",
            "worker",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_service_left_on_the_old_release_fails_by_name(self):
        result = self.run_check(
            [
                "backend b1 futureagi/future-agi:local",
                "worker w1 futureagi/future-agi:v1.41.1",
            ],
            "backend",
            "worker",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "worker runs futureagi/future-agi:v1.41.1, not :local", result.stderr
        )

    def test_a_service_without_a_running_container_fails(self):
        result = self.run_check(
            ["backend b1 futureagi/future-agi:local"], "backend", "frontend"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("frontend has no running container", result.stderr)

    def test_every_replica_is_checked(self):
        result = self.run_check(
            [
                "worker w1 futureagi/future-agi:local",
                "worker w2 futureagi/future-agi:latest",
            ],
            "worker",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("worker runs futureagi/future-agi:latest", result.stderr)

    def test_an_untagged_image_behind_a_registry_port_is_not_the_tag(self):
        result = self.run_check(
            ["frontend f1 localhost:5000/futureagi/frontend"], "frontend"
        )
        self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()


class GatewayStartupBudget(unittest.TestCase):
    def run_budget(self, curl_script, max_seconds=15):
        with tempfile.TemporaryDirectory() as tmp:
            curl = Path(tmp) / "curl"
            curl.write_text(curl_script)
            curl.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "RUNNER_TEMP": tmp,
            }
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    f'. "$0"; smoke_gateway_startup_budget "http://127.0.0.1:8090" {max_seconds}',
                    SMOKE,
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_503_with_retry_after_then_200_passes_within_budget(self):
        script = textwrap.dedent(
            """\
            #!/bin/sh
            hdr=""
            while [ $# -gt 0 ]; do
              case "$1" in
                -D) hdr="$2"; shift 2 ;;
                *) shift ;;
              esac
            done
            count_file="$RUNNER_TEMP/curl_count"
            n=$(cat "$count_file" 2>/dev/null || echo 0)
            n=$((n + 1))
            echo "$n" > "$count_file"
            if [ "$n" -eq 1 ]; then
              printf "HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\n\r\n" > "$hdr"
              printf "503"
            else
              printf "HTTP/1.1 200 OK\r\n\r\n" > "$hdr"
              printf "200"
            fi
            """
        )
        res = self.run_budget(script, max_seconds=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("gateway ready in", res.stdout)

    def test_503_without_retry_after_fails(self):
        script = textwrap.dedent(
            """\
            #!/bin/sh
            hdr=""
            while [ $# -gt 0 ]; do
              case "$1" in
                -D) hdr="$2"; shift 2 ;;
                *) shift ;;
              esac
            done
            printf "HTTP/1.1 503 Service Unavailable\r\n\r\n" > "$hdr"
            printf "503"
            """
        )
        res = self.run_budget(script, max_seconds=5)
        self.assertEqual(res.returncode, 1)
        self.assertIn("without Retry-After", res.stderr)

    def test_connection_reset_fails_immediately(self):
        script = "#!/bin/sh\nexit 56\n"
        res = self.run_budget(script, max_seconds=5)
        self.assertEqual(res.returncode, 1)
        self.assertIn("connection failed", res.stderr)
