"""Tests for the CODE_EXECUTOR_API_TOKEN and GATEWAY_POOL_MASTER_KEY auto-fill in deploy/setup.sh on existing env files."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETUP_SH = ROOT / "deploy" / "setup.sh"
HEX64 = re.compile(r"[0-9a-f]{64}")


class SetupExecutorTokenTests(unittest.TestCase):
    def _run_setup(self, env_content: str, *, extra_env: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            deploy_dir = Path(tmp) / "deploy"
            deploy_dir.mkdir()
            script = deploy_dir / "setup.sh"
            script.write_text(SETUP_SH.read_text(encoding="utf-8"), encoding="utf-8")
            script.chmod(0o755)
            env_file = deploy_dir / ".env.production"
            env_file.write_text(env_content, encoding="utf-8")
            env_file.chmod(0o600)

            bin_dir = Path(tmp) / "fakebin"
            bin_dir.mkdir()
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_docker.chmod(0o755)

            run_env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG")}
            run_env["PATH"] = f"{bin_dir}:{run_env.get('PATH', '')}"
            if extra_env:
                run_env.update(extra_env)

            result = subprocess.run(
                ["bash", str(script), "--skip-up"],
                cwd=tmp,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            after = env_file.read_text(encoding="utf-8")
            return result, after

    def test_existing_env_missing_executor_token_gets_64_hex_without_touching_other_keys(self):
        pepper = "operator-pepper-" + "a" * 32
        initial = f"SECRET_KEY=keep-me\nFI_API_SECRET_PEPPER={pepper}\n"
        result, after = self._run_setup(initial)
        self.assertIn("Added the missing CODE_EXECUTOR_API_TOKEN", result.stdout + result.stderr)
        self.assertIn("SECRET_KEY=keep-me\n", after)
        self.assertIn(f"FI_API_SECRET_PEPPER={pepper}\n", after)
        match = re.search(r'^CODE_EXECUTOR_API_TOKEN="([0-9a-f]{64})"$', after, re.MULTILINE)
        self.assertIsNotNone(match, after)
        token = match.group(1)
        self.assertRegex(token, HEX64)

        # Second run preserves the generated token unchanged.
        result2, after2 = self._run_setup(after)
        self.assertIn("Keeping existing", result2.stdout + result2.stderr)
        self.assertEqual(after2, after)

    def test_existing_env_with_operator_executor_token_stays_unchanged(self):
        pepper = "operator-pepper-" + "a" * 32
        token = "operator-executor-token-" + "b" * 24
        initial = (
            f"SECRET_KEY=keep-me\nFI_API_SECRET_PEPPER={pepper}\nCODE_EXECUTOR_API_TOKEN={token}\n"
            "GATEWAY_POOL_MASTER_KEY=operator-pool-key\n"
            "TRAJECTDB_API_KEY=operator-key\nTRAJECTDB_OIDC_HS256_SECRET=operator-secret\n"
            "TRAJECTDB_TLS_DIR=/operator/trajectdb-tls\n"
        )
        result, after = self._run_setup(initial)
        self.assertIn("Keeping existing", result.stdout + result.stderr)
        self.assertEqual(after, initial)

    def test_existing_env_missing_gateway_pool_key_gets_one_that_stays(self):
        retained = f"SECRET_KEY=keep-me\nFI_API_SECRET_PEPPER={'p' * 40}\nCODE_EXECUTOR_API_TOKEN={'t' * 40}\n"
        for empty in ("", "GATEWAY_POOL_MASTER_KEY=\n"):
            result, after = self._run_setup(retained + empty)
            said = result.stdout + result.stderr
            self.assertIn("Added the missing GATEWAY_POOL_MASTER_KEY", said)
            self.assertTrue(after.startswith(retained + empty), after)
            key = re.search(r'^GATEWAY_POOL_MASTER_KEY="([^"]+)"$', after, re.MULTILINE)
            self.assertIsNotNone(key, after)
            self.assertEqual(len(base64.urlsafe_b64decode(key.group(1))), 32)
            self.assertNotIn(key.group(1), said)
            self.assertEqual(self._run_setup(after)[1], after)
