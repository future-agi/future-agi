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


# A stand-in `curl` for /readyz: each call answers the next line of
# $FAKE_CURL_ANSWERS ("refused", "503", "503 retry" or "200"); the last line
# repeats.
FAKE_CURL = textwrap.dedent(
    """\
    #!/bin/sh
    hdr=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -D) hdr="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    n=$(cat "$FAKE_CURL_COUNT" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$FAKE_CURL_COUNT"
    total=$(wc -l < "$FAKE_CURL_ANSWERS")
    [ "$n" -le "$total" ] || n=$total
    answer=$(sed -n "${n}p" "$FAKE_CURL_ANSWERS")
    case "$answer" in
      refused) echo "curl: (7) Failed to connect" >&2; printf 000; exit 7 ;;
      "503 retry") printf 'HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\n\r\n' > "$hdr"; printf 503 ;;
      *) printf 'HTTP/1.1 %s X\r\n\r\n' "$answer" > "$hdr"; printf '%s' "$answer" ;;
    esac
    """
)


class GatewayStartupBudget(unittest.TestCase):
    """smoke_gateway_startup_budget: the Standalone CI check that a restarted
    gateway answers 503 with Retry-After, never a reset, and is ready within
    its budget (OME-1643)."""

    def run_check(self, answers, budget=10, grace=2):
        with tempfile.TemporaryDirectory() as tmp:
            curl = Path(tmp) / "curl"
            curl.write_text(FAKE_CURL)
            curl.chmod(0o755)
            answers_file = Path(tmp) / "answers"
            answers_file.write_text("\n".join(answers) + "\n")
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "RUNNER_TEMP": tmp,
                "FAKE_CURL_ANSWERS": str(answers_file),
                "FAKE_CURL_COUNT": str(Path(tmp) / "count"),
            }
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    '. "$0"; smoke_gateway_startup_budget http://127.0.0.1:8090 "$1" "$2"',
                    SMOKE,
                    str(budget),
                    str(grace),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_503_with_retry_after_then_ready_passes(self):
        result = self.run_check(["503 retry", "200"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gateway ready in", result.stdout)

    def test_refused_before_the_port_is_bound_is_tolerated(self):
        result = self.run_check(["refused", "503 retry", "200"], grace=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 refused before it bound its port", result.stdout)

    def test_503_without_retry_after_fails(self):
        result = self.run_check(["503"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("without Retry-After", result.stderr)

    def test_a_reset_after_the_gateway_answered_fails(self):
        result = self.run_check(["503 retry", "refused"], grace=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("connection failed", result.stderr)

    def test_a_port_still_closed_after_the_bind_grace_fails(self):
        # The listener opening only after the connector catalog loads.
        result = self.run_check(["refused"], grace=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("connection failed", result.stderr)

    def test_any_other_status_while_starting_fails(self):
        result = self.run_check(["502"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("answered 502", result.stderr)

    def test_not_ready_within_the_budget_fails(self):
        result = self.run_check(["503 retry"], budget=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not ready within 1 s", result.stderr)


# Answers `docker compose exec -T [-u USER] app CMD...`: `supervisorctl ... pid
# gateway` prints the next line of the pids file (the last one once they run
# out), and `sh -c ...` (the SIGTERM) is logged with its user to the kills file.
FAKE_DOCKER_EXEC = textwrap.dedent(
    """\
    #!/bin/bash
    [ "$1 $2 $3" = "compose exec -T" ] || { echo "unexpected docker call: $*" >&2; exit 64; }
    shift 3
    user=root
    if [ "$1" = -u ]; then user=$2; shift 2; fi
    [ "$1" = app ] || { echo "unexpected service: $1" >&2; exit 64; }
    shift
    case "$1 ${*: -2}" in
      "supervisorctl pid gateway")
        n=$(( $(cat "$FAKE_PID_COUNT" 2>/dev/null || echo 0) + 1 ))
        echo "$n" > "$FAKE_PID_COUNT"
        pid=$(sed -n "${n}p" "$FAKE_PIDS")
        [ -n "$pid" ] || pid=$(tail -n 1 "$FAKE_PIDS")
        echo "$pid"
        [ "$pid" != 0 ] || exit 3
        ;;
      "sh "*)
        echo "$user ${*: -1}" >> "$FAKE_KILLS"
        exit "${FAKE_KILL_STATUS:-0}"
        ;;
      *) echo "unexpected exec: $*" >&2; exit 64 ;;
    esac
    """
)


class RestartGateway(unittest.TestCase):
    """smoke_restart_gateway: a root docker compose exec without CAP_KILL
    cannot signal the uid 10001 gateway, so uid 10001 sends the SIGTERM and
    the check waits for supervisord to run a new gateway process."""

    def run_restart(self, pids, timeout=3, kill_status=0):
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text(FAKE_DOCKER_EXEC)
            docker.chmod(0o755)
            pids_file = Path(tmp) / "pids"
            pids_file.write_text("".join(f"{pid}\n" for pid in pids))
            kills = Path(tmp) / "kills"
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FAKE_PIDS": str(pids_file),
                "FAKE_PID_COUNT": str(Path(tmp) / "count"),
                "FAKE_KILLS": str(kills),
                "FAKE_KILL_STATUS": str(kill_status),
            }
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    '. "$0"; smoke_restart_gateway "$1"',
                    SMOKE,
                    str(timeout),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            killed = kills.read_text().splitlines() if kills.exists() else []
            return result, killed

    def test_sigterm_as_service_uid_then_a_new_pid_passes(self):
        result, killed = self.run_restart(["365", "0", "412"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pid 365, then 412", result.stdout)
        self.assertEqual(killed, ["10001 365"])

    def test_the_old_pid_still_running_is_not_a_restart(self):
        result, killed = self.run_restart(["365"], timeout=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not restarted within 1 s", result.stderr)
        self.assertEqual(killed, ["10001 365"])

    def test_a_gateway_that_is_not_running_fails_without_a_signal(self):
        result, killed = self.run_restart(["0"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("gateway is not running", result.stderr)
        self.assertEqual(killed, [])

    def test_a_signal_that_cannot_be_sent_fails(self):
        result, killed = self.run_restart(["365", "412"], kill_status=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not send SIGTERM to the gateway (pid 365)", result.stderr)


if __name__ == "__main__":
    unittest.main()
