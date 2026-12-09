"""The Standalone gateway starts only after the API answers its health check.

The gateway seeds its budgets from the control plane at start and fails closed
when it cannot; bin/after-bootstrap therefore holds it (bounded) until the
API's /health/ answers.
"""

from __future__ import annotations

import configparser
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STANDALONE = ROOT / "deploy" / "standalone"
SCRIPT = STANDALONE / "bin" / "after-bootstrap"
HEALTH_URL = "http://127.0.0.1:8000/health/"


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run(tmp_path: Path, *, api_up_after: int | None, wait: str = "30"):
    """Run after-bootstrap with stubbed curl; return (proc, seconds, curl log)."""
    data = tmp_path / "data"
    data.mkdir()
    (data / ".bootstrap-ok").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "curl.log"
    counter = tmp_path / "count"
    counter.write_text("0")
    up = "-1" if api_up_after is None else str(api_up_after)
    _stub(
        bin_dir,
        "curl",
        f'echo "$@" >> {log}\n'
        f"n=$(( $(cat {counter}) + 1 )); echo $n > {counter}\n"
        f'[ "{up}" -ge 0 ] && [ "$n" -gt "{up}" ] && exit 0\n'
        "exit 22\n",
    )
    _stub(bin_dir, "sleep", "exec /bin/sleep 0.05\n")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "AFTER_BOOTSTRAP_DATA_DIR": str(data),
        "AFTER_BOOTSTRAP_WAIT_API_URL": HEALTH_URL,
        "AFTER_BOOTSTRAP_WAIT_API_SECONDS": wait,
    }
    started = time.monotonic()
    proc = subprocess.run(
        [str(SCRIPT), "echo", "GATEWAY-STARTED"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    lines = log.read_text().splitlines() if log.exists() else []
    return proc, time.monotonic() - started, lines


def test_command_is_not_exec_d_until_the_api_health_check_succeeds(tmp_path):
    proc, _, calls = _run(tmp_path, api_up_after=4)
    assert proc.returncode == 0, proc.stderr
    assert "GATEWAY-STARTED" in proc.stdout
    # Four failed probes, then the fifth succeeded, and only then the exec.
    assert len(calls) == 5
    assert all(HEALTH_URL in call for call in calls)


def test_the_wait_is_bounded_and_the_command_starts_anyway(tmp_path):
    proc, seconds, calls = _run(tmp_path, api_up_after=None, wait="2")
    assert proc.returncode == 0, proc.stderr
    assert "GATEWAY-STARTED" in proc.stdout
    assert calls, "the API was never probed"
    assert seconds < 30


def test_programs_without_the_opt_in_do_not_wait_for_the_api(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / ".bootstrap-ok").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "curl", f'echo called >> {tmp_path}/curl.log\nexit 22\n')
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}",
           "AFTER_BOOTSTRAP_DATA_DIR": str(data)}
    proc = subprocess.run([str(SCRIPT), "echo", "OK"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert "OK" in proc.stdout
    assert not (tmp_path / "curl.log").exists()


def _programs() -> dict[str, dict[str, str]]:
    parser = configparser.RawConfigParser(strict=False)
    parser.read(STANDALONE / "supervisord.conf", encoding="utf-8")
    return {s.split(":", 1)[1]: dict(parser[s]) for s in parser.sections()
            if s.startswith("program:")}


def test_only_the_gateway_program_opts_into_the_api_wait():
    programs = _programs()
    assert (
        f'AFTER_BOOTSTRAP_WAIT_API_URL="{HEALTH_URL}"'
        in programs["gateway"]["environment"]
    )
    for name, program in programs.items():
        if name != "gateway":
            assert "AFTER_BOOTSTRAP_WAIT_API_URL" not in program.get("environment", ""), name
    # The API never waits on the gateway, so the wait cannot deadlock.
    assert "agentcc-gateway" not in programs["api"]["command"]
    assert "AFTER_BOOTSTRAP_WAIT_API" not in programs["api"]["command"]
