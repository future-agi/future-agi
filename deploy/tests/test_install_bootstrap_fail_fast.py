"""Ready-wait fail-fast on standalone `[bootstrap] FAILED:` log lines.

Runs `bin/install`'s actual readiness helpers and ready-wait loop as written
under `set -eEuo pipefail` and its `ERR` trap, with stub `docker`, `curl`,
`date`, and `sleep`. Proves that when `app` logs `[bootstrap] FAILED: ...`
while `/health/` is not yet answering, `./bin/install` exits immediately on
the first poll with the actual failure text instead of waiting out the
readiness timeout and blaming a slow host.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = ROOT / "bin" / "install"

PIECES = {
    "BOUNDED": r"(?ms)^bounded_env_int\(\) \{$.*?^\}$",
    "HELPERS": r"(?ms)^compose_service_snapshot\(\) \{$.*?^save_readiness_diagnostics\(\) \{$.*?^\}$",
    "LOOP": r"(?ms)^bounded_env_int INSTALL_READY_TIMEOUT_SECONDS .*?^done$",
}

STUB_DOCKER = r"""#!/usr/bin/env bash
set -u
if [[ "${1:-}" == compose ]]; then
  shift
  case "${1:-}" in
    ps)
      if [[ " $* " == *" -q "* ]]; then
        printf 'app1234\n'
      else
        printf 'NAME STATUS (stub ps)\n'
      fi
      exit 0 ;;
    logs)
      printf '%s\n' "$*" >> "$DOCKER_LOGS_CALLS"
      if [[ -f "$APP_LOGS_FILE" ]]; then
        cat "$APP_LOGS_FILE"
      fi
      exit 0 ;;
    *) exit 0 ;;
  esac
fi
if [[ "${1:-}" == inspect ]]; then
  printf 'running|0|0|starting|2026-12-10T20:00:00Z\n'
  exit 0
fi
exit 1
"""

STUB_CURL = r"""#!/usr/bin/env bash
set -u
now=$(cat "$FAKE_CLOCK" 2>/dev/null || printf '0')
if [[ -n "${HEALTHY_AT:-}" ]] && (( now >= HEALTHY_AT )); then
  exit 0
fi
exit 7
"""

STUB_DATE = r"""#!/usr/bin/env bash
if [[ "${1:-}" == "+%s" ]]; then
  cat "$FAKE_CLOCK"
  exit 0
fi
exec /bin/date "$@"
"""

HARNESS = r"""
set -eEuo pipefail
on_err() { local code=$?; printf 'err-trap: line %s\n' "$1" >&2; exit "$code"; }
trap 'on_err $LINENO' ERR
DIM='' RESET=''
say() { printf 'say: %s\n' "$*"; }
ok() { printf 'ok: %s\n' "$*"; }
warn() { printf 'warn: %s\n' "$*" >&2; }
die() { printf 'die: %s\n' "$*" >&2; exit 4; }
LOG_FILE="$INSTALL_LOG"
exec 3>>"$LOG_FILE"
DC="docker compose"
APP_SVC="app"
DISTRIBUTED=0
GATE_CONTAINERS="containers to start"
. "$FI_ROOT/bin/lib/env.sh"
sleep() {
  local sec="${1:-1}" next
  printf '%s\n' "$sec" >> "$SLEEP_LOG"
  next=$(( $(cat "$FAKE_CLOCK") + sec ))
  printf '%s\n' "$next" > "$FAKE_CLOCK"
  if [[ -n "${MAX_SLEEPS:-}" ]]; then
    local count
    count=$(wc -l < "$SLEEP_LOG" | tr -d ' ')
    if (( count >= MAX_SLEEPS )); then
      printf 'too-many-sleeps\n' >&2
      exit 9
    fi
  fi
}
@BOUNDED@
@HELPERS@
@LOOP@
printf 'ready-loop-finished\n'
"""


def _extract_piece(pattern: str) -> str:
    text = INSTALL_SH.read_text(encoding="utf-8")
    matches = re.findall(pattern, text)
    if len(matches) != 1:
        raise AssertionError(
            f"bin/install: {len(matches)} matches for {pattern}, expected 1"
        )
    return matches[0]


def _render_harness() -> str:
    rendered = HARNESS
    for name, pattern in PIECES.items():
        rendered = rendered.replace(f"@{name}@", _extract_piece(pattern))
    return rendered


class InstallBootstrapFailFastTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name)
        self.project = self.scratch / "project"
        self.project.mkdir()
        (self.project / ".env").write_text("", encoding="utf-8")
        self.stub_dir = self.scratch / "stub-bin"
        self.stub_dir.mkdir()
        for name, content in (
            ("docker", STUB_DOCKER),
            ("curl", STUB_CURL),
            ("date", STUB_DATE),
        ):
            p = self.stub_dir / name
            p.write_text(content, encoding="utf-8")
            p.chmod(0o755)
        self.clock = self.scratch / "clock"
        self.install_log = self.scratch / "install.log"
        self.app_logs = self.scratch / "app.logs"
        self.sleep_log = self.scratch / "sleep.log"
        self.docker_logs_calls = self.scratch / "docker_logs.calls"

    def _run(
        self,
        app_logs_text: str,
        *,
        healthy_at: int | None = None,
        max_sleeps: int = 5,
    ) -> subprocess.CompletedProcess[str]:
        self.clock.write_text("1000", encoding="utf-8")
        self.app_logs.write_bytes(app_logs_text.encode("utf-8"))
        for path in (self.install_log, self.sleep_log, self.docker_logs_calls):
            path.unlink(missing_ok=True)
        env = {
            k: v
            for k, v in os.environ.items()
            if k in ("HOME", "TMPDIR", "LANG")
        }
        env.update(
            {
                "PATH": f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "FI_ROOT": str(ROOT),
                "FAKE_CLOCK": str(self.clock),
                "INSTALL_LOG": str(self.install_log),
                "APP_LOGS_FILE": str(self.app_logs),
                "SLEEP_LOG": str(self.sleep_log),
                "DOCKER_LOGS_CALLS": str(self.docker_logs_calls),
                "MAX_SLEEPS": str(max_sleeps),
            }
        )
        if healthy_at is not None:
            env["HEALTHY_AT"] = str(healthy_at)
        return subprocess.run(
            ["bash", "-c", _render_harness()],
            cwd=self.project,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_bootstrap_failed_line_exits_immediately_with_error_text(self) -> None:
        error_msg = (
            "STARTUP_DB_MUTATION_MODE must be 'operator' when running bootstrap"
        )
        result = self._run(
            f"app-1  | [bootstrap] waiting for postgres\n"
            f"app-1  | [bootstrap] FAILED: {error_msg}\n"
            f"app-1  | [bootstrap] retrying in 30s\n"
        )

        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn(f"[bootstrap] FAILED: {error_msg}", result.stderr)
        self.assertNotIn("slow host", result.stderr)
        self.assertNotIn("INSTALL_READY_MAX_SECONDS", result.stderr)
        self.assertNotIn("ready-loop-finished", result.stdout)
        # Immediate fail-fast: never slept for another readiness poll.
        self.assertFalse(
            self.sleep_log.exists(),
            f"expected 0 sleeps, saw: {self.sleep_log.read_text() if self.sleep_log.exists() else ''}",
        )
        # Verified `$DC logs --tail 60 app` was queried.
        calls = self.docker_logs_calls.read_text(encoding="utf-8")
        self.assertIn("logs --tail 60 app", calls)
        # Diagnostics were appended to LOG_FILE.
        self.assertIn(error_msg, self.install_log.read_text(encoding="utf-8"))

    def test_bootstrap_failed_strips_ansi_prefix_and_cr(self) -> None:
        result = self._run(
            "\x1b[36mfutureagi-app-1  |\x1b[0m [bootstrap] FAILED: database collation mismatch\r\n"
        )

        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn(
            "die: [bootstrap] FAILED: database collation mismatch. Relevant service logs",
            result.stderr,
        )
        self.assertFalse(self.sleep_log.exists())

    def test_bootstrap_done_after_earlier_failure_does_not_abort_recovery(self) -> None:
        result = self._run(
            "app-1  | [bootstrap] FAILED: temporary datastore timeout\n"
            "app-1  | [bootstrap] retrying in 30s\n"
            "app-1  | [bootstrap] bootstrap done in 12s; starting the API\n",
            healthy_at=1005,
            max_sleeps=10,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ready-loop-finished", result.stdout)
        self.assertNotIn("die:", result.stderr)

    def test_unhandled_traceback_reports_cause_line_not_bare_traceback(self) -> None:
        result = self._run(
            "app-1  | Traceback (most recent call last):\n"
            'app-1  |   File "/opt/futureagi/bin/bootstrap.py", line 739, in <module>\n'
            "app-1  |     main()\n"
            "app-1  | RuntimeError: createcachetable is disabled during mutation-free startup\n"
            "app-1  | [bootstrap] retrying in 30s\n"
        )

        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn(
            "[bootstrap] FAILED: RuntimeError: createcachetable is disabled during mutation-free startup",
            result.stderr,
        )
        self.assertNotIn("die: Traceback", result.stderr)
        self.assertFalse(self.sleep_log.exists())

    def test_timeout_without_migration_progress_omits_slow_host_hint(self) -> None:
        (self.project / ".env").write_text(
            "INSTALL_READY_TIMEOUT_SECONDS=60\nINSTALL_READY_MAX_SECONDS=300\n",
            encoding="utf-8",
        )
        result = self._run(
            "app-1  | [bootstrap] waiting for postgres\n",
            max_sleeps=100,
        )

        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("No migration progress was observed", result.stderr)
        self.assertNotIn("slow host", result.stderr)
        self.assertNotIn("INSTALL_READY_MAX_SECONDS", result.stderr)

    def test_timeout_with_migration_progress_includes_slow_host_hint(self) -> None:
        (self.project / ".env").write_text(
            "INSTALL_READY_TIMEOUT_SECONDS=60\nINSTALL_READY_MAX_SECONDS=300\n",
            encoding="utf-8",
        )
        result = self._run(
            "app-1  |   Applying accounts.0001_initial... OK\n",
            max_sleeps=100,
        )

        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("slow host", result.stderr)
        self.assertIn("INSTALL_READY_MAX_SECONDS", result.stderr)


if __name__ == "__main__":
    unittest.main()
