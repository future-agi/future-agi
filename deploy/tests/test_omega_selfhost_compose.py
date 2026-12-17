"""Verification tests for OME-2644 Omega self-host overlays and runtime config."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[2]

# What the overlays refuse to start without: the gateway reads its keys and
# policy from files on a read-only root.
REQUIRED_OVERLAY_ENV = {
    "OMEGA_ASSERTION_JWKS_FILE": "/srv/omega/jwks.json",
    "OMEGA_HOST_EVENTS_SECRETS_FILE": "/srv/omega/host-events-secrets.json",
    "OMEGA_GATEWAY_ROUTE_POLICY_FILE": "/srv/omega/route-policy.json",
    "OMEGA_CONSOLE_STATIC_DIR": "/srv/omega/console",
}
# No image is published, so OMEGA_GATEWAY_IMAGE is optional: unset, Compose
# builds the gateway from services/omega-gateway.
OVERLAY_ENV = {
    "OMEGA_GATEWAY_IMAGE": "registry.example/omega-gateway:test",
    **REQUIRED_OVERLAY_ENV,
}
LOCAL_GATEWAY_IMAGE = "futureagi/omega-gateway:local"
OVERLAY_FILES = (
    ["docker-compose.yml", "deploy/docker-compose.omega.standalone.yml"],
    ["docker-compose.distributed.yml", "deploy/docker-compose.omega.distributed.yml"],
)


def _compose_run(
    files: list[str], *extra_args: str, env: dict | None = None
) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose"]
    for f in files:
        cmd.extend(["-f", str(ROOT / f)])
    cmd.extend(extra_args)
    cmd.extend(["config", "--format", "json"])
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in OVERLAY_ENV and k != "COMPOSE_PROFILES"
    }
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**base_env, "COMPOSE_PROFILES": "", **(env or {})},
    )


def _compose_config(
    files: list[str], *extra_args: str, env: dict | None = None
) -> dict:
    proc = _compose_run(files, *extra_args, env=env)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


def _nginx_image() -> str:
    dockerfile = (ROOT / "frontend/Dockerfile").read_text(encoding="utf-8")
    return re.search(r"^ARG NGINX_IMAGE=(\S+)$", dockerfile, re.MULTILINE).group(1)


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(["docker", "info"], capture_output=True, check=False).returncode
        == 0
    )


def _start_fn_source() -> str:
    """bin/start's Omega helpers, from validate_omega_upstream to write_omega_nginx_conf."""
    lines = (
        (ROOT / "deploy/standalone/bin/start").read_text(encoding="utf-8").splitlines()
    )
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
    return "\n".join(lines[start_idx:end_idx]) + "\n"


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
            env=OVERLAY_ENV,
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        gw = omega_cfg["services"]["omega-gateway"]
        self.assertEqual(gw["profiles"], ["omega"])
        self.assertEqual(gw["image"], OVERLAY_ENV["OMEGA_GATEWAY_IMAGE"])
        self._assert_gateway_files_mounted(gw)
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
            env=OVERLAY_ENV,
        )
        self.assertIn("omega-gateway", omega_cfg["services"])
        self._assert_gateway_files_mounted(omega_cfg["services"]["omega-gateway"])
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_GATEWAY_UPSTREAM"],
            "http://omega-gateway:8088",
        )
        self.assertEqual(
            omega_cfg["services"]["frontend"]["environment"]["OMEGA_CONSOLE_UPSTREAM"],
            "http://omega-gateway:8089",
        )

    def _assert_gateway_files_mounted(self, gw: dict) -> None:
        self.assertTrue(gw["read_only"])
        mounts = {v["target"]: v for v in gw["volumes"]}
        for target, env_name in (
            ("/etc/omega-gateway/jwks.json", "OMEGA_ASSERTION_JWKS_FILE"),
            (
                "/etc/omega-gateway/host-events-secrets.json",
                "OMEGA_HOST_EVENTS_SECRETS_FILE",
            ),
            ("/etc/omega-gateway/route-policy.json", "OMEGA_GATEWAY_ROUTE_POLICY_FILE"),
            ("/srv/omega-console", "OMEGA_CONSOLE_STATIC_DIR"),
        ):
            self.assertIn(target, mounts)
            self.assertEqual(mounts[target]["source"], OVERLAY_ENV[env_name])
            self.assertTrue(mounts[target]["read_only"])
            self.assertEqual(gw["environment"][env_name], target)

    def test_overlays_refuse_to_start_without_key_files(self) -> None:
        for files in OVERLAY_FILES:
            for missing in REQUIRED_OVERLAY_ENV:
                env = {k: v for k, v in OVERLAY_ENV.items() if k != missing}
                proc = _compose_run(files, "--profile", "omega", env=env)
                self.assertNotEqual(proc.returncode, 0, (files, missing))
                self.assertIn(missing, proc.stderr)
                # No unpublished image is pulled by default.
                self.assertNotIn("futureagi/omega-gateway:latest", proc.stdout)

    def test_overlays_build_the_gateway_from_source_without_an_image_and_define_healthcheck(
        self,
    ) -> None:
        context = ROOT / "services/omega-gateway"
        self.assertTrue((context / "Dockerfile").is_file())
        for files in OVERLAY_FILES:
            cfg = _compose_config(files, "--profile", "omega", env=REQUIRED_OVERLAY_ENV)
            gw = cfg["services"]["omega-gateway"]
            self.assertEqual(gw["image"], LOCAL_GATEWAY_IMAGE, files)
            self.assertEqual(Path(gw["build"]["context"]), context, files)
            self.assertEqual(gw["build"].get("dockerfile", "Dockerfile"), "Dockerfile")
            self.assertIn("healthcheck", gw, files)
            hc_cmd = " ".join(str(x) for x in gw["healthcheck"].get("test", []))
            self.assertIn("http://127.0.0.1:8088/healthz", hc_cmd, files)
            self.assertNotIn("futureagi/omega-gateway:latest", json.dumps(cfg))
            self._assert_gateway_files_mounted(gw)

            # A set OMEGA_GATEWAY_IMAGE still wins over the local tag.
            cfg = _compose_config(files, "--profile", "omega", env=OVERLAY_ENV)
            self.assertEqual(
                cfg["services"]["omega-gateway"]["image"],
                OVERLAY_ENV["OMEGA_GATEWAY_IMAGE"],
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
            # A service name is resolved per request, never at nginx start.
            self.assertIn(
                "set $omega_api_upstream http://omega-gateway:8088;", omega_conf_on
            )
            self.assertIn("proxy_pass $omega_api_upstream;", omega_conf_on)
            self.assertIn(
                "set $omega_console_upstream http://omega-gateway:8089;", omega_conf_on
            )
            self.assertIn("rewrite ^/omega/console/(.*)$ /$1 break;", omega_conf_on)
            self.assertIn("proxy_pass $omega_console_upstream;", omega_conf_on)
            self.assertNotIn("proxy_pass http://omega-gateway", omega_conf_on)

            # A path in the upstream is refused: a variable proxy_pass would
            # send every request to that one path.
            bad = subprocess.run(
                ["sh", str(entrypoint), "true"],
                check=False,
                env={
                    **env_off,
                    "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway:8088/api",
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("with no path", bad.stderr)

    def test_frontend_entrypoint_toggles_vite_omega_console_at_runtime(self) -> None:
        entrypoint = ROOT / "frontend/docker-entrypoint.sh"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.js"
            for mode in ("", "true", "false"):
                for config_only in ("false", "true"):
                    env = {
                        "PATH": os.environ["PATH"],
                        "CONFIG_PATH": str(cfg_path),
                        "FRONTEND_CONFIG_ONLY": config_only,
                        "VITE_OMEGA_CONSOLE": mode,
                    }
                    subprocess.run(["sh", str(entrypoint), "true"], env=env, check=True)
                    js_text = cfg_path.read_text(encoding="utf-8")
                    self.assertIn(f'VITE_OMEGA_CONSOLE: "{mode}"', js_text)

    def test_standalone_start_writes_balanced_omega_nginx_conf(self) -> None:
        fn_src = _start_fn_source()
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
            self.assertIn("set $omega_api_upstream http://omega-gateway:8088;", on_txt)
            self.assertIn("proxy_pass $omega_api_upstream;", on_txt)
            self.assertIn("rewrite ^/omega/console/(.*)$ /$1 break;", on_txt)
            self.assertIn("proxy_pass $omega_console_upstream;", on_txt)
            self.assertNotIn("proxy_pass http://omega-gateway", on_txt)


@unittest.skipUnless(_docker_ready(), "needs Docker")
class OmegaUpstreamUnresolvableTests(unittest.TestCase):
    """nginx must start when the Omega upstream host does not resolve.

    COMPOSE_PROFILES=omega without the overlay (or the overlay without
    --profile omega) points nginx at a host that does not exist. A static
    proxy_pass then fails with "host not found in upstream" and takes the
    whole UI down; the routes must answer 502 on /omega/* instead.
    """

    UPSTREAMS: ClassVar[dict[str, str]] = {
        "OMEGA_GATEWAY_UPSTREAM": "http://omega-gateway.invalid:8088",
        "OMEGA_CONSOLE_UPSTREAM": "http://omega-gateway.invalid:8089",
    }
    PROBE = (
        "nginx -t\n"
        "mkdir -p /usr/share/nginx/html && echo ok > /usr/share/nginx/html/index.html\n"
        "nginx\n"
        "sleep 1\n"
        # The frontend entrypoint's default listener (nginx runs as uid 101).
        "wget -qO- http://127.0.0.1:8080/ | grep -qx ok\n"
        "echo ROOT_OK\n"
        "if wget -qO- http://127.0.0.1:8080/omega/api/healthz; then exit 3; fi\n"
        "echo OMEGA_FAILS_OPEN\n"
    )

    def _run(
        self, script: str, mounts: list[str], env: dict
    ) -> subprocess.CompletedProcess:
        cmd = ["docker", "run", "--rm", "--entrypoint", "sh"]
        for m in mounts:
            cmd += ["-v", m]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [_nginx_image(), "-ec", script]
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, check=False
        )

    def test_frontend_nginx_starts_and_serves_the_ui(self) -> None:
        script = (
            "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
            "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
            "sh /src/docker-entrypoint.sh true\n"
            "grep -q 'proxy_pass $omega_api_upstream;' /tmp/futureagi-nginx/omega.conf\n"
            + self.PROBE
        )
        proc = self._run(
            script,
            [f"{ROOT / 'frontend'}:/src:ro"],
            {**self.UPSTREAMS, "CONFIG_PATH": "/tmp/config.js"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROOT_OK", proc.stdout)
        self.assertIn("OMEGA_FAILS_OPEN", proc.stdout)

    def test_frontend_nginx_proxies_to_a_running_gateway(self) -> None:
        """Service name resolved per request; the Console prefix is stripped."""
        suffix = uuid.uuid4().hex[:10]
        network, gateway = f"qa-omega-net-{suffix}", f"qa-omega-gw-{suffix}"
        echo = (
            "server { listen 8088; listen 8089; location / { default_type text/plain; "
            'return 200 "port=$server_port uri=$request_uri\\n"; } }'
        )
        subprocess.run(
            ["docker", "network", "create", network], check=True, capture_output=True
        )
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    gateway,
                    "--network",
                    network,
                    "--network-alias",
                    "omega-gateway",
                    "--entrypoint",
                    "sh",
                    _nginx_image(),
                    "-c",
                    f"echo '{echo}' > /etc/nginx/conf.d/default.conf && exec nginx -g 'daemon off;'",
                ],
                check=True,
                capture_output=True,
            )
            script = (
                "cp /src/nginx.conf /etc/nginx/conf.d/default.conf\n"
                "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
                "sh /src/docker-entrypoint.sh true\n"
                "nginx\n"
                "for i in 1 2 3 4 5 6 7 8 9 10; do "
                "wget -qO- 'http://127.0.0.1:8080/omega/api/healthz?a=1' && break; sleep 1; done\n"
                "wget -qO- 'http://127.0.0.1:8080/omega/console/assets/x.js?v=2'\n"
            )
            cmd = [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "sh",
                "-v",
                f"{ROOT / 'frontend'}:/src:ro",
                "-e",
                "OMEGA_GATEWAY_UPSTREAM=http://omega-gateway:8088",
                "-e",
                "OMEGA_CONSOLE_UPSTREAM=http://omega-gateway:8089/",
                "-e",
                "CONFIG_PATH=/tmp/config.js",
                _nginx_image(),
                "-ec",
                script,
            ]
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180, check=False
            )
        finally:
            subprocess.run(
                ["docker", "rm", "-f", gateway], capture_output=True, check=False
            )
            subprocess.run(
                ["docker", "network", "rm", network], capture_output=True, check=False
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("port=8088 uri=/omega/api/healthz?a=1", proc.stdout)
        self.assertIn("port=8089 uri=/assets/x.js?v=2", proc.stdout)

    def test_standalone_omega_routes_pass_nginx_t(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "fn.sh").write_text(_start_fn_source(), encoding="utf-8")
            Path(tmp, "server.conf").write_text(
                "server {\n"
                "    listen 8080;\n"
                "    include /etc/nginx/security-headers.conf;\n"
                "    include /run/futureagi/omega-routes*.conf;\n"
                "    location / { root /usr/share/nginx/html; }\n"
                "}\n",
                encoding="utf-8",
            )
            script = (
                "apk add --no-cache bash >/dev/null 2>&1 || true\n"
                "command -v bash >/dev/null || { echo NO_BASH; exit 0; }\n"
                "cp /t/server.conf /etc/nginx/conf.d/default.conf\n"
                "cp /src/security-headers.conf /etc/nginx/security-headers.conf\n"
                "mkdir -p /run/futureagi\n"
                'bash -c \'set -euo pipefail; fail() { echo "$*" >&2; exit 1; }; '
                "source /t/fn.sh; write_omega_nginx_conf /run/futureagi/omega-routes.conf'\n"
                "grep -q 'proxy_pass $omega_api_upstream;' /run/futureagi/omega-routes.conf\n"
                + self.PROBE
            )
            proc = self._run(
                script,
                [f"{tmp}:/t:ro", f"{ROOT / 'frontend'}:/src:ro"],
                self.UPSTREAMS,
            )
        if "NO_BASH" in proc.stdout:
            self.skipTest("bash is not installable in the nginx image here")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROOT_OK", proc.stdout)
        self.assertIn("OMEGA_FAILS_OPEN", proc.stdout)
