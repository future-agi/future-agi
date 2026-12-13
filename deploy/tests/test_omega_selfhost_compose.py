"""Verification tests for self-hosted Omega Compose profile & runtime config injection (OME-2644)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class OmegaSelfhostComposeTests(unittest.TestCase):
    def _compose_config(self, compose_file: str, *, profiles: tuple[str, ...] = (), extra_env: dict[str, str] | None = None) -> dict:
        if not shutil.which("docker"):
            self.skipTest("docker CLI unavailable")
        cmd = ["docker", "compose", "--env-file", os.devnull, "-f", str(ROOT / compose_file)]
        for profile in profiles:
            cmd.extend(["--profile", profile])
        cmd.extend(["config", "--format", "json"])
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp")}
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, f"docker compose config failed:\n{proc.stderr}")
        return json.loads(proc.stdout)

    def test_standalone_compose_default_excludes_omega_and_profile_omega_includes_gateway(self):
        default_cfg = self._compose_config("docker-compose.yml")
        self.assertNotIn("omega-gateway", default_cfg["services"])
        self.assertIn("VITE_OMEGA_CONSOLE", default_cfg["services"]["app"]["environment"])
        self.assertIn("VITE_OMEGA_CONSOLE_URL", default_cfg["services"]["app"]["environment"])
        self.assertIn("OMEGA_GATEWAY_UPSTREAM", default_cfg["services"]["app"]["environment"])

        omega_cfg = self._compose_config(
            "docker-compose.yml",
            profiles=("omega",),
            extra_env={
                "VITE_OMEGA_CONSOLE": "1",
                "OMEGA_REMOTE_BASE_URL": "http://ee.internal:8787",
            },
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        gw = omega_cfg["services"]["omega-gateway"]
        self.assertEqual(gw["profiles"], ["omega"])
        self.assertEqual(gw["environment"]["OMEGA_GATEWAY_BASE_PATH"], "/omega/api")
        self.assertEqual(gw["environment"]["OMEGA_REMOTE_BASE_URL"], "http://ee.internal:8787")
        self.assertEqual(
            gw["environment"]["OMEGA_SESSION_EXCHANGE_URL"],
            "http://app:8000/accounts/omega/session-exchange/",
        )
        self.assertEqual(omega_cfg["services"]["app"]["environment"]["VITE_OMEGA_CONSOLE"], "1")

    def test_distributed_compose_omega_profile_and_frontend_runtime_env(self):
        omega_cfg = self._compose_config(
            "docker-compose.distributed.yml",
            profiles=("omega",),
            extra_env={
                "VITE_OMEGA_CONSOLE": "1",
                "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
            },
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        gw = omega_cfg["services"]["omega-gateway"]
        self.assertEqual(
            gw["environment"]["OMEGA_SESSION_EXCHANGE_URL"],
            "http://backend/accounts/omega/session-exchange/",
        )
        fe_env = omega_cfg["services"]["frontend"]["environment"]
        self.assertEqual(fe_env["VITE_OMEGA_CONSOLE"], "1")
        self.assertEqual(fe_env["OMEGA_GATEWAY_UPSTREAM"], "http://omega-gateway:8088")

    def test_frontend_entrypoint_injects_vite_omega_console_and_writes_nginx_omega_conf(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.js"
            base_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("FRONTEND_", "VITE_", "OMEGA_"))
            }
            base_env["CONFIG_PATH"] = str(config_path)

            # Default (no upstream): /omega/api/healthz returns {"live":false}, /omega/api/ returns 404 JSON
            res = subprocess.run(
                ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "true"],
                env={**base_env, "VITE_OMEGA_CONSOLE": "1", "VITE_OMEGA_CONSOLE_URL": "http://127.0.0.1:8089"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cfg_js = config_path.read_text(encoding="utf-8")
            self.assertIn('  VITE_OMEGA_CONSOLE: "1",\n', cfg_js)
            self.assertIn('  VITE_OMEGA_CONSOLE_URL: "http://127.0.0.1:8089",\n', cfg_js)
            omega_conf = Path("/tmp/futureagi-nginx/omega.conf").read_text(encoding="utf-8")
            self.assertIn("location = /omega/api/healthz", omega_conf)
            self.assertIn('{"live":false}', omega_conf)
            self.assertIn("include /etc/nginx/security-headers.conf;", omega_conf)
            self.assertIn("return 404", omega_conf)

            # With upstream configured: proxies /omega/api/ and /omega/console/
            res2 = subprocess.run(
                ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "true"],
                env={
                    **base_env,
                    "VITE_OMEGA_CONSOLE": "0",
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                    "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn('  VITE_OMEGA_CONSOLE: "0",\n', config_path.read_text(encoding="utf-8"))
            omega_proxy = Path("/tmp/futureagi-nginx/omega.conf").read_text(encoding="utf-8")
            self.assertIn("proxy_pass http://omega-gateway:8088;", omega_proxy)
            self.assertIn("proxy_pass http://omega-gateway:8089/;", omega_proxy)

            # Reject directive injection in OMEGA_GATEWAY_UPSTREAM
            bad = subprocess.run(
                ["sh", str(ROOT / "frontend/docker-entrypoint.sh"), "true"],
                env={**base_env, "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088; return 200 ok"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)

    def test_standalone_start_writes_omega_nginx_conf_for_off_and_proxy_modes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dst = Path(tmpdir) / "omega-routes.conf"
            script = f"source {ROOT / 'deploy/standalone/bin/start'} && write_omega_nginx_conf {dst}"

            res_off = subprocess.run(
                ["bash", "-c", script],
                env={"PATH": os.environ.get("PATH", "")},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_off.returncode, 0, res_off.stderr)
            off_text = dst.read_text(encoding="utf-8")
            self.assertIn('{"live":false}', off_text)
            self.assertIn("return 404", off_text)
            self.assertIn("include /etc/nginx/security-headers.conf;", off_text)

            res_on = subprocess.run(
                ["bash", "-c", script],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                    "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_on.returncode, 0, res_on.stderr)
            on_text = dst.read_text(encoding="utf-8")
            self.assertIn("proxy_pass http://omega-gateway:8088;", on_text)
            self.assertIn("proxy_pass http://omega-gateway:8089/;", on_text)
