"""Run a disposable Schedule-capable Temporal server across Actions steps."""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path


def check(cli, address, server):
    def run(*args):
        return subprocess.run(
            [cli, "--address", address, *args],
            capture_output=True,
            text=True,
            timeout=5,
        )

    def until(label, command, ready):
        deadline = time.monotonic() + 30
        while server.poll() is None:
            result = run(*command)
            if result.returncode == 0 and ready(result.stdout):
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{label} timed out: {(result.stderr or result.stdout).strip()}"
                )
            time.sleep(0.25)
        raise RuntimeError(f"Temporal exited during {label}: {server.returncode}")

    until(
        "health check",
        ["operator", "cluster", "health"],
        lambda s: s.strip() == "SERVING",
    )
    probe = f"ci-{uuid.uuid4()}"
    created = run(
        "schedule",
        "create",
        "--schedule-id",
        probe,
        "--paused",
        "--interval",
        "1h",
        "--workflow-id",
        probe,
        "--type",
        "Probe",
        "--task-queue",
        probe,
    )
    if created.returncode:
        raise RuntimeError(f"Schedule create failed: {created.stderr}")
    try:
        until(
            "Schedule visibility",
            ["schedule", "list", "-o", "json"],
            lambda s: any(row["scheduleId"] == probe for row in json.loads(s) or []),
        )
    finally:
        deleted = run("schedule", "delete", "--schedule-id", probe)
        if deleted.returncode:
            raise RuntimeError(f"Schedule delete failed: {deleted.stderr}")
    sys.stdout.write(
        f"Temporal {address}: Schedule create/list/delete passed ({probe})\n"
    )


def export_service(env_file, root, address):
    with open(env_file, "a") as env:
        print(f"TEMPORAL_SERVICE_DIR={root}", file=env)
        print(f"TEMPORAL_TEST_ADDRESS={address}", file=env)


def start(cli):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    address = f"127.0.0.1:{port}"
    root = Path(tempfile.mkdtemp(prefix="temporal-", dir=os.environ["RUNNER_TEMP"]))
    log = root / "server.log"
    server = None

    def cancel(*_):
        raise SystemExit("Temporal setup cancelled")

    signal.signal(signal.SIGTERM, cancel)
    try:
        # Retain RUNNER_TRACKING_ID for cancellation and the external GCE runner.
        with log.open("w") as output:
            server = subprocess.Popen(
                [
                    cli,
                    "server",
                    "start-dev",
                    "--headless",
                    "--ip",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=root,
                env=dict(os.environ, HOME=str(root), TMPDIR=str(root)),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        check(cli, address, server)
        (root / "pid").write_text(str(server.pid))
        export_service(os.environ["GITHUB_ENV"], root, address)
    except BaseException:
        if server is not None:
            server.kill()
            server.wait()
        if log.exists():
            sys.stderr.write(log.read_text()[-4000:] + "\n")
        shutil.rmtree(root)
        raise


def stop():
    root = Path(os.environ["TEMPORAL_SERVICE_DIR"])
    if root.parent != Path(os.environ["RUNNER_TEMP"]) or not root.name.startswith(
        "temporal-"
    ):
        raise ValueError("Invalid Temporal service directory")
    pid = int((root / "pid").read_text())
    # A dead server's PID might already belong to a different process.
    cmdline = Path(f"/proc/{pid}/cmdline")
    with suppress(FileNotFoundError, ProcessLookupError):
        command = cmdline.read_bytes()
        if command and Path(f"/proc/{pid}/cwd").readlink() == root:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                if cmdline.read_bytes() != command:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
    shutil.rmtree(root)


if __name__ == "__main__":
    if sys.argv[1] == "start":
        start(Path(sys.argv[2]).resolve())
    elif sys.argv[1] == "stop":
        stop()
    else:
        sys.exit("expected start or stop")
