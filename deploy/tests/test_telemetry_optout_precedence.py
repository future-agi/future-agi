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


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


class TelemetryOptOutPrecedenceTests(unittest.TestCase):
    def _run_install_no_telemetry(
        self, extra_env: dict[str, str]
    ) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shutil.copy2(ROOT / ".env.example", tmp_path / ".env.example")
            (tmp_path / "bin" / "lib").mkdir(parents=True)
            shutil.copy2(ROOT / "bin" / "install", tmp_path / "bin" / "install")
            for lib in (ROOT / "bin" / "lib").glob("*.sh"):
                shutil.copy2(lib, tmp_path / "bin" / "lib" / lib.name)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
            }
            env.update(extra_env)
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    r"""
                    set -euo pipefail
                    ok() { :; }
                    source ./bin/lib/env.sh
                    NO_TELEMETRY=1
                    eval "$(awk '/if \(\( NO_TELEMETRY == 1 \)\); then/,/^fi$/' ./bin/install | head -n 6)"
                    eval "$(awk '/^telemetry_is_off\(\) \{/,/^\}$/' ./bin/install)"
                    telemetry_is_off
                    printf 'EXPORTED=%s\n' "${FUTURE_AGI_TELEMETRY_DISABLED:-}"
                    """,
                ],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
            )

    def test_compose_no_telemetry_wins_over_empty_shell_env(self) -> None:
        proc = self._run_install_no_telemetry({"FUTURE_AGI_TELEMETRY_DISABLED": ""})
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("EXPORTED=true", proc.stdout)

    def test_compose_no_telemetry_wins_over_false_shell_env(self) -> None:
        proc = self._run_install_no_telemetry(
            {"FUTURE_AGI_TELEMETRY_DISABLED": "false"}
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("EXPORTED=true", proc.stdout)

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
