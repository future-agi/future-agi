"""Verification tests for OME-2644 Omega self-host overlays and runtime config."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _compose_config(files: list[str], *extra_args: str) -> dict:
    cmd = ["docker", "compose"]
    for f in files:
        cmd.extend(["-f", str(ROOT / f)])
    cmd.extend(extra_args)
    cmd.extend(["config", "--format", "json"])
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "COMPOSE_PROFILES": ""},
    )
    return json.loads(proc.stdout)


class OmegaSelfhostComposeTests(unittest.TestCase):
    def test_standalone_base_passes_runtime_env_and_overlay_adds_omega_gateway(
        self,
    ) -> None:
        base_cfg = _compose_config(["docker-compose.yml"])
        self.assertNotIn("omega-gateway", base_cfg["services"])
        app_env = base_cfg["services"]["app"]["environment"]
        for key in (
            "VITE_OMEGA_CONSOLE",
            "VITE_OMEGA_CONSOLE_URL",
            "OMEGA_GATEWAY_UPSTREAM",
            "OMEGA_CONSOLE_UPSTREAM",
        ):
            self.assertIn(key, app_env)

        omega_cfg = _compose_config(
            ["docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"],
            "--profile",
            "omega",
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        gw = omega_cfg["services"]["omega-gateway"]
        self.assertEqual(gw["profiles"], ["omega"])
        self.assertEqual(
            omega_cfg["services"]["app"]["environment"]["OMEGA_GATEWAY_UPSTREAM"],
            "http://omega-gateway:8088",
        )
        self.assertEqual(
            omega_cfg["services"]["app"]["environment"]["OMEGA_CONSOLE_UPSTREAM"],
            "http://omega-gateway:8089",
        )
        self.assertEqual(gw["environment"]["OMEGA_GATEWAY_BASE_PATH"], "/omega/api")

    def test_distributed_base_passes_runtime_env_and_overlay_adds_omega_gateway(
        self,
    ) -> None:
        base_cfg = _compose_config(["docker-compose.distributed.yml"])
        self.assertNotIn("omega-gateway", base_cfg["services"])
        fe_env = base_cfg["services"]["frontend"]["environment"]
        for key in (
            "VITE_OMEGA_CONSOLE",
            "VITE_OMEGA_CONSOLE_URL",
            "OMEGA_GATEWAY_UPSTREAM",
            "OMEGA_CONSOLE_UPSTREAM",
        ):
            self.assertIn(key, fe_env)

        omega_cfg = _compose_config(
            [
                "docker-compose.distributed.yml",
                "deploy/docker-compose.omega.distributed.yml",
            ],
            "--profile",
            "omega",
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_GATEWAY_UPSTREAM"],
            "http://omega-gateway:8088",
        )
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_CONSOLE_UPSTREAM"],
            "http://omega-gateway:8089",
        )

    def test_frontend_entrypoint_injects_vite_omega_console_and_valid_nginx_omega_conf(
        self,
    ) -> None:
        entrypoint = ROOT / "frontend/docker-entrypoint.sh"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.js"
            env_off = {
                "PATH": os.environ["PATH"],
                "CONFIG_PATH": str(cfg_path),
                "VITE_OMEGA_CONSOLE": "true",
                "VITE_OMEGA_CONSOLE_URL": "https://console.example.com",
            }
            subprocess.run(["sh", str(entrypoint), "true"], env=env_off, check=True)
            js_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn('VITE_OMEGA_CONSOLE: "true"', js_text)
            self.assertIn(
                'VITE_OMEGA_CONSOLE_URL: "https://console.example.com"', js_text
            )
            omega_conf = Path("/tmp/futureagi-nginx/omega.conf").read_text(
                encoding="utf-8"
            )
            self.assertEqual(omega_conf.count("{"), omega_conf.count("}"))
            self.assertIn("location = /omega/api/healthz", omega_conf)
            self.assertIn("return 200 '{\"live\":false}';", omega_conf)

            env_on = {
                **env_off,
                "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
            }
            subprocess.run(["sh", str(entrypoint), "true"], env=env_on, check=True)
            omega_conf_on = Path("/tmp/futureagi-nginx/omega.conf").read_text(
                encoding="utf-8"
            )
            self.assertEqual(omega_conf_on.count("{"), omega_conf_on.count("}"))
            self.assertIn("proxy_pass http://omega-gateway:8088;", omega_conf_on)
            self.assertIn("proxy_pass http://omega-gateway:8089/;", omega_conf_on)

    def test_standalone_start_writes_balanced_omega_nginx_conf(self) -> None:
        start_script = ROOT / "deploy/standalone/bin/start"
        lines = start_script.read_text(encoding="utf-8").splitlines()
        start_idx = next(
            i
            for i, line in enumerate(lines)
            if line.startswith("validate_omega_upstream()")
        )
        end_idx = (
            next(
                i
                for i in range(start_idx, len(lines))
                if lines[i].strip().startswith("chmod 0644")
            )
            + 2
        )
        fn_src = "\n".join(lines[start_idx:end_idx])
        with tempfile.TemporaryDirectory() as tmp:
            fn_file = Path(tmp) / "fn.sh"
            fn_file.write_text(fn_src, encoding="utf-8")
            out_off = Path(tmp) / "off.conf"
            subprocess.run(
                [
                    "bash",
                    "-c",
                    f"set -euo pipefail; fail() {{ exit 1; }}; source '{fn_file}'; write_omega_nginx_conf '{out_off}'",
                ],
                check=True,
                env={"PATH": os.environ["PATH"]},
            )
            off_txt = out_off.read_text(encoding="utf-8")
            self.assertEqual(off_txt.count("{"), off_txt.count("}"))
            self.assertIn("return 200 '{\"live\":false}';", off_txt)

            out_on = Path(tmp) / "on.conf"
            subprocess.run(
                [
                    "bash",
                    "-c",
                    f"set -euo pipefail; fail() {{ exit 1; }}; source '{fn_file}'; write_omega_nginx_conf '{out_on}'",
                ],
                check=True,
                env={
                    "PATH": os.environ["PATH"],
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088",
                    "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway:8089",
                },
            )
            on_txt = out_on.read_text(encoding="utf-8")
            self.assertEqual(on_txt.count("{"), on_txt.count("}"))
            self.assertIn("proxy_pass http://omega-gateway:8088;", on_txt)
            self.assertIn("proxy_pass http://omega-gateway:8089/;", on_txt)
