"""Verify bin/install and bin/install.ps1 disable shell command tracing.

When a caller traces an install (`bash -x ./bin/install`, `SHELLOPTS=xtrace`,
or PowerShell `Set-PSDebug -Trace 1/2`), expanded `.env` values, generated
credentials, and admin passwords must never appear in stdout or stderr.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASH_INSTALLER = ROOT / "bin" / "install"
PS_INSTALLER = ROOT / "bin" / "install.ps1"

# What a traced install must not show. PowerShell shortens a long value in its
# variable trace, so each value is looked for by its first characters.
SHOWN_PREFIX = 16
ADMIN_PASSWORD = "mk1-admin-password-a40e7c19"
DOTENV_VALUES = {
    "SECRET_KEY": "mk2-dotenv-signing-6e2a91d4",
    "PG_PASSWORD": "mk3-dotenv-postgres-91cf03b8",
    "MINIO_ROOT_PASSWORD": "mk4-dotenv-storage-4b7d55e0",
    "CH_PASSWORD": "mk5-dotenv-columns-d085c7a2",
    "AGENTCC_ADMIN_TOKEN": "mk6-dotenv-gateway-37ae19f6",
}
SHELL_VALUES = {
    "SECRET_KEY": "mk7-shell-signing-c2f9648b",
    "AGENTCC_INTERNAL_API_KEY": "mk8-shell-internal-58b1ae30",
}
# Absent from .env, so both installers generate them on a fresh install.
GENERATED_KEYS = (
    "AGENTCC_INTERNAL_API_KEY",
    "FI_API_SECRET_PEPPER",
    "INTEGRATION_ENCRYPTION_KEY",
    "GATEWAY_POOL_MASTER_KEY",
    "AGENTCC_WEBHOOK_SECRET",
    "CODE_EXECUTOR_API_TOKEN",
    "FI_COLLECTOR_ADMIN_TOKEN",
    "REDIS_PASSWORD",
)
# Only bin/install generates these two.
BASH_GENERATED_KEYS = ("AGENTCC_MCP_STATE_KEYS", "SQL_WORKBENCH_CH_PASSWORD")

ENV_EXAMPLE = """BACKEND_PORT=8000
FRONTEND_PORT=3000
INSTALL_STABILITY_SECONDS=5
S3_SECRET_KEY=CHANGEME-s3-secret-key
"""
APP_IMAGE = "futureagi/standalone:v1.66.0"
# `docker compose config` as JSON and as YAML. Like Compose, both hold values
# from .env and from the shell.
RENDER_JSON = json.dumps(
    {
        "name": "futureagi",
        "services": {
            "app": {
                "image": APP_IMAGE,
                "environment": {
                    "FUTURE_AGI_TELEMETRY_DISABLED": "true",
                    "PG_PASSWORD": DOTENV_VALUES["PG_PASSWORD"],
                    "SECRET_KEY": SHELL_VALUES["SECRET_KEY"],
                },
            }
        },
    }
)
CONFIG_YAML = f"""name: futureagi
services:
  app:
    environment:
      PG_PASSWORD: {DOTENV_VALUES["PG_PASSWORD"]}
      SECRET_KEY: {SHELL_VALUES["SECRET_KEY"]}
    image: {APP_IMAGE}
  postgres:
    image: postgres:16
"""
# The Docker calls of a fresh Standalone install. It prints none of its
# arguments or environment, only fixed answers and the two configurations.
STUB_DOCKER = r"""#!/bin/bash
case "$1 $2" in
  "compose version") echo 2.31.0 ;;
  "compose config")
    if [ "$3" = --format ]; then
      cat "$STUB_STATE/render.json"
    else
      cat "$STUB_STATE/config.yaml"
    fi ;;
  "compose ps") echo cid-app ;;
  "compose exec")
    case " $* " in
      *" create_user "*) cat >"$STUB_STATE/create_user.stdin" ;;
      *" harness_versions_backfill "*)
        echo 'Harness versions backfill: state=complete processed=0' ;;
      *" clickhouse-client "*) echo 1 ;;
    esac ;;
  "run "*)
    case "$*" in
      *"free -m"*) printf 'Mem: 16000\nnproc 8\narch x86_64\n' ;;
    esac ;;
  "image inspect") echo amd64 ;;
  "inspect --format") echo 'running|0|0|none|2026-01-01T00:00:00Z' ;;
  "volume inspect") exit 1 ;;
esac
exit 0
"""
STUBS = {
    "docker": STUB_DOCKER,
    "curl": "#!/bin/bash\nexit 0\n",  # the app and its UI answer
    "lsof": "#!/bin/bash\nexit 1\n",  # every port is free
    "sudo": "#!/bin/bash\nexit 1\n",  # the host's sudo is never reached
}


class TestInstallerTraceGuard(unittest.TestCase):
    def test_bash_installer_disables_xtrace_before_processing(self) -> None:
        text = BASH_INSTALLER.read_text(encoding="utf-8")
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertTrue(lines, "bin/install should not be empty")
        self.assertEqual(
            lines[0],
            "set +xv",
            "bin/install must disable xtrace/verbose as its very first command",
        )
        self.assertIn("export -n SHELLOPTS", text)

    def test_bash_xtrace_does_not_echo_env_values(self) -> None:
        sentinel = "fagi-trace-guard-sentinel-9b4c2e1a"
        env = {
            **os.environ,
            "FAGI_ADMIN_PASSWORD": sentinel,
            "SECRET_KEY": sentinel,
            "SHELLOPTS": "xtrace",
        }
        proc = subprocess.run(
            ["bash", "-x", str(BASH_INSTALLER), "--host-status-help"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + "\n" + proc.stderr
        self.assertNotIn(sentinel, combined)
        # After `set +xv`, subsequent commands in bin/install must not be traced.
        self.assertNotIn("host-status-help", proc.stderr)

    def test_powershell_installer_disables_psdebug_trace_before_sourcing_libs(
        self,
    ) -> None:
        text = PS_INSTALLER.read_text(encoding="utf-8")
        guard_match = re.search(r"(?m)^\s*Set-PSDebug\s+-Trace\s+0\b", text)
        lib_match = re.search(
            r"(?m)^\s*\.\s*\(Join-Path\s+\$PSScriptRoot\s+'lib/", text
        )
        self.assertIsNotNone(
            guard_match,
            "bin/install.ps1 must call `Set-PSDebug -Trace 0` at startup",
        )
        self.assertIsNotNone(lib_match)
        assert guard_match is not None and lib_match is not None
        self.assertLess(
            guard_match.start(),
            lib_match.start(),
            "`Set-PSDebug -Trace 0` must run before dot-sourcing installer libs",
        )

    def test_powershell_psdebug_trace_does_not_echo_installer_commands(self) -> None:
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh is not installed in this environment")
        sentinel = "fagi-ps-trace-guard-sentinel-7d3f1a8c"
        # Exercise the exact startup guard sequence under Set-PSDebug -Trace 2.
        script = (
            "Set-PSDebug -Trace 2; "
            f"$env:FAGI_ADMIN_PASSWORD = '{sentinel}'; "
            "Set-PSDebug -Trace 0; "
            "$secret = $env:FAGI_ADMIN_PASSWORD; "
            "if ($secret -ne '') { Write-Output 'ok' }"
        )
        proc = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + "\n" + proc.stderr
        self.assertIn("ok", proc.stdout)
        self.assertNotIn("DEBUG:    1+  >>>> $secret =", combined)


@unittest.skipIf(os.name == "nt", "the stub Docker is a bash script")
class TestTracedInstall(unittest.TestCase):
    """A whole fresh Standalone install with the caller's tracing on, in a copy
    of the repository with a stub Docker."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp = Path(temporary.name)

        self.repo = tmp / "repo"
        shutil.copytree(ROOT / "bin" / "lib", self.repo / "bin" / "lib")
        for installer in (BASH_INSTALLER, PS_INSTALLER):
            shutil.copy2(installer, self.repo / "bin" / installer.name)
        dotenv = "".join(f"{key}={value}\n" for key, value in DOTENV_VALUES.items())
        for name, text in (
            (".env", dotenv),
            (".env.example", ENV_EXAMPLE),
            ("docker-compose.yml", "services: {}\n"),
        ):
            (self.repo / name).write_text(text, encoding="utf-8")

        stubs = tmp / "stubs"
        stubs.mkdir()
        for name, body in STUBS.items():
            (stubs / name).write_text(body, encoding="utf-8")
            (stubs / name).chmod(0o755)
        self.state = tmp / "state"
        self.state.mkdir()
        (self.state / "render.json").write_text(RENDER_JSON, encoding="utf-8")
        (self.state / "config.yaml").write_text(CONFIG_YAML, encoding="utf-8")

        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(self.state),
            "STUB_STATE": str(self.state),
            # Paths that do not exist: the host's AppArmor is left alone.
            "SANDBOX_APPARMOR_ENABLED": str(tmp / "apparmor-enabled"),
            "SANDBOX_APPARMOR_POLICY": str(tmp / "apparmor-policy"),
            "FAGI_ADMIN_EMAIL": "traced-admin@example.com",
            "FAGI_ADMIN_NAME": "Traced Admin",
            "FAGI_ADMIN_PASSWORD": ADMIN_PASSWORD,
            **SHELL_VALUES,
        }

    def _run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            # The trace shows raw-byte constants that are not UTF-8.
            errors="replace",
            timeout=300,
            check=False,
        )

    def _bash_install(self) -> subprocess.CompletedProcess[str]:
        return self._run(["bash", "-x", str(self.repo / "bin" / "install"), "-y"])

    def _power_shell_install(self) -> subprocess.CompletedProcess[str]:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            # A GitHub-hosted runner has pwsh: a skip there would go unnoticed.
            if os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted":
                self.fail("pwsh is unavailable on a GitHub-hosted runner")
            self.skipTest("pwsh is not installed in this environment")
        script = "\n".join(
            (
                # Get-NetTCPConnection is Windows only, and nothing listens here.
                "function Get-NetTCPConnection { }",
                "function Invoke-WebRequest { }",
                "Set-PSDebug -Trace 2",
                f"& '{self.repo / 'bin' / 'install.ps1'}' -NonInteractive",
                "exit $LASTEXITCODE",
            )
        )
        return self._run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
        )

    def _assert_full_run_shows_no_value(
        self,
        result: subprocess.CompletedProcess[str],
        generated_keys: tuple[str, ...],
    ) -> None:
        self.assertEqual(
            result.returncode, 0, result.stdout[-4000:] + result.stderr[-4000:]
        )
        # The run read .env, wrote what it generated and created the account.
        lines = (self.repo / ".env").read_text(encoding="utf-8").splitlines()
        written = {
            key: value.strip("'\"")
            for key, _, value in (line.partition("=") for line in lines)
        }
        for key, value in DOTENV_VALUES.items():
            self.assertEqual(written.get(key), value, f"{key} was not kept")
        generated = {key: written.get(key, "") for key in generated_keys}
        for key, value in generated.items():
            self.assertGreaterEqual(
                len(value), SHOWN_PREFIX, f"{key} was not generated"
            )
        received = self.state / "create_user.stdin"
        self.assertEqual(received.read_text(encoding="utf-8").strip(), ADMIN_PASSWORD)

        logs = list(self.repo.glob("install-*.log"))
        self.assertTrue(logs, "the installer wrote no log")
        output = "".join(
            [result.stdout, result.stderr]
            + [log.read_text(encoding="utf-8", errors="replace") for log in logs]
        )
        # Without line breaks, so that a wrapped value is still found.
        output = output.replace("\r", "").replace("\n", "")
        values = {
            "admin password": ADMIN_PASSWORD,
            **{f".env {key}": value for key, value in DOTENV_VALUES.items()},
            **{f"shell {key}": value for key, value in SHELL_VALUES.items()},
            **{f"generated {key}": value for key, value in generated.items()},
        }
        shown = [
            name for name, value in values.items() if value[:SHOWN_PREFIX] in output
        ]
        self.assertEqual(shown, [], "values appeared in the output, trace or log")

    def _remove_line(self, installer: str, line: str) -> None:
        script = self.repo / "bin" / installer
        text, removed = re.subn(
            rf"(?m)^{re.escape(line)}\r?$", "", script.read_text(encoding="utf-8")
        )
        self.assertEqual(removed, 1, f"{installer} should hold one `{line}` line")
        script.write_text(text, encoding="utf-8")

    def test_bash_x_install_shows_no_value(self) -> None:
        result = self._bash_install()

        # Tracing was on when the installer started.
        self.assertIn("+ set +xv", result.stderr)
        self._assert_full_run_shows_no_value(
            result, GENERATED_KEYS + BASH_GENERATED_KEYS
        )

    def test_power_shell_traced_install_shows_no_value(self) -> None:
        result = self._power_shell_install()

        # The trace reached into the installer, up to the line that ends it.
        combined = result.stdout + result.stderr
        self.assertIn("DEBUG:", combined)
        self.assertIn("Set-PSDebug -Trace 0", combined)
        self._assert_full_run_shows_no_value(result, GENERATED_KEYS)

    def test_bash_x_shows_the_password_without_the_guard(self) -> None:
        """So that the clean result above means something."""
        self._remove_line("install", "set +xv")

        result = self._bash_install()

        self.assertTrue(
            ADMIN_PASSWORD in result.stderr, "bash -x did not show the password"
        )

    def test_power_shell_trace_shows_the_password_without_the_guard(self) -> None:
        """So that the clean result above means something."""
        self._remove_line("install.ps1", "Set-PSDebug -Trace 0")

        result = self._power_shell_install()

        self.assertTrue(
            ADMIN_PASSWORD[:SHOWN_PREFIX] in result.stdout + result.stderr,
            "Set-PSDebug -Trace 2 did not show the password",
        )


if __name__ == "__main__":
    unittest.main()
