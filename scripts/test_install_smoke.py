"""scripts/install-smoke.sh, sourced in bash against a stand-in `docker` on PATH."""

import base64
import json
import os
import re
import subprocess
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SMOKE = Path(__file__).with_name("install-smoke.sh")
OBJECT_READS = (
    Path(__file__).resolve().parents[1]
    / "deploy"
    / "tests"
    / "standalone-object-reads.sh"
)
WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "standalone-ci.yml"
)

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


# Answers `docker compose exec ...`: the seeding call prints FAKE_SEED_OUTPUT
# and exits FAKE_SEED_STATUS; the call removing the seeded objects succeeds.
FAKE_DOCKER_OBJECT_READS = textwrap.dedent(
    """\
    #!/bin/sh
    case "$1 $2" in
      "compose exec")
        for arg in "$@"; do
          case $arg in *remove_object*) exit 0 ;; esac
        done
        cat "$FAKE_SEED_OUTPUT"
        exit "${FAKE_SEED_STATUS:-0}" ;;
      *) echo "unexpected docker call: $*" >&2; exit 64 ;;
    esac
    """
)

SEED = "7"
BODY = b"futureagi object reads 7"
PUBLIC = "/futureagi/object-reads/7.txt"
PRIVATE = "/futureagi/agent-fix/object-reads/7.txt"
IMAGE = "/futureagi/images/object-reads-7/0b8e"


def _seeded_png():
    """The PNG the check uploads, as its script spells it."""
    (spelled,) = re.findall(r"(?m)^png=(\S+)$", OBJECT_READS.read_text())
    return base64.b64decode(spelled)


class _ObjectStorage(BaseHTTPRequestHandler):
    """Answers like the bundled object storage: agent-fix/ only when signed,
    unless the server is told to let it out."""

    def do_GET(self):
        path, _, query = self.path.partition("?")
        found = self.server.objects.get(path)
        signed = "X-Amz-Signature=" in query
        if found is None:
            self.send_response(404)
            self.end_headers()
            return
        if path.startswith("/futureagi/agent-fix/") and not (
            signed or self.server.agent_fix_open
        ):
            self.send_response(403)
            self.send_header("Content-Type", "application/xml")
            self.end_headers()
            self.wfile.write(b"<Error><Code>AccessDenied</Code></Error>")
            return
        content_type, body = found
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        """fi-collector's OTLP/HTTP ingest, for smoke_send_trace."""
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.traces += self.path == "/v1/traces"
        self.send_response(200 if self.path == "/v1/traces" else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class ObjectReads(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ObjectStorage)
        self.server.objects = {
            PUBLIC: ("text/plain", BODY),
            PRIVATE: ("text/plain", BODY),
            IMAGE: ("image/png", _seeded_png()),
        }
        self.server.agent_fix_open = False
        self.server.traces = 0
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def seeded(self, base=None, signed="ok"):
        base = base or self.base
        return "booting\nOBJECT_READS " + json.dumps(
            {
                "keys": ["object-reads/7.txt"],
                "public": base + PUBLIC,
                "private": base + PRIVATE,
                "presigned": base + PRIVATE + "?X-Amz-Signature=0f",
                "image": base + IMAGE,
                "signed": signed,
            }
        )

    def run_check(
        self, seed_output, seed_status=0, call="smoke_object_reads", **extra_env
    ):
        """Source install-smoke.sh and run call; RUNNER_TEMP/object-reads.txt
        ends up in self.object_reads_log and RUNNER_TEMP/generated-keys.txt in
        self.generated_keys_log (None when it was not written)."""
        self.object_reads_log = None
        self.generated_keys_log = None
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text(FAKE_DOCKER_OBJECT_READS)
            docker.chmod(0o755)
            output = Path(tmp) / "seed-output"
            output.write_text(seed_output + "\n")
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "RUNNER_TEMP": tmp,
                "FAKE_SEED_OUTPUT": str(output),
                "FAKE_SEED_STATUS": str(seed_status),
                "OBJECT_READS_BASE": self.base,
                "OBJECT_READS_SEED": SEED,
                # Sourcing install-smoke.sh as the Standalone install job runs
                # the object store migration rehearsal unless told to skip it.
                "FAGI_OBJECT_MIGRATION_REHEARSAL": "skip",
                # Its trace step starts a container for the generated keys
                # check unless told to skip it.
                "FAGI_GENERATED_KEYS_CHECK": "skip",
                # Kept out of the summary of the job running these tests.
                "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md"),
                **extra_env,
            }
            result = subprocess.run(
                ["bash", "-c", f'. "$0"; {call}', SMOKE],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            log = Path(tmp) / "object-reads.txt"
            if log.exists():
                self.object_reads_log = log.read_text()
            log = Path(tmp) / "generated-keys.txt"
            if log.exists():
                self.generated_keys_log = log.read_text()
            return result

    def test_every_read_answers_as_a_browser_needs(self):
        result = self.run_check(self.seeded())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("PASS  "), 5, result.stdout)

    def test_a_signed_read_the_storage_refuses_fails(self):
        result = self.run_check(self.seeded(signed="refused: S3Error AccessDenied"))
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "agent-fix/ object, signed by the app in the app container: "
            "refused: S3Error AccessDenied",
            result.stderr,
        )

    def test_failure_output_keeps_no_signature_or_access_key(self):
        result = self.run_check(
            "GET http://localhost:9005/b/k?X-Amz-Signature=5ec7e7&X-Amz-Credential=AK1"
            "\n<Error><AWSAccessKeyId>AKIDEXAMPLE7</AWSAccessKeyId>"
            "<SignatureProvided>5ec7e7</SignatureProvided></Error>",
            seed_status=1,
        )
        self.assertEqual(result.returncode, 1)
        for secret in ("5ec7e7", "AKIDEXAMPLE7", "AK1"):
            self.assertNotIn(secret, result.stderr)
        self.assertIn("<AWSAccessKeyId>[redacted]</AWSAccessKeyId>", result.stderr)

    def test_an_agent_fix_object_readable_without_a_signature_fails(self):
        self.server.agent_fix_open = True
        result = self.run_check(self.seeded())
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "agent-fix/ object, unsigned: answered 200, wanted 403", result.stderr
        )

    def test_reads_that_do_not_return_what_was_stored_fail(self):
        self.server.objects[PUBLIC] = ("text/plain", b"other")
        del self.server.objects[IMAGE]
        result = self.run_check(self.seeded())
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "public object, unsigned: answered 200 with other content", result.stderr
        )
        self.assertIn(
            "dataset image, unsigned: answered 404, wanted 200", result.stderr
        )

    def test_a_url_off_the_published_port_fails(self):
        result = self.run_check(self.seeded(base="http://minio:9000"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count("is not under"), 4, result.stderr)
        self.assertNotIn("X-Amz-Signature", result.stderr)

    def test_seeding_that_fails_shows_why(self):
        result = self.run_check("S3Error: MalformedPolicy", seed_status=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("S3Error: MalformedPolicy", result.stderr)

    def test_seeding_that_prints_no_urls_fails(self):
        result = self.run_check("booting")
        self.assertEqual(result.returncode, 1)
        self.assertIn("printed no URLs", result.stderr)

    def send_trace(self, job, **extra_env):
        """smoke_send_trace as a smoke step calls it, in the job named."""
        return self.run_check(
            self.seeded(),
            call="smoke_send_trace ci-smoke api-key secret-key",
            GITHUB_JOB=job,
            SMOKE_OTLP=self.base,
            **extra_env,
        )

    def test_the_standalone_install_job_reads_stored_files_after_the_trace(self):
        result = self.send_trace("standalone-install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.server.traces, 1)
        self.assertEqual(
            self.object_reads_log.count("PASS  "), 5, self.object_reads_log
        )

    def test_a_failed_read_fails_the_standalone_install_jobs_trace_step(self):
        self.server.agent_fix_open = True
        result = self.send_trace("standalone-install")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.server.traces, 1)
        self.assertIn(
            "agent-fix/ object, unsigned: answered 200, wanted 403", result.stderr
        )
        self.assertNotIn("PASS  ", result.stderr)

    def test_other_jobs_send_the_trace_only(self):
        self.server.agent_fix_open = True
        for job in ("upgrade", "standalone-unit", ""):
            with self.subTest(job=job):
                result = self.send_trace(job)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(self.object_reads_log)
        self.assertEqual(self.server.traces, 3)

    def test_the_install_job_checks_the_generated_keys_after_the_reads(self):
        result = self.send_trace("standalone-install", FAGI_GENERATED_KEYS_CHECK="")
        # The stand-in docker knows no image, so the check stops at its start:
        # it ran, from the trace step, after the reads passed.
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.server.traces, 1)
        self.assertEqual(
            self.object_reads_log.count("PASS  "), 5, self.object_reads_log
        )
        self.assertIn("generated object storage keys", result.stderr)
        self.assertIn(
            "FAIL  there is no image futureagi/standalone:local", result.stderr
        )

    def test_a_failed_read_stops_before_the_generated_keys_check(self):
        self.server.agent_fix_open = True
        result = self.send_trace("standalone-install", FAGI_GENERATED_KEYS_CHECK="")
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(self.generated_keys_log)

    def test_skip_leaves_the_generated_keys_check_out(self):
        result = self.send_trace("standalone-install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.generated_keys_log)

    def test_other_jobs_leave_the_generated_keys_check_out(self):
        for job in ("upgrade", "standalone-unit", ""):
            with self.subTest(job=job):
                result = self.send_trace(job, FAGI_GENERATED_KEYS_CHECK="")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(self.generated_keys_log)

    def test_the_standalone_install_smoke_step_sends_the_trace(self):
        """The workflow's own smoke step is what runs the reads."""
        workflow = WORKFLOW.read_text(encoding="utf-8")
        job = workflow.split("\n  standalone-install:\n", 1)[1]
        job = re.split(r"\n  [a-z][\w-]*:\n", job, maxsplit=1)[0]
        step = job.split("- name: Smoke-test the running stack\n", 1)[1]
        step = step.split("\n      - name: ", 1)[0]
        self.assertIn(". scripts/install-smoke.sh", step)
        self.assertIn('smoke_send_trace "$SMOKE_PROJECT"', step)


if __name__ == "__main__":
    unittest.main()
