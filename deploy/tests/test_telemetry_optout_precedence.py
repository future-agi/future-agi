"""Tests for self-hosted telemetry opt-out precedence and base image ownership."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.distributed.yml")


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


class TelemetryOptOutPrecedenceTests(unittest.TestCase):
    def _installer_check(
        self, files: str, extra_env: dict[str, str]
    ) -> subprocess.CompletedProcess:
        """What bin/install finds and says after --no-telemetry wrote .env."""
        with tempfile.TemporaryDirectory() as tmp:
            # Telemetry is opt-in, so there is nothing to turn off without the first line.
            (Path(tmp) / ".env").write_text(
                "FUTURE_AGI_ANALYTICS=true\nFUTURE_AGI_TELEMETRY_DISABLED=true\n",
                encoding="utf-8",
            )
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    r"""
                    set -euo pipefail
                    root=$1
                    warn() { printf '%s\n' "$*"; }
                    source "$root/bin/lib/env.sh"
                    source "$root/bin/lib/compose_state.sh"
                    NO_TELEMETRY=1
                    compose_state_render
                    block=$(awk '/^  if \(\( NO_TELEMETRY == 1 \)\); then$/,/^  fi$/' "$root/bin/install")
                    grep -q compose_state_classify <<<"$block"
                    eval "$block"
                    printf 'STATE=%s\n' "$COMPOSE_STATE"
                    """,
                    "-",
                    str(ROOT),
                ],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "DC": f"docker compose --project-directory {tmp}",
                    "COMPOSE_RENDERS": "1",
                    "COMPOSE_FILE": str(ROOT / files),
                    **extra_env,
                },
                capture_output=True,
                text=True,
                timeout=120,
            )

    def test_no_telemetry_turns_it_off(self) -> None:
        for files in COMPOSE_FILES:
            with self.subTest(files=files):
                proc = self._installer_check(files, {})
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "STATE=off\n")

    def test_no_telemetry_names_the_shell_value_that_undoes_it(self) -> None:
        # Compose takes the shell's value, an empty one too, before the one in .env.
        for files in COMPOSE_FILES:
            for value in ("", "false"):
                with self.subTest(files=files, value=value):
                    proc = self._installer_check(
                        files, {"FUTURE_AGI_TELEMETRY_DISABLED": value}
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                    self.assertIn("STATE=on\n", proc.stdout)
                    self.assertIn("Telemetry stays on in the configuration", proc.stdout)
                    self.assertIn("unset FUTURE_AGI_TELEMETRY_DISABLED", proc.stdout)

    def test_helm_airgap_and_telemetry_false_win_over_extra_env(self) -> None:
        helm = shutil.which("helm")
        if helm is None:
            self.skipTest("helm binary not installed on PATH")
        chart = ROOT / "deploy" / "helm" / "futureagi"
        bundled = chart / "examples" / "bundled.yaml"
        for label, extra_args in (
            (
                "airgap+config.extraEnv",
                [
                    "-f",
                    str(bundled),
                    "--set",
                    "global.airgap=true",
                    "--set-string",
                    "config.extraEnv.FUTURE_AGI_TELEMETRY_DISABLED=false",
                ],
            ),
            (
                "telemetry=false+backend.extraEnv",
                [
                    "-f",
                    str(bundled),
                    "--set",
                    "config.telemetry=false",
                    "--set-string",
                    "backend.extraEnv.FUTURE_AGI_TELEMETRY_DISABLED=false",
                ],
            ),
        ):
            with self.subTest(case=label):
                proc = subprocess.run(
                    [helm, "template", "rel", str(chart), *RENDER_ONLY_PEPPER, *extra_args],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                matches = re.findall(
                    r'- name: FUTURE_AGI_TELEMETRY_DISABLED\s+value: "([^"]+)"',
                    proc.stdout,
                )
                self.assertTrue(
                    matches, f"No FUTURE_AGI_TELEMETRY_DISABLED rendered for {label}"
                )
                self.assertTrue(
                    all(val == "true" for val in matches),
                    f"Expected all rendered values to be 'true' for {label}, got {matches}",
                )


class BaseImageOwnershipTests(unittest.TestCase):
    def test_root_dockerfiles_keep_app_root_owned(self) -> None:
        for rel in ("Dockerfile.base", "Dockerfile.oss"):
            with self.subTest(dockerfile=rel):
                content = (ROOT / rel).read_text(encoding="utf-8")
                self.assertNotRegex(
                    content,
                    r"chown\s+(?:-R\s+)?appuser:appuser\s+/app\b",
                    f"{rel} must not chown /app to appuser",
                )


if __name__ == "__main__":
    unittest.main()
